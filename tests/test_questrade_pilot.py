import datetime as dt
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from scripts import questrade_pilot as pilot


def candles(days, base, step=0.1):
    return [{"date": day, "open": base+i*step, "high": base+i*step+1,
             "low": base+i*step-1, "close": base+i*step, "volume": 1000+i}
            for i, day in enumerate(days)]


class PilotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.formulas = pilot.load_ranking_functions()
        cls.days = [x.date().isoformat() for x in pd.bdate_range("2025-01-01", periods=260)]

    def test_production_exact_formula_and_anchor(self):
        stock = candles(self.days, 50)
        spy = candles(self.days, 100)
        expected = []
        for series in (stock, spy):
            expected.append(sum(weight * (series[-1]["close"] / series[-window]["close"] - 1)
                                for window, weight in zip(pilot.WINDOWS, [.4, .2, .2, .2])))
        raw = int(10000 * (1 + expected[0]) / (1 + expected[1])) / 100
        self.assertEqual(pilot.rs_score(stock, spy, self.formulas), raw)
        self.assertEqual(pilot.anchors(stock), [self.days[-n] for n in pilot.WINDOWS])
        self.assertIsNone(pilot.rs_score(stock[:119], spy[:119], self.formulas))

    def test_raw_vs_adjusted_and_exclusive_production_end(self):
        stock, spy = candles(self.days, 50), candles(self.days, 100)
        adjusted = [dict(row, close=row["close"] * .9) if i < 259 else row for i, row in enumerate(stock)]
        q = {"AAA": {"rows": stock}, "SPY": {"rows": spy}}
        y = {"AAA": {"raw": stock, "adjusted": adjusted}, "SPY": {"raw": spy, "adjusted": spy}}
        row = pilot.compare("AAA", q, y, self.formulas, self.days[-1], self.days[-1])
        self.assertTrue(row["rs_adjusted_anchors_match"])
        self.assertEqual(row["rs_qt_minus_yahoo_raw"], 0)
        self.assertNotEqual(row["rs_qt_minus_yahoo_adjusted"], 0)
        self.assertEqual(row["yahoo_production_last"], self.days[-2])
        for n in (10, 30, 50):
            self.assertEqual(row["average_volume"][str(n)]["diff_pct"], 0)

    def test_missing_session_and_common_cutoff(self):
        stock, spy = candles(self.days, 50), candles(self.days, 100)
        missing = self.days[-25]
        q_stock = [r for r in stock[:-1] if r["date"] != missing]
        q = {"AAA": {"rows": q_stock}, "SPY": {"rows": spy}}
        y = {"AAA": {"raw": stock, "adjusted": stock}, "SPY": {"raw": spy, "adjusted": spy}}
        row = pilot.compare("AAA", q, y, self.formulas, self.days[-1], self.days[-1])
        self.assertEqual(row["missing_qt_vs_yahoo"], [missing, self.days[-1]])
        self.assertEqual(row["comparison_day"], self.days[-2])
        self.assertFalse(row["rs_raw_anchors_match"])
        self.assertFalse(row["average_volume"]["30"]["anchors_match"])
        self.assertTrue(row["average_volume"]["10"]["anchors_match"])
        self.assertEqual(pilot.summarize([row], self.days[-1])["rs_vs_yahoo_raw"]["aligned_stock_comparisons"], 0)

    def test_short_listing_not_treated_as_pre_ipo_gap(self):
        stock, spy = candles(self.days[-130:], 50), candles(self.days, 100)
        q = {"AAA": {"rows": stock}, "SPY": {"rows": spy}}
        y = {"AAA": {"raw": stock, "adjusted": stock}, "SPY": {"raw": spy, "adjusted": spy}}
        row = pilot.compare("AAA", q, y, self.formulas, self.days[-1], self.days[-1])
        self.assertEqual(row["missing_both_vs_spy_sessions"], [])
        self.assertIsNotNone(row["rs_scores"]["questrade"])

    def test_yahoo_multiindex_parse(self):
        index = pd.to_datetime(self.days[:2])
        frame = pd.DataFrame({"Open": [10, 11], "High": [11, 12], "Low": [9, 10], "Close": [10, 11],
                              "Adj Close": [9, 11], "Volume": [100, 200], "Dividends": [0, 1],
                              "Stock Splits": [0, 2]}, index=index)
        data = pd.concat({"AAA": frame, "BBB": frame}, axis=1).swaplevel(axis=1)
        parsed = pilot.parse_yahoo(data, ["AAA", "BBB"], self.days[0], self.days[1])
        self.assertEqual(parsed["AAA"]["raw"][0]["close"], 10)
        self.assertEqual(parsed["AAA"]["adjusted"][0]["close"], 9)
        self.assertEqual(parsed["AAA"]["adjusted"][0]["open"], 9)
        self.assertEqual(parsed["BBB"]["events"]["Stock Splits"], [{"date": self.days[1], "value": 2}])
        no_adj = pilot.parse_yahoo(frame.drop(columns="Adj Close"), ["AAA"], self.days[0], self.days[1])
        self.assertEqual(no_adj["AAA"]["adjusted"], [])

    def test_last_completed_weekday(self):
        self.assertEqual(pilot.session_candidate(dt.datetime(2026, 12, 18, 0, tzinfo=dt.timezone.utc)), dt.date(2026, 12, 17))
        self.assertEqual(pilot.session_candidate(dt.datetime(2026, 12, 21, 14, tzinfo=dt.timezone.utc)), dt.date(2026, 12, 18))

    def test_offline_end_to_end_writes_only_report(self):
        target = pilot.session_candidate(dt.datetime.now(dt.timezone.utc))
        day_strings = [x.date().isoformat() for x in pd.bdate_range(end=target, periods=260)]
        stock, benchmark = candles(day_strings, 50), candles(day_strings, 100)
        qt_result = {"requests": 3, "seconds": 3.0, "fatal": None, "errors": {},
                     "symbols": {"AAA": {"rows": stock}, "SPY": {"rows": benchmark}}}
        frames = {}
        for symbol, rows in (("AAA", stock), ("SPY", benchmark)):
            frame = pd.DataFrame(rows).set_index("date").rename(columns=str.title)
            frame.index = pd.to_datetime(frame.index)
            frame["Adj Close"] = frame["Close"]
            frame["Dividends"] = 0.0
            frame["Stock Splits"] = 0.0
            frames[symbol] = frame
        data = pd.concat(frames, axis=1).swaplevel(axis=1)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(pilot, "ROOT", Path(directory)), patch.object(pilot.sys, "argv", ["pilot", "--symbols", "AAA"]), \
                 patch.object(pilot.subprocess, "run", return_value=type("Child", (), {"stdout": json.dumps(qt_result)})()), \
                 patch.object(pilot.yf, "download", return_value=data) as download, redirect_stdout(io.StringIO()):
                self.assertEqual(pilot.main(), 0)
            self.assertEqual(download.call_count, 1)
            report = json.loads((Path(directory) / "tmp" / "questrade-pilot-report.json").read_text())
            self.assertEqual(report["qt_requests"], 3)
            self.assertEqual(report["summary"]["qt_latest_target"], 2)
            self.assertEqual(report["summary"]["rs_vs_yahoo_adjusted"]["max_absolute_difference"], 0)
            self.assertEqual([p.name for p in Path(directory).iterdir()], ["tmp"])


if __name__ == "__main__":
    unittest.main()
