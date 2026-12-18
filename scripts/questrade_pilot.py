"""Read-only 18-month provider pilot for the production relative-strength build.

Run locally: python scripts/questrade_pilot.py
Only a diagnostic JSON report under ignored tmp/ is written. The production
scripts, Yahoo configuration, ticker cache and published outputs are untouched.
"""
from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import math
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from yfinance.utils import auto_adjust

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT.parent / "myindustrydashboard" / "market-dashboard"
SYMBOLS = (
    "SPY AAPL NVDA CLS MSFT AMZN META GOOGL TSLA AMD AVGO MU SNDK NFLX JPM BAC GS V MA "
    "WMT COST TGT XOM CVX FSLR NEE LLY UNH ABBV RYTM CELH RKLB ASTS IONQ SOUN HIMS CRWV APRE DLO BGIN"
).split()
BENCHMARK = "SPY"
WINDOWS = (63, 126, 189, 252)
ET = ZoneInfo("America/New_York")


def load_ranking_functions(path: Path = ROOT / "rs_ranking.py") -> dict:
    """Execute just the production formula definitions, never module top-level.

    Importing rs_ranking normally imports rs_data, which fetches the entire
    universe at import time. Reading the four function definitions avoids that
    network work and avoids maintaining a second, potentially drifting formula.
    """
    names = {"relative_strength", "strength", "quarters_perf", "avg_volume"}
    tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    if len(functions) != len(names) or {node.name for node in functions} != names:
        raise RuntimeError("Production ranking functions changed; review pilot before running")
    scope = {"pd": pd}
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), scope)
    return {name: scope[name] for name in names}


def session_candidate(now: dt.datetime) -> dt.date:
    """Last weekday after the normal 16:00 ET close; not a holiday calendar."""
    eastern = now.astimezone(ET)
    day = eastern.date()
    if eastern.hour < 16:
        day -= dt.timedelta(days=1)
    while day.weekday() >= 5:
        day -= dt.timedelta(days=1)
    return day


def positive(value) -> float | None:
    try:
        n = float(value)
        return n if math.isfinite(n) and n > 0 else None
    except (ValueError, TypeError):
        return None


def finite_volume(value) -> float | None:
    try:
        n = float(value)
        return n if math.isfinite(n) and n >= 0 else None
    except (ValueError, TypeError):
        return None


def pct_diff(a, b) -> float | None:
    return round((a / b - 1) * 100, 6) if a is not None and b is not None and b > 0 else None


def number_diff(a, b) -> float | None:
    return round(a - b, 6) if a is not None and b is not None else None


def rows_from_frame(frame: pd.DataFrame, first: str, last: str) -> list[dict]:
    rows = {}
    for stamp, row in frame.iterrows():
        day = stamp.date().isoformat()
        close = positive(row.get("Close"))
        if not first <= day <= last or close is None:
            continue
        rows[day] = {"date": day, "close": close, "open": positive(row.get("Open")),
                     "high": positive(row.get("High")), "low": positive(row.get("Low")),
                     "volume": finite_volume(row.get("Volume"))}
    return [rows[day] for day in sorted(rows)]


def parse_yahoo(data: pd.DataFrame, symbols: list[str], first: str, last: str) -> dict:
    result = {}
    if data is None or data.empty:
        return result
    for symbol in symbols:
        try:
            frame = data.xs(symbol, axis=1, level=-1) if isinstance(data.columns, pd.MultiIndex) else data
        except KeyError:
            continue
        if "Close" not in frame or (not isinstance(data.columns, pd.MultiIndex) and len(symbols) != 1):
            continue
        frame = frame.sort_index()
        raw = rows_from_frame(frame, first, last)
        if not raw:
            continue
        if "Adj Close" in frame:
            # Same function yfinance applies for production auto_adjust=True.
            adjusted = rows_from_frame(auto_adjust(frame), first, last)
        else:
            adjusted = []  # Never silently substitute unadjusted for adjusted.
        events = {}
        for column in ("Dividends", "Stock Splits"):
            events[column] = None if column not in frame else [
                {"date": stamp.date().isoformat(), "value": float(value)}
                for stamp, value in frame[column].items()
                if first <= stamp.date().isoformat() <= last and positive(value) is not None
            ]
        result[symbol] = {"raw": raw, "adjusted": adjusted, "events": events,
                          "duplicates": int(frame.index.duplicated().sum())}
    return result


