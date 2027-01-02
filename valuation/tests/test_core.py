from datetime import date, datetime
import json
from math import isclose
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import requests
from openpyxl import load_workbook

from valuation.api import DataError, KIS, KRXCloseEmpty, MarketData, Quote, choose_minute, credential
from valuation.delivery import DeliveryError, Ledger
from valuation.run import (
    PREVIOUS_CLOSE_CRON, SAME_DAY_RECOVERY_CRON, SCHEDULES, caption, enforce_time, scheduled_close,
)
from valuation.workbook import MAIN, RAW, build, records, yoy, yoy_formula


TEMPLATE = Path(__file__).parents[1] / "template" / "2027_valuation_20261020_133.xlsx"
BASE_TEMPLATE = Path(__file__).parents[1] / "template" / "2027_valuation_20261016_yoy.xlsx"
ADDITIONS = Path(__file__).parents[1] / "template" / "additions_20261020.json"
DAY = date(2026, 10, 15)


def test_price_time_selects_latest_prior_bar_on_requested_day():
    bars = [
        {"stck_bsop_date": "20261014", "stck_cntg_hour": "113000", "stck_prpr": "999"},
        {"stck_bsop_date": "20261015", "stck_cntg_hour": "113100", "stck_prpr": "888"},
        {"stck_bsop_date": "20261015", "stck_cntg_hour": "112900", "stck_prpr": "101"},
        {"stck_bsop_date": "20261015", "stck_cntg_hour": "113000", "stck_prpr": "102"},
    ]
    assert choose_minute(bars, DAY) == ("113000", 102)
    assert choose_minute(bars[:-1], DAY) == ("112900", 101)
    assert choose_minute(bars[:2], DAY) is None


def test_1500_price_uses_exact_bar_and_rejects_later_or_previous_day():
    bars = [
        {"stck_bsop_date": "20261014", "stck_cntg_hour": "150000", "stck_prpr": "999"},
        {"stck_bsop_date": "20261015", "stck_cntg_hour": "145900", "stck_prpr": "101"},
        {"stck_bsop_date": "20261015", "stck_cntg_hour": "150000", "stck_prpr": "102"},
        {"stck_bsop_date": "20261015", "stck_cntg_hour": "150100", "stck_prpr": "888"},
    ]
    assert choose_minute(bars, DAY, "150000") == ("150000", 102)
    assert choose_minute(bars[:2], DAY, "150000") == ("145900", 101)


def test_invalid_api_secret_is_not_retried_or_logged():
    class Session:
        calls = 0
        def request(self, *args, **kwargs):
            self.calls += 1
            response = requests.Response()
            response.status_code = 403
            response.headers["Content-Type"] = "application/json"
            response._content = b'{"error_code":"EGW00105","appsecret":"sensitive"}'
            return response
    client = MarketData.__new__(MarketData)
    client.session = Session()
    client.sleep = lambda _: None
    with pytest.raises(DataError, match=r"KIS token request failed \(HTTP 403, code EGW00105\)") as error:
        client._request("POST", KIS + "/oauth2/tokenP", json={})
    assert client.session.calls == 1
    assert "sensitive" not in str(error.value)


def test_kis_token_rate_limit_waits_once_then_retries():
    class Session:
        calls = 0
        def request(self, *args, **kwargs):
            self.calls += 1
            response = requests.Response()
            response.headers["Content-Type"] = "application/json"
            if self.calls == 1:
                response.status_code = 403
                response._content = b'{"error_code":"EGW00133"}'
            else:
                response.status_code = 200
                response._content = b'{"access_token":"ok"}'
            return response
    client = MarketData.__new__(MarketData)
    client.session = Session()
    waits = []
    client.sleep = waits.append
    assert client._request("POST", KIS + "/oauth2/tokenP") == {"access_token": "ok"}
    assert client.session.calls == 2
    assert waits == [65]


def test_kis_token_connect_timeout_retries_with_backoff_and_succeeds():
    class Session:
        calls = 0

        def request(self, *args, **kwargs):
            self.calls += 1
            assert kwargs["timeout"] == (10, 20)
            if self.calls <= 4:
                raise requests.ConnectTimeout("timed out")
            response = requests.Response()
            response.status_code = 200
            response.headers["Content-Type"] = "application/json"
            response._content = b'{"access_token":"ok"}'
            return response

    client = MarketData.__new__(MarketData)
    client.session = Session()
    waits = []
    client.sleep = waits.append
    assert client._request("POST", KIS + "/oauth2/tokenP") == {"access_token": "ok"}
    assert client.session.calls == 5
    assert waits == [2, 5, 15, 30]


def test_kis_token_connect_timeout_exhausted_raises_data_error():
    class Session:
        calls = 0

        def request(self, *args, **kwargs):
            self.calls += 1
            raise requests.ConnectTimeout("timed out")

    client = MarketData.__new__(MarketData)
    client.session = Session()
    waits = []
    client.sleep = waits.append
    with pytest.raises(DataError, match=r"KIS token request failed \(ConnectTimeout\)"):
        client._request("POST", KIS + "/oauth2/tokenP")
    assert client.session.calls == 5
    assert waits == [2, 5, 15, 30]


