"""
Read-only export for analysis: every ad in the ACTIVE CBO campaigns (TESTING
excluded) with a per-day spend breakdown for the last 7 complete days, plus
3-day and 7-day performance. Includes active ads that got little or no spend.

post_id (the Facebook/Instagram post behind the ad) is the same for every
copy of a creative, so a testing winner can be followed into the CBOs.

Endpoint: GET /cbo-export  (CSV)
"""

import csv
import io
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from config import Config
from meta_api import API_BASE
from midnight_restart import _http_get_json
from stop_loss import _is_cbo_campaign, _is_testing_campaign
from testing_ad_rules import _today

logger = logging.getLogger(__name__)

DAYS = 7


def _in_scope(campaign_name: str) -> bool:
    return True   # every ACTIVE campaign; the campaign column tells them apart


def _paged(config: Config, url: str, params: dict) -> list[dict]:
    out, first = [], True
    while url:
        data = _http_get_json(config, url, params if first else None)
        first = False
        out.extend(data.get("data", []))
        url = data.get("paging", {}).get("next")
    return out


def _sum_actions(items, wanted: str) -> float:
    return sum(float(a.get("value", 0)) for a in items or [] if a.get("action_type") == wanted)


def build_cbo_export(config: Config, days: int = DAYS) -> str:
    days = max(3, min(days, 37))
    until = _today() - timedelta(days=1)
    since = until - timedelta(days=days - 1)
    dates = [since + timedelta(days=i) for i in range(days)]
    last3 = set(dates[-3:])
    shown = dates[-DAYS:]   # per-day spend columns: last 7 days only

    campaigns = {c["id"]: c.get("name", "") for c in _paged(config, f"{API_BASE}/{config.meta_ad_account_id}/campaigns", {
        "access_token": config.meta_access_token,
        "fields": "id,name",
        "limit": 500,
        "filtering": '[{"field":"effective_status","operator":"IN","value":["ACTIVE"]}]',
    }) if _in_scope(c.get("name", ""))}
    if not campaigns:
        return ""

    # Ads currently in those campaigns (any status except deleted/archived), with age.
    ads: dict[str, dict] = {}
    for cid in campaigns:
        for a in _paged(config, f"{API_BASE}/{cid}/ads", {
            "access_token": config.meta_access_token,
            "fields": "id,name,effective_status,created_time,adset{name},creative{effective_object_story_id}",
            "limit": 500,
            "filtering": '[{"field":"effective_status","operator":"IN","value":["ACTIVE","PAUSED","ADSET_PAUSED"]}]',
        }):
            ads[a["id"]] = {"name": a.get("name", ""), "status": a.get("effective_status", ""),
                            "created": a.get("created_time", ""), "adset": (a.get("adset") or {}).get("name", ""),
                            "campaign": campaigns[cid],
                            "post_id": (a.get("creative") or {}).get("effective_object_story_id", "")}

    rows = _paged(config, f"{API_BASE}/{config.meta_ad_account_id}/insights", {
        "access_token": config.meta_access_token,
        "level": "ad",
        "fields": "ad_id,ad_name,adset_name,campaign_id,campaign_name,spend,impressions,inline_link_clicks,actions,action_values",
        "time_range": f'{{"since":"{since}","until":"{until}"}}',
        "time_increment": 1,
        "limit": 500,
        "filtering": '[{"field":"campaign.effective_status","operator":"IN","value":["ACTIVE"]},'
                     '{"field":"impressions","operator":"GREATER_THAN","value":"0"}]',
    })
    daily: dict[str, dict] = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    for r in rows:
        if r.get("campaign_id") not in campaigns:
            continue
        d = datetime.strptime(r["date_start"], "%Y-%m-%d").date()
        t = daily[r["ad_id"]][d]
        t["spend"] += float(r.get("spend", 0))
        t["impr"] += float(r.get("impressions", 0))
        t["clicks"] += float(r.get("inline_link_clicks", 0) or 0)
        t["atc"] += _sum_actions(r.get("actions"), "add_to_cart")
        t["purch"] += _sum_actions(r.get("actions"), "purchase")
        t["rev"] += _sum_actions(r.get("action_values"), "purchase")
        ads.setdefault(r["ad_id"], {"name": r.get("ad_name", ""), "status": "DELETED/ARCHIVED?", "created": "",
                                    "adset": r.get("adset_name", ""), "campaign": r.get("campaign_name", ""),
                                    "post_id": ""})

    now = datetime.now(timezone.utc)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["account", "ad_id", "post_id", "ad_name", "adset", "campaign", "status", "created", "age_days"]
               + [f"spend_{d:%m-%d}" for d in shown]
               + ["first2d_spend", "first2d_atc", f"spend_{days}d", "spend_3d", f"impr_{days}d", f"link_clicks_{days}d",
                  f"ctr_{days}d", f"cpc_{days}d", f"atc_{days}d", f"cost_per_atc_{days}d", f"purch_{days}d",
                  f"rev_{days}d", f"roas_{days}d", "purch_3d", "rev_3d", "roas_3d"])
    for ad_id, a in ads.items():
        per = daily.get(ad_id, {})
        tot = lambda key, ds=dates: sum(per.get(d, {}).get(key, 0.0) for d in ds)
        s7, s3 = tot("spend"), tot("spend", [d for d in dates if d in last3])
        impr, clicks, atc = tot("impr"), tot("clicks"), tot("atc")
        p7, r7 = tot("purch"), tot("rev")
        p3, r3 = tot("purch", [d for d in dates if d in last3]), tot("rev", [d for d in dates if d in last3])
        try:
            created = datetime.fromisoformat(a["created"]) if a["created"] else None
            age = (now - created).days if created else ""
        except ValueError:
            created, age = None, ""
        # First 2 days after launch, only when the launch is inside the window.
        if created and since <= created.date() <= until:
            first2 = [created.date(), created.date() + timedelta(days=1)]
            f2_spend, f2_atc = round(tot("spend", first2), 2), int(tot("atc", first2))
        else:
            f2_spend = f2_atc = ""
        w.writerow([config.meta_ad_account_id, ad_id, a.get("post_id", ""), a["name"], a["adset"], a["campaign"], a["status"], a["created"][:10], age]
                   + [round(per.get(d, {}).get("spend", 0.0), 2) for d in shown]
                   + [f2_spend, f2_atc]
                   + [round(s7, 2), round(s3, 2), int(impr), int(clicks),
                      round(clicks / impr * 100, 2) if impr else "", round(s7 / clicks, 2) if clicks else "",
                      int(atc), round(s7 / atc, 2) if atc else "", int(p7), round(r7, 2),
                      round(r7 / s7, 2) if s7 else "", int(p3), round(r3, 2), round(r3 / s3, 2) if s3 else ""])
    logger.info(f"CBO export: {len(ads)} ads across {len(campaigns)} active CBO campaigns, {since}..{until}")
    return buf.getvalue()
