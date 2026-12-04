import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

from overseas_valuation.consensus import parse_feed
from overseas_valuation.data import KST, DataError, ReportData
from overseas_valuation.report import AUDIT, EARNINGS, MAIN, UNAVAILABLE
from overseas_valuation.run import manifest, run


class AuthorizedConsensusTest(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 12, 3)
        self.now = datetime(2026, 12, 3, 17, tzinfo=KST)
        self.source = "https://example.com/earnings/nvda"
        self.row = {"symbol":"NVDA", "fiscal_period":"2027-01", "currency":"USD",
                    "kind":"consensus", "source":self.source, "net":150e6,
                    "net_previous":100e6, "net_yoy":0.4, "operating":200e6,
                    "operating_metric":"EBIT", "eps":10}
        self.payload = {"version":1, "checked_at":"2026-12-03T16:30:00+09:00", "rows":[self.row]}

    def test_feed_rejects_stale_unknown_and_duplicate_rows(self):
        cases = [
            ({"checked_at":"2026-12-02T16:30:00+09:00"}, "보고일"),
            ({"rows":[{**self.row, "symbol":"INVALID"}]}, "종목코드"),
            ({"rows":[self.row, {**self.row,"fiscal_period":"2027-12"}]}, "중복"),
            ({"rows":[{**self.row, "source":self.source+"?key=fixture"}]}, "출처"),
        ]
        for changes, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(DataError, reason):
                parse_feed({**self.payload, **changes}, self.day, {"NVDA"}, now=self.now)

    def test_dry_run_uses_authorized_earnings_and_gates_por(self):
        self.payload["rows"].append({**self.row, "fiscal_period":"2026-01", "kind":"actual",
                                    "net":100e6, "operating":105e6})
        records = parse_feed(self.payload, self.day, {"NVDA"}, now=self.now)
        stock = next(stock for stock in manifest()[0] if stock.symbol == "NVDA")
        previous_day = date(2026, 12, 2)
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ,{
                "OUTPUT_DIR":work, "REPORT_DATE":self.day.isoformat(), "DRY_RUN":"true",
                "OVERSEAS_CONSENSUS_URL":"https://example.com/feed"}, clear=True), \
                patch("overseas_valuation.run.datetime") as clock, \
                patch("overseas_valuation.run.manifest", return_value=(
                    [stock], [["NVIDIA","NVDA","포함","fixture","test",2,"",""]])), \
                patch("overseas_valuation.run.sessions", return_value=(self.day, previous_day)), \
                patch("overseas_valuation.run.read_feed", return_value=records) as feed, \
                patch("overseas_valuation.run.collect_prices", return_value=(
                    {"NVDA": ReportData(self.day, previous_day, close=100, cap=1e10)}, {})) as prices, \
                patch("overseas_valuation.run.Telegram") as telegram:
            clock.now.return_value = self.now
            clock.combine.side_effect = datetime.combine
            run()
            feed.assert_called_once_with("https://example.com/feed", None, self.day, {"NVDA"}, now=self.now)
            self.assertEqual(prices.call_args.args[0], [stock])
            telegram.assert_not_called()
            wb = load_workbook(Path(work)/"overseas_valuation_20261203.xlsx", data_only=True)
            self.assertEqual(wb[MAIN]["T9"].value,100)
            self.assertEqual(wb[MAIN]["AF9"].value,UNAVAILABLE)
            self.assertEqual(wb[MAIN]["AA9"].value,"검토 필요")
            self.assertEqual(wb[MAIN]["AJ9"].value,UNAVAILABLE)
            self.assertEqual(wb[EARNINGS]["N8"].value,self.source)
            self.assertEqual(wb[AUDIT]["G8"].value,10)
            self.assertEqual(wb[AUDIT]["I8"].value,"검토 필요")
            wb.close()


if __name__ == "__main__":
    unittest.main()
