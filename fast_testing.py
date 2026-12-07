"""
Fast testing loop. Hourly (server.FAST_TESTING_INTERVAL), TESTING campaigns only.

Judges each ACTIVE testing AD and AD SET on its numbers SINCE LAUNCH (launched
in the last 7 days), not the calendar day, and acts as soon as it shows its hand.
Ad set level catches spend spread thin across several ads (e.g. $100 over 5 ads
for 4 ATCs, where no single ad reaches a gate).
Purchases report late, so they are only used to PROTECT, never to kill.

BAR = cost per add-to-cart that still makes 1.5 ROAS, recalculated daily from
the account's last 14 days, LED and MIK/GHK separately (see refresh_bar).
At a $7 bar ($11 LED) the gates come out at the old static numbers.

KILL GATES — same for ads and ad sets:
  1. spend >= 4x bar and 0 add-to-carts                    ($28 at a $7 bar)
  2. spend >= 8.5x bar and cost/ATC > 2.1x bar              ($60, >$15)
  3. spend >= 14x bar and cost/ATC > 1.4x bar,              ($98, >$10)
     or CTR > 4% with cost/ATC > the bar   (cheap curiosity clicks)
  Protected: a purchase with ROAS >= 1.0.
  Held (whole picture): a failure is ignored when the previous 3 complete days
  were good — spend >= $30 and either >= 3 ATCs at or under the bar with
  CTR <= 4%, or a purchase at ROAS >= 1.3.

STRIKES:
  1st fail -> paused, renamed "<name> - FAST PAUSE".
  12:05am  -> restarted, renamed "<name> - 2ND CHANCE"; from then on judged on
              TODAY's numbers (plus the 3-day hold above).
  2nd fail -> paused, renamed "<name> - OFF FAST" (OFF = never restarted).

EARLY WINNER alert (Slack only, nothing changed): ad with spend >= $50,
  >= 5 ATCs, cost/ATC <= the bar, CTR <= 4%, not already named WINNER.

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
FAST_TESTING_LIVE = True       # False = preview (Slack "would pause", nothing changes)
ADSET_GATES_ENABLED = True
LOOKBACK_DAYS = 7              # only ads / ad sets launched in the last 7 days are judged since launch

# ---- Dynamic bar ----------------------------------------------------------
# The "bar" is the cost per add-to-cart that still makes TARGET_ROAS, worked out
# daily from the whole account's last 14 days (all active campaigns), split
# LED vs everything else (MIK / GHK / PDRN):
#     bar = (revenue / add-to-carts) / TARGET_ROAS
# i.e. what an add-to-cart is currently worth, divided by the ROAS we need.
# It moves with AOV and cart-to-purchase rate, but stays tied to profit (a
# plain account average would drift worse whenever the whole account dips).
# Falls back to the static bars below with too little data, and is clamped to
# 0.6x-1.5x of them so a tracking glitch can't produce silly gates.
DYNAMIC_BAR_ENABLED = True
TARGET_ROAS = 1.5
BASELINE_DAYS = 14             # complete days, ending 2 days ago (late purchases)
BASELINE_MIN_ATCS = 150
STATIC_BAR = {"core": 7.0, "led": 11.0}
BAR_CLAMP = (0.6, 1.5)

# Every gate is a multiple of the bar (at bar $7 these are $28 / $60 & $15 / $98 & $10):
G1_SPEND_X = 4.0               # spend >= 4x bar with 0 ATCs (should have ~4 by now)
G2_SPEND_X, G2_CPA_X = 8.5, 2.1
G3_SPEND_X, G3_CPA_X = 14.0, 1.4
CLICKBAIT_CTR = 4.0
CLICKBAIT_CPA_X = 1.0
PROTECT_ROAS = 1.0             # >= 1 purchase and ROAS >= this -> never killed here
TODAY_PROTECT_ROAS = 1.10      # ...or a purchase today at ROAS >= this

HOLD_DAYS = 3                  # previous complete days checked before striking
HOLD_MIN_SPEND = 30.0
HOLD_MIN_ATCS = 3
HOLD_ROAS = 1.3

WIN_SPEND = 50.0
WIN_ATCS = 5
# winner bar = the bar itself
WIN_CTR = 4.0

TAG_PAUSE = " - FAST PAUSE"
TAG_SECOND = " - 2ND CHANCE"
TAG_OFF = " - OFF FAST"

_notified: dict[tuple[str, str], date] = {}   # (id, kind) -> day already posted (in memory)
_bar: dict[str, float] = dict(STATIC_BAR)      # current bars, set per account per run
_bar_info: dict[str, str] = {}
_bar_cache: dict[str, tuple[date, dict, dict]] = {}   # account -> (day, bars, info)


@dataclass
class FastAction:
    obj_id: str
    ad_name: str      # ad name, or the ad set name for ad set actions
    adset_name: str
    kind: str         # strike | off | winner | restart
    action: str       # paused | would_pause | alert | restarted | failed | ...
    reason: str
    level: str = "ad"   # ad | adset


def _is_led(*names: str) -> bool:
    return any("LED" in (n or "").upper() for n in names)


def _tagged(name: str, tag: str) -> bool:
    return tag.strip(" -") in name


def _metrics(m: dict) -> tuple[float, int, float, float, float]:
    spend, atcs = m.get("spend", 0.0), m.get("atcs", 0)
    cpa = spend / atcs if atcs else float("inf")
    ctr = m.get("clicks", 0) / m["impressions"] * 100 if m.get("impressions") else 0.0
    roas = m.get("revenue", 0.0) / spend if spend else 0.0
    return spend, atcs, cpa, ctr, roas


def _gates(led: bool) -> dict:
    b = _bar["led" if led else "core"]
    return {"bar": b, "g1": G1_SPEND_X * b, "g2": G2_SPEND_X * b, "c2": G2_CPA_X * b,
            "g3": G3_SPEND_X * b, "c3": G3_CPA_X * b, "cb": CLICKBAIT_CPA_X * b}


def refresh_bar(config: Config) -> dict[str, float]:
    """Set _bar for this account from the last 14 days (cached for the day)."""
    global _bar, _bar_info
    today = _today()
    cached = _bar_cache.get(config.meta_ad_account_id)
    if cached and cached[0] == today:
        _bar, _bar_info = dict(cached[1]), dict(cached[2])
        return _bar
    bars, info = dict(STATIC_BAR), {k: "static" for k in STATIC_BAR}
    if DYNAMIC_BAR_ENABLED:
        until = today - timedelta(days=2)
        try:
            rows = _fetch_daily(config, None, lambda _n: True, "all",
                                until - timedelta(days=BASELINE_DAYS - 1), until, active_only=True)
        except Exception as e:
            logger.error(f"Fast testing: baseline fetch failed, using static bars: {e}")
            rows = []
        tot = {"core": [0.0, 0.0, 0], "led": [0.0, 0.0, 0]}   # spend, revenue, atcs
        for r in rows:
            t = tot["led" if _is_led(r.get("ad_name"), r.get("adset_name"), r.get("campaign_name")) else "core"]
            t[0] += r["spend"]; t[1] += r["revenue"]; t[2] += r["atcs"]
        for k, (spend, rev, atcs) in tot.items():
            if atcs < BASELINE_MIN_ATCS or rev <= 0:
                info[k] = f"static (only {atcs} ATCs in {BASELINE_DAYS}d)"
                continue
            raw = rev / atcs / TARGET_ROAS
            lo, hi = STATIC_BAR[k] * BAR_CLAMP[0], STATIC_BAR[k] * BAR_CLAMP[1]
            bars[k] = round(min(max(raw, lo), hi), 2)
            info[k] = (f"${rev / atcs:.2f} revenue per ATC ÷ {TARGET_ROAS:g} = ${raw:.2f}"
                       + ("" if lo <= raw <= hi else f" (clamped to ${bars[k]:.2f})")
                       + f"; account avg ${spend / atcs:.2f}/ATC")
    _bar_cache[config.meta_ad_account_id] = (today, bars, info)
    _bar, _bar_info = dict(bars), dict(info)
    logger.info(f"Fast testing bars: {_bar} — {_bar_info}")
    return _bar


def _kill_reason(m: dict, led: bool) -> str | None:
    spend, atcs, cpa, ctr, roas = _metrics(m)
    if m.get("purchases", 0) >= 1 and roas >= PROTECT_ROAS:
        return None
    g = _gates(led)
    g1, g2, c2, g3, c3, cb = g["g1"], g["g2"], g["c2"], g["g3"], g["c3"], g["cb"]
    if spend >= g1 and atcs == 0:
        return f"${spend:.0f} spent, 0 ATCs (gate 1: ${g1:.0f})"
    if spend >= g2 and cpa > c2:
        return f"${spend:.0f} spent, {atcs} ATC at ${cpa:.2f}/ATC > ${c2:.0f} (gate 2)"
    if spend >= g3 and cpa > c3:
        return f"${spend:.0f} spent, {atcs} ATC at ${cpa:.2f}/ATC > ${c3:.0f} (gate 3)"
    if spend >= g3 and ctr > CLICKBAIT_CTR and cpa > cb:
        return f"${spend:.0f} spent, CTR {ctr:.1f}% > {CLICKBAIT_CTR:g}% with ${cpa:.2f}/ATC (clickbait)"
    return None


def _recent_good(m: dict | None, led: bool) -> str | None:
    """Previous complete days look good -> reason to hold off a strike."""
    if not m:
        return None
    spend, atcs, cpa, ctr, roas = _metrics(m)
    if spend < HOLD_MIN_SPEND:
        return None
    bar = _bar["led" if led else "core"]
    if atcs >= HOLD_MIN_ATCS and cpa <= bar and ctr <= WIN_CTR:
        return f"previous {HOLD_DAYS} days good: ${spend:.0f}, {atcs} ATC at ${cpa:.2f}/ATC"
    if m.get("purchases", 0) >= 1 and roas >= HOLD_ROAS:
        return f"previous {HOLD_DAYS} days good: ${spend:.0f} at ROAS {roas:.2f}"
    return None


def _win_reason(m: dict, led: bool) -> str | None:
    spend, atcs, cpa, ctr, roas = _metrics(m)
    bar = _bar["led" if led else "core"]
    if spend >= WIN_SPEND and atcs >= WIN_ATCS and cpa <= bar and ctr <= WIN_CTR:
        return (f"${spend:.0f} spent, {atcs} ATC at ${cpa:.2f}/ATC (bar ${bar:.0f}), CTR {ctr:.1f}%, "
                f"{m.get('purchases', 0)} purch, ROAS {roas:.2f}")
    return None


def _fetch_active_testing_ads(config: Config) -> list[dict]:
    url = f"{API_BASE}/{config.meta_ad_account_id}/ads"
    params = {
        "access_token": config.meta_access_token,
        "fields": "id,name,created_time,campaign{name},adset{id,name}",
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
                out.append({"id": row["id"], "name": row.get("name", ""), "created": row.get("created_time", ""),
                            "campaign": campaign, "adset_id": adset.get("id", ""), "adset": adset.get("name", "")})
        url = data.get("paging", {}).get("next")
    return out


def _launch_date(created: str) -> date | None:
    try:
        return datetime.fromisoformat(created).astimezone(AEST).date()
    except ValueError:
        return None


def _first_time(obj_id: str, kind: str, today: date) -> bool:
    if _notified.get((obj_id, kind)) == today:
        return False
    _notified[(obj_id, kind)] = today
    return True


def _judge(rows: list[dict], key: str, obj_id: str, name: str, launched: date | None,
           today: date, led: bool) -> tuple[str | None, bool, dict | None]:
    """Returns (kill reason or None, is_second_chance, window metrics)."""
    second = _tagged(name, TAG_SECOND)
    if second:
        window = [r for r in rows if r["date"] == today]
    else:
        if not launched or launched < today - timedelta(days=LOOKBACK_DAYS - 1):
            return None, False, None
        window = [r for r in rows if r["date"] >= launched]
    if not window:
        return None, second, None
    m = _aggregate(window, key)[obj_id]
    why = _kill_reason(m, led)
    if why:
        # A purchase today at ROAS >= 1.10 protects too (the ad set stop-loss restarts at that level).
        t = _aggregate([r for r in rows if r["date"] == today], key).get(obj_id)
        if t and t.get("purchases", 0) >= 1 and t["spend"] and t["revenue"] / t["spend"] >= TODAY_PROTECT_ROAS:
            why = None
    if why:
        prev = [r for r in rows if today - timedelta(days=HOLD_DAYS) <= r["date"] < today]
        held = _recent_good(_aggregate(prev, key).get(obj_id) if prev else None, led)
        if held:
            logger.info(f"Fast testing: held {obj_id} ({name}) — {why}; {held}")
            why = None
    return why, second, m


def _act(config: Config, obj_id: str, name: str, adset_name: str, why: str, second: bool,
         level: str, live: bool, today: date) -> FastAction | None:
    kind = "off" if second else "strike"
    act = FastAction(obj_id, name, adset_name, kind, "would_pause",
                     why + (" — today, on its 2nd chance" if second else ""), level)
    if live:
        ok, err = _update_ad_status(config, obj_id, "PAUSED")
        if not ok:
            act.action, act.reason = "failed", f"{act.reason} — pause failed: {err}"
        else:
            base = name.replace(TAG_SECOND, "").replace(TAG_PAUSE, "")
            new = base + (TAG_OFF if second else TAG_PAUSE)
            renamed, rerr = _rename(config, obj_id, new)
            act.action = "paused" if renamed else "paused (rename failed)"
            if not renamed:
                act.reason += f" — rename failed: {rerr}"
    elif not _first_time(obj_id, kind, today):
        return None
    logger.info(f"Fast testing: {act.action} {level} {obj_id} ({name}) — {act.reason}")
    return act


def run_fast_testing(config: Config, dry_run: bool = False) -> list[FastAction]:
    """Hourly. Returns only NEW actions/alerts (repeat previews are not re-posted)."""
    if not FAST_TESTING_ENABLED:
        return []
    live = FAST_TESTING_LIVE and not dry_run
    today = _today()
    refresh_bar(config)
    ads = _fetch_active_testing_ads(config)
    if not ads:
        return []
    rows = _fetch_daily(config, None, _is_testing_campaign, "testing",
                        today - timedelta(days=max(LOOKBACK_DAYS, HOLD_DAYS + 1) - 1), today, active_only=True)
    by_ad: dict[str, list[dict]] = {}
    by_adset: dict[str, list[dict]] = {}
    for r in rows:
        by_ad.setdefault(r["ad_id"], []).append(r)
        by_adset.setdefault(r["adset_id"], []).append(r)

    actions: list[FastAction] = []

    # Ad sets first: launch = earliest launch of its active ads.
    killed_adsets: set[str] = set()
    if ADSET_GATES_ENABLED:
        adsets: dict[str, dict] = {}
        for ad in ads:
            s = adsets.setdefault(ad["adset_id"], {"name": ad["adset"], "campaign": ad["campaign"], "launched": None})
            d = _launch_date(ad["created"])
            if d and (s["launched"] is None or d < s["launched"]):
                s["launched"] = d
        for adset_id, s in adsets.items():
            if not adset_id or any(t in s["name"].upper() for t in ("OFF", "RUN")):
                continue
            led = _is_led(s["name"], s["campaign"])
            why, second, _ = _judge(by_adset.get(adset_id, []), "adset_id", adset_id, s["name"],
                                    s["launched"], today, led)
            if why:
                killed_adsets.add(adset_id)
                act = _act(config, adset_id, s["name"], s["name"], why, second, "adset", live, today)
                if act:
                    actions.append(act)

    for ad in ads:
        name, adset = ad["name"], ad["adset"]
        if ad["adset_id"] in killed_adsets or any(t in (name + " " + adset).upper() for t in ("OFF", "RUN")):
            continue
        led = _is_led(name, adset, ad["campaign"])
        why, second, m = _judge(by_ad.get(ad["id"], []), "ad_id", ad["id"], name,
                                _launch_date(ad["created"]), today, led)
        if why:
            act = _act(config, ad["id"], name, adset, why, second, "ad", live, today)
            if act:
                actions.append(act)
            continue
        if m and "WINNER" not in name.upper():
            win = _win_reason(m, led)
            if win and _first_time(ad["id"], "winner", today):
                actions.append(FastAction(ad["id"], name, adset, "winner", "alert", win))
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


def run_fast_testing_midnight(config: Config, dry_run: bool = False) -> list[FastAction]:
    """12:05am: give yesterday's FAST PAUSE ads and ad sets their second chance."""
    if not (FAST_TESTING_ENABLED and FAST_TESTING_LIVE) or dry_run:
        return []
    actions: list[FastAction] = []
    for cid in _active_testing_campaigns(config):
        for edge, level in (("adsets", "adset"), ("ads", "ad")):
            url = f"{API_BASE}/{cid}/{edge}"
            fields = "id,name,status" + (",adset{name}" if edge == "ads" else "")
            params = {"access_token": config.meta_access_token, "fields": fields, "limit": 500,
                      "filtering": '[{"field":"effective_status","operator":"IN","value":["PAUSED","ADSET_PAUSED"]}]'}
            first = True
            while url:
                data = _http_get_json(config, url, params if first else None)
                first = False
                for o in data.get("data", []):
                    name = o.get("name", "")
                    if o.get("status") != "PAUSED" or not _tagged(name, TAG_PAUSE):
                        continue
                    adset = (o.get("adset") or {}).get("name", "") if edge == "ads" else name
                    act = FastAction(o["id"], name, adset, "restart", "restarted",
                                     "second chance after a fast pause", level)
                    ok, err = _update_ad_status(config, o["id"], "ACTIVE")
                    if not ok:
                        act.action, act.reason = "failed", f"restart failed: {err}"
                    else:
                        renamed, rerr = _rename(config, o["id"], name.replace(TAG_PAUSE, "") + TAG_SECOND)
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
    groups = [
        ("off", "*⛔ 2nd fail — OFF FAST*"),
        ("strike", "*⏸️ Strike 1 — paused, back tomorrow on a 2nd chance*" if FAST_TESTING_LIVE
                   else "*⏸️ Would pause (strike 1)*"),
        ("winner", "*🌱 Early winner — consider raising the budget*"),
        ("restart", "*🔁 Second chance — restarted for today*"),
    ]
    def gate_txt(label: str, led: bool) -> str:
        g = _gates(led)
        return (f"{label} bar ${g['bar']:.2f}/ATC → kill at ${g['g1']:.0f} & 0 ATC │ ${g['g2']:.0f} & >${g['c2']:.0f}/ATC │ "
                f"${g['g3']:.0f} & >${g['c3']:.0f}/ATC or CTR>{CLICKBAIT_CTR:g}% & >${g['cb']:.0f}")
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"{title} — {len(actions)}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": (
            f"*[{mode}]* TESTING ads & ad sets since launch. "
            f"Bars = account's last {BASELINE_DAYS}d revenue per ATC ÷ {TARGET_ROAS:g} ROAS.\n"
            f"{gate_txt('MIK/GHK', False)}\n{gate_txt('LED', True)}\n"
            f"Purchase at ROAS ≥{PROTECT_ROAS:g} protects; a good previous {HOLD_DAYS} days holds off a strike. "
            f"Winner: ≥${WIN_SPEND:.0f}, ≥{WIN_ATCS} ATC under the bar, CTR ≤{WIN_CTR:g}%.")}]},
    ]
    for kind, heading in groups:
        group = [a for a in actions if a.kind == kind]
        if not group:
            continue
        lines = []
        for a in group[:20]:
            label = f"🗂️ *{a.ad_name}* (whole ad set)" if a.level == "adset" else f"*{a.ad_name}* — `{a.adset_name}`"
            note = "" if a.action in ("paused", "would_pause", "alert", "restarted") else f" _({a.action})_"
            lines.append(f"• {label} │ {a.reason}{note}")
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": heading + "\n" + "\n".join(lines)}})
    try:
        return requests.post(config.slack_webhook_url, json={"blocks": blocks}, timeout=10).ok
    except requests.RequestException as e:
        logger.error(f"Failed to send fast testing report: {e}")
        return False
