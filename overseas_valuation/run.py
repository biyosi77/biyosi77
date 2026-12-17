"""Generate the overseas valuation report and deliver it once per KST day."""

import json
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path

from valuation.api import DataError as KisError
from valuation.delivery import DeliveryError, DuplicateDelivery, Ledger, Telegram

from .consensus import read_feed
from .data import KST, DataError, Stock, sessions
from .free_consensus import collect_free_consensus, collect_yahoo_dryrun_prices
from .kis import collect_prices, select_stocks
from .report import build, eps_eligible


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
    return datetime.combine(day, time(7, 30) if day.weekday() == 5 else time(16, 25), KST)


def scheduled_report_day(now, schedule_cron=""):
    day = now.date()
    cron = (schedule_cron or "").strip()
    if cron == "30 11 * * 1-5":
        return day - timedelta(days=1) if now.time() < time(16, 25) else day
    if cron == "30 23 * * 5":
        return day - timedelta(days=1) if day.weekday() == 6 else day
    if report_cutoff(day) > now:
        return day - timedelta(days=1)
    return day


def log(path, state):
    path.write_text(json.dumps(state,ensure_ascii=False,indent=2),encoding="utf-8")


def load_forecasts(day, universe, now, state, *, stocks=None, data=None):
    url = os.getenv("OVERSEAS_CONSENSUS_URL")
    if url:
        try:
            forecasts = read_feed(url, os.getenv("OVERSEAS_CONSENSUS_TOKEN"), day, universe, now=now)
        except DataError as exc:
            state.update(consensus_status="unverified", consensus_reason=str(exc))
            return {}
        state["consensus_status"] = "feed_verified"
        return forecasts
    mode = os.getenv("OVERSEAS_CONSENSUS_MODE", "free_hybrid")
    if mode == "free_hybrid" and stocks is not None and data is not None:
        forecasts = collect_free_consensus(stocks, data, now=now, state=state)
        state["consensus_status"] = "free_hybrid"
        return forecasts
    state["consensus_status"] = "not_configured"
    return {}


def evaluate_adequacy(stocks, data, *, min_overall_eps=0.60, min_market_eps=0.50, min_close_ratio=0.90):
    total = len(stocks)
    confirmed_closes = sum(data[s.symbol].close is not None for s in stocks)
    fy27_eps = 0
    by_market = {}
    for stock in stocks:
        bucket = by_market.setdefault(
            stock.nation,
            {"total": 0, "closes": 0, "fy27_eps": 0, "fy28_eps": 0, "fy27_rev": 0, "fy28_rev": 0},
        )
        bucket["total"] += 1
        item = data[stock.symbol]
        if item.close is not None:
            bucket["closes"] += 1
        est27 = item.forecasts.get(2027)
        if eps_eligible(stock, est27) and est27.eps is not None:
            fy27_eps += 1
            bucket["fy27_eps"] += 1
        if est27 and not est27.actual and est27.revenue is not None:
            bucket["fy27_rev"] += 1
        est28 = item.forecasts.get(2028)
        if eps_eligible(stock, est28) and est28.eps is not None:
            bucket["fy28_eps"] += 1
        if est28 and not est28.actual and est28.revenue is not None:
            bucket["fy28_rev"] += 1

    reasons = []
    if total == 0:
        reasons.append("대상 종목 없음")
    else:
        if confirmed_closes / total < min_close_ratio:
            reasons.append(f"종가 확인률 {confirmed_closes}/{total}")
        if fy27_eps / total < min_overall_eps:
            reasons.append(f"전체 FY27 EPS {fy27_eps}/{total}")
        for market, stats in sorted(by_market.items()):
            if stats["total"] and stats["fy27_eps"] / stats["total"] < min_market_eps:
                reasons.append(f"{market} FY27 EPS {stats['fy27_eps']}/{stats['total']}")

    return {
        "adequacy_passed": not reasons,
        "adequacy_reason": " · ".join(reasons),
        "fy27_eps": fy27_eps,
        "fy28_eps": sum(b["fy28_eps"] for b in by_market.values()),
        "fy27_rev": sum(b["fy27_rev"] for b in by_market.values()),
        "fy28_rev": sum(b["fy28_rev"] for b in by_market.values()),
        "fy27_by_market": by_market,
    }


