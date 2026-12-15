"""One dated valuation run; safe to invoke from workflow_dispatch or schedule."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import os
import sys
import threading
from datetime import date, datetime, time as clock_time, timedelta
from pathlib import Path

from openpyxl import load_workbook

from .api import DataError, KRXCloseEmpty, KST, MarketData, Quote
from .delivery import DeliveryError, DuplicateDelivery, Ledger, Telegram
from .workbook import MAIN, RAW, build, records
from .expanded import build_expanded, historical_source_mode, prior_close
from .consensus import fetch_consensus
from .consensus_trend import period_parameter, selected_codes

TEMPLATE = Path(__file__).parent / "template" / "valuation_universe_149.xlsx"
PREVIOUS_CLOSE_CRON = "37 23 * * 1-5"
SAME_DAY_RECOVERY_CRON = "30 11 * * 1-5"
SCHEDULES = {
    SAME_DAY_RECOVERY_CRON: clock_time(20, 30),
    PREVIOUS_CLOSE_CRON: clock_time(8, 37),
}
HISTORICAL_KRX_FROM = clock_time(8)
DELIVERY_DEADLINE = clock_time(21)


def flag(value):
    return str(value).lower() in ("true", "1", "yes")


def scheduled_close(now, cron):
    trigger = SCHEDULES.get(cron)
    if trigger is None:
        return None
    scheduled_at = datetime.combine(now.date(), trigger, tzinfo=KST)
    if now < scheduled_at or (cron != PREVIOUS_CLOSE_CRON and now.weekday() >= 5):
        scheduled_at -= timedelta(days=1)
    day = scheduled_at.date()
    if cron == PREVIOUS_CLOSE_CRON:
        day -= timedelta(days=1)
    if day.weekday() >= 5 or (now.date() - day).days > 1:
        return None
    return day, scheduled_at


def argument_parser():
    parser = argparse.ArgumentParser()
    default_day = datetime.now(KST).date()
    slot = "close" if os.getenv("GITHUB_EVENT_NAME") == "schedule" else os.getenv("SLOT", "")
    parser.add_argument("--trade-date", default=os.getenv("TRADE_DATE") or default_day.isoformat())
    parser.add_argument("--slot", choices=("close",), default=slot or "close")
    parser.add_argument("--dry-run", action="store_true", default=flag(os.getenv("DRY_RUN", "false")))
    parser.add_argument("--test-send", action="store_true", default=flag(os.getenv("TEST_SEND", "false")))
    parser.add_argument("--resend", action="store_true", default=flag(os.getenv("RESEND", "false")))
    parser.add_argument("--fixture-template-prices", action="store_true")
    parser.add_argument("--output-dir", default=os.getenv("OUTPUT_DIR", "valuation-output"))
    parser.add_argument("--consensus-trend-codes", default=os.getenv("VALUATION_CONSENSUS_TREND_CODES", ""))
    parser.add_argument("--consensus-trend-period", default=os.getenv("VALUATION_CONSENSUS_TREND_PERIOD", ""))
    return parser


def enforce_time(day, slot, now):
    if day > now.date():
        raise ValueError("future trade date is not allowed")
    if day == now.date():
        threshold = clock_time(11, 35) if slot == "1130" else clock_time(15, 2) if slot == "1500" else clock_time(15, 40)
        if now.time() < threshold:
            raise ValueError("price basis time has not been reached")


def fixture_quotes(workbook, rows):
    raw = workbook["원자료"]
    stamp = datetime.now(KST).isoformat(timespec="seconds")
    return {code: Quote(raw.cell(row, 9).value, raw.cell(row, 10).value,
                        "테스트: 첨부 템플릿 기존 값 (실시간 검증 아님)",
                        "테스트 자료", stamp) for code, row in rows.items()}


def caption(day, slot, summary, test=False, delayed=False):
    missing = summary["missing"]
    trend = summary.get("consensus_trend")
    trend_status = f"\n컨센서스 시계열 확인: {trend['verified']}/{trend['selected']}종목" if trend else ""
    suffix = ("없음" if not missing else ", ".join(missing[:12]) +
              (f" 외 {len(missing)-12}종목" if len(missing) > 12 else ""))
    return (f"{'[테스트] ' if test else ''}{'[지연 전송] ' if delayed else ''}2027 밸류에이션 {day.isoformat()}\n"
            f"가격 기준: {'11:30 KST 또는 그 이전 KRX 정규장 마지막 분봉(개별 실제시각은 원자료)' if slot == '1130' else '15:00 KST 또는 그 이전 KRX 정규장 마지막 분봉(개별 실제시각은 원자료)' if slot == '1500' else '15:30 KST KRX 정규장 종가'}\n"
            f"가격·주식수 확인: {summary['successful_prices']}/{summary['total_stocks']}종목\n"
            f"26~28E 확장 밸류에이션 · 27E PER/POR 미산출: {len(summary['uncomputed_per'])}/{len(summary['uncomputed_por'])}종목\n"
            f"{'부분 누락 있음 — ' if missing else ''}가격·주식수 미확인: {suffix}\n"
            f"정규장 거래량 미확인: {len(summary.get('missing_volume', []))}종목{trend_status}")


def write_log(folder, name, data):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def verify_close_quotes(quotes, codes, day):
    if set(quotes) != set(codes):
        raise DataError("close verification failed: stock universe mismatch")
    for q in quotes.values():
        if (q.trade_date != day.isoformat()
                or q.source not in ("KRX stk_bydd_trd", "KRX ksq_bydd_trd",
                                    "공공데이터포털 getStockPriceInfo",
                                    "KIS KRX(J) 15:30 분봉; KIS 상장주식수")
                or (q.price is not None and q.price <= 0)
                or (q.shares is not None and q.shares <= 0)
                or (q.price is not None and q.basis != "15:30 KST 정규장 종가")
                or (q.price is None and q.basis)
                or ((q.price is None or q.shares is None) and not q.reason)):
            raise DataError("close verification failed: date, session, source or value mismatch")


def verify_close_file(path, rows, quotes, day):
    workbook = load_workbook(path, data_only=True)
    try:
        raw = workbook[RAW]
        if (not str(workbook[MAIN]["A3"].value).startswith(day.isoformat())
                or not str(raw["A4"].value).startswith(day.isoformat())):
            raise DataError("workbook trade date mismatch")
        for code, row in rows.items():
            q = quotes[code]
            if (str(raw.cell(row, 2).value) != code
                    or raw.cell(row, 9).value != (q.price if q.price is not None else "미확인")
                    or raw.cell(row, 10).value != (q.shares if q.shares is not None else "미확인")
                    or raw.cell(row, 25).value != q.source
                    or raw.cell(row, 26).value != (q.basis or "미확인")):
                raise DataError("workbook close evidence mismatch")
    finally:
        workbook.close()


def verify_send_day(day, *, allow_historical=False):
    now = datetime.now(KST)
    if day > now.date():
        raise ValueError("live delivery cannot use a future KST trade date")
    if day < now.date() and not allow_historical:
        raise ValueError("historical delivery requires an explicit manual trade date or scheduled close run")
    if day == now.date():
        enforce_time(day, "close", now)


def _invoke_consensus(rows, day, trend_codes, trend_period, cancel_event):
    params = inspect.signature(fetch_consensus).parameters
    kwargs = {}
    if trend_codes:
        kwargs["trend_codes"] = trend_codes
        kwargs["trend_period"] = trend_period
    if "cancel_event" in params:
        kwargs["cancel_event"] = cancel_event
    return fetch_consensus(rows, day, **kwargs)


def main(argv=None):
    args = argument_parser().parse_args(argv)
    folder = Path(args.output_dir)
    event = os.getenv("GITHUB_EVENT_NAME")
    scheduled = event == "schedule"
    apps_script = event == "workflow_dispatch" and os.getenv("DISPATCH_SOURCE") == "apps_script"
    schedule_cron = os.getenv("SCHEDULE_CRON", "")
    log = {"trade_date": args.trade_date, "slot": args.slot,
           "dry_run": args.dry_run, "test_send": args.test_send,
           "fixture": args.fixture_template_prices,
           "started_at": datetime.now(KST).isoformat(timespec="seconds")}
    runner_started = os.getenv("VALUATION_RUNNER_STARTED_AT")
    if runner_started:
        log["runner_started_at"] = runner_started
    if scheduled:
        log["schedule_cron"] = schedule_cron
    if apps_script:
        log["dispatch_source"] = "apps_script"
    claimed = False
    ledger = None
    stage = "preflight"
    try:
        if args.slot != "close":
            raise ValueError("only the KRX regular-session close slot is allowed")
        if args.fixture_template_prices and not args.dry_run:
            raise ValueError("fixture prices are allowed only in dry-run")
        if args.resend and (args.dry_run or event != "workflow_dispatch" or apps_script):
            raise ValueError("resend requires an explicit manual send run")
        if apps_script and not os.getenv("TRADE_DATE", "").strip():
            raise ValueError("Apps Script dispatch requires an explicit KST trade date")
        day = date.fromisoformat(args.trade_date)
        now = datetime.now(KST)
        if scheduled:
            target = scheduled_close(now, schedule_cron)
            if target is None or day != now.date():
                log.update({"status": "stale_schedule_skipped",
                            "skip_reason": "유효한 당일 또는 전일 종가 예약 없음"})
                write_log(folder, "run.json", log)
                print(json.dumps(log, ensure_ascii=False))
                return 0
            day, expected = target
            log.update({"trade_date": day.isoformat(), "scheduled_for_kst": expected.isoformat(),
                        "schedule_delay_seconds": int((now - expected).total_seconds())})
        if scheduled or apps_script:
            previous_close = day < now.date()
            log["previous_close_recovery"] = previous_close
            if apps_script and (now.date() - day).days > 1:
                log.update({"status": "stale_schedule_skipped",
                            "skip_reason": "Apps Script가 지정한 거래일이 전일보다 이전"})
                write_log(folder, "run.json", log)
                print(json.dumps(log, ensure_ascii=False))
                return 0
            if previous_close and now.time() < HISTORICAL_KRX_FROM:
                log.update({"status": "recovery_waiting_for_krx",
                            "skip_reason": "KRX 전일 자료 조회 시간 전. 08:37 복구 예약에서 확인"})
                write_log(folder, "run.json", log)
                print(json.dumps(log, ensure_ascii=False))
                return 0
        deadline = datetime.combine(day, DELIVERY_DEADLINE, tzinfo=KST)
        log["delivery_deadline_kst"] = deadline.isoformat()
        allow_historical = scheduled or (
            event == "workflow_dispatch"
            and bool(os.getenv("TRADE_DATE", "").strip()))
        if not args.dry_run:
            verify_send_day(day, allow_historical=allow_historical)
        if not args.fixture_template_prices:
            enforce_time(day, args.slot, now)
        key = f"{day:%Y%m%d}_{args.slot}" + ("_expanded_test" if args.test_send and not args.dry_run else "")
        log["ledger_key"] = key
        if not args.dry_run and not args.resend:
            ledger = Ledger()
            previous, _ = ledger.read(key)
            if previous:
                if previous.get("sent_at"):
                    log["prior_sent_at"] = previous["sent_at"]
                raise DuplicateDelivery(previous["status"])
        stage = "market_data"
        template, rows = records(TEMPLATE)
        trend_codes = selected_codes(args.consensus_trend_codes, rows)
        trend_period = period_parameter(args.consensus_trend_period) if args.consensus_trend_period else None
        if trend_codes and (day != now.date() or args.fixture_template_prices):
            log["consensus_trend_status"] = "skipped_noncurrent_report"
            trend_codes = ()
        # Keep the enriched workbook in runner temp for private delivery. The
        # public artifact retains the original report and sanitized run log.
        runner_temp = os.getenv("RUNNER_TEMP")
        report_dir = Path(runner_temp) / "valuation-private" if trend_codes and runner_temp else folder
        out = report_dir / f"valuation_{day:%Y%m%d}_{args.slot}.xlsx"
        public_target = folder / out.name if report_dir != folder else None
        consensus_future = None
        cancel_event = None
        pool = None
        try:
            if args.fixture_template_prices:
                quotes = fixture_quotes(template, rows)
            else:
                market = MarketData()
                historical_source = historical_source_mode()
                if day == now.date():
                    is_open = market.is_open(day)
                    if is_open:
                        cancel_event = threading.Event()
                        pool = ThreadPoolExecutor(max_workers=1)
                        consensus_future = pool.submit(
                            _invoke_consensus, rows, day, trend_codes, trend_period, cancel_event
                        )
                        quotes = market.collect_same_day_close(rows, day)
                        log["data_source"] = "KIS KRX(J) exact-date 15:30 minute close"
                else:
                    if historical_source == "kis" and hasattr(market, "collect_kis_historical_close"):
                        is_open = market.is_open(day)
                        if is_open:
                            quotes = market.collect_kis_historical_close(rows, day)
                            log["data_source"] = "KIS KRX(J) historical exact-date 15:30 minute close"
                    elif historical_source == "data_go_kr":
                        try:
                            quotes = market.collect_data_go_kr_close(rows, day)
                            is_open = True
                            log["data_source"] = "data.go.kr confirmed daily close"
                        except KRXCloseEmpty:
                            is_open = market.is_open(day)
                            if is_open:
                                raise
                    elif historical_source == "krx":
                        try:
                            quotes = market.collect_verified_close(rows, day)
                            is_open = True
                            log["data_source"] = "KRX market-wide confirmed daily close"
                        except KRXCloseEmpty:
                            is_open = market.is_open(day)
                            if is_open:
                                raise
                    else:
                        quotes = None
                        is_open = None
                        last_error = None
                        if getattr(market, "krx_key", True):
                            try:
                                quotes = market.collect_verified_close(rows, day)
                                is_open = True
                                log["data_source"] = "KRX market-wide confirmed daily close"
                            except DataError as exc:
                                last_error = exc
                        if quotes is None:
                            is_open = market.is_open(day)
                            if is_open:
                                if getattr(market, "data_go_kr_key", "") and hasattr(market, "collect_data_go_kr_close"):
                                    try:
                                        quotes = market.collect_data_go_kr_close(rows, day)
                                        log["data_source"] = "data.go.kr confirmed daily close (KRX fallback)"
                                    except DataError as exc:
                                        last_error = exc
                                if quotes is None:
                                    if hasattr(market, "collect_kis_historical_close"):
                                        quotes = market.collect_kis_historical_close(rows, day)
                                        suffix = "KRX empty fallback" if isinstance(last_error, KRXCloseEmpty) else "KRX error fallback"
                                        log["data_source"] = f"KIS KRX(J) historical exact-date 15:30 minute close ({suffix})"
                                    elif last_error is not None:
                                        raise last_error
                                    else:
                                        raise DataError("historical close source unavailable")
                if not is_open:
                    if not args.dry_run:
                        ledger = ledger or Ledger()
                        ledger.ensure_branch()
                        previous, sha = ledger.read(key)
                        if not previous:
                            ledger.write(key, {"status": "market_closed", "trade_date": day.isoformat()}, sha)
                    log["status"] = "market_closed"
                    write_log(folder, "run.json", log)
                    print("KRX market closed; skipped")
                    return 0
                verify_close_quotes(quotes, rows, day)
                log["prices_verified_at"] = datetime.now(KST).isoformat(timespec="seconds")
                log["price_verification"] = {"trade_date": day.isoformat(),
                                             "basis": "15:30 KST 정규장 종가",
                                             "verified_stocks": sum(q.price is not None and q.shares is not None
                                                                    for q in quotes.values()), "passed": True}
            if args.fixture_template_prices:
                summary = build(TEMPLATE, out, day, args.slot, quotes, test=True)
            else:
                previous_day, previous = prior_close(market, rows, day)
                stage = "consensus"
                if consensus_future is not None:
                    consensus = consensus_future.result()
                else:
                    consensus = _invoke_consensus(rows, day, trend_codes, trend_period, None)
                log["consensus_collected_at"] = datetime.now(KST).isoformat(timespec="seconds")
                stage = "workbook"
                if "public_output" in inspect.signature(build_expanded).parameters:
                    summary = build_expanded(
                        TEMPLATE, out, day, quotes, previous_day, previous, consensus,
                        public_output=public_target,
                    )
                else:
                    summary = build_expanded(TEMPLATE, out, day, quotes, previous_day, previous, consensus)
                    if public_target is not None:
                        build_expanded(TEMPLATE, public_target, day, quotes, previous_day, previous,
                                       consensus, include_trends=False)
        finally:
            if cancel_event is not None:
                cancel_event.set()
            if pool is not None:
                pool.shutdown(wait=True)
        stage = "workbook"
        if not args.dry_run:
            verify_close_quotes(quotes, rows, day)
            verify_close_file(out, rows, quotes, day)
            if public_target is not None:
                verify_close_file(public_target, rows, quotes, day)
        log.update({"status": "validated", "file": out.name, **summary,
                    "checked_at": datetime.now(KST).isoformat(timespec="seconds")})
        if not args.dry_run and not args.test_send:
            log["archive_ready"] = True
        write_log(folder, "run.json", log)
        if args.dry_run:
            print(json.dumps(log, ensure_ascii=False))
            return 0
        stage = "telegram"
        verify_send_day(day, allow_historical=allow_historical)
        telegram = Telegram(private=True)
        telegram.check_permission()
        ledger = ledger or Ledger()
        claim = ledger.claim(key, force=args.resend)
        claimed = True
        verify_send_day(day, allow_historical=allow_historical)
        send_started = datetime.now(KST)
        log["send_started_at"] = send_started.isoformat(timespec="seconds")
        message_id = telegram.send_document(out, caption(
            day, args.slot, summary, args.test_send,
            delayed=send_started > deadline))
        sent_at = datetime.now(KST)
        log.update({"telegram_message_id": message_id,
                    "sent_at": sent_at.isoformat(timespec="seconds"),
                    "delivery_deadline_met": sent_at <= deadline})
        stage = "delivery_ledger"
        ledger.complete(key, claim, message_id)
        log["status"] = "sent"
        write_log(folder, "run.json", log)
        print(json.dumps(log, ensure_ascii=False))
        return 0
    except DuplicateDelivery as exc:
        log.update({"status": "duplicate_blocked", "ledger_status": exc.status})
        write_log(folder, "run.json", log)
        print(json.dumps(log, ensure_ascii=False))
        return 0 if exc.status in ("sent", "market_closed") else 1
    except (ValueError, DataError, DeliveryError, OSError) as exc:
        # Error classes/messages are intentionally narrow. Do not log request URLs or tokens.
        reason = str(exc)
        log.update({"status": "failed", "failure_stage": stage, "error": reason})
        write_log(folder, "run.json", log)
        if not args.dry_run and not args.fixture_template_prices:
            try:
                telegram = Telegram(private=True)
                telegram.check_permission()
                telegram.send_failure(log["trade_date"], args.slot, reason, uncertain=claimed)
            except DeliveryError:
                pass
        print(json.dumps(log, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
