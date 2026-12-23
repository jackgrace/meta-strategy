"""
Meta Ad Fatigue Agent — Two daily reports:
1. Testing Winner Signals — paused TESTING ads with strong ATC
2. Early Fatigue Signals — non-TESTING ads showing decline (14d baseline vs 3d recent)

Supports multiple ad accounts via a comma-separated META_AD_ACCOUNT_ID
env var. Each rule runs once per account.
"""

import dataclasses
import os
import sys
import logging

from config import Config
from meta_api import fetch_ad_insights, fetch_ad_statuses
from testing_analyzer import analyze_testing_missed_opportunities
from early_fatigue import analyze_early_fatigue
from auto_pause import find_pause_candidates, execute_pause, send_pause_report
from stop_loss import run_stop_loss as _run_stop_loss, send_stop_loss_report
from testing_kill import run_testing_kill as _run_testing_kill, send_testing_kill_report
from midnight_restart import (
    run_midnight_restart as _run_midnight_restart,
    send_midnight_report,
    send_ad_midnight_report,
)
from ad_kill_3d import (
    run_ad_kill_3d as _run_ad_kill_3d,
    send_ad_kill_report,
)
from cbo_ad_kill_3d import (
    run_cbo_ad_kill_3d as _run_cbo_ad_kill_3d,
    send_cbo_ad_kill_report,
)
from testing_retire import (
    run_testing_retire as _run_testing_retire,
    send_testing_retire_report,
)
from testing_surf import run_surf_reset as _run_surf_reset, send_surf_reset_report
from scale_retire import run_scale_retire as _run_scale_retire, send_scale_retire_report
from testing_ad_rules import (
    run_testing_ad_rules as _run_testing_ad_rules,
    run_ad_strikes as _run_ad_strikes,
    send_testing_ad_rules_report,
)
from disaster_stop import run_disaster_stop as _run_disaster_stop, run_disaster_midnight as _run_disaster_midnight, send_disaster_report
from testing_cleanup import run_testing_cleanup as _run_testing_cleanup, send_testing_cleanup_report
from cap_report import build_cap_report, send_cap_report
from catalog_off import run_catalog_off as _run_catalog_off, send_catalog_off_report, to_dict as _catalog_off_dict
from catalog_inventory import build_catalog_inventory, dump_creative as _dump_creative, summarise as _catalog_summarise, to_csv as _catalog_csv, send_catalog_summary
from adset_roas_restart import run_adset_roas_restart as _run_adset_roas_restart, send_adset_roas_restart_report
from slack_reporter import send_testing_missed_opps, send_early_fatigue_report

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def _per_account_configs() -> list[Config]:
    """
    Parse META_AD_ACCOUNT_ID as a comma-separated list and return
    one Config per account. Falls back to a single-config list.
    """
    base = Config.from_env()
    ids = [i.strip() for i in base.meta_ad_account_id.split(",") if i.strip()]
    if not ids:
        return [base]
    return [dataclasses.replace(base, meta_ad_account_id=aid) for aid in ids]


def _dry_run() -> bool:
    return os.environ.get("AUTO_PAUSE_ENABLED", "").lower() != "true"


def run_check() -> dict:
    """
    Daily run: auto-pause (CC/VALUE/SCALE, 7d spend < \$15, ad age > 7d).
    Runs at 1am AEST (after 12:05am midnight restart).
    """
    return run_auto_pause()


def run_fatigue_only() -> dict:
    """Run ONLY the fatigue check (no testing report). For /fatigue endpoint."""
    logger.info("=== Fatigue check starting ===")
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Fatigue: account {config.meta_ad_account_id} ---")
        metrics = fetch_ad_insights(config)
        if not metrics:
            per_account.append({"account": config.meta_ad_account_id, "fatigue_alerts": 0})
            continue

        ad_ids = {m.ad_id for m in metrics}
        try:
            ad_statuses = fetch_ad_statuses(config, ad_ids=ad_ids)
        except Exception as e:
            logger.error(f"Failed to fetch ad statuses: {e}")
            ad_statuses = {}

        fatigue_alerts, _ = analyze_early_fatigue(metrics, ad_statuses, config)
        send_early_fatigue_report(fatigue_alerts, config)
        per_account.append({
            "account": config.meta_ad_account_id,
            "fatigue_alerts": len(fatigue_alerts),
        })

    return {"status": "ok", "per_account": per_account}