def run():
    output = Path(os.getenv("OUTPUT_DIR","overseas-output"))
    output.mkdir(parents=True,exist_ok=True)
    status = output/"run.json"
    now = datetime.now(KST)
    scheduled = os.getenv("GITHUB_EVENT_NAME") == "schedule"
    schedule_cron = os.getenv("SCHEDULE_CRON", "")
    raw_day = os.getenv("REPORT_DATE") or (
        scheduled_report_day(now, schedule_cron).isoformat() if scheduled else now.date().isoformat()
    )
    dry_run = not scheduled and os.getenv("DRY_RUN","true") != "false"
    test_send = not scheduled and os.getenv("TEST_SEND","true") != "false"
    resend = not scheduled and os.getenv("RESEND","false") == "true"
    dispatch_source = os.getenv("DISPATCH_SOURCE", "")
    state = {
        "report_date": raw_day,
        "dry_run": dry_run,
        "test_send": test_send,
        "status": "started",
        "price_source": "KIS",
    }
    if dispatch_source:
        state["dispatch_source"] = dispatch_source
    telegram = None
    claimed = False
    try:
        day = date.fromisoformat(raw_day)
        cutoff = report_cutoff(day)
        state["cutoff_kst"] = cutoff.isoformat()
        if cutoff > now:
            raise DataError(f"시세 기준시각 {cutoff:%H:%M} KST 전")
        if scheduled and day.weekday() >= 6:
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
        auto_run = scheduled or dispatch_source == "apps_script"
        if auto_run and all(pair[0]==sessions(market,preceding_cutoff)[0] for market,pair in dates.items()):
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
        price_source = os.getenv("OVERSEAS_PRICE_SOURCE", "kis")
        if price_source == "yahoo_dryrun":
            if not dry_run:
                raise DataError("실전 전송은 KIS 시세만 허용됩니다")
            data, multiples = collect_yahoo_dryrun_prices(stocks, dates, state)
        elif price_source == "kis":
            data, multiples = collect_prices(stocks, dates, cutoff.date() == now.date(), state)
        else:
            raise DataError("지원하지 않는 해외 시세 출처입니다")
        print(
            f"[overseas] prices collected: {state.get('confirmed_closes', 0)}/{len(stocks)} (source={price_source})",
            flush=True,
        )

        forecasts = load_forecasts(day, {stock.symbol for stock in universe}, now, state, stocks=stocks, data=data)
        state["confirmed_market_caps"] = sum(item.cap is not None for item in data.values())
        for symbol, item in data.items():
            item.forecasts = forecasts.get(symbol, {})
        fy27 = [item.forecasts[2027] for item in data.values()
                if 2027 in item.forecasts and not item.forecasts[2027].actual]
        net_count = sum(estimate.net is not None for estimate in fy27)
        op_count = sum(estimate.ebit is not None and estimate.operating_metric == "operating_income"
                       for estimate in fy27)
        adequacy = evaluate_adequacy(stocks, data)
        opened = state.get("consensus_circuit_opened") or []
        circuit_note = f" circuit_opened={opened}" if opened else ""
        print(
            f"[overseas] consensus collected: fy27_eps={adequacy['fy27_eps']}/{len(stocks)} "
            f"fy28_eps={adequacy['fy28_eps']}/{len(stocks)} sources={state.get('consensus_sources', {})}{circuit_note}",
            flush=True,
        )
        report_dir = Path(os.getenv("REPORT_OUTPUT_DIR") or output)
        report_dir.mkdir(parents=True, exist_ok=True)
        file = report_dir/f"overseas_valuation_{day:%Y%m%d}.xlsx"
        build(file, stocks, mapping, data, cutoff, kis_multiples=multiples or None)
        no_price = [code for code,item in data.items() if item.close is None]
        missing_volume = sum(item.volume is None for item in data.values())
        state.update(status="verified", file=file.name, missing_prices=len(no_price),
                     fy27_forecasts=len(fy27), fy27_net_income=net_count, fy27_operating_income=op_count,
                     archive_ready=bool(not dry_run and not test_send and adequacy["adequacy_passed"]),
                     **adequacy)
        print(
            f"[overseas] workbook verified: {file.name} (archive_ready={state['archive_ready']})",
            flush=True,
        )
        if dry_run:
            return
        if not adequacy["adequacy_passed"]:
            raise DataError(f"해외 컨센서스 적격성 기준 미달: {adequacy['adequacy_reason']}")
        extra = f"\n종가 미확인: {', '.join(no_price[:12])}" if no_price else ""
        if len(no_price)>12:
            extra += f" 외 {len(no_price)-12}개"
        fy27_eps = adequacy["fy27_eps"]
        fy28_eps = adequacy["fy28_eps"]
        fy27_rev = adequacy["fy27_rev"]
        if no_price or missing_volume or fy27_eps < len(data):
            label = "[부분 누락] "
        else:
            label = ""
        confirmed = len(data) - len(no_price)
        caption = (f"{'[테스트] ' if test_send else ''}{label}미국·일본 밸류에이션 {day.isoformat()}\n"
                   f"{cutoff:%H:%M} KST 기준 최근 완료 정규장 · KIS\n"
                   f"종가 {confirmed}/{len(data)} · 거래량 미확인 {missing_volume}\n"
                   f"FY27 EPS {fy27_eps}/{len(data)} · FY28 EPS {fy28_eps}/{len(data)} · 매출 {fy27_rev}/{len(data)}{extra}")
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
