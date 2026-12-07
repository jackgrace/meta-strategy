"""
Fast testing loop. Hourly (server.FAST_TESTING_INTERVAL), TESTING campaigns only.

Judges each ACTIVE testing ad on its numbers SINCE LAUNCH (ads launched in the
last 7 days), not the calendar day, and acts as soon as an ad shows its hand.
Purchases report late, so they are only used to PROTECT an ad, never to kill it.

KILL GATES (GHK / MIK / PDRN; LED in brackets):
  1. spend >= $30 ($45) and 0 add-to-carts
  2. spend >= $60 ($90) and cost/ATC > $15 ($22)
  3. spend >= $100 ($150) and cost/ATC > $10 ($15),
     or CTR > 4% with cost/ATC > $7 ($11)   (cheap curiosity clicks)
  Protected: any ad with a purchase and ROAS >= 1.0.

STRIKES:
  1st fail -> paused, renamed "<name> - FAST PAUSE".
  12:05am  -> restarted, renamed "<name> - 2ND CHANCE"; from then on it is
              judged on TODAY's numbers only (a fresh day, same gates).
  2nd fail -> paused, renamed "<name> - OFF FAST" (OFF = never restarted).

EARLY WINNER alert (Slack only, nothing changed): spend >= $50, >= 5 ATCs,
  cost/ATC <= $7 ($11), CTR <= 4%, not already named WINNER.

Skips ads / adsets with OFF or RUN in the name.
FAST_TESTING_LIVE = False -> preview: Slack shows "would pause", nothing changes.
"""

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import requests

from config import Config
from meta_api import API_BASE
from midnight_restart import AEST, _http_get_json
from scale_retire import _rename
from stop_loss import _is_testing_campaign, _update_ad_status
from testing_ad_rules import _aggregate, _fetch_daily, _today

logger = logging.getLogger(__name__)

FAST_TESTING_ENABLED = True
FAST_TESTING_LIVE = False      # preview first; True = actually pause / rename / restart
LOOKBACK_DAYS = 7              # only ads launched in the last 7 days are judged since launch

G1_SPEND, G1_SPEND_LED = 30.0, 45.0
G2_SPEND, G2_SPEND_LED = 60.0, 90.0
G2_CPA, G2_CPA_LED = 15.0, 22.0
G3_SPEND, G3_SPEND_LED = 100.0, 150.0
G3_CPA, G3_CPA_LED = 10.0, 15.0
CLICKBAIT_CTR = 4.0
CLICKBAIT_CPA, CLICKBAIT_CPA_LED = 7.0, 11.0
PROTECT_ROAS = 1.0             # >= 1 purchase and ROAS >= this -> never killed here

WIN_SPEND = 50.0
WIN_ATCS = 5
WIN_CPA, WIN_CPA_LED = 7.0, 11.0
WIN_CTR = 4.0

TAG_PAUSE = " - FAST PAUSE"
TAG_SECOND = " - 2ND CHANCE"
TAG_OFF = " - OFF FAST"

_notified: dict[tuple[str, str], date] = {}   # (ad_id, kind) -> day already posted (in memory)


@dataclass
class FastAction:
    ad_id: str
    ad_name: str
    adset_name: str
    kind: str        # strike | off | winner | restart
    action: str      # paused | would_pause | alert | restarted | would_restart | failed | ...
    reason: str


def _is_led(*names: str) -> bool:
    return any("LED" in (n or "").upper() for n in names)


def _metrics(m: dict) -> tuple[float, int, float, float, float]:
    spend, atcs = m.get("spend", 0.0), m.get("atcs", 0)
    cpa = spend / atcs if atcs else float("inf")
    ctr = m.get("clicks", 0) / m["impressions"] * 100 if m.get("impressions") else 0.0
    roas = m.get("revenue", 0.0) / spend if spend else 0.0
    return spend, atcs, cpa, ctr, roas


def _kill_reason(m: dict, led: bool) -> str | None:
    spend, atcs, cpa, ctr, roas = _metrics(m)
    if m.get("purchases", 0) >= 1 and roas >= PROTECT_ROAS:
        return None
    g1 = G1_SPEND_LED if led else G1_SPEND
    g2, c2 = (G2_SPEND_LED, G2_CPA_LED) if led else (G2_SPEND, G2_CPA)
    g3, c3 = (G3_SPEND_LED, G3_CPA_LED) if led else (G3_SPEND, G3_CPA)
    cb = CLICKBAIT_CPA_LED if led else CLICKBAIT_CPA
    if spend >= g1 and atcs == 0:
        return f"${spend:.0f} spent, 0 ATCs (gate 1: ${g1:.0f})"
    if spend >= g2 and cpa > c2:
        return f"${spend:.0f} spent, ${cpa:.2f}/ATC > ${c2:.0f} (gate 2)"
    if spend >= g3 and cpa > c3:
        return f"${spend:.0f} spent, ${cpa:.2f}/ATC > ${c3:.0f} (gate 3)"
    if spend >= g3 and ctr > CLICKBAIT_CTR and cpa > cb:
        return f"${spend:.0f} spent, CTR {ctr:.1f}% > {CLICKBAIT_CTR:g}% with ${cpa:.2f}/ATC (clickbait)"
    return None