def test_kis_token_cooldown_still_waits_once_after_connect_timeout():
    class Session:
        calls = 0

        def request(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise requests.ConnectTimeout("timed out")
            response = requests.Response()
            response.headers["Content-Type"] = "application/json"
            if self.calls == 2:
                response.status_code = 403
                response._content = b'{"error_code":"EGW00133"}'
            else:
                response.status_code = 200
                response._content = b'{"access_token":"ok"}'
            return response

    client = MarketData.__new__(MarketData)
    client.session = Session()
    waits = []
    client.sleep = waits.append
    assert client._request("POST", KIS + "/oauth2/tokenP") == {"access_token": "ok"}
    assert client.session.calls == 3
    assert waits == [2, 65]

    class RepeatedCooldownSession:
        calls = 0

        def request(self, *args, **kwargs):
            self.calls += 1
            response = requests.Response()
            response.status_code = 403
            response.headers["Content-Type"] = "application/json"
            response._content = b'{"error_code":"EGW00133"}'
            return response

    client.session = RepeatedCooldownSession()
    waits = []
    client.sleep = waits.append
    with pytest.raises(DataError, match=r"KIS token request failed \(HTTP 403, code EGW00133\)"):
        client._request("POST", KIS + "/oauth2/tokenP")
    assert client.session.calls == 2
    assert waits == [65]


def test_kis_market_connect_timeout_keeps_three_attempts():
    class Session:
        calls = 0

        def request(self, *args, **kwargs):
            self.calls += 1
            raise requests.ConnectTimeout("timed out")

    client = MarketData.__new__(MarketData)
    client.session = Session()
    waits = []
    client.sleep = waits.append
    with pytest.raises(DataError, match=r"KIS market request failed \(ConnectTimeout\)"):
        client._request("GET", KIS + "/uapi/domestic-stock/v1/quotations/chk-holiday")
    assert client.session.calls == 3
    assert waits == [1, 2]


def test_secret_copy_format_is_trimmed(monkeypatch):
    monkeypatch.setenv("KIS_APP_SECRET", '  "abc123"  ')
    assert credential("KIS_APP_SECRET") == "abc123"


def test_holiday_requires_exact_day_and_open_flag():
    client = MarketData.__new__(MarketData)
    client.kis = lambda *a: {"output": [{"bass_dt": "20261015", "opnd_yn": "N"}]}
    assert client.is_open(DAY) is False
    client.kis = lambda *a: {"output": [{"bass_dt": "20261014", "opnd_yn": "Y"}]}
    with pytest.raises(Exception, match="requested date"):
        client.is_open(DAY)


def test_minute_request_is_krx_venue_and_requested_day():
    client = MarketData.__new__(MarketData)
    calls = []
    def fake_kis(path, tr_id, params):
        calls.append((path, tr_id, params))
        return {"output2": [{"stck_bsop_date": "20261015", "stck_cntg_hour": "113000", "stck_prpr": "100"}]}
    client.kis = fake_kis
    assert client.minute("005930", DAY) == ("113000", 100)
    assert calls[0][2]["FID_COND_MRKT_DIV_CODE"] == "J"
    assert calls[0][2]["FID_INPUT_DATE_1"] == "20261015"
    assert calls[0][2]["FID_INPUT_HOUR_1"] == "113000"
    client.minute("005930", DAY, "150000")
    assert calls[-1][2]["FID_INPUT_HOUR_1"] == "150000"


def test_1500_same_day_uses_live_krx_minute_endpoint():
    client = MarketData.__new__(MarketData)
    calls = []
    today = datetime.now(ZoneInfo("Asia/Seoul")).date()
    def fake_kis(path, tr_id, params):
        calls.append((path, tr_id, params))
        return {"output2": [{"stck_bsop_date": today.strftime("%Y%m%d"),
                              "stck_cntg_hour": "150000", "stck_prpr": "100"}]}
    client.kis = fake_kis
    assert client.minute("005930", today, "150000") == ("150000", 100)
    assert calls[0][0].endswith("/inquire-time-itemchartprice")
    assert calls[0][1] == "FHKST03010200"
    assert calls[0][2]["FID_COND_MRKT_DIV_CODE"] == "J"
    client.kis = lambda path, tr_id, params: (
        calls.append((path, tr_id, params)) or
        {"output2": [{"stck_bsop_date": today.strftime("%Y%m%d"),
                      "stck_cntg_hour": "153000", "stck_prpr": "225000"},
                     {"stck_bsop_date": today.strftime("%Y%m%d"),
                      "stck_cntg_hour": "160000", "stck_prpr": "220500"}]})
    assert client.minute("005930", today, "153000") == ("153000", 225000)
    assert calls[-1][0].endswith("/inquire-time-itemchartprice")
    assert calls[-1][2]["FID_INPUT_HOUR_1"] == "153000"


def test_close_rejects_wrong_date():
    client = MarketData.__new__(MarketData)
    client.krx = lambda *a: [{"ISU_CD": "005930", "BAS_DD": "20261014",
                              "TDD_CLSPRC": "100", "LIST_SHRS": "1000"}]
    with pytest.raises(Exception, match="empty"):
        client.closes(DAY)


def test_legacy_collector_cannot_use_after_market_daily_price_for_close():
    client = MarketData.__new__(MarketData)
    with pytest.raises(DataError, match="invalid price slot"):
        client.collect(["005930"], date(2026, 10, 19), "close")


def test_reference_time_guard():
    kst = ZoneInfo("Asia/Seoul")
    with pytest.raises(ValueError):
        enforce_time(DAY, "close", datetime(2026, 10, 15, 15, 39, tzinfo=kst))
    enforce_time(DAY, "1130", datetime(2026, 10, 15, 12, 0, tzinfo=kst))


@pytest.mark.parametrize("workflow,expected", [
    ("valuation.yml", []),
    ("valuation-recovery.yml", [
        (SAME_DAY_RECOVERY_CRON, "2026-10-30T20:30:00+09:00"),
        (PREVIOUS_CLOSE_CRON, "2026-10-31T08:37:00+09:00"),
    ]),
])
def test_workflow_cron_matches_its_kst_start(workflow, expected):
    from pathlib import Path
    from re import findall

    workflow_dir = Path(__file__).resolve().parents[2] / ".github" / "workflows"
    assert findall(r"cron: '([^']+)'", (workflow_dir / workflow).read_text(encoding="utf-8")) == [
        cron for cron, _ in expected
    ]
    for cron, iso_kst in expected:
        minute, hour = map(int, cron.split()[:2])
        utc_trigger = datetime(2026, 10, 30, hour, minute, tzinfo=ZoneInfo("UTC"))
        kst_trigger = utc_trigger.astimezone(ZoneInfo("Asia/Seoul"))
        assert kst_trigger.isoformat() == iso_kst
        assert kst_trigger.time() == SCHEDULES[cron]


def test_schedule_parser_keeps_resolved_close_with_empty_env(monkeypatch):
    import valuation.run as run
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 30, 16, 7, tzinfo=tz)
    monkeypatch.setattr(run, "datetime", FrozenDateTime)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("SCHEDULE_CRON", SAME_DAY_RECOVERY_CRON)
    monkeypatch.setenv("SLOT", "")
    monkeypatch.setenv("TRADE_DATE", "")
    args = run.argument_parser().parse_args([])
    assert (args.trade_date, args.slot) == ("2026-10-30", "close")


def test_manual_nonclose_rejected_before_delivery(monkeypatch, tmp_path):
    import valuation.run as run
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("SLOT", "1130")
    monkeypatch.setenv("DRY_RUN", "true")
    assert run.main(["--output-dir", str(tmp_path)]) == 1
    assert json.loads((tmp_path / "run.json").read_text())["error"] == "only the KRX regular-session close slot is allowed"


def test_failed_live_run_alerts_only_the_verified_private_chat(monkeypatch, tmp_path):
    import valuation.run as run

    events = []

    class FakeTelegram:
        def __init__(self, *, private):
            assert private is True

        def check_permission(self):
            events.append("verified")

        def send_failure(self, day, slot, reason, uncertain=False):
            events.append("alert")

    monkeypatch.setattr(run, "Telegram", FakeTelegram)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("SLOT", "1130")
    monkeypatch.setenv("DRY_RUN", "false")

    assert run.main(["--output-dir", str(tmp_path)]) == 1
    assert events == ["verified", "alert"]


