"""
Testing graduation report. Daily 1am Slack post, report only — changes nothing.

Lists every active TESTING ad set (launched in the last 21 days) that is PROVEN:
since launch it has spent >= 3.4x the account's cost per purchase (~$300) with 3+
purchases at ROAS >= 1.3 (same definition as fast_testing.is_proven, which
alerts the first time an ad set gets there). For each it names the top-spending
ad — the one to move by post ID.

Why this and not cart cost: in the 90-day backtest, cost per add-to-cart, CTR and
"Meta's pick" at ad level did not predict later ROAS; ad sets meeting this bar
went on to earn ~1.56 on their later spend.

Ad sets whose top ad is already named WINNER are left out (already moved).
Ad sets with OFF or RUN in the name are skipped.
"""

import logging
from dataclasses import dataclass

import requests

import fast_testing as ft
from config import Config

logger = logging.getLogger(__name__)

GRADUATION_REPORT_ENABLED = True


@dataclass
class GradRow:
    adset_name: str
    ad_name: str        # top-spending ad in the ad set
    share: float        # its share of the ad set's spend
    spend: float
    purchases: int
    roas: float
    days_live: int


def build_graduation(config: Config) -> list[GradRow]:
    today = ft._today()
    out: list[GradRow] = []
    for s in ft.adset_snapshots(config):
        m = s["m"]
        if not ft.is_proven(m, s["led"]) or "WINNER" in s["top_ad"].upper():
            continue
        out.append(GradRow(s["adset"], s["top_ad"], s["top_share"], m["spend"], int(m["purchases"]),
                           ft._roas(m), (today - s["launched"]).days + 1))
    out.sort(key=lambda r: -r.spend)
    return out


def send_graduation_report(rows: list[GradRow], config: Config) -> bool:
    if not rows:
        return True
    core, led = ft.thresholds(False), ft.thresholds(True)
    lines = [f"• `{r.adset_name}` │ ${r.spend:,.0f} in {r.days_live}d, {r.purchases} purch, ROAS {r.roas:.2f} — "
             f"top ad *{r.ad_name}* ({r.share:.0%} of spend)" for r in rows[:20]]
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"🎓 Testing graduation — {len(rows)} proven"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": (
            f"Since launch: {ft.PROVEN_PURCHASES}+ purchases at ROAS ≥{ft.PROVEN_ROAS:g} on ${core['check_spend']:.0f}+ "
            f"(LED ${led['check_spend']:.0f}+) = {ft.CHECK_SPEND_X:g}x the account's cost per purchase. "
            f"Move the top ad by post ID and keep the ad set running. Report only.")}]},
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}},
    ]
    try:
        return requests.post(config.slack_webhook_url, json={"blocks": blocks}, timeout=10).ok
    except requests.RequestException as e:
        logger.error(f"Failed to send graduation report: {e}")
        return False
