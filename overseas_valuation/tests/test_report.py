import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from openpyxl import load_workbook

from overseas_valuation.data import KST, Forecast, ReportData, sessions
from overseas_valuation.kis import daily_report_data
from overseas_valuation.report import MAIN, build
from overseas_valuation.run import manifest, prior_workday, report_cutoff, run

DAY = date(2026,12,2)
DAY_BEFORE = date(2026,12,1)


class OverseasReportTest(unittest.TestCase):
    def test_weekend_skipped_for_preceding_snapshot(self):
        self.assertEqual(prior_workday(date(2026,12,7)), date(2026,12,4))

    def test_local_close_and_holiday(self):
        try:
            import exchange_calendars
        except ImportError:
            self.skipTest("requires the exchange calendar dependencies")
        self.assertEqual(sessions("JPN",report_cutoff(DAY))[0],DAY)
        self.assertEqual(sessions("HKG",report_cutoff(DAY))[0],DAY_BEFORE)
        self.assertEqual(sessions("USA",report_cutoff(date(2026,11,27)))[0],date(2026,11,25))

    def test_no_substitution_for_missing_close(self):
        stock = next(stock for stock in manifest()[0] if stock.symbol == "NVDA")
        client = Mock()
        client.kis.return_value = {"output2": [{"xymd": "20261201", "clos": "50", "tvol": "100"}]}
        result = daily_report_data(client, stock, (DAY, DAY_BEFORE))
        self.assertIsNone(result.close)
        self.assertIsNone(result.volume)
        self.assertEqual(result.previous, 50.0)

    def test_scheduled_with_unchanged_sessions_skips_data_collection(self):
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {
            "OUTPUT_DIR": work, "GITHUB_EVENT_NAME": "schedule", "REPORT_DATE": DAY.isoformat()
        }, clear=True), patch("overseas_valuation.run.datetime") as clock, patch(
                "overseas_valuation.run.sessions", return_value=(DAY, DAY_BEFORE)), patch(
                "overseas_valuation.run.collect_prices") as prices, patch("overseas_valuation.run.Telegram") as telegram:
            clock.now.return_value = datetime(2026, 12, 2, 17, tzinfo=KST)
            clock.combine.side_effect = datetime.combine
            run()
            self.assertIn("no_new_market_session", (Path(work) / "run.json").read_text(encoding="utf-8"))
            prices.assert_not_called()
            telegram.assert_not_called()

    def test_delivery_success_is_recorded_after_telegram_acceptance(self):
        stock = next(stock for stock in manifest()[0] if stock.symbol=="NVDA")
        item = ReportData(DAY, DAY_BEFORE, close=12, previous=10, volume=100)
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ,{
            "OUTPUT_DIR": work, "REPORT_DATE": DAY.isoformat(), "DRY_RUN": "false"
        },clear=True), patch("overseas_valuation.run.datetime") as clock, patch("overseas_valuation.run.manifest",
            return_value=([stock],[["NVIDIA","NVDA","포함","fixture","test",2,"",""]])), patch("overseas_valuation.run.sessions",
            return_value=(DAY,DAY_BEFORE)), patch("overseas_valuation.run.collect_prices", return_value=({"NVDA": item}, {})), patch("overseas_valuation.run.Ledger") as ledger, patch("overseas_valuation.run.Telegram") as telegram:
            clock.now.return_value=datetime(2026,12,2,17,0,tzinfo=KST)
            clock.combine.side_effect=datetime.combine
            ledger.return_value.read.return_value=(None,None)
            ledger.return_value.claim.return_value={"status":"sending"}
            def send(file,caption):
                self.assertTrue(file.is_file())
                self.assertTrue(caption.startswith("[테스트] [FY27 전망 미확인]"))
                ledger.return_value.complete.assert_not_called()
                return 123
            telegram.return_value.send_document.side_effect=send
            run()
            telegram.assert_called_once_with(private=True)
            ledger.return_value.complete.assert_called_once_with("overseas_20261202_test",{"status":"sending"},123)
            self.assertIn('"status": "sent"',(Path(work)/"run.json").read_text(encoding="utf-8"))

    def test_whole_universe_and_approved_format(self):
        stocks, mapping = manifest()
        normalized = {}
        for index, stock in enumerate(stocks,1):
            forecasts = {
                year:Forecast(date(year,12,31),stock.currency,index+year-2026,1e8,2e7,3e7)
                for year in (2026,2027,2028)
            }
            normalized[stock.symbol] = ReportData(DAY,DAY_BEFORE,200.,100.,20,2e10,10.,DAY_BEFORE,stock.currency,"fixture",forecasts)
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)/"report.xlsx"
            build(path,stocks,mapping,normalized,report_cutoff(DAY))
            wb = load_workbook(path,data_only=True)
            sheet = wb[MAIN]
            self.assertEqual((sheet.max_row,sheet.max_column),(402,41))
            self.assertEqual(sheet.freeze_panes,"D9")
            self.assertEqual(sheet["C8"].value,"주요 사업·고객군·성장 전망")
            self.assertEqual(sheet["L9"].value,200)
            self.assertEqual(sheet["L9"].number_format,"#,##0.00")
            self.assertEqual(sheet["C9"].font.sz,9)
            self.assertTrue(sheet["C9"].alignment.wrap_text)
            self.assertGreater(sheet.column_dimensions["C"].width,sheet.column_dimensions["D"].width)
            self.assertEqual(sheet["R9"].fill.fgColor.rgb[-6:],"FFF2CC")
            self.assertEqual(sheet["S9"].fill.fgColor.rgb[-6:],"FFF2CC")
            ranked = [r for r in sheet.iter_rows(min_row=9,values_only=True) if isinstance(r[0],int)]
            self.assertEqual([r[0] for r in ranked],list(range(1,len(ranked)+1)))
            self.assertEqual([r[17] for r in ranked],sorted(r[17] for r in ranked))
            self.assertEqual(sheet["AM9"].value,20)


if __name__ == "__main__":
    unittest.main()