def run_auto_pause() -> dict:
    """Run the auto-pause check across all configured accounts."""
    dry_run = _dry_run()
    mode = "DRY RUN" if dry_run else "LIVE"
    # Check the flag before fetching: the fetch pulls every ad on the account
    # (16k+), which burns Meta's API allowance for nothing when the rule is off.
    from auto_pause import AUTO_PAUSE_RULE_ENABLED
    if not AUTO_PAUSE_RULE_ENABLED:
        logger.info("Auto-pause: DISABLED via AUTO_PAUSE_RULE_ENABLED flag — skipping (no fetch)")
        return {"status": "ok", "mode": mode, "per_account": [], "disabled": True}
    logger.info(f"=== Auto-pause [{mode}] ===")

    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Auto-pause: account {config.meta_ad_account_id} ---")
        try:
            ad_statuses = fetch_ad_statuses(config)
        except Exception as e:
            logger.error(f"Failed to fetch ad statuses: {e}")
            ad_statuses = {}
        candidates = find_pause_candidates(ad_statuses, config)
        candidates = execute_pause(candidates, config, dry_run=dry_run)
        send_pause_report(candidates, dry_run, config)
        per_account.append({
            "account": config.meta_ad_account_id,
            "candidates": len(candidates),
            "paused": sum(1 for c in candidates if c.action_taken == "paused"),
        })

    return {"status": "ok", "mode": mode, "per_account": per_account}


def run_stop_loss() -> dict:
    """Intra-day stop-loss + restart check across all accounts."""
    dry_run = _dry_run()
    mode = "DRY RUN" if dry_run else "LIVE"
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Stop-loss: account {config.meta_ad_account_id} ---")
        ad_actions, adset_actions = _run_stop_loss(config, dry_run=dry_run)
        send_stop_loss_report(ad_actions, adset_actions, dry_run, config)
        per_account.append({
            "account": config.meta_ad_account_id,
            "ads_paused": sum(1 for a in ad_actions if a.action == "paused"),
            "ads_activated": sum(1 for a in ad_actions if a.action == "activated"),
            "ads_failed": sum(1 for a in ad_actions if a.action == "failed"),
            "adsets_paused": sum(1 for a in adset_actions if a.action == "paused"),
            "adsets_activated": sum(1 for a in adset_actions if a.action == "activated"),
            "adsets_failed": sum(1 for a in adset_actions if a.action == "failed"),
        })
    return {"status": "ok", "mode": mode, "per_account": per_account}


def run_testing_kill() -> dict:
    """Kill underperforming TESTING campaign ads across all accounts."""
    dry_run = _dry_run()
    mode = "DRY RUN" if dry_run else "LIVE"
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Testing-kill: account {config.meta_ad_account_id} ---")
        actions = _run_testing_kill(config, dry_run=dry_run)
        send_testing_kill_report(actions, dry_run, config)
        per_account.append({
            "account": config.meta_ad_account_id,
            "paused": sum(1 for a in actions if a.action == "paused"),
            "would_pause": sum(1 for a in actions if a.action == "would_pause"),
            "failed": sum(1 for a in actions if a.action == "failed"),
        })
    return {"status": "ok", "mode": mode, "per_account": per_account}