def test_empty_price_slot_cannot_fall_back_to_minute_data():
    client = MarketData.__new__(MarketData)
    with pytest.raises(DataError, match="invalid price slot"):
        client.collect(["005930"], DAY, "")


def test_yoy_calculation_matches_new_template():
    assert yoy(100, 125) == pytest.approx(0.25)
    assert yoy(100, 0) == -1
    assert yoy(100, -1) == "적자전환"
    assert yoy(-100, 10) == "흑자전환"
    assert yoy(-100, -50) == "적자지속"
    assert yoy(0, 10) == "흑자전환"
    assert yoy(0, 0) == "손익분기"
    assert yoy(0, -10) == "미확인"
    assert yoy(None, 10) == "미확인"
    assert "F10" in yoy_formula("F", "G", 10)
    assert "G10/F10-1" in yoy_formula("F", "G", 10)


def test_calculation_code_mapping_sort_and_missing(tmp_path):
    original, rows = records(TEMPLATE)
    added = json.loads(ADDITIONS.read_text(encoding="utf-8"))["stocks"]
    base, base_rows = records(BASE_TEMPLATE)
    assert len(rows) == 133 and len(base_rows) == 90 and len(added) == 43
    assert set(base_rows).issubset(rows)
    assert {item["code"] for item in added} == set(rows) - set(base_rows)
    for code, base_row in base_rows.items():
        for col in range(1, 25):
            actual = original[RAW].cell(rows[code], col).value
            expected = base[RAW].cell(base_row, col).value
            if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
                assert isclose(actual, expected, rel_tol=0, abs_tol=1e-12)
            else:
                assert actual == expected
    for item in added:
        row = rows[item["code"]]
        assert original[RAW].cell(row, 2).value == item["code"]
        assert original[RAW].cell(row, 1).value == item["name"]
        assert all(original[RAW].cell(row, col).value is None
                   for col in (4, 5, 15, 20, 21))
    assert original[MAIN].tables["ValuationTable"].ref == "A9:Q142"
    source = original[RAW]
    quotes = {code: Quote(source.cell(row, 9).value, source.cell(row, 10).value,
                          "fixture KRX", "11:30 KST", "2026-10-15T12:01:00+09:00")
              for code, row in rows.items()}
    missing = "005930"
    quotes[missing] = Quote(None, None, "fixture KRX", "", "2026-10-15T12:01:00+09:00", "no bar")
    added_code = "078350"
    quotes[added_code] = Quote(10_000, 20_000_000, "fixture KRX", "11:30 KST",
                               "2026-10-15T12:01:00+09:00")
    output = tmp_path / "valuation_20261015_1130.xlsx"
    summary = build(TEMPLATE, output, DAY, "1130", quotes, test=True)
    formulas = load_workbook(output, data_only=False)
    values = load_workbook(output, data_only=True)
    assert formulas.sheetnames == original.sheetnames
    assert formulas[MAIN]["N9"].value == "27E ROE"
    assert formulas[MAIN]["D9"].value == "10/15 11:30 주가"
    assert formulas[RAW]["I9"].value == "10/15 11:30 주가"
    assert formulas[RAW]["AB9"].value == "예외 사유"
    assert formulas[RAW]["T9"].value == original[RAW]["T9"].value
    assert formulas[RAW].tables["SourceTable"].ref == "A9:AB142"
    assert summary["total_stocks"] == 133
    assert "133종목" in caption(DAY, "1130", summary)
    assert "27E PER/POR 미산출:" in caption(DAY, "1130", summary)
    assert added_code in summary["uncomputed_per"]
    assert missing in summary["missing"]
    ordered = [formulas[MAIN].cell(r, 3).value for r in range(10, 143)]
    row = 10 + ordered.index(missing)
    assert values[MAIN].cell(row, 1).value == "미산출"
    assert values[MAIN].cell(row, 4).value == "미확인"
    assert values[MAIN].cell(row, 5).value == "미산출"
    assert values[MAIN].cell(row, 12).value == "미산출"
    assert values[RAW].cell(rows[missing], 28).value == "no bar"
    added_row = 10 + ordered.index(added_code)
    assert values[MAIN].cell(added_row, 5).value == 2000
    assert values[MAIN].cell(added_row, 7).value == "미확인"
    assert values[MAIN].cell(added_row, 12).value == "미산출"
    assert values[MAIN].cell(added_row, 17).value == "추가 / 추정치 미제공"
    for code in rows:
        raw_row = rows[code]
        main_row = 10 + ordered.index(code)
        assert values[MAIN].cell(main_row, 6).value == source.cell(raw_row, 20).value or (
            source.cell(raw_row, 20).value is None and values[MAIN].cell(main_row, 6).value == "미확인")
        assert values[MAIN].cell(main_row, 7).value == source.cell(raw_row, 4).value or (
            source.cell(raw_row, 4).value is None and values[MAIN].cell(main_row, 7).value == "미확인")
        assert values[MAIN].cell(main_row, 14).value == source.cell(raw_row, 15).value or (
            source.cell(raw_row, 15).value is None and values[MAIN].cell(main_row, 14).value == "미확인")
        assert values[RAW].cell(raw_row, 20).value == source.cell(raw_row, 20).value
        assert values[RAW].cell(raw_row, 24).value == source.cell(raw_row, 24).value
        assert formulas[MAIN].cell(main_row, 17).value == next(
            original[MAIN].cell(r, 17).value for r in range(10, 143)
            if original[MAIN].cell(r, 3).value == code)


def test_delivery_claim_blocks_rerun_and_marks_after_success():
    class MemoryLedger(Ledger):
        def __init__(self):
            self.value = None
        def ensure_branch(self):
            pass
        def read(self, key):
            return self.value, "sha" if self.value else None
        def write(self, key, value, sha=None):
            self.value = value
    ledger = MemoryLedger()
    claim = ledger.claim("20261015_1130")
    assert ledger.value["status"] == "sending"
    with pytest.raises(DeliveryError):
        ledger.claim("20261015_1130")
    ledger.complete("20261015_1130", claim, 123)
    assert ledger.value["status"] == "sent"
    assert ledger.value["telegram_message_id"] == 123
    with pytest.raises(DeliveryError):
        ledger.claim("20261015_1130")
    ledger.claim("20261015_1130", force=True)
    assert ledger.value["status"] == "sending"


