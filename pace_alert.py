"""
Pace alert. Hourly, around the clock. Alert only, changes nothing. At most one alert a day.

Fires on either (WHOLE ACCOUNT, "usual" = median of the last 7 days at the same hours):
  BURST  the last 3 complete hours spent >= 2.5x usual for those hours and $500+ more.
         Catch-up after a Meta outage: Dec 15 4-9am spent ~$3.5k in 5 hours at 0.61 ROAS;
         the since-midnight check below peaked at 1.65x and stayed quiet. 38-day replay:
         fires on ~7 of 34 days; bursts overall ran ~account average (1.36 vs 1.23), so it
         is an alert for a person to judge, not a pause.
  PACE   spent since midnight >= 2x usual by this hour and $500+ more (5am onwards).

Why account level and this line (28-day hourly replay, Nov 9 - Dec 6):
  * Per-campaign "spent 1-1.5x a normal day" lines fired on 18-21 of 28 days: budgets
    were rising, so it was noise.
  * Account 2x-by-this-hour & $500+ ahead fired on 1 of 24 days (Black Friday morning).
  * Pausing automatically was NOT built: spend past a campaign's normal day ran at
    1.32-1.52 ROAS in that window, so a pause would have cut profitable spend. The alert
    lets a person decide (e.g. ask Claude to pause everything).
"""

import json
import logging
import statistics
from collections import defaultdict
from datetime import datetime, timedelta

import requests

from config import Config
from meta_api import API_BASE
from midnight_restart import AEST

logger = logging.getLogger(__name__)

PACE_ALERT_ENABLED = True
PACE_MULT = 2.0          # spend so far >= 2x usual-by-this-hour ...
PACE_MIN_AHEAD = 500.0   # ... and at least $500 more than usual-by-this-hour
PACE_FIRST_HOUR = 5      # since-midnight check from 5am (earlier hours are too small to judge)
BURST_HOURS = 3          # last 3 complete hours ...
BURST_MULT = 2.5         # ... >= 2.5x usual for those hours ...
BURST_MIN_AHEAD = 500.0  # ... and $500+ more
BASELINE_DAYS = 7

_last_alert_day = [None]


def _get(config: Config, path: str, params: dict) -> list[dict]:
    """One attempt, no retries: this is a nice-to-have and must not add load when Meta is struggling."""
    rows, url, p = [], f"{API_BASE}/{path}", {**params, "access_token": config.meta_access_token, "limit": 500}
    while url:
        resp = requests.get(url, params=p, timeout=60)
        if not resp.ok:
            raise RuntimeError(f"Meta {resp.status_code}: {resp.text[:200]}")
        body = resp.json()
        rows += body.get("data", [])
        url, p = body.get("paging", {}).get("next"), None
    return rows


def check_pace(config: Config, now: datetime | None = None) -> dict:
    """Today's account spend so far vs usual by this hour. Read only."""
    now = now or datetime.now(AEST)
    today, hour = now.date(), now.hour
    since = today - timedelta(days=BASELINE_DAYS)
    hourly = _get(config, f"{config.meta_ad_account_id}/insights", {
        "fields": "spend",
        "time_range": json.dumps({"since": since.isoformat(), "until": today.isoformat()}),
        "time_increment": 1,
        "breakdowns": "hourly_stats_aggregated_by_advertiser_time_zone",
    })
    by_day: dict[str, list[float]] = defaultdict(lambda: [0.0] * 24)
    for r in hourly:
        h = int(r["hourly_stats_aggregated_by_advertiser_time_zone"][:2])
        by_day[r["date_start"]][h] += float(r.get("spend", 0) or 0)
    today_key = today.isoformat()
    spent = sum(by_day[today_key]) if today_key in by_day else 0.0
    past = [d for d in by_day if d != today_key]
    enough = len(past) >= 4
    usual = statistics.median(sum(by_day[d][: hour + 1]) for d in past) if enough else 0.0
    ratio = spent / usual if usual else 0.0
    pace = bool(usual) and hour >= PACE_FIRST_HOUR and spent >= PACE_MULT * usual and spent - usual >= PACE_MIN_AHEAD
    # Burst: the last 3 COMPLETE hours (the current hour is still filling in).
    hrs = [h for h in range(hour - BURST_HOURS, hour) if h >= 0]
    burst_spent = sum(by_day[today_key][h] for h in hrs) if today_key in by_day else 0.0
    burst_usual = statistics.median(sum(by_day[d][h] for h in hrs) for d in past) if enough and hrs else 0.0
    burst = (len(hrs) == BURST_HOURS and burst_usual > 0 and burst_spent >= BURST_MULT * burst_usual
             and burst_spent - burst_usual >= BURST_MIN_AHEAD)
    return {"time": now.strftime("%H:%M"), "spent_today": round(spent, 2), "usual_by_now": round(usual, 2),
            "ratio": round(ratio, 2),
            "burst_window": f"{hrs[0]:02d}:00-{hrs[-1] + 1:02d}:00" if hrs else "",
            "burst_spent": round(burst_spent, 2), "burst_usual": round(burst_usual, 2),
            "burst_ratio": round(burst_spent / burst_usual, 2) if burst_usual else 0.0,
            "baseline_days": len(past), "pace": pace, "burst": burst, "alert": pace or burst}


def _campaign_lines(config: Config) -> list[str]:
    rows = _get(config, f"{config.meta_ad_account_id}/insights",
                {"level": "campaign", "fields": "campaign_name,spend,action_values", "date_preset": "today"})
    out = []
    for r in sorted(rows, key=lambda r: -float(r.get("spend", 0) or 0))[:8]:
        spend = float(r.get("spend", 0) or 0)
        rev = sum(float(a["value"]) for a in r.get("action_values", []) if a["action_type"] == "purchase")
        out.append(f"• {r['campaign_name']} — ${spend:,.0f} (ROAS so far {rev / spend if spend else 0:.2f})")
    return out


def run_pace_alert(config: Config, now: datetime | None = None) -> dict | None:
    now = now or datetime.now(AEST)
    if not PACE_ALERT_ENABLED or _last_alert_day[0] == now.date():
        return None
    p = check_pace(config, now)
    logger.info(f"Pace check: {p}")
    if not p["alert"]:
        return p
    _last_alert_day[0] = now.date()
    try:
        lines = _campaign_lines(config)
    except Exception as e:
        lines = [f"(campaign breakdown unavailable: {e})"]
    head = (f"⚡ *Spend burst* — ${p['burst_spent']:,.0f} spent {p['burst_window']}, usually "
            f"${p['burst_usual']:,.0f} in those hours ({p['burst_ratio']:.1f}x). "
            if p["burst"] else "⚡ *Spend running fast* — ")
    text = (head + f"${p['spent_today']:,.0f} spent today by {p['time']}, "
            f"usually ${p['usual_by_now']:,.0f} by now ({p['ratio']:.1f}x).\n"
            + "\n".join(lines)
            + "\n_Alert only, nothing paused. If it's catch-up after an outage, ask Claude to pause everything._")
    try:
        requests.post(config.slack_webhook_url, json={"text": text}, timeout=10)
    except requests.RequestException as e:
        logger.error(f"Pace alert Slack post failed: {e}")
    return p