def run_midnight_restart() -> dict:
    """Midnight adset + ad restart across all accounts."""
    dry_run = _dry_run()
    mode = "DRY RUN" if dry_run else "LIVE"
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Midnight restart: account {config.meta_ad_account_id} ---")
        adset_actions, ad_actions = _run_midnight_restart(config, dry_run=dry_run)
        send_midnight_report(adset_actions, dry_run, config)
        send_ad_midnight_report(ad_actions, dry_run, config)
        per_account.append({
            "account": config.meta_ad_account_id,
            "adsets_activated": sum(1 for a in adset_actions if a.action == "activated"),
            "adsets_would_activate": sum(1 for a in adset_actions if a.action == "would_activate"),
            "adsets_failed": sum(1 for a in adset_actions if a.action == "failed"),
            "ads_activated": sum(1 for a in ad_actions if a.action == "activated"),
            "ads_would_activate": sum(1 for a in ad_actions if a.action == "would_activate"),
            "ads_failed": sum(1 for a in ad_actions if a.action == "failed"),
        })
    return {"status": "ok", "mode": mode, "per_account": per_account}


def run_testing_retire() -> dict:
    """Daily 12:05am: retire TESTING adsets with 7d spend > $250 & ROAS < 1.4."""
    dry_run = _dry_run()
    mode = "DRY RUN" if dry_run else "LIVE"
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Testing-retire: account {config.meta_ad_account_id} ---")
        actions = _run_testing_retire(config, dry_run=dry_run)
        send_testing_retire_report(actions, dry_run, config)
        per_account.append({
            "account": config.meta_ad_account_id,
            "retired": sum(1 for a in actions if a.action in ("retired", "paused (rename failed)")),
            "would_retire": sum(1 for a in actions if a.action == "would_retire"),
            "failed": sum(1 for a in actions if a.action == "failed"),
        })
    return {"status": "ok", "mode": mode, "per_account": per_account}


def run_surf_reset() -> dict:
    """Daily 12:05am: reset TESTING adset budgets above $250 back to $250."""
    dry_run = _dry_run()
    mode = "DRY RUN" if dry_run else "LIVE"
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Surf reset: account {config.meta_ad_account_id} ---")
        actions = _run_surf_reset(config, dry_run=dry_run)
        send_surf_reset_report(actions, dry_run, config)
        per_account.append({
            "account": config.meta_ad_account_id,
            "reset": sum(1 for a in actions if a.action == "reset"),
            "would_reset": sum(1 for a in actions if a.action == "would_reset"),
            "failed": sum(1 for a in actions if a.action == "failed"),
        })
    return {"status": "ok", "mode": mode, "per_account": per_account}


def _ad_rules_summary(actions) -> dict:
    count = lambda *kinds: sum(1 for a in actions if a.action in kinds)
    return {
        "paused": count("paused", "would_pause"),
        "activated": count("activated", "would_activate"),
        "retired": count("retired", "would_retire", "paused (rename failed)"),
        "failed": count("failed"),
    }


def run_testing_ad_rules() -> dict:
    """Every 15 min: TESTING/TRYBE + SCALE ad rules — pause for the day / restart on recovery."""
    dry_run = _dry_run()
    mode = "DRY RUN" if dry_run else "LIVE"
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Ad rules: account {config.meta_ad_account_id} ---")
        actions = _run_testing_ad_rules(config, dry_run=dry_run)
        send_testing_ad_rules_report(actions, dry_run, config, title="Ad rules")
        per_account.append({"account": config.meta_ad_account_id, **_ad_rules_summary(actions)})
    return {"status": "ok", "mode": mode, "per_account": per_account}


def run_ad_strikes() -> dict:
    """12:05am: mark OFF ads failing 3 days running; restart yesterday's other strikes."""
    dry_run = _dry_run()
    mode = "DRY RUN" if dry_run else "LIVE"
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Ad strikes: account {config.meta_ad_account_id} ---")
        actions = _run_ad_strikes(config, dry_run=dry_run)
        send_testing_ad_rules_report(actions, dry_run, config, title="Ad strikes (midnight)")
        per_account.append({"account": config.meta_ad_account_id, **_ad_rules_summary(actions)})
    return {"status": "ok", "mode": mode, "per_account": per_account}