@pytest.mark.parametrize("event,trend_selection,dispatch_source", [
    ("workflow_dispatch", "", "manual"), ("workflow_dispatch", "all", "manual"),
    ("workflow_dispatch", "all", "apps_script"), ("schedule", "all", ""),
])
def test_close_delivery_uses_separate_key_and_blocks_retry(
        monkeypatch, tmp_path, event, trend_selection, dispatch_source):
    import valuation.run as run
    from datetime import timedelta
    is_recovery = event == "schedule" or dispatch_source == "apps_script"
    monkeypatch.setattr(run, "prior_close", lambda market, rows, day:
        (day - timedelta(days=1), market.collect_verified_close(rows, day - timedelta(days=1))))
    def fetch_consensus(rows, day, *, trend_codes=(), trend_period=None):
        assert tuple(trend_codes) == (tuple(rows) if not is_recovery and trend_selection else ())
        assert trend_period is None
        return {code: {"years": {}} for code in rows}

    def build_expanded(template, out, day, quotes, previous_day, previous, consensus, *, include_trends=True):
        return run.build(run.TEMPLATE, out, day, "close", quotes)

    monkeypatch.setattr(run, "fetch_consensus", fetch_consensus)
    monkeypatch.setattr(run, "build_expanded", build_expanded)
    values = {"20261029_": {"status": "sent", "telegram_message_id": 173}}
    sends = []
    market_calls = []
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if is_recovery:
                return cls(2026, 10, 30, 9, 0, tzinfo=tz)
            return cls(2026, 10, 29, 18, 0, tzinfo=tz)
    monkeypatch.setattr(run, "datetime", FrozenDateTime)
    class FakeLedger(Ledger):
        def __init__(self): pass
        def ensure_branch(self): pass
        def read(self, key): return values.get(key), "sha"
        def write(self, key, value, sha=None): values[key] = value
    class FakeMarket:
        def is_open(self, day): return True
        def collect_same_day_close(self, rows, day): return self.collect_verified_close(rows, day)
        def collect_verified_close(self, rows, day):
            market_calls.append(day)
            return {code: Quote(10000, 1000000, "KRX stk_bydd_trd", "15:30 KST 정규장 종가", "test", trade_date=day.isoformat()) for code in rows}
    class FakeTelegram:
        def __init__(self, *, private):
            assert private is True

        def check_permission(self): pass
        def send_document(self, path, text):
            sends.append((path.name, text)); return 999
    monkeypatch.setattr(run, "Ledger", FakeLedger)
    monkeypatch.setattr(run, "MarketData", FakeMarket)
    monkeypatch.setattr(run, "Telegram", FakeTelegram)
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("SCHEDULE_CRON", SAME_DAY_RECOVERY_CRON)
    monkeypatch.setenv("TRADE_DATE", "2026-10-29" if dispatch_source == "apps_script" else "")
    monkeypatch.setenv("DISPATCH_SOURCE", dispatch_source)
    monkeypatch.setenv("SLOT", "close")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("RESEND", "false")
    monkeypatch.setenv("TEST_SEND", "false")
    monkeypatch.setenv("VALUATION_CONSENSUS_TREND_CODES", trend_selection)
    monkeypatch.delenv("VALUATION_CONSENSUS_TREND_PERIOD", raising=False)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "runner"))
    args = ["--output-dir", str(tmp_path)]
    if dispatch_source == "manual":
        args.extend(["--trade-date", "2026-10-29"])
    assert run.main(args) == 0
    assert values["20261029_close"]["status"] == "sent"
    first_log = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))
    assert first_log["trade_date"] == "2026-10-29"
    assert first_log.get("previous_close_recovery", False) == is_recovery
    assert first_log.get("dispatch_source") == ("apps_script" if dispatch_source == "apps_script" else None)
    assert first_log["archive_ready"] is True
    assert first_log["prices_verified_at"] <= first_log["consensus_collected_at"] <= first_log["checked_at"]
    assert first_log["checked_at"] <= first_log["send_started_at"] <= first_log["sent_at"]
    assert first_log["delivery_deadline_met"] == (not is_recovery)
    assert first_log["delivery_deadline_kst"] == "2026-10-29T21:00:00+09:00"
    _, rows = records(TEMPLATE)
    quotes = FakeMarket().collect_verified_close(rows, date(2026, 10, 29))
    market_calls.pop()  # verification fixture is not a production collection
    output = tmp_path / "valuation_20261029_close.xlsx"
    workbook = load_workbook(output)
    workbook[RAW]["A4"] = "2026-10-28 stale date"
    workbook.save(output)
    with pytest.raises(DataError, match="trade date mismatch"):
        run.verify_close_file(output, rows, quotes, date(2026, 10, 29))
    assert run.main(args) == 0
    assert len(sends) == 1
    assert sends[0][0] == "valuation_20261029_close.xlsx"
    assert market_calls == [date(2026, 10, 29), date(2026, 10, 28)]
    log = json.loads((tmp_path / "run.json").read_text())
    assert log["status"] == "duplicate_blocked"
    assert log["ledger_key"] == "20261029_close"


@pytest.mark.parametrize('field,value', [('trade_date','2026-10-28'), ('basis','11:30 KST'), ('price',None), ('source','KIS KRX 분봉')])
def test_close_verification_rejects_unverified_quotes(field, value):
    from dataclasses import replace
    from valuation.run import verify_close_quotes
    day = date(2026, 10, 29)
    q = Quote(100, 1000, 'KRX stk_bydd_trd', '15:30 KST 정규장 종가', 'test', trade_date=day.isoformat())
    with pytest.raises(DataError, match='verification failed'):
        verify_close_quotes({'005930': replace(q, **{field: value})}, ['005930'], day)


def test_verified_close_is_two_bulk_requests_and_checks_response_date():
    client = MarketData.__new__(MarketData)
    calls = []
    def krx(endpoint, day):
        calls.append(endpoint)
        return [{'ISU_SRT_CD': '005930', 'BAS_DD': '20261029', 'TDD_CLSPRC': '100', 'LIST_SHRS': '1000'}] if endpoint == 'stk_bydd_trd' else []
    client.krx = krx
    quotes = client.collect_verified_close(['005930'], date(2026, 10, 29))
    assert quotes['005930'].trade_date == '2026-10-29'
    assert calls == ['stk_bydd_trd', 'ksq_bydd_trd']
    with pytest.raises(DataError, match='empty or not yet published'):
        client.collect_verified_close(['005930'], date(2026, 10, 30))
    with pytest.raises(DataError, match='incomplete'):
        client.collect_verified_close(['005930','000660'], date(2026, 10, 29))


def test_kis_regular_close_uses_exact_1530_bar_and_separate_shares():
    client = MarketData.__new__(MarketData)
    calls = []
    def minute(code, day, cutoff, *, include_execution_volume=False):
        calls.append(('minute', code, day, cutoff))
        return ('153000', 225000, 1234567)
    def shares(code):
        calls.append(('shares', code))
        return 5846278608
    client.minute = minute
    client.current_shares = shares
    client.closing_volume = lambda *args: (1234567, '15:30:19', 'reconciled')
    quote = client.kis_regular_close_snapshot('005930', date(2026, 10, 30))
    assert (quote.price, quote.shares, quote.trade_date) == (225000, 5846278608, '2026-10-30')
    assert quote.basis == '15:30 KST 정규장 종가'
    assert calls == [('minute', '005930', date(2026, 10, 30), '153000'),
                     ('shares', '005930')]
    calls.clear()
    client.minute = lambda *args, **kwargs: ('152900', 220500, 1000000)
    stale = client.kis_regular_close_snapshot('005930', date(2026, 10, 30))
    assert stale.price is None and '15:30' in stale.reason and calls == []


