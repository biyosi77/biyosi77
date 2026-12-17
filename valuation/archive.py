"""Archive the daily private workbook without depending on Telegram delivery."""

import argparse
import hashlib
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4
from zipfile import is_zipfile

import requests

from .api import KST


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DRIVE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
NOTION = "https://api.notion.com/v1"
REPORT_NAME = re.compile(r"valuation_(\d{8})_close\.xlsx")
NOTION_ID_RE = re.compile(
    r"(?:^|[^0-9a-fA-F])"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|[0-9a-fA-F]{32})$"
)
MAX_UPLOAD = 5 * 1024 * 1024


class ArchiveError(RuntimeError):
    pass


def request(session, method, url, operation, *, attempts=1, accepted=(), **kwargs):
    for attempt in range(attempts):
        try:
            response = session.request(method, url, timeout=(5, 25), **kwargs)
        except requests.RequestException:
            status = None
        else:
            status = response.status_code
            if status in accepted:
                return None
            if 200 <= status < 300:
                return response.json()
        if attempt + 1 == attempts or status not in (None, 429, 500, 502, 503, 504):
            reason = f"HTTP {status}" if status else "network response not confirmed"
            raise ArchiveError(f"{operation}: {reason}")
        delay = response.headers.get("Retry-After", "") if status else ""
        time.sleep(min(10, int(delay)) if delay.isdigit() else 2 ** attempt)


def find_drive_file(session, headers, key, parent=None, *, mime_type=None):
    terms = []
    if parent:
        terms.append(f"'{parent}' in parents")
    if mime_type:
        terms.append(f"mimeType = '{mime_type}'")
    terms.append("trashed = false")
    terms.append(f"appProperties has {{ key='valuationArchiveKey' and value='{key}' }}")
    result = request(session, "GET", f"{DRIVE}/files", "Drive lookup", attempts=3, headers=headers,
                     params={"q": " and ".join(terms),
                             "fields": "nextPageToken,files(id,webViewLink,md5Checksum)", "pageSize": 2})
    if len(result["files"]) > 1 or result.get("nextPageToken"):
        raise ArchiveError("Drive lookup: duplicate archive entries")
    return next(iter(result["files"]), None)


def archive_drive(
    session,
    report,
    data,
    credential,
    *,
    folder_key="krx-valuation-folder-v1",
    folder_name="국내주식 밸류에이션 보관함",
):
    client = json.loads(credential)
    token = request(session, "POST", GOOGLE_TOKEN, "Google authentication", attempts=3, data={
        "grant_type": "refresh_token", **{k: client[k] for k in ("client_id", "client_secret", "refresh_token")},
    })["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    folder = find_drive_file(
        session,
        headers,
        folder_key,
        mime_type="application/vnd.google-apps.folder",
    )
    if folder is None:
        folder = request(session, "POST", f"{DRIVE}/files", "Drive create folder", headers=headers, json={
            "name": folder_name, "mimeType": "application/vnd.google-apps.folder",
            "appProperties": {"valuationArchiveKey": folder_key},
        })
    saved = find_drive_file(session, headers, report.name, folder["id"])
    if saved is None:
        file_id = request(session, "GET", f"{DRIVE}/files/generateIds", "Drive allocate file ID",
                          attempts=3, headers=headers, params={"count": 1})["ids"][0]
        metadata = {"id": file_id, "name": report.name, "parents": [folder["id"]],
                    "appProperties": {"valuationArchiveKey": report.name}}
        boundary = uuid4().hex
        content = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                   f"{json.dumps(metadata)}\r\n--{boundary}\r\nContent-Type: {XLSX}\r\n\r\n").encode()
        content += data + f"\r\n--{boundary}--\r\n".encode()
        fields = "id,webViewLink,md5Checksum"
        saved = request(session, "POST", DRIVE_UPLOAD, "Drive upload", attempts=3, accepted=(409,),
                        headers={**headers, "Content-Type": f"multipart/related; boundary={boundary}"},
                        params={"uploadType": "multipart", "fields": fields}, data=content)
        if saved is None:
            saved = request(session, "GET", f"{DRIVE}/files/{file_id}", "Drive verify upload",
                            attempts=3, headers=headers, params={"fields": fields})
    if saved.get("md5Checksum") != hashlib.md5(data, usedforsecurity=False).hexdigest():
        raise ArchiveError("Drive has a different workbook for this trading date")
    return saved.get("webViewLink") or f"https://drive.google.com/file/d/{saved['id']}/view"


