"""
Backtest of the fast testing rules on real history. Read-only.

Replays every TESTING ad set launched in the window day by day against the live
rules in fast_testing (checkpoint 1 at 3.4x CPA: ROAS < 0.3 -> off, 3+ purchases at
ROAS >= 1.3 -> proven; checkpoint 2 at 11x CPA: ROAS < 0.8 -> off), then reports what each ad set
actually did AFTERWARDS (it really kept running, so the "after" numbers are real).

Daily granularity: the live loop acts within the hour, so it stops a little
earlier than shown. Uses today's CPA (fast_testing.refresh_cpa).

GET /fast-testing-backtest?days=60            (JSON summary)
GET /fast-testing-backtest?days=60&format=csv (one row per ad set)
"""

import csv
import io
from collections import defaultdict
from datetime import timedelta

import fast_testing as ft
from config import Config
from stop_loss import _is_testing_campaign
from testing_ad_rules import _fetch_daily, _today

GOOD_ROAS = 1.3
MIN_AFTER_SPEND = 200.0


def _add(a: dict, b: dict) -> None:
    for f in ft.FIELDS:
        a[f] += b.get(f, 0)


def run_backtest(config: Config, days: int = 60) -> tuple[dict, list[dict]]:
    days = max(14, min(days, 90))
    ft.refresh_cpa(config)
    until = _today() - timedelta(days=1)
    since = until - timedelta(days=days - 1)
    # Whole-account history in one request is too much for Meta beyond ~60 days: fetch in 15-day chunks.
    rows, start = [], since
    while start <= until:
        end = min(start + timedelta(days=14), until)
        rows += _fetch_daily(config, None, _is_testing_campaign, "testing", start, end, active_only=False)
        start = end + timedelta(days=1)

    by_set: dict[str, dict] = defaultdict(lambda: defaultdict(ft._zero))
    meta: dict[str, dict] = {}
    for r in rows:
        _add(by_set[r["adset_id"]][r["date"]], r)
        meta.setdefault(r["adset_id"], r)

    results = []
    for sid, daily in by_set.items():
        launch = min(daily)
        if launch == since:           # may have launched before the window
            continue
        name = meta[sid]["adset_name"]
        led = ft._is_led(name, meta[sid]["campaign_name"])
        cum, total, after = ft._zero(), ft._zero(), ft._zero()
        off_day = off_tag = proven_day = None
        after_proven = ft._zero()
        for d in sorted(daily):
            x = daily[d]
            _add(total, x)
            if off_day:
                _add(after, x)
                continue
            if proven_day:
                _add(after_proven, x)
            _add(cum, x)
            if (d - launch).days < ft.LOOKBACK_DAYS:
                kill = ft.kill_reason(cum, led)
                if kill:
                    off_day, off_tag = d, kill[0].replace(" - ", "")
                elif not proven_day and ft.is_proven(cum, led):
                    proven_day = d
        results.append({
            "adset": name, "product": "LED" if led else "MIK/GHK", "launch": launch.isoformat(),
            "spend": round(total["spend"], 2), "purchases": int(total["purchases"]), "roas": round(ft._roas(total), 2),
            "off_day": off_day.isoformat() if off_day else "", "off_rule": off_tag or "",
            "spend_after_off": round(after["spend"], 2) if off_day else "",
            "roas_after_off": round(ft._roas(after), 2) if off_day and after["spend"] else "",
            "proven_day": proven_day.isoformat() if proven_day else "",
            "spend_after_proven": round(after_proven["spend"], 2) if proven_day else "",
            "roas_after_proven": round(ft._roas(after_proven), 2) if proven_day and after_proven["spend"] else "",
            "_total": total, "_after": after, "_after_proven": after_proven,
        })

    def agg(rs, key="_total"):
        m = ft._zero()
        for r in rs:
            _add(m, r[key])
        return {"ad_sets": len(rs), "spend": round(m["spend"]), "roas": round(ft._roas(m), 2)}

    stopped = [r for r in results if r["off_day"]]
    proven = [r for r in results if r["proven_day"]]
    summary = {
        "window": f"{since}..{until}",
        "cost_per_purchase": {"MIK/GHK": ft._cpa["core"], "LED": ft._cpa["led"]},
        "all_testing_ad_sets": agg(results),
        "turned_off": {**agg(stopped), "spend_after_stop_would_be_saved": agg(stopped, "_after")["spend"],
                       "roas_of_that_saved_spend": agg(stopped, "_after")["roas"]},
        "good_ad_sets_turned_off": [
            {k: r[k] for k in ("adset", "off_day", "off_rule", "spend_after_off", "roas_after_off")}
            for r in stopped if r["_after"]["spend"] >= MIN_AFTER_SPEND and ft._roas(r["_after"]) >= GOOD_ROAS],
        "proven": {**agg(proven), "spend_after_proven": agg(proven, "_after_proven")["spend"],
                   "roas_after_proven": agg(proven, "_after_proven")["roas"]},
        "everything_else": agg([r for r in results if not r["off_day"] and not r["proven_day"]]),
    }
    return summary, results


def backtest_csv(results: list[dict]) -> str:
    buf = io.StringIO()
    cols = [k for k in (results[0] if results else {}) if not k.startswith("_")]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in sorted(results, key=lambda r: -r["spend"]):
        w.writerow(r)
    return buf.getvalue()
