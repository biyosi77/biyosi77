"""Manual US and Japan closing-price preview using only the KIS daily API."""

import json
import os
from datetime import date, datetime
from pathlib import Path

from valuation.api import DataError as KisError

from .data import KST, DataError, sessions
from .kis import collect_prices, select_stocks
from .report import build
from .run import log, manifest, report_cutoff

def run():
    output = Path(os.getenv("OUTPUT_DIR", "overseas-kis-preview"))
    output.mkdir(parents=True, exist_ok=True)
    now = datetime.now(KST)
    raw_day = os.getenv("REPORT_DATE") or now.date().isoformat()
    scope = os.getenv("KIS_PREVIEW_SCOPE", "sample")
    state = {"report_date": raw_day, "status": "started", "scope": scope, "source": "KIS",
             "dry_run": True, "fmp_requests": 0, "telegram_sent": False}
    try:
        cutoff = report_cutoff(date.fromisoformat(raw_day))
        if cutoff > now:
            raise DataError("시세 기준시각 16:25 KST 전")
        stocks, mapping = manifest()
        stocks = select_stocks(stocks, scope)
        symbols = {stock.symbol for stock in stocks}
        mapping = [row for row in mapping if row[1] in symbols]
        days = {nation: sessions(nation, cutoff) for nation in sorted({s.nation for s in stocks})}
        state["local_sessions"] = {nation: day.isoformat() for nation, (day, _) in days.items()}
        data, multiples = collect_prices(stocks, days, cutoff.date() == now.date(), state)
        report_output = Path(os.getenv("REPORT_OUTPUT_DIR") or output)
        report_output.mkdir(parents=True, exist_ok=True)
        file = report_output / f"overseas_kis_test_{cutoff:%Y%m%d}.xlsx"
        build(file, stocks, mapping, data, cutoff, kis_multiples=multiples, preview=True)
        state["status"] = "test_workbook_verified"
    except (DataError, KisError, ValueError, OSError) as exc:
        reason = str(exc) if isinstance(exc, (DataError, KisError)) else type(exc).__name__
        state.update(status="failed", reason=reason)
        raise SystemExit(reason) from None
    finally:
        log(output / "run.json", state)
        print(json.dumps(state, ensure_ascii=False))


if __name__ == "__main__":
    run()