def dates(rows: list[dict]) -> set[str]:
    return {row["date"] for row in rows}


def through(rows: list[dict], last: str | None) -> list[dict]:
    return [row for row in rows if last and row["date"] <= last]


def last_date(rows: list[dict]) -> str | None:
    return rows[-1]["date"] if rows else None


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    index = (len(s) - 1) * p
    lo, hi = math.floor(index), math.ceil(index)
    return round(s[lo] + (s[hi] - s[lo]) * (index - lo), 6)


def paired_differences(a: list[dict], b: list[dict], fields: tuple[str, ...]) -> dict:
    lookup = {row["date"]: row for row in b}
    values = {field: [] for field in fields}
    for row in a:
        other = lookup.get(row["date"])
        if other:
            for field in fields:
                diff = pct_diff(row.get(field), other.get(field))
                if diff is not None:
                    values[field].append(abs(diff))
    return {field: {"samples": len(v), "p95_abs_pct": percentile(v, .95), "max_abs_pct": percentile(v, 1)}
            for field, v in values.items()}


def anchors(rows: list[dict]) -> list[str]:
    # Production quarters_perf uses tail(min(len(closes), n*63)), i.e. the
    # first of the last N bars, NOT a [-N-1] anchor.
    return [rows[-min(len(rows), n)]["date"] for n in WINDOWS] if rows else []


def rs_score(stock: list[dict], benchmark: list[dict], formulas: dict) -> float | None:
    if len(stock) < 120 or len(benchmark) < 120 or last_date(stock) != last_date(benchmark):
        return None
    try:
        value = float(formulas["relative_strength"](pd.Series([r["close"] for r in stock]),
                                                   pd.Series([r["close"] for r in benchmark])))
        return value if math.isfinite(value) else None
    except (ValueError, ZeroDivisionError, OverflowError):
        return None


def action_checks(q: list[dict], y: list[dict], ya: list[dict], events: dict) -> list[dict]:
    """Compare closes on both sides of each reported dividend or split."""
    q_map, y_map, ya_map = ({r["date"]: r["close"] for r in rows} for rows in (q, y, ya))
    y_days = sorted(y_map)
    result = []
    for kind, actions in events.items():
        for action in actions or []:
            day = action["date"]
            previous = max((d for d in y_days if d < day), default=None)
            result.append({"type": kind, **action, "previous_session": previous,
                           "qt_close_change_pct": pct_diff(q_map.get(day), q_map.get(previous)),
                           "yahoo_raw_close_change_pct": pct_diff(y_map.get(day), y_map.get(previous)),
                           "yahoo_adjusted_close_change_pct": pct_diff(ya_map.get(day), ya_map.get(previous)),
                           "qt_vs_yahoo_raw_before_pct": pct_diff(q_map.get(previous), y_map.get(previous)),
                           "qt_vs_yahoo_raw_event_pct": pct_diff(q_map.get(day), y_map.get(day))})
    return result


