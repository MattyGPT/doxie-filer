import importlib.machinery
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

RENAME_BIN = Path(__file__).resolve().parent.parent / "bin" / "doxie-rename"
_loader = importlib.machinery.SourceFileLoader("doxie_rename_mod", str(RENAME_BIN))
_spec = importlib.util.spec_from_loader("doxie_rename_mod", _loader)
assert _spec is not None
doxie_rename = importlib.util.module_from_spec(_spec)
_loader.exec_module(doxie_rename)


class TestDoxieRename(unittest.TestCase):
    def test_is_already_clean_iso(self):
        self.assertTrue(doxie_rename.is_already_clean_iso("2026-11-20 Acme Auto Insurance Renewal.pdf"))
        self.assertFalse(doxie_rename.is_already_clean_iso("2023-10-05 08-15-54.pdf"))
        self.assertFalse(doxie_rename.is_already_clean_iso("2026-11-24_10-45-35_cvs-pharmacy.pdf"))
        self.assertFalse(doxie_rename.is_already_clean_iso("2024-04-04 Doxie Scan.pdf"))
        self.assertFalse(doxie_rename.is_already_clean_iso("Doxie - 2024-09-30 09-50-13.pdf"))

    def test_try_compact_ymd_standardize(self):
        self.assertEqual(
            doxie_rename.try_compact_ymd_standardize("20170320 Inspection and Rear Brake Pads.pdf"),
            "2017-03-20 Inspection and Rear Brake Pads.pdf",
        )
        self.assertIsNone(doxie_rename.try_compact_ymd_standardize("20130519 Sent Fax M0600434131394996700.pdf"))
        self.assertIsNone(doxie_rename.try_compact_ymd_standardize("20170320.pdf"))

    def test_safe_rename_collision_and_undo(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            existing = d / "2026-01-01 Receipt.pdf"
            existing.write_bytes(b"%PDF-1.4\n1\n")
            src = d / "Doxie - 2026-01-01.pdf"
            src.write_bytes(b"%PDF-1.4\n2\n")

            dest = doxie_rename.safe_rename_in_place(src, "2026-01-01 receipt.pdf", dry_run=False)
            self.assertEqual(dest.parent, d)
            self.assertEqual(dest.name, "2026-01-01 receipt (2).pdf")
            self.assertFalse(src.exists())
            self.assertTrue(dest.is_file())

            log_path = d / "run.jsonl"
            log_path.write_text(
                json.dumps({"status": "renamed", "old_path": str(src), "new_path": str(dest)}) + "\n",
                encoding="utf-8",
            )
            doxie_rename.run_undo(log_path, dry_run=False)
            self.assertTrue(src.is_file())
            self.assertFalse(dest.exists())

    def test_list_clean_siblings_and_prompt(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "2026-12-11 Acme Corp Pay Statement - Period 11-29-2026 to 12-12-2026.pdf").write_bytes(b"%PDF")
            (d / "2026-11-27 Acme Corp Pay Statement - Period 11-15-2026 to 11-28-2026.pdf").write_bytes(b"%PDF")
            (d / "download2.pdf").write_bytes(b"%PDF")
            target = d / "download3.pdf"
            target.write_bytes(b"%PDF")

            siblings = doxie_rename.list_clean_siblings(target)
            self.assertEqual(
                siblings,
                [
                    "2026-12-11 Acme Corp Pay Statement - Period 11-29-2026 to 12-12-2026.pdf",
                    "2026-11-27 Acme Corp Pay Statement - Period 11-15-2026 to 11-28-2026.pdf",
                ],
            )
            sys_p, usr_p = doxie_rename.build_rename_prompt(
                "Taxes",
                "download3.pdf",
                "Pay Statement",
                {},
                use_vision=False,
                sibling_names=siblings,
                validate_content=True,
            )
            self.assertIn("VALIDATE against the PDF content", sys_p)
            self.assertIn("Existing sibling PDFs in this folder", usr_p)
            self.assertIn("2026-12-11 Acme Corp Pay Statement", usr_p)

    def test_seed_rename_state_respects_seed_log_errors(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "archive"
            root.mkdir()
            ok_pdf = root / "2026-01-01 Clean.pdf"
            err_pdf = root / "2022 Bad.pdf"
            new_pdf = root / "download.pdf"
            for p in (ok_pdf, err_pdf, new_pdf):
                p.write_bytes(b"%PDF-1.4\n")

            log_path = Path(td) / "seed.jsonl"
            log_path.write_text(
                "\n".join(
                    [
                        json.dumps({"status": "kept_clean_iso", "old_path": str(ok_pdf), "new_path": str(ok_pdf)}),
                        json.dumps({"status": "error", "old_path": str(err_pdf), "new_path": str(err_pdf)}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            state_path = Path(td) / "state.json"
            seeded, unseeded = doxie_rename.seed_rename_state(root, set(), state_path, from_log=log_path)
            self.assertEqual(seeded, 1)
            self.assertEqual(unseeded, 2)
            state = doxie_rename.load_rename_state(state_path)
            self.assertIn(str(ok_pdf.resolve()), state["files"])
            self.assertNotIn(str(err_pdf.resolve()), state["files"])
            self.assertNotIn(str(new_pdf.resolve()), state["files"])


if __name__ == "__main__":
    unittest.main()
