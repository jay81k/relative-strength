"""Compare recent Questrade/Yahoo daily volume without touching production data."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

import pandas as pd

if __package__:
    from . import questrade_pilot as pilot
else:
    import questrade_pilot as pilot

SYMBOLS = ["SPY", "NVDA", "AAPL", "COST", "TGT"]
REPORT = pilot.ROOT / "tmp" / "questrade-volume-report.json"


def build_daily(qt: dict, yahoo: dict, target: str) -> tuple[list[str], list[dict]]:
    """Use the union of SPY's reported sessions, not positional candle offsets."""
    q_spy = qt.get("SPY", {}).get("rows", [])
    y_spy = yahoo.get("SPY", {}).get("raw", [])
    sessions = sorted(d for d in pilot.dates(q_spy) | pilot.dates(y_spy) if d <= target)[-50:]
    daily = []
    for symbol in SYMBOLS:
        q = {row["date"]: row for row in qt.get(symbol, {}).get("rows", [])}
        y = {row["date"]: row for row in yahoo.get(symbol, {}).get("raw", [])}
        for date in sessions:
            qv = q.get(date, {}).get("volume")
            yv = y.get(date, {}).get("volume")
            qv = pilot.finite_volume(qv)
            yv = pilot.finite_volume(yv)
            daily.append({"date": date, "symbol": symbol,
                          "qt_volume": int(qv) if qv is not None else None,
                          "yahoo_volume": int(yv) if yv is not None else None,
                          "diff_pct": pilot.pct_diff(qv, yv),
                          "share_diff": int(qv - yv) if qv is not None and yv is not None else None,
                          "qt_close": q.get(date, {}).get("close"),
                          "yahoo_close": y.get(date, {}).get("close")})
    return sessions, daily


def volume_summary(sessions: list[str], daily: list[dict]) -> dict:
    windows = {"last_10": sessions[-10:], "last_15": sessions[-15:],
               "last_30": sessions[-30:], "last_50": sessions[-50:], "prior_control": sessions[:-15]}
    result = {}
    for label, dates in windows.items():
        selected = set(dates)
        result[label] = {}
        for symbol in SYMBOLS:
            rows = [r for r in daily if r["date"] in selected and r["symbol"] == symbol]
            pairs = [r for r in rows if r["qt_volume"] is not None and r["yahoo_volume"] is not None]
            qt_total = sum(r["qt_volume"] for r in pairs)
            y_total = sum(r["yahoo_volume"] for r in pairs)
            result[label][symbol] = {"sessions": len(dates), "paired": len(pairs),
                "qt_average": round(qt_total / len(pairs)) if pairs else None,
                "yahoo_average": round(y_total / len(pairs)) if pairs else None,
                "diff_pct": pilot.pct_diff(qt_total, y_total),
                "missing_qt": [r["date"] for r in rows if r["qt_volume"] is None],
                "missing_yahoo": [r["date"] for r in rows if r["yahoo_volume"] is None]}
    return result


def compare_previous(previous: dict | None, daily: list[dict]) -> dict | None:
    if previous is None:
        return None
    old = {(r["date"], r["symbol"]): r for r in previous.get("daily", [])}
    changes = {"questrade": [], "yahoo": []}
    overlap = 0
    for r in daily:
        before = old.get((r["date"], r["symbol"]))
        if before is None:
            continue
        overlap += 1
        for key, provider in (("qt_volume", "questrade"), ("yahoo_volume", "yahoo")):
            a, b = before.get(key), r[key]
            if a != b:
                changes[provider].append({"date": r["date"], "symbol": r["symbol"],
                                          "previous": a, "current": b, "diff_pct": pilot.pct_diff(b, a)})
    return {"previous_run_utc": previous.get("run_utc"), "overlapping_symbol_sessions": overlap, **changes}