def compare(symbol: str, qt: dict, yahoo: dict, formulas: dict, build_date: str, target: str) -> dict:
    q_info, y_info = qt.get(symbol, {}), yahoo.get(symbol, {})
    q, y, ya = q_info.get("rows", []), y_info.get("raw", []), y_info.get("adjusted", [])
    qb = qt.get(BENCHMARK, {}).get("rows", [])
    yb = yahoo.get(BENCHMARK, {}).get("raw", [])
    yab = yahoo.get(BENCHMARK, {}).get("adjusted", [])
    qd, yd = dates(q), dates(y)
    common = qd & yd
    overlap_start = max(q[0]["date"], y[0]["date"]) if q and y else None
    # Sessions present in either SPY feed are a reference, not proof that a
    # particular stock traded. Do not penalize pre-IPO dates.
    ref_days = dates(qb) | dates(yb)
    expected = {day for day in ref_days if overlap_start and overlap_start <= day <= target}
    comparison_dates = common & dates(qb) & dates(yb)
    comparison_day = max(comparison_dates) if comparison_dates else None
    qs, ys, qbs, ybs, yas, yabs = (through(rows, comparison_day) for rows in (q, y, qb, yb, ya, yab))
    scores = {"questrade": rs_score(qs, qbs, formulas), "yahoo_raw": rs_score(ys, ybs, formulas),
              "yahoo_adjusted": rs_score(yas, yabs, formulas)}
    # A shorter adjusted series must not compare different latest dates.
    if last_date(yas) != comparison_day or last_date(yabs) != comparison_day:
        scores["yahoo_adjusted"] = None
    raw_aligned = bool(qs and ys and qbs and ybs and anchors(qs) == anchors(ys) and anchors(qbs) == anchors(ybs))
    adj_aligned = bool(qs and yas and qbs and yabs and anchors(qs) == anchors(yas) and anchors(qbs) == anchors(yabs)
                       and last_date(yas) == comparison_day and last_date(yabs) == comparison_day)
    vols = {}
    for n in (10, 30, 50):
        # Production avg_volume skips missing volume values, using available
        # bars; a missing input series is left null, not zero.
        qv = formulas["avg_volume"](qs, n)
        yv = formulas["avg_volume"](ys, n)
        vols[str(n)] = {"questrade": qv, "yahoo": yv, "diff_pct": pct_diff(qv, yv),
                        "anchors_match": bool(qs and ys and [r["date"] for r in qs[-n:]] == [r["date"] for r in ys[-n:]])}
    return {
        "symbol": symbol, "comparison_day": comparison_day,
        "qt_last": last_date(q), "yahoo_last": last_date(y),
        "yahoo_production_last": max((day for day in dates(ya) if day < build_date), default=None),
        "qt_latest_close": q[-1]["close"] if q else None,
        "yahoo_latest_close": y[-1]["close"] if y else None,
        "qt_bars": len(q), "yahoo_bars": len(y), "common_bars": len(common),
        "missing_qt_vs_yahoo": sorted(yd - qd), "missing_yahoo_vs_qt": sorted(qd - yd),
        "missing_qt_vs_spy_sessions": sorted(expected - qd), "missing_yahoo_vs_spy_sessions": sorted(expected - yd),
        "missing_both_vs_spy_sessions": sorted(expected - qd - yd),
        "qt_data_quality": {key: q_info.get(key) for key in ("duplicates", "badClose", "badOHLC", "badVolume")},
        "yahoo_duplicate_dates": y_info.get("duplicates"),
        "close_same_session_diff_pct": pct_diff(qs[-1]["close"], ys[-1]["close"]) if qs and ys else None,
        "raw_history_abs_differences": paired_differences(q, y, ("open", "high", "low", "close", "volume")),
        "adjusted_history_abs_differences": paired_differences(q, ya, ("close",)),
        "corporate_actions": y_info.get("events", {}),
        "corporate_action_checks": action_checks(q, y, ya, y_info.get("events", {})), "rs_scores": scores,
        "rs_qt_minus_yahoo_adjusted": number_diff(scores["questrade"], scores["yahoo_adjusted"]),
        "rs_qt_minus_yahoo_raw": number_diff(scores["questrade"], scores["yahoo_raw"]),
        "rs_yahoo_dividend_adjustment_effect": number_diff(scores["yahoo_adjusted"], scores["yahoo_raw"]),
        "rs_raw_anchors_match": raw_aligned, "rs_adjusted_anchors_match": adj_aligned,
        "rs_anchor_dates": {"qt": anchors(qs), "yahoo_raw": anchors(ys), "yahoo_adjusted": anchors(yas),
                            "qt_spy": anchors(qbs), "yahoo_raw_spy": anchors(ybs), "yahoo_adjusted_spy": anchors(yabs)},
        "average_volume": vols,
    }


