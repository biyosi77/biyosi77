"""Render the report and archive stage results on the Actions run page."""

import json
import os
import re
from pathlib import Path


RUN_STATUS = {
    "validated": "검증 완료 · 전송 없는 실행",
    "sent": "텔레그램 전송 완료",
    "failed": "실패",
    "market_closed": "건너뜀 · 휴장",
    "stale_schedule_skipped": "건너뜀 · 유효한 당일 또는 전일 종가 예약 없음",
    "recovery_waiting_for_krx": "보류 · 전일 KRX 자료는 08:37 복구 예약에서 확인",
}
LEDGER_STATUS = {
    "sent": "건너뜀 · 이미 전송 완료",
    "market_closed": "건너뜀 · 휴장 기록 있음",
    "sending": "중단 · 전송 결과 불확실",
}
FAILED_STAGE = {
    "preflight": "실행 조건 또는 전송 기록 확인",
    "market_data": "시장 데이터 조회·검증",
    "consensus": "컨센서스 수집",
    "workbook": "엑셀 생성·검증",
    "telegram": "텔레그램 전송",
    "delivery_ledger": "텔레그램 응답 후 전송 대장 기록",
}


def read_log(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def stamp(value):
    return value.replace("T", " ").removesuffix("+09:00") if value else "-"


def render(run, archive, *, tests_outcome="", report_outcome="", archive_outcome=""):
    status = run.get("status")
    if status == "duplicate_blocked":
        result = LEDGER_STATUS.get(run.get("ledger_status"), "중단 · 기존 전송 기록 확인 필요")
    elif not run and tests_outcome == "failure":
        result = "실패 · 사전 테스트에서 중단"
    elif not run and report_outcome == "failure":
        result = "실패 · 보고서 로그 기록 전 중단"
    else:
        result = RUN_STATUS.get(status, "보고서 실행 결과 없음")
    if run.get("failure_stage") in FAILED_STAGE:
        result += f" · {FAILED_STAGE[run['failure_stage']]}"
    if run.get("previous_close_recovery"):
        result += " · 전일 종가 복구"

    sent_at = run.get("sent_at")
    confirmed = stamp(sent_at)
    if sent_at and run.get("delivery_deadline_met") is False:
        confirmed += " · 전송 목표 시각 이후"
    if sent_at and status != "sent":
        confirmed += " · 전송 대장 확인 필요"
    if not sent_at and run.get("prior_sent_at"):
        confirmed = f"이전 실행에서 완료 · {stamp(run['prior_sent_at'])}"

    if archive.get("status") == "skipped_no_report":
        archive_default = "건너뜀 · 보관 대상 없음"
    elif archive.get("status") == "invalid_report" or archive_outcome == "failure":
        archive_default = "실패 · 보관 단계 확인"
    elif archive_outcome == "skipped":
        archive_default = "건너뜀"
    else:
        archive_default = "-"

    def storage(key):
        entry = archive.get(key, {})
        if entry.get("status") == "saved":
            return f"완료 · {stamp(entry.get('finished_at'))}"
        if entry.get("status") == "failed":
            return f"실패 · {stamp(entry.get('finished_at'))}"
        return archive_default

    delay = run.get("schedule_delay_seconds")
    day = run.get("trade_date", "")
    rows = [
        ("거래일", day if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else "-"),
        ("예약 시각", stamp(run.get("scheduled_for_kst"))),
        ("러너 첫 단계 시작", stamp(run.get("runner_started_at"))),
        ("보고서 작업 시작", stamp(run.get("started_at"))),
        ("예약 후 작업 시작까지", f"{delay}초" if delay is not None else "-"),
        ("종가 검증", stamp(run.get("prices_verified_at"))),
        ("컨센서스 수집", stamp(run.get("consensus_collected_at"))),
        ("엑셀 검증", stamp(run.get("checked_at"))),
        ("텔레그램 요청", stamp(run.get("send_started_at"))),
        ("텔레그램 전송 확인", confirmed),
        ("Google Drive 보관", storage("drive")),
        ("Notion 보관", storage("notion")),
    ]
    return ("## 국내주식 종가 밸류에이션\n\n"
            f"**{result}**\n\n"
            "| 단계 | 결과 및 시각(KST) |\n| --- | --- |\n"
            + "".join(f"| {name} | {value} |\n" for name, value in rows))


def main():
    folder = Path(os.getenv("OUTPUT_DIR", "valuation-output"))
    summary = render(read_log(folder / "run.json"), read_log(folder / "archive.json"),
                     tests_outcome=os.getenv("VALUATION_TEST_OUTCOME", ""),
                     report_outcome=os.getenv("VALUATION_REPORT_OUTCOME", ""),
                     archive_outcome=os.getenv("VALUATION_ARCHIVE_OUTCOME", ""))
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as file:
            file.write(summary)
    else:
        print(summary)


if __name__ == "__main__":
    main()
