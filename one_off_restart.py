"""
One-off: switch back on the 6 campaigns paused at 9:18pm on 14 Dec 2026 during the Meta outage
(to avoid catch-up spend). Runs first in the 12:05am job, on 15 Dec only. It is a backup for the
12:01am restart: a campaign that is already on, or that is no longer plain PAUSED, is left alone.
Safe to delete after 15 Dec.
"""

import logging
import os
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

import requests

from main import _per_account_configs
from meta_api import API_BASE

logger = logging.getLogger(__name__)

RESTART_DAY = date(2026, 12, 15)
CAMPAIGNS = {
    "120250185317110296": "CBO | Big 4| LED Mask | 1.4",
    "120250124277970296": "CBO | BIG 4 | Winners | 1.4",
    "120249878618400296": "CBO | 🌎 ROW | Winners | $75",
    "120249806332070296": "ABO | 🌎 WW | Testing | $60",
    "120249793140480296": "CBO | BIG 4 | Winners | $60",
    "120249436736020296": "CBO | Big 4  | LED Mask | $100",
}


def run_one_off_campaign_restart() -> list[str]:
    if datetime.now(ZoneInfo("Australia/Melbourne")).date() != RESTART_DAY:
        return []
    token = _per_account_configs()[0].meta_access_token
    lines = []
    for cid, name in CAMPAIGNS.items():
        result = "failed"
        for attempt in range(4):
            try:
                cur = requests.get(f"{API_BASE}/{cid}", params={"fields": "status", "access_token": token},
                                   timeout=60).json()
                status = cur.get("status")
                if status == "ACTIVE":
                    result = "already on"
                    break
                if status != "PAUSED":
                    result = f"left alone (status {status or cur.get('error', {}).get('message', '?')})"
                    if status:
                        break
                    raise RuntimeError(result)
                r = requests.post(f"{API_BASE}/{cid}", data={"status": "ACTIVE", "access_token": token}, timeout=60)
                if r.ok:
                    result = "switched on"
                    break
                result = f"failed ({r.status_code}: {r.text[:120]})"
            except Exception as e:
                result = f"failed ({type(e).__name__}: {str(e)[:120]})"
            if attempt < 3:
                time.sleep(30 * (attempt + 1))
        logger.info(f"One-off campaign restart: {name} — {result}")
        lines.append(f"• {name} — {result}")
    webhook = os.environ.get("SLACK_WEBHOOK_URL")
    if webhook:
        try:
            requests.post(webhook, json={"text": "▶️ *Campaigns paused for the Meta outage — midnight restart*\n"
                                                 + "\n".join(lines)}, timeout=10)
        except requests.RequestException:
            pass
    return lines
