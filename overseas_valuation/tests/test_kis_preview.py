import json
import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from openpyxl import load_workbook

from overseas_valuation.data import KST, DataError
from overseas_valuation.kis import (
    DAILY_PATH, DAILY_TR, SAMPLE, KisPreviewSession, apply_snapshot, daily_report_data, select_stocks,
)
from overseas_valuation.kis_preview import run
from overseas_valuation.data import ReportData
from overseas_valuation.report import MAIN, PRICES
from overseas_valuation.run import manifest


class KisPreviewTests(unittest.TestCase):
    def setUp(self):
        self.stocks, _ = manifest()

    def test_scope_filters_before_creating_market_requests(self):
        full = select_stocks(self.stocks, "us_japan")
        self.assertEqual({stock.nation for stock in full}, {"USA", "JPN"})
        symbols = {stock.symbol for stock in full}
        self.assertEqual(len(full), 304)
        self.assertNotIn("BRKRP", symbols)
        self.assertTrue({"ANT", "CBRS", "SPCX"}.issubset(symbols))
        self.assertEqual({stock.symbol for stock in select_stocks(full, "sample")}, SAMPLE)
        with self.assertRaises(DataError):
            select_stocks(self.stocks, "off")

    def test_japan_query_uses_local_symbol_date_and_non_adjusted_bars(self):
        kis = Mock()
        kis.kis.return_value = {"output2": [
            {"xymd": "20261207", "clos": "999", "tvol": "100"},
            {"xymd": "20261204", "clos": "1100", "tvol": "0"},
            {"xymd": "20261203", "clos": "1000", "tvol": "90"},
        ]}
        stock = next(stock for stock in self.stocks if stock.symbol == "8035.T")
        days = (date(2026, 12, 4), date(2026, 12, 3))
        result = daily_report_data(kis, stock, days)
        kis.kis.assert_called_once_with(DAILY_PATH, DAILY_TR, {
            "AUTH": "", "EXCD": "TSE", "SYMB": "8035", "GUBN": "0", "BYMD": "20261204", "MODP": "0",
        })
        self.assertEqual((result.close, result.previous, result.volume), (1100, 1000, 0))
        self.assertFalse(result.forecasts)

        kis.kis.return_value["output2"].append({"xymd": "20261204", "clos": "1100", "tvol": "0"})
        duplicate = daily_report_data(kis, stock, days)
        self.assertIsNone(duplicate.close)
        self.assertIsNone(duplicate.volume)
        self.assertEqual(duplicate.previous, 1000)

    def test_preview_session_rejects_non_kis_traffic(self):
        with KisPreviewSession() as http:
            with self.assertRaises(DataError):
                http.get("https://financialmodelingprep.com/stable/analyst-estimates")
            self.assertFalse(http.calls)

    def test_reference_ratios_rebase_to_verified_close_and_require_same_currency(self):
        stock = next(stock for stock in self.stocks if stock.symbol == "AAPL")
        kis = Mock()
        snapshot = {"last": "95", "curr": "USD", "perx": "19", "pbrx": "4",
                    "epsx": "5", "bpsx": "-1", "shar": "30000"}
        kis.kis.return_value = {"output": snapshot}
        item = ReportData(date(2026, 12, 3), date(2026, 12, 2), close=100)
        self.assertEqual(apply_snapshot(kis, stock, item), (20, None))
        self.assertEqual(item.cap, 3000000)
        item.close = 95
        self.assertEqual(apply_snapshot(kis, stock, item), (19, None))
        snapshot["curr"] = "JPY"
        self.assertEqual(apply_snapshot(kis, stock, item), (None, None))

    def test_sample_builds_verified_price_workbook_with_fmp_secret_set(self):
        def response(path, _tr, params):
            if path == DAILY_PATH:
                return {"output2": [{"xymd": params["BYMD"], "clos": "100", "tvol": "700"}]}
            currency = "JPY" if params["EXCD"] == "TSE" else "USD"
            return {"output": {"last": "95", "curr": currency, "epsx": "5", "bpsx": "4"}}

        with tempfile.TemporaryDirectory() as temporary:
            with patch.dict(os.environ, {"OUTPUT_DIR": temporary, "REPORT_OUTPUT_DIR": temporary,
                                         "REPORT_DATE": "2026-12-04", "KIS_PREVIEW_SCOPE": "sample",
                                         "DRY_RUN": "false", "FMP_API_KEY": "unused-test-value"}):
                with patch("overseas_valuation.kis.MarketData") as kis, patch(
                        "overseas_valuation.kis.sleep"), patch(
                        "overseas_valuation.kis_preview.datetime") as clock:
                    clock.now.return_value = datetime(2026, 12, 4, 21, 0, tzinfo=KST)
                    kis.return_value.kis.side_effect = response
                    run()
                    self.assertEqual(kis.return_value.kis.call_count, len(SAMPLE) * 2)
            output = Path(temporary)
            state = json.loads((output / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "test_workbook_verified")
            self.assertEqual(state["confirmed_by_market"], {"USA": 3, "JPN": 3})
            self.assertEqual((state["basic_per"], state["basic_pbr"]), (6, 6))
            self.assertEqual(state["fmp_requests"], 0)
            self.assertFalse(state["telegram_sent"])
            book = load_workbook(output / "overseas_kis_test_20261204.xlsx", data_only=True)
            try:
                self.assertEqual(book[MAIN]["H9"].value, 100)
                self.assertEqual(book[MAIN]["I9"].value, "미확인")
                self.assertEqual(book[MAIN]["O9"].value, "미확인")
                self.assertIn("KIS", book[PRICES]["O7"].value)
                self.assertEqual(book[PRICES]["P7"].value, "미확인")
                self.assertEqual(book[PRICES]["V7"].value, 20)
                self.assertEqual(book[PRICES]["W7"].value, 25)
            finally:
                book.close()
