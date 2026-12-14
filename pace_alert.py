"""
Pace alert. Hourly, 5am-10pm Melbourne. Alert only, changes nothing.

Fires when the WHOLE ACCOUNT has spent at least 2x what it usually has by this hour
(median of the last 7 days, same hour) AND is at least $500 ahead of usual: the
catch-up / runaway spend that follows a Meta outage. At most one alert a day.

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
BASELINE_DAYS = 7
FIRST_HOUR, LAST_HOUR = 5, 22   # only check 5:00-22:59 Melbourne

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
    usual = statistics.median(sum(by_day[d][: hour + 1]) for d in past) if len(past) >= 4 else 0.0
    ratio = spent / usual if usual else 0.0
    fire = bool(usual) and spent >= PACE_MULT * usual and spent - usual >= PACE_MIN_AHEAD
    return {"time": now.strftime("%H:%M"), "spent_today": round(spent, 2), "usual_by_now": round(usual, 2),
            "ratio": round(ratio, 2), "baseline_days": len(past), "alert": fire}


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
    if not PACE_ALERT_ENABLED or not (FIRST_HOUR <= now.hour <= LAST_HOUR) or _last_alert_day[0] == now.date():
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
    text = (f"⚡ *Spend running fast* — ${p['spent_today']:,.0f} spent by {p['time']}, "
            f"usually ${p['usual_by_now']:,.0f} by now ({p['ratio']:.1f}x).\n"
            + "\n".join(lines)
            + "\n_Alert only, nothing paused. If it's catch-up after an outage, ask Claude to pause everything._")
    try:
        requests.post(config.slack_webhook_url, json={"text": text}, timeout=10)
    except requests.RequestException as e:
        logger.error(f"Pace alert Slack post failed: {e}")
    return p
