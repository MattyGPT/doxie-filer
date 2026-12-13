import importlib.machinery
import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from doxie_filer import core

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_bin(name: str, mod_name: str):
    path = REPO_ROOT / "bin" / name
    loader = importlib.machinery.SourceFileLoader(mod_name, str(path))
    spec = importlib.util.spec_from_loader(mod_name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


filer_web = _load_bin("doxie-filer-web", "doxie_filer_web_mod")
auto_export = _load_bin("doxie-auto-export", "doxie_auto_export_mod")


def _wait_idle(batch, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not batch.status().get("running"):
            return
        time.sleep(0.02)
    raise AssertionError("BatchAnalyzer did not finish in time")


class TestAutoAnalyze(unittest.TestCase):
    def _make_cfg(self, root: Path, **overrides) -> dict:
        inbox = root / "Scans"
        archive = root / "Archive"
        inbox.mkdir(exist_ok=True)
        archive.mkdir(exist_ok=True)
        cfg = {
            "inbox_dir": inbox,
            "target_root": archive,
            "lmstudio_url": "http://127.0.0.1:1234",
            "model_fast": "qwen/qwen3.5-4b",
            "model_strong": "qwen/qwen3.8-27b",
            "listen_addr": "127.0.0.1:8401",
            "context_length": 16384,
            "profile": core.load_profile(root / "missing.json"),
            "auto_analyze": True,
            "auto_analyze_poll_sec": 5.0,
            "auto_analyze_tier": "fast",
        }
        cfg.update(overrides)
        return cfg

    def test_config_auto_analyze_env_overrides(self):
        with mock.patch.dict(
            os.environ,
            {
                "DOXIE_AUTO_ANALYZE": "0",
                "DOXIE_AUTO_ANALYZE_POLL_SEC": "12",
                "DOXIE_AUTO_ANALYZE_TIER": "strong",
            },
            clear=False,
        ):
            cfg = core.get_config()
            self.assertFalse(cfg["auto_analyze"])
            self.assertEqual(cfg["auto_analyze_poll_sec"], 12.0)
            self.assertEqual(cfg["auto_analyze_tier"], "strong")

    def test_batch_queues_additional_files_while_running(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            cfg = self._make_cfg(root)
            pdf1 = cfg["inbox_dir"] / "scan1.pdf"
            pdf2 = cfg["inbox_dir"] / "scan2.pdf"
            pdf1.write_bytes(b"%PDF-1.4\n1\n")
            pdf2.write_bytes(b"%PDF-1.4\n2\n")

            started_first = threading.Event()
            release_first = threading.Event()
            seen: list[str] = []

            def fake_rec(pdf: Path, cfg=None, tier="fast", bypass_cache=False):
                seen.append(pdf.name)
                if pdf.name == "scan1.pdf":
                    started_first.set()
                    release_first.wait(timeout=2.0)
                return {"recommended_folder": "Unsorted", "fallback": False, "model": "test"}

            batch = filer_web.BatchAnalyzer()
            with (
                mock.patch.object(core, "STATE_DIR", state_dir),
                mock.patch.object(core, "CACHE_FILE", state_dir / "rec-cache.json"),
                mock.patch.object(core, "recommend_for_pdf", side_effect=fake_rec),
            ):
                st1 = batch.start(cfg, names=["scan1.pdf"], source="auto")
                self.assertTrue(st1["running"])
                self.assertTrue(started_first.wait(timeout=2.0))

                st2 = batch.start(cfg, names=["scan2.pdf"], source="auto")
                self.assertTrue(st2["running"])
                self.assertEqual(st2["total"], 2)

                release_first.set()
                _wait_idle(batch)

            self.assertEqual(seen, ["scan1.pdf", "scan2.pdf"])

    def test_batch_failure_backoff_and_manual_bypass(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            cfg = self._make_cfg(root)
            pdf = cfg["inbox_dir"] / "fail.pdf"
            pdf.write_bytes(b"%PDF-1.4\nfail\n")

            calls = 0

            def fake_fail(pdf_path: Path, cfg=None, tier="fast", bypass_cache=False):
                nonlocal calls
                calls += 1
                return {"recommended_folder": "Unsorted", "fallback": True, "model": "heuristic-fallback"}

            batch = filer_web.BatchAnalyzer()
            with (
                mock.patch.object(core, "STATE_DIR", state_dir),
                mock.patch.object(core, "CACHE_FILE", state_dir / "rec-cache.json"),
                mock.patch.object(core, "recommend_for_pdf", side_effect=fake_fail),
            ):
                batch.start(cfg, source="auto")
                _wait_idle(batch)
                self.assertEqual(calls, 1)

                # Immediate auto re-trigger should be skipped due to backoff
                st = batch.start(cfg, source="auto")
                self.assertFalse(st["running"])
                self.assertEqual(calls, 1)

                # Manual trigger bypasses backoff
                batch.start(cfg, source="manual")
                _wait_idle(batch)
                self.assertEqual(calls, 2)

    def test_watcher_waits_for_settle_then_triggers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            cfg = self._make_cfg(root)
            pdf = cfg["inbox_dir"] / "fresh.pdf"
            pdf.write_bytes(b"%PDF-1.4\nfresh\n")
            mtime = pdf.stat().st_mtime

            batch = filer_web.BatchAnalyzer()
            watcher = filer_web.AutoAnalyzeWatcher(batch)

            with (
                mock.patch.object(core, "STATE_DIR", state_dir),
                mock.patch.object(core, "CACHE_FILE", state_dir / "rec-cache.json"),
                mock.patch.object(core, "SETTINGS_FILE", state_dir / "filer-settings.json"),
                mock.patch.object(batch, "start", return_value={"running": True}) as mock_start,
            ):
                # Brand-new file (age = 1s): first poll records it but waits to settle
                res1 = watcher.poll_once(cfg, now_wall=mtime + 1.0)
                self.assertIsNone(res1)
                mock_start.assert_not_called()

                # Second stable poll: now ready!
                res2 = watcher.poll_once(cfg, now_wall=mtime + 2.0)
                self.assertIsNotNone(res2)
                mock_start.assert_called_once_with(
                    cfg,
                    tier="fast",
                    force=False,
                    names=["fresh.pdf"],
                    source="auto",
                )

    def test_watcher_respects_disabled_toggle(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            cfg = self._make_cfg(root)
            pdf = cfg["inbox_dir"] / "old.pdf"
            pdf.write_bytes(b"%PDF-1.4\nold\n")
            mtime = pdf.stat().st_mtime

            batch = filer_web.BatchAnalyzer()
            batch.set_auto_enabled(False)
            watcher = filer_web.AutoAnalyzeWatcher(batch)

            with (
                mock.patch.object(core, "STATE_DIR", state_dir),
                mock.patch.object(core, "CACHE_FILE", state_dir / "rec-cache.json"),
                mock.patch.object(batch, "start") as mock_start,
            ):
                res = watcher.poll_once(cfg, now_wall=mtime + 60.0)
                self.assertIsNone(res)
                mock_start.assert_not_called()

    def test_auto_export_trigger_filer_analyze(self):
        captured: dict = {}

        class FakeResp:
            status = 202

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            captured["timeout"] = timeout
            return FakeResp()

        cfg = {
            "auto_analyze": True,
            "filer_url": "http://127.0.0.1:8401",
            "auto_analyze_tier": "fast",
        }
        with mock.patch.object(auto_export.urllib.request, "urlopen", side_effect=fake_urlopen):
            ok = auto_export.trigger_filer_analyze(cfg, "2026-12-13_08-30-00_acme.pdf")
        self.assertTrue(ok)
        self.assertEqual(captured["url"], "http://127.0.0.1:8401/api/analyze-all")
        self.assertEqual(
            captured["body"],
            {
                "tier": "fast",
                "force": False,
                "source": "auto",
                "names": ["2026-12-13_08-30-00_acme.pdf"],
            },
        )

        # Disabled config does not fire request
        cfg_off = dict(cfg, auto_analyze=False)
        with mock.patch.object(auto_export.urllib.request, "urlopen") as mock_open:
            self.assertFalse(auto_export.trigger_filer_analyze(cfg_off, "foo.pdf"))
            mock_open.assert_not_called()

    def test_default_tier_is_strong_and_persists_across_restarts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_dir = root / "state"
            settings_file = state_dir / "filer-settings.json"
            with (
                mock.patch.object(core, "STATE_DIR", state_dir),
                mock.patch.object(core, "SETTINGS_FILE", settings_file),
                mock.patch.object(core, "load_env_file", return_value={}),
                mock.patch.dict(os.environ, {}, clear=False),
            ):
                os.environ.pop("DOXIE_AUTO_ANALYZE_TIER", None)
                cfg = core.get_config()
                self.assertEqual(cfg["auto_analyze_tier"], "strong")

                batch1 = filer_web.BatchAnalyzer()
                self.assertEqual(batch1.default_tier(cfg), "strong")
                self.assertFalse(batch1.has_saved_tier())

                # User switches to fast in the UI — persisted to filer-settings.json
                batch1.set_default_tier("fast", persist=True)
                self.assertEqual(batch1.default_tier(cfg), "fast")
                self.assertTrue(settings_file.is_file())

                # New BatchAnalyzer (simulating service restart) restores saved tier
                batch2 = filer_web.BatchAnalyzer()
                self.assertEqual(batch2.default_tier(cfg), "fast")
                self.assertTrue(batch2.has_saved_tier())

                # Switching back to strong persists cleanly too
                batch2.set_default_tier("strong", persist=True)
                batch3 = filer_web.BatchAnalyzer()
                self.assertEqual(batch3.default_tier(cfg), "strong")

                with self.assertRaises(ValueError):
                    batch3.set_default_tier("invalid")


if __name__ == "__main__":
    unittest.main()