def fetch_drive_archive(session, filename, credential, *, folder_key="krx-valuation-folder-v1"):
    client = json.loads(credential)
    token = request(session, "POST", GOOGLE_TOKEN, "Google authentication", attempts=3, data={
        "grant_type": "refresh_token", **{k: client[k] for k in ("client_id", "client_secret", "refresh_token")},
    })["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    folder = find_drive_file(session, headers, folder_key, mime_type="application/vnd.google-apps.folder")
    if folder is None:
        return None, None
    saved = find_drive_file(session, headers, filename, folder["id"])
    if saved is None:
        return None, None
    data = None
    for attempt in range(3):
        try:
            response = session.request(
                "GET",
                f"{DRIVE}/files/{saved['id']}",
                timeout=(5, 25),
                headers=headers,
                params={"alt": "media"},
            )
        except requests.RequestException:
            status = None
        else:
            status = response.status_code
            if 200 <= status < 300:
                data = response.content
                break
        if attempt == 2 or status not in (None, 429, 500, 502, 503, 504):
            reason = f"HTTP {status}" if status else "network response not confirmed"
            raise ArchiveError(f"Drive download: {reason}")
        delay = response.headers.get("Retry-After", "") if status else ""
        time.sleep(min(10, int(delay)) if delay.isdigit() else 2 ** attempt)
    if data is None or len(data) > MAX_UPLOAD:
        raise ArchiveError("Drive archive workbook exceeds maximum supported size")
    if saved.get("md5Checksum") and saved.get("md5Checksum") != hashlib.md5(data, usedforsecurity=False).hexdigest():
        raise ArchiveError("Drive downloaded workbook checksum mismatch")
    drive_url = saved.get("webViewLink") or f"https://drive.google.com/file/d/{saved['id']}/view"
    return data, drive_url


def parse_notion_id(raw):
    text = str(raw or "").strip()
    try:
        return UUID(text)
    except ValueError:
        pass
    path = text.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    match = NOTION_ID_RE.search(path)
    if not match:
        raise ArchiveError("Notion data source or database ID is invalid")
    return UUID(match.group(1))


def _query_notion_pages(session, headers, source, name, *, accepted=()):
    return request(
        session,
        "POST",
        f"{NOTION}/data_sources/{source}/query",
        "Notion lookup",
        attempts=3,
        accepted=accepted,
        headers=headers,
        json={"filter": {"property": "보고서", "title": {"equals": name}}, "page_size": 2},
    )


def _extract_single_page(found):
    if found.get("has_more") or len(found["results"]) > 1:
        raise ArchiveError("Notion lookup: duplicate archive entries")
    return next(iter(found["results"]), None)


def find_notion_page(session, headers, source, name):
    return _extract_single_page(_query_notion_pages(session, headers, source, name))


def _resolve_database_data_source(session, headers, database_id):
    database = request(
        session,
        "GET",
        f"{NOTION}/databases/{database_id}",
        "Notion database lookup",
        attempts=3,
        accepted=(400,),
        headers=headers,
    )
    if database is None:
        return None
    sources = database.get("data_sources") or []
    if len(sources) == 1 and sources[0].get("id"):
        return UUID(sources[0]["id"])
    if len(sources) > 1:
        raise ArchiveError("Notion database has multiple data sources; set data_source_id directly")
    raise ArchiveError("Notion database has no accessible data source")


def resolve_notion_source_and_page(session, headers, raw_source, name):
    source = parse_notion_id(raw_source)
    found = _query_notion_pages(session, headers, source, name, accepted=(400, 404))
    if found is not None:
        return source, _extract_single_page(found)
    resolved = _resolve_database_data_source(session, headers, source)
    if resolved is None:
        children = request(
            session,
            "GET",
            f"{NOTION}/blocks/{source}/children",
            "Notion page lookup",
            attempts=3,
            headers=headers,
            params={"page_size": 100},
        )
        child_dbs = [
            b["id"] for b in (children.get("results") or []) if b.get("type") == "child_database" and b.get("id")
        ]
        if len(child_dbs) == 1:
            resolved = _resolve_database_data_source(session, headers, UUID(child_dbs[0]))
            if resolved is None:
                raise ArchiveError("Notion inline database lookup failed")
        elif len(child_dbs) > 1:
            raise ArchiveError("Notion page has multiple inline databases; link the database directly")
        else:
            raise ArchiveError("Notion page has no inline database; create a Notion Database (not a plain table)")
    return resolved, find_notion_page(session, headers, resolved, name)


def archive_notion(session, report, data, day, token, source, drive_url):
    headers = {"Authorization": f"Bearer {token}", "Notion-Version": "2025-09-03"}
    source, page = resolve_notion_source_and_page(session, headers, source, report.name)
    fingerprint = hashlib.sha256(data).hexdigest()
    properties = {}
    if page:
        saved_fingerprint = "".join(part["plain_text"] for part in page["properties"]["파일 지문"]["rich_text"])
        if saved_fingerprint != fingerprint:
            raise ArchiveError("Notion has a different workbook for this trading date")
    else:
        properties["파일 지문"] = {"rich_text": [{"text": {"content": fingerprint}}]}
    if drive_url and (page is None or not page["properties"]["Google Drive"]["url"]):
        properties["Google Drive"] = {"url": drive_url}
    if page is None or not page["properties"]["엑셀 원본"]["files"]:
        upload_id = request(session, "POST", f"{NOTION}/file_uploads", "Notion allocate upload", headers=headers,
                            json={"mode": "single_part", "filename": report.name, "content_type": XLSX})["id"]
        uploaded = request(session, "POST", f"{NOTION}/file_uploads/{upload_id}/send", "Notion upload",
                           headers=headers, files={"file": (report.name, data, XLSX)})
        if uploaded["status"] != "uploaded":
            raise ArchiveError("Notion upload was not confirmed")
        properties["엑셀 원본"] = {"files": [
            {"name": report.name, "type": "file_upload", "file_upload": {"id": upload_id}},
        ]}
    if page is None:
        properties.update({"보고서": {"title": [{"text": {"content": report.name}}]},
                           "거래일": {"date": {"start": day}}})
        try:
            request(session, "POST", f"{NOTION}/pages", "Notion create archive entry", headers=headers,
                    json={"parent": {"type": "data_source_id", "data_source_id": str(source)}, "properties": properties})
        except ArchiveError:
            saved = find_notion_page(session, headers, source, report.name)
            if (not saved or not saved["properties"]["엑셀 원본"]["files"]
                    or "".join(part["plain_text"]
                               for part in saved["properties"]["파일 지문"]["rich_text"]) != fingerprint):
                raise
    elif properties:
        request(session, "PATCH", f"{NOTION}/pages/{page['id']}", "Notion update archive entry",
                headers=headers, json={"properties": properties})


def report_from_run(folder, runner_temp):
    log = folder / "run.json"
    if not log.is_file():
        return None
    metadata = json.loads(log.read_text(encoding="utf-8"))
    if metadata.get("archive_ready") is not True:
        return None
    name = metadata["file"]
    if not REPORT_NAME.fullmatch(name):
        raise ArchiveError("unexpected validated report name")
    if metadata.get("consensus_trend") and runner_temp:
        return Path(runner_temp) / "valuation-private" / name
    return folder / name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, help="Retry archive using an already verified Telegram workbook")
    args = parser.parse_args()
    folder = Path(os.getenv("OUTPUT_DIR", "valuation-output"))
    audit = {}

    def finish(status, code):
        if args.file is None:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "archive.json").write_text(
                json.dumps({"status": status, **audit}, indent=2), encoding="utf-8"
            )
        return code

    try:
        report = args.file or report_from_run(folder, os.getenv("RUNNER_TEMP"))
        if report is None:
            print("Archive skipped: no verified production report in this run")
            return finish("skipped_no_report", 0)
        name = REPORT_NAME.fullmatch(report.name)
        if not name or not is_zipfile(report) or report.stat().st_size > MAX_UPLOAD:
            raise ArchiveError("archive needs a valuation_YYYYMMDD_close.xlsx workbook no larger than 5 MiB")
        day = datetime.strptime(name[1], "%Y%m%d").date().isoformat()
        data = report.read_bytes()
    except (ArchiveError, OSError, ValueError, KeyError) as exc:
        print(f"Archive input failed ({type(exc).__name__})")
        return finish("invalid_report", 1)

    failures = 0
    audit["file"] = report.name
    drive_url = None
    with requests.Session() as session:
        for destination, label, upload in (
            ("drive", "Google Drive",
             lambda: archive_drive(session, report, data, os.environ["VALUATION_GOOGLE_OAUTH"])),
            ("notion", "Notion",
             lambda: archive_notion(session, report, data, day, os.environ["VALUATION_NOTION_TOKEN"],
                                    os.environ["VALUATION_NOTION_DATA_SOURCE_ID"], drive_url)),
        ):
            status = "saved"
            try:
                result = upload()
                if destination == "drive":
                    drive_url = result
                print(f"{label}: archive verified")
            except (ArchiveError, ValueError, KeyError, TypeError) as exc:
                status = "failed"
                failures += 1
                reason = str(exc) if isinstance(exc, ArchiveError) else type(exc).__name__
                print(f"::error::{label} archive failed ({reason})")
            audit[destination] = {"status": status,
                                  "finished_at": datetime.now(KST).isoformat(timespec="seconds")}
            finish("in_progress", 0)
    return finish("failed" if failures else "saved", int(failures > 0))


if __name__ == "__main__":
    raise SystemExit(main())