def summarize(rows: list[dict], target: str) -> dict:
    stocks = [row for row in rows if row["symbol"] != BENCHMARK]
    summary = {
        "symbols": len(rows), "qt_latest_target": sum(r["qt_last"] == target for r in rows),
        "yahoo_latest_target": sum(r["yahoo_last"] == target for r in rows),
        "yahoo_production_latest_target": sum(r["yahoo_production_last"] == target for r in rows),
        "same_latest_session": sum(bool(r["qt_last"] and r["qt_last"] == r["yahoo_last"]) for r in rows),
    }
    for reference in ("raw", "adjusted"):
        values = [abs(r[f"rs_qt_minus_yahoo_{reference}"]) for r in stocks
                  if r[f"rs_{reference}_anchors_match"] and r[f"rs_qt_minus_yahoo_{reference}"] is not None]
        summary[f"rs_vs_yahoo_{reference}"] = {"aligned_stock_comparisons": len(values),
            "aligned_on_target": sum(r["comparison_day"] == target and r[f"rs_{reference}_anchors_match"] and
                                     r[f"rs_qt_minus_yahoo_{reference}"] is not None for r in stocks),
            "median_absolute_difference": percentile(values, .5), "max_absolute_difference": percentile(values, 1)}
    return summary


def display(rows: list[dict], summary: dict) -> None:
    def event_count(row, name):
        events = row["corporate_actions"].get(name)
        return len(events) if events is not None else None

    table = [{"Ticker": r["symbol"], "QT last": r["qt_last"], "Yahoo last": r["yahoo_last"],
              "QT bars": r["qt_bars"], "Y bars": r["yahoo_bars"], "Gaps QT/Y": f'{len(r["missing_qt_vs_yahoo"])}/{len(r["missing_yahoo_vs_qt"])}',
              "QT RS": r["rs_scores"]["questrade"], "Y adj RS": r["rs_scores"]["yahoo_adjusted"],
              "QT-Y adj": r["rs_qt_minus_yahoo_adjusted"], "QT-Y raw": r["rs_qt_minus_yahoo_raw"],
              "Anchors": "yes" if r["rs_adjusted_anchors_match"] else "no", "Divs": event_count(r,"Dividends"),
              "Splits": event_count(r,"Stock Splits"), "Vol50 diff%": r["average_volume"]["50"]["diff_pct"]} for r in rows]
    print("\nProvider comparison (RS scores are raw scores, not full-universe percentiles):")
    print(pd.DataFrame(table).to_string(index=False, na_rep="-", float_format=lambda x: f"{x:.2f}"))
    print("\nSummary (RS discrepancies only on matching anchor dates, excluding SPY):")
    print(json.dumps(summary, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dashboard-dir", type=Path, default=DASHBOARD, help="Existing dashboard checkout with cloud-session.js")
    parser.add_argument("--symbols", nargs="+", default=SYMBOLS, help="Optional smaller pilot; SPY is always included (40 symbols max)")
    parser.add_argument("--session-date", type=dt.date.fromisoformat, help="Explicit completed regular session date (use for holiday overrides)")
    args = parser.parse_args()
    symbols = list(dict.fromkeys([BENCHMARK] + [s.upper() for s in args.symbols]))
    if len(symbols) > 40 or any(not s.isascii() or not s.isalpha() for s in symbols):
        parser.error("Pilot is limited to 40 unique alphabetical symbols including SPY")
    now = dt.datetime.now(dt.timezone.utc)
    candidate = session_candidate(now)
    target = args.session_date or candidate
    if target > candidate or target.weekday() >= 5:
        parser.error("Session date must be a completed weekday, after the normal regular-hours close")
    # Reproduce the nightly build's actual date window (GitHub Actions runs UTC).
    build_day = now.date()
    first = build_day - dt.timedelta(days=365 + 183)
    if target < first:
        parser.error("Session date is outside the production 18-month lookback")
    # Also request the target session explicitly if the production end bound
    # excludes it. This differentiates provider delay from a date-window issue.
    probe_end = max(build_day, target + dt.timedelta(days=1))
    print(f"18-month RS pilot: {len(symbols)} symbols including SPY", flush=True)
    print(f"Production window: {first} through exclusive end {build_day}; target session: {target} ET", flush=True)
    print("Target defaults to a completed weekday, not an exchange holiday calendar. Use --session-date if needed.", flush=True)
    formulas = load_ranking_functions()
    start = time.monotonic()
    cmd = ["node", str(Path(__file__).with_name("questrade_pilot_fetch.js")), str(args.dashboard_dir),
           first.isoformat(), target.isoformat(), *symbols]
    try:
        child = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, encoding="utf-8", timeout=600, check=True)
        qt = json.loads(child.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        print("Questrade pilot helper did not complete. Check the preceding setup message and your existing dashboard cloud session.", file=sys.stderr)
        return 1
    print(f"Questrade: {qt['requests']} market API HTTP attempts (excluding Cloudflare reads), {qt['seconds']:.1f}s", flush=True)
    if qt.get("fatal"):
        print(f"Stopped safely: {qt['fatal']}. No further upstream pilot requests launched.", file=sys.stderr)
        return 1
    if not qt["symbols"].get(BENCHMARK, {}).get("rows"):
        print("Questrade SPY history unavailable; cannot compare production RS scores.", file=sys.stderr)
        return 1
    print("Downloading Yahoo raw prices, adjusted prices and actions in one yfinance batch...", flush=True)
    yahoo_started = time.monotonic()
    try:
        raw = yf.download(symbols, start=first, end=probe_end, auto_adjust=False, actions=True,
                          group_by="column", progress=False, threads=True, ignore_tz=True)
        yahoo = parse_yahoo(raw, symbols, first.isoformat(), target.isoformat())
    except Exception as error:
        print(f"Yahoo batch failed ({type(error).__name__}); no production files changed.", file=sys.stderr)
        return 1
    yahoo_seconds = time.monotonic() - yahoo_started
    rows = [compare(s, qt["symbols"], yahoo, formulas, build_day.isoformat(), target.isoformat()) for s in symbols]
    totals = summarize(rows, target.isoformat())
    display(rows, totals)
    if not yahoo.get(BENCHMARK, {}).get("adjusted"):
        print("WARNING: Yahoo-adjusted SPY history unavailable: production-adjusted RS comparisons are incomplete.")
    if last_date(qt["symbols"][BENCHMARK]["rows"]) != target.isoformat() or last_date(yahoo.get(BENCHMARK, {}).get("raw", [])) != target.isoformat():
        print("WARNING: a benchmark did not reach the candidate session; check holiday, market close or provider delay.")
    report = {"target_session": target.isoformat(), "start_inclusive": first.isoformat(),
              "production_end_exclusive": build_day.isoformat(), "probe_end_exclusive": probe_end.isoformat(),
              "qt_requests": qt["requests"], "qt_seconds": round(qt["seconds"], 2), "qt_errors": qt["errors"],
              "yfinance_download_calls": 1, "yahoo_seconds": round(yahoo_seconds, 2),
              "total_seconds": round(time.monotonic() - start, 2), "summary": totals, "stocks": rows}
    report_path = ROOT / "tmp" / "questrade-pilot-report.json"
    report_path.parent.mkdir(exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    print(f"\nElapsed: {report['total_seconds']:.1f}s; Yahoo batch: {yahoo_seconds:.1f}s (one library call, underlying HTTP count unknown).")
    print(f"Report: {report_path}\nNo production data or configuration modified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