def test_same_day_collection_polls_one_sentinel_then_fetches_each_code_once():
    client = MarketData.__new__(MarketData)
    client.closes = lambda _: {}
    calls = []
    sleeps = []
    def snapshot(code, day):
        calls.append(code)
        price = None if len(calls) == 1 else 100
        return Quote(price, 1000, 'KIS KRX(J) 15:30 분봉; KIS 상장주식수',
                     '15:30 KST 정규장 종가' if price else '', 'test',
                     '' if price else '당일 종가 미확인', day.isoformat())
    client.kis_regular_close_snapshot = snapshot
    client.sleep = sleeps.append
    quotes = client.collect_same_day_close(['005930', '000660'], date(2026, 10, 30),
        now=lambda: datetime(2026, 10, 30, 20, 0, tzinfo=ZoneInfo('Asia/Seoul')))
    assert set(quotes) == {'005930', '000660'}
    assert calls == ['005930', '005930', '000660']
    assert sleeps == [300, 0.2]


def test_same_day_partial_missing_is_marked_without_stale_substitution(tmp_path):
    from valuation.run import verify_close_file, verify_close_quotes
    client = MarketData.__new__(MarketData)
    client.closes = lambda _: {}
    client.sleep = lambda _: None
    def snapshot(code, day):
        price = 100 if code == '005930' else None
        return Quote(price, 1000, 'KIS KRX(J) 15:30 분봉; KIS 상장주식수',
                     '15:30 KST 정규장 종가' if price else '', 'test',
                     '' if price else '당일 종가 미확인', day.isoformat())
    client.kis_regular_close_snapshot = snapshot
    day = date(2026, 10, 30)
    quotes = client.collect_same_day_close(['005930', '000660'], day,
        now=lambda: datetime(2026, 10, 30, 20, 45, tzinfo=ZoneInfo('Asia/Seoul')))
    verify_close_quotes(quotes, ['005930', '000660'], day)
    assert quotes['000660'].price is None and quotes['000660'].reason
    _, rows = records(TEMPLATE)
    full = {code: Quote(100, 1000, 'KIS KRX(J) 15:30 분봉; KIS 상장주식수',
                        '15:30 KST 정규장 종가', 'test', trade_date=day.isoformat())
            for code in rows}
    full['172670'] = Quote(None, None, 'KIS KRX(J) 15:30 분봉; KIS 상장주식수',
                           '', 'test', '15:30 KRX 정규장 분봉 미확인', day.isoformat())
    output = tmp_path / 'valuation_20261030_close.xlsx'
    summary = build(TEMPLATE, output, day, 'close', full)
    verify_close_quotes(full, rows, day)
    verify_close_file(output, rows, full, day)
    assert summary['successful_prices'] == 132
    assert summary['missing'] == ['172670']
    assert '부분 누락 있음' in caption(day, 'close', summary, delayed=True)


def test_rate_limit_stops_without_request_retry():
    class Session:
        calls = 0
        def request(self, *args, **kwargs):
            self.calls += 1
            response = requests.Response(); response.status_code = 429
            return response
    client = MarketData.__new__(MarketData)
    client.session = Session()
    client.sleep = lambda _: pytest.fail('must not retry rate limit')
    with pytest.raises(DataError, match='rate limited'):
        client._request('GET', 'https://data-dbg.krx.co.kr/test')
    assert client.session.calls == 1


def test_kis_session_error_is_retried_only_twice():
    client = MarketData.__new__(MarketData)
    client.app_key = 'test-key'
    client.app_secret = 'test-secret'
    client.token = 'test-token'
    calls = []
    sleeps = []
    client.sleep = sleeps.append
    def request(*args, **kwargs):
        calls.append(1)
        return {'rt_cd': '1', 'msg_cd': 'OPSQ1002'} if len(calls) < 3 else {'rt_cd': '0'}
    client._request = request
    assert client.kis('/test', 'FHKST03010230', {}) == {'rt_cd': '0'}
    assert len(calls) == 3 and sleeps == [1, 2]


@pytest.mark.parametrize("started,cron,day,scheduled_at", [
    ("2026-12-10T20:30", SAME_DAY_RECOVERY_CRON, "2026-12-10", "2026-12-10T20:30"),
    ("2026-12-11T09:31", SAME_DAY_RECOVERY_CRON, "2026-12-10", "2026-12-10T20:30"),
    ("2026-12-11T08:37", PREVIOUS_CLOSE_CRON, "2026-12-10", "2026-12-11T08:37"),
    ("2026-12-12T08:37", PREVIOUS_CLOSE_CRON, "2026-12-11", "2026-12-12T08:37"),
    ("2026-12-12T21:00", SAME_DAY_RECOVERY_CRON, "2026-12-11", "2026-12-11T20:30"),
    ("2026-12-14T09:31", SAME_DAY_RECOVERY_CRON, None, None),
    ("2026-12-13T07:59", PREVIOUS_CLOSE_CRON, None, None),
])
def test_scheduled_close_selects_one_eligible_date(started, cron, day, scheduled_at):
    now = datetime.fromisoformat(started).replace(tzinfo=ZoneInfo("Asia/Seoul"))
    expected = None if day is None else (
        date.fromisoformat(day), datetime.fromisoformat(scheduled_at).replace(tzinfo=now.tzinfo))
    assert scheduled_close(now, cron) == expected


@pytest.mark.parametrize("started,cron,trade_date,status", [
    ("2026-10-30T20:30", SAME_DAY_RECOVERY_CRON, "2026-10-29", "stale_schedule_skipped"),
    ("2026-10-30T04:15", SAME_DAY_RECOVERY_CRON, "", "recovery_waiting_for_krx"),
    ("2026-10-30T16:37", "17,37 7 * * 1-5", "", "stale_schedule_skipped"),
    ("2026-11-01T20:30", SAME_DAY_RECOVERY_CRON, "", "stale_schedule_skipped"),
])
def test_ineligible_schedule_skips_before_market_or_ledger(monkeypatch, tmp_path, started, cron, trade_date, status):
    import valuation.run as run
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None): return cls.fromisoformat(started).replace(tzinfo=tz)
    monkeypatch.setattr(run, 'datetime', FrozenDateTime)
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'schedule')
    monkeypatch.setenv('SCHEDULE_CRON', cron)
    monkeypatch.setenv('TRADE_DATE', trade_date)
    monkeypatch.setenv('DRY_RUN', 'false')
    monkeypatch.setattr(run, 'MarketData', lambda: pytest.fail('no market access'))
    monkeypatch.setattr(run, 'Ledger', lambda: pytest.fail('no ledger access'))
    assert run.main(['--output-dir', str(tmp_path)]) == 0
    assert json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))["status"] == status


