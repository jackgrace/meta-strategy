"""
Fast testing loop. Hourly (server.FAST_TESTING_INTERVAL), TESTING campaigns only.

Rules chosen from a 90-day backtest (1,033 testing ads, 135 ad sets, $106k):
  * Nothing measured before ~$200 of AD SET spend predicts later ROAS — not cost
    per add-to-cart, CTR, CPC, checkouts or early ROAS — and nothing at AD level
    does at any spend (the copies in an ad set are the same creative; which one
    Meta picks is noise). Every cart-cost / early-ROAS kill rule tested would
    have cut ad sets that went on to earn 1.2-1.5 ROAS.
  * Two things did hold up, both at AD SET level, both on purchases:

TWO CHECKPOINTS per ad set, judged since launch (ad sets launched in the last 21 days):
  1. spend >= 3.4x CPA  (about $300 for MIK/GHK, about $400 for LED)
       ROAS < 0.3            -> OFF, "<name> - OFF LOW ROAS" ("- OFF NO SALES" with 0 purchases)
       3+ purchases, ROAS >= 1.3 -> PROVEN: Slack alert naming the top ad to move by post ID
       anything else         -> left running
  2. spend >= 11x CPA   (about $1,000 for MIK/GHK, about $1,300 for LED)
       ROAS < 0.8            -> OFF, "<name> - OFF LOW ROAS"
     (for the ad set that gets past $300 and cruises below break-even. $300 cannot tell
      0.6 from 1.1 — one purchase moves ROAS by ~0.3 — and a 0.8 line at $300-$600 would
      have cut Ag MIK GHK, which went on to earn 1.46; at $1,000 no good ad set was lost.)
  Kill side, hour-by-hour replay over 28 days: 8 ad sets stopped, the $3.0k they went
  on to spend earned 0.37 ROAS, no good ad set stopped. Proven side, 90 days: such ad
  sets went on to earn ~1.56; keep them running (9 of 21 were switched off within a week).

NO ad-level rules: replayed over 90 days, every ad-level kill (cart cost, 0 purchases,
low ROAS over 3/7/14 days) stopped ads that went on to earn the testing average or better.

CPA = the account's cost per purchase over the last 14 complete days, all active
campaigns, LED and MIK/GHK separately (refresh_cpa), so the checkpoint moves with it.

FADING (WEEK_*): $700+ ($900+ LED) over the last 7 COMPLETE days at ROAS < 1.2 -> OFF LOW ROAS,
at any age. The since-launch checkpoints can't see a test that opened well and then faded
(Soft-Pink MIK Kit Box: 2.04 over its first $395, then 1.00 over the next 7 days, still 1.24
since launch).

Skips ad sets carrying an OFF or RUN tag (has_tag). Promo copy such as "80% Off", "Offer" or
"lights-off" is not a tag.
FAST_TESTING_LIVE = False -> preview: Slack shows "would turn off", nothing changes.
"""

import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import requests

from config import Config
from meta_api import API_BASE
from midnight_restart import AEST, _http_get_json
from scale_retire import _rename
from stop_loss import _is_testing_campaign, _update_ad_status
from testing_ad_rules import _fetch_daily, _today

logger = logging.getLogger(__name__)

FAST_TESTING_ENABLED = True
FAST_TESTING_LIVE = True       # False = preview (Slack "would turn off", nothing changes)
LOOKBACK_DAYS = 21             # ad sets launched in the last 21 days are judged since launch

CHECK_SPEND_X = 3.4            # the checkpoint: x CPA (about $300 MIK/GHK, $400 LED)
KILL_ROAS = 0.3                # under this at the checkpoint -> OFF
LATE_SPEND_X = 11.0            # second checkpoint: x CPA (about $1,000 MIK/GHK, $1,300 LED)
LATE_KILL_ROAS = 0.8           # under this at the second checkpoint -> OFF
PROVEN_PURCHASES = 3
PROVEN_ROAS = 1.3
# Dry spell: an ad set past the first checkpoint that spent $300+ over the last 3 COMPLETE days
# with zero purchases -> OFF NO SALES. Catches a winner that has burned out, which the
# since-launch checks can't see (Husband Heist: $751 at 2.44, then $565 over 6 days, 0 sales,
# lifetime still 1.39). 70-day replay: fired 6 times, all on ad sets already dying, no winner
# lost; a $250 line would have cut DramaSketch just before it recovered. Applies to older ad
# sets too (it only needs the last 3 days).
DROUGHT_ENABLED = True
DROUGHT_DAYS = 3
DROUGHT_SPEND = 300.0

