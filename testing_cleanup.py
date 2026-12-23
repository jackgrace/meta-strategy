"""
TESTING ad clean-up. Runs daily at 12:05am AEST, before the midnight restart.

Looks at every ACTIVE ad in a campaign whose name contains TESTING, created
more than 7 days ago, over the last 7 complete days (same as Ads Manager's
"Last 7 days", today excluded):

  1. 7d spend > $175 & 7d ROAS < 1.0  -> pause + rename "<name> - OFF LOW ROAS"
  2. 7d spend < $10, and the ad's adset spent >= $150 in those 7 days
                                       -> pause + rename "<name> - OFF LOW SPEND"
     (an ad in a small-budget adset is starved, not rejected — left alone)

SCALE campaigns (SCALE as a word in the name, incl. SCALE | CBO) and every
other campaign (ALL_LOW_SPEND_ENABLED) get rule 2 (LOW SPEND) only.

ALL campaigns, ad older than 7 days:
  3. 7d spend > $150 & 7d ROAS < 1.0 & cost/ATC > 1.25x the other ads in its
     adset over the same 7 days  -> pause + rename "<name> - OFF LOW ROAS"
     (0 ATCs counts as infinitely expensive; if the other ads have no ATCs
      there is nothing to compare against and the ad is left alone.
      OFF is needed or the midnight restart switches it straight back on)

ALL campaigns except TESTING, slow bleeders (spend too low per day for the
3-day rules to see):
  4. 14d spend >= $300 & 14d ROAS < 0.9  -> pause + rename "<name> - OFF LOW ROAS"

Ads with no delivery in the window count as $0 spend. Skips ads / adsets
with OFF or RUN in the name. OFF keeps them off at midnight.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import requests

from config import Config
from meta_api import API_BASE
from midnight_restart import _http_get_json
from scale_retire import _rename
from testing_ad_rules import _aggregate, _fetch_daily, _today
from stop_loss import _is_scale_campaign, _is_testing_campaign, _update_ad_status

logger = logging.getLogger(__name__)

TESTING_CLEANUP_ENABLED = True
SCALE_LOW_SPEND_ENABLED = True
ALL_LOW_SPEND_ENABLED = True  # LOW SPEND on every campaign, not just TESTING / SCALE
MIN_AD_AGE_DAYS = 7
LOW_ROAS_ENABLED = False      # off: 90-day replay — the ads it stops went on to earn 1.16 (testing average), 3 good ads lost
LOW_ROAS_SPEND = 175.0
LOW_ROAS = 1.0
LOW_SPEND = 10.0
LOW_SPEND_MIN_ADSET_SPEND = 150.0   # adset must have had real budget to compete for
# Non-TESTING (scaling) ads use a slower clean-up: Meta rotates idle scaling ads back in, so the
# 7-day version cut ads that later came back as winners (8 in 90 days). An ad that has been idle
# for 14 days is treated as dead:  ad >= 14 days old & 14d spend < $5 & ad set 14d spend >= $150.
SCALE_LOW_SPEND_DAYS = 14
SCALE_LOW_SPEND = 5.0
SCALE_LOW_SPEND_MIN_ADSET_SPEND = 150.0
ALL_LOW_ROAS_ENABLED = False  # OFF LOW ROAS off; OFF LOW SPEND still runs
ALL_LOW_ROAS_SPEND = 150.0
ALL_LOW_ROAS = 1.0
ALL_LOW_ROAS_ATC_MULT = 1.25
# Faster rules, last 3 complete days, every campaign except TESTING:
FAST_RULES_ENABLED = True
# A is off: 90-day replay — of 1,715 scaling ads it would have stopped, 17 came back as winners
# ($200+ at 1.3+, e.g. two LED-PRO-1 copies, $9.5k at 1.53-1.76); Meta rotates idle ads back in.
STARVE_ENABLED = False
STARVE_MIN_AGE_DAYS = 5        # A. ad >= 5 days old & 3d spend < $5 & adset 3d >= $150 -> OFF LOW SPEND
STARVE_SPEND_3D = 5.0
STARVE_ADSET_SPEND_3D = 150.0
NO_ATC_SPEND_3D = 100.0        # B. 3d spend > $100 & 0 ATCs                        -> OFF NO ATC
# C is off: 90-day replay — it would have stopped 150 scaling ads that went on to earn 1.30 on $149k.
LOSER_3D_ENABLED = False
LOSER_SPEND_3D = 150.0         # C. 3d spend > $150 & 3d ROAS < 0.8                 -> OFF LOW ROAS
LOSER_ROAS_3D = 0.8
# TESTING, last 3 complete days (never touches ROAS >= 1.0):
# off: 90-day replay — ads stopped by the 3-day LOW ROAS / HIGH CPATC rules went on to earn 1.16-1.18
# (the testing average) and 2-5 good ads were lost; fast_testing's ad-set rules replace them.
TESTING_FAST_RULES_ENABLED = False
T_ATC_SPEND_3D = 100.0         # B. spend > $100 & cost/ATC > $15 & ROAS < 1.0 -> OFF HIGH CPATC
T_ATC_COST = 15.0
T_LOSER_SPEND_3D = 200.0       # C. spend > $200 & ROAS < 1.0                  -> OFF LOW ROAS
T_LOSER_ROAS = 1.0  # and cost/ATC > 1.25x the other ads in its adset (7d)
# Slow bleeders, last 14 complete days, every campaign except TESTING:
# Off: 90-day replay — the 91 ads it would have stopped went on to earn 1.36 ($300 is too little to judge).
SLOW_BLEED_ENABLED = False
SLOW_BLEED_DAYS = 14
SLOW_BLEED_SPEND = 300.0       # 14d spend >= $300 & 14d ROAS < 0.9 -> OFF LOW ROAS
SLOW_BLEED_ROAS = 0.9
# LOW ROAS STOPS FOR SCALING ADS ARE OFF (owner's decision, 23 Dec 2026): no scaling ad is turned
# off for its own ROAS. Story / top-of-funnel ads get cheap clicks but few sales of their own, and
# Meta keeps giving them delivery for a reason. Scaling is judged on the whole campaign instead.
# NO ATC and the 14-day LOW SPEND clean-up still run; neither looks at ROAS.
# Backstop, last 7 complete days, every campaign except TESTING:
# 7d spend >= $400 & 7d ROAS < 0.5 -> OFF LOW ROAS  (90-day replay: 15 ads stopped, no good ad lost)
BACKSTOP_ENABLED = False
BACKSTOP_SPEND_7D = 400.0
BACKSTOP_ROAS_7D = 0.5
# Second tier: 7d spend >= $1,000 & 7d ROAS < 1.0 -> OFF LOW ROAS
# (90-day replay: 19 ads stopped, their later $31k earned 0.99, no strong ad lost;
#  the same 1.0 line at $400 would have stopped 53 ads including LED-PRO-3)
BACKSTOP2_ENABLED = False
BACKSTOP2_SPEND_7D = 1000.0
BACKSTOP2_ROAS_7D = 1.0
# ...unless the ad's 14-day ROAS is still >= 1.3: then a weak week is a dip, not a decline.
# (History: ads killed with 14d >= 1.3 went on to 1.32; with 14d < 1.0 they went on to 0.90.
#  Dec 12 it killed 1454920196852433 - Copy at 7d 0.94 while its 14d was 2.14.)
BACKSTOP2_SPARE_ROAS_14D = 1.3


@dataclass
class CleanupAction:
    ad_id: str
    ad_name: str
    adset_name: str
    campaign_name: str
    spend_7d: float
    roas_7d: float
    label: str      # "LOW ROAS" | "LOW SPEND"
    action: str     # would_retire | retired | paused (rename failed) | failed
    reason: str = ""


def _group(campaign_name: str) -> str | None:
    if _is_testing_campaign(campaign_name):
        return "testing" if TESTING_CLEANUP_ENABLED else None
    if _is_scale_campaign(campaign_name):
        return "scale" if SCALE_LOW_SPEND_ENABLED else None
    return "other" if ALL_LOW_SPEND_ENABLED else None


def _peer_cpa(ad: dict, adset: dict) -> float:
    """Cost per ATC of the other ads in the adset (the ad itself left out). 0 = no data."""
    peer_atcs = adset.get("atcs", 0) - ad.get("atcs", 0)
    peer_spend = adset.get("spend", 0.0) - ad.get("spend", 0.0)
    return peer_spend / peer_atcs if peer_atcs > 0 and peer_spend > 0 else 0.0


def _atc_too_expensive(ad: dict, adset: dict) -> bool:
    peer = _peer_cpa(ad, adset)
    if peer <= 0:
        return False   # nothing to compare against
    cpa = ad["spend"] / ad["atcs"] if ad.get("atcs") else float("inf")
    return cpa > ALL_LOW_ROAS_ATC_MULT * peer


def _fast_rule(ad: dict, m3: dict, adset3: dict, now: datetime) -> tuple[str, str] | None:
    """3-day rules. Returns (label, reason) or None."""
    s3 = m3.get("spend", 0.0)
    if _is_testing_campaign(ad["campaign_name"]):
        if not TESTING_FAST_RULES_ENABLED:
            return None
        r3 = m3.get("revenue", 0.0) / s3 if s3 else 0.0
        if s3 > T_LOSER_SPEND_3D and r3 < T_LOSER_ROAS:
            return "LOW ROAS", f"TESTING 3d spend ${s3:.2f} > ${T_LOSER_SPEND_3D:.0f} & ROAS {r3:.2f} < {T_LOSER_ROAS:g}"
        atcs = m3.get("atcs", 0)
        cpa = s3 / atcs if atcs else float("inf")
        if s3 > T_ATC_SPEND_3D and cpa > T_ATC_COST and r3 < T_LOSER_ROAS:
            cpa_txt = f"${cpa:.2f}/ATC" if atcs else "0 ATCs"
            return "HIGH CPATC", f"TESTING 3d spend ${s3:.2f} > ${T_ATC_SPEND_3D:.0f}, {cpa_txt} > ${T_ATC_COST:.0f}, ROAS {r3:.2f} < {T_LOSER_ROAS:g}"
        return None
    if not FAST_RULES_ENABLED:
        return None
    if s3 > NO_ATC_SPEND_3D and m3.get("atcs", 0) == 0:
        return "NO ATC", f"3d spend ${s3:.2f} > ${NO_ATC_SPEND_3D:.0f} with 0 ATCs"
    r3 = m3.get("revenue", 0.0) / s3 if s3 else 0.0
    if LOSER_3D_ENABLED and s3 > LOSER_SPEND_3D and r3 < LOSER_ROAS_3D:
        return "LOW ROAS", f"3d spend ${s3:.2f} > ${LOSER_SPEND_3D:.0f} & 3d ROAS {r3:.2f} < {LOSER_ROAS_3D}"
    try:
        age_ok = now - datetime.fromisoformat(ad["created_time"]) >= timedelta(days=STARVE_MIN_AGE_DAYS)
    except ValueError:
        age_ok = False
    if STARVE_ENABLED and age_ok and s3 < STARVE_SPEND_3D and adset3.get("spend", 0.0) >= STARVE_ADSET_SPEND_3D:
        return "LOW SPEND", f"3d spend ${s3:.2f} < ${STARVE_SPEND_3D:.0f} (adset 3d ${adset3.get('spend', 0.0):.0f}), ad >{STARVE_MIN_AGE_DAYS} days old"
    return None


def _fetch_active_ads(config: Config) -> list[dict]:
    url = f"{API_BASE}/{config.meta_ad_account_id}/ads"
    params = {
        "access_token": config.meta_access_token,
        "fields": "id,name,created_time,campaign{name},adset{id,name}",
        "limit": 500,
        "filtering": '[{"field":"effective_status","operator":"IN","value":["ACTIVE"]}]',
    }
    ads = []
    first = True
    while url:
        data = _http_get_json(config, url, params if first else None)
        first = False
        for row in data.get("data", []):
            campaign = (row.get("campaign") or {}).get("name", "")
            group = _group(campaign)
            if not group and not ALL_LOW_ROAS_ENABLED:
                continue
            ads.append({
                "group": group,
                "id": row["id"],
                "name": row.get("name", "Unknown"),
                "created_time": row.get("created_time", ""),
                "campaign_name": campaign,
                "adset_id": (row.get("adset") or {}).get("id", ""),
                "adset_name": (row.get("adset") or {}).get("name", "Unknown"),
            })
        url = data.get("paging", {}).get("next")
    logger.info(f"Clean-up: {len(ads)} active ads in scope")
    return ads


def run_testing_cleanup(config: Config, dry_run: bool = False) -> list[CleanupAction]:
    if not (TESTING_CLEANUP_ENABLED or SCALE_LOW_SPEND_ENABLED or ALL_LOW_SPEND_ENABLED or ALL_LOW_ROAS_ENABLED):
        logger.info("Clean-up: DISABLED — skipping")
        return []

    active = _fetch_active_ads(config)
    if not active:
        return []
    # Last 14 complete days (today excluded), every campaign, one query;
    # the 7-day and 3-day rules use their own slices of it.
    yesterday = _today() - timedelta(days=1)
    fetch_days = max(SLOW_BLEED_DAYS if SLOW_BLEED_ENABLED else 7, SCALE_LOW_SPEND_DAYS)
    rows14 = _fetch_daily(config, None, lambda _n: True, "all", yesterday - timedelta(days=fetch_days - 1), yesterday,
                          active_only=True)
    metrics14 = _aggregate(rows14, "ad_id")
    adset_metrics14 = _aggregate(rows14, "adset_id")
    rows = [r for r in rows14 if r["date"] >= yesterday - timedelta(days=6)]
    metrics = _aggregate(rows, "ad_id")
    adset_metrics = _aggregate(rows, "adset_id")
    rows3 = [r for r in rows if r["date"] >= yesterday - timedelta(days=2)]
    metrics3 = _aggregate(rows3, "ad_id")
    adset_metrics3 = _aggregate(rows3, "adset_id")

    now = datetime.now(timezone.utc)
    actions: list[CleanupAction] = []
    for ad in active:
        upper = (ad["name"] + " " + ad["adset_name"]).upper()
        if "OFF" in upper or "RUN" in upper:
            continue
        m = metrics.get(ad["id"], {})
        spend = m.get("spend", 0.0)
        roas = m.get("revenue", 0.0) / spend if spend else 0.0
        try:
            old_enough = now - datetime.fromisoformat(ad["created_time"]) >= timedelta(days=MIN_AD_AGE_DAYS)
        except ValueError:
            old_enough = False

        fast = _fast_rule(ad, metrics3.get(ad["id"], {}), adset_metrics3.get(ad["adset_id"], {}), now)
        m14 = metrics14.get(ad["id"], {})
        s14 = m14.get("spend", 0.0)
        r14 = m14.get("revenue", 0.0) / s14 if s14 else 0.0
        if fast:
            label, why = fast
        elif BACKSTOP_ENABLED and not _is_testing_campaign(ad["campaign_name"]) \
                and spend >= BACKSTOP_SPEND_7D and roas < BACKSTOP_ROAS_7D:
            label, why = "LOW ROAS", (f"7d spend ${spend:.2f} ≥ ${BACKSTOP_SPEND_7D:.0f} & 7d ROAS {roas:.2f} < "
                                      f"{BACKSTOP_ROAS_7D:g} (backstop)")
        elif BACKSTOP2_ENABLED and not _is_testing_campaign(ad["campaign_name"]) \
                and spend >= BACKSTOP2_SPEND_7D and roas < BACKSTOP2_ROAS_7D \
                and not (s14 > 0 and r14 >= BACKSTOP2_SPARE_ROAS_14D):
            label, why = "LOW ROAS", (f"7d spend ${spend:.2f} ≥ ${BACKSTOP2_SPEND_7D:,.0f} & 7d ROAS {roas:.2f} < "
                                      f"{BACKSTOP2_ROAS_7D:g} (backstop)")
        elif SLOW_BLEED_ENABLED and not _is_testing_campaign(ad["campaign_name"]) \
                and s14 >= SLOW_BLEED_SPEND and r14 < SLOW_BLEED_ROAS:
            label, why = "LOW ROAS", (f"{SLOW_BLEED_DAYS}d spend ${s14:.2f} ≥ ${SLOW_BLEED_SPEND:.0f} "
                                      f"& {SLOW_BLEED_DAYS}d ROAS {r14:.2f} < {SLOW_BLEED_ROAS:g} (slow bleeder)")
        elif ALL_LOW_ROAS_ENABLED and old_enough and spend > ALL_LOW_ROAS_SPEND and roas < ALL_LOW_ROAS \
                and _atc_too_expensive(m, adset_metrics.get(ad["adset_id"], {})):
            cpa_txt = f"${spend / m['atcs']:.2f}/ATC" if m.get("atcs") else "0 ATCs"
            label, why = "LOW ROAS", (f"7d spend ${spend:.2f} > ${ALL_LOW_ROAS_SPEND:.0f} & ROAS {roas:.2f} < {ALL_LOW_ROAS} "
                                      f"& {cpa_txt} > {ALL_LOW_ROAS_ATC_MULT:g}x adset peers ${_peer_cpa(m, adset_metrics.get(ad['adset_id'], {})):.2f}")
        elif not old_enough or not ad["group"]:
            continue
        elif LOW_ROAS_ENABLED and ad["group"] == "testing" and spend > LOW_ROAS_SPEND and roas < LOW_ROAS:
            label, why = "LOW ROAS", f"7d spend ${spend:.2f} > ${LOW_ROAS_SPEND:.0f} & ROAS {roas:.2f} < {LOW_ROAS}"
        elif ad["group"] != "testing":
            # Scaling / other: idle for 14 days -> dead.
            try:
                age_ok = now - datetime.fromisoformat(ad["created_time"]) >= timedelta(days=SCALE_LOW_SPEND_DAYS)
            except ValueError:
                age_ok = False
            adset_spend14 = adset_metrics14.get(ad["adset_id"], {}).get("spend", 0.0)
            if not age_ok or s14 >= SCALE_LOW_SPEND or adset_spend14 < SCALE_LOW_SPEND_MIN_ADSET_SPEND:
                continue
            label, why = "LOW SPEND", (f"{SCALE_LOW_SPEND_DAYS}d spend ${s14:.2f} < ${SCALE_LOW_SPEND:.0f} "
                                       f"(adset {SCALE_LOW_SPEND_DAYS}d ${adset_spend14:.0f})")
        elif spend < LOW_SPEND:
            adset_spend = adset_metrics.get(ad["adset_id"], {}).get("spend", 0.0)
            if adset_spend < LOW_SPEND_MIN_ADSET_SPEND:
                continue  # small-budget adset: the ad was starved, not rejected
            label, why = "LOW SPEND", f"7d spend ${spend:.2f} < ${LOW_SPEND:.0f} (adset 7d ${adset_spend:.0f})"
        else:
            continue

        act = CleanupAction(ad["id"], ad["name"], ad["adset_name"], ad["campaign_name"],
                            spend, roas, label, "would_retire", why)
        if not dry_run:
            ok, err = _update_ad_status(config, ad["id"], "PAUSED")
            if not ok:
                act.action, act.reason = "failed", f"{why} — pause failed: {err}"
            else:
                renamed, rerr = _rename(config, ad["id"], f"{ad['name']} - OFF {label}")
                if renamed:
                    act.action = "retired"
                else:
                    act.action, act.reason = "paused (rename failed)", f"{why} — rename failed: {rerr}"
        logger.info(f"Testing clean-up: {act.action} {ad['id']} ({ad['name']}) — {act.reason}")
        actions.append(act)
    return actions


def send_testing_cleanup_report(actions: list[CleanupAction], dry_run: bool, config: Config) -> bool:
    if not actions:
        return True
    mode = "DRY RUN" if dry_run else "LIVE"
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"🧹 Ad clean-up — {len(actions)}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": (
            f"*[{mode}]* Last 7 complete days. "
            + (f"All campaigns, ads >{MIN_AD_AGE_DAYS} days old: spend>${ALL_LOW_ROAS_SPEND:.0f} & ROAS<{ALL_LOW_ROAS} "
               f"& cost/ATC >{ALL_LOW_ROAS_ATC_MULT:g}x adset peers → OFF LOW ROAS │ " if ALL_LOW_ROAS_ENABLED else "")
            + 
            f"TESTING ads >{MIN_AD_AGE_DAYS} days old: spend<${LOW_SPEND:.0f} in an adset that spent ≥${LOW_SPEND_MIN_ADSET_SPEND:.0f} → OFF LOW SPEND. "
            f"Scaling ads ≥{SCALE_LOW_SPEND_DAYS} days old: under ${SCALE_LOW_SPEND:.0f} in {SCALE_LOW_SPEND_DAYS} days "
            f"(adset ≥${SCALE_LOW_SPEND_MIN_ADSET_SPEND:.0f}) → OFF LOW SPEND. "
            + (f" │ Non-TESTING, last 3 days: spend>${NO_ATC_SPEND_3D:.0f} & 0 ATCs → OFF NO ATC; "
               + (f"spend>${LOSER_SPEND_3D:.0f} & ROAS<{LOSER_ROAS_3D} → OFF LOW ROAS; " if LOSER_3D_ENABLED else "")
               + (f"ad ≥{STARVE_MIN_AGE_DAYS}d old & spend<${STARVE_SPEND_3D:.0f} (adset ≥${STARVE_ADSET_SPEND_3D:.0f}) "
                  f"→ OFF LOW SPEND" if STARVE_ENABLED else "") if FAST_RULES_ENABLED else "")
            + (f" │ TESTING, last 3 days: spend>${T_LOSER_SPEND_3D:.0f} & ROAS<{T_LOSER_ROAS:g} → OFF LOW ROAS; "
               f"spend>${T_ATC_SPEND_3D:.0f} & cost/ATC>${T_ATC_COST:.0f} & ROAS<{T_LOSER_ROAS:g} → OFF HIGH CPATC."
               if TESTING_FAST_RULES_ENABLED else "")
            + (f" │ Non-TESTING, last {SLOW_BLEED_DAYS} days: spend≥${SLOW_BLEED_SPEND:.0f} & ROAS<{SLOW_BLEED_ROAS:g} "
               f"→ OFF LOW ROAS." if SLOW_BLEED_ENABLED else "")
            + (f" │ Non-TESTING backstop, last 7 days: spend≥${BACKSTOP_SPEND_7D:.0f} & ROAS<{BACKSTOP_ROAS_7D:g} "
               f"→ OFF LOW ROAS." if BACKSTOP_ENABLED else "")
            + (f" Or spend≥${BACKSTOP2_SPEND_7D:,.0f} & ROAS<{BACKSTOP2_ROAS_7D:g} → OFF LOW ROAS"
               f" (not if 14-day ROAS ≥ {BACKSTOP2_SPARE_ROAS_14D:g})."
               if BACKSTOP2_ENABLED else "")
            + (f" │ TESTING, last 7 days, ad >{MIN_AD_AGE_DAYS} days old: spend>${LOW_ROAS_SPEND:.0f} & ROAS<{LOW_ROAS:g} "
               f"→ OFF LOW ROAS." if LOW_ROAS_ENABLED else "")
            + " Remove OFF from the name to bring one back."
        )}]},
    ]
    for label in ("NO ATC", "HIGH CPATC", "LOW ROAS", "LOW SPEND"):
        group = [a for a in actions if a.label == label]
        if not group:
            continue
        lines = []
        for a in group[:25]:
            note = "" if a.action in ("retired", "would_retire") else f" *({a.action}: {a.reason})*"
            lines.append(f"• *{a.ad_name}* — `{a.campaign_name}` / `{a.adset_name}` │ 7d ${a.spend_7d:,.2f} @ {a.roas_7d:.2f}x{note}")
        if len(group) > 25:
            lines.append(f"_+{len(group) - 25} more_")
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*OFF {label}*\n" + "\n".join(lines)}})
    try:
        resp = requests.post(config.slack_webhook_url, json={"blocks": blocks}, timeout=10)
        if not resp.ok:
            logger.error(f"Slack rejected testing clean-up report: {resp.status_code} — {resp.text[:300]}")
        return resp.ok
    except requests.RequestException as e:
        logger.error(f"Failed to send testing clean-up report: {e}")
        return False