def _win_reason(m: dict, led: bool) -> str | None:
    spend, atcs, cpa, ctr, roas = _metrics(m)
    bar = WIN_CPA_LED if led else WIN_CPA
    if spend >= WIN_SPEND and atcs >= WIN_ATCS and cpa <= bar and ctr <= WIN_CTR:
        return (f"${spend:.0f} spent, {atcs} ATC at ${cpa:.2f}/ATC (bar ${bar:.0f}), CTR {ctr:.1f}%, "
                f"{m.get('purchases', 0)} purch, ROAS {roas:.2f}")
    return None


def _fetch_active_testing_ads(config: Config) -> list[dict]:
    url = f"{API_BASE}/{config.meta_ad_account_id}/ads"
    params = {
        "access_token": config.meta_access_token,
        "fields": "id,name,created_time,campaign{name},adset{name}",
        "limit": 500,
        "filtering": '[{"field":"effective_status","operator":"IN","value":["ACTIVE"]}]',
    }
    out, first = [], True
    while url:
        data = _http_get_json(config, url, params if first else None)
        first = False
        for row in data.get("data", []):
            campaign = (row.get("campaign") or {}).get("name", "")
            if _is_testing_campaign(campaign):
                out.append({"id": row["id"], "name": row.get("name", ""), "created": row.get("created_time", ""),
                            "campaign": campaign, "adset": (row.get("adset") or {}).get("name", "")})
        url = data.get("paging", {}).get("next")
    return out


def _launch_date(created: str) -> date | None:
    try:
        return datetime.fromisoformat(created).astimezone(AEST).date()
    except ValueError:
        return None


def _first_time(ad_id: str, kind: str, today: date) -> bool:
    if _notified.get((ad_id, kind)) == today:
        return False
    _notified[(ad_id, kind)] = today
    return True


def run_fast_testing(config: Config, dry_run: bool = False) -> list[FastAction]:
    """Every 15 min. Returns only NEW actions/alerts (repeat previews are not re-posted)."""
    if not FAST_TESTING_ENABLED:
        return []
    live = FAST_TESTING_LIVE and not dry_run
    today = _today()
    ads = _fetch_active_testing_ads(config)
    if not ads:
        return []
    rows = _fetch_daily(config, None, _is_testing_campaign, "testing",
                        today - timedelta(days=LOOKBACK_DAYS - 1), today, active_only=True)
    by_ad: dict[str, list[dict]] = {}
    for r in rows:
        by_ad.setdefault(r["ad_id"], []).append(r)

    actions: list[FastAction] = []
    for ad in ads:
        name, adset = ad["name"], ad["adset"]
        if any(t in (name + " " + adset).upper() for t in ("OFF", "RUN")):
            continue
        second = TAG_SECOND.strip(" -") in name
        if second:
            window = [r for r in by_ad.get(ad["id"], []) if r["date"] == today]
        else:
            launched = _launch_date(ad["created"])
            if not launched or launched < today - timedelta(days=LOOKBACK_DAYS - 1):
                continue
            window = [r for r in by_ad.get(ad["id"], []) if r["date"] >= launched]
        if not window:
            continue
        m = _aggregate(window, "ad_id")[ad["id"]]
        led = _is_led(name, adset, ad["campaign"])

        why = _kill_reason(m, led)
        if why:
            kind = "off" if second else "strike"
            act = FastAction(ad["id"], name, adset, kind, "would_pause", why + (" — today, 2nd chance" if second else ""))
            if live:
                ok, err = _update_ad_status(config, ad["id"], "PAUSED")
                if not ok:
                    act.action, act.reason = "failed", f"{act.reason} — pause failed: {err}"
                else:
                    new = (name.replace(TAG_SECOND, "") + TAG_OFF) if second else (name + TAG_PAUSE)
                    renamed, rerr = _rename(config, ad["id"], new)
                    act.action = "paused" if renamed else "paused (rename failed)"
                    if not renamed:
                        act.reason += f" — rename failed: {rerr}"
                actions.append(act)
            elif _first_time(ad["id"], kind, today):
                actions.append(act)
            logger.info(f"Fast testing: {act.action} {ad['id']} ({name}) — {act.reason}")
            continue

        if "WINNER" not in name.upper():
            win = _win_reason(m, led)
            if win and _first_time(ad["id"], "winner", today):
                actions.append(FastAction(ad["id"], name, adset, "winner", "alert", win))
    return actions


