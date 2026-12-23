"""
Lightweight HTTP server for manual triggers.
No extra dependencies — uses stdlib http.server + threading for scheduled runs.

Endpoints:
  GET  /run            — trigger fatigue check manually (browser/curl)
  POST /slack/trigger  — Slack slash command endpoint
  GET  /health         — health check for Railway
"""

import json
import logging
from zoneinfo import ZoneInfo
import os
import threading
import time
from datetime import datetime, timezone, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

import requests

from main import (
    run_check,
    run_fatigue_only,
    run_auto_pause,
    run_stop_loss,
    run_testing_kill,
    run_midnight_restart,
    run_ad_kill_3d,
    run_cbo_ad_kill_3d,
    run_testing_retire,
    run_surf_reset,
    run_scale_retire,
    run_testing_ad_rules,
    run_ad_strikes,
    run_disaster_stop,
    run_disaster_midnight,
    run_testing_cleanup,
    run_cap_report,
    run_adset_roas_restart,
    run_midnight_restart_preview,
    run_catalog_inventory,
    run_creative_dump,
    run_catalog_off,
    run_testing_clickbait,
    run_graduation_report,
    run_fast_testing,
    run_fast_testing_midnight,
    run_fast_testing_bars,
    run_post_report,
    run_pace_check,
    run_scale_watch,
)

logger = logging.getLogger(__name__)

AEST = ZoneInfo("Australia/Melbourne")  # Meta account time zone; handles daylight saving


class TriggerHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self._respond(200, {"status": "ok", "time": datetime.now(AEST).isoformat()})
        elif self.path == "/run":
            self._run_check(source="http")
        elif self.path == "/fatigue":
            self._run_fatigue(source="http")
        elif self.path == "/pause":
            self._run_pause(source="http")
        elif self.path == "/pause/test":
            self._test_pause(source="http")
        elif self.path.startswith("/activate"):
            self._manual_activate()
        elif self.path.startswith("/set-adset-roas"):
            self._set_adset_roas()
        elif self.path.startswith("/google-change-log"):
            self._google_change_log()
        elif self.path == "/stoploss":
            self._run_stop_loss_endpoint(source="http")
        elif self.path == "/testing-kill":
            self._run_testing_kill_endpoint(source="http")
        elif self.path == "/midnight-restart":
            self._run_midnight_restart_endpoint(source="http")
        elif self.path == "/ad-kill-3d":
            self._run_ad_kill_3d_endpoint(source="http")
        elif self.path == "/cbo-ad-kill-3d":
            self._run_cbo_ad_kill_3d_endpoint(source="http")
        elif self.path == "/testing-retire":
            self._run_testing_retire_endpoint(source="http")
        elif self.path == "/surf-reset":
            self._run_surf_reset_endpoint(source="http")
        elif self.path == "/scale-retire":
            self._run_scale_retire_endpoint(source="http")
        elif self.path == "/testing-ad-rules":
            self._run_testing_ad_rules_endpoint(source="http")
        elif self.path == "/ad-strikes":
            self._run_ad_strikes_endpoint(source="http")
        elif self.path == "/disaster-stop":
            self._run_disaster_stop_endpoint(source="http")
        elif self.path == "/graduation-report":
            try:
                self._respond(200, run_graduation_report())
            except Exception as e:
                logger.error(f"Graduation report failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        elif self.path == "/scale-watch":
            try:
                self._respond(200, run_scale_watch(slack=False))
            except Exception as e:
                logger.error(f"Scale watch failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        elif self.path == "/pace-check":
            try:
                self._respond(200, run_pace_check(alert=False))
            except Exception as e:
                logger.error(f"Pace check failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        elif self.path == "/post-report":
            try:
                self._respond(200, run_post_report(slack=False))
            except Exception as e:
                logger.error(f"Post report failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        elif self.path == "/fast-testing-bars":
            try:
                self._respond(200, run_fast_testing_bars())
            except Exception as e:
                logger.error(f"Fast testing bars failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        elif self.path == "/fast-testing-preview":
            try:
                self._respond(200, run_fast_testing(preview=True))
            except Exception as e:
                logger.error(f"Fast testing preview failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        elif self.path == "/testing-clickbait-preview":
            try:
                self._respond(200, run_testing_clickbait(preview=True))
            except Exception as e:
                logger.error(f"Clickbait preview failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        elif self.path in ("/testing-cleanup-preview", "/testing-cleanup?dry=1"):
            try:
                self._respond(200, run_testing_cleanup(preview=True))
            except Exception as e:
                logger.error(f"Clean-up preview failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        elif self.path == "/testing-cleanup":
            self._run_testing_cleanup_endpoint(source="http")
        elif self.path == "/cap-report":
            self._run_cap_report_endpoint(source="http")
        elif self.path.startswith("/catalog-off"):
            q = parse_qs(urlparse(self.path).query)
            ad_ids = [a.strip() for a in q.get("ads", [""])[0].split(",") if a.strip().isdigit()]
            live = q.get("live", ["0"])[0] in ("1", "true", "yes")
            try:
                limit = max(1, min(int(q.get("limit", ["5"])[0]), 50))
                self._respond(200, run_catalog_off(ad_ids or None, limit, live))
            except ValueError as e:
                self._respond(400, {"status": "error", "message": str(e)})
            except Exception as e:
                logger.error(f"Catalog off failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        elif self.path.startswith("/creative-dump"):
            q = parse_qs(urlparse(self.path).query)
            ad_id = q.get("ad", [""])[0].strip()
            creative_id = q.get("creative", [""])[0].strip()
            if not (ad_id.isdigit() or creative_id.isdigit()):
                self._respond(400, {"status": "error", "message": "use /creative-dump?ad=<ad id> or ?creative=<creative id>"})
            else:
                try:
                    self._respond(200, run_creative_dump(ad_id, creative_id or None))
                except Exception as e:
                    logger.error(f"Creative dump failed: {e}")
                    self._respond(500, {"status": "error", "message": str(e)})
        elif self.path.startswith("/catalog-ads"):
            try:
                result = run_catalog_inventory(slack="format=csv" not in self.path)
                if "format=csv" in self.path:
                    self._respond_text(200, "\n".join(a["csv"] for a in result["per_account"]))
                else:
                    for a in result["per_account"]:
                        a.pop("csv", None)
                    self._respond(200, result)
            except Exception as e:
                logger.error(f"Catalog inventory failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        elif self.path.startswith("/fast-testing-backtest"):
            try:
                from fast_testing_backtest import backtest_csv, run_backtest
                from main import _per_account_configs
                q = parse_qs(urlparse(self.path).query)
                try:
                    days = int(q.get("days", ["60"])[0])
                except ValueError:
                    days = 60
                config = _per_account_configs()[0]     # main account
                summary, results = run_backtest(config, days)
                if q.get("format", [""])[0] == "csv":
                    self._respond_text(200, backtest_csv(results))
                else:
                    self._respond(200, {"status": "ok", "account": config.meta_ad_account_id, **summary})
            except Exception as e:
                logger.error(f"Fast testing backtest failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        elif self.path.startswith("/cbo-export"):
            try:
                from cbo_export import build_cbo_export
                from main import _per_account_configs
                q = parse_qs(urlparse(self.path).query)
                try:
                    days = int(q.get("days", ["7"])[0])
                except ValueError:
                    days = 7
                parts = [build_cbo_export(c, days) for c in _per_account_configs()]
                parts = [p for p in parts if p]
                body = parts[0] + "".join(p.split("\n", 1)[1] for p in parts[1:]) if parts else "no active campaigns\n"
                self._respond_text(200, body)
            except Exception as e:
                logger.error(f"CBO export failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        elif self.path == "/midnight-restart-preview":
            try:
                self._respond(200, run_midnight_restart_preview())
            except Exception as e:
                logger.error(f"Midnight restart preview failed: {e}")
                self._respond(500, {"status": "error", "message": str(e)})
        else:
            self._respond(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/slack/trigger":
            self._handle_slack(run_check, "Running all checks now...")
        elif self.path == "/slack/fatigue":
            self._handle_slack(run_fatigue_only, "Running fatigue check now...")
        elif self.path == "/slack/pause":
            self._handle_slack(run_auto_pause, "Running auto-pause check now...")
        elif self.path == "/slack/stoploss":
            self._handle_slack(run_stop_loss, "Running stop-loss check now...")
        elif self.path == "/slack/testing-kill":
            self._handle_slack(run_testing_kill, "Running testing kill check now...")
        elif self.path == "/slack/midnight-restart":
            self._handle_slack(run_midnight_restart, "Running midnight restart now...")
        elif self.path == "/slack/ad-kill-3d":
            self._handle_slack(run_ad_kill_3d, "Running ad 3d hard-kill now...")
        elif self.path == "/slack/cbo-ad-kill-3d":
            self._handle_slack(run_cbo_ad_kill_3d, "Running CBO ad 3d hard-kill now...")
        elif self.path == "/run":
            self._run_check(source="http")
        elif self.path == "/fatigue":
            self._run_fatigue(source="http")
        else:
            self._respond(404, {"error": "not found"})

    def _handle_slack(self, check_fn, ack_message: str):
        content_length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_length).decode()
        params = parse_qs(body)

        expected_token = os.environ.get("SLACK_SLASH_TOKEN")
        if expected_token:
            received_token = params.get("token", [""])[0]
            if received_token != expected_token:
                self._respond(403, {"error": "invalid token"})
                return

        self._respond_text(200, ack_message)
        threading.Thread(target=self._run_async, args=(check_fn, "slack"), daemon=True).start()

    def _run_check(self, source: str):
        logger.info(f"Manual trigger via {source} — all checks")
        try:
            result = run_check()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Check failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_fatigue(self, source: str):
        logger.info(f"Manual trigger via {source} — fatigue only")
        try:
            result = run_fatigue_only()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Fatigue check failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_pause(self, source: str):
        logger.info(f"Manual trigger via {source} — auto-pause")
        try:
            result = run_auto_pause()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Auto-pause check failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_stop_loss_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — stop-loss")
        try:
            result = run_stop_loss()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Stop-loss check failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_testing_kill_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — testing kill")
        try:
            result = run_testing_kill()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Testing kill check failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_midnight_restart_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — midnight restart")
        try:
            result = run_midnight_restart()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Midnight restart failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_ad_kill_3d_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — ad kill 3d")
        try:
            result = run_ad_kill_3d()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Ad kill 3d failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_cap_report_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — cap report")
        try:
            result = run_cap_report()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Cap report failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_testing_cleanup_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — testing clean-up")
        try:
            result = run_testing_cleanup()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Testing clean-up failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_disaster_stop_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — ad disaster stop")
        try:
            result = run_disaster_stop()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Disaster stop failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_ad_strikes_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — ad strikes")
        try:
            result = run_ad_strikes()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Ad strikes failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_testing_ad_rules_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — testing ad rules")
        try:
            result = run_testing_ad_rules()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Testing ad rules failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_scale_retire_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — scale retire")
        try:
            result = run_scale_retire()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Scale retire failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_surf_reset_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — surf reset")
        try:
            result = run_surf_reset()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Surf reset failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_testing_retire_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — testing retire")
        try:
            result = run_testing_retire()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"Testing retire failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_cbo_ad_kill_3d_endpoint(self, source: str):
        logger.info(f"Manual trigger via {source} — CBO ad kill 3d")
        try:
            result = run_cbo_ad_kill_3d()
            self._respond(200, result)
        except Exception as e:
            logger.error(f"CBO ad kill 3d failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _google_change_log(self):
        """/google-change-log?days=7 — Google Ads changes by person (read only)."""
        from urllib.parse import urlparse, parse_qs
        from google_change_log import GoogleAdsError, fetch_changes, send_change_log

        qs = parse_qs(urlparse(self.path).query)
        try:
            days = int((qs.get("days") or ["7"])[0])
        except ValueError:
            days = 7
        days = max(1, min(days, 30))
        try:
            changes = fetch_changes(days)
            send_change_log(changes, days, os.environ["SLACK_WEBHOOK_URL"].strip())
            self._respond(200, {"status": "ok", "days": days, "count": len(changes), "changes": changes})
        except GoogleAdsError as e:
            logger.error(f"Google change log failed: {e}")
            self._respond(500, {"status": "error", "message": str(e)})
        except Exception as e:
            logger.error(f"Google change log failed: {e}")
            self._respond(500, {"status": "error", "message": f"{type(e).__name__}: {e}"})

    def _set_adset_roas(self):
        """Set the min-ROAS bid target on an adset:
        /set-adset-roas?id=<adset_id>&roas=1.9

        Sends bid_strategy=LOWEST_COST_WITH_MIN_ROAS + bid_amount=roas*10000
        (Meta's basis-point encoding: 10000 = 1.0x). Guarded to
        1.2 <= roas <= 5.0 to prevent typo damage.
        """
        from urllib.parse import urlparse, parse_qs
        from meta_api import API_BASE
        from config import Config

        qs = parse_qs(urlparse(self.path).query)
        adset_id = (qs.get("id") or qs.get("adset_id") or [""])[0].strip()
        roas_str = (qs.get("roas") or [""])[0].strip()

        if not adset_id or not roas_str:
            self._respond(400, {"error": "missing params — expected ?id=<adset_id>&roas=1.8"})
            return

        try:
            roas = float(roas_str)
        except ValueError:
            self._respond(400, {"error": f"invalid roas value: {roas_str!r}"})
            return

        if not (1.2 <= roas <= 5.0):
            self._respond(400, {"error": f"roas {roas} out of safe bounds (1.2–5.0)"})
            return

        bid_amount = int(round(roas * 10000))
        logger.info(f"Manual ROAS target: adset {adset_id} → {roas}x (bid_amount={bid_amount})")

        try:
            config = Config.from_env()
            resp = requests.post(
                f"{API_BASE}/{adset_id}?access_token={config.meta_access_token}",
                data={
                    "bid_strategy": "LOWEST_COST_WITH_MIN_ROAS",
                    "bid_amount": str(bid_amount),
                },
                timeout=60,
            )
            if resp.ok:
                logger.info(f"ROAS target set: {adset_id} → {roas}x")
                self._respond(200, {
                    "status": "ok",
                    "adset_id": adset_id,
                    "roas_target": roas,
                    "bid_amount": bid_amount,
                    "bid_strategy": "LOWEST_COST_WITH_MIN_ROAS",
                })
            else:
                try:
                    err = resp.json().get("error", {})
                    reason = err.get("error_user_title", err.get("message", "Unknown"))
                except Exception:
                    reason = f"HTTP {resp.status_code}"
                logger.error(f"Failed to set ROAS target on {adset_id}: {reason}")
                self._respond(resp.status_code, {
                    "status": "error",
                    "adset_id": adset_id,
                    "reason": reason,
                    "body": resp.text[:500],
                })
        except Exception as e:
            logger.error(f"set-adset-roas error: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _manual_activate(self):
        """Manually turn ON an ad or adset by ID: /activate?id=<meta_id>"""
        from urllib.parse import urlparse, parse_qs
        from meta_api import API_BASE
        from config import Config

        qs = parse_qs(urlparse(self.path).query)
        obj_id = (qs.get("id") or [""])[0].strip()

        if not obj_id:
            self._respond(400, {"error": "missing ?id=<meta_id> query parameter"})
            return

        logger.info(f"Manual activate request for {obj_id}")
        try:
            config = Config.from_env()
            resp = requests.post(
                f"{API_BASE}/{obj_id}?access_token={config.meta_access_token}",
                data={"status": "ACTIVE"},
                timeout=60,
            )
            if resp.ok:
                logger.info(f"Manually activated {obj_id}")
                self._respond(200, {"status": "ok", "id": obj_id, "action": "activated"})
            else:
                try:
                    err = resp.json().get("error", {})
                    reason = err.get("error_user_title", err.get("message", "Unknown"))
                except Exception:
                    reason = f"HTTP {resp.status_code}"
                logger.error(f"Failed to activate {obj_id}: {reason}")
                self._respond(resp.status_code, {"status": "error", "id": obj_id, "reason": reason, "body": resp.text[:500]})
        except Exception as e:
            logger.error(f"Manual activate error: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _test_pause(self, source: str):
        """Test write permissions by pausing a single known ad."""
        import os
        from meta_api import API_BASE
        from config import Config

        logger.info(f"Testing pause write permission via {source}")
        TEST_AD_ID = "1237673985243723"

        try:
            config = Config.from_env()
            url = f"{API_BASE}/{TEST_AD_ID}"

            # Check token permissions
            perm_resp = requests.get(
                f"{API_BASE}/me/permissions?access_token={config.meta_access_token}",
                timeout=30,
            )
            permissions = {}
            if perm_resp.ok:
                for p in perm_resp.json().get("data", []):
                    permissions[p["permission"]] = p["status"]

            has_ads_management = permissions.get("ads_management") == "granted"
            has_ads_read = permissions.get("ads_read") == "granted"

            result = {
                "has_ads_read": has_ads_read,
                "has_ads_management": has_ads_management,
                "all_permissions": permissions,
                "verdict": "Token has write access — ready to go" if has_ads_management else "MISSING ads_management — regenerate token with this permission",
            }

            self._respond(200, result)
        except Exception as e:
            logger.error(f"Test pause error: {e}")
            self._respond(500, {"status": "error", "message": str(e)})

    def _run_async(self, check_fn, source: str):
        logger.info(f"Async trigger via {source}")
        try:
            check_fn()
        except Exception as e:
            logger.error(f"Async check failed: {e}")

    def _respond(self, status: int, data: dict):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def _respond_text(self, status: int, text: str):
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(text.encode())

    def log_message(self, format, *args):
        logger.info(f"{self.client_address[0]} - {format % args}")


def _send_failure_notification(error_msg: str):
    """Send a Slack message when the daily run fails."""
    webhook = os.environ.get("SLACK_WEBHOOK_URL")
    if not webhook:
        return
    try:
        now = datetime.now(AEST).strftime("%a %d %b %Y %H:%M %Z")
        requests.post(webhook, json={
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": f"❌ Daily check failed — {now}"}},
                {"type": "section", "text": {"type": "mrkdwn", "text": f"```{error_msg[:500]}```\nWill retry in 15 minutes."}},
            ]
        }, timeout=10)
    except Exception:
        pass


def _run_daily_scheduler():
    """Background thread: runs both reports daily at 1am AEST. Retries once after 15 min on failure."""
    while True:
        now = datetime.now(AEST)
        # Next 1am AEST
        next_run = now.replace(hour=1, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        wait_seconds = next_run.timestamp() - now.timestamp()
        logger.info(f"Scheduler: next run at {next_run.isoformat()} ({wait_seconds:.0f}s from now)")
        time.sleep(wait_seconds)

        logger.info("Scheduler: running daily checks")

        # Auto-pause (with a single 15-min retry on failure)
        try:
            run_check()
        except Exception as e:
            logger.error(f"Scheduled auto-pause failed: {e}")
            _send_failure_notification(str(e))
            logger.info("Scheduler: retrying auto-pause in 15 minutes...")
            time.sleep(900)
            try:
                run_check()
            except Exception as e2:
                logger.error(f"Auto-pause retry also failed: {e2}")

        # 3d hard-kill for CC/SCALE/VALUE ads — DISABLED.
        # Module + /ad-kill-3d endpoint remain for manual triggering, but
        # nothing fires automatically. Uncomment to re-enable.
        # try:
        #     logger.info("Scheduler: running daily ad 3d hard-kill")
        #     run_ad_kill_3d()
        # except Exception as e:
        #     logger.error(f"Scheduled ad-kill-3d failed: {e}")
        #     _send_failure_notification(f"ad-kill-3d: {e}")

        # 3d hard-kill for CBO ads — DISABLED.
        # Module + /cbo-ad-kill-3d endpoint remain for manual triggering,
        # but nothing fires automatically. Uncomment to re-enable.
        # try:
        #     logger.info("Scheduler: running daily CBO ad 3d hard-kill")
        #     run_cbo_ad_kill_3d()
        # except Exception as e:
        #     logger.error(f"Scheduled cbo-ad-kill-3d failed: {e}")
        #     _send_failure_notification(f"cbo-ad-kill-3d: {e}")


def _send_stop_loss_failure(error_msg: str):
    """Notify Slack when a stop-loss run fails."""
    webhook = os.environ.get("SLACK_WEBHOOK_URL")
    if not webhook:
        return
    try:
        now = datetime.now(AEST).strftime("%d %b %H:%M %Z")
        requests.post(webhook, json={
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": f"❌ Stop-loss run failed — {now}"}},
                {"type": "section", "text": {"type": "mrkdwn", "text": f"```{error_msg[:500]}```\nWill retry in 15 minutes."}},
            ]
        }, timeout=10)
    except Exception:
        pass


FAST_TESTING_INTERVAL = 60 * 60   # seconds; drop to 15 * 60 when budgets get big
_fast_testing_last_run = [0.0]
PACE_CHECK_INTERVAL = 60 * 60
_pace_last_run = [0.0]


def _run_stop_loss_scheduler():
    """Background thread: runs the stop-loss check every 15 minutes. Forever."""
    time.sleep(30)  # let server come up first
    consecutive_failures = 0
    while True:
        try:
            logger.info("Scheduler: running 15-min stop-loss check")
            run_stop_loss()
            consecutive_failures = 0
        except Exception as e:
            consecutive_failures += 1
            logger.error(f"Stop-loss check failed (consecutive: {consecutive_failures}): {e}")
            # Notify on every failure so you know immediately
            _send_stop_loss_failure(f"{type(e).__name__}: {e}")
        try:
            logger.info("Scheduler: running 15-min scale retire (7d)")
            run_scale_retire()
        except Exception as e:
            logger.error(f"Scale retire failed: {e}")
            _send_stop_loss_failure(f"scale-retire: {type(e).__name__}: {e}")
        try:
            logger.info("Scheduler: running 15-min testing ad rules (7d)")
            run_testing_ad_rules()
        except Exception as e:
            logger.error(f"Testing ad rules failed: {e}")
            _send_stop_loss_failure(f"testing-ad-rules: {type(e).__name__}: {e}")
        try:
            logger.info("Scheduler: running 15-min adset ROAS restart")
            run_adset_roas_restart()
        except Exception as e:
            logger.error(f"Adset ROAS restart failed: {e}")
            _send_stop_loss_failure(f"adset-roas-restart: {type(e).__name__}: {e}")
        try:
            logger.info("Scheduler: running 15-min testing clickbait stop")
            run_testing_clickbait()
        except Exception as e:
            logger.error(f"Testing clickbait failed: {e}")
            _send_stop_loss_failure(f"testing-clickbait: {type(e).__name__}: {e}")
        # Fast testing runs hourly (every 4th pass of this loop).
        if time.time() - _fast_testing_last_run[0] >= FAST_TESTING_INTERVAL - 60:
            _fast_testing_last_run[0] = time.time()
            try:
                logger.info("Scheduler: running hourly fast testing loop")
                run_fast_testing()
            except Exception as e:
                logger.error(f"Fast testing failed: {e}")
                _send_stop_loss_failure(f"fast-testing: {type(e).__name__}: {e}")
        # Pace alert hourly. Failures are only logged: it is an alert, and Slack-ing every
        # failed check during a Meta outage would just add noise.
        if time.time() - _pace_last_run[0] >= PACE_CHECK_INTERVAL - 60:
            _pace_last_run[0] = time.time()
            try:
                run_pace_check()
            except Exception as e:
                logger.error(f"Pace check failed: {e}")
        try:
            logger.info("Scheduler: running 15-min ad disaster stop")
            run_disaster_stop()
        except Exception as e:
            logger.error(f"Disaster stop failed: {e}")
            _send_stop_loss_failure(f"disaster-stop: {type(e).__name__}: {e}")
        time.sleep(15 * 60)


def _run_testing_kill_scheduler():
    """Background thread: runs the testing kill check every 1 hour. Forever."""
    time.sleep(60)  # let server come up first, stagger from stop-loss
    consecutive_failures = 0
    while True:
        try:
            logger.info("Scheduler: running hourly testing-kill check")
            run_testing_kill()
            consecutive_failures = 0
        except Exception as e:
            consecutive_failures += 1
            logger.error(f"Testing-kill check failed (consecutive: {consecutive_failures}): {e}")
            _send_stop_loss_failure(f"testing-kill: {type(e).__name__}: {e}")
        time.sleep(60 * 60)


def _run_cap_report_scheduler():
    """Background thread: cost/bid cap guidance report at 1am AEST daily."""
    while True:
        now = datetime.now(AEST)
        next_run = now.replace(hour=1, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        time.sleep(next_run.timestamp() - now.timestamp())
        try:
            logger.info("Scheduler: running 1am AEST cap report")
            run_cap_report()
        except Exception as e:
            logger.error(f"Cap report failed: {e}")
            _send_stop_loss_failure(f"cap-report: {type(e).__name__}: {e}")
        try:
            logger.info("Scheduler: running 1am AEST graduation report")
            run_graduation_report()
        except Exception as e:
            logger.error(f"Graduation report failed: {e}")
            _send_stop_loss_failure(f"graduation-report: {type(e).__name__}: {e}")
        try:
            logger.info("Scheduler: running 1am AEST scale post report")
            run_post_report()
        except Exception as e:
            logger.error(f"Post report failed: {e}")
            _send_stop_loss_failure(f"post-report: {type(e).__name__}: {e}")
        try:
            logger.info("Scheduler: running 1am AEST scale watch")
            run_scale_watch()
        except Exception as e:
            logger.error(f"Scale watch failed: {e}")
            _send_stop_loss_failure(f"scale-watch: {type(e).__name__}: {e}")


def _run_midnight_restart_scheduler():
    """Background thread: runs the midnight adset restart at 12:05am AEST."""
    while True:
        now = datetime.now(AEST)
        # Next 12:05am AEST
        next_run = now.replace(hour=0, minute=5, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        wait_seconds = next_run.timestamp() - now.timestamp()
        logger.info(f"Midnight-restart scheduler: next run at {next_run.isoformat()} ({wait_seconds:.0f}s from now)")
        time.sleep(wait_seconds)

        # One-off (15 Dec 2026 only): campaigns paused for the Meta outage come back on.
        try:
            from one_off_restart import run_one_off_campaign_restart
            run_one_off_campaign_restart()
        except Exception as e:
            logger.error(f"One-off campaign restart failed: {e}")
            _send_stop_loss_failure(f"one-off campaign restart: {type(e).__name__}: {e}")

        # Retire chronic TESTING losers first so the restart below skips them.
        try:
            logger.info("Scheduler: running 12:05am AEST testing retire")
            run_testing_retire()
        except Exception as e:
            logger.error(f"Testing retire failed: {e}")
            _send_stop_loss_failure(f"testing-retire: {type(e).__name__}: {e}")

        # Clean-up before the restarts, so retired ads are marked OFF first.
        try:
            logger.info("Scheduler: running 12:05am AEST testing clean-up")
            run_testing_cleanup()
        except Exception as e:
            logger.error(f"Testing clean-up failed: {e}")
            _send_stop_loss_failure(f"testing-cleanup: {type(e).__name__}: {e}")

        # After the clean-up, so the nightly rules only see ads that were live.
        try:
            logger.info("Scheduler: running 12:05am AEST fast-testing 2nd chances")
            run_fast_testing_midnight()
        except Exception as e:
            logger.error(f"Fast testing midnight failed: {e}")
            _send_stop_loss_failure(f"fast-testing-midnight: {type(e).__name__}: {e}")

        try:
            logger.info("Scheduler: running 12:05am AEST disaster-stop restarts")
            run_disaster_midnight()
        except Exception as e:
            logger.error(f"Disaster midnight failed: {e}")
            _send_stop_loss_failure(f"disaster-midnight: {type(e).__name__}: {e}")

        # Strikes before the restart, so struck-out ads are marked OFF first.
        try:
            logger.info("Scheduler: running 12:05am AEST ad strikes")
            run_ad_strikes()
        except Exception as e:
            logger.error(f"Ad strikes failed: {e}")
            _send_stop_loss_failure(f"ad-strikes: {type(e).__name__}: {e}")

        try:
            logger.info("Scheduler: running 12:05am AEST surf reset")
            run_surf_reset()
        except Exception as e:
            logger.error(f"Surf reset failed: {e}")
            _send_stop_loss_failure(f"surf-reset: {type(e).__name__}: {e}")

        # The restart is the one job that must land. Meta's ad-account call
        # limit is shared with every other tool and midnight is its busiest
        # moment, so on a failure wait 15 min and try again, up to 3 tries.
        for attempt in range(1, 4):
            try:
                logger.info(f"Scheduler: running 12:05am AEST midnight restart (try {attempt}/3)")
                run_midnight_restart()
                break
            except Exception as e:
                logger.error(f"Midnight restart failed (try {attempt}/3): {e}")
                if attempt < 3:
                    time.sleep(900)
                else:
                    _send_stop_loss_failure(f"midnight-restart (3 tries, 15 min apart): {type(e).__name__}: {e}")


def start_server():
    port = int(os.environ.get("PORT", 8080))

    # Start daily scheduler in background
    scheduler = threading.Thread(target=_run_daily_scheduler, daemon=True)
    scheduler.start()
    logger.info("Daily scheduler started (1am AEST)")

    # Start 15-min stop-loss scheduler
    stop_loss_thread = threading.Thread(target=_run_stop_loss_scheduler, daemon=True)
    stop_loss_thread.start()
    logger.info("Stop-loss scheduler started (every 15 min)")

    # Start hourly testing-kill scheduler
    testing_kill_thread = threading.Thread(target=_run_testing_kill_scheduler, daemon=True)
    testing_kill_thread.start()
    logger.info("Testing-kill scheduler started (every 1 hour)")

    # Start 12:05am midnight adset restart scheduler
    midnight_thread = threading.Thread(target=_run_midnight_restart_scheduler, daemon=True)
    midnight_thread.start()
    logger.info("Midnight-restart scheduler started (12:05am AEST daily)")

    cap_report_thread = threading.Thread(target=_run_cap_report_scheduler, daemon=True)
    cap_report_thread.start()
    logger.info("Cap-report scheduler started (1am AEST daily)")

    server = HTTPServer(("0.0.0.0", port), TriggerHandler)
    logger.info(f"Server listening on port {port}")
    logger.info(f"  GET  /run            — run all checks")
    logger.info(f"  GET  /fatigue        — fatigue check only")
    logger.info(f"  GET  /pause          — auto-pause dry run")
    logger.info(f"  GET  /stoploss       — intra-day stop-loss")
    logger.info(f"  GET  /testing-kill   — testing campaign kill")
    logger.info(f"  GET  /midnight-restart — reactivate qualifying adsets")
    logger.info(f"  GET  /ad-kill-3d     — 3d hard-kill for CC/SCALE/VALUE ads")
    logger.info(f"  GET  /cbo-ad-kill-3d — 3d hard-kill for CBO ads (MIK/LED)")
    logger.info(f"  GET  /activate?id=X  — manually reactivate an ad/adset")
    logger.info(f"  GET  /set-adset-roas?id=X&roas=1.8 — set min-ROAS bid target")
    logger.info(f"  POST /slack/trigger  — Slack: all checks")
    logger.info(f"  POST /slack/fatigue  — Slack: fatigue only")
    logger.info(f"  POST /slack/pause    — Slack: auto-pause")
    logger.info(f"  POST /slack/stoploss — Slack: stop-loss")
    logger.info(f"  POST /slack/testing-kill — Slack: testing kill")
    logger.info(f"  POST /slack/midnight-restart — Slack: midnight restart")
    logger.info(f"  POST /slack/ad-kill-3d — Slack: 3d hard-kill (CC/SCALE/VALUE)")
    logger.info(f"  POST /slack/cbo-ad-kill-3d — Slack: CBO ad 3d hard-kill")
    logger.info(f"  GET  /health         — health check")
    server.serve_forever()


if __name__ == "__main__":
    import logging
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    start_server()
