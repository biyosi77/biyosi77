import hashlib
import json
from pathlib import Path
from uuid import UUID
from unittest.mock import Mock

import pytest

from valuation import archive
from valuation.archive import (
    ArchiveError,
    archive_drive,
    archive_notion,
    fetch_drive_archive,
    parse_notion_id,
    report_from_run,
    request,
)
from valuation.job_summary import render


REPORT = Path("valuation_20261208_close.xlsx")
DATA = b"verified workbook bytes"
DATA_SOURCE_ID = "e1a1d3a4-7b84-40ce-9b58-e1eef57d033f"


def test_archive_uses_only_verified_production_report_and_prefers_private_copy(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    log = output / "run.json"
    assert report_from_run(output, tmp_path) is None
    for status in ("validated", "market_closed", "duplicate_blocked", "failed"):
        log.write_text(json.dumps({"status": status, "file": REPORT.name}))
        assert report_from_run(output, tmp_path) is None
    log.write_text(json.dumps({"archive_ready": True, "file": REPORT.name}))
    assert report_from_run(output, tmp_path) == output / REPORT
    log.write_text(json.dumps({"archive_ready": True, "file": REPORT.name, "consensus_trend": {"selected": 149}}))
    assert report_from_run(output, tmp_path) == tmp_path / "valuation-private" / REPORT


def reply(status, data=None):
    return Mock(status_code=status, json=Mock(return_value=data))


def test_drive_reuses_existing_identical_file_and_rejects_conflicting_bytes():
    session = Mock()
    credential = json.dumps({"client_id": "id", "client_secret": "secret", "refresh_token": "refresh"})
    folder = {"id": "folder"}
    saved = {"id": "saved-file", "md5Checksum": hashlib.md5(DATA, usedforsecurity=False).hexdigest(),
             "webViewLink": "https://drive.google.com/file/d/saved-file/view"}
    for file_data in (DATA, b"different report"):
        session.request.reset_mock()
        session.request.side_effect = [
            reply(200, {"access_token": "access"}), reply(200, {"files": [folder]}), reply(200, {"files": [saved]}),
        ]
        if file_data == DATA:
            assert archive_drive(session, REPORT, file_data, credential) == saved["webViewLink"]
        else:
            with pytest.raises(ArchiveError, match="different workbook"):
                archive_drive(session, REPORT, file_data, credential)
        assert [call.args[0] for call in session.request.call_args_list] == ["POST", "GET", "GET"]


def test_drive_verifies_upload_that_was_already_created():
    session = Mock()
    credential = json.dumps({"client_id": "id", "client_secret": "secret", "refresh_token": "refresh"})
    session.request.side_effect = [
        reply(200, {"access_token": "access"}), reply(200, {"files": [{"id": "folder"}]}),
        reply(200, {"files": []}), reply(200, {"ids": ["reserved-file"]}), reply(409),
        reply(200, {"id": "reserved-file", "md5Checksum": hashlib.md5(DATA, usedforsecurity=False).hexdigest()}),
    ]
    assert archive_drive(session, REPORT, DATA, credential).endswith("/reserved-file/view")
    upload = session.request.call_args_list[4]
    assert DATA in upload.kwargs["data"]
    assert b'"id": "reserved-file"' in upload.kwargs["data"]


def test_notion_attaches_the_original_workbook_and_does_not_duplicate_existing():
    session = Mock()
    drive_url = "https://drive.google.com/file/d/verified/view"
    session.request.side_effect = [
        reply(200, {"results": []}), reply(200, {"id": "upload"}), reply(200, {"status": "uploaded"}),
        reply(200, {"id": "page"}),
    ]
    archive_notion(session, REPORT, DATA, "2026-12-08", "token", DATA_SOURCE_ID, drive_url)
    assert session.request.call_args_list[2].kwargs["files"]["file"][:2] == (REPORT.name, DATA)
    body = session.request.call_args_list[3].kwargs["json"]
    assert body["parent"]["data_source_id"] == DATA_SOURCE_ID
    assert body["properties"]["엑셀 원본"]["files"][0]["file_upload"]["id"] == "upload"
    assert body["properties"]["Google Drive"]["url"] == drive_url
    assert body["properties"]["거래일"]["date"]["start"] == "2026-12-08"
    existing = {"id": "page", "properties": {
        "엑셀 원본": {"files": [{"name": REPORT.name}]},
        "Google Drive": {"url": drive_url},
        "파일 지문": {"rich_text": [{"plain_text": hashlib.sha256(DATA).hexdigest()}]},
    }}
    session.request.reset_mock()
    session.request.side_effect = [reply(200, {"results": [existing]})]
    archive_notion(session, REPORT, DATA, "2026-12-08", "token", DATA_SOURCE_ID, drive_url)
    session.request.assert_called_once()


def test_request_errors_never_print_provider_payload():
    session = Mock()
    session.request.return_value = reply(403, {"message": "user credentials"})
    with pytest.raises(ArchiveError, match="Drive lookup: HTTP 403") as failure:
        request(session, "GET", "https://example.com", "Drive lookup")
    assert "credentials" not in str(failure.value)


def test_archive_records_success_and_failure_separately(monkeypatch, tmp_path):
    from openpyxl import Workbook

    Workbook().save(tmp_path / REPORT)
    (tmp_path / "run.json").write_text(json.dumps({"archive_ready": True, "file": REPORT.name}))
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
    for variable in ("VALUATION_GOOGLE_OAUTH", "VALUATION_NOTION_TOKEN", "VALUATION_NOTION_DATA_SOURCE_ID"):
        monkeypatch.setenv(variable, "test")
    monkeypatch.setattr("sys.argv", ["valuation.archive"])
    monkeypatch.setattr(archive, "archive_drive", Mock(side_effect=ArchiveError("Drive unavailable")))
    notion = Mock()
    monkeypatch.setattr(archive, "archive_notion", notion)
    assert archive.main() == 1
    assert notion.call_args.args[-1] is None
    result = json.loads((tmp_path / "archive.json").read_text(encoding="utf-8"))
    assert result["status"] == "failed"
    assert result["drive"]["status"] == "failed" and result["drive"]["finished_at"]
    assert result["notion"]["status"] == "saved" and result["notion"]["finished_at"]


def test_summary_distinguishes_delivery_and_archive_results():
    summary = render(
        {"status": "sent", "trade_date": "2026-12-08", "delivery_deadline_met": False,
         "sent_at": "2026-12-08T17:02:01+09:00", "checked_at": "2026-12-08T17:01:00+09:00"},
        {"status": "failed", "drive": {"status": "saved", "finished_at": "2026-12-08T17:02:03+09:00"},
         "notion": {"status": "failed", "finished_at": "2026-12-08T17:02:06+09:00"}},
    )
    assert "| 엑셀 검증 | 2026-12-08 17:01:00 |" in summary
    assert "| 텔레그램 전송 확인 | 2026-12-08 17:02:01 · 전송 목표 시각 이후 |" in summary
    assert "| Google Drive 보관 | 완료" in summary
    assert "| Notion 보관 | 실패" in summary
    assert "사전 테스트에서 중단" in render({}, {}, tests_outcome="failure")
    assert "건너뜀 · 이미 전송 완료" in render({"status": "duplicate_blocked", "ledger_status": "sent"}, {})


def test_parse_notion_id_accepts_uuid_hex_and_url():
    raw_hex = "0123456789abcdef0123456789abcdef"
    expected = UUID(raw_hex)
    assert parse_notion_id(DATA_SOURCE_ID) == UUID(DATA_SOURCE_ID)
    assert parse_notion_id(raw_hex) == expected
    url = f"https://www.notion.so/myworkspace/해외주식-{raw_hex}?v=ffffffffffffffffffffffffffffffff"
    assert parse_notion_id(url) == expected
    with pytest.raises(ArchiveError, match="invalid"):
        parse_notion_id("not-a-notion-id")


def test_notion_resolves_database_url_and_rejects_multi_data_source():
    db_hex = "0123456789abcdef0123456789abcdef"
    db_uuid = str(UUID(db_hex))
    url = f"https://www.notion.so/myworkspace/{db_hex}?v=ffffffffffffffffffffffffffffffff"
    drive_url = "https://drive.google.com/file/d/verified/view"
    session = Mock()
    session.request.side_effect = [
        reply(404),
        reply(200, {"data_sources": [{"id": DATA_SOURCE_ID}]}),
        reply(200, {"results": []}),
        reply(200, {"id": "upload"}),
        reply(200, {"status": "uploaded"}),
        reply(200, {"id": "page"}),
    ]
    archive_notion(session, REPORT, DATA, "2026-12-08", "token", url, drive_url)
    assert session.request.call_args_list[0].args == ("POST", f"https://api.notion.com/v1/data_sources/{db_uuid}/query")
    assert session.request.call_args_list[1].args == ("GET", f"https://api.notion.com/v1/databases/{db_uuid}")
    assert session.request.call_args_list[2].args == ("POST", f"https://api.notion.com/v1/data_sources/{DATA_SOURCE_ID}/query")
    assert session.request.call_args_list[5].kwargs["json"]["parent"]["data_source_id"] == DATA_SOURCE_ID

    session.request.reset_mock()
    session.request.side_effect = [
        reply(404),
        reply(200, {"data_sources": [{"id": DATA_SOURCE_ID}, {"id": db_uuid}]}),
    ]
    with pytest.raises(ArchiveError, match="multiple data sources"):
        archive_notion(session, REPORT, DATA, "2026-12-08", "token", url, drive_url)


def test_drive_folder_lookup_allows_moving_folder_out_of_root():
    session = Mock()
    credential = json.dumps({"client_id": "id", "client_secret": "secret", "refresh_token": "refresh"})
    folder = {"id": "folder"}
    saved = {
        "id": "saved-file",
        "md5Checksum": hashlib.md5(DATA, usedforsecurity=False).hexdigest(),
        "webViewLink": "https://drive.google.com/file/d/saved-file/view",
    }
    session.request.side_effect = [
        reply(200, {"access_token": "access"}),
        reply(200, {"files": [folder]}),
        reply(200, {"files": [saved]}),
    ]
    assert archive_drive(session, REPORT, DATA, credential) == saved["webViewLink"]
    folder_q = session.request.call_args_list[1].kwargs["params"]["q"]
    file_q = session.request.call_args_list[2].kwargs["params"]["q"]
    assert "'root' in parents" not in folder_q
    assert "mimeType = 'application/vnd.google-apps.folder'" in folder_q
    assert "valuationArchiveKey" in folder_q
    assert "'folder' in parents" in file_q


def test_notion_resolves_page_with_inline_child_database():
    page_hex = "11111111111111111111111111111111"
    page_uuid = str(UUID(page_hex))
    db_uuid = str(UUID("22222222222222222222222222222222"))
    page_url = f"https://www.notion.so/myworkspace/해외-{page_hex}"
    drive_url = "https://drive.google.com/file/d/verified/view"
    session = Mock()
    session.request.side_effect = [
        reply(404),
        reply(400),
        reply(200, {"results": [{"type": "child_database", "id": db_uuid}]}),
        reply(200, {"data_sources": [{"id": DATA_SOURCE_ID}]}),
        reply(200, {"results": []}),
        reply(200, {"id": "upload"}),
        reply(200, {"status": "uploaded"}),
        reply(200, {"id": "page"}),
    ]
    archive_notion(session, REPORT, DATA, "2026-12-08", "token", page_url, drive_url)
    assert session.request.call_args_list[0].args == ("POST", f"https://api.notion.com/v1/data_sources/{page_uuid}/query")
    assert session.request.call_args_list[1].args == ("GET", f"https://api.notion.com/v1/databases/{page_uuid}")
    assert session.request.call_args_list[2].args == ("GET", f"https://api.notion.com/v1/blocks/{page_uuid}/children")
    assert session.request.call_args_list[3].args == ("GET", f"https://api.notion.com/v1/databases/{db_uuid}")
    assert session.request.call_args_list[4].args == ("POST", f"https://api.notion.com/v1/data_sources/{DATA_SOURCE_ID}/query")
    assert session.request.call_args_list[7].kwargs["json"]["parent"]["data_source_id"] == DATA_SOURCE_ID

    session.request.reset_mock()
    session.request.side_effect = [
        reply(404),
        reply(400),
        reply(200, {"results": [{"type": "table", "id": "33333333-3333-3333-3333-333333333333"}]}),
    ]
    with pytest.raises(ArchiveError, match="no inline database"):
        archive_notion(session, REPORT, DATA, "2026-12-08", "token", page_url, drive_url)


def test_fetch_drive_archive_downloads_and_verifies_md5():
    session = Mock()
    credential = json.dumps({"client_id": "id", "client_secret": "secret", "refresh_token": "refresh"})
    saved = {
        "id": "saved-file",
        "md5Checksum": hashlib.md5(DATA, usedforsecurity=False).hexdigest(),
        "webViewLink": "https://drive.google.com/file/d/saved-file/view",
    }
    session.request.side_effect = [
        reply(200, {"access_token": "access"}),
        reply(200, {"files": [{"id": "folder"}]}),
        reply(200, {"files": [saved]}),
        Mock(status_code=200, content=DATA),
    ]
    downloaded, url = fetch_drive_archive(session, REPORT.name, credential)
    assert downloaded == DATA
    assert url == saved["webViewLink"]
    assert session.request.call_args_list[3].kwargs["params"] == {"alt": "media"}

    session.request.reset_mock()
    session.request.side_effect = [
        reply(200, {"access_token": "access"}),
        reply(200, {"files": [{"id": "folder"}]}),
        reply(200, {"files": [saved]}),
        Mock(status_code=200, content=b"tampered bytes"),
    ]
    with pytest.raises(ArchiveError, match="checksum mismatch"):
        fetch_drive_archive(session, REPORT.name, credential)