def _run_disaster(fn, title: str) -> dict:
    dry_run = _dry_run()
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- {title}: account {config.meta_ad_account_id} ---")
        actions = fn(config, dry_run=dry_run)
        send_disaster_report(actions, dry_run, config, title)
        per_account.append({
            "account": config.meta_ad_account_id,
            "paused": sum(1 for a in actions if a.action in ("paused", "would_pause")),
            "activated": sum(1 for a in actions if a.action in ("activated", "would_activate")),
            "failed": sum(1 for a in actions if a.action == "failed"),
        })
    return {"status": "ok", "mode": "DRY RUN" if dry_run else "LIVE", "per_account": per_account}


def run_testing_clickbait(preview: bool = False) -> dict:
    """Every 15 min: TESTING ads with spend but no add-to-carts. preview=True changes nothing."""
    from testing_clickbait import run_testing_clickbait as _run, send_clickbait_report
    dry_run = preview or _dry_run()
    per_account = []
    for config in _per_account_configs():
        actions = _run(config, dry_run=dry_run)
        if not preview:
            send_clickbait_report(actions, dry_run, config)
        per_account.append({"account": config.meta_ad_account_id,
                            "ads": [{"ad": a.ad_name, "adset": a.adset_name, "action": a.action, "reason": a.reason}
                                    for a in actions]})
    return {"status": "ok", "mode": "PREVIEW (nothing changed)" if preview else ("DRY RUN" if dry_run else "LIVE"),
            "per_account": per_account}


def run_scale_watch(slack: bool = True) -> dict:
    """Daily 1am: scaling ads losing on both 7 and 14 days. Alert only, never pauses."""
    from dataclasses import asdict
    from scale_watch import SCALE_WATCH_ENABLED, build_scale_watch, send_scale_watch
    if not SCALE_WATCH_ENABLED:
        return {"status": "ok", "mode": "DISABLED", "ads": []}
    config = _per_account_configs()[0]     # main account
    found = build_scale_watch(config)
    if slack:
        send_scale_watch(found, config)
    return {"status": "ok", "account": config.meta_ad_account_id,
            "ads": [{k: round(v, 2) if isinstance(v, float) else v for k, v in asdict(r).items()} for r in found]}


def run_pace_check(alert: bool = True) -> dict:
    """Hourly: account spend so far vs usual by this hour; Slack alert when running 2x+ fast. alert=False: read only."""
    from pace_alert import check_pace, run_pace_alert
    config = _per_account_configs()[0]     # main account
    result = run_pace_alert(config) if alert else check_pace(config)
    return {"status": "ok", "account": config.meta_ad_account_id, "pace": result}


def run_post_report(slack: bool = True) -> dict:
    """Daily: scaling posts that drag across all their copies, and posts worth copying (report only)."""
    from post_report import POST_REPORT_ENABLED, build_post_report, send_post_report
    if not POST_REPORT_ENABLED:
        return {"status": "ok", "mode": "DISABLED", "per_account": []}
    config = _per_account_configs()[0]     # main account
    report = build_post_report(config)
    if slack:
        send_post_report(report, config)
    row = lambda r: {"post": r.post_id, "name": r.name, "spend": round(r.spend, 2), "roas": round(r.roas, 2),
                     "purchases": r.purchases, "copies": r.copies, "active_copies": r.active_copies}
    return {"status": "ok", "account": config.meta_ad_account_id,
            "drag": [row(r) for r in report["drag"]], "worth_copying": [row(r) for r in report["copy"]]}


def run_fast_testing(preview: bool = False) -> dict:
    """Hourly: fast kill gates + early-winner alerts for TESTING ads. preview=True: no changes, no Slack."""
    from fast_testing import FAST_TESTING_LIVE, run_fast_testing as _run, send_fast_testing_report
    per_account = []
    for config in _per_account_configs():
        actions = _run(config, dry_run=preview or _dry_run())
        if not preview:
            send_fast_testing_report(actions, config)
        per_account.append({"account": config.meta_ad_account_id,
                            "ads": [{"ad": a.ad_name, "adset": a.adset_name, "kind": a.kind, "action": a.action,
                                     "reason": a.reason} for a in actions]})
    mode = "PREVIEW (nothing changed)" if preview or not FAST_TESTING_LIVE else "LIVE"
    return {"status": "ok", "mode": mode, "per_account": per_account}


