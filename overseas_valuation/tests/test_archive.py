import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from overseas_valuation.archive import FOLDER_KEY, FOLDER_NAME, main, report_from_run


def _write_dummy_xlsx(path: Path):
    with ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", "<workbook/>")


class OverseasArchiveTests(unittest.TestCase):
    def test_report_from_run_respects_archive_ready_and_temp_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            temp_dir = Path(tmp) / "runner"
            out.mkdir()
            (out / "run.json").write_text(
                json.dumps({"file": "overseas_valuation_20261216.xlsx", "archive_ready": False}),
                encoding="utf-8",
            )
            self.assertIsNone(report_from_run(out, str(temp_dir)))

            (out / "run.json").write_text(
                json.dumps({"file": "overseas_valuation_20261216.xlsx", "archive_ready": True}),
                encoding="utf-8",
            )
            self.assertEqual(
                report_from_run(out, str(temp_dir)),
                temp_dir / "overseas_valuation_20261216.xlsx",
            )

    def test_main_archives_drive_and_skips_unconfigured_notion(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            temp_dir = Path(tmp) / "runner"
            out.mkdir()
            temp_dir.mkdir()
            report = temp_dir / "overseas_valuation_20261216.xlsx"
            _write_dummy_xlsx(report)
            (out / "run.json").write_text(
                json.dumps({"file": report.name, "archive_ready": True}),
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {
                    "OUTPUT_DIR": str(out),
                    "REPORT_OUTPUT_DIR": str(temp_dir),
                    "VALUATION_GOOGLE_OAUTH": "{}",
                    "VALUATION_NOTION_TOKEN": "tok",
                },
                clear=True,
            ), patch("overseas_valuation.archive.archive_drive", return_value="https://drive.google.com/file/d/1/view") as drv, patch(
                "overseas_valuation.archive.archive_notion"
            ) as ntn, patch("sys.argv", ["archive"]):
                code = main()
            self.assertEqual(code, 0)
            drv.assert_called_once()
            self.assertEqual(drv.call_args.kwargs["folder_key"], FOLDER_KEY)
            self.assertEqual(drv.call_args.kwargs["folder_name"], FOLDER_NAME)
            ntn.assert_not_called()
            audit = json.loads((out / "archive.json").read_text(encoding="utf-8"))
            self.assertEqual(audit["status"], "saved")
            self.assertEqual(audit["drive"]["status"], "saved")
            self.assertEqual(audit["notion"]["status"], "skipped_not_configured")

    def test_main_archives_both_drive_and_notion_when_configured(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            out.mkdir()
            report = out / "overseas_valuation_20261216.xlsx"
            _write_dummy_xlsx(report)
            (out / "run.json").write_text(
                json.dumps({"file": report.name, "archive_ready": True}),
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {
                    "OUTPUT_DIR": str(out),
                    "VALUATION_GOOGLE_OAUTH": "{}",
                    "VALUATION_NOTION_TOKEN": "tok",
                    "OVERSEAS_NOTION_DATA_SOURCE_ID": "00000000-0000-0000-0000-000000000001",
                },
                clear=True,
            ), patch("overseas_valuation.archive.archive_drive", return_value="https://drive.google.com/file/d/abc/view"), patch(
                "overseas_valuation.archive.archive_notion"
            ) as ntn, patch("sys.argv", ["archive"]):
                code = main()
            self.assertEqual(code, 0)
            ntn.assert_called_once()
            self.assertEqual(ntn.call_args.args[3], "2026-12-16")
            self.assertEqual(ntn.call_args.args[5], "00000000-0000-0000-0000-000000000001")
            self.assertEqual(ntn.call_args.args[6], "https://drive.google.com/file/d/abc/view")
            audit = json.loads((out / "archive.json").read_text(encoding="utf-8"))
            self.assertEqual(audit["status"], "saved")
            self.assertEqual(audit["notion"]["status"], "saved")

    def test_main_rejects_non_overseas_filename(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            out.mkdir()
            wrong = out / "valuation_20261216_close.xlsx"
            _write_dummy_xlsx(wrong)
            with patch.dict(os.environ, {"OUTPUT_DIR": str(out)}, clear=True), patch(
                "sys.argv", ["archive", "--file", str(wrong)]
            ):
                code = main()
            self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