# Dynamic CPA (cost per purchase), recalculated daily from the account.
DYNAMIC_CPA_ENABLED = True
BASELINE_DAYS = 14
BASELINE_MIN_PURCHASES = 40
STATIC_CPA = {"core": 79.0, "led": 115.0}
CPA_CLAMP = (0.6, 1.5)         # of the static value, so a tracking glitch can't move the tiers far

# Fading: the last 7 complete days on their own. Replay over 193 testing ad sets (Sep 11 - Dec 26),
# on top of the rules above: 23 turned off, 2 good ones lost. A 1.4 line lost 4 and a 1.6 line 6
# for under 10% more spend avoided. Since Nov 5 it avoided $5.5k at 1.09.
WEEK_ENABLED = True
WEEK_DAYS = 7
WEEK_SPEND = {"core": 700.0, "led": 900.0}
WEEK_KILL_ROAS = 1.2

# A tag is OFF / RUN in capitals as its own word ("Week 39 OFF", "X - OFF LOW ROAS"), or after a
# spaced dash or as the last word in any case ("X - off", "X off"). A discount ("80% OFF", "$20 OFF") is copy, not a tag.
_TAG_RE = re.compile(r"(?<![A-Za-z])(?:OFF|RUN)(?![A-Za-z])|\s[-–—]\s*(?i:off|run)(?![A-Za-z])|\s(?i:off|run)\s*$")
_DISCOUNT_RE = re.compile(r"(?:%|[$£€]\s?\d+(?:\.\d+)?)\s*off(?![a-z])", re.I)

TAG_NO_SALES = " - OFF NO SALES"
TAG_LOW_ROAS = " - OFF LOW ROAS"
TAG_PAUSE = " - FAST PAUSE"    # left over from the earlier strike system; cleared at midnight

FIELDS = ("spend", "revenue", "purchases", "atcs", "clicks", "impressions")

_notified: dict[tuple[str, str], date] = {}
_cpa: dict[str, float] = dict(STATIC_CPA)
_cpa_info: dict[str, str] = {}
_cpa_cache: dict[str, tuple[date, dict, dict]] = {}


@dataclass
class FastAction:
    obj_id: str
    ad_name: str      # the ad set name (kept as ad_name for the callers)
    adset_name: str
    kind: str         # off | proven | restart
    action: str       # turned_off | would_turn_off | alert | restarted | failed | ...
    reason: str
    level: str = "adset"


def has_tag(name: str) -> bool:
    """True when the name carries a real OFF or RUN tag, ignoring words that merely contain the letters."""
    return bool(_TAG_RE.search(_DISCOUNT_RE.sub("", name or "")))


def _is_led(*names: str) -> bool:
    return any("LED" in (n or "").upper() for n in names)


def _zero() -> dict:
    return {f: 0.0 for f in FIELDS}


def _roas(m: dict) -> float:
    return m["revenue"] / m["spend"] if m["spend"] else 0.0


