"""Generate the overseas valuation report and deliver it once per KST day."""

import json
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path

from valuation.delivery import DeliveryError, DuplicateDelivery, Ledger, Telegram

from .consensus import read_feed
from .data import KST, DataError, Fmp, Stock, sessions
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
    state = {"report_date":raw_day,"dry_run":dry_run,"status":"started"}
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
        key_fmp = os.getenv("FMP_API_KEY")
        if not key_fmp and scheduled:
            state.update(status="awaiting_data_connection",reason="FMP_API_KEY 미설정")
            print(state["reason"])
            return
        stocks, mapping = manifest()
        key = f"overseas_{day:%Y%m%d}" + ("_test" if test_send else "")
        preceding_cutoff = report_cutoff(prior_workday(day))
        markets = sorted({stock.nation for stock in stocks})
        dates = {market:sessions(market,cutoff)[0] for market in markets}
        if scheduled and all(value==sessions(market,preceding_cutoff)[0] for market,value in dates.items()):
            state["status"] = "no_new_market_session"
            return
        state["local_sessions"] = {key:value.isoformat() for key,value in dates.items()}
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
        feed_url = os.getenv("OVERSEAS_CONSENSUS_URL")
        client = Fmp(key_fmp)
        if feed_url:
            forecasts = read_feed(feed_url, os.getenv("OVERSEAS_CONSENSUS_TOKEN"), day,
                                  {stock.symbol for stock in stocks}, now=now)
            if not any(2027 in rows and not rows[2027].actual for rows in forecasts.values()):
                raise DataError("해외 컨센서스 피드 FY27 전망 전체 미확인")
            state["forecast_mode"] = "authorized_feed"
            data = {}
            for stock in stocks:
                item = client.fetch(stock, cutoff, include_forecasts=False)
                item.forecasts = forecasts.get(stock.symbol, {})
                data[stock.symbol] = item
        else:
            data = {stock.symbol:client.fetch(stock,cutoff) for stock in stocks}
        confirmed = sum(item.close is not None for item in data.values())
        with_fy27 = sum(2027 in item.forecasts and not item.forecasts[2027].actual for item in data.values())
        if confirmed==0 or with_fy27==0:
            raise DataError("유효한 종가 또는 FY27 전망이 전체 미확인")
        report_dir = Path(os.getenv("REPORT_OUTPUT_DIR") or output)
        report_dir.mkdir(parents=True, exist_ok=True)
        file = report_dir/f"overseas_valuation_{day:%Y%m%d}.xlsx"
        build(file,stocks,mapping,data,cutoff)
        no_price = [code for code,item in data.items() if item.close is None]
        missing_volume = sum(item.volume is None for item in data.values())
        state.update(status="verified", file=file.name, rows=len(data), confirmed_closes=confirmed,
                     missing_prices=len(no_price), missing_volumes=missing_volume, fy27_forecasts=with_fy27)
        if dry_run:
            return
        extra = f"\n종가 미확인: {', '.join(no_price[:12])}" if no_price else ""
        if len(no_price)>12:
            extra += f" 외 {len(no_price)-12}개"
        partial = "[부분 누락] " if no_price or missing_volume or with_fy27<len(data) else ""
        caption = (f"{'[테스트] ' if test_send else ''}{partial}해외주식 밸류에이션 {day.isoformat()}\n"
                   f"16:25 KST 기준 시장별 최근 완료 정규장\n"
                   f"종가 {confirmed}/{len(data)} · 거래량 미확인 {missing_volume} · FY27 전망 {with_fy27}{extra}")
        claim = ledger.claim(key,force=resend)
        claimed = True
        message_id = telegram.send_document(file,caption)
        ledger.complete(key,claim,message_id)
        state.update(status="sent",sent_at=datetime.now(KST).isoformat())
    except DuplicateDelivery as exc:
        state["status"] = "already_" + exc.status
    except Exception as exc:
        reason = str(exc) if isinstance(exc,(DataError,DeliveryError)) else type(exc).__name__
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
        print(state["status"])


if __name__ == "__main__":
    run()
