"""
Intra-day stop-loss. Runs every 15 min.

Rules:
- SCALE adsets (today's metrics; also any campaign or adset with WINNERS in the name):
    stop:    ACTIVE + spend>$1000 & ROAS<0.8
    restart: PAUSED + spend>$1000 & ROAS>=0.8 (intra-day if ROAS improves)
    (skip adsets with OFF in name; midnight is the primary recovery path)
- TESTING adsets (today's metrics):
    early:   ACTIVE + spend>$50 & (0 ATCs+checkouts OR cost/ATC>$12)
             (protected if ATCs>=3 & CPA/ATC<$6)
    roas:    ACTIVE + spend>$100 & ROAS<1.4
    restart: PAUSED + spend>$50 & neither early nor roas check fires
- TESTING surf scaling (today's metrics, adsets at >= $250 budget):
    each time spend >= 50% of daily budget & ROAS >= 2.0 → double budget (cap $2000)
    (testing_surf.py resets budgets above $250 back to $250 at midnight)
- TESTING ads intra-day cull (today's metrics):
    fast:    ACTIVE + spend>$40 & (0 ATCs OR CPA/ATC>$8)
    late:    ACTIVE + spend>$80 & (ROAS<1.6 OR 0p)
    protect: ATCs>0 & CPA/ATC<$6; never pauses the last active ad in an adset
    (no intra-day restart — midnight restart brings culled ads back)
- TESTING ads (rolling 7d, cheap-ATC protected):
    stop:    ACTIVE + spend>$80 & (ROAS<1.6 OR 0p), skip if ATCs>0 & CPA/ATC<$6
             (unconditional — no spend/ROAS ceiling on cheap-ATC ads)
    restart: PAUSED + spend>$30 & ROAS>=1.6 & purchases>0
- CBO adsets (today's metrics):
    stop:    ACTIVE + spend>$1000 & ROAS<0.8
    restart: PAUSED + spend>$1000 & ROAS>=0.8
- SCALE + CBO ads (today's metrics, adset-gated):
    gate:    adset spend>$250 & adset ROAS<1.8
    ad gate: ad ROAS<1.8
    branch A: ad spend>$60 & ATCs>0 & CPA/ATC>$8 -> pause
    branch B: ad spend>$120 (any CPA/ATC) -> pause  (grace-then-cut)
    restart: PAUSED + adset ROAS>=1.6 & ad ROAS>=1.8  (adset hysteresis)
    (skip RUN/OFF in ad name, OFF in adset name)
- Highest Volume ads (today's metrics, campaign name contains HIGHEST VOLUME):
    pause:   ad spend>$100 & ROAS<1.2 & cost/ATC>$15 (0 ATCs counts)
    restart: PAUSED + spend>$100 & pause condition no longer holds (else midnight)
    (never last active ad; skip OFF/RUN)
- SCALE + CBO ad cost/ATC stop (today's metrics):
    A: ad spend>$50 & cost/ATC>$15 (0 ATCs counts) -> pause
    B: ad spend>$100 & ROAS<1.2 & cost/ATC>$10 -> pause
    C: ad spend>$150 & ROAS<1.2 -> pause
    restart: PAUSED + spend>$50 & no enabled SCALE/CBO ad rule would pause it
    (no OFF; never last active ad; skip OFF/RUN)
- SCALE + CBO ad bad day (today's metrics):
    pause:   ad spend>$200 & ad ROAS<1.2 & adset ROAS<1.5 (no OFF; midnight restart)
    (never last active ad; skip OFF/RUN)
- SCALE ad budget-hog (today's metrics, SCALE in campaign name):
    pause:   ad spend>$150 & >=40% of adset spend & ad ROAS<1.2 & adset ROAS<1.4
    (never last active ad; skip OFF/RUN; midnight restart brings it back)
- CBO ads (today's metrics, per adset-name keyword):
    MIK adsets: ad spend>$80  & ROAS<2.0 → pause / mirror restart
    LED adsets: ad spend>$130 & ROAS<2.0 → pause / mirror restart
    (skip RUN in ad name, OFF in ad or adset name)

Skips: adsets whose name contains OFF, ads whose name contains RUN.
"""

import logging
from zoneinfo import ZoneInfo
import time
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from collections import defaultdict

import requests

from meta_api import API_BASE, fetch_ad_statuses, fetch_adset_statuses
from config import Config

logger = logging.getLogger(__name__)

AEST = ZoneInfo("Australia/Melbourne")  # Meta account time zone; handles daylight saving

STOP_SPEND_THRESHOLD = 80.0
STOP_ROAS_THRESHOLD = 1.6
STOP_CPA_ATC_THRESHOLD = 10.0  # cost per ATC above this — expensive ATCs = pause

RESTART_ROAS_THRESHOLD = 1.6

# Adset-level stop-loss, every active campaign except TESTING (today's metrics).
#   Pause:   ACTIVE + spend > $300 & ROAS < 1.0
#   Restart: PAUSED + spend > $300 & ROAS >= 1.10 (recovered); otherwise the
#            midnight restart brings it back, unless the adset name has OFF.
# Non-CBO campaigns use these constants; CBO campaigns use the CBO_* ones
# below (same numbers, kept separate so they can be tuned apart).
# Flip SCALE_ADSET_ENABLED to False to pause the rule without deleting it.
SCALE_ADSET_ENABLED = False
SCALE_ADSET_SPEND_THRESHOLD = 300.0
SCALE_ADSET_ROAS_THRESHOLD = 1.0
# TESTING campaigns get the same rule with their own spend bar.
#   Pause:   ACTIVE + spend > $200 & ROAS < 1.0;  Restart: recovered to 1.10.
# Midnight restarts paused TESTING adsets too, unless the name has OFF.
# Off: it judges today's ROAS while late purchases are still arriving (median firing ~5:30pm),
# so live it fires more often, and on better ad sets, than the replay showed — and even in the
# replay the rest-of-day spend it cut earned 0.75. The fast_testing checkpoints ($300 / ROAS<0.3,
# $1,000 / ROAS<0.8, since launch) do this job with room for late purchases.
# Anything it paused before this change comes back at the midnight restart (no OFF in the name).
TESTING_ADSET_STOP_ENABLED = False
TESTING_ADSET_STOP_SPEND_THRESHOLD = 200.0
TESTING_ADSET_STOP_ROAS_THRESHOLD = 1.0
# TESTING second check: spend > $100 & ROAS < 1.0 & cost/ATC > $17 (0 ATCs
# counts as too expensive). Restart for testing uses the $100 bar.
# Cart version is OFF: hour-by-hour replay (28 days) — 25 of its 51 firings hit ad sets on day 1-2,
# before they had $300 of lifetime spend, around 11am; those ad sets went on to earn 1.24 (Static LED
# 2.16, Static New Products 2.41). Too early to judge, and cart cost does not predict ROAS.
TESTING_ADSET_ATC_ENABLED = False
TESTING_ADSET_ATC_SPEND_THRESHOLD = 100.0
TESTING_ADSET_ATC_COST_THRESHOLD = 17.0
# Same-day restart for any adset the stop-loss paused (CBO, TESTING, other):
# still over its spend bar and ROAS back to at least this. Higher than the
# pause bar so an adset hovering at 1.0 doesn't flick on and off.
ADSET_STOP_RESTART_ROAS = 1.10

# TESTING campaigns — adset-level rule (today's metrics).
#   Early kill: spend > $50 & (no funnel events OR cost/event > $12)
#     funnel event = ATC, or checkout if the adset has 0 ATCs (LPs that
#     skip the cart). Protected if ATCs >= 3 & CPA/ATC < $6.
#   ROAS check: spend > $100 & ROAS < 1.4
#   Restart:    PAUSED + spend > $50 & neither check above would pause it
TESTING_ADSET_ENABLED = False
TESTING_ADSET_EARLY_ENABLED = True
TESTING_ADSET_EARLY_SPEND = 50.0
TESTING_ADSET_EARLY_COST_PER_EVENT = 12.0
TESTING_ADSET_PROTECT_MIN_ATCS = 3
TESTING_ADSET_PROTECT_CPA_ATC = 6.0
TESTING_ADSET_CEILING_MIN_SPEND = 100.0
TESTING_ADSET_CEILING_BUDGET_SHARE = 0.0  # flat $100
TESTING_ADSET_ROAS = 1.4

# TESTING campaigns — ad-level intra-day cull (today's metrics). Culls the
# losers inside a testing adset so budget flows to the winner. Soft pause:
# midnight restart brings culled ads back for another day.
#   Fast cut:  ad spend > $40 & (0 ATCs OR CPA/ATC > $8)
#   Later cut: ad spend > $80 & (ROAS < 1.6 OR 0 purchases)
#   Protect:   ATCs > 0 & CPA/ATC < $6 -> never culled
#   Never pauses the last active ad in an adset (adset rule owns that call).
TESTING_AD_CULL_ENABLED = False
TESTING_AD_CULL_FAST_SPEND = 40.0
TESTING_AD_CULL_FAST_CPA_ATC = 8.0
TESTING_AD_CULL_LATE_SPEND = 80.0
TESTING_AD_CULL_LATE_ROAS = 1.6
TESTING_AD_CULL_CHEAP_ATC_PROTECT = 6.0

# TESTING surf scaling (intra-day). Each time an ACTIVE testing adset has
# spent 50% of its current daily budget at ROAS >= 2.0, double the budget
# (capped). Only adsets already at the $250 base surf, so $50 new tests are
# left alone. testing_surf.py resets anything above $250 back to $250 at
# midnight.
TESTING_SURF_ENABLED = False
TESTING_SURF_BASE_BUDGET = 250.0
TESTING_SURF_SPEND_SHARE = 0.5
TESTING_SURF_MIN_ROAS = 2.0
TESTING_SURF_MAX_BUDGET = 2000.0

# TESTING campaigns — ad-level rule (rolling 7d metrics)
# Flip TESTING_AD_7D_ENABLED to True to re-enable.
TESTING_AD_7D_ENABLED = False
TESTING_AD_SPEND_THRESHOLD_7D = 80.0
TESTING_AD_ROAS_THRESHOLD_7D = 1.6
# Unconditional protection: if CPA/ATC < $6 the ad keeps running
# regardless of spend or ROAS. Sub-$6 ATCs are strong enough audience
# signal that we let ASC keep testing conversion at its own pace.
TESTING_AD_CHEAP_ATC_PROTECT = 6.0

# CBO campaigns — adset-level rule (today's metrics). TESTING campaigns use
# the TESTING rule even when their name also contains CBO.
#   Pause:   ACTIVE + spend > $1000 & ROAS < 1.0
#   Restart: PAUSED + spend > $1000 & ROAS >= 1.10
# Flip CBO_ADSET_ENABLED to False to pause the rule without deleting it.
# Off: hour-by-hour replay (28 days) — at $1,000 / ROAS < 1.0 it fires around 11am on 8% of ad-set-days
# (purchases report late) and the same ad sets earned 1.33 the next day. Ad sets it paused come back
# at the midnight restart.
CBO_ADSET_ENABLED = False
CBO_ADSET_SPEND_THRESHOLD = 1000.0
CBO_ADSET_ROAS_THRESHOLD = 1.0

# CBO ad-level rules (today's metrics), keyed by adset-name keyword.
# Only ads whose parent adset name contains one of these keywords are
# evaluated; each keyword has its own spend threshold.
# Flip CBO_AD_INTRADAY_ENABLED to True to re-enable.
CBO_AD_INTRADAY_ENABLED = False
CBO_AD_ROAS_THRESHOLD = 2.0
CBO_AD_KEYWORD_SPEND_THRESHOLDS: dict[str, float] = {
    "MIK": 80.0,
    "LED": 130.0,
}

# SCALE/CBO ad-level intra-day rule (today's metrics).
# Ad in a SCALE or CBO campaign; parent adset not OFF; ad not RUN/OFF.
# Adset gate — the rule only fires inside an already-underperforming adset:
#   adset spend > $250  AND  adset ROAS < 1.8
# With the gate open, and ad ROAS < 1.8, one of two branches pauses:
#   A) Expensive-ATC branch:  ad spend > $60 & ATCs > 0 & CPA/ATC > $8
#   B) Grace-then-cut branch: ad spend > $120 (regardless of CPA/ATC)
# Restart mirror: PAUSED + adset ROAS >= 1.6 AND ad ROAS >= 1.8
# (adset side has 1.6/1.8 hysteresis to avoid flapping right at the pause line).
SCALE_CBO_AD_ENABLED = False
SCALE_CBO_AD_PRIMARY_ENABLED = False
SCALE_CBO_AD_ADSET_SPEND_GATE = 250.0    # adset spend gate (rule only fires above)
SCALE_CBO_AD_ADSET_ROAS_GATE = 1.8       # adset ROAS gate for PAUSE
SCALE_CBO_AD_ADSET_ROAS_RESTART = 1.6    # adset ROAS gate for RESTART (hysteresis)
SCALE_CBO_AD_ROAS_THRESHOLD = 1.8        # ad ROAS gate (ad ROAS >= this -> never pause)
SCALE_CBO_AD_SPEND_THRESHOLD = 60.0      # branch A spend floor
SCALE_CBO_AD_SPEND_THRESHOLD_GRACE = 120.0  # branch B spend floor (grace-then-cut)
SCALE_CBO_AD_CPA_ATC_THRESHOLD = 8.0     # branch A CPA/ATC threshold
SCALE_CBO_AD_CHEAP_CPC_PROTECT = 1.0     # legacy, unused by primary rule