def run_fast_testing_bars() -> dict:
    """Today's cost per purchase and the testing thresholds it produces (read-only)."""
    import fast_testing as ft
    per_account = []
    for config in _per_account_configs():
        ft.refresh_cpa(config)
        info = ft._cpa_info   # module attribute: refresh_cpa rebinds it per account
        per_account.append({"account": config.meta_ad_account_id,
                            "mik_ghk": {"source": info.get("core"), **{k: round(v, 2) for k, v in ft.thresholds(False).items()}},
                            "led": {"source": info.get("led"), **{k: round(v, 2) for k, v in ft.thresholds(True).items()}}})
    return {"status": "ok", "key": {"cpa": "account cost per purchase, last 14 days",
                                    "check_spend": (f"ad set checkpoint: ROAS under {ft.KILL_ROAS} -> off; "
                                                    f"{ft.PROVEN_PURCHASES}+ purchases at ROAS {ft.PROVEN_ROAS}+ -> proven"),
                                    "late_spend": f"second checkpoint: ROAS under {ft.LATE_KILL_ROAS} -> off"},
            "per_account": per_account}


def run_fast_testing_midnight() -> dict:
    """12:05am: restart anything still tagged FAST PAUSE from the earlier strike system."""
    from fast_testing import run_fast_testing_midnight as _run, send_fast_testing_report
    per_account = []
    for config in _per_account_configs():
        actions = _run(config, dry_run=_dry_run())
        send_fast_testing_report(actions, config, title="⚡ Fast testing — midnight")
        per_account.append({"account": config.meta_ad_account_id, "restarted": len(actions)})
    return {"status": "ok", "per_account": per_account}


def run_graduation_report(slack: bool = True) -> dict:
    """Daily: proven testing ad sets and the ad to move (report only)."""
    from graduation_report import GRADUATION_REPORT_ENABLED, build_graduation, send_graduation_report
    if not GRADUATION_REPORT_ENABLED:
        return {"status": "ok", "mode": "DISABLED", "per_account": []}
    per_account = []
    for config in _per_account_configs():
        rows = build_graduation(config)
        if slack:
            send_graduation_report(rows, config)
        per_account.append({"account": config.meta_ad_account_id,
                            "proven": [{"adset": r.adset_name, "top_ad": r.ad_name, "share": round(r.share, 2),
                                        "spend": round(r.spend, 2), "purchases": r.purchases,
                                        "roas": round(r.roas, 2), "days_live": r.days_live} for r in rows]})
    return {"status": "ok", "per_account": per_account}


def run_disaster_stop() -> dict:
    """Every 15 min: ad-level disaster stop, all campaigns (pause for today)."""
    return _run_disaster(_run_disaster_stop, "Ad Guard")


def run_disaster_midnight() -> dict:
    """12:05am: restart ads the disaster stop paused yesterday."""
    return _run_disaster(_run_disaster_midnight, "Ad Guard — midnight")


