"""
Backtest of the fast testing gates on real history. Read-only.

Replays every TESTING ad launched in the window day by day, exactly as the live
loop would judge it (since launch for its first 7 days; after a strike, a 2nd
chance judged on that day alone, with the 3-day hold and purchase protection),
then compares what the gates would have stopped with what the ad actually did
AFTERWARDS (it really kept running, so the "after" numbers are real).

Daily granularity: the live loop acts within the hour, so real savings are a
little larger than shown here. Uses today's bars (fast_testing.refresh_bar).

Two views:
  1. Outcomes — ads stopped vs kept, the ROAS of the spend after each stop,
     false positives (stopped, then made money) and misses (kept, lost money).
  2. Checkpoint — cost/ATC at the gate-3 spend point (14x bar) vs how the ad's
     LATER spend performed. This is the "does cost/ATC predict ROAS" table.

GET /fast-testing-backtest?days=60            (JSON summary)
GET /fast-testing-backtest?days=60&format=csv (one row per ad)
"""

import csv
import io
from collections import defaultdict
from datetime import timedelta

import fast_testing as ft
from config import Config
from stop_loss import _is_testing_campaign
from testing_ad_rules import _fetch_daily, _today

FIELDS = ("spend", "revenue", "atcs", "clicks", "purchases", "impressions")
GOOD_ROAS = 1.3            # "made money" for false-positive / kept-good checks
LOSS_ROAS = 1.0
MIN_AFTER_SPEND = 100.0    # after-stop spend needed to call a stop a false positive
MISS_SPEND = 150.0         # kept ads below LOSS_ROAS with at least this spend = missed


def _zero() -> dict:
    return {f: 0 for f in FIELDS}


def _add(a: dict, b: dict) -> None:
    for f in FIELDS:
        a[f] += b.get(f, 0)


def _roas(m: dict) -> float:
    return m["revenue"] / m["spend"] if m["spend"] else 0.0


def _bucket(atcs: int, cpa: float, bar: float) -> str:
    if atcs == 0:
        return "a. 0 ATCs"
    x = cpa / bar
    if x <= 1.0:
        return "b. at/under bar"
    if x <= 1.4:
        return "c. 1-1.4x bar (grey)"
    if x <= 2.1:
        return "d. 1.4-2.1x bar (gate 3)"
    return "e. over 2.1x bar (gate 2)"


def run_backtest(config: Config, days: int = 60) -> tuple[dict, list[dict]]:
    days = max(14, min(days, 90))
    ft.refresh_bar(config)
    until = _today() - timedelta(days=1)
    since = until - timedelta(days=days - 1)
    rows = _fetch_daily(config, None, _is_testing_campaign, "testing", since, until, active_only=False)

    by_ad: dict[str, dict] = defaultdict(dict)
    meta: dict[str, dict] = {}
    for r in rows:
        day = by_ad[r["ad_id"]].setdefault(r["date"], _zero())
        _add(day, r)
        meta.setdefault(r["ad_id"], r)

    results = []
    for ad_id, daily in by_ad.items():
        launch = min(daily)
        if launch == since:          # may have launched before the window
            continue
        m0 = meta[ad_id]
        led = ft._is_led(m0["ad_name"], m0["adset_name"], m0["campaign_name"])
        bar = ft._bar["led" if led else "core"]
        checkpoint = ft.G3_SPEND_X * bar

        cum, total = _zero(), _zero()
        strike_day = off_day = None
        at_cp = None                  # (atcs, cpa) when cumulative spend first reaches the checkpoint
        after_cp = _zero()
        through_off = None
        d = launch
        while d <= until:
            today = daily.get(d, _zero())
            prev = _zero()
            for k in range(1, ft.HOLD_DAYS + 1):
                _add(prev, daily.get(d - timedelta(days=k), _zero()))
            _add(total, today)
            if at_cp is not None:
                _add(after_cp, today)
            _add(cum, today)
            if at_cp is None and cum["spend"] >= checkpoint:
                at_cp = (cum["atcs"], cum["spend"] / cum["atcs"] if cum["atcs"] else float("inf"))

            if off_day is None and today["spend"] > 0:
                protected_today = today["purchases"] >= 1 and _roas(today) >= ft.TODAY_PROTECT_ROAS
                if strike_day is None:
                    if (d - launch).days < ft.LOOKBACK_DAYS:
                        why = ft._kill_reason(cum, led)
                        if why and not protected_today and not ft._recent_good(prev if prev["spend"] else None, led):
                            strike_day = d
                else:
                    why = ft._kill_reason(today, led)
                    if why and not protected_today and not ft._recent_good(prev if prev["spend"] else None, led):
                        off_day = d
                        through_off = dict(total)
            d += timedelta(days=1)

        stop_day = off_day
        before = through_off or total
        after = {f: total[f] - before[f] for f in FIELDS}
        if off_day is None:
            verdict = ("kept — losing" if total["spend"] >= MISS_SPEND and _roas(total) < LOSS_ROAS
                       else "kept — good" if _roas(total) >= GOOD_ROAS else "kept")
        else:
            verdict = ("stopped — later made money" if after["spend"] >= MIN_AFTER_SPEND and _roas(after) >= GOOD_ROAS
                       else "stopped")
        results.append({
            "ad_id": ad_id, "ad": m0["ad_name"], "adset": m0["adset_name"], "product": "LED" if led else "MIK/GHK",
            "launch": launch.isoformat(), "bar": round(bar, 2),
            "spend": round(total["spend"], 2), "atcs": total["atcs"], "purchases": total["purchases"],
            "roas": round(_roas(total), 2),
            "strike_day": strike_day.isoformat() if strike_day else "",
            "off_day": stop_day.isoformat() if stop_day else "",
            "spend_to_off": round(before["spend"], 2) if off_day else "",
            "spend_after_off": round(after["spend"], 2) if off_day else "",
            "roas_after_off": round(_roas(after), 2) if off_day and after["spend"] else "",
            "checkpoint_spend": round(checkpoint, 2),
            "cpa_at_checkpoint": (round(at_cp[1], 2) if at_cp and at_cp[0] else ("0 ATC" if at_cp else "")),
            "bucket": _bucket(at_cp[0], at_cp[1], bar) if at_cp else "",
            "spend_after_checkpoint": round(after_cp["spend"], 2) if at_cp else "",
            "roas_after_checkpoint": round(_roas(after_cp), 2) if at_cp and after_cp["spend"] else "",
            "verdict": verdict,
            "_after": after, "_after_cp": after_cp, "_total": total,
        })

    return _summary(results, since, until), results


