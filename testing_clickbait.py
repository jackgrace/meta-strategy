"""
TESTING clickbait stop. Runs every 15 minutes on today's numbers.

Pause an ACTIVE ad in a TESTING campaign and rename it "<name> - OFF NO ATC" when:
  today spend > $40 & cost per ATC > $40 (0 ATCs counts) & 0 purchases today
Skips ads / adsets with OFF or RUN in the name.
"""

import logging
from dataclasses import dataclass

import requests

from config import Config
from meta_api import fetch_ad_statuses
from scale_retire import _rename
from stop_loss import _is_testing_campaign, _update_ad_status
from testing_ad_rules import _aggregate, _fetch_daily, _names, _today

logger = logging.getLogger(__name__)

# off: 90-day replay — ads it stops went on to earn 1.13 (testing average); cart cost does not predict ROAS.
TESTING_CLICKBAIT_ENABLED = False
CLICKBAIT_SPEND = 40.0
CLICKBAIT_COST_PER_ATC = 40.0


@dataclass
class ClickbaitAction:
    ad_id: str
    ad_name: str
    adset_name: str
    campaign_name: str
    spend: float
    atcs: int
    action: str   # would_pause | paused | paused (rename failed) | failed
    reason: str


def run_testing_clickbait(config: Config, dry_run: bool = False) -> list[ClickbaitAction]:
    if not TESTING_CLICKBAIT_ENABLED:
        return []
    today = _today()
    rows = _fetch_daily(config, None, _is_testing_campaign, "testing", today, today, active_only=True)
    ads = _aggregate(rows, "ad_id")
    flagged = {}
    for ad_id, d in ads.items():
        spend, atcs = d["spend"], d["atcs"]
        cpa = spend / atcs if atcs else float("inf")
        if spend > CLICKBAIT_SPEND and cpa > CLICKBAIT_COST_PER_ATC and d["purchases"] == 0:
            cpa_txt = f"${cpa:.2f}/ATC" if atcs else "0 ATCs"
            flagged[ad_id] = f"today ${spend:.2f} > ${CLICKBAIT_SPEND:.0f}, {cpa_txt}, 0 purchases"
    if not flagged:
        return []

    info = fetch_ad_statuses(config, ad_ids=set(flagged))
    actions: list[ClickbaitAction] = []
    for ad_id, why in flagged.items():
        d = ads[ad_id]
        name, adset_name, ok = _names(info.get(ad_id, {}), d["meta"])
        if not ok or info.get(ad_id, {}).get("status") != "ACTIVE":
            continue
        act = ClickbaitAction(ad_id, name, adset_name, d["meta"]["campaign_name"], d["spend"], d["atcs"],
                              "would_pause", why)
        if not dry_run:
            ok, err = _update_ad_status(config, ad_id, "PAUSED")
            if not ok:
                act.action, act.reason = "failed", f"{why} — pause failed: {err}"
            else:
                renamed, rerr = _rename(config, ad_id, f"{name} - OFF NO ATC")
                act.action = "paused" if renamed else "paused (rename failed)"
                if not renamed:
                    act.reason = f"{why} — rename failed: {rerr}"
        logger.info(f"Testing clickbait: {act.action} {ad_id} ({name}) — {act.reason}")
        actions.append(act)
    return actions


def send_clickbait_report(actions: list[ClickbaitAction], dry_run: bool, config: Config) -> bool:
    if not actions:
        return True
    mode = "DRY RUN" if dry_run else "LIVE"
    lines = [f"• *{a.ad_name}* — `{a.campaign_name}` / `{a.adset_name}` │ {a.reason}"
             + ("" if a.action in ("paused", "would_pause") else f" _({a.action})_") for a in actions[:20]]
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"🪤 Testing clickbait — {len(actions)}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": (
            f"*[{mode}]* TESTING ads, today: spend>${CLICKBAIT_SPEND:.0f}, cost/ATC>${CLICKBAIT_COST_PER_ATC:.0f} "
            f"(or 0 ATCs) and no purchases → paused + OFF NO ATC.")}]},
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}},
    ]
    try:
        return requests.post(config.slack_webhook_url, json={"blocks": blocks}, timeout=10).ok
    except requests.RequestException as e:
        logger.error(f"Failed to send clickbait report: {e}")
        return False
