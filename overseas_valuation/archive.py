"""Archive the verified overseas workbook in dedicated Google Drive and Notion containers."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
from zipfile import is_zipfile

import requests

from valuation.archive import ArchiveError, MAX_UPLOAD, archive_drive, archive_notion

from .data import KST

REPORT_NAME = re.compile(r"overseas_valuation_(\d{8})\.xlsx")
FOLDER_KEY = "overseas-valuation-folder-v1"
FOLDER_NAME = "해외주식 밸류에이션 보관함"


def report_from_run(folder, report_output_dir=None):
    log = folder / "run.json"
    if not log.is_file():
        return None
    metadata = json.loads(log.read_text(encoding="utf-8"))
    if metadata.get("archive_ready") is not True:
        return None
    name = metadata["file"]
    if not REPORT_NAME.fullmatch(name):
        raise ArchiveError("unexpected validated overseas report name")
    if report_output_dir:
        return Path(report_output_dir) / name
    return folder / name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, help="Retry archive using an already verified overseas workbook")
    args = parser.parse_args()
    folder = Path(os.getenv("OUTPUT_DIR", "overseas-output"))
    audit = {}

    def finish(status, code):
        if args.file is None:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "archive.json").write_text(
                json.dumps({"status": status, **audit}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        return code

    try:
        report = args.file or report_from_run(folder, os.getenv("REPORT_OUTPUT_DIR"))
        if report is None:
            print("Archive skipped: no verified production overseas report in this run")
            return finish("skipped_no_report", 0)
        name = REPORT_NAME.fullmatch(report.name)
        if not name or not is_zipfile(report) or report.stat().st_size > MAX_UPLOAD:
            raise ArchiveError("archive needs an overseas_valuation_YYYYMMDD.xlsx workbook no larger than 5 MiB")
        day = datetime.strptime(name[1], "%Y%m%d").date().isoformat()
        data = report.read_bytes()
    except (ArchiveError, OSError, ValueError, KeyError) as exc:
        print(f"Archive input failed ({type(exc).__name__})")
        return finish("invalid_report", 1)

    failures = 0
    audit["file"] = report.name
    drive_url = None
    with requests.Session() as session:
        # 1. Google Drive (dedicated "해외주식 밸류에이션 보관함")
        drive_status = "saved"
        try:
            drive_url = archive_drive(
                session,
                report,
                data,
                os.environ["VALUATION_GOOGLE_OAUTH"],
                folder_key=FOLDER_KEY,
                folder_name=FOLDER_NAME,
            )
            print("Google Drive: overseas archive verified")
        except (ArchiveError, ValueError, KeyError, TypeError) as exc:
            drive_status = "failed"
            failures += 1
            reason = str(exc) if isinstance(exc, ArchiveError) else type(exc).__name__
            print(f"::error::Google Drive overseas archive failed ({reason})")
        audit["drive"] = {
            "status": drive_status,
            "finished_at": datetime.now(KST).isoformat(timespec="seconds"),
        }
        finish("in_progress", 0)

        # 2. Notion (dedicated OVERSEAS_NOTION_DATA_SOURCE_ID; skip cleanly if unconfigured)
        source_id = (os.getenv("OVERSEAS_NOTION_DATA_SOURCE_ID") or "").strip()
        if not source_id:
            print("Notion archive skipped: OVERSEAS_NOTION_DATA_SOURCE_ID not configured")
            audit["notion"] = {
                "status": "skipped_not_configured",
                "finished_at": datetime.now(KST).isoformat(timespec="seconds"),
            }
        else:
            notion_status = "saved"
            try:
                archive_notion(
                    session,
                    report,
                    data,
                    day,
                    os.environ["VALUATION_NOTION_TOKEN"],
                    source_id,
                    drive_url,
                )
                print("Notion: overseas archive verified")
            except (ArchiveError, ValueError, KeyError, TypeError) as exc:
                notion_status = "failed"
                failures += 1
                reason = str(exc) if isinstance(exc, ArchiveError) else type(exc).__name__
                print(f"::error::Notion overseas archive failed ({reason})")
            audit["notion"] = {
                "status": notion_status,
                "finished_at": datetime.now(KST).isoformat(timespec="seconds"),
            }
        finish("in_progress", 0)

    return finish("failed" if failures else "saved", int(failures > 0))


if __name__ == "__main__":
    raise SystemExit(main())