def test_live_delivery_requires_explicit_historical_date_and_close_time(monkeypatch):
    import valuation.run as run
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None): return cls(2026, 10, 30, 15, 0, tzinfo=tz)
    monkeypatch.setattr(run, 'datetime', FrozenDateTime)
    with pytest.raises(ValueError, match="historical"):
        run.verify_send_day(date(2026, 10, 29))
    run.verify_send_day(date(2026, 10, 29), allow_historical=True)
    with pytest.raises(ValueError, match='not been reached'):
        run.verify_send_day(date(2026, 10, 30))


def test_empty_krx_close_uses_calendar_once_to_skip_holiday(monkeypatch, tmp_path):
    import valuation.run as run
    calendar_calls = []
    class FakeMarket:
        def collect_verified_close(self, rows, day):
            raise KRXCloseEmpty('KRX confirmed close dataset empty or not yet published')
        def is_open(self, day):
            calendar_calls.append(day)
            return False
    monkeypatch.setattr(run, 'MarketData', FakeMarket)
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'workflow_dispatch')
    monkeypatch.setenv('DRY_RUN', 'true')
    assert run.main(['--trade-date', '2026-10-25', '--slot', 'close',
                     '--output-dir', str(tmp_path)]) == 0
    assert calendar_calls == [date(2026, 10, 25)]
    assert json.loads((tmp_path / 'run.json').read_text())['status'] == 'market_closed'


def test_empty_krx_on_open_day_fails_without_second_price_collection(monkeypatch, tmp_path):
    import valuation.run as run
    price_calls = []
    class FakeMarket:
        def collect_verified_close(self, rows, day):
            price_calls.append(day)
            raise KRXCloseEmpty('KRX confirmed close dataset empty or not yet published')
        def is_open(self, day): return True
    monkeypatch.setattr(run, 'MarketData', FakeMarket)
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'workflow_dispatch')
    monkeypatch.setenv('DRY_RUN', 'true')
    assert run.main(['--trade-date', '2026-10-30', '--slot', 'close',
                     '--output-dir', str(tmp_path)]) == 1
    assert price_calls == [date(2026, 10, 30)]
    assert 'empty or not yet published' in json.loads((tmp_path / 'run.json').read_text())['error']

@pytest.mark.parametrize("started,cron,expected_at,status,exit_code", [
    ("2026-11-03T20:30", SAME_DAY_RECOVERY_CRON, "2026-11-03T20:30", "sent", 0),
    ("2026-11-03T22:10", SAME_DAY_RECOVERY_CRON, "2026-11-03T20:30", "sent", 0),
    ("2026-11-04T09:31", SAME_DAY_RECOVERY_CRON, "2026-11-03T20:30", "sent", 0),
    ("2026-11-04T08:37", PREVIOUS_CLOSE_CRON, "2026-11-04T08:37", "sending", 1),
    ("2026-11-04T08:37", PREVIOUS_CLOSE_CRON, "2026-11-04T08:37", "market_closed", 0),
])
def test_recovery_checks_ledger_before_market_access(monkeypatch, tmp_path, started, cron, expected_at, status, exit_code):
    import valuation.run as run
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(started).replace(tzinfo=tz)
    class ExistingLedger:
        def read(self,key):
            assert key == "20261103_close"
            record = {"status": status}
            if status == "sent":
                record["sent_at"] = "2026-11-03T16:13:00+09:00"
            return record, "sha"
    monkeypatch.setattr(run,"datetime",FrozenDateTime)
    monkeypatch.setattr(run,"Ledger",ExistingLedger)
    monkeypatch.setattr(run,"MarketData",lambda: pytest.fail("No repeat market access"))
    monkeypatch.setattr(run,"Telegram",lambda **kwargs: pytest.fail("No repeat Telegram send"))
    monkeypatch.setenv("GITHUB_EVENT_NAME","schedule")
    monkeypatch.setenv("SCHEDULE_CRON",cron)
    monkeypatch.setenv("TRADE_DATE","")
    monkeypatch.setenv("DRY_RUN","false")
    monkeypatch.setenv("RESEND","false")
    monkeypatch.setenv("TEST_SEND","false")
    assert run.main(["--output-dir",str(tmp_path)]) == exit_code
    log = json.loads((tmp_path / "run.json").read_text())
    assert log["status"] == "duplicate_blocked"
    assert log["trade_date"] == "2026-11-03"
    assert log["ledger_status"] == status
    assert log["scheduled_for_kst"] == expected_at + ":00+09:00"
    assert log["schedule_delay_seconds"] == (
        datetime.fromisoformat(started) - datetime.fromisoformat(expected_at)).total_seconds()
    if status == "sent":
        assert log["prior_sent_at"] == "2026-11-03T16:13:00+09:00"