def run_fast_testing_midnight(config: Config, dry_run: bool = False) -> list[FastAction]:
    """12:05am: give yesterday's FAST PAUSE ads their second chance."""
    if not (FAST_TESTING_ENABLED and FAST_TESTING_LIVE) or dry_run:
        return []
    campaigns = []
    url = f"{API_BASE}/{config.meta_ad_account_id}/campaigns"
    params = {"access_token": config.meta_access_token, "fields": "id,name", "limit": 500,
              "filtering": '[{"field":"effective_status","operator":"IN","value":["ACTIVE"]}]'}
    first = True
    while url:
        data = _http_get_json(config, url, params if first else None)
        first = False
        campaigns += [c["id"] for c in data.get("data", []) if _is_testing_campaign(c.get("name", ""))]
        url = data.get("paging", {}).get("next")

    actions: list[FastAction] = []
    for cid in campaigns:
        url = f"{API_BASE}/{cid}/ads"
        params = {"access_token": config.meta_access_token, "fields": "id,name,status,adset{name}", "limit": 500,
                  "filtering": '[{"field":"effective_status","operator":"IN","value":["PAUSED","ADSET_PAUSED"]}]'}
        first = True
        while url:
            data = _http_get_json(config, url, params if first else None)
            first = False
            for a in data.get("data", []):
                name = a.get("name", "")
                if a.get("status") != "PAUSED" or TAG_PAUSE.strip(" -") not in name:
                    continue
                adset = (a.get("adset") or {}).get("name", "")
                act = FastAction(a["id"], name, adset, "restart", "restarted", "second chance after a fast pause")
                ok, err = _update_ad_status(config, a["id"], "ACTIVE")
                if not ok:
                    act.action, act.reason = "failed", f"restart failed: {err}"
                else:
                    renamed, rerr = _rename(config, a["id"], name.replace(TAG_PAUSE, "") + TAG_SECOND)
                    if not renamed:
                        act.action, act.reason = "restarted (rename failed)", rerr
                logger.info(f"Fast testing midnight: {act.action} {a['id']} ({name})")
                actions.append(act)
            url = data.get("paging", {}).get("next")
    return actions


def send_fast_testing_report(actions: list[FastAction], config: Config, title: str = "⚡ Fast testing") -> bool:
    if not actions:
        return True
    mode = "LIVE" if FAST_TESTING_LIVE else "PREVIEW — nothing changed"
    groups = [
        ("off", "*⛔ 2nd fail — OFF FAST*"),
        ("strike", "*⏸️ Strike 1 — paused, back tomorrow on a 2nd chance*" if FAST_TESTING_LIVE
                   else "*⏸️ Would pause (strike 1)*"),
        ("winner", "*🌱 Early winner — consider raising the budget*"),
        ("restart", "*🔁 Second chance — restarted for today*"),
    ]
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"{title} — {len(actions)}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": (
            f"*[{mode}]* TESTING ads since launch. Kill: ${G1_SPEND:.0f} & 0 ATC │ ${G2_SPEND:.0f} & >${G2_CPA:.0f}/ATC │ "
            f"${G3_SPEND:.0f} & >${G3_CPA:.0f}/ATC or CTR>{CLICKBAIT_CTR:g}% (LED ${G1_SPEND_LED:.0f}/${G2_SPEND_LED:.0f}/"
            f"${G3_SPEND_LED:.0f}, >${G2_CPA_LED:.0f}/>${G3_CPA_LED:.0f}). Purchase at ROAS ≥{PROTECT_ROAS:g} protects. "
            f"Winner: ≥${WIN_SPEND:.0f}, ≥{WIN_ATCS} ATC, ≤${WIN_CPA:.0f}/ATC (LED ${WIN_CPA_LED:.0f}), CTR ≤{WIN_CTR:g}%.")}]},
    ]
    for kind, heading in groups:
        group = [a for a in actions if a.kind == kind]
        if not group:
            continue
        lines = [f"• *{a.ad_name}* — `{a.adset_name}` │ {a.reason}"
                 + ("" if a.action in ("paused", "would_pause", "alert", "restarted") else f" _({a.action})_")
                 for a in group[:20]]
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": heading + "\n" + "\n".join(lines)}})
    try:
        return requests.post(config.slack_webhook_url, json={"blocks": blocks}, timeout=10).ok
    except requests.RequestException as e:
        logger.error(f"Failed to send fast testing report: {e}")
        return False