# Spend-hog pause branch: cheap-click ad taking > 50% of an
# underperforming adset's spend. Fires even when the ad's own
# spend is under the $150 primary threshold.
#   Ad in SCALE/CBO campaign, ACTIVE, not RUN/OFF
#   Adset ROAS < 1.5
#   Ad spend / adset spend > 50%
#   Ad CPC (link) < $1
#   Ad ROAS < 1.6 OR (ATCs > 0 & CPA/ATC > $8)
#   → pause
SCALE_CBO_AD_SPEND_HOG_ENABLED = False
SCALE_CBO_AD_SPEND_HOG_MIN_SPEND = 50.0    # floor so tiny adsets aren't touched
SCALE_CBO_AD_SPEND_HOG_SHARE = 0.50
SCALE_CBO_AD_SPEND_HOG_CPC = 1.0
SCALE_CBO_AD_SPEND_HOG_ADSET_ROAS = 1.5

# SCALE ad budget-hog rule (today's metrics). Campaigns with SCALE in the
# name (incl. "SCALE | CBO"). Pauses an ad that is soaking up the adset's
# budget while both it and the adset lose money. Soft pause: midnight
# restart brings it back the next day.
#   ad spend > $150 & ad share of adset spend >= 40%
#   & ad ROAS < 1.2 & adset ROAS < 1.4 -> pause
#   never pauses the last active ad in an adset; skips OFF/RUN names
SCALE_AD_HOG_ENABLED = False  # moved to testing_ad_rules.py (with strikes)
SCALE_AD_HOG_MIN_SPEND = 150.0
SCALE_AD_HOG_SHARE = 0.4
SCALE_AD_HOG_AD_ROAS = 1.2
SCALE_AD_HOG_ADSET_ROAS = 1.4

# SCALE + CBO bad-day pause (today's metrics). Pauses an ad having a bad
# day inside a weak adset, without marking it OFF — midnight restart turns
# it back on so it gets another go. Repeated bad days are left to the 7d
# retire (scale_retire.py).
#   ad spend > $200 & ad ROAS < 1.2 & adset ROAS < 1.5 -> pause for today
#   never pauses the last active ad in an adset; skips OFF/RUN names
SCALE_AD_BAD_DAY_ENABLED = False
SCALE_AD_BAD_DAY_MIN_SPEND = 200.0
SCALE_AD_BAD_DAY_AD_ROAS = 1.2
SCALE_AD_BAD_DAY_ADSET_ROAS = 1.5

# SCALE + CBO ad cost-per-ATC stop (today's metrics). No OFF marker, so
# midnight restart gives paused ads another go the next day.
#   A: ad spend > $50  & cost/ATC > $15                -> pause
#   B: ad spend > $100 & ROAS < 1.2 & cost/ATC > $10   -> pause
#   C: ad spend > $150 & ROAS < 1.2 (any cost/ATC)     -> pause
#   0 ATCs counts as an expensive cost/ATC.
#   never pauses the last active ad in an adset; skips OFF/RUN names
SCALE_CBO_AD_ATC_ENABLED = False
SCALE_CBO_AD_ATC_A_SPEND = 50.0
SCALE_CBO_AD_ATC_A_MAX_CPA = 15.0
SCALE_CBO_AD_ATC_B_SPEND = 100.0
SCALE_CBO_AD_ATC_B_ROAS = 1.2
SCALE_CBO_AD_ATC_B_MAX_CPA = 10.0
SCALE_CBO_AD_ATC_C_SPEND = 150.0
SCALE_CBO_AD_ATC_C_ROAS = 1.2

# "Highest Volume" campaigns — ad-level rule (today's metrics).
#   Pause:   ad spend > $100 & ROAS < 1.2 & cost/ATC > $15 (0 ATCs counts)
#            ROAS >= 1.2 always keeps the ad on, whatever the cost/ATC.
#   Restart: PAUSED + spend > $100 & the pause condition no longer holds;
#            otherwise midnight restart (no OFF marker).
#   never pauses the last active ad in an adset; skips OFF/RUN names
HIGHEST_VOLUME_AD_ENABLED = False
HIGHEST_VOLUME_KEYWORD = "HIGHEST VOLUME"
HIGHEST_VOLUME_AD_SPEND = 100.0
HIGHEST_VOLUME_AD_ROAS = 1.2
HIGHEST_VOLUME_AD_MAX_CPA = 15.0


@dataclass
class StopLossAction:
    ad_id: str
    ad_name: str
    campaign_name: str
    adset_name: str
    action: str  # "would_pause" | "paused" | "would_activate" | "activated" | "failed"
    reason: str
    spend: float
    roas: float
    revenue: float
    purchases: int
    adset_spend: float
    adset_roas: float


@dataclass
class AdsetAction:
    adset_id: str
    adset_name: str
    campaign_name: str
    action: str  # "would_pause" | "paused" | "would_activate" | "activated" | "failed"
    reason: str
    spend: float
    revenue: float
    roas: float
    purchases: int


def _fetch_today_metrics(config: Config) -> dict:
    """Fetch today's ad-level metrics for all ads (in AEST timezone)."""
    url = f"{API_BASE}/{config.meta_ad_account_id}/insights"
    params = {
        "access_token": config.meta_access_token,
        "level": "ad",
        # Drop cost_per_action_type — we compute cost_per_atc from spend/atcs anyway.
        # Fewer fields = lighter query, less likely to hit Meta's 1504044 error.
        "fields": "ad_id,ad_name,campaign_id,campaign_name,adset_id,adset_name,spend,actions,action_values",
        "date_preset": "today",
        "limit": 200,
        # Only pull ads that actually had impressions today. Massively reduces
        # payload size on large accounts with many zero-spend ads.
        "filtering": '[{"field":"impressions","operator":"GREATER_THAN","value":"0"}]',
    }

    ads = {}
    page_count = 0

    while url:
        page_count += 1

        # Retry with backoff on timeouts and transient errors
        resp = None
        for attempt in range(5):
            try:
                resp = requests.get(url, params=params if page_count == 1 else None, timeout=120)

                # Detect Meta's various retryable 400s:
                # - is_transient=true
                # - error codes: 1 (unknown), 2 (service unavailable), 4/17 (rate limits), 32 (page-level rate)
                # - error subcodes 1504018 (timeout), 1487742 (rate)
                # - message contains "temporarily", "limit reached", "load", "try again"
                is_retryable_400 = False
                if resp.status_code == 400:
                    try:
                        err = resp.json().get("error", {})
                        code = err.get("code")
                        subcode = err.get("error_subcode")
                        msg = (err.get("message", "") + " " + err.get("error_user_msg", "")).lower()
                        is_retryable_400 = (
                            err.get("is_transient") is True
                            or code in (1, 2, 4, 17, 32)
                            or subcode in (1504018, 1487742, 1504044)
                            or any(k in msg for k in ("temporarily", "limit reached", "too many", "try again", "load", "unavailable"))
                        )
                    except Exception:
                        pass

                if (resp.status_code in (403, 500, 502, 503, 504) or is_retryable_400) and attempt < 4:
                    wait = [30, 60, 120, 240][attempt]
                    logger.warning(f"Stop-loss fetch {resp.status_code}, retrying in {wait}s (attempt {attempt + 1}/5, body: {resp.text[:200]})")
                    time.sleep(wait)
                    continue
                break
            except requests.exceptions.Timeout:
                if attempt < 4:
                    wait = [30, 60, 120, 240][attempt]
                    logger.warning(f"Stop-loss fetch timeout, retrying in {wait}s (attempt {attempt + 1}/5)")
                    time.sleep(wait)
                else:
                    raise
            except requests.exceptions.ConnectionError as e:
                if attempt < 4:
                    wait = [30, 60, 120, 240][attempt]
                    logger.warning(f"Stop-loss fetch connection error, retrying in {wait}s: {e}")
                    time.sleep(wait)
                else:
                    raise

        if not resp.ok:
            # Include Meta's actual error body in the exception so it shows in Slack
            body_preview = resp.text[:400]
            logger.error(f"Stop-loss metrics fetch error {resp.status_code}: {body_preview}")
            raise requests.exceptions.HTTPError(
                f"Meta {resp.status_code}: {body_preview}",
                response=resp,
            )

        data = resp.json()
        for row in data.get("data", []):
            spend = float(row.get("spend", 0))
            revenue = 0.0
            purchases = 0
            atcs = 0
            checkouts = 0
            link_clicks = 0
            for av in row.get("action_values", []) or []:
                if av.get("action_type") == "purchase":
                    revenue = float(av.get("value", 0))
            for a in row.get("actions", []) or []:
                if a.get("action_type") == "purchase":
                    purchases = int(float(a.get("value", 0)))
                elif a.get("action_type") == "add_to_cart":
                    atcs = int(float(a.get("value", 0)))
                elif a.get("action_type") == "initiate_checkout":
                    checkouts = int(float(a.get("value", 0)))
                elif a.get("action_type") == "link_click":
                    link_clicks = int(float(a.get("value", 0)))

            cost_per_atc = spend / atcs if atcs > 0 else 0
            cpc_link = spend / link_clicks if link_clicks > 0 else 0

            ads[row["ad_id"]] = {
                "ad_name": row.get("ad_name", "Unknown"),
                "campaign_id": row.get("campaign_id", ""),
                "campaign_name": row.get("campaign_name", "Unknown"),
                "adset_id": row.get("adset_id", ""),
                "adset_name": row.get("adset_name", "Unknown"),
                "spend": spend,
                "revenue": revenue,
                "purchases": purchases,
                "roas": revenue / spend if spend > 0 else 0,
                "atcs": atcs,
                "checkouts": checkouts,
                "cost_per_atc": cost_per_atc,
                "link_clicks": link_clicks,
                "cpc_link": cpc_link,
            }

        paging = data.get("paging", {})
        url = paging.get("next")
        params = None

    logger.info(f"Fetched today's metrics for {len(ads)} ads across {page_count} pages")
    return ads


def _fetch_testing_ads_7d(config: Config) -> dict:
    """
    Rolling 7-day ad-level insights for TESTING campaigns only.

    Includes ACTIVE and PAUSED ads (so a recovering PAUSED ad shows up
    for restart). Filters to impressions > 0 so ads that never delivered
    in the window are skipped.
    """
    url = f"{API_BASE}/{config.meta_ad_account_id}/insights"
    params = {
        "access_token": config.meta_access_token,
        "level": "ad",
        "fields": "ad_id,ad_name,campaign_name,adset_name,spend,actions,action_values",
        "date_preset": "last_7d",
        "limit": 200,
        "filtering": (
            '[{"field":"impressions","operator":"GREATER_THAN","value":"0"},'
            '{"field":"campaign.name","operator":"CONTAIN","value":"TESTING"}]'
        ),
    }

    ads: dict = {}
    page_count = 0
    while url:
        page_count += 1
        resp = None
        for attempt in range(5):
            try:
                resp = requests.get(url, params=params if page_count == 1 else None, timeout=120)
                is_retryable_400 = False
                if resp.status_code == 400:
                    try:
                        err = resp.json().get("error", {})
                        code = err.get("code")
                        subcode = err.get("error_subcode")
                        msg = (err.get("message", "") + " " + err.get("error_user_msg", "")).lower()
                        is_retryable_400 = (
                            err.get("is_transient") is True
                            or code in (1, 2, 4, 17, 32)
                            or subcode in (1504018, 1487742, 1504044)
                            or any(k in msg for k in ("temporarily", "limit reached", "too many", "try again", "load", "unavailable"))
                        )
                    except Exception:
                        pass
                if (resp.status_code in (403, 500, 502, 503, 504) or is_retryable_400) and attempt < 4:
                    wait = [30, 60, 120, 240][attempt]
                    logger.warning(f"TESTING 7d fetch {resp.status_code}, retrying in {wait}s (attempt {attempt + 1}/5)")
                    time.sleep(wait)
                    continue
                break
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if attempt < 4:
                    wait = [30, 60, 120, 240][attempt]
                    logger.warning(f"TESTING 7d fetch network error, retrying in {wait}s: {e}")
                    time.sleep(wait)
                else:
                    raise

        if not resp.ok:
            body_preview = resp.text[:400]
            logger.error(f"TESTING 7d fetch error {resp.status_code}: {body_preview}")
            raise requests.exceptions.HTTPError(
                f"Meta {resp.status_code}: {body_preview}", response=resp,
            )

        data = resp.json()
        for row in data.get("data", []):
            spend = float(row.get("spend", 0))
            revenue = 0.0
            purchases = 0
            atcs = 0
            for av in row.get("action_values", []) or []:
                if av.get("action_type") == "purchase":
                    revenue = float(av.get("value", 0))
            for a in row.get("actions", []) or []:
                if a.get("action_type") == "purchase":
                    purchases = int(float(a.get("value", 0)))
                elif a.get("action_type") == "add_to_cart":
                    atcs = int(float(a.get("value", 0)))
            ads[row["ad_id"]] = {
                "ad_name": row.get("ad_name", "Unknown"),
                "campaign_name": row.get("campaign_name", "Unknown"),
                "adset_name": row.get("adset_name", "Unknown"),
                "spend": spend,
                "revenue": revenue,
                "purchases": purchases,
                "atcs": atcs,
                "cost_per_atc": spend / atcs if atcs > 0 else 0,
                "roas": revenue / spend if spend > 0 else 0,
            }
        paging = data.get("paging", {})
        url = paging.get("next")
        params = None

    logger.info(f"Fetched TESTING 7d metrics for {len(ads)} ads across {page_count} pages")
    return ads


