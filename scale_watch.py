"""
Scale watch. Daily 1am Slack alert, ALERT ONLY: never pauses anything.

Flags a running scaling ad (every campaign except TESTING) when, on complete days,
  7-day spend >= $1,000  AND  7-day ROAS < 1.0  AND  14-day ROAS < 1.0.

Why this line (replay of scaling ads, 22 Sep - 22 Dec 2026, each ad once per rule):
  * It flagged 12 ads that went on to earn 0.88 over the next 14 days; none was a winner.
  * 7-day alone caught a winner; the 1.2 line, "CTR down 30%" and "losing copy while the
    same post wins elsewhere" all caught winners and flagged ads that went on to 1.13-1.46.
Why an alert and not a pause: automatic low-ROAS stops on scaling were removed on 23 Dec 2026
(story ads sell little themselves). The alert shows how the campaign does without the ad, so a
person can judge it on the campaign and not on the ad's own ROAS.

Posts only when an ad starts to meet the rule (it did not meet it the day before), so the same
ad is not repeated every night. Ads flagged earlier and still under are listed below it.
"""

import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta

import requests

from config import Config
from stop_loss import _is_testing_campaign
from testing_ad_rules import _fetch_daily, _today
from testing_cleanup import _fetch_active_ads

logger = logging.getLogger(__name__)

SCALE_WATCH_ENABLED = True
WATCH_SPEND_7D = 1000.0
WATCH_ROAS = 1.0            # both the 7-day and the 14-day ROAS must be under this
LONG_DAYS = 14


@dataclass
class WatchRow:
    ad_id: str
    name: str
    campaign: str
    spend_7d: float
    roas_7d: float
    roas_14d: float
    campaign_roas_7d: float
    rest_spend_7d: float
    rest_roas_7d: float
    new: bool


def _roas(spend: float, revenue: float) -> float:
    return revenue / spend if spend else 0.0


def _window(rows: list[dict], end: date, days: int) -> tuple[float, float]:
    since = end - timedelta(days=days - 1)
    hit = [r for r in rows if since <= r["date"] <= end]
    return sum(r["spend"] for r in hit), sum(r["revenue"] for r in hit)


def _meets(rows: list[dict], end: date) -> bool:
    s7, v7 = _window(rows, end, 7)
    s14, v14 = _window(rows, end, LONG_DAYS)
    return s7 >= WATCH_SPEND_7D and _roas(s7, v7) < WATCH_ROAS and _roas(s14, v14) < WATCH_ROAS


def build_scale_watch(config: Config) -> list[WatchRow]:
    """Running scaling ads that meet the rule today, newest first. Read only."""
    end = _today() - timedelta(days=1)          # complete days only
    rows = _fetch_daily(config, None, lambda n: not _is_testing_campaign(n), "all",
                        end - timedelta(days=LONG_DAYS), end, active_only=True)   # 1 extra day, for "new"
    running = {a["id"]: a for a in _fetch_active_ads(config)}
    by_ad: dict[str, list[dict]] = {}
    by_campaign: dict[str, list[dict]] = {}
    for r in rows:
        by_ad.setdefault(r["ad_id"], []).append(r)
        by_campaign.setdefault(r["campaign_id"], []).append(r)
    out = []
    for ad_id, ad_rows in by_ad.items():
        ad = running.get(ad_id)
        if not ad or re.search(r"\bRUN\b", ad["name"].upper()) or not _meets(ad_rows, end):
            continue
        s7, v7 = _window(ad_rows, end, 7)
        s14, v14 = _window(ad_rows, end, LONG_DAYS)
        cs, cv = _window(by_campaign[ad_rows[0]["campaign_id"]], end, 7)
        out.append(WatchRow(ad_id, ad["name"], ad["campaign_name"], s7, _roas(s7, v7), _roas(s14, v14),
                            _roas(cs, cv), cs - s7, _roas(cs - s7, cv - v7),
                            not _meets(ad_rows, end - timedelta(days=1))))
    out.sort(key=lambda r: (not r.new, -r.spend_7d))
    logger.info(f"Scale watch: {len(out)} ads meet the rule, {sum(r.new for r in out)} new")
    return out


def send_scale_watch(found: list[WatchRow], config: Config) -> bool:
    """Posts only when at least one ad is newly flagged."""
    new, old = [r for r in found if r.new], [r for r in found if not r.new]
    if not new:
        return True

    def line(r: WatchRow) -> str:
        rest = (f"the rest of the campaign did {r.rest_roas_7d:.2f} on ${r.rest_spend_7d:,.0f}"
                if r.rest_spend_7d >= 1 else "it was the only ad spending in its campaign")
        return (f"• *{r.name}* — {r.campaign}\n   7 days: ${r.spend_7d:,.0f} at {r.roas_7d:.2f} │ 14 days: {r.roas_14d:.2f}\n"
                f"   Campaign, 7 days: {r.campaign_roas_7d:.2f} overall; {rest}")

    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"👀 Scale watch — {len(new)} to look at"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": (
            f"Scaling ads with ${WATCH_SPEND_7D:,.0f}+ in 7 days and ROAS under {WATCH_ROAS:g} on both 7 and "
            f"{LONG_DAYS} days. *Alert only, nothing was paused.* Judge it on the campaign; if you pause it, leave it off.")}]},
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(line(r) for r in new[:10])}},
    ]
    if old:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "Flagged earlier, still under: " + ", ".join(
            f"{r.name} ({r.roas_7d:.2f})" for r in old[:10])}]})
    try:
        return requests.post(config.slack_webhook_url, json={"blocks": blocks}, timeout=10).ok
    except requests.RequestException as e:
        logger.error(f"Failed to send scale watch: {e}")
        return False