def display(sessions: list[str], daily: list[dict], summary: dict, revisions: dict | None) -> None:
    last = set(sessions[-15:])
    by_date = {}
    for r in daily:
        if r["date"] in last:
            by_date.setdefault(r["date"], {})[r["symbol"]] = r
    print("\nRecent daily volume: Questrade / Yahoo (millions of shares)")
    lines = []
    for date in sorted(by_date):
        row = {"Session ET": date}
        for symbol in SYMBOLS:
            data = by_date[date][symbol]
            q, y = data["qt_volume"], data["yahoo_volume"]
            q_label = f"{q / 1e6:.2f}" if q is not None else "-"
            y_label = f"{y / 1e6:.2f}" if y is not None else "-"
            row[symbol] = f"{q_label}/{y_label}"
        lines.append(row)
    print(pd.DataFrame(lines).to_string(index=False))
    print("\nDaily volume difference (Questrade / Yahoo - 1), %")
    lines = []
    for date in sorted(by_date):
        differences = {s: by_date[date][s]["diff_pct"] for s in SYMBOLS}
        valid = [v for v in differences.values() if v is not None]
        lines.append({"Session ET": date, **differences, "Median": statistics.median(valid) if valid else None,
                      "Paired": len(valid)})
    print(pd.DataFrame(lines).to_string(index=False, na_rep="-", float_format=lambda x: f"{x:+.2f}"))
    print("\nMatched-session average volume differences, % (missing days excluded from both providers)")
    table = []
    for symbol in SYMBOLS:
        table.append({"Ticker": symbol, **{label: values[symbol]["diff_pct"] for label, values in summary.items()},
                      "50d pairs": summary["last_50"][symbol]["paired"],
                      "control pairs": summary["prior_control"][symbol]["paired"]})
    print(pd.DataFrame(table).to_string(index=False, na_rep="-", float_format=lambda x: f"{x:+.2f}"))
    if revisions is None:
        print("\nFirst run: retained the daily volumes for checking revisions on a subsequent run.")
    else:
        print(f"\nRevisions since {revisions['previous_run_utc']} (overlapping sessions: {revisions['overlapping_symbol_sessions']})")
        for provider in ("questrade", "yahoo"):
            changed = revisions[provider]
            print(f"  {provider}: {len(changed)} changed symbol/session values")
            for row in changed[-10:]:
                print(f"    {row['date']} {row['symbol']}: {row['previous']} -> {row['current']}")
    print("\nA volume difference alone does not establish which feed is correct.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dashboard-dir", type=Path, default=pilot.DASHBOARD)
    parser.add_argument("--session-date", type=dt.date.fromisoformat,
                        help="Override last completed weekday for holidays or to compare the same cutoff later")
    args = parser.parse_args()
    now = dt.datetime.now(dt.timezone.utc)
    candidate = pilot.session_candidate(now)
    target = args.session_date or candidate
    if target > candidate or target.weekday() >= 5:
        parser.error("Target must be a completed weekday after the normal regular-hours close")
    first = target - dt.timedelta(days=90)
    end = target + dt.timedelta(days=1)
    started = time.monotonic()
    print(f"Daily volume probe: {', '.join(SYMBOLS)}; target {target} ET", flush=True)
    print("Last 15 sessions displayed; up to 35 older sessions retained as a control.", flush=True)
    cmd = ["node", str(Path(__file__).with_name("questrade_pilot_fetch.js")), str(args.dashboard_dir),
           first.isoformat(), target.isoformat(), *SYMBOLS]
    try:
        child = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, encoding="utf-8", timeout=180, check=True)
        qt = json.loads(child.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        print("Questrade helper did not complete; check the preceding error.", file=sys.stderr)
        return 1
    print(f"Questrade: {qt['requests']} market requests, {qt['seconds']:.1f}s", flush=True)
    if qt.get("fatal"):
        print(f"Stopped safely: {qt['fatal']}", file=sys.stderr)
        return 1
    print("Downloading matching Yahoo daily history...", flush=True)
    try:
        raw = pilot.yf.download(SYMBOLS, start=first, end=end, auto_adjust=False, actions=False,
                                group_by="column", progress=False, threads=True, ignore_tz=True)
        yahoo = pilot.parse_yahoo(raw, SYMBOLS, first.isoformat(), target.isoformat())
    except Exception as error:
        print(f"Yahoo batch failed ({type(error).__name__})", file=sys.stderr)
        return 1
    session_dates, daily = build_daily(qt["symbols"], yahoo, target.isoformat())
    if not session_dates or not qt["symbols"].get("SPY", {}).get("rows") or not yahoo.get("SPY", {}).get("raw"):
        print("SPY session reference unavailable from one or both feeds. Cannot compare safely.", file=sys.stderr)
        return 1
    if session_dates[-1] != target.isoformat():
        print(f"WARNING: latest benchmark session is {session_dates[-1]}, not target; check holidays or feed delay.")
    if len(session_dates) < 50:
        print(f"WARNING: only {len(session_dates)} reference sessions available.")
    summary = volume_summary(session_dates, daily)
    previous = None
    if REPORT.exists():
        try:
            previous = json.loads(REPORT.read_text(encoding="utf-8"))
            if not isinstance(previous, dict) or not isinstance(previous.get("daily"), list):
                previous = None
        except (OSError, ValueError):
            print("Warning: previous volume report could not be read; revision comparison unavailable.")
    revisions = compare_previous(previous, daily)
    display(session_dates, daily, summary, revisions)
    report = {"run_utc": now.isoformat(), "target_session": target.isoformat(), "sessions": session_dates,
              "qt_requests": qt["requests"], "qt_errors": qt["errors"], "yfinance_download_calls": 1,
              "elapsed_seconds": round(time.monotonic() - started, 2), "daily": daily,
              "summary": summary, "revisions": revisions}
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    print(f"\nReport: {REPORT}\nNo production data or configuration modified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