def _summary(results: list[dict], since, until) -> dict:
    def agg(rs, key="_total"):
        m = _zero()
        for r in rs:
            _add(m, r[key])
        return {"ads": len(rs), "spend": round(m["spend"]), "roas": round(_roas(m), 2)}

    stopped = [r for r in results if r["off_day"]]
    kept = [r for r in results if not r["off_day"]]
    after = agg(stopped, "_after")
    out = {
        "window": f"{since}..{until}",
        "bars": {"MIK/GHK": ft._bar["core"], "LED": ft._bar["led"]},
        "all_testing_ads": agg(results),
        "stopped": {**agg(stopped), "spend_after_stop_would_be_saved": after["spend"],
                    "roas_of_that_saved_spend": after["roas"]},
        "kept": agg(kept),
        "false_positives_stopped_then_made_money": [
            {k: r[k] for k in ("ad", "adset", "off_day", "spend_after_off", "roas_after_off", "roas")}
            for r in stopped if r["verdict"].startswith("stopped — later")],
        "misses_kept_but_lost_money": [
            {k: r[k] for k in ("ad", "adset", "spend", "roas", "atcs", "cpa_at_checkpoint")}
            for r in kept if r["verdict"] == "kept — losing"],
        "kept_big_spenders_good_roas": [
            {k: r[k] for k in ("ad", "spend", "roas")}
            for r in sorted(kept, key=lambda r: -r["spend"]) if r["spend"] >= 300 and r["roas"] >= GOOD_ROAS],
    }
    buckets = defaultdict(list)
    for r in results:
        if r["bucket"]:
            buckets[r["bucket"]].append(r)
    out["cost_per_atc_at_checkpoint_vs_later_roas"] = {
        b: {"ads": len(rs), "later_spend": agg(rs, "_after_cp")["spend"], "later_roas": agg(rs, "_after_cp")["roas"],
            "ads_later_roas_1.3+": sum(1 for r in rs if r["roas_after_checkpoint"] != "" and r["roas_after_checkpoint"] >= GOOD_ROAS
                                       and r["_after_cp"]["spend"] >= MIN_AFTER_SPEND)}
        for b, rs in sorted(buckets.items())
    }
    out["never_reached_checkpoint"] = agg([r for r in results if not r["bucket"]])
    return out


def backtest_csv(results: list[dict]) -> str:
    buf = io.StringIO()
    cols = [k for k in (results[0] if results else {}) if not k.startswith("_")]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in sorted(results, key=lambda r: -r["spend"]):
        w.writerow(r)
    return buf.getvalue()
