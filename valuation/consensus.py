"""Read the annual table displayed by FnGuide's public Company Guide."""
from concurrent.futures import ThreadPoolExecutor
import json
import math
import re
import threading
import time
from datetime import datetime
from urllib.parse import urlencode

import requests

from .api import KST, DataError
from .consensus_trend import available_periods, page_value, parse_table

BASE = "https://wcomp.fnguide.com/CompanyInfo/"
ANNUAL_PAGE = BASE + "Consensus"
ROE_ENDPOINT = BASE + "getSnpFinancial"
TREND_ENDPOINT = BASE + "getCnsTrend"
HEADERS = {"User-Agent": "Mozilla/5.0", "Cache-Control": "no-cache"}
DEFAULT_WORKERS = 4
DEFAULT_INTERVAL = 0.15


class _RateLimiter:
    def __init__(self, interval: float):
        self.interval = max(0.0, float(interval))
        self._lock = threading.Lock()
        self._next_at = 0.0

    def wait(self, cancel_event=None, abort_event=None) -> bool:
        if (cancel_event is not None and cancel_event.is_set()) or (
            abort_event is not None and abort_event.is_set()
        ):
            return False
        if self.interval <= 0:
            return True
        with self._lock:
            now = time.monotonic()
            scheduled = max(now, self._next_at)
            self._next_at = scheduled + self.interval
        delay = scheduled - now
        if delay > 0:
            if cancel_event is not None:
                if cancel_event.wait(delay):
                    return False
            else:
                time.sleep(delay)
        return not (
            (cancel_event is not None and cancel_event.is_set())
            or (abort_event is not None and abort_event.is_set())
        )


def _number(value):
    try:
        number = float(str(value).replace(",", ""))
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _rate(value):
    number = _number(value)
    if number is not None:
        return number / 100
    return value if value in ("흑자전환", "적자전환", "적자지속", "손익분기") else None


def _periods(dataset):
    periods = {}
    for column in dataset["header"]:
        match = re.fullmatch(r"(202[5-8])/(0[1-9]|1[0-2])", column.get("YYMM") or "")
        if not match:
            continue
        year, month = int(match[1]), match[2]
        status = (column.get("EP_CHK") or "").strip()
        if status not in (("", "A") if year == 2025 else ("E",)):
            continue
        if year in periods:
            raise ValueError("duplicate annual period")
        periods[year] = (month, column["CD"])
    return periods


def parse_annual_page(html, code):
    identity = re.search(
        r"""consensus\.init\(\s*\{\s*cmp_cd:\s*['"](\d{6})['"]\s*,\s*consol_typ:\s*['"]([CP])['"]""",
        html,
    )
    if not identity or identity[1] != code:
        raise ValueError("FnGuide page identity or accounting basis not confirmed")
    start = re.search(r"\bperforTrend\s*:\s*(?=\{)", html[identity.end():])
    if not start:
        raise ValueError("FnGuide annual table not found")
    dataset, _ = json.JSONDecoder().raw_decode(html[identity.end() + start.end():])
    basis = "연결" if identity[2] == "C" else "별도"
    amounts, rates = {}, {}
    for row in dataset["data"]:
        account = row.get("AC_CODE")
        if account not in ("121450", "122700", "122710"):
            continue
        if row["LVL"] == 1:
            target = amounts
        elif row["LVL"] == 2 and row["NAME"].strip() == "전년동기대비":
            target = rates
        else:
            continue
        if account in target:
            raise ValueError("ambiguous FnGuide annual account")
        target[account] = row
    years = {}
    for year, (month, key) in _periods(dataset).items():
        net_account = "122710" if basis == "연결" else "122700"
        years[year] = {
            "period": f"{year}.{month}({'A' if year == 2025 else 'E'})",
            "month": month, "basis": basis,
            "net": _number(amounts.get(net_account, {}).get(key)),
            "op": _number(amounts.get("121450", {}).get(key)),
            "net_total": _number(amounts.get("122700", {}).get(key)),
            "net_total_yoy": _rate(rates.get("122700", {}).get(key)),
            "op_yoy": _rate(rates.get("121450", {}).get(key)),
        }
    return years, identity[2]


def _get(session, url, headers=HEADERS):
    response = session.get(url, headers=headers, timeout=15)
    if response.status_code in (401, 403, 429):
        raise DataError(f"FnGuide access restricted: HTTP {response.status_code}")
    response.raise_for_status()
    return response


def read_trend(session, page, code, basis, period, checked, source, *, extra=True, wait=None):
    periods = available_periods(page)
    period = period or periods[0]
    if period not in periods:
        raise ValueError("해당 연간 결산기의 시계열을 FnGuide에서 제공하지 않습니다")
    if period == periods[0]:
        dataset = page_value(page, "cnsTrend")
    else:
        if not extra:
            raise ValueError("FnGuide 추가 결산기 조회 중단")
        url = TREND_ENDPOINT + "?" + urlencode({
            "cmp_cd": code, "consol_typ": basis, "freq_typ": "Y",
            "select_gsym": period, "data_typ": "1",
        })
        if wait is not None:
            if not wait():
                raise ValueError("FnGuide 추가 결산기 조회 중단")
        else:
            time.sleep(0.6)
        headers = {**HEADERS, "Referer": source, "X-Requested-With": "XMLHttpRequest"}
        dataset = _get(session, url, headers).json()["dataset"]
        source = url
        checked = datetime.now(KST).isoformat(timespec="seconds")
    return parse_table(dataset, period=period, basis=basis, checked=checked, source=source)


