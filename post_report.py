"""
Scale post report. Daily 1am Slack post, report only — changes nothing.

Adds up EVERY copy of a post across the active scaling campaigns (TESTING
excluded) over the last 30 complete days. Two lists:

  DRAG          post spent >= $2,000 at ROAS < 1.0 and still has a copy running.
                (90-day replay at this line: 11 posts, and the $60k they went on
                 to spend earned 1.01; one good post would have been flagged.)
  WORTH COPYING post spent >= $500 at ROAS >= 1.3. New copies of posts like this
                were the only ones that paid (1.32); copies of posts with no track
                record earned 1.01 and copies of posts under 1.0 earned 0.84.

Why post level: a single ad's short-run ROAS does not predict its next days,
but a post's combined numbers at this volume do.
"""

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta

import requests

from cbo_export import _paged
from config import Config
from meta_api import API_BASE
from stop_loss import _is_testing_campaign
from testing_ad_rules import _fetch_daily, _today

logger = logging.getLogger(__name__)

POST_REPORT_ENABLED = True
WINDOW_DAYS = 30
DRAG_SPEND = 2000.0
DRAG_ROAS = 1.0
COPY_SPEND = 500.0
COPY_ROAS = 1.3
# The "worth copying" list is left out of Slack: those posts are already in scaling.
# Slack only gets a post when something is dragging. (/post-report still returns both.)
SHOW_WORTH_COPYING = False


@dataclass
class PostRow:
    post_id: str
    name: str            # name of the copy that spent the most
    spend: float
    revenue: float
    purchases: int
    copies: int          # copies with spend in the window
    active_copies: int
    campaigns: int

    @property
    def roas(self) -> float:
        return self.revenue / self.spend if self.spend else 0.0


def build_post_report(config: Config) -> dict[str, list[PostRow]]:
    until = _today() - timedelta(days=1)
    since = until - timedelta(days=WINDOW_DAYS - 1)

    campaigns = {c["id"]: c.get("name", "") for c in _paged(config, f"{API_BASE}/{config.meta_ad_account_id}/campaigns", {
        "access_token": config.meta_access_token, "fields": "id,name", "limit": 500,
        "filtering": '[{"field":"effective_status","operator":"IN","value":["ACTIVE"]}]',
    }) if not _is_testing_campaign(c.get("name", ""))}
    if not campaigns:
        return {"drag": [], "copy": []}

    ads: dict[str, dict] = {}
    for cid in campaigns:
        for a in _paged(config, f"{API_BASE}/{cid}/ads", {
            "access_token": config.meta_access_token,
            "fields": "id,name,effective_status,creative{effective_object_story_id}", "limit": 500,
            "filtering": '[{"field":"effective_status","operator":"IN","value":["ACTIVE","PAUSED","ADSET_PAUSED"]}]',
        }):
            ads[a["id"]] = {"name": a.get("name", ""), "active": a.get("effective_status") == "ACTIVE",
                            "post": (a.get("creative") or {}).get("effective_object_story_id", "")}

    rows, start = [], since
    while start <= until:                      # 15-day chunks keep each request small
        end = min(start + timedelta(days=14), until)
        rows += _fetch_daily(config, None, lambda n: not _is_testing_campaign(n), "scale", start, end, active_only=True)
        start = end + timedelta(days=1)

    per_ad: dict[str, dict] = defaultdict(lambda: {"spend": 0.0, "revenue": 0.0, "purchases": 0, "campaign": ""})
    for r in rows:
        if r["campaign_id"] not in campaigns or r["ad_id"] not in ads:
            continue
        t = per_ad[r["ad_id"]]
        t["spend"] += r["spend"]
        t["revenue"] += r["revenue"]
        t["purchases"] += r["purchases"]
        t["campaign"] = r["campaign_id"]

    posts: dict[str, dict] = defaultdict(lambda: {"spend": 0.0, "revenue": 0.0, "purchases": 0, "copies": 0,
                                                  "campaigns": set(), "top": ("", 0.0)})
    for ad_id, t in per_ad.items():
        post = ads[ad_id]["post"]
        if not post:
            continue
        p = posts[post]
        p["spend"] += t["spend"]
        p["revenue"] += t["revenue"]
        p["purchases"] += t["purchases"]
        p["copies"] += 1
        p["campaigns"].add(t["campaign"])
        if t["spend"] > p["top"][1]:
            p["top"] = (ads[ad_id]["name"], t["spend"])
    active = defaultdict(int)
    for a in ads.values():
        if a["active"] and a["post"]:
            active[a["post"]] += 1

    out = [PostRow(post, p["top"][0], p["spend"], p["revenue"], p["purchases"], p["copies"], active[post],
                   len(p["campaigns"])) for post, p in posts.items()]
    drag = sorted((r for r in out if r.spend >= DRAG_SPEND and r.roas < DRAG_ROAS and r.active_copies > 0),
                  key=lambda r: r.revenue - r.spend)
    copy = sorted((r for r in out if r.spend >= COPY_SPEND and r.roas >= COPY_ROAS), key=lambda r: -r.spend)
    logger.info(f"Post report: {len(out)} posts, {len(drag)} drag, {len(copy)} worth copying, {since}..{until}")
    return {"drag": drag, "copy": copy}


def send_post_report(report: dict[str, list[PostRow]], config: Config) -> bool:
    drag = report["drag"]
    copy = report["copy"] if SHOW_WORTH_COPYING else []
    if not drag and not copy:
        return True

    def line(r: PostRow) -> str:
        return (f"• *{r.name}* (post …{r.post_id[-8:]}) │ ${r.spend:,.0f} at ROAS {r.roas:.2f}, {r.purchases} purch │ "
                f"{r.copies} copies in {r.campaigns} campaigns, {r.active_copies} still on")

    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"📌 Scale posts — {len(drag)} dragging"
                                                    + (f", {len(copy)} worth copying" if SHOW_WORTH_COPYING else "")}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": (
            f"All copies of each post added together, active scaling campaigns, last {WINDOW_DAYS} days. "
            f"Drag = ${DRAG_SPEND:,.0f}+ at ROAS < {DRAG_ROAS:g} with a copy still running. "
            + (f"Worth copying = ${COPY_SPEND:,.0f}+ at ROAS ≥ {COPY_ROAS:g}. " if SHOW_WORTH_COPYING else "")
            + "Report only.")}]},
    ]
    if drag:
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
                       "text": "*🪨 Dragging — consider turning the remaining copies off*\n" + "\n".join(line(r) for r in drag[:12])}})
    if copy:
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
                       "text": "*✅ Worth copying — proven across their copies*\n" + "\n".join(line(r) for r in copy[:12])}})
    try:
        return requests.post(config.slack_webhook_url, json={"blocks": blocks}, timeout=10).ok
    except requests.RequestException as e:
        logger.error(f"Failed to send post report: {e}")
        return False