def refresh_cpa(config: Config) -> dict[str, float]:
    """Account cost per purchase, last 14 complete days, LED vs the rest (cached for the day)."""
    global _cpa, _cpa_info
    today = _today()
    cached = _cpa_cache.get(config.meta_ad_account_id)
    if cached and cached[0] == today:
        _cpa, _cpa_info = dict(cached[1]), dict(cached[2])
        return _cpa
    cpa = dict(STATIC_CPA)
    info = {k: f"static ${v:.0f}" for k, v in STATIC_CPA.items()}
    if DYNAMIC_CPA_ENABLED:
        until = today - timedelta(days=1)
        try:
            rows = _fetch_daily(config, None, lambda _n: True, "all",
                                until - timedelta(days=BASELINE_DAYS - 1), until, active_only=True)
        except Exception as e:
            logger.error(f"Fast testing: CPA fetch failed, using static values: {e}")
            rows = []
        tot = {"core": [0.0, 0.0, 0], "led": [0.0, 0.0, 0]}   # spend, revenue, purchases
        for r in rows:
            t = tot["led" if _is_led(r.get("ad_name"), r.get("adset_name"), r.get("campaign_name")) else "core"]
            t[0] += r["spend"]
            t[1] += r["revenue"]
            t[2] += r["purchases"]
        for k, (spend, rev, purch) in tot.items():
            if purch < BASELINE_MIN_PURCHASES or spend <= 0:
                info[k] = f"static ${STATIC_CPA[k]:.0f} (only {purch} purchases in {BASELINE_DAYS}d)"
                continue
            raw = spend / purch
            lo, hi = STATIC_CPA[k] * CPA_CLAMP[0], STATIC_CPA[k] * CPA_CLAMP[1]
            cpa[k] = round(min(max(raw, lo), hi), 2)
            info[k] = (f"${raw:.0f} per purchase (${spend:,.0f} / {purch:,} purchases, ROAS {rev / spend:.2f})"
                       + ("" if lo <= raw <= hi else f" — clamped to ${cpa[k]:.0f}"))
    _cpa_cache[config.meta_ad_account_id] = (today, cpa, info)
    _cpa, _cpa_info = dict(cpa), dict(info)
    logger.info(f"Fast testing CPA: {_cpa} — {_cpa_info}")
    return _cpa


def thresholds(led: bool) -> dict:
    c = _cpa["led" if led else "core"]
    return {"cpa": c, "check_spend": CHECK_SPEND_X * c, "late_spend": LATE_SPEND_X * c}


def kill_reason(m: dict, led: bool) -> tuple[str, str] | None:
    """(tag, reason) when an ad set reaches the checkpoint with ROAS under KILL_ROAS."""
    th = thresholds(led)
    limit, late = th["check_spend"], th["late_spend"]
    spend, purch = m["spend"], m["purchases"]
    if spend >= late and _roas(m) < LATE_KILL_ROAS and _roas(m) >= KILL_ROAS:
        return TAG_LOW_ROAS, (f"${spend:.0f} spent since launch, {int(purch)} purch, ROAS {_roas(m):.2f} < {LATE_KILL_ROAS:g} "
                              f"(second checkpoint ${late:.0f})")
    if spend < limit or _roas(m) >= KILL_ROAS:
        return None
    if purch == 0:
        return TAG_NO_SALES, f"${spend:.0f} spent since launch, 0 purchases (checkpoint ${limit:.0f})"
    return TAG_LOW_ROAS, (f"${spend:.0f} spent since launch, {int(purch)} purch, ROAS {_roas(m):.2f} < {KILL_ROAS:g} "
                          f"(checkpoint ${limit:.0f})")


def drought_reason(s: dict) -> tuple[str, str] | None:
    """(tag, reason) when an ad set past the first checkpoint has gone DROUGHT_DAYS days without a sale."""
    m, r = s["m"], s.get("recent") or _zero()
    if not DROUGHT_ENABLED or m["spend"] < thresholds(s["led"])["check_spend"]:
        return None
    if r["spend"] >= DROUGHT_SPEND and r["purchases"] == 0:
        life = "last 21 days" if s.get("old") else "since launch"
        return TAG_NO_SALES, (f"${r['spend']:.0f} over the last {DROUGHT_DAYS} days, 0 purchases "
                              f"({life} ${m['spend']:.0f}, {int(m['purchases'])} purch, ROAS {_roas(m):.2f})")
    return None


def week_reason(s: dict) -> tuple[str, str] | None:
    """(tag, reason) when the last WEEK_DAYS complete days alone are under WEEK_KILL_ROAS."""
    w = s.get("week") or _zero()
    if not WEEK_ENABLED or w["spend"] < WEEK_SPEND["led" if s["led"] else "core"] or _roas(w) >= WEEK_KILL_ROAS:
        return None
    m, life = s["m"], "last 21 days" if s.get("old") else "since launch"
    return TAG_LOW_ROAS, (f"${w['spend']:.0f} over the last {WEEK_DAYS} days at ROAS {_roas(w):.2f} < {WEEK_KILL_ROAS:g} "
                          f"({life} ${m['spend']:.0f}, {int(m['purchases'])} purch, ROAS {_roas(m):.2f})")


def is_proven(m: dict, led: bool) -> bool:
    return (m["spend"] >= thresholds(led)["check_spend"] and m["purchases"] >= PROVEN_PURCHASES
            and _roas(m) >= PROVEN_ROAS)