def _compute_adset_roas(ads: dict) -> dict:
    """Aggregate spend, revenue, ROAS, ATCs, and cost/ATC by adset_id."""
    adsets = defaultdict(lambda: {"spend": 0, "revenue": 0, "atcs": 0, "checkouts": 0})
    for ad in ads.values():
        if ad["adset_id"]:
            adsets[ad["adset_id"]]["spend"] += ad["spend"]
            adsets[ad["adset_id"]]["revenue"] += ad["revenue"]
            adsets[ad["adset_id"]]["atcs"] += ad.get("atcs", 0)
            adsets[ad["adset_id"]]["checkouts"] += ad.get("checkouts", 0)

    return {
        adset_id: {
            "spend": v["spend"],
            "revenue": v["revenue"],
            "roas": v["revenue"] / v["spend"] if v["spend"] > 0 else 0,
            "atcs": v["atcs"],
            "checkouts": v["checkouts"],
            "cost_per_atc": v["spend"] / v["atcs"] if v["atcs"] > 0 else 0,
        }
        for adset_id, v in adsets.items()
    }


def _compute_campaign_roas(ads: dict) -> dict:
    """Aggregate ROAS by campaign_id from ad-level data."""
    campaigns = defaultdict(lambda: {"spend": 0, "revenue": 0})
    for ad in ads.values():
        if ad.get("campaign_id"):
            campaigns[ad["campaign_id"]]["spend"] += ad["spend"]
            campaigns[ad["campaign_id"]]["revenue"] += ad["revenue"]

    return {
        cid: {
            "spend": v["spend"],
            "revenue": v["revenue"],
            "roas": v["revenue"] / v["spend"] if v["spend"] > 0 else 0,
        }
        for cid, v in campaigns.items()
    }


def _update_adset_budget(config: Config, adset_id: str, dollars: float) -> tuple[bool, str]:
    """Set an adset's daily budget (Meta takes minor units, i.e. cents)."""
    try:
        resp = requests.post(
            f"{API_BASE}/{adset_id}?access_token={config.meta_access_token}",
            data={"daily_budget": str(int(round(dollars * 100)))},
            timeout=60,
        )
    except requests.RequestException as e:
        return False, str(e)[:200]
    if resp.ok:
        return True, "ok"
    try:
        err = resp.json().get("error", {})
        return False, err.get("error_user_msg") or err.get("message", "Unknown")
    except ValueError:
        return False, f"HTTP {resp.status_code}"


def _update_ad_status(config: Config, ad_id: str, new_status: str) -> tuple[bool, str]:
    """Send status update to Meta with retry. Returns (success, reason_or_message)."""
    url = f"{API_BASE}/{ad_id}"
    resp = None
    try:
        for attempt in range(3):
            try:
                resp = requests.post(
                    f"{url}?access_token={config.meta_access_token}",
                    data={"status": new_status},
                    timeout=60,
                )
                if resp.status_code in (500, 502, 503, 504) and attempt < 2:
                    time.sleep([5, 15][attempt])
                    continue
                break
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
                if attempt < 2:
                    time.sleep([5, 15][attempt])
                else:
                    raise

        if resp is None:
            return False, "no response"
        if resp.ok:
            return True, "ok"
        try:
            err = resp.json().get("error", {})
            reason = err.get("error_user_title", err.get("message", "Unknown"))
        except Exception:
            reason = f"HTTP {resp.status_code}"
        return False, reason
    except Exception as e:
        return False, str(e)[:100]


def _is_scale_campaign(campaign_name: str) -> bool:
    """Match campaign name containing SCALE as a whole word."""
    parts = [p.strip() for p in campaign_name.upper().replace("|", " ").split()]
    return "SCALE" in parts


def _is_testing_campaign(campaign_name: str) -> bool:
    """Match campaign name containing TESTING."""
    return "TESTING" in campaign_name.upper()


def _adset_roas_fail(spend: float, roas: float, spend_t: float, roas_t: float) -> str | None:
    """Reason an adset should be paused, or None."""
    if spend > spend_t and roas < roas_t:
        return f"spend ${spend:.2f}>${spend_t:.0f} & ROAS {roas:.2f}<{roas_t}"
    return None


def _is_winners(name: str) -> bool:
    """Match campaign or adset name containing WINNERS (e.g. WINNERS_UK_45)."""
    return "WINNERS" in name.upper()


def _is_cbo_campaign(campaign_name: str) -> bool:
    """Match campaign name containing CBO as a whole word."""
    parts = [p.strip() for p in campaign_name.upper().replace("|", " ").split()]
    return "CBO" in parts


