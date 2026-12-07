"""
Testing graduation report. Daily Slack post, report only — changes nothing.

For every ACTIVE ad in a TESTING campaign, over the last 7 complete days:
  ready to graduate when
    - it took at least half of its adset's spend (Meta's pick), and
    - it has 5+ add-to-carts, and
    - cost per add-to-cart is under the dynamic bar (fast_testing.refresh_bar:
      account revenue per ATC ÷ 1.5, LED separate), and
    - link CTR is 4% or lower (higher-CTR ads drew cheap curiosity clicks
      and none of them beat 1.31 ROAS over 30 days)
  "watch" when it is Meta's pick but misses one of those bars — usually the
  ads that look like winners on spend but lose money.

Ads / adsets with OFF in the name are skipped, and so are ads already named
WINNER (already graduated). They still count toward their adset's spend, and
every pause / OFF rule still applies to them — this only affects the report.
"""

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta

import requests

from config import Config
from stop_loss import _is_testing_campaign
from testing_ad_rules import _aggregate, _fetch_daily, _today

logger = logging.getLogger(__name__)

GRADUATION_REPORT_ENABLED = True
MIN_SHARE = 0.5
MIN_ATCS = 5
MAX_CTR = 4.0                # % link CTR; above this = clickbait warning
MIN_SPEND = 30.0          # ignore ads that have barely started


@dataclass
class GradRow:
    ad_name: str
    adset_name: str
    spend: float
    share: float
    atcs: int
    cost_per_atc: float
    ctr: float
    purchases: int
    roas: float
    limit: float
    ready: bool
    why_not: str = ""


def _is_led(*names: str) -> bool:
    return any("LED" in n.upper() for n in names)


def build_graduation(config: Config) -> list[GradRow]:
    from fast_testing import refresh_bar
    bars = refresh_bar(config)          # same dynamic bars as the fast testing loop
    yesterday = _today() - timedelta(days=1)
    rows = _fetch_daily(config, None, _is_testing_campaign, "testing", yesterday - timedelta(days=6), yesterday,
                        active_only=True)
    ads = _aggregate(rows, "ad_id")
    adset_spend = defaultdict(float)
    for d in ads.values():
        adset_spend[d["meta"]["adset_id"]] += d["spend"]

    out: list[GradRow] = []
    for d in ads.values():
        meta = d["meta"]
        if "OFF" in (meta["ad_name"] + meta["adset_name"]).upper() or d["spend"] < MIN_SPEND:
            continue
        if "WINNER" in meta["ad_name"].upper():
            continue   # already graduated — not listed (still counts toward its adset's spend)
        share = d["spend"] / adset_spend[meta["adset_id"]] if adset_spend[meta["adset_id"]] else 0
        if share < MIN_SHARE:
            continue
        limit = bars["led"] if _is_led(meta["ad_name"], meta["adset_name"], meta["campaign_name"]) else bars["core"]
        cpa = d["spend"] / d["atcs"] if d["atcs"] else float("inf")
        ctr = d["clicks"] / d["impressions"] * 100 if d.get("impressions") else 0.0
        misses = []
        if d["atcs"] < MIN_ATCS:
            misses.append(f"only {d['atcs']} ATCs")
        if cpa >= limit:
            misses.append(f"cost/ATC over ${limit:.2f}")
        if ctr > MAX_CTR:
            misses.append(f"CTR {ctr:.1f}% > {MAX_CTR:g}% (clickbait)")
        out.append(GradRow(meta["ad_name"], meta["adset_name"], d["spend"], share, d["atcs"], cpa, ctr,
                           d["purchases"], d["revenue"] / d["spend"] if d["spend"] else 0, limit,
                           not misses, ", ".join(misses)))
    out.sort(key=lambda r: (not r.ready, -r.spend))
    return out


def _bar_now(k: str) -> float:
    from fast_testing import _bar
    return _bar[k]


def send_graduation_report(rows: list[GradRow], config: Config) -> bool:
    if not rows:
        return True

    def line(r: GradRow) -> str:
        cpa = f"${r.cost_per_atc:.2f}/ATC" if r.atcs else "0 ATCs"
        why = f" — _{r.why_not}_" if r.why_not else ""
        return (f"• *{r.ad_name}* — `{r.adset_name}` │ ${r.spend:,.0f} ({r.share:.0%} of adset), "
                f"{r.atcs} ATC, {cpa}, CTR {r.ctr:.1f}%, {r.purchases} purch, ROAS {r.roas:.2f}{why}")

    ready = [r for r in rows if r.ready]
    watch = [r for r in rows if not r.ready]
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"🎓 Testing graduation — {len(ready)} ready"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": (
            f"Last 7 complete days. Ready = ≥{MIN_SHARE:.0%} of its adset's spend, ≥{MIN_ATCS} ATCs, "
            f"cost/ATC under today's bar (MIK/GHK ${_bar_now('core'):.2f}, LED ${_bar_now('led'):.2f} — account revenue "
            f"per ATC ÷ 1.5), CTR ≤ {MAX_CTR:g}%. "
            f"Going into ROW? Aim for cost/ATC under ~$4. Report only.")}]},
    ]
    if ready:
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
                       "text": "*✅ Ready to move into a CBO*\n" + "\n".join(line(r) for r in ready[:15])}})
    if watch:
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
                       "text": "*⚠️ Meta's pick, but misses a bar — don't graduate yet*\n"
                               + "\n".join(line(r) for r in watch[:15])}})
    try:
        return requests.post(config.slack_webhook_url, json={"blocks": blocks}, timeout=10).ok
    except requests.RequestException as e:
        logger.error(f"Failed to send graduation report: {e}")
        return False