def run_testing_cleanup(preview: bool = False) -> dict:
    """12:05am clean-up (7-day and 3-day rules). preview=True: dry run, no Slack, lists the ads."""
    dry_run = preview or _dry_run()
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Testing clean-up: account {config.meta_ad_account_id} ---")
        actions = _run_testing_cleanup(config, dry_run=dry_run)
        if not preview:
            send_testing_cleanup_report(actions, dry_run, config)
        entry = {
            "account": config.meta_ad_account_id,
            "no_atc": sum(1 for a in actions if a.label == "NO ATC"),
            "low_roas": sum(1 for a in actions if a.label == "LOW ROAS"),
            "high_cpatc": sum(1 for a in actions if a.label == "HIGH CPATC"),
            "low_spend": sum(1 for a in actions if a.label == "LOW SPEND"),
            "failed": sum(1 for a in actions if a.action in ("failed", "paused (rename failed)")),
        }
        if preview:
            entry["ads"] = [{"ad": a.ad_name, "campaign": a.campaign_name, "adset": a.adset_name,
                             "label": a.label, "reason": a.reason} for a in actions]
        per_account.append(entry)
    return {"status": "ok", "mode": "PREVIEW (nothing changed)" if preview else ("DRY RUN" if dry_run else "LIVE"),
            "per_account": per_account}


def run_cap_report() -> dict:
    """1am: cost/bid cap guidance per adset (report only)."""
    from cap_report import CAP_REPORT_ENABLED
    if not CAP_REPORT_ENABLED:
        logger.info("Cap report: DISABLED — skipping")
        return {"status": "ok", "mode": "DISABLED", "per_account": []}
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Cap report: account {config.meta_ad_account_id} ---")
        rows = build_cap_report(config)
        send_cap_report(rows, config)
        per_account.append({
            "account": config.meta_ad_account_id,
            "adsets": [
                {"adset": r.adset_name, "campaign": r.campaign_name, "cap": r.cap, "roas_3d": round(r.roas3, 2),
                 "roas_7d": round(r.roas7, 2), "verdict": r.verdict, "suggestion": r.suggestion}
                for r in rows
            ],
        })
    return {"status": "ok", "per_account": per_account}


def run_adset_roas_restart() -> dict:
    """Every 15 min: switch paused adsets back on when today's ROAS > 1.1."""
    dry_run = _dry_run()
    per_account = []
    for config in _per_account_configs():
        actions = _run_adset_roas_restart(config, dry_run=dry_run)
        send_adset_roas_restart_report(actions, dry_run, config)
        per_account.append({"account": config.meta_ad_account_id,
                            "activated": sum(1 for a in actions if a.action in ("activated", "would_activate"))})
    return {"status": "ok", "mode": "DRY RUN" if dry_run else "LIVE", "per_account": per_account}


def run_catalog_inventory(slack: bool = True) -> dict:
    """Read only: which active ads use the catalog, and which hold their own media."""
    per_account = []
    for config in _per_account_configs():
        rows = build_catalog_inventory(config)
        summary = _catalog_summarise(rows)
        if slack:
            send_catalog_summary(summary, config.meta_ad_account_id, config)
        per_account.append({"account": config.meta_ad_account_id, "summary": summary,
                            "ads": [r.__dict__ for r in rows if r.catalog_signal],
                            "csv": _catalog_csv(rows)})
    return {"status": "ok", "mode": "READ ONLY", "per_account": per_account}


def run_catalog_off(ad_ids: list[str] | None, limit: int, live: bool) -> dict:
    """Switch off Add catalog items on chosen ads. Dry run unless live."""
    config = _per_account_configs()[0]
    results = _run_catalog_off(config, ad_ids, limit=limit, live=live)
    send_catalog_off_report(results, live, config)
    return {
        "status": "ok",
        "mode": "LIVE" if live else "DRY RUN (nothing changed — add &live=1 to apply)",
        "counts": {k: sum(1 for r in results if r.action == k) for k in ("would_change", "changed", "skipped", "failed")},
        "ads": [_catalog_off_dict(r) for r in results],
    }


def run_creative_dump(ad_id: str, creative_id: str | None = None) -> dict:
    """Read only: show one ad's (or creative's) full creative and what looks catalog-related."""
    return _dump_creative(_per_account_configs()[0], ad_id, creative_id)