def run_stop_loss(config: Config, dry_run: bool = False) -> tuple[list[StopLossAction], list[AdsetAction]]:
    """
    Run intra-day stop-loss and restart checks at both ad and adset level.
    Returns (ad_actions, adset_actions).
    """
    mode = "DRY RUN" if dry_run else "LIVE"
    logger.info(f"=== Stop-loss check [{mode}] ===")

    # Every rule in here is off, so skip the Meta calls entirely. (It was still pulling
    # today's data for every ad, plus statuses, every 15 minutes — and retrying on rate
    # limits — which pushed the app into Meta's request limit for nothing.)
    if not any(v for k, v in globals().items()
               if k.endswith("_ENABLED") and k != "TESTING_ADSET_EARLY_ENABLED" and isinstance(v, bool)):
        logger.info("Stop-loss: every rule is off — skipping")
        return [], []

    # Fetch today's metrics
    today_ads = _fetch_today_metrics(config)
    if not today_ads:
        logger.info("No ad data for today")
        return [], []

    # Compute adset + campaign aggregate ROAS
    adset_roas = _compute_adset_roas(today_ads)
    campaign_roas = _compute_campaign_roas(today_ads)

    # Fetch statuses for ads we have data for
    ad_ids = set(today_ads.keys())
    try:
        ad_info = fetch_ad_statuses(config, ad_ids=ad_ids)
    except Exception as e:
        logger.error(f"Ad status fetch failed: {e}")
        return [], []

    # Fetch statuses for SCALE, TESTING, and CBO adsets. CBO takes priority
    # over SCALE — a "MIK | CBO | SCALE" campaign is evaluated by CBO only.
    scale_adset_ids: set[str] = set()
    testing_adset_ids: set[str] = set()
    cbo_adset_ids: set[str] = set()
    adset_meta: dict[str, dict] = {}
    for ad in today_ads.values():
        if not ad["adset_id"]:
            continue
        campaign_name = ad["campaign_name"]
        # TESTING first: "CBO | WW | Testing" is a testing campaign, not a CBO one.
        # Other CBO campaigns never fall through to the SCALE rule, even when
        # the CBO rule is off ("SCALE | CBO | ..." stays unmanaged at adset level).
        if _is_testing_campaign(campaign_name):
            if TESTING_ADSET_STOP_ENABLED:
                scale_adset_ids.add(ad["adset_id"])
                adset_meta[ad["adset_id"]] = {
                    "adset_name": ad["adset_name"],
                    "campaign_name": campaign_name,
                }
        elif _is_cbo_campaign(campaign_name):
            if CBO_ADSET_ENABLED:
                cbo_adset_ids.add(ad["adset_id"])
                adset_meta[ad["adset_id"]] = {
                    "adset_name": ad["adset_name"],
                    "campaign_name": campaign_name,
                }
        elif SCALE_ADSET_ENABLED:
            scale_adset_ids.add(ad["adset_id"])
            adset_meta[ad["adset_id"]] = {
                "adset_name": ad["adset_name"],
                "campaign_name": campaign_name,
            }
        elif (TESTING_ADSET_ENABLED or TESTING_AD_CULL_ENABLED) and _is_testing_campaign(campaign_name):
            testing_adset_ids.add(ad["adset_id"])
            adset_meta[ad["adset_id"]] = {
                "adset_name": ad["adset_name"],
                "campaign_name": campaign_name,
            }

    try:
        adset_info = fetch_adset_statuses(
            config, scale_adset_ids | testing_adset_ids | cbo_adset_ids
        )
    except Exception as e:
        logger.error(f"Adset status fetch failed: {e}")
        adset_info = {}

    actions: list[StopLossAction] = []
    adset_actions: list[AdsetAction] = []

    # CVS/SCALE ad-level intra-day is OFF. ad_kill_3d handles
    # long-term ad-level cleanup daily at 1am AEST.
    ad_stop = 0
    ad_restart = 0
    ad_fail = 0

    # Aggregate today's purchases per adset for adset-level rules
    adset_purchases: dict[str, int] = defaultdict(int)
    for ad in today_ads.values():
        if ad["adset_id"]:
            adset_purchases[ad["adset_id"]] += ad["purchases"]

    # === Adset-level stop-loss / restart, non-CBO campaigns (today's metrics) ===
    # Single rule:
    #   Pause:   ACTIVE + spend > $1000 & ROAS < 0.8
    #   Restart: PAUSED + spend > $1000 & ROAS >= 0.8
    scale_stop = 0
    scale_restart = 0
    scale_fail = 0

    for adset_id in scale_adset_ids:
        data = adset_roas.get(adset_id, {})
        spend = data.get("spend", 0)
        revenue = data.get("revenue", 0)
        roas = data.get("roas", 0)
        purchases = adset_purchases.get(adset_id, 0)

        info = adset_info.get(adset_id, {})
        status = info.get("status", "UNKNOWN")
        current_name = info.get("name", adset_meta[adset_id]["adset_name"])

        if "OFF" in current_name.upper() or "RUN" in current_name.upper():
            continue

        if _is_testing_campaign(adset_meta[adset_id]["campaign_name"]):
            spend_t, roas_t = TESTING_ADSET_STOP_SPEND_THRESHOLD, TESTING_ADSET_STOP_ROAS_THRESHOLD
            fail = _adset_roas_fail(spend, roas, spend_t, roas_t)
            atcs = data.get("atcs", 0)
            cpa_atc = spend / atcs if atcs > 0 else float("inf")
            if (TESTING_ADSET_ATC_ENABLED and not fail and spend > TESTING_ADSET_ATC_SPEND_THRESHOLD
                    and roas < TESTING_ADSET_STOP_ROAS_THRESHOLD
                    and cpa_atc > TESTING_ADSET_ATC_COST_THRESHOLD):
                cpa_txt = f"cost/ATC ${cpa_atc:.2f}" if atcs else "0 ATCs"
                fail = (f"spend ${spend:.2f}>${TESTING_ADSET_ATC_SPEND_THRESHOLD:.0f} & ROAS {roas:.2f}<"
                        f"{TESTING_ADSET_STOP_ROAS_THRESHOLD} & {cpa_txt}>${TESTING_ADSET_ATC_COST_THRESHOLD:.0f}")
            if TESTING_ADSET_ATC_ENABLED:
                spend_t = min(spend_t, TESTING_ADSET_ATC_SPEND_THRESHOLD)   # restart bar
        else:
            spend_t, roas_t = SCALE_ADSET_SPEND_THRESHOLD, SCALE_ADSET_ROAS_THRESHOLD
            fail = _adset_roas_fail(spend, roas, spend_t, roas_t)

        # STOP: spend > $1000 & ROAS < 0.8
        if status == "ACTIVE" and fail:

            if dry_run:
                action, reason = "would_pause", f"dry run ({fail})"
            else:
                success, reason = _update_ad_status(config, adset_id, "PAUSED")
                if success:
                    action, reason = "paused", fail
                    scale_stop += 1
                    logger.info(f"SCALE ADSET STOP: Paused {adset_id} ({current_name}) — spend ${spend:.2f}, ROAS {roas:.2f}, {purchases}p")
                else:
                    action = "failed"
                    scale_fail += 1
                    logger.warning(f"SCALE ADSET STOP: Failed to pause {adset_id}: {reason}")

            adset_actions.append(AdsetAction(
                adset_id=adset_id,
                adset_name=current_name,
                campaign_name=adset_meta[adset_id]["campaign_name"],
                action=action,
                reason=reason,
                spend=spend,
                revenue=revenue,
                roas=roas,
                purchases=purchases,
            ))
            continue

        # RESTART: PAUSED + spend > threshold & ROAS >= 1.10 (recovered)
        if (status == "PAUSED"
            and spend > spend_t
            and roas >= ADSET_STOP_RESTART_ROAS):

            if dry_run:
                action, reason = "would_activate", "dry run"
            else:
                success, reason = _update_ad_status(config, adset_id, "ACTIVE")
                if success:
                    action = "activated"
                    scale_restart += 1
                    logger.info(f"SCALE ADSET RESTART: Activated {adset_id} ({current_name}) — spend ${spend:.2f}, ROAS {roas:.2f}, {purchases}p")
                else:
                    action = "failed"
                    scale_fail += 1
                    logger.warning(f"SCALE ADSET RESTART: Failed to activate {adset_id}: {reason}")

            adset_actions.append(AdsetAction(
                adset_id=adset_id,
                adset_name=current_name,
                campaign_name=adset_meta[adset_id]["campaign_name"],
                action=action,
                reason=reason,
                spend=spend,
                revenue=revenue,
                roas=roas,
                purchases=purchases,
            ))

    # === TESTING adset-level stop-loss / restart (today's metrics) ===
    testing_stop = 0
    testing_restart = 0
    testing_fail = 0

    testing_adsets_paused_now: set[str] = set()

    for adset_id in testing_adset_ids:
        if not TESTING_ADSET_ENABLED:
            break
        data = adset_roas.get(adset_id, {})
        spend = data.get("spend", 0)
        revenue = data.get("revenue", 0)
        roas = data.get("roas", 0)
        purchases = adset_purchases.get(adset_id, 0)

        info = adset_info.get(adset_id, {})
        status = info.get("status", "UNKNOWN")
        current_name = info.get("name", adset_meta[adset_id]["adset_name"])

        # Skip adsets with OFF in name
        if "OFF" in current_name.upper():
            continue

        daily_budget = info.get("daily_budget_dollars", 0) or 0
        threshold = max(
            TESTING_ADSET_CEILING_MIN_SPEND,
            daily_budget * TESTING_ADSET_CEILING_BUDGET_SHARE,
        )

        atcs = data.get("atcs", 0)
        checkouts = data.get("checkouts", 0)
        cost_per_atc = data.get("cost_per_atc", 0)
        if atcs > 0:
            events, event_label = atcs, "ATC"
        else:
            events, event_label = checkouts, "checkout"
        cost_per_event = spend / events if events > 0 else 0
        protected = (
            atcs >= TESTING_ADSET_PROTECT_MIN_ATCS
            and cost_per_atc < TESTING_ADSET_PROTECT_CPA_ATC
        )
        early_pause = (
            TESTING_ADSET_EARLY_ENABLED
            and not protected
            and spend > TESTING_ADSET_EARLY_SPEND
            and (events == 0 or cost_per_event > TESTING_ADSET_EARLY_COST_PER_EVENT)
        )
        ceiling_pause = spend > threshold and roas < TESTING_ADSET_ROAS

        if status == "ACTIVE" and (early_pause or ceiling_pause):
            if ceiling_pause:
                branch = f"ROAS check: spend>${threshold:.0f} & ROAS {roas:.2f}<{TESTING_ADSET_ROAS}"
            elif events == 0:
                branch = f"early: spend>${TESTING_ADSET_EARLY_SPEND:.0f} & 0 ATCs/checkouts"
            else:
                branch = f"early: spend>${TESTING_ADSET_EARLY_SPEND:.0f} & cost/{event_label} ${cost_per_event:.2f}>${TESTING_ADSET_EARLY_COST_PER_EVENT:.0f}"
            if dry_run:
                action, reason = "would_pause", f"dry run ({branch})"
                testing_adsets_paused_now.add(adset_id)
            else:
                success, reason = _update_ad_status(config, adset_id, "PAUSED")
                if success:
                    action = "paused"
                    testing_stop += 1
                    testing_adsets_paused_now.add(adset_id)
                    logger.info(f"TESTING ADSET STOP ({branch}): Paused {adset_id} ({current_name}) — spend ${spend:.2f}, ROAS {roas:.2f}, {purchases}p")
                else:
                    action = "failed"
                    testing_fail += 1
                    logger.warning(f"TESTING ADSET STOP ({branch}): Failed to pause {adset_id}: {reason}")

            adset_actions.append(AdsetAction(
                adset_id=adset_id,
                adset_name=current_name,
                campaign_name=adset_meta[adset_id]["campaign_name"],
                action=action,
                reason=reason,
                spend=spend,
                revenue=revenue,
                roas=roas,
                purchases=purchases,
            ))
            continue

        # RESTART: exact mirror of the pause — once neither check would fire
        # on today's numbers (late ATCs or a late purchase), bring it back.
        if (status == "PAUSED"
            and spend > TESTING_ADSET_EARLY_SPEND
            and not early_pause
            and not ceiling_pause):

            if dry_run:
                action, reason = "would_activate", "dry run"
            else:
                success, reason = _update_ad_status(config, adset_id, "ACTIVE")
                if success:
                    action = "activated"
                    testing_restart += 1
                    logger.info(f"TESTING ADSET RESTART: Activated {adset_id} ({current_name}) — spend ${spend:.2f}, ROAS {roas:.2f}, {purchases}p")
                else:
                    action = "failed"
                    testing_fail += 1
                    logger.warning(f"TESTING ADSET RESTART: Failed to activate {adset_id}: {reason}")

            adset_actions.append(AdsetAction(
                adset_id=adset_id,
                adset_name=current_name,
                campaign_name=adset_meta[adset_id]["campaign_name"],
                action=action,
                reason=reason,
                spend=spend,
                revenue=revenue,
                roas=roas,
                purchases=purchases,
            ))

    # === TESTING surf scaling (today's metrics) ===
    testing_surf = 0
    testing_surf_fail = 0

    for adset_id in testing_adset_ids:
        if not TESTING_SURF_ENABLED:
            break
        if adset_id in testing_adsets_paused_now:
            continue
        info = adset_info.get(adset_id, {})
        if info.get("status") != "ACTIVE":
            continue
        current_name = info.get("name", adset_meta[adset_id]["adset_name"])
        if "OFF" in current_name.upper():
            continue

        budget = info.get("daily_budget_dollars", 0) or 0
        if budget < TESTING_SURF_BASE_BUDGET or budget >= TESTING_SURF_MAX_BUDGET:
            continue

        data = adset_roas.get(adset_id, {})
        spend = data.get("spend", 0)
        roas = data.get("roas", 0)
        if spend < budget * TESTING_SURF_SPEND_SHARE or roas < TESTING_SURF_MIN_ROAS:
            continue

        new_budget = min(budget * 2, TESTING_SURF_MAX_BUDGET)
        why = (
            f"budget ${budget:.0f} → ${new_budget:.0f} "
            f"(spend ${spend:.2f} = {spend / budget:.0%} of budget, ROAS {roas:.2f})"
        )
        if dry_run:
            action, reason = "would_scale", f"dry run ({why})"
        else:
            ok, err = _update_adset_budget(config, adset_id, new_budget)
            if ok:
                action, reason = "scaled", why
                testing_surf += 1
                info["daily_budget_dollars"] = new_budget
                logger.info(f"TESTING SURF: {adset_id} ({current_name}) {why}")
            else:
                action, reason = "failed", f"budget update: {err}"
                testing_surf_fail += 1
                logger.warning(f"TESTING SURF: failed to scale {adset_id}: {err}")

        adset_actions.append(AdsetAction(
            adset_id=adset_id,
            adset_name=current_name,
            campaign_name=adset_meta[adset_id]["campaign_name"],
            action=action,
            reason=reason,
            spend=spend,
            revenue=data.get("revenue", 0),
            roas=roas,
            purchases=adset_purchases.get(adset_id, 0),
        ))

    # === TESTING ad-level intra-day cull (today's metrics) ===
    testing_cull_stop = 0
    testing_cull_fail = 0

    if TESTING_AD_CULL_ENABLED:
        # Active ads per adset (from today's data). Ads with $0 today aren't
        # counted, which only makes the last-ad guard more conservative.
        active_per_adset: dict[str, int] = defaultdict(int)
        testing_ads: list[tuple[str, dict]] = []
        for ad_id, ad in today_ads.items():
            if ad["adset_id"] not in testing_adset_ids:
                continue
            if ad_info.get(ad_id, {}).get("status") == "ACTIVE":
                active_per_adset[ad["adset_id"]] += 1
            testing_ads.append((ad_id, ad))

        # Worst first (highest spend), so if the last-ad guard kicks in, the
        # ad left running is the one that's spent least.
        testing_ads.sort(key=lambda x: x[1]["spend"], reverse=True)

        for ad_id, ad in testing_ads:
            adset_id = ad["adset_id"]
            info = ad_info.get(ad_id, {})
            if info.get("status") != "ACTIVE":
                continue
            if adset_id in testing_adsets_paused_now:
                continue
            if adset_info.get(adset_id, {}).get("status") != "ACTIVE":
                continue

            current_ad_name = info.get("name", ad["ad_name"])
            current_adset_name = info.get("adset_name", ad["adset_name"])
            if "OFF" in current_adset_name.upper():
                continue
            if "OFF" in current_ad_name.upper() or "RUN" in current_ad_name.upper():
                continue

            spend = ad["spend"]
            roas = ad["roas"]
            purchases = ad["purchases"]
            atcs = ad.get("atcs", 0)
            cost_per_atc = ad.get("cost_per_atc", 0)

            if atcs > 0 and cost_per_atc < TESTING_AD_CULL_CHEAP_ATC_PROTECT:
                continue

            fast_cut = (
                spend > TESTING_AD_CULL_FAST_SPEND
                and (atcs == 0 or cost_per_atc > TESTING_AD_CULL_FAST_CPA_ATC)
            )
            late_cut = (
                spend > TESTING_AD_CULL_LATE_SPEND
                and (roas < TESTING_AD_CULL_LATE_ROAS or purchases == 0)
            )
            if not (fast_cut or late_cut):
                continue
            if active_per_adset[adset_id] <= 1:
                continue

            if fast_cut:
                atc_part = "0 ATCs" if atcs == 0 else f"CPA/ATC ${cost_per_atc:.2f}>${TESTING_AD_CULL_FAST_CPA_ATC:.0f}"
                why = f"fast cut: spend ${spend:.2f}>${TESTING_AD_CULL_FAST_SPEND:.0f} & {atc_part}"
            else:
                roas_part = "0 purchases" if purchases == 0 else f"ROAS {roas:.2f}<{TESTING_AD_CULL_LATE_ROAS}"
                why = f"late cut: spend ${spend:.2f}>${TESTING_AD_CULL_LATE_SPEND:.0f} & {roas_part}"

            if dry_run:
                action, reason = "would_pause", f"dry run ({why})"
                active_per_adset[adset_id] -= 1
            else:
                success, reason = _update_ad_status(config, ad_id, "PAUSED")
                if success:
                    action, reason = "paused", why
                    testing_cull_stop += 1
                    active_per_adset[adset_id] -= 1
                    logger.info(f"TESTING AD CULL: Paused {ad_id} ({current_ad_name}) — {why}, {purchases}p")
                else:
                    action = "failed"
                    testing_cull_fail += 1
                    logger.warning(f"TESTING AD CULL: Failed to pause {ad_id}: {reason}")

            as_data = adset_roas.get(adset_id, {})
            actions.append(StopLossAction(
                ad_id=ad_id, ad_name=current_ad_name,
                campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                action=action, reason=reason,
                spend=spend, roas=roas, revenue=ad["revenue"], purchases=purchases,
                adset_spend=as_data.get("spend", 0), adset_roas=as_data.get("roas", 0),
            ))

    # === TESTING ad-level cull restart (mirror) ===
    # A paused testing ad comes back once neither cut would fire on today's
    # numbers (e.g. late ATCs/purchases). Floor at the fast-cut spend so ads
    # paused by hand before the rule could act aren't touched.
    testing_cull_restart = 0
    if TESTING_AD_CULL_ENABLED:
        culled_now = {a.ad_id for a in actions if a.action in ("paused", "would_pause")}
        for ad_id, ad in today_ads.items():
            if ad["adset_id"] not in testing_adset_ids or ad_id in culled_now:
                continue
            info = ad_info.get(ad_id, {})
            if info.get("status") != "PAUSED":
                continue
            if adset_info.get(ad["adset_id"], {}).get("status") != "ACTIVE":
                continue
            current_ad_name = info.get("name", ad["ad_name"])
            current_adset_name = info.get("adset_name", ad["adset_name"])
            if "OFF" in current_adset_name.upper():
                continue
            if "OFF" in current_ad_name.upper() or "RUN" in current_ad_name.upper():
                continue
            spend = ad["spend"]
            if spend <= TESTING_AD_CULL_FAST_SPEND:
                continue
            roas = ad["roas"]
            purchases = ad["purchases"]
            atcs = ad.get("atcs", 0)
            cost_per_atc = ad.get("cost_per_atc", 0)
            protected = atcs > 0 and cost_per_atc < TESTING_AD_CULL_CHEAP_ATC_PROTECT
            fast_cut = spend > TESTING_AD_CULL_FAST_SPEND and (atcs == 0 or cost_per_atc > TESTING_AD_CULL_FAST_CPA_ATC)
            late_cut = spend > TESTING_AD_CULL_LATE_SPEND and (roas < TESTING_AD_CULL_LATE_ROAS or purchases == 0)
            if not protected and (fast_cut or late_cut):
                continue
            why = f"cull no longer applies: spend ${spend:.2f}, ROAS {roas:.2f}, {atcs} ATCs, {purchases}p"
            if dry_run:
                action, reason = "would_activate", f"dry run ({why})"
            else:
                success, reason = _update_ad_status(config, ad_id, "ACTIVE")
                if success:
                    action, reason = "activated", why
                    testing_cull_restart += 1
                    logger.info(f"TESTING AD CULL RESTART: Activated {ad_id} ({current_ad_name}) — {why}")
                else:
                    action = "failed"
                    testing_cull_fail += 1
                    logger.warning(f"TESTING AD CULL RESTART: Failed to activate {ad_id}: {reason}")
            as_data = adset_roas.get(ad["adset_id"], {})
            actions.append(StopLossAction(
                ad_id=ad_id, ad_name=current_ad_name,
                campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                action=action, reason=reason,
                spend=spend, roas=roas, revenue=ad["revenue"], purchases=purchases,
                adset_spend=as_data.get("spend", 0), adset_roas=as_data.get("roas", 0),
            ))

    # === CBO adset-level stop-loss / restart (today's metrics) ===
    cbo_stop = 0
    cbo_restart = 0
    cbo_fail = 0

    for adset_id in cbo_adset_ids:
        data = adset_roas.get(adset_id, {})
        spend = data.get("spend", 0)
        revenue = data.get("revenue", 0)
        roas = data.get("roas", 0)
        purchases = adset_purchases.get(adset_id, 0)

        info = adset_info.get(adset_id, {})
        status = info.get("status", "UNKNOWN")
        current_name = info.get("name", adset_meta[adset_id]["adset_name"])

        if "OFF" in current_name.upper() or "RUN" in current_name.upper():
            continue

        why = _adset_roas_fail(spend, roas, CBO_ADSET_SPEND_THRESHOLD, CBO_ADSET_ROAS_THRESHOLD)
        if status == "ACTIVE" and why:
            if dry_run:
                action, reason = "would_pause", f"dry run ({why})"
            else:
                success, reason = _update_ad_status(config, adset_id, "PAUSED")
                if success:
                    action, reason = "paused", why
                    cbo_stop += 1
                    logger.info(f"CBO ADSET STOP: Paused {adset_id} ({current_name}) — {why}, ROAS {roas:.2f}")
                else:
                    action = "failed"
                    cbo_fail += 1
                    logger.warning(f"CBO ADSET STOP: Failed to pause {adset_id}: {reason}")

            adset_actions.append(AdsetAction(
                adset_id=adset_id,
                adset_name=current_name,
                campaign_name=adset_meta[adset_id]["campaign_name"],
                action=action,
                reason=reason,
                spend=spend,
                revenue=revenue,
                roas=roas,
                purchases=purchases,
            ))
            continue

        # RESTART: PAUSED + spend > threshold & ROAS >= 1.10 (recovered)
        if (status == "PAUSED"
            and spend > CBO_ADSET_SPEND_THRESHOLD
            and roas >= ADSET_STOP_RESTART_ROAS):

            if dry_run:
                action, reason = "would_activate", "dry run"
            else:
                success, reason = _update_ad_status(config, adset_id, "ACTIVE")
                if success:
                    action = "activated"
                    cbo_restart += 1
                    logger.info(f"CBO ADSET RESTART: Activated {adset_id} ({current_name}) — spend ${spend:.2f}, ROAS {roas:.2f}")
                else:
                    action = "failed"
                    cbo_fail += 1
                    logger.warning(f"CBO ADSET RESTART: Failed to activate {adset_id}: {reason}")

            adset_actions.append(AdsetAction(
                adset_id=adset_id,
                adset_name=current_name,
                campaign_name=adset_meta[adset_id]["campaign_name"],
                action=action,
                reason=reason,
                spend=spend,
                revenue=revenue,
                roas=roas,
                purchases=purchases,
            ))

    # === CBO ad-level stop-loss / restart (today's metrics) ===
    # Per-adset-keyword thresholds. Ad in a CBO campaign whose adset name
    # contains one of CBO_AD_KEYWORD_SPEND_THRESHOLDS's keys gets its own
    # spend threshold; ads whose adset matches neither keyword are ignored.
    cbo_ad_stop = 0
    cbo_ad_restart = 0
    cbo_ad_fail = 0

    for ad_id, ad in today_ads.items():
        if not CBO_AD_INTRADAY_ENABLED:
            break
        if not _is_cbo_campaign(ad["campaign_name"]):
            continue

        info = ad_info.get(ad_id, {})
        status = info.get("status", "UNKNOWN")
        current_ad_name = info.get("name", ad["ad_name"])
        current_adset_name = info.get("adset_name", ad["adset_name"])

        # Skip standard markers
        if "OFF" in current_adset_name.upper():
            continue
        if "OFF" in current_ad_name.upper():
            continue
        if "RUN" in current_ad_name.upper():
            continue

        # Pick threshold by adset-name keyword; skip if none match
        adset_upper = current_adset_name.upper()
        matched_keyword = None
        cbo_ad_spend_threshold = None
        for kw, thresh in CBO_AD_KEYWORD_SPEND_THRESHOLDS.items():
            if kw.upper() in adset_upper:
                matched_keyword = kw
                cbo_ad_spend_threshold = thresh
                break
        if matched_keyword is None:
            continue

        spend = ad["spend"]
        roas = ad["roas"]
        purchases = ad["purchases"]

        adset_data = adset_roas.get(ad["adset_id"], {})
        as_spend = adset_data.get("spend", 0)
        as_roas = adset_data.get("roas", 0)

        # STOP: ACTIVE + spend > tier threshold + ROAS < 2.0
        if (status == "ACTIVE"
            and spend > cbo_ad_spend_threshold
            and roas < CBO_AD_ROAS_THRESHOLD):

            if dry_run:
                action, reason = "would_pause", f"dry run ({matched_keyword})"
            else:
                success, reason = _update_ad_status(config, ad_id, "PAUSED")
                if success:
                    action = "paused"
                    cbo_ad_stop += 1
                    logger.info(f"CBO AD STOP ({matched_keyword}): Paused {ad_id} ({current_ad_name}) — spend ${spend:.2f}>${cbo_ad_spend_threshold:.0f}, ROAS {roas:.2f}, {purchases}p")
                else:
                    action = "failed"
                    cbo_ad_fail += 1
                    logger.warning(f"CBO AD STOP ({matched_keyword}): Failed to pause {ad_id}: {reason}")

            actions.append(StopLossAction(
                ad_id=ad_id, ad_name=current_ad_name,
                campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                action=action, reason=reason,
                spend=spend, roas=roas, revenue=ad["revenue"], purchases=purchases,
                adset_spend=as_spend, adset_roas=as_roas,
            ))
            continue

        # RESTART: PAUSED + spend > tier threshold + ROAS >= 2.0
        if (status == "PAUSED"
            and spend > cbo_ad_spend_threshold
            and roas >= CBO_AD_ROAS_THRESHOLD):

            if dry_run:
                action, reason = "would_activate", f"dry run ({matched_keyword})"
            else:
                success, reason = _update_ad_status(config, ad_id, "ACTIVE")
                if success:
                    action = "activated"
                    cbo_ad_restart += 1
                    logger.info(f"CBO AD RESTART ({matched_keyword}): Activated {ad_id} ({current_ad_name}) — spend ${spend:.2f}, ROAS {roas:.2f}, {purchases}p")
                else:
                    action = "failed"
                    cbo_ad_fail += 1
                    logger.warning(f"CBO AD RESTART ({matched_keyword}): Failed to activate {ad_id}: {reason}")

            actions.append(StopLossAction(
                ad_id=ad_id, ad_name=current_ad_name,
                campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                action=action, reason=reason,
                spend=spend, roas=roas, revenue=ad["revenue"], purchases=purchases,
                adset_spend=as_spend, adset_roas=as_roas,
            ))

    # === SCALE + CBO ad-level stop-loss / restart (today's, adset-gated) ===
    # Adset gate: adset spend > $250 & adset ROAS < 1.8.
    # Ad ROAS gate: ad ROAS < 1.8.
    # Branch A: ad spend > $60 & ATCs > 0 & CPA/ATC > $8 -> pause
    # Branch B: ad spend > $120 (any CPA/ATC) -> pause
    scale_cbo_ad_stop = 0
    scale_cbo_ad_restart = 0
    scale_cbo_ad_fail = 0

    for ad_id, ad in today_ads.items():
        if not SCALE_CBO_AD_ENABLED:
            break
        if not (_is_scale_campaign(ad["campaign_name"]) or _is_cbo_campaign(ad["campaign_name"])):
            continue

        info = ad_info.get(ad_id, {})
        status = info.get("status", "UNKNOWN")
        current_ad_name = info.get("name", ad["ad_name"])
        current_adset_name = info.get("adset_name", ad["adset_name"])

        # Skip standard markers
        if "OFF" in current_adset_name.upper():
            continue
        if "OFF" in current_ad_name.upper():
            continue
        if "RUN" in current_ad_name.upper():
            continue

        spend = ad["spend"]
        roas = ad["roas"]
        purchases = ad["purchases"]
        atcs = ad.get("atcs", 0)
        cost_per_atc = ad.get("cost_per_atc", 0)

        adset_data = adset_roas.get(ad["adset_id"], {})
        as_spend = adset_data.get("spend", 0)
        as_roas = adset_data.get("roas", 0)

        adset_gate_open = (
            as_spend > SCALE_CBO_AD_ADSET_SPEND_GATE
            and as_roas < SCALE_CBO_AD_ADSET_ROAS_GATE
        )
        ad_roas_recovered = roas >= SCALE_CBO_AD_ROAS_THRESHOLD
        expensive_atc = atcs > 0 and cost_per_atc > SCALE_CBO_AD_CPA_ATC_THRESHOLD

        branch_a_fires = (
            spend > SCALE_CBO_AD_SPEND_THRESHOLD
            and expensive_atc
        )
        branch_b_fires = spend > SCALE_CBO_AD_SPEND_THRESHOLD_GRACE

        # PAUSE — adset gate open, ad still underperforming, and either branch fires.
        if (status == "ACTIVE"
            and adset_gate_open
            and not ad_roas_recovered
            and (branch_a_fires or branch_b_fires)):
            reason_bits = [
                f"adset spend ${as_spend:.0f}>${int(SCALE_CBO_AD_ADSET_SPEND_GATE)} & adset ROAS {as_roas:.2f}<{SCALE_CBO_AD_ADSET_ROAS_GATE}",
                f"ad ROAS {roas:.2f}<{SCALE_CBO_AD_ROAS_THRESHOLD}",
            ]
            if branch_a_fires:
                reason_bits.append(
                    f"branch A: spend ${spend:.2f}>${int(SCALE_CBO_AD_SPEND_THRESHOLD)} & CPA/ATC ${cost_per_atc:.2f}>${int(SCALE_CBO_AD_CPA_ATC_THRESHOLD)}"
                )
            elif branch_b_fires:
                reason_bits.append(
                    f"branch B: spend ${spend:.2f}>${int(SCALE_CBO_AD_SPEND_THRESHOLD_GRACE)} (grace expired)"
                )

            if dry_run:
                action, reason = "would_pause", f"dry run ({' & '.join(reason_bits)})"
            else:
                success, reason = _update_ad_status(config, ad_id, "PAUSED")
                if success:
                    action = "paused"
                    scale_cbo_ad_stop += 1
                    logger.info(f"SCALE/CBO AD STOP: Paused {ad_id} ({current_ad_name}) — spend ${spend:.2f}, {', '.join(reason_bits)}, {purchases}p")
                else:
                    action = "failed"
                    scale_cbo_ad_fail += 1
                    logger.warning(f"SCALE/CBO AD STOP: Failed to pause {ad_id}: {reason}")

            actions.append(StopLossAction(
                ad_id=ad_id, ad_name=current_ad_name,
                campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                action=action, reason=reason,
                spend=spend, roas=roas, revenue=ad["revenue"], purchases=purchases,
                adset_spend=as_spend, adset_roas=as_roas,
            ))
            continue

        # RESTART — adset recovered (>= 1.6 hysteresis) AND ad ROAS >= 1.8.
        if (status == "PAUSED"
            and as_roas >= SCALE_CBO_AD_ADSET_ROAS_RESTART
            and ad_roas_recovered):

            if dry_run:
                action, reason = "would_activate", "dry run"
            else:
                success, reason = _update_ad_status(config, ad_id, "ACTIVE")
                if success:
                    action = "activated"
                    scale_cbo_ad_restart += 1
                    logger.info(f"SCALE AD RESTART: Activated {ad_id} ({current_ad_name}) — spend ${spend:.2f}, ROAS {roas:.2f}, CPA/ATC ${cost_per_atc:.2f}, {purchases}p")
                else:
                    action = "failed"
                    scale_cbo_ad_fail += 1
                    logger.warning(f"SCALE AD RESTART: Failed to activate {ad_id}: {reason}")

            actions.append(StopLossAction(
                ad_id=ad_id, ad_name=current_ad_name,
                campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                action=action, reason=reason,
                spend=spend, roas=roas, revenue=ad["revenue"], purchases=purchases,
                adset_spend=as_spend, adset_roas=as_roas,
            ))

    # === SCALE ad budget-hog (today's metrics) ===
    scale_hog_stop = 0
    scale_hog_fail = 0

    if SCALE_AD_HOG_ENABLED:
        active_per_adset: dict[str, int] = defaultdict(int)
        for ad_id, ad in today_ads.items():
            if ad_info.get(ad_id, {}).get("status") == "ACTIVE":
                active_per_adset[ad["adset_id"]] += 1

        for ad_id, ad in sorted(today_ads.items(), key=lambda x: -x[1]["spend"]):
            if not _is_scale_campaign(ad["campaign_name"]):
                continue
            info = ad_info.get(ad_id, {})
            if info.get("status") != "ACTIVE":
                continue
            current_ad_name = info.get("name", ad["ad_name"])
            current_adset_name = info.get("adset_name", ad["adset_name"])
            if "OFF" in current_adset_name.upper() or "RUN" in current_adset_name.upper():
                continue
            if "OFF" in current_ad_name.upper() or "RUN" in current_ad_name.upper():
                continue

            adset_id = ad["adset_id"]
            as_data = adset_roas.get(adset_id, {})
            as_spend = as_data.get("spend", 0)
            as_roas = as_data.get("roas", 0)
            spend = ad["spend"]
            roas = ad["roas"]
            share = spend / as_spend if as_spend > 0 else 0

            if not (spend > SCALE_AD_HOG_MIN_SPEND
                    and share >= SCALE_AD_HOG_SHARE
                    and roas < SCALE_AD_HOG_AD_ROAS
                    and as_roas < SCALE_AD_HOG_ADSET_ROAS):
                continue
            if active_per_adset[adset_id] <= 1:
                continue

            why = (
                f"budget hog: ${spend:.2f} = {share:.0%} of adset ${as_spend:.2f}, "
                f"ad ROAS {roas:.2f}<{SCALE_AD_HOG_AD_ROAS}, adset ROAS {as_roas:.2f}<{SCALE_AD_HOG_ADSET_ROAS}"
            )
            if dry_run:
                action, reason = "would_pause", f"dry run ({why})"
                active_per_adset[adset_id] -= 1
            else:
                success, reason = _update_ad_status(config, ad_id, "PAUSED")
                if success:
                    action, reason = "paused", why
                    scale_hog_stop += 1
                    active_per_adset[adset_id] -= 1
                    logger.info(f"SCALE AD HOG: Paused {ad_id} ({current_ad_name}) — {why}")
                else:
                    action = "failed"
                    scale_hog_fail += 1
                    logger.warning(f"SCALE AD HOG: Failed to pause {ad_id}: {reason}")

            actions.append(StopLossAction(
                ad_id=ad_id, ad_name=current_ad_name,
                campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                action=action, reason=reason,
                spend=spend, roas=roas, revenue=ad["revenue"], purchases=ad["purchases"],
                adset_spend=as_spend, adset_roas=as_roas,
            ))

    # === SCALE + CBO bad-day pause (today's metrics) ===
    bad_day_stop = 0
    bad_day_fail = 0

    if SCALE_AD_BAD_DAY_ENABLED:
        paused_now = {a.ad_id for a in actions if a.action in ("paused", "would_pause")}
        active_per_adset: dict[str, int] = defaultdict(int)
        for ad_id, ad in today_ads.items():
            if ad_info.get(ad_id, {}).get("status") == "ACTIVE" and ad_id not in paused_now:
                active_per_adset[ad["adset_id"]] += 1

        for ad_id, ad in sorted(today_ads.items(), key=lambda x: -x[1]["spend"]):
            if not (_is_scale_campaign(ad["campaign_name"]) or _is_cbo_campaign(ad["campaign_name"])):
                continue
            if ad_id in paused_now:
                continue
            info = ad_info.get(ad_id, {})
            if info.get("status") != "ACTIVE":
                continue
            current_ad_name = info.get("name", ad["ad_name"])
            current_adset_name = info.get("adset_name", ad["adset_name"])
            if any(m in current_adset_name.upper() for m in ("OFF", "RUN")):
                continue
            if any(m in current_ad_name.upper() for m in ("OFF", "RUN")):
                continue

            adset_id = ad["adset_id"]
            as_data = adset_roas.get(adset_id, {})
            as_spend = as_data.get("spend", 0)
            as_roas = as_data.get("roas", 0)
            spend = ad["spend"]
            roas = ad["roas"]

            if not (spend > SCALE_AD_BAD_DAY_MIN_SPEND
                    and roas < SCALE_AD_BAD_DAY_AD_ROAS
                    and as_roas < SCALE_AD_BAD_DAY_ADSET_ROAS):
                continue
            if active_per_adset[adset_id] <= 1:
                continue

            why = (
                f"bad day: spend ${spend:.2f}>${SCALE_AD_BAD_DAY_MIN_SPEND:.0f}, ad ROAS {roas:.2f}<{SCALE_AD_BAD_DAY_AD_ROAS}, "
                f"adset ROAS {as_roas:.2f}<{SCALE_AD_BAD_DAY_ADSET_ROAS} — back on at midnight"
            )
            if dry_run:
                action, reason = "would_pause", f"dry run ({why})"
                active_per_adset[adset_id] -= 1
            else:
                success, reason = _update_ad_status(config, ad_id, "PAUSED")
                if success:
                    action, reason = "paused", why
                    bad_day_stop += 1
                    active_per_adset[adset_id] -= 1
                    logger.info(f"SCALE/CBO BAD DAY: Paused {ad_id} ({current_ad_name}) — {why}")
                else:
                    action = "failed"
                    bad_day_fail += 1
                    logger.warning(f"SCALE/CBO BAD DAY: Failed to pause {ad_id}: {reason}")

            actions.append(StopLossAction(
                ad_id=ad_id, ad_name=current_ad_name,
                campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                action=action, reason=reason,
                spend=spend, roas=roas, revenue=ad["revenue"], purchases=ad["purchases"],
                adset_spend=as_spend, adset_roas=as_roas,
            ))

    # === SCALE + CBO ad cost-per-ATC stop (today's metrics) ===
    atc_stop = 0
    atc_fail = 0

    if SCALE_CBO_AD_ATC_ENABLED:
        paused_now = {a.ad_id for a in actions if a.action in ("paused", "would_pause")}
        active_per_adset: dict[str, int] = defaultdict(int)
        for ad_id, ad in today_ads.items():
            if ad_info.get(ad_id, {}).get("status") == "ACTIVE" and ad_id not in paused_now:
                active_per_adset[ad["adset_id"]] += 1

        for ad_id, ad in sorted(today_ads.items(), key=lambda x: -x[1]["spend"]):
            if not (_is_scale_campaign(ad["campaign_name"]) or _is_cbo_campaign(ad["campaign_name"])):
                continue
            if ad_id in paused_now:
                continue
            info = ad_info.get(ad_id, {})
            if info.get("status") != "ACTIVE":
                continue
            current_ad_name = info.get("name", ad["ad_name"])
            current_adset_name = info.get("adset_name", ad["adset_name"])
            if any(m in current_adset_name.upper() for m in ("OFF", "RUN")):
                continue
            if any(m in current_ad_name.upper() for m in ("OFF", "RUN")):
                continue

            spend = ad["spend"]
            roas = ad["roas"]
            atcs = ad.get("atcs", 0)
            cost_per_atc = spend / atcs if atcs > 0 else float("inf")
            atc_txt = "0 ATCs" if atcs == 0 else f"cost/ATC ${cost_per_atc:.2f}"

            if spend > SCALE_CBO_AD_ATC_A_SPEND and cost_per_atc > SCALE_CBO_AD_ATC_A_MAX_CPA:
                why = f"spend ${spend:.2f}>${SCALE_CBO_AD_ATC_A_SPEND:.0f} & {atc_txt} (>${SCALE_CBO_AD_ATC_A_MAX_CPA:.0f})"
            elif (spend > SCALE_CBO_AD_ATC_B_SPEND
                  and roas < SCALE_CBO_AD_ATC_B_ROAS
                  and cost_per_atc > SCALE_CBO_AD_ATC_B_MAX_CPA):
                why = (f"spend ${spend:.2f}>${SCALE_CBO_AD_ATC_B_SPEND:.0f} & ROAS {roas:.2f}<{SCALE_CBO_AD_ATC_B_ROAS} "
                       f"& {atc_txt} (>${SCALE_CBO_AD_ATC_B_MAX_CPA:.0f})")
            elif spend > SCALE_CBO_AD_ATC_C_SPEND and roas < SCALE_CBO_AD_ATC_C_ROAS:
                why = f"spend ${spend:.2f}>${SCALE_CBO_AD_ATC_C_SPEND:.0f} & ROAS {roas:.2f}<{SCALE_CBO_AD_ATC_C_ROAS}"
            else:
                continue

            adset_id = ad["adset_id"]
            if active_per_adset[adset_id] <= 1:
                continue

            as_data = adset_roas.get(adset_id, {})
            if dry_run:
                action, reason = "would_pause", f"dry run ({why})"
                active_per_adset[adset_id] -= 1
            else:
                success, reason = _update_ad_status(config, ad_id, "PAUSED")
                if success:
                    action, reason = "paused", why
                    atc_stop += 1
                    active_per_adset[adset_id] -= 1
                    logger.info(f"SCALE/CBO AD ATC STOP: Paused {ad_id} ({current_ad_name}) — {why}")
                else:
                    action = "failed"
                    atc_fail += 1
                    logger.warning(f"SCALE/CBO AD ATC STOP: Failed to pause {ad_id}: {reason}")

            actions.append(StopLossAction(
                ad_id=ad_id, ad_name=current_ad_name,
                campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                action=action, reason=reason,
                spend=spend, roas=roas, revenue=ad["revenue"], purchases=ad["purchases"],
                adset_spend=as_data.get("spend", 0), adset_roas=as_data.get("roas", 0),
            ))

    # === SCALE + CBO ad restart (mirror of hog, bad-day, cost/ATC) ===
    # A paused SCALE/CBO ad comes back once none of the enabled intra-day ad
    # rules would pause it on today's numbers. One shared check so one rule
    # never restarts an ad another rule still wants paused.
    def _scale_ad_pause_reason(ad: dict) -> str | None:
        spend = ad["spend"]
        roas = ad["roas"]
        atcs = ad.get("atcs", 0)
        cost_per_atc = spend / atcs if atcs > 0 else float("inf")
        as_data = adset_roas.get(ad["adset_id"], {})
        as_spend = as_data.get("spend", 0)
        as_roas = as_data.get("roas", 0)
        if SCALE_CBO_AD_ATC_ENABLED:
            if spend > SCALE_CBO_AD_ATC_A_SPEND and cost_per_atc > SCALE_CBO_AD_ATC_A_MAX_CPA:
                return "cost/ATC rule A"
            if spend > SCALE_CBO_AD_ATC_B_SPEND and roas < SCALE_CBO_AD_ATC_B_ROAS and cost_per_atc > SCALE_CBO_AD_ATC_B_MAX_CPA:
                return "cost/ATC rule B"
            if spend > SCALE_CBO_AD_ATC_C_SPEND and roas < SCALE_CBO_AD_ATC_C_ROAS:
                return "cost/ATC rule C"
        if SCALE_AD_BAD_DAY_ENABLED and (
            spend > SCALE_AD_BAD_DAY_MIN_SPEND and roas < SCALE_AD_BAD_DAY_AD_ROAS and as_roas < SCALE_AD_BAD_DAY_ADSET_ROAS
        ):
            return "bad day"
        if SCALE_AD_HOG_ENABLED and _is_scale_campaign(ad["campaign_name"]):
            share = spend / as_spend if as_spend > 0 else 0
            if (spend > SCALE_AD_HOG_MIN_SPEND and share >= SCALE_AD_HOG_SHARE
                    and roas < SCALE_AD_HOG_AD_ROAS and as_roas < SCALE_AD_HOG_ADSET_ROAS):
                return "budget hog"
        return None

    scale_ad_restart = 0
    scale_ad_restart_fail = 0
    restart_floors = [
        floor for enabled, floor in (
            (SCALE_CBO_AD_ATC_ENABLED, min(SCALE_CBO_AD_ATC_A_SPEND, SCALE_CBO_AD_ATC_B_SPEND, SCALE_CBO_AD_ATC_C_SPEND)),
            (SCALE_AD_BAD_DAY_ENABLED, SCALE_AD_BAD_DAY_MIN_SPEND),
            (SCALE_AD_HOG_ENABLED, SCALE_AD_HOG_MIN_SPEND),
        ) if enabled
    ]
    if restart_floors:
        restart_floor = min(restart_floors)
        paused_now = {a.ad_id for a in actions if a.action in ("paused", "would_pause")}
        for ad_id, ad in today_ads.items():
            if not (_is_scale_campaign(ad["campaign_name"]) or _is_cbo_campaign(ad["campaign_name"])):
                continue
            if ad_id in paused_now:
                continue
            info = ad_info.get(ad_id, {})
            if info.get("status") != "PAUSED":
                continue
            current_ad_name = info.get("name", ad["ad_name"])
            current_adset_name = info.get("adset_name", ad["adset_name"])
            if any(m in current_adset_name.upper() for m in ("OFF", "RUN")):
                continue
            if any(m in current_ad_name.upper() for m in ("OFF", "RUN")):
                continue
            if ad["spend"] <= restart_floor or _scale_ad_pause_reason(ad) is not None:
                continue

            spend = ad["spend"]
            roas = ad["roas"]
            atcs = ad.get("atcs", 0)
            atc_txt = "0 ATCs" if atcs == 0 else f"cost/ATC ${spend / atcs:.2f}"
            why = f"no ad rule applies now: spend ${spend:.2f}, ROAS {roas:.2f}, {atc_txt}"
            if dry_run:
                action, reason = "would_activate", f"dry run ({why})"
            else:
                success, reason = _update_ad_status(config, ad_id, "ACTIVE")
                if success:
                    action, reason = "activated", why
                    scale_ad_restart += 1
                    logger.info(f"SCALE/CBO AD RESTART: Activated {ad_id} ({current_ad_name}) — {why}")
                else:
                    action = "failed"
                    scale_ad_restart_fail += 1
                    logger.warning(f"SCALE/CBO AD RESTART: Failed to activate {ad_id}: {reason}")
            as_data = adset_roas.get(ad["adset_id"], {})
            actions.append(StopLossAction(
                ad_id=ad_id, ad_name=current_ad_name,
                campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                action=action, reason=reason,
                spend=spend, roas=roas, revenue=ad["revenue"], purchases=ad["purchases"],
                adset_spend=as_data.get("spend", 0), adset_roas=as_data.get("roas", 0),
            ))

    # === Highest Volume ad stop-loss / restart (today's metrics) ===
    hv_stop = 0
    hv_restart = 0
    hv_fail = 0

    if HIGHEST_VOLUME_AD_ENABLED:
        def _hv_campaign(name: str) -> bool:
            return HIGHEST_VOLUME_KEYWORD in " ".join(name.upper().split())

        def _hv_fails(ad: dict) -> bool:
            atcs = ad.get("atcs", 0)
            cost_per_atc = ad["spend"] / atcs if atcs > 0 else float("inf")
            return (ad["spend"] > HIGHEST_VOLUME_AD_SPEND
                    and ad["roas"] < HIGHEST_VOLUME_AD_ROAS
                    and cost_per_atc > HIGHEST_VOLUME_AD_MAX_CPA)

        paused_now = {a.ad_id for a in actions if a.action in ("paused", "would_pause")}
        active_per_adset: dict[str, int] = defaultdict(int)
        for ad_id, ad in today_ads.items():
            if ad_info.get(ad_id, {}).get("status") == "ACTIVE" and ad_id not in paused_now:
                active_per_adset[ad["adset_id"]] += 1

        for ad_id, ad in sorted(today_ads.items(), key=lambda x: -x[1]["spend"]):
            if not _hv_campaign(ad["campaign_name"]) or ad_id in paused_now:
                continue
            info = ad_info.get(ad_id, {})
            status = info.get("status")
            current_ad_name = info.get("name", ad["ad_name"])
            current_adset_name = info.get("adset_name", ad["adset_name"])
            if any(m in current_adset_name.upper() for m in ("OFF", "RUN")):
                continue
            if any(m in current_ad_name.upper() for m in ("OFF", "RUN")):
                continue

            spend = ad["spend"]
            roas = ad["roas"]
            atcs = ad.get("atcs", 0)
            atc_txt = "0 ATCs" if atcs == 0 else f"cost/ATC ${spend / atcs:.2f}"
            adset_id = ad["adset_id"]
            fails = _hv_fails(ad)

            if status == "ACTIVE" and fails:
                if active_per_adset[adset_id] <= 1:
                    continue
                why = (f"spend ${spend:.2f}>${HIGHEST_VOLUME_AD_SPEND:.0f} & ROAS {roas:.2f}<{HIGHEST_VOLUME_AD_ROAS} "
                       f"& {atc_txt} (>${HIGHEST_VOLUME_AD_MAX_CPA:.0f})")
                new_status, verb = "PAUSED", "pause"
            elif status == "PAUSED" and spend > HIGHEST_VOLUME_AD_SPEND and not fails:
                why = f"recovered: spend ${spend:.2f}, ROAS {roas:.2f}, {atc_txt}"
                new_status, verb = "ACTIVE", "activate"
            else:
                continue

            if dry_run:
                action, reason = f"would_{verb}", f"dry run ({why})"
                if verb == "pause":
                    active_per_adset[adset_id] -= 1
            else:
                success, reason = _update_ad_status(config, ad_id, new_status)
                if success:
                    action = "paused" if verb == "pause" else "activated"
                    reason = why
                    if verb == "pause":
                        hv_stop += 1
                        active_per_adset[adset_id] -= 1
                    else:
                        hv_restart += 1
                    logger.info(f"HIGHEST VOLUME AD {verb.upper()}: {ad_id} ({current_ad_name}) — {why}")
                else:
                    action = "failed"
                    hv_fail += 1
                    logger.warning(f"HIGHEST VOLUME AD {verb.upper()}: failed on {ad_id}: {reason}")

            as_data = adset_roas.get(adset_id, {})
            actions.append(StopLossAction(
                ad_id=ad_id, ad_name=current_ad_name,
                campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                action=action, reason=reason,
                spend=spend, roas=roas, revenue=ad["revenue"], purchases=ad["purchases"],
                adset_spend=as_data.get("spend", 0), adset_roas=as_data.get("roas", 0),
            ))

    # === TESTING ad-level stop-loss / restart (rolling 7d metrics) ===
    testing_ad_stop = 0
    testing_ad_restart = 0
    testing_ad_fail = 0

    if TESTING_AD_7D_ENABLED:
        try:
            testing_7d = _fetch_testing_ads_7d(config)
        except Exception as e:
            logger.error(f"TESTING 7d fetch failed: {e}")
            testing_7d = {}
    else:
        testing_7d = {}

    if testing_7d:
        try:
            testing_ad_info = fetch_ad_statuses(config, ad_ids=set(testing_7d.keys()))
        except Exception as e:
            logger.error(f"TESTING ad status fetch failed: {e}")
            testing_ad_info = {}

        for ad_id, ad in testing_7d.items():
            info = testing_ad_info.get(ad_id, {})
            status = info.get("status", "UNKNOWN")
            current_ad_name = info.get("name", ad["ad_name"])
            current_adset_name = info.get("adset_name", ad["adset_name"])

            # Skip markers
            if "OFF" in current_adset_name.upper():
                continue
            if "RUN" in current_ad_name.upper():
                continue

            spend = ad["spend"]
            roas = ad["roas"]
            purchases = ad["purchases"]
            atcs = ad["atcs"]
            cost_per_atc = ad["cost_per_atc"]

            # Spend gate for both directions
            if spend <= TESTING_AD_SPEND_THRESHOLD_7D:
                continue

            # Cheap-ATC protection: keep an ad running unconditionally if
            # CPA/ATC < $5. Only applies when there ARE ATCs — 0 ATCs still
            # trips the pause. No spend or ROAS ceiling — sub-$5 ATC signal
            # is trusted regardless.
            cheap_atc_protected = (
                atcs > 0
                and cost_per_atc < TESTING_AD_CHEAP_ATC_PROTECT
            )

            # STOP: ACTIVE + 7d spend > $30 + (ROAS < 1.6 OR 0 purchases)
            #       AND NOT cheap-ATC-protected
            if (status == "ACTIVE"
                and (roas < TESTING_AD_ROAS_THRESHOLD_7D or purchases == 0)
                and not cheap_atc_protected):
                if dry_run:
                    action, reason = "would_pause", "dry run"
                else:
                    success, reason = _update_ad_status(config, ad_id, "PAUSED")
                    if success:
                        action = "paused"
                        testing_ad_stop += 1
                        logger.info(f"TESTING AD STOP (7d): Paused {ad_id} ({current_ad_name}) — 7d spend ${spend:.2f}, ROAS {roas:.2f}, {atcs} ATC, CPA/ATC ${cost_per_atc:.2f}")
                    else:
                        action = "failed"
                        testing_ad_fail += 1
                        logger.warning(f"TESTING AD STOP (7d): Failed to pause {ad_id}: {reason}")

                actions.append(StopLossAction(
                    ad_id=ad_id, ad_name=current_ad_name,
                    campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                    action=action, reason=f"7d: {reason}" if action != "failed" else reason,
                    spend=spend, roas=roas, revenue=ad["revenue"], purchases=ad["purchases"],
                    adset_spend=0.0, adset_roas=0.0,
                ))
                continue

            # RESTART: PAUSED + 7d spend > $30 + 7d ROAS >= 1.6 + purchases > 0
            # (mirror of the pause condition — recovers only when both the ROAS
            # bar is met AND at least one purchase landed in the 7d window)
            if status == "PAUSED" and roas >= TESTING_AD_ROAS_THRESHOLD_7D and purchases > 0:
                if dry_run:
                    action, reason = "would_activate", "dry run"
                else:
                    success, reason = _update_ad_status(config, ad_id, "ACTIVE")
                    if success:
                        action = "activated"
                        testing_ad_restart += 1
                        logger.info(f"TESTING AD RESTART (7d): Activated {ad_id} ({current_ad_name}) — 7d spend ${spend:.2f}, ROAS {roas:.2f}")
                    else:
                        action = "failed"
                        testing_ad_fail += 1
                        logger.warning(f"TESTING AD RESTART (7d): Failed to activate {ad_id}: {reason}")

                actions.append(StopLossAction(
                    ad_id=ad_id, ad_name=current_ad_name,
                    campaign_name=ad["campaign_name"], adset_name=current_adset_name,
                    action=action, reason=f"7d: {reason}" if action != "failed" else reason,
                    spend=spend, roas=roas, revenue=ad["revenue"], purchases=ad["purchases"],
                    adset_spend=0.0, adset_roas=0.0,
                ))

    logger.info(
        f"Stop-loss complete: "
        f"AD (TESTING 7d): {testing_ad_stop} paused, {testing_ad_restart} activated, {testing_ad_fail} failed │ "
        f"ADSET (SCALE): {scale_stop} paused, {scale_restart} activated, {scale_fail} failed │ "
        f"ADSET (TESTING): {testing_stop} paused, {testing_restart} activated, {testing_fail} failed │ "
        f"AD (TESTING cull): {testing_cull_stop} paused, {testing_cull_fail} failed │ "
        f"ADSET (TESTING surf): {testing_surf} scaled, {testing_surf_fail} failed │ "
        f"ADSET (CBO): {cbo_stop} paused, {cbo_restart} activated, {cbo_fail} failed │ "
        f"AD (CBO MIK/LED): {cbo_ad_stop} paused, {cbo_ad_restart} activated, {cbo_ad_fail} failed │ "
        f"AD (SCALE+CBO): {scale_cbo_ad_stop} paused, {scale_cbo_ad_restart} activated, {scale_cbo_ad_fail} failed │ "
        f"AD (SCALE hog): {scale_hog_stop} paused, {scale_hog_fail} failed │ "
        f"AD (SCALE/CBO bad day): {bad_day_stop} paused, {bad_day_fail} failed │ "
        f"AD (SCALE/CBO cost/ATC): {atc_stop} paused, {atc_fail} failed │ "
        f"AD (SCALE/CBO restart): {scale_ad_restart} activated, {scale_ad_restart_fail} failed │ "
        f"AD (TESTING cull restart): {testing_cull_restart} activated │ "
        f"AD (Highest Volume): {hv_stop} paused, {hv_restart} activated, {hv_fail} failed"
    )
    return actions, adset_actions


