import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from openpyxl import load_workbook

from overseas_valuation.data import KST, Forecast, ReportData, sessions
from overseas_valuation.kis import daily_report_data
from overseas_valuation.report import MAIN, PRICES, UNAVAILABLE, build
from overseas_valuation.run import manifest, prior_workday, report_cutoff, run, scheduled_report_day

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
        stock = next(stock for stock in manifest()[0] if stock.symbol == "NVDA")
        item = ReportData(DAY, DAY_BEFORE, close=12, previous=10, volume=100, cap=1e10)
        forecasts = {
            "NVDA": {
                2027: Forecast(
                    date(2027, 1, 31),
                    "USD",
                    2.0,
                    1e9,
                    2e8,
                    3e8,
                    origin="https://example.com/nvda",
                    operating_metric="operating_income",
                )
            }
        }
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {
            "OUTPUT_DIR": work,
            "REPORT_DATE": DAY.isoformat(),
            "DRY_RUN": "false",
            "OVERSEAS_CONSENSUS_MODE": "feed_only",
        }, clear=True), patch("overseas_valuation.run.datetime") as clock, patch(
            "overseas_valuation.run.manifest",
            return_value=([stock], [["NVIDIA", "NVDA", "포함", "fixture", "test", 2, "", ""]]),
        ), patch("overseas_valuation.run.sessions", return_value=(DAY, DAY_BEFORE)), patch(
            "overseas_valuation.run.collect_prices", return_value=({"NVDA": item}, {})
        ), patch("overseas_valuation.run.load_forecasts", return_value=forecasts), patch(
            "overseas_valuation.run.Ledger"
        ) as ledger, patch("overseas_valuation.run.Telegram") as telegram:
            clock.now.return_value = datetime(2026, 12, 2, 17, 0, tzinfo=KST)
            clock.combine.side_effect = datetime.combine
            ledger.return_value.read.return_value = (None, None)
            ledger.return_value.claim.return_value = {"status": "sending"}

            def send(file, caption):
                self.assertTrue(file.is_file())
                self.assertTrue(caption.startswith("[테스트] 미국·일본 밸류에이션"))
                self.assertIn("FY27 EPS 1/1", caption)
                ledger.return_value.complete.assert_not_called()
                return 123

            telegram.return_value.send_document.side_effect = send
            run()
            telegram.assert_called_once_with(private=True)
            ledger.return_value.complete.assert_called_once_with("overseas_20261202_test", {"status": "sending"}, 123)
            self.assertIn('"status": "sent"', (Path(work) / "run.json").read_text(encoding="utf-8"))

    def test_inadequate_forecasts_blocks_live_delivery_and_notifies_failure(self):
        stock = next(stock for stock in manifest()[0] if stock.symbol == "NVDA")
        item = ReportData(DAY, DAY_BEFORE, close=12, previous=10, volume=100)
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {
            "OUTPUT_DIR": work,
            "REPORT_DATE": DAY.isoformat(),
            "DRY_RUN": "false",
            "OVERSEAS_CONSENSUS_MODE": "feed_only",
        }, clear=True), patch("overseas_valuation.run.datetime") as clock, patch(
            "overseas_valuation.run.manifest",
            return_value=([stock], [["NVIDIA", "NVDA", "포함", "fixture", "test", 2, "", ""]]),
        ), patch("overseas_valuation.run.sessions", return_value=(DAY, DAY_BEFORE)), patch(
            "overseas_valuation.run.collect_prices", return_value=({"NVDA": item}, {})
        ), patch("overseas_valuation.run.Ledger") as ledger, patch(
            "overseas_valuation.run.Telegram"
        ) as telegram:
            clock.now.return_value = datetime(2026, 12, 2, 17, 0, tzinfo=KST)
            clock.combine.side_effect = datetime.combine
            ledger.return_value.read.return_value = (None, None)
            with self.assertRaises(SystemExit):
                run()
            telegram.return_value.send_document.assert_not_called()
            telegram.return_value.send_failure.assert_called_once()
            ledger.return_value.claim.assert_not_called()
            run_json = (Path(work) / "run.json").read_text(encoding="utf-8")
            self.assertIn('"status": "failed"', run_json)
            self.assertIn('"adequacy_passed": false', run_json)

    def test_adr_option_b_and_bps_source(self):
        stocks = manifest()[0]
        asml = next(s for s in stocks if s.symbol == "ASML")
        nvda = next(s for s in stocks if s.symbol == "NVDA")
        data = {
            "ASML": ReportData(
                DAY, DAY_BEFORE, close=1200.0, previous=1150.0, volume=100, cap=5e11,
                checked="2026-12-02T17:00:00+09:00",
                forecasts={
                    2027: Forecast(
                        date(2027, 12, 31), "USD", 60.0, None, None, None,
                        origin="https://api.nasdaq.com/api/analyst/ASML/earnings-forecast",
                        fiscal_period="2027-12", adr_per_share=True, eps_previous=45.0,
                    ),
                    2028: Forecast(
                        date(2028, 12, 31), "USD", 90.0, None, None, None,
                        origin="https://api.nasdaq.com/api/analyst/ASML/earnings-forecast",
                        fiscal_period="2028-12", adr_per_share=True, eps_previous=60.0,
                    ),
                },
            ),
            "NVDA": ReportData(
                DAY, DAY_BEFORE, close=120.0, previous=118.0, volume=200, cap=3e12,
                bps=10.0, book_day=date(2026, 10, 31), book_currency="USD",
                checked="2026-12-02T17:00:00+09:00",
                forecasts={
                    2027: Forecast(
                        date(2027, 1, 31), "USD", 10.0, 4e11, 2e11, 2.5e11,
                        origin="https://stockanalysis.com/stocks/nvda/forecast/",
                        operating_metric="operating_income", fiscal_period="2027-01",
                        eps_previous=5.0, revenue_previous=2e11,
                    ),
                    2028: Forecast(
                        date(2028, 1, 31), "USD", 15.0, 6e11, None, None,
                        origin="https://finance.yahoo.com/quote/NVDA/analysis/",
                        fiscal_period="2028-01", eps_previous=10.0, revenue_previous=4e11,
                    ),
                },
                book_source="Yahoo Finance quoteSummary(bookValue, 2026-10-31)",
                trailing_eps=8.0,
                ev_ebitda=12.5,
                opm=0.62,
                roe=1.10,
                target_price=180.0,
                analyst_count=50,
                metrics_source="Yahoo Finance quoteSummary(TTM·Target)",
            ),
        }
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "adr_option_b.xlsx"
            build(path, [asml, nvda], [], data, report_cutoff(DAY))
            wb = load_workbook(path, data_only=True)
            main_sh = wb[MAIN]
            # NVDA: Row 9 -> Upside=0.5(L9), TTM PER=15(Q9), FY27 PER=12(R9), PEG=0.24(T9), FY27 PSR=7.5(U9)
            self.assertEqual(main_sh["D9"].value, "NVDA")
            self.assertAlmostEqual(main_sh["L9"].value, 0.5)
            self.assertEqual(main_sh["Q9"].value, 15.0)
            self.assertEqual(main_sh["R9"].value, 12.0)
            self.assertAlmostEqual(main_sh["T9"].value, 0.24)
            self.assertEqual(main_sh["U9"].value, 7.5)
            # ASML: Row 10 -> FY27 PER=20(R10), PEG=0.40(T10), company-wide/PBR gated
            self.assertEqual(main_sh["D10"].value, "ASML")
            self.assertEqual(main_sh["Q10"].value, UNAVAILABLE)
            self.assertEqual(main_sh["R10"].value, 20.0)
            self.assertAlmostEqual(main_sh["T10"].value, 0.4)
            self.assertEqual(main_sh["U10"].value, UNAVAILABLE)
            self.assertEqual(main_sh["W10"].value, UNAVAILABLE)
            self.assertEqual(main_sh["X10"].value, UNAVAILABLE)
            self.assertIn("ADR USD EPS 기준", main_sh["AK10"].value)
            prices_sh = wb[PRICES]
            bps_sources = {r[0]: r[16] for r in prices_sh.iter_rows(min_row=7, values_only=True)}
            self.assertEqual(bps_sources["NVDA"], "Yahoo Finance quoteSummary(bookValue, 2026-10-31)")
            self.assertEqual(bps_sources["ASML"], "미확인")
            wb.close()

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
            wb = load_workbook(path, data_only=True)
            sheet = wb[MAIN]
            self.assertEqual((sheet.max_row, sheet.max_column), (402, 38))
            self.assertEqual(sheet.freeze_panes, "D9")
            self.assertEqual(sheet["C8"].value, "주요 사업·고객군·성장 전망")
            self.assertEqual(sheet["O9"].value, 200)
            self.assertEqual(sheet["O9"].number_format, "#,##0.00")
            self.assertEqual(sheet["C9"].font.sz, 9)
            self.assertTrue(sheet["C9"].alignment.wrap_text)
            self.assertGreater(sheet.column_dimensions["C"].width, sheet.column_dimensions["D"].width)
            for col_letter in ("Q", "R", "S"):
                self.assertEqual(sheet[f"{col_letter}9"].fill.fgColor.rgb[-6:], "FFF2CC")
            for col_letter in ("T", "U", "V"):
                self.assertEqual(sheet[f"{col_letter}9"].fill.fgColor.rgb[-6:], "FCE4E4")
            ranked = [r for r in sheet.iter_rows(min_row=9, values_only=True) if isinstance(r[0], int)]
            self.assertEqual([r[0] for r in ranked], list(range(1, len(ranked) + 1)))
            self.assertEqual([r[17] for r in ranked], sorted(r[17] for r in ranked))
            self.assertEqual(sheet["X9"].value, 20)

    def test_saturday_cutoff_and_sessions(self):
        try:
            import exchange_calendars
        except ImportError:
            self.skipTest("requires the exchange calendar dependencies")
        saturday = date(2026, 12, 19)
        friday = date(2026, 12, 18)
        thursday = date(2026, 12, 17)
        sat_cutoff = report_cutoff(saturday)
        fri_cutoff = report_cutoff(friday)
        self.assertEqual(sat_cutoff, datetime(2026, 12, 19, 7, 30, tzinfo=KST))
        self.assertEqual(fri_cutoff, datetime(2026, 12, 18, 16, 25, tzinfo=KST))
        self.assertEqual(sessions("USA", sat_cutoff)[0], friday)
        self.assertEqual(sessions("JPN", sat_cutoff)[0], friday)
        self.assertEqual(sessions("USA", fri_cutoff)[0], thursday)

    def test_sunday_scheduled_skipped_but_saturday_allowed(self):
        saturday = date(2026, 12, 19)
        sunday = date(2026, 12, 20)
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {
            "OUTPUT_DIR": work, "GITHUB_EVENT_NAME": "schedule", "REPORT_DATE": sunday.isoformat()
        }, clear=True), patch("overseas_valuation.run.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 20, 17, 0, tzinfo=KST)
            clock.combine.side_effect = datetime.combine
            run()
            self.assertIn("outside_schedule_day", (Path(work) / "run.json").read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {
            "OUTPUT_DIR": work, "GITHUB_EVENT_NAME": "schedule", "REPORT_DATE": saturday.isoformat()
        }, clear=True), patch("overseas_valuation.run.datetime") as clock, patch(
            "overseas_valuation.run.sessions", return_value=(date(2026, 12, 18), date(2026, 12, 17))
        ), patch("overseas_valuation.run.collect_prices") as prices, patch("overseas_valuation.run.Telegram") as telegram:
            clock.now.return_value = datetime(2026, 12, 19, 8, 30, tzinfo=KST)
            clock.combine.side_effect = datetime.combine
            run()
            run_json = (Path(work) / "run.json").read_text(encoding="utf-8")
            self.assertIn('"status": "no_new_market_session"', run_json)
            self.assertIn("2026-12-19T07:30:00+09:00", run_json)
            prices.assert_not_called()
            telegram.assert_not_called()

    def test_delayed_schedule_past_midnight_resolves_previous_day(self):
        self.assertEqual(
            scheduled_report_day(datetime(2026, 12, 18, 2, 16, tzinfo=KST), "30 11 * * 1-5"),
            date(2026, 12, 17),
        )
        self.assertEqual(
            scheduled_report_day(datetime(2026, 12, 19, 2, 16, tzinfo=KST), "30 11 * * 1-5"),
            date(2026, 12, 18),
        )
        self.assertEqual(
            scheduled_report_day(datetime(2026, 12, 19, 8, 35, tzinfo=KST), "30 23 * * 5"),
            date(2026, 12, 19),
        )
        self.assertEqual(
            scheduled_report_day(datetime(2026, 12, 20, 1, 10, tzinfo=KST), "30 23 * * 5"),
            date(2026, 12, 19),
        )

        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {
            "OUTPUT_DIR": work,
            "GITHUB_EVENT_NAME": "schedule",
            "SCHEDULE_CRON": "30 11 * * 1-5",
            "TELEGRAM_OVERSEAS_CHAT_ID": "12345",
        }, clear=True), patch("overseas_valuation.run.datetime") as clock, patch(
            "overseas_valuation.run.sessions",
            side_effect=[
                (date(2026, 12, 17), date(2026, 12, 16)),
                (date(2026, 12, 16), date(2026, 12, 15)),
                (date(2026, 12, 16), date(2026, 12, 15)),
                (date(2026, 12, 15), date(2026, 12, 14)),
            ],
        ), patch("overseas_valuation.run.Telegram"), patch(
            "overseas_valuation.run.Ledger"
        ) as ledger, patch("overseas_valuation.run.collect_prices") as prices:
            clock.now.return_value = datetime(2026, 12, 18, 2, 16, tzinfo=KST)
            clock.combine.side_effect = datetime.combine
            ledger.return_value.read.return_value = ({"status": "sent"}, None)
            run()
            run_json = (Path(work) / "run.json").read_text(encoding="utf-8")
            self.assertIn('"report_date": "2026-12-17"', run_json)
            self.assertIn('"status": "already_sent"', run_json)
            ledger.return_value.read.assert_called_once_with("overseas_20261217")
            prices.assert_not_called()


if __name__ == "__main__":
    unittest.main()
