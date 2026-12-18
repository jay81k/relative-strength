import datetime as dt
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from scripts import questrade_volume_probe as probe


def rows(dates, volumes):
    return [{"date": d, "volume": v, "close": 100.0, "open": 100.0,
             "high": 101.0, "low": 99.0} for d, v in zip(dates, volumes)]


class VolumeProbeTests(unittest.TestCase):
    def setUp(self):
        self.days = [d.date().isoformat() for d in pd.bdate_range("2026-08-01", periods=50)]

    def test_recent_and_control_discrepancies(self):
        qt = {s: {"rows": rows(self.days, [100] * 35 + [50] * 15)} for s in probe.SYMBOLS}
        yahoo = {s: {"raw": rows(self.days, [100] * 50)} for s in probe.SYMBOLS}
        dates, daily = probe.build_daily(qt, yahoo, self.days[-1])
        report = probe.volume_summary(dates, daily)
        self.assertEqual(len(dates), 50)
        self.assertEqual(report["last_15"]["SPY"]["diff_pct"], -50)
        self.assertEqual(report["prior_control"]["SPY"]["diff_pct"], 0)
        self.assertEqual(report["last_50"]["SPY"]["diff_pct"], -15)

    def test_missing_candle_not_zero_volume_or_shifted(self):
        qt = {s: {"rows": rows(self.days, [100] * 50)} for s in probe.SYMBOLS}
        yahoo = {s: {"raw": rows(self.days, [100] * 50)} for s in probe.SYMBOLS}
        qt["NVDA"]["rows"].pop(-1)
        qt["AAPL"]["rows"][-1]["volume"] = 0
        dates, daily = probe.build_daily(qt, yahoo, self.days[-1])
        report = probe.volume_summary(dates, daily)
        self.assertEqual(report["last_10"]["NVDA"]["paired"], 9)
        self.assertEqual(report["last_10"]["NVDA"]["diff_pct"], 0)
        self.assertEqual(report["last_10"]["NVDA"]["missing_qt"], [self.days[-1]])
        self.assertEqual(report["last_10"]["AAPL"]["paired"], 10)
        self.assertEqual(report["last_10"]["AAPL"]["diff_pct"], -10)

    def test_revision_detection_tracks_same_date_and_symbol(self):
        old = {"run_utc": "earlier", "daily": [{"symbol": "SPY", "date": self.days[-1],
                                                 "qt_volume": 50, "yahoo_volume": 100}]}
        current = [{"symbol": "SPY", "date": self.days[-1], "qt_volume": 100, "yahoo_volume": 100},
                   {"symbol": "SPY", "date": "2026-01-01", "qt_volume": 10, "yahoo_volume": 10}]
        result = probe.compare_previous(old, current)
        self.assertEqual(result["overlapping_symbol_sessions"], 1)
        self.assertEqual(result["questrade"][0]["diff_pct"], 100)
        self.assertEqual(result["yahoo"], [])
        self.assertIsNone(probe.compare_previous(None, current))

    def test_mock_end_to_end_writes_report_and_detects_revision(self):
        target = probe.pilot.session_candidate(dt.datetime.now(dt.timezone.utc))
        dates = [d.date().isoformat() for d in pd.bdate_range(end=target, periods=50)]
        qt = {"symbols": {s: {"rows": rows(dates, [100] * 50)} for s in probe.SYMBOLS},
              "requests": 6, "seconds": 6, "fatal": None, "errors": {}}
        frames = {}
        for symbol in probe.SYMBOLS:
            frame = pd.DataFrame(rows(dates, [100] * 50)).set_index("date").rename(columns=str.title)
            frame.index = pd.to_datetime(frame.index)
            frame["Adj Close"] = frame["Close"]
            frames[symbol] = frame
        data = pd.concat(frames, axis=1).swaplevel(axis=1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "questrade-volume-report.json"
            with patch.object(probe, "REPORT", path), patch.object(probe.sys, "argv", ["probe"]), \
                 patch.object(probe.pilot.yf, "download", return_value=data), redirect_stdout(io.StringIO()):
                with patch.object(probe.subprocess, "run", return_value=type("Child", (), {"stdout": json.dumps(qt)})()):
                    self.assertEqual(probe.main(), 0)
                first = json.loads(path.read_text())
                self.assertEqual(len(first["daily"]), 250)
                self.assertIsNone(first["revisions"])
                qt["symbols"]["SPY"]["rows"][-1]["volume"] = 75
                with patch.object(probe.subprocess, "run", return_value=type("Child", (), {"stdout": json.dumps(qt)})()):
                    self.assertEqual(probe.main(), 0)
            second = json.loads(path.read_text())
            self.assertEqual(len(second["revisions"]["questrade"]), 1)
            self.assertEqual(second["revisions"]["questrade"][0]["diff_pct"], -25)
            self.assertEqual(second["revisions"]["yahoo"], [])


if __name__ == "__main__":
    unittest.main()