def test_same_day_run_parallelizes_market_and_consensus_and_cancels_on_market_error(monkeypatch, tmp_path):
    import threading
    from datetime import timedelta
    import valuation.run as run

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 14, 16, 0, 0, tzinfo=tz)

    barrier = threading.Barrier(2, timeout=2)
    seen_cancel = []

    class FakeMarket:
        def is_open(self, day):
            return True

        def collect_same_day_close(self, rows, day):
            barrier.wait()
            return {
                code: Quote(
                    10000 + i, 1_000_000, "KIS KRX(J) 15:30 분봉; KIS 상장주식수",
                    "15:30 KST 정규장 종가", "2026-12-14T16:00:00+09:00", trade_date=day.isoformat(),
                    volume=5000 + i, volume_source="KIS KRX(J) inquire-time-itemconclusion output2.acml_vol",
                    volume_basis="2026-12-14 15:30:19 KST 종가 체결",
                    volume_checked_at="2026-12-14T16:00:00+09:00", volume_evidence="ok",
                )
                for i, code in enumerate(rows)
            }

        def collect_verified_close(self, rows, day):
            return {
                code: Quote(
                    10000 + i, 1_000_000, "KRX stk_bydd_trd", "15:30 KST 정규장 종가",
                    "2026-12-14T16:00:00+09:00", trade_date=day.isoformat(),
                )
                for i, code in enumerate(rows)
            }

    def fake_consensus(rows, day, *, trend_codes=(), trend_period=None, cancel_event=None):
        assert cancel_event is not None and not cancel_event.is_set()
        barrier.wait()
        return {
            code: {
                "years": {
                    y: {
                        "basis": "연결", "month": "12",
                        "period": f"{y}.12({'A' if y == 2025 else 'E'})",
                        "net": 100.0, "op": 200.0, "net_total_yoy": 0.1, "op_yoy": 0.1, "roe": 0.1,
                    }
                    for y in range(2025, 2029)
                },
                "source": "FnGuide", "checked": "2026-12-14T16:00:01+09:00", "reason": "",
                **({"trend_reason": "시계열 표 확인 실패"} if code in trend_codes else {}),
            }
            for code in rows
        }

    monkeypatch.setattr(run, "datetime", FrozenDateTime)
    monkeypatch.setattr(run, "MarketData", FakeMarket)
    monkeypatch.setattr(run, "fetch_consensus", fake_consensus)
    monkeypatch.setattr(run, "prior_close", lambda market, rows, day:
        (day - timedelta(days=3), market.collect_verified_close(rows, day - timedelta(days=3))))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("TRADE_DATE", "2026-12-14")
    monkeypatch.setenv("DISPATCH_SOURCE", "manual")
    monkeypatch.setenv("SLOT", "close")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("VALUATION_CONSENSUS_TREND_CODES", "all")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "runner"))

    out_dir = tmp_path / "out1"
    assert run.main(["--output-dir", str(out_dir)]) == 0
    log = json.loads((out_dir / "run.json").read_text(encoding="utf-8"))
    assert log["status"] == "validated"
    assert log["prices_verified_at"] <= log["consensus_collected_at"] <= log["checked_at"]
    assert (out_dir / "valuation_20261214_close.xlsx").is_file()
    assert (tmp_path / "runner" / "valuation-private" / "valuation_20261214_close.xlsx").is_file()

    # Market failure sets cancel_event and waits for consensus thread cleanly
    class FailingMarket(FakeMarket):
        def collect_same_day_close(self, rows, day):
            raise DataError("market collection failed")

    def cancelling_consensus(rows, day, *, trend_codes=(), trend_period=None, cancel_event=None):
        seen_cancel.append(cancel_event)
        assert cancel_event.wait(timeout=2) is True
        raise DataError("FnGuide consensus collection cancelled")

    monkeypatch.setattr(run, "MarketData", FailingMarket)
    monkeypatch.setattr(run, "fetch_consensus", cancelling_consensus)
    out_dir2 = tmp_path / "out2"
    assert run.main(["--output-dir", str(out_dir2)]) == 1
    assert len(seen_cancel) == 1 and seen_cancel[0].is_set()
    log2 = json.loads((out_dir2 / "run.json").read_text(encoding="utf-8"))
    assert log2["status"] == "failed"
    assert log2["failure_stage"] == "market_data"


def test_kis_historical_close_uses_exact_1530_bar_and_optional_shares():
    from valuation.run import verify_close_quotes

    day = date(2026, 12, 14)
    client = MarketData.__new__(MarketData)
    sleeps = []
    share_calls = []
    client.sleep = sleeps.append

    def fake_minute(code, d, cutoff="113000"):
        assert d == day and cutoff == "153000"
        return ("153000", 225000) if code == "005930" else ("152900", 10000)

    def fake_shares(code):
        share_calls.append(code)
        return 5846278608

    client.minute = fake_minute
    client.current_shares = fake_shares
    quotes = client.collect_kis_historical_close(["005930", "172670"], day, include_shares=True)
    verify_close_quotes(quotes, ["005930", "172670"], day)
    assert quotes["005930"].price == 225000 and quotes["005930"].shares == 5846278608
    assert quotes["172670"].price is None and "15:30" in quotes["172670"].reason
    assert share_calls == ["005930"]
    assert sleeps == [0.2]

    # include_shares=False skips current_shares calls
    client.current_shares = lambda _: pytest.fail("should not query shares when include_shares=False")
    no_shares = client.collect_kis_historical_close(["005930"], day, include_shares=False)
    assert no_shares["005930"].price == 225000 and no_shares["005930"].shares is None

    # All stocks missing raises DataError
    client.minute = lambda *args, **kwargs: None
    with pytest.raises(DataError, match="failed for all stocks"):
        client.collect_kis_historical_close(["005930"], day, include_shares=True)


def test_historical_source_auto_falls_back_to_kis_and_kis_mode_skips_krx(monkeypatch, tmp_path):
    from datetime import timedelta
    import valuation.run as run
    from valuation.expanded import prior_close

    # 1) prior_close fallback in auto mode and direct KIS in kis mode
    class PriorMarket:
        krx_key = "krx-key"
        def __init__(self):
            self.krx_calls = 0
            self.kis_calls = []

        def is_open(self, day):
            return day.weekday() < 5

        def collect_verified_close(self, codes, day):
            self.krx_calls += 1
            raise DataError("KRX market request failed (ReadTimeout)")

        def collect_kis_historical_close(self, codes, day, *, include_shares=True):
            self.kis_calls.append((day, include_shares))
            return {
                code: Quote(
                    10000, None if not include_shares else 1_000_000,
                    "KIS KRX(J) 15:30 분봉; KIS 상장주식수", "15:30 KST 정규장 종가",
                    "2026-12-15T12:00:00+09:00", "" if include_shares else "생략", day.isoformat(),
                )
                for code in codes
            }

    monkeypatch.setenv("VALUATION_HISTORICAL_SOURCE", "auto")
    pm = PriorMarket()
    pday, pquotes = prior_close(pm, ["005930"], date(2026, 12, 15))
    assert pday == date(2026, 12, 14) and pquotes["005930"].price == 10000
    assert pm.krx_calls == 1 and pm.kis_calls == [(date(2026, 12, 14), False)]

    monkeypatch.setenv("VALUATION_HISTORICAL_SOURCE", "kis")
    pm2 = PriorMarket()
    pday2, _ = prior_close(pm2, ["005930"], date(2026, 12, 15))
    assert pday2 == date(2026, 12, 14)
    assert pm2.krx_calls == 0 and pm2.kis_calls == [(date(2026, 12, 14), False)]

    # 2) run.main() historical run in kis mode and auto fallback mode
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 15, 12, 0, 0, tzinfo=tz)

    class HistoricalMarket:
        krx_key = "krx-key"

        def is_open(self, day):
            return day.weekday() < 5

        def collect_verified_close(self, codes, day):
            raise DataError("KRX market request failed (ReadTimeout)")

        def collect_kis_historical_close(self, codes, day, *, include_shares=True):
            return {
                code: Quote(
                    10000 + i, 1_000_000 if include_shares else None,
                    "KIS KRX(J) 15:30 분봉; KIS 상장주식수", "15:30 KST 정규장 종가",
                    "2026-12-15T12:00:00+09:00", "" if include_shares else "생략", day.isoformat(),
                    volume_reason="과거 일별 거래량은 15:30 누적과 분리 검증 불가",
                )
                for i, code in enumerate(codes)
            }

    def fake_consensus(rows, day):
        return {
            code: {
                "years": {
                    y: {
                        "basis": "연결", "month": "12",
                        "period": f"{y}.12({'A' if y == 2025 else 'E'})",
                        "net": 100.0, "op": 200.0, "net_total_yoy": 0.1, "op_yoy": 0.1, "roe": 0.1,
                    }
                    for y in range(2025, 2029)
                },
                "source": "FnGuide", "checked": "2026-12-15T12:00:01+09:00", "reason": "",
            }
            for code in rows
        }

    monkeypatch.setattr(run, "datetime", FrozenDateTime)
    monkeypatch.setattr(run, "MarketData", HistoricalMarket)
    monkeypatch.setattr(run, "fetch_consensus", fake_consensus)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("TRADE_DATE", "2026-12-14")
    monkeypatch.setenv("DISPATCH_SOURCE", "manual")
    monkeypatch.setenv("SLOT", "close")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.delenv("VALUATION_CONSENSUS_TREND_CODES", raising=False)

    out_kis = tmp_path / "kis_mode"
    monkeypatch.setenv("VALUATION_HISTORICAL_SOURCE", "kis")
    assert run.main(["--output-dir", str(out_kis)]) == 0
    log_kis = json.loads((out_kis / "run.json").read_text(encoding="utf-8"))
    assert log_kis["status"] == "validated"
    assert log_kis["data_source"] == "KIS KRX(J) historical exact-date 15:30 minute close"

    out_auto = tmp_path / "auto_fallback"
    monkeypatch.setenv("VALUATION_HISTORICAL_SOURCE", "auto")
    assert run.main(["--output-dir", str(out_auto)]) == 0
    log_auto = json.loads((out_auto / "run.json").read_text(encoding="utf-8"))
    assert log_auto["status"] == "validated"
    assert log_auto["data_source"] == "KIS KRX(J) historical exact-date 15:30 minute close (KRX error fallback)"