def _fetch_active_testing_ads(config: Config) -> list[dict]:
    url = f"{API_BASE}/{config.meta_ad_account_id}/ads"
    params = {
        "access_token": config.meta_access_token,
        "fields": "id,name,campaign{name},adset{id,name,created_time}",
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
                adset = row.get("adset") or {}
                out.append({"id": row["id"], "name": row.get("name", ""), "campaign": campaign,
                            "adset_id": adset.get("id", ""), "adset": adset.get("name", ""),
                            "adset_created": adset.get("created_time", "")})
        url = data.get("paging", {}).get("next")
    return out


def _launch_date(created: str) -> date | None:
    try:
        return datetime.fromisoformat(created).astimezone(AEST).date()
    except ValueError:
        return None


def _testing_rows(config: Config, since: date, until: date) -> list[dict]:
    """Daily rows for TESTING campaigns only, filtered at Meta instead of pulling the whole account.
    Asked in both cases in case the name filter is case-sensitive; duplicates are dropped."""
    by_key: dict[tuple, dict] = {}
    for kw in ("Testing", "TESTING"):
        for r in _fetch_daily(config, kw, _is_testing_campaign, "testing", since, until, active_only=True):
            by_key[(r["ad_id"], r["date"])] = r
    if not by_key:      # name filter matched nothing: fall back to the whole account, filtered here
        return _fetch_daily(config, None, _is_testing_campaign, "testing", since, until, active_only=True)
    return list(by_key.values())


def adset_snapshots(config: Config, include_old: bool = False) -> list[dict]:
    """Every active testing ad set launched in the last 21 days, with since-launch totals and its top ad.
    include_old=True also returns older ad sets (flagged "old": their totals cover only 21 days), and
    every snapshot carries "recent" and "week": totals for the last DROUGHT_DAYS / WEEK_DAYS complete days."""
    today = _today()
    refresh_cpa(config)
    ads = _fetch_active_testing_ads(config)
    if not ads:
        return []
    rows = _testing_rows(config, today - timedelta(days=LOOKBACK_DAYS - 1), today)
    totals: dict[str, dict] = defaultdict(_zero)
    recent: dict[str, dict] = defaultdict(_zero)
    week: dict[str, dict] = defaultdict(_zero)
    recent_from = today - timedelta(days=DROUGHT_DAYS)
    week_from = today - timedelta(days=WEEK_DAYS)
    by_ad: dict[str, dict[str, dict]] = defaultdict(lambda: defaultdict(lambda: {"spend": 0.0, "name": ""}))
    for r in rows:
        t = totals[r["adset_id"]]
        for f in FIELDS:
            t[f] += r.get(f, 0)
        if recent_from <= r["date"] < today:          # complete days only
            for f in FIELDS:
                recent[r["adset_id"]][f] += r.get(f, 0)
        if week_from <= r["date"] < today:
            for f in FIELDS:
                week[r["adset_id"]][f] += r.get(f, 0)
        a = by_ad[r["adset_id"]][r["ad_id"]]
        a["spend"] += r["spend"]
        a["name"] = r["ad_name"]

    out, seen = [], set()
    for ad in ads:
        sid = ad["adset_id"]
        if not sid or sid in seen:
            continue
        seen.add(sid)
        if has_tag(ad["adset"]):
            continue
        launched = _launch_date(ad["adset_created"])
        old = not launched or launched < today - timedelta(days=LOOKBACK_DAYS - 1)
        if old and not include_old:
            continue                  # older ad sets: since-launch totals would be incomplete
        m = totals.get(sid)
        if not m or m["spend"] <= 0:
            continue
        top = max(by_ad[sid].values(), key=lambda a: a["spend"], default={"spend": 0.0, "name": ""})
        out.append({"adset_id": sid, "adset": ad["adset"], "campaign": ad["campaign"], "launched": launched,
                    "led": _is_led(ad["adset"], ad["campaign"]), "m": m, "old": old, "recent": recent[sid], "week": week[sid],
                    "top_ad": top["name"], "top_share": top["spend"] / m["spend"] if m["spend"] else 0.0})
    return out


def _first_time(obj_id: str, kind: str, today: date | None) -> bool:
    """today=None: once per process (proven alerts); otherwise once per day (previews)."""
    key = (obj_id, kind)
    if key in _notified and (today is None or _notified[key] == today):
        return False
    _notified[key] = today or _today()
    return True


def run_fast_testing(config: Config, dry_run: bool = False) -> list[FastAction]:
    """Hourly. Returns only NEW actions/alerts."""
    if not FAST_TESTING_ENABLED:
        return []
    live = FAST_TESTING_LIVE and not dry_run
    today = _today()
    actions: list[FastAction] = []
    for s in adset_snapshots(config, include_old=DROUGHT_ENABLED or WEEK_ENABLED):
        m, led, sid, name = s["m"], s["led"], s["adset_id"], s["adset"]
        kill = (None if s["old"] else kill_reason(m, led)) or week_reason(s) or drought_reason(s)
        if kill:
            tag, why = kill
            act = FastAction(sid, name, name, "off", "would_turn_off", why)
            if live:
                ok, err = _update_ad_status(config, sid, "PAUSED")
                if not ok:
                    act.action, act.reason = "failed", f"{why} — pause failed: {err}"
                else:
                    renamed, rerr = _rename(config, sid, name.replace(TAG_PAUSE, "") + tag)
                    act.action = "turned_off" if renamed else "turned_off (rename failed)"
                    if not renamed:
                        act.reason += f" — rename failed: {rerr}"
            elif not _first_time(sid, "off", today):
                continue
            logger.info(f"Fast testing: {act.action} ad set {sid} ({name}) — {act.reason}")
            actions.append(act)
        elif not s["old"] and is_proven(m, led) and "WINNER" not in s["top_ad"].upper() and _first_time(sid, "proven", None):
            actions.append(FastAction(sid, name, name, "proven", "alert", (
                f"${m['spend']:.0f} spent, {int(m['purchases'])} purchases, ROAS {_roas(m):.2f} — "
                f"top ad *{s['top_ad']}* ({s['top_share']:.0%} of the spend)")))
    return actions


def _active_testing_campaigns(config: Config) -> list[str]:
    out, first = [], True
    url = f"{API_BASE}/{config.meta_ad_account_id}/campaigns"
    params = {"access_token": config.meta_access_token, "fields": "id,name", "limit": 500,
              "filtering": '[{"field":"effective_status","operator":"IN","value":["ACTIVE"]}]'}
    while url:
        data = _http_get_json(config, url, params if first else None)
        first = False
        out += [c["id"] for c in data.get("data", []) if _is_testing_campaign(c.get("name", ""))]
        url = data.get("paging", {}).get("next")
    return out


def _lifetime(config: Config, object_id: str) -> dict:
    """Since-launch totals for one ad set (Meta's lifetime insights)."""
    data = _http_get_json(config, f"{API_BASE}/{object_id}/insights", {
        "access_token": config.meta_access_token, "fields": "spend,actions,action_values", "date_preset": "maximum"})
    m = _zero()
    for r in data.get("data", []):
        m["spend"] += float(r.get("spend", 0) or 0)
        m["revenue"] += sum(float(a.get("value", 0)) for a in r.get("action_values") or [] if a.get("action_type") == "purchase")
        m["purchases"] += sum(float(a.get("value", 0)) for a in r.get("actions") or [] if a.get("action_type") == "purchase")
    return m


def run_fast_testing_midnight(config: Config, dry_run: bool = False) -> list[FastAction]:
    """12:05am: clear leftovers of the earlier cart-cost strike system (tag " - FAST PAUSE").
    An ad set is restarted only if today's rules would keep it running; one that already
    fails a checkpoint stays off and is renamed with the matching OFF tag instead. Ads
    (no ad-level rules any more) are simply restarted. A no-op once none are left."""
    if not (FAST_TESTING_ENABLED and FAST_TESTING_LIVE) or dry_run:
        return []
    refresh_cpa(config)
    tag = TAG_PAUSE.strip(" -")
    actions: list[FastAction] = []
    for cid in _active_testing_campaigns(config):
        for edge in ("adsets", "ads"):
            url = f"{API_BASE}/{cid}/{edge}"
            params = {"access_token": config.meta_access_token, "fields": "id,name,status", "limit": 500,
                      "filtering": '[{"field":"effective_status","operator":"IN","value":["PAUSED","ADSET_PAUSED"]}]'}
            first = True
            while url:
                data = _http_get_json(config, url, params if first else None)
                first = False
                for o in data.get("data", []):
                    name = o.get("name", "")
                    if o.get("status") != "PAUSED" or tag not in name or "OFF" in name.upper():
                        continue
                    level = "adset" if edge == "adsets" else "ad"
                    base = name.replace(TAG_PAUSE, "")
                    kill = None
                    if level == "adset":
                        try:
                            kill = kill_reason(_lifetime(config, o["id"]), _is_led(name))
                        except Exception as e:
                            logger.error(f"Fast testing midnight: lifetime check failed for {o['id']}, leaving it paused: {e}")
                            continue
                    if kill:
                        off_tag, why = kill
                        act = FastAction(o["id"], base, base, "off", "turned_off", why + " — left off at midnight", level)
                        renamed, rerr = _rename(config, o["id"], base + off_tag)
                        if not renamed:
                            act.action, act.reason = "turned_off (rename failed)", f"{act.reason} — {rerr}"
                    else:
                        act = FastAction(o["id"], base, base, "restart", "restarted", "cart-cost pause undone", level)
                        ok, err = _update_ad_status(config, o["id"], "ACTIVE")
                        if not ok:
                            act.action, act.reason = "failed", f"restart failed: {err}"
                        else:
                            renamed, rerr = _rename(config, o["id"], base)
                            if not renamed:
                                act.action, act.reason = "restarted (rename failed)", rerr
                    logger.info(f"Fast testing midnight: {act.action} {level} {o['id']} ({name})")
                    actions.append(act)
                url = data.get("paging", {}).get("next")
    return actions


def send_fast_testing_report(actions: list[FastAction], config: Config, title: str = "⚡ Fast testing") -> bool:
    if not actions:
        return True
    mode = "LIVE" if FAST_TESTING_LIVE else "PREVIEW — nothing changed"
    core, led = thresholds(False), thresholds(True)
    groups = [
        ("off", "*⛔ Ad set turned off*" if FAST_TESTING_LIVE else "*⛔ Would turn off (ad set)*"),
        ("proven", "*🏆 Proven — move the top ad by post ID, and keep this ad set running*"),
        ("restart", "*🔁 Restarted (earlier cart-cost pause undone)*"),
    ]
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"{title} — {len(actions)}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": (
            f"*[{mode}]* TESTING ad sets, since launch. Cost per purchase (last {BASELINE_DAYS}d): "
            f"MIK/GHK {_cpa_info.get('core', '')} │ LED {_cpa_info.get('led', '')}\n"
            f"Checkpoint ${core['check_spend']:.0f} (LED ${led['check_spend']:.0f}) = {CHECK_SPEND_X:g}x cost per purchase: "
            f"ROAS<{KILL_ROAS:g} → off │ {PROVEN_PURCHASES}+ purchases & ROAS ≥{PROVEN_ROAS:g} → proven │ otherwise keeps running. "
            f"Second checkpoint ${core['late_spend']:.0f} (LED ${led['late_spend']:.0f}): ROAS<{LATE_KILL_ROAS:g} → off. "
            + (f"Past the checkpoint, ${DROUGHT_SPEND:.0f}+ over the last {DROUGHT_DAYS} days with 0 purchases → off. "
               if DROUGHT_ENABLED else "")
            + (f"${WEEK_SPEND['core']:.0f}+ (LED ${WEEK_SPEND['led']:.0f}+) over the last {WEEK_DAYS} days at "
               f"ROAS<{WEEK_KILL_ROAS:g} → off. " if WEEK_ENABLED else "")
            + "Remove OFF from the name to bring one back.")}]},
    ]
    for kind, heading in groups:
        group = [a for a in actions if a.kind == kind]
        if not group:
            continue
        lines = []
        for a in group[:20]:
            note = "" if a.action in ("turned_off", "would_turn_off", "alert", "restarted") else f" _({a.action})_"
            lines.append(f"• *{a.ad_name}* │ {a.reason}{note}")
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": heading + "\n" + "\n".join(lines)}})
    try:
        return requests.post(config.slack_webhook_url, json={"blocks": blocks}, timeout=10).ok
    except requests.RequestException as e:
        logger.error(f"Failed to send fast testing report: {e}")
        return False