def run_midnight_restart_preview() -> dict:
    """Dry run of the midnight restart: what it would switch on right now. Changes nothing."""
    per_account = []
    for config in _per_account_configs():
        adsets, ads = _run_midnight_restart(config, dry_run=True)
        per_account.append({
            "account": config.meta_ad_account_id,
            "adsets_would_activate": [{"adset": a.adset_name, "campaign": a.campaign_name}
                                      for a in adsets if a.action == "would_activate"],
            "ads_would_activate": [{"ad": a.ad_name, "adset": a.adset_name, "campaign": a.campaign_name}
                                   for a in ads if a.action == "would_activate"],
        })
    return {"status": "ok", "mode": "PREVIEW (nothing changed)", "per_account": per_account}


def run_scale_retire() -> dict:
    """Every 15 min: retire SCALE + TESTING ads, 7d spend > $150 (TESTING $100) & ad ROAS < 1.2 & adset ROAS < 1.5, age >= 3d."""
    dry_run = _dry_run()
    mode = "DRY RUN" if dry_run else "LIVE"
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Scale-retire: account {config.meta_ad_account_id} ---")
        actions = _run_scale_retire(config, dry_run=dry_run)
        send_scale_retire_report(actions, dry_run, config)
        per_account.append({
            "account": config.meta_ad_account_id,
            "retired": sum(1 for a in actions if a.action in ("retired", "paused (rename failed)")),
            "would_retire": sum(1 for a in actions if a.action == "would_retire"),
            "protected": sum(1 for a in actions if a.action == "protected"),
            "failed": sum(1 for a in actions if a.action == "failed"),
        })
    return {"status": "ok", "mode": mode, "per_account": per_account}


def run_cbo_ad_kill_3d() -> dict:
    """Daily: 3d hard-kill for CBO ads (per adset-name keyword thresholds)."""
    dry_run = _dry_run()
    mode = "DRY RUN" if dry_run else "LIVE"
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- CBO ad kill 3d: account {config.meta_ad_account_id} ---")
        try:
            actions = _run_cbo_ad_kill_3d(config, dry_run=dry_run)
        except Exception as e:
            logger.error(f"CBO ad kill 3d failed for {config.meta_ad_account_id}: {e}")
            per_account.append({"account": config.meta_ad_account_id, "error": str(e)})
            continue
        send_cbo_ad_kill_report(actions, dry_run, config)
        per_account.append({
            "account": config.meta_ad_account_id,
            "killed": sum(1 for a in actions if a.action == "killed"),
            "would_kill": sum(1 for a in actions if a.action == "would_kill"),
            "partial": sum(1 for a in actions if a.action == "partial"),
            "failed": sum(1 for a in actions if a.action == "failed"),
        })
    return {"status": "ok", "mode": mode, "per_account": per_account}


def run_ad_kill_3d() -> dict:
    """Daily: 3d hard-kill for CC/SCALE/VALUE ads (spend>$200 & ROAS<1.6)."""
    dry_run = _dry_run()
    mode = "DRY RUN" if dry_run else "LIVE"
    per_account = []
    for config in _per_account_configs():
        logger.info(f"--- Ad kill 3d: account {config.meta_ad_account_id} ---")
        try:
            actions = _run_ad_kill_3d(config, dry_run=dry_run)
        except Exception as e:
            logger.error(f"Ad kill 3d failed for {config.meta_ad_account_id}: {e}")
            per_account.append({"account": config.meta_ad_account_id, "error": str(e)})
            continue
        send_ad_kill_report(actions, dry_run, config)
        per_account.append({
            "account": config.meta_ad_account_id,
            "killed": sum(1 for a in actions if a.action == "killed"),
            "would_kill": sum(1 for a in actions if a.action == "would_kill"),
            "partial": sum(1 for a in actions if a.action == "partial"),
            "failed": sum(1 for a in actions if a.action == "failed"),
        })
    return {"status": "ok", "mode": mode, "per_account": per_account}


def main():
    try:
        result = run_check()
    except KeyError as e:
        logger.error(f"Missing required environment variable: {e}")
        sys.exit(1)
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        sys.exit(1)

    if result.get("status") == "error":
        sys.exit(1)


if __name__ == "__main__":
    main()