def test_data_go_kr_close_collection_and_auto_fallback(monkeypatch, tmp_path):
    import valuation.run as run
    from valuation.expanded import prior_close
    from valuation.run import verify_close_quotes

    day = date(2026, 12, 14)
    client = MarketData.__new__(MarketData)
    client.data_go_kr_key = "decoded-key"
    requests_seen = []

    def fake_request(method, url, *, headers=None, params=None, json=None):
        requests_seen.append((method, url, params))
        if params["pageNo"] == 1:
            return {
                "response": {
                    "header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
                    "body": {
                        "numOfRows": 3000, "pageNo": 1, "totalCount": 3,
                        "items": {"item": [
                            {"basDt": "20261214", "srtnCd": "A005930", "mrktCtg": "KOSPI",
                             "clpr": "225000", "lstgStCnt": "5846278608"},
                            {"basDt": "20261214", "srtnCd": "999999", "mrktCtg": "KONEX",
                             "clpr": "1000", "lstgStCnt": "1000"},
                        ]},
                    },
                }
            }
        return {
            "response": {
                "header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
                "body": {
                    "numOfRows": 3000, "pageNo": 2, "totalCount": 3,
                    "items": {"item": {
                        "basDt": "20261214", "srtnCd": "000660", "mrktCtg": "KOSDAQ",
                        "clpr": "198000", "lstgStcnt": "728002365",
                    }},
                },
            }
        }

    client._request = fake_request
    quotes = client.collect_data_go_kr_close(["005930", "000660"], day)
    verify_close_quotes(quotes, ["005930", "000660"], day)
    assert quotes["005930"].price == 225000 and quotes["005930"].shares == 5846278608
    assert quotes["000660"].price == 198000 and quotes["000660"].shares == 728002365
    assert quotes["005930"].source == "공공데이터포털 getStockPriceInfo"
    assert len(requests_seen) == 2

    # Chain: KRX error -> data.go.kr success; and KRX error + data.go.kr empty -> KIS fallback
    class ChainMarket:
        krx_key = "krx"
        data_go_kr_key = "dgk"
        def __init__(self, dgk_empty=False):
            self.dgk_empty = dgk_empty
            self.calls = []

        def is_open(self, d):
            return d.weekday() < 5

        def collect_verified_close(self, codes, d):
            self.calls.append("krx")
            raise DataError("KRX timeout")

        def collect_data_go_kr_close(self, codes, d):
            self.calls.append("data_go_kr")
            if self.dgk_empty:
                raise KRXCloseEmpty("not yet published")
            return {c: Quote(10000, 1_000_000, "공공데이터포털 getStockPriceInfo",
                              "15:30 KST 정규장 종가", "test", trade_date=d.isoformat()) for c in codes}

        def collect_kis_historical_close(self, codes, d, *, include_shares=True):
            self.calls.append("kis")
            return {c: Quote(10000, 1_000_000 if include_shares else None,
                              "KIS KRX(J) 15:30 분봉; KIS 상장주식수", "15:30 KST 정규장 종가",
                              "test", "" if include_shares else "생략", d.isoformat()) for c in codes}

    monkeypatch.setenv("VALUATION_HISTORICAL_SOURCE", "auto")
    m1 = ChainMarket(dgk_empty=False)
    prior_close(m1, ["005930"], date(2026, 12, 15))
    assert m1.calls == ["krx", "data_go_kr"]

    m2 = ChainMarket(dgk_empty=True)
    prior_close(m2, ["005930"], date(2026, 12, 15))
    assert m2.calls == ["krx", "data_go_kr", "kis"]

    # run.main() auto fallback to data.go.kr
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 15, 14, 0, 0, tzinfo=tz)

    monkeypatch.setattr(run, "datetime", FrozenDateTime)
    monkeypatch.setattr(run, "MarketData", lambda: ChainMarket(dgk_empty=False))
    monkeypatch.setattr(run, "fetch_consensus", lambda rows, d: {
        c: {"years": {y: {"basis": "연결", "month": "12",
                          "period": f"{y}.12({'A' if y == 2025 else 'E'})",
                          "net": 100.0, "op": 200.0, "net_total_yoy": 0.1, "op_yoy": 0.1, "roe": 0.1}
                      for y in range(2025, 2029)},
            "source": "FnGuide", "checked": "test", "reason": ""} for c in rows
    })
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("TRADE_DATE", "2026-12-14")
    monkeypatch.setenv("DISPATCH_SOURCE", "manual")
    monkeypatch.setenv("SLOT", "close")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.delenv("VALUATION_CONSENSUS_TREND_CODES", raising=False)

    out_dgk = tmp_path / "auto_dgk"
    assert run.main(["--output-dir", str(out_dgk)]) == 0
    log_dgk = json.loads((out_dgk / "run.json").read_text(encoding="utf-8"))
    assert log_dgk["status"] == "validated"
    assert log_dgk["data_source"] == "data.go.kr confirmed daily close (KRX fallback)"
