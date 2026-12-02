"""Read an authorized consolidated annual earnings feed without querying public pages."""

from calendar import monthrange
from datetime import date, datetime
import json
import re
from urllib.parse import urlsplit

import requests

from .data import KST, DataError, Forecast, number

MAX_BYTES = 2 * 1024 * 1024
YEARS = (2026, 2027, 2028)
OPERATING_METRICS = {"", "EBIT", "operating_income"}


def https_url(value, *, citation=False):
    if not isinstance(value, str) or value != value.strip() or any(c.isspace() for c in value):
        return False
    try:
        parsed = urlsplit(value)
        return bool(parsed.scheme == "https" and parsed.hostname and not parsed.username and
                    not parsed.password and (not citation or not (parsed.query or parsed.fragment)))
    except ValueError:
        return False


def read_feed(url, token, report_date, known_symbols, *, now, http=requests):
    if not https_url(url):
        raise DataError("해외 컨센서스 피드 주소 형식 오류")
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with http.get(url, headers=headers, timeout=(5, 20), allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                raise DataError(f"해외 컨센서스 피드 HTTP {response.status_code}")
            content = bytearray()
            for chunk in response.iter_content(chunk_size=16384):
                content.extend(chunk)
                if len(content) > MAX_BYTES:
                    raise DataError("해외 컨센서스 피드 크기 제한 초과")
    except requests.RequestException:
        raise DataError("해외 컨센서스 피드 연결 실패") from None
    try:
        payload = json.loads(content)
    except (ValueError, UnicodeError):
        raise DataError("해외 컨센서스 피드 JSON 형식 오류") from None
    return parse_feed(payload, report_date, known_symbols, now=now)


def source_time(value, now):
    try:
        checked = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise DataError("해외 컨센서스 조회시각 형식 오류") from None
    if checked.utcoffset() is None or checked > now:
        raise DataError("해외 컨센서스 조회시각 범위 오류")
    return checked.astimezone(KST)


def fiscal_period(value):
    if not isinstance(value, str) or not re.fullmatch(r"20\d{2}-(?:0[1-9]|1[0-2])(?:-\d{2})?", value):
        raise DataError("해외 컨센서스 결산기 형식 오류")
    try:
        year, month = (int(part) for part in value[:7].split("-"))
        end = date.fromisoformat(value) if len(value) == 10 else date(year, month, monthrange(year, month)[1])
    except ValueError:
        raise DataError("해외 컨센서스 결산기 형식 오류") from None
    if year not in YEARS:
        raise DataError("해외 컨센서스 결산연도 범위 오류")
    return end


def parse_feed(payload, report_date, known_symbols, *, now):
    if not isinstance(payload, dict) or payload.get("version") != 1 or not isinstance(payload.get("rows"), list):
        raise DataError("해외 컨센서스 피드 구조 오류")
    checked = source_time(payload.get("checked_at"), now)
    if checked.date() != report_date:
        raise DataError("해외 컨센서스 피드 조회일이 보고일과 다름")
    results = {}
    for raw in payload["rows"]:
        if not isinstance(raw, dict):
            raise DataError("해외 컨센서스 행 형식 오류")
        symbol, period = raw.get("symbol"), raw.get("fiscal_period")
        if not isinstance(symbol, str) or symbol not in known_symbols:
            raise DataError("해외 컨센서스 종목코드 불일치")
        end = fiscal_period(period)
        currency, kind, citation = (raw.get(key) for key in ("currency", "kind", "source"))
        if (not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency) or
                kind not in ("actual", "consensus") or not https_url(citation, citation=True)):
            raise DataError("해외 컨센서스 통화·자료 구분·출처 검증 실패")
        op = raw.get("operating_metric", "")
        if not isinstance(op, str) or op not in OPERATING_METRICS:
            raise DataError("해외 컨센서스 영업손익 지표 오류")
        if kind == "actual" and end > checked.date():
            raise DataError("해외 컨센서스 실적 결산기 오류")
        values = {}
        for field in ("eps","revenue","net","operating","net_previous","operating_previous","net_yoy","operating_yoy"):
            value = raw.get(field)
            values[field] = number(value)
            if value is not None and values[field] is None:
                raise DataError("해외 컨센서스 금액·성장률 검증 실패")
        if values["operating"] is not None and not op:
            raise DataError("해외 컨센서스 영업손익 지표 누락")
        if all(values[field] is None for field in ("eps","revenue","net","operating")):
            raise DataError("해외 컨센서스 금액이 없는 행")
        rows = results.setdefault(symbol, {})
        if end.year in rows:
            raise DataError("해외 컨센서스 종목별 결산연도 중복")
        rows[end.year] = Forecast(end, currency, values["eps"], values["revenue"], values["net"], values["operating"],
            origin=citation, checked=checked.isoformat(timespec="seconds"), actual=kind == "actual", operating_metric=op,
            net_previous=values["net_previous"], operating_previous=values["operating_previous"],
            net_yoy=values["net_yoy"], operating_yoy=values["operating_yoy"], fiscal_period=period)
    return results
