"""Generate the overseas valuation report and deliver it once per KST day."""

import json
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path

from valuation.api import DataError as KisError
from valuation.delivery import DeliveryError, DuplicateDelivery, Ledger, Telegram

from .consensus import read_feed
from .data import KST, DataError, Stock, sessions
from .kis import collect_prices, select_stocks
from .report import build


def manifest():
    path = Path(__file__).with_name("universe.json")
    payload = json.loads(path.read_text(encoding="utf-8"))
    stocks = [Stock(*value) for value in payload["stocks"]]
    mapping = payload["mapping"]
    symbols = {stock.symbol for stock in stocks}
    raw_rows = {(row[4],row[5]) for row in mapping}
    if (len(stocks)!=394 or len(symbols)!=len(stocks) or len(raw_rows)!=833
            or len(mapping)!=len(raw_rows) or {row[1] for row in mapping if row[2]=="포함"}!=symbols):
        raise DataError("승인 종목·원본 목록 대사 실패")
    return stocks, mapping


def prior_workday(day):
    result = day - timedelta(days=1)
    while result.weekday() >= 5:
        result -= timedelta(days=1)
    return result


def report_cutoff(day):
    return datetime.combine(day,time(16,25),KST)


def log(path, state):
    path.write_text(json.dumps(state,ensure_ascii=False,indent=2),encoding="utf-8")


def load_forecasts(day, universe, now, state):
    url = os.getenv("OVERSEAS_CONSENSUS_URL")
    if not url:
        state["consensus_status"] = "not_configured"
        return {}
    try:
        forecasts = read_feed(url, os.getenv("OVERSEAS_CONSENSUS_TOKEN"), day, universe, now=now)
    except DataError as exc:
        state.update(consensus_status="unverified", consensus_reason=str(exc))
        return {}
    state["consensus_status"] = "feed_verified"
    return forecasts


def run():
    output = Path(os.getenv("OUTPUT_DIR","overseas-output"))
    output.mkdir(parents=True,exist_ok=True)
    status = output/"run.json"
    now = datetime.now(KST)
    raw_day = os.getenv("REPORT_DATE") or now.date().isoformat()
    scheduled = os.getenv("GITHUB_EVENT_NAME") == "schedule"
    dry_run = not scheduled and os.getenv("DRY_RUN","true") != "false"
    test_send = not scheduled and os.getenv("TEST_SEND","true") != "false"
    resend = not scheduled and os.getenv("RESEND","false") == "true"
    state = {"report_date":raw_day,"dry_run":dry_run,"status":"started","price_source":"KIS"}
    telegram = None
    claimed = False
    try:
        day = date.fromisoformat(raw_day)
        cutoff = report_cutoff(day)
        state["cutoff_kst"] = cutoff.isoformat()
        if cutoff > now:
            raise DataError("시세 기준시각 16:25 KST 전")
        if scheduled and day.weekday() >= 5:
            state["status"] = "outside_schedule_day"
            return
        universe, mapping = manifest()
        stocks = select_stocks(universe, "us_japan")
        symbols = {stock.symbol for stock in stocks}
        mapping = [row for row in mapping if row[1] in symbols]
        key = f"overseas_{day:%Y%m%d}" + ("_test" if test_send else "")
        preceding_cutoff = report_cutoff(prior_workday(day))
        markets = sorted({stock.nation for stock in stocks})
        dates = {market:sessions(market,cutoff) for market in markets}
        if scheduled and all(pair[0]==sessions(market,preceding_cutoff)[0] for market,pair in dates.items()):
            state["status"] = "no_new_market_session"
            return
        state["local_sessions"] = {market:pair[0].isoformat() for market,pair in dates.items()}
        if not dry_run:
            if not os.getenv("TELEGRAM_OVERSEAS_CHAT_ID") and scheduled:
                state.update(status="awaiting_private_telegram", reason="TELEGRAM_OVERSEAS_CHAT_ID 미설정")
                return
            target = Telegram(private=True)
            target.check_permission()
            telegram = target
            ledger = Ledger()
            ledger.ensure_branch()
            previous, _ = ledger.read(key)
            if previous and not resend:
                state["status"] = "already_" + previous["status"]
                return
        data, multiples = collect_prices(stocks, dates, cutoff.date() == now.date(), state)
        forecasts = load_forecasts(day, {stock.symbol for stock in universe}, now, state)
        for symbol, item in data.items():
            item.forecasts = forecasts.get(symbol, {})
        fy27 = [item.forecasts[2027] for item in data.values()
                if 2027 in item.forecasts and not item.forecasts[2027].actual]
        net_count = sum(estimate.net is not None for estimate in fy27)
        op_count = sum(estimate.ebit is not None and estimate.operating_metric == "operating_income"
                       for estimate in fy27)
        report_dir = Path(os.getenv("REPORT_OUTPUT_DIR") or output)
        report_dir.mkdir(parents=True, exist_ok=True)
        file = report_dir/f"overseas_valuation_{day:%Y%m%d}.xlsx"
        build(file,stocks,mapping,data,cutoff,kis_multiples=multiples)
        no_price = [code for code,item in data.items() if item.close is None]
        missing_volume = sum(item.volume is None for item in data.values())
        state.update(status="verified", file=file.name, missing_prices=len(no_price),
                     fy27_forecasts=len(fy27), fy27_net_income=net_count, fy27_operating_income=op_count)
        if dry_run:
            return
        extra = f"\n종가 미확인: {', '.join(no_price[:12])}" if no_price else ""
        if len(no_price)>12:
            extra += f" 외 {len(no_price)-12}개"
        if not fy27:
            label = "[FY27 전망 미확인] "
        elif no_price or missing_volume or min(net_count, op_count) < len(data):
            label = "[부분 누락] "
        else:
            label = ""
        confirmed = len(data) - len(no_price)
        caption = (f"{'[테스트] ' if test_send else ''}{label}미국·일본 밸류에이션 {day.isoformat()}\n"
                   f"16:25 KST 기준 최근 완료 정규장 · KIS\n"
                   f"종가 {confirmed}/{len(data)} · 거래량 미확인 {missing_volume}\n"
                   f"FY27 순이익 {net_count}/{len(data)} · 영업이익 {op_count}/{len(data)}{extra}")
        claim = ledger.claim(key,force=resend)
        claimed = True
        message_id = telegram.send_document(file,caption)
        ledger.complete(key,claim,message_id)
        state.update(status="sent",sent_at=datetime.now(KST).isoformat())
    except DuplicateDelivery as exc:
        state["status"] = "already_" + exc.status
    except Exception as exc:
        reason = str(exc) if isinstance(exc,(DataError,KisError,DeliveryError)) else type(exc).__name__
        state.update(status="delivery_uncertain" if claimed else "failed",reason=reason)
        # Do not include HTTP response bodies, API request URLs with keys or tracebacks in public logs.
        if telegram is not None:
            try:
                telegram.send_failure(raw_day,"해외주식",reason,uncertain=claimed)
            except DeliveryError:
                state["failure_notice"] = "전송 실패"
        raise SystemExit(reason) from None
    finally:
        log(status,state)
        print(json.dumps(state, ensure_ascii=False))


if __name__ == "__main__":
    run()