def fetch_consensus(codes, day, session=None, *, trend_codes=(), trend_period=None,
                    max_workers=DEFAULT_WORKERS, min_interval=DEFAULT_INTERVAL, cancel_event=None):
    """Fetch a new FnGuide snapshot. The report trade date is not a historical cutoff."""
    code_list = list(codes)
    if not code_list:
        raise DataError("FnGuide annual consensus unavailable for all stocks")
    trend_set = set(trend_codes)
    workers = 1 if session is not None else min(max(1, int(max_workers)), len(code_list))
    limiter = _RateLimiter(min_interval)
    abort_event = threading.Event()
    trend_extra_stop = threading.Event()
    thread_local = threading.local()
    created_sessions = []
    sessions_lock = threading.Lock()

    def _worker_session():
        if session is not None:
            return session
        local = getattr(thread_local, "session", None)
        if local is None:
            local = requests.Session()
            thread_local.session = local
            with sessions_lock:
                created_sessions.append(local)
        return local

    def _fetch_one(code):
        if abort_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
            return None
        if not limiter.wait(cancel_event, abort_event):
            return None
        active_session = _worker_session()
        source = ANNUAL_PAGE + "?" + urlencode({"cmp_cd": code})
        item = {"years": {}, "source": source, "checked": "", "reason": ""}
        page = None
        basis = None
        try:
            page = _get(active_session, source)
            item["years"], basis = parse_annual_page(page.text, code)
        except DataError:
            abort_event.set()
            raise
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            item["reason"] = f"FnGuide 연간 표 확인 실패 ({type(exc).__name__})"
        finally:
            item["checked"] = datetime.now(KST).isoformat(timespec="seconds")

        if code in trend_set:
            item["trend_reason"] = "FnGuide 페이지 확인 실패"
            if not item["reason"]:
                try:
                    item["trend"] = read_trend(
                        active_session, page.text, code, basis, trend_period,
                        item["checked"], source, extra=not trend_extra_stop.is_set(),
                        wait=lambda: limiter.wait(cancel_event, abort_event),
                    )
                    item["trend_reason"] = ""
                except DataError:
                    trend_extra_stop.set()
                    item["trend_reason"] = "FnGuide 추가 결산기 접근 제한"
                except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
                    item["trend_reason"] = f"시계열 표 확인 실패 ({type(exc).__name__})"

        years = item["years"]
        if not any(v.get(metric) is not None for y, v in years.items() if y > 2025
                   for metric in ("net", "op")):
            item["reason"] = item["reason"] or "연간 이익 컨센서스 없음"
            return item

        if abort_event.is_set() or (cancel_event is not None and cancel_event.is_set()):
            return None
        if not limiter.wait(cancel_event, abort_event):
            return None
        roe_source = ROE_ENDPOINT + "?" + urlencode({
            "cmp_cd": code, "consol_typ": basis, "freq_typ": "Y",
        })
        try:
            dataset = _get(active_session, roe_source).json()["dataset"]
            row = next(row for row in dataset["data"] if row["NAME"].strip() == "ROE")
            header = {column["CD"]: column for column in dataset["header"]}
            for year, (month, key) in _periods(dataset).items():
                if (year in years and years[year]["month"] == month
                        and years[year]["basis"] == header[key].get("CONSOL_TYPE")):
                    roe = _number(row.get(key))
                    years[year]["roe"] = roe / 100 if roe is not None else None
            item["roe_source"] = roe_source
        except DataError:
            abort_event.set()
            raise
        except (requests.RequestException, ValueError, KeyError, TypeError, StopIteration) as exc:
            item["reason"] = f"FnGuide 연간 ROE 확인 실패 ({type(exc).__name__})"
        return item

    results = {}
    try:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(_fetch_one, code) for code in code_list]
            first_error = None
            for code, future in zip(code_list, futures):
                try:
                    value = future.result()
                except DataError as exc:
                    if first_error is None:
                        first_error = exc
                else:
                    if value is not None:
                        results[code] = value
            if first_error is not None:
                raise first_error
            if cancel_event is not None and cancel_event.is_set():
                raise DataError("FnGuide consensus collection cancelled")
    finally:
        for created in created_sessions:
            created.close()

    ordered = {code: results[code] for code in code_list if code in results}
    if not any(v.get(metric) is not None for item in ordered.values()
               for y, v in item["years"].items() if y > 2025 for metric in ("net", "op")):
        raise DataError("FnGuide annual consensus unavailable for all stocks")
    return ordered
