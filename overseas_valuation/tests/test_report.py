import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook

from overseas_valuation.data import CAP, ESTIMATES, KST, PRICE, RATIOS, Fmp, Forecast, ReportData, sessions
from overseas_valuation.report import MAIN, UNAVAILABLE, build, eps_per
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
        stocks, _ = manifest()
        stock = stocks[0]
        client = Fmp("fixture", interval=0)
        def records(path, symbol, **parameters):
            if path == PRICE:
                return [{"symbol":symbol,"date":DAY_BEFORE.isoformat(),"close":50.0,"volume":100}]
            return []
        with patch("overseas_valuation.data.sessions",return_value=(DAY, DAY_BEFORE)), patch.object(client,"get",side_effect=records) as calls:
            result = client.fetch(stock,report_cutoff(DAY))
        self.assertIsNone(result.close)
        self.assertIsNone(result.volume)
        self.assertEqual(result.previous,50.0)
        self.assertEqual([call.args[0] for call in calls.call_args_list],[PRICE,RATIOS])

    def test_price_cap_and_forecast_selection(self):
        stock = next(s for s in manifest()[0] if s.symbol=="NVDA")
        client = Fmp("fixture",interval=0)
        records = {
            PRICE:[{"date":"2026-12-01","close":80,"volume":99},{"date":"2026-12-02","close":84,"volume":145},
                   {"date":"2026-12-03","close":999,"volume":500}],
            CAP:[{"date":"2026-12-01","marketCap":200e8},{"date":"2026-12-02","marketCap":250e8}],
            RATIOS:[{"date":"2026-10-31","bookValuePerShare":7,"reportedCurrency":"USD"}],
            ESTIMATES:[{"date":"2027-01-31","epsAvg":4,"netIncomeAvg":20e8,"ebitAvg":21e8,"numAnalystsEps":5},
                       {"date":"2028-01-31","epsAvg":1,"numAnalystsEps":0}],
        }
        with patch("overseas_valuation.data.sessions",return_value=(DAY,DAY_BEFORE)), patch.object(client,"get",side_effect=lambda path,*_,**__:records[path]):
            result = client.fetch(stock,report_cutoff(DAY))
        self.assertEqual((result.close,result.previous,result.volume,result.cap,result.bps),(84,80,145,250e8,7))
        self.assertEqual(eps_per(stock,result,2027),21)
        self.assertEqual(eps_per(stock,result,2028),UNAVAILABLE)

    def test_scheduled_without_data_key_preserves_status_without_delivery(self):
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ,{
            "OUTPUT_DIR":work,"GITHUB_EVENT_NAME":"schedule","REPORT_DATE":DAY.isoformat(),"FMP_API_KEY":""
        },clear=True), patch("overseas_valuation.run.datetime") as clock, patch("overseas_valuation.run.Ledger") as ledger, patch("overseas_valuation.run.Telegram") as telegram:
            clock.now.return_value=datetime(2026,12,2,17,0,tzinfo=KST)
            clock.combine.side_effect=datetime.combine
            ledger.return_value.read.return_value=(None,None)
            run()
            self.assertIn("awaiting_data_connection",(Path(work)/"run.json").read_text(encoding="utf-8"))
            telegram.assert_not_called()

    def test_delivery_success_is_recorded_after_telegram_acceptance(self):
        stock = next(stock for stock in manifest()[0] if stock.symbol=="NVDA")
        forecast = Forecast(date(2027,1,31),"USD",4,1e9,2e8,3e8)
        item = ReportData(DAY,DAY_BEFORE,12,10,100,1e10,4,DAY_BEFORE,"USD","fixture",{2027:forecast})
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ,{
            "OUTPUT_DIR":work,"REPORT_DATE":DAY.isoformat(),"DRY_RUN":"false","FMP_API_KEY":"fixture"
        },clear=True), patch("overseas_valuation.run.datetime") as clock, patch("overseas_valuation.run.manifest",
            return_value=([stock],[["NVIDIA","NVDA","포함","fixture","test",2,"",""]])), patch("overseas_valuation.run.sessions",
            return_value=(DAY,DAY_BEFORE)), patch("overseas_valuation.run.Fmp") as fmp, patch("overseas_valuation.run.Ledger") as ledger, patch("overseas_valuation.run.Telegram") as telegram:
            clock.now.return_value=datetime(2026,12,2,17,0,tzinfo=KST)
            clock.combine.side_effect=datetime.combine
            fmp.return_value.fetch.return_value=item
            ledger.return_value.read.return_value=(None,None)
            ledger.return_value.claim.return_value={"status":"sending"}
            def send(file,caption):
                self.assertTrue(file.is_file())
                self.assertTrue(caption.startswith("[테스트]"))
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
