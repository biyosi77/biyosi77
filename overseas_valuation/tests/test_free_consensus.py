from datetime import date, datetime
import unittest
from unittest.mock import Mock

import requests

from overseas_valuation.data import KST, Forecast, ReportData, Stock
from overseas_valuation.free_consensus import (
    HostCircuitBreaker,
    HostRateLimiter,
    _request_with_retry,
    parse_ifis_html,
    parse_nasdaq_yearly,
    parse_scaled,
    parse_stock_analysis_html,
    parse_yahoo_summary,
)
from overseas_valuation.run import evaluate_adequacy


class FreeConsensusParserTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 16, 15, 0, tzinfo=KST)

    def test_parse_scaled_variants(self):
        self.assertEqual(parse_scaled("423.22B"), 423.22e9)
        self.assertEqual(parse_scaled("3.64T"), 3.64e12)
        self.assertEqual(parse_scaled("947.80M"), 947.80e6)
        self.assertEqual(parse_scaled("-12.5%"), -0.125)
        self.assertIsNone(parse_scaled("Upgrade"))
        self.assertIsNone(parse_scaled("Pro"))
        self.assertIsNone(parse_scaled("-"))

    def test_parse_stock_analysis_html(self):
        html = """
        <script>const x = {curr:{main:"JPY",price:"JPY",dividend:"JPY",financial:"JPY"}};</script>
        <table>
          <tr><th>Fiscal Year</th><th>FY 2026</th><th>FY 2027E</th><th>FY 2028E</th></tr>
          <tr><td>Period Ending</td><td>Mar 31, 2026</td><td>Mar 31, 2027</td><td>Mar 31, 2028</td></tr>
          <tr><td>Revenue</td><td>2.44T</td><td>3.64T</td><td>Upgrade</td></tr>
          <tr><td>Operating Income</td><td>624.94B</td><td>1.15T</td><td>Upgrade</td></tr>
          <tr><td>Net Income</td><td>574.45B</td><td>870.81B</td><td>Upgrade</td></tr>
          <tr><td>EPS</td><td>250.18</td><td>385.39</td><td>Upgrade</td></tr>
        </table>
        """
        parsed = parse_stock_analysis_html(html, "https://stockanalysis.com/quote/tyo/8035/forecast/", checked=self.now)
        self.assertEqual(parsed["currency"], "JPY")
        self.assertTrue(parsed["years"][2026]["actual"])
        self.assertFalse(parsed["years"][2027]["actual"])
        self.assertEqual(parsed["years"][2027]["eps"], 385.39)
        self.assertNotIn(2028, parsed["years"])

    def test_parse_ifis_html_skips_company_guidance(self):
        html = """
        <table>
          <tr><th>決算期</th><th>売上高</th><th>営業利益</th><th>経常利益</th><th>当期利益</th></tr>
          <tr><td>202603</td><td>10,586,781 （8.2%)</td><td>1,199,275 （23.4%)</td><td>1,273,109 （32.2%)</td><td>802,368 （30.3%)</td></tr>
          <tr><td>202703 予</td><td>12,000,000 （13.3%)</td><td>1,450,000 （20.9%)</td><td>1,370,000 （7.6%)</td><td>920,000 （14.7%)</td></tr>
          <tr><td>202703 コ</td><td>11,899,825 （12.4%)</td><td>1,485,420 （23.9%)</td><td>1,420,823 （11.6%)</td><td>954,721 （19.0%)</td></tr>
        </table>
        """
        parsed = parse_ifis_html(html, "https://kabuyoho.jp/reportAnalyst?bcode=6501", checked=self.now)
        self.assertEqual(parsed["actuals"][2026]["operating"], 1199275e6)
        self.assertEqual(parsed["consensus"][2027]["operating"], 1485420e6)
        self.assertNotEqual(parsed["consensus"][2027]["net"], 920000e6)
        self.assertAlmostEqual(parsed["consensus"][2027]["net_yoy"], 0.19)

    def test_parse_nasdaq_yearly_adr_and_ordinary(self):
        payload = {
            "data": {
                "yearlyForecast": {
                    "rows": [
                        {"fiscalEnd": "Dec 2026", "consensusEPSForecast": 46.22},
                        {"fiscalEnd": "Dec 2027", "consensusEPSForecast": 62.07},
                        {"fiscalEnd": "Sep 2026", "consensusEPSForecast": 8.90},
                    ]
                }
            }
        }
        res = parse_nasdaq_yearly(
            payload, "https://api.nasdaq.com/api/analyst/ASML/earnings-forecast", checked=self.now, adr_per_share=True
        )
        self.assertEqual(res[2027].eps, 62.07)
        self.assertEqual(res[2027].eps_previous, 46.22)
        self.assertTrue(res[2027].adr_per_share)
        self.assertIn(2026, res)
        self.assertEqual(res[2026].fiscal_period, "2026-12")  # Sep 2026 skipped as past period

    def test_parse_yahoo_summary_rejects_corrupted_bps_and_currency_mismatch(self):
        asml = Stock("ASML", "ASML ADR", "USA", "NASDAQ", "USD", False, False, "", "", "", "")
        bad_payload = {
            "quoteSummary": {
                "result": [
                    {
                        "financialData": {"financialCurrency": "EUR"},
                        "defaultKeyStatistics": {"bookValue": {"raw": 1.16}},
                        "balanceSheetHistoryQuarterly": {
                            "balanceSheetStatements": [{"endDate": {"fmt": "2026-09-30"}}]
                        },
                        "earningsTrend": {
                            "trend": [{"period": "+1y", "endDate": "2027-12-31", "earningsEstimate": {"avg": {"raw": 57.1}}}]
                        },
                    }
                ]
            }
        }
        forecasts, bps, _, _, _, ttm = parse_yahoo_summary(bad_payload, "ASML", asml, checked=self.now, close=1271.99)
        self.assertEqual(forecasts, {})
        self.assertIsNone(bps)
        self.assertEqual(ttm, {})

        nvda = Stock("NVDA", "엔비디아", "USA", "NASDAQ", "USD", True, True, "", "", "", "")
        good_payload = {
            "quoteSummary": {
                "result": [
                    {
                        "financialData": {
                            "financialCurrency": "USD",
                            "operatingMargins": {"raw": 0.66},
                            "returnOnEquity": {"raw": 1.17},
                            "targetMeanPrice": {"raw": 232.0},
                            "numberOfAnalystOpinions": {"raw": 58},
                        },
                        "defaultKeyStatistics": {
                            "bookValue": {"raw": 11.08},
                            "trailingEps": {"raw": 9.31},
                            "enterpriseToEbitda": {"raw": 11.6},
                            "sharesOutstanding": {"raw": 24000000000},
                        },
                        "balanceSheetHistoryQuarterly": {
                            "balanceSheetStatements": [{"endDate": {"fmt": "2026-10-31"}}]
                        },
                        "earningsTrend": {
                            "trend": [
                                {
                                    "period": "+1y",
                                    "endDate": "2028-01-31",
                                    "earningsEstimate": {"avg": {"raw": 16.62}, "yearAgoEps": {"raw": 9.65}},
                                    "revenueEstimate": {"avg": {"raw": 7.25e11}, "yearAgoRevenue": {"raw": 4.23e11}},
                                }
                            ]
                        },
                    }
                ]
            }
        }
        forecasts, bps, bday, bcurr, bsrc, ttm = parse_yahoo_summary(good_payload, "NVDA", nvda, checked=self.now, close=119.22)
        self.assertAlmostEqual(forecasts[2028].eps, 16.62)
        self.assertAlmostEqual(forecasts[2028].eps_previous, 9.65)
        self.assertAlmostEqual(forecasts[2028].revenue_previous, 4.23e11)
        self.assertEqual((bps, bday, bcurr), (11.08, date(2026, 10, 31), "USD"))
        self.assertIn("2026-10-31", bsrc)
        self.assertAlmostEqual(ttm["trailing_eps"], 9.31)
        self.assertAlmostEqual(ttm["ev_ebitda"], 11.6)
        self.assertAlmostEqual(ttm["opm"], 0.66)
        self.assertAlmostEqual(ttm["roe"], 1.17)
        self.assertAlmostEqual(ttm["target_price"], 232.0)
        self.assertEqual(ttm["analyst_count"], 58)
        self.assertEqual(ttm["shares_outstanding"], 24000000000.0)

    def test_evaluate_adequacy_requires_both_markets(self):
        nvda = Stock("NVDA", "엔비디아", "USA", "NASDAQ", "USD", True, True, "", "", "", "")
        tel = Stock("8035.T", "도쿄일렉트론", "JPN", "TOKYO", "JPY", True, True, "", "", "", "")
        data = {
            "NVDA": ReportData(
                date(2026, 12, 15), date(2026, 12, 14), close=119.0,
                forecasts={2027: Forecast(date(2027, 1, 31), "USD", 9.65, None, None, None)},
            ),
            "8035.T": ReportData(date(2026, 12, 15), date(2026, 12, 14), close=7800.0, forecasts={}),
        }
        res = evaluate_adequacy([nvda, tel], data)
        self.assertFalse(res["adequacy_passed"])
        self.assertIn("JPN FY27 EPS 0/1", res["adequacy_reason"])

    def test_host_circuit_breaker_trips_only_on_consecutive_failures(self):
        limiter = HostRateLimiter(intervals={})
        breaker = HostCircuitBreaker(failure_threshold=3)
        session = Mock()
        ok_resp = Mock(status_code=200)
        not_found = Mock(status_code=404)

        nasdaq_url = "https://api.nasdaq.com/api/analyst/NVDA/earnings-forecast"
        sa_url = "https://stockanalysis.com/stocks/nvda/forecast/"

        # 2 timeouts then 1 HTTP 404 (reachable) -> resets streak, circuit remains closed.
        session.get.side_effect = [requests.ReadTimeout("timeout"), requests.ReadTimeout("timeout"), not_found]
        self.assertIsNone(_request_with_retry(session, limiter, nasdaq_url, breaker=breaker, attempts=1))
        self.assertIsNone(_request_with_retry(session, limiter, nasdaq_url, breaker=breaker, attempts=1))
        self.assertIsNone(_request_with_retry(session, limiter, nasdaq_url, breaker=breaker, attempts=1))
        self.assertEqual(breaker.opened_hosts(), [])

        # 3 consecutive timeouts on api.nasdaq.com -> trips breaker ONLY for api.nasdaq.com.
        session.get.reset_mock()
        session.get.side_effect = [
            requests.ReadTimeout("t1"),
            requests.ReadTimeout("t2"),
            requests.ReadTimeout("t3"),
        ]
        for _ in range(3):
            self.assertIsNone(_request_with_retry(session, limiter, nasdaq_url, breaker=breaker, attempts=1))
        self.assertEqual(breaker.opened_hosts(), ["api.nasdaq.com"])

        # 4th Nasdaq call performs 0 HTTP requests; Stock Analysis still succeeds.
        calls_before = session.get.call_count
        self.assertIsNone(_request_with_retry(session, limiter, nasdaq_url, breaker=breaker, attempts=1))
        self.assertEqual(session.get.call_count, calls_before)

        session.get.side_effect = [ok_resp]
        self.assertIs(
            _request_with_retry(session, limiter, sa_url, breaker=breaker, attempts=1),
            ok_resp,
        )


if __name__ == "__main__":
    unittest.main()