def build_stop_loss_slack_message(
    ad_actions: list[StopLossAction],
    adset_actions: list[AdsetAction],
    dry_run: bool,
) -> dict | None:
    """
    Build intra-day Slack message combining ad + adset actions.
    Returns None when nothing happened (keeps the channel quiet).
    """
    now = datetime.now(AEST).strftime("%d %b %H:%M %Z")
    mode = "DRY RUN" if dry_run else "LIVE"

    ad_paused = [a for a in ad_actions if a.action in ("paused", "would_pause")]
    ad_activated = [a for a in ad_actions if a.action in ("activated", "would_activate")]
    ad_failed = [a for a in ad_actions if a.action == "failed"]

    as_paused = [a for a in adset_actions if a.action in ("paused", "would_pause")]
    as_activated = [a for a in adset_actions if a.action in ("activated", "would_activate")]
    as_failed = [a for a in adset_actions if a.action == "failed"]
    as_scaled = [a for a in adset_actions if a.action in ("scaled", "would_scale")]

    if not (ad_paused or ad_activated or ad_failed or as_paused or as_activated or as_failed or as_scaled):
        return None

    blocks = []
    blocks.append({
        "type": "header",
        "text": {"type": "plain_text", "text": f"⛔ Stop-Loss Report — {now}"}
    })

    summary_parts = []
    ad_total_p = len(ad_paused) + len(as_paused)
    ad_total_a = len(ad_activated) + len(as_activated)
    ad_total_f = len(ad_failed) + len(as_failed)
    if ad_total_p:
        summary_parts.append(f"🔴 {ad_total_p} paused")
    if ad_total_a:
        summary_parts.append(f"🟢 {ad_total_a} activated")
    if as_scaled:
        summary_parts.append(f"📈 {len(as_scaled)} scaled")
    if ad_total_f:
        summary_parts.append(f"⚠️ {ad_total_f} failed")

    blocks.append({
        "type": "section",
        "text": {"type": "mrkdwn", "text": (
            f"*[{mode}]* " + " │ ".join(summary_parts) + "\n"
            f"_SCALE adset: {'ON — stop spend>$'+str(int(SCALE_ADSET_SPEND_THRESHOLD))+' & ROAS<'+str(SCALE_ADSET_ROAS_THRESHOLD)+', restart mirror' if SCALE_ADSET_ENABLED else 'PAUSED (flag off)'}_\n"
            f"_TESTING adset: {('ON — early: '+(('spend>$'+str(int(TESTING_ADSET_EARLY_SPEND))+' & (0 ATCs/checkouts OR cost/ATC>$'+str(int(TESTING_ADSET_EARLY_COST_PER_EVENT))+')') if TESTING_ADSET_EARLY_ENABLED else 'off')+' | ROAS check: spend>max($'+str(int(TESTING_ADSET_CEILING_MIN_SPEND))+', '+str(int(TESTING_ADSET_CEILING_BUDGET_SHARE*100))+'% budget) & ROAS<'+str(TESTING_ADSET_ROAS)) if TESTING_ADSET_ENABLED else 'PAUSED (flag off)'}_\n"
            f"_TESTING ad cull: {('ON — fast: spend>$'+str(int(TESTING_AD_CULL_FAST_SPEND))+' & (0 ATCs OR CPA/ATC>$'+str(int(TESTING_AD_CULL_FAST_CPA_ATC))+') | late: spend>$'+str(int(TESTING_AD_CULL_LATE_SPEND))+' & (ROAS<'+str(TESTING_AD_CULL_LATE_ROAS)+' OR 0p) | protect CPA/ATC<$'+str(int(TESTING_AD_CULL_CHEAP_ATC_PROTECT))+' | never last ad') if TESTING_AD_CULL_ENABLED else 'PAUSED (flag off)'}_\n"
            f"_TESTING surf: {('ON — spend>='+str(int(TESTING_SURF_SPEND_SHARE*100))+'% of budget & ROAS>='+str(TESTING_SURF_MIN_ROAS)+' → 2x budget (cap $'+str(int(TESTING_SURF_MAX_BUDGET))+'), reset to $'+str(int(TESTING_SURF_BASE_BUDGET))+' at midnight') if TESTING_SURF_ENABLED else 'PAUSED (flag off)'}_\n"
            f"_TESTING ad (7d): {'ON' if TESTING_AD_7D_ENABLED else 'PAUSED (flag off)'}_\n"
            f"_CBO adset: {'ON — stop spend>$'+str(int(CBO_ADSET_SPEND_THRESHOLD))+' & ROAS<'+str(CBO_ADSET_ROAS_THRESHOLD)+', restart mirror' if CBO_ADSET_ENABLED else 'PAUSED (flag off)'}_\n"
            f"_Highest Volume ad: {('ON — spend>$'+str(int(HIGHEST_VOLUME_AD_SPEND))+' & ROAS<'+str(HIGHEST_VOLUME_AD_ROAS)+' & cost/ATC>$'+str(int(HIGHEST_VOLUME_AD_MAX_CPA))+', restart when it no longer applies') if HIGHEST_VOLUME_AD_ENABLED else 'PAUSED (flag off)'}_\n"
            f"_SCALE/CBO ad cost/ATC: {('ON — spend>$'+str(int(SCALE_CBO_AD_ATC_A_SPEND))+' & cost/ATC>$'+str(int(SCALE_CBO_AD_ATC_A_MAX_CPA))+' | spend>$'+str(int(SCALE_CBO_AD_ATC_B_SPEND))+' & ROAS<'+str(SCALE_CBO_AD_ATC_B_ROAS)+' & cost/ATC>$'+str(int(SCALE_CBO_AD_ATC_B_MAX_CPA))+' | spend>$'+str(int(SCALE_CBO_AD_ATC_C_SPEND))+' & ROAS<'+str(SCALE_CBO_AD_ATC_C_ROAS)+', back on at midnight') if SCALE_CBO_AD_ATC_ENABLED else 'PAUSED (flag off)'}_\n"
            f"_SCALE/CBO ad bad day: {('ON — ad spend>$'+str(int(SCALE_AD_BAD_DAY_MIN_SPEND))+' & ad ROAS<'+str(SCALE_AD_BAD_DAY_AD_ROAS)+' & adset ROAS<'+str(SCALE_AD_BAD_DAY_ADSET_ROAS)+', back on at midnight') if SCALE_AD_BAD_DAY_ENABLED else 'PAUSED (flag off)'}_\n"
            f"_SCALE ad hog: {('ON — ad spend>$'+str(int(SCALE_AD_HOG_MIN_SPEND))+' & >='+str(int(SCALE_AD_HOG_SHARE*100))+'% of adset spend & ad ROAS<'+str(SCALE_AD_HOG_AD_ROAS)+' & adset ROAS<'+str(SCALE_AD_HOG_ADSET_ROAS)+', never last ad') if SCALE_AD_HOG_ENABLED else 'PAUSED (flag off)'}_\n"
            f"_SCALE+CBO ad: {'ON' if SCALE_CBO_AD_ENABLED else 'PAUSED (flag off)'}"
            f" — gate: adset spend>\\${int(SCALE_CBO_AD_ADSET_SPEND_GATE)} & adset ROAS<{SCALE_CBO_AD_ADSET_ROAS_GATE} & ad ROAS<{SCALE_CBO_AD_ROAS_THRESHOLD};"
            f" A) spend>\\${int(SCALE_CBO_AD_SPEND_THRESHOLD)} & CPA/ATC>\\${int(SCALE_CBO_AD_CPA_ATC_THRESHOLD)}"
            f" | B) spend>\\${int(SCALE_CBO_AD_SPEND_THRESHOLD_GRACE)} (grace)_\n"
            f"_CBO ad (per adset keyword) stop/restart: " + " | ".join(
                f"{kw} spend>${int(t)} & ROAS{{<,>=}}{CBO_AD_ROAS_THRESHOLD}"
                for kw, t in CBO_AD_KEYWORD_SPEND_THRESHOLDS.items()
            ) + "_"
        )}
    })

    blocks.append({"type": "divider"})

    MAX_DISPLAY = 10

    def _format_ad(a: StopLossAction, emoji: str) -> str:
        cpa_line = ""
        if a.purchases > 0:
            cpa = a.spend / a.purchases
            cpa_line = f" │ CPA: ${cpa:.2f}"
        # TESTING 7d ad actions carry adset_spend=0 (no adset aggregate). Label
        # the window and skip the misleading "Adset: spend $0" line for those.
        is_7d = "7d" in (a.reason or "")
        window = "7d" if is_7d else "Today"
        lines = [
            f"{emoji} *{a.ad_name}*",
            f"Campaign: `{a.campaign_name}` │ Adset: `{a.adset_name}`",
            f"Ad ({window}): spend ${a.spend:.2f} │ ROAS {a.roas:.2f}x │ Rev ${a.revenue:.2f} │ {a.purchases} purchases{cpa_line}",
        ]
        if a.adset_spend > 0 or a.adset_roas > 0:
            lines.append(f"Adset: spend ${a.adset_spend:.2f} │ ROAS {a.adset_roas:.2f}x")
        return "\n".join(lines)

    def _format_adset(a: AdsetAction, emoji: str) -> str:
        cpa_line = ""
        if a.purchases > 0:
            cpa = a.spend / a.purchases
            cpa_line = f" │ CPA: ${cpa:.2f}"
        return (
            f"{emoji} *Adset: {a.adset_name}*\n"
            f"Campaign: `{a.campaign_name}`\n"
            f"Spend ${a.spend:.2f} │ ROAS {a.roas:.2f}x │ Rev ${a.revenue:.2f} │ {a.purchases} purchases{cpa_line}"
        )

    def _add_section(title: str, items: list, formatter):
        if not items:
            return
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": title}})
        for a in items[:MAX_DISPLAY]:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": formatter(a)}})
        overflow = len(items) - min(MAX_DISPLAY, len(items))
        if overflow > 0:
            blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"_+{overflow} more_"}]})
        blocks.append({"type": "divider"})

    _add_section("🔴 *Adsets paused (stop-loss)*", as_paused, lambda a: _format_adset(a, "🔴"))
    _add_section("🟢 *Adsets activated (restart)*", as_activated, lambda a: _format_adset(a, "🟢"))
    _add_section("📈 *Adsets scaled (surf)*", as_scaled, lambda a: _format_adset(a, "📈") + f"\n_{a.reason}_")
    _add_section("🔴 *Ads paused (stop-loss)*", ad_paused, lambda a: _format_ad(a, "🔴"))
    _add_section("🟢 *Ads activated (restart)*", ad_activated, lambda a: _format_ad(a, "🟢"))

    if ad_failed or as_failed:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "⚠️ *Failed (needs manual action)*"}})
        for a in as_failed[:MAX_DISPLAY]:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": _format_adset(a, "⚠️") + f"\n_{a.reason}_"}})
        for a in ad_failed[:MAX_DISPLAY]:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": _format_ad(a, "⚠️") + f"\n_{a.reason}_"}})

    return {"blocks": blocks}


def send_stop_loss_report(
    ad_actions: list[StopLossAction],
    adset_actions: list[AdsetAction],
    dry_run: bool,
    config: Config,
) -> bool:
    """Send stop-loss report to Slack. Quiet if nothing happened."""
    payload = build_stop_loss_slack_message(ad_actions, adset_actions, dry_run)
    if payload is None:
        return True

    try:
        resp = requests.post(config.slack_webhook_url, json=payload, timeout=10)
        if not resp.ok:
            logger.error(f"Slack rejected stop-loss report: {resp.status_code} — {resp.text[:300]}")
            return False
        return True
    except requests.RequestException as e:
        logger.error(f"Failed to send stop-loss report: {e}")
        return False
