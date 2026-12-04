#!/usr/bin/env python3
"""Tests unitaires pour plugin/metrics/store.py et history.py (confinement reports, session_mode, diaulos)."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = PROJECT_ROOT / "plugin"
CATALOG_PATH = PLUGIN_ROOT / "config" / "pricing_catalog.json"
CLI_SCRIPT = PLUGIN_ROOT / "scripts" / "cli.py"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from metrics import (  # noqa: E402
    archive_conversation,
    collect_run_metrics,
    load_history,
    load_session_for_inspect,
    record_session_meta,
    save_history,
    start_active_capture,
    to_session_record,
    update_session_metadata,
)
import metrics.diaulos_metrics as diaulos_metrics  # noqa: E402
from metrics.provider_cache import clear_history_cache, load_history_cached  # noqa: E402
import metrics.store as metrics_store  # noqa: E402


def _write_transcript(conv_dir: Path, lines: list) -> Path:
    tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return tpath


class TestStoreConfinementAndModes(unittest.TestCase):
    def test_confined_reports_inspect_and_update_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "store"
            brain = root / "brain"
            hist = store / "data" / "history.jsonl"
            reports_dir = store / "reports"
            reports_dir.mkdir(parents=True, exist_ok=True)

            outside_json = root / "outside.json"
            outside_json.write_text(json.dumps({"secret": "do-not-read-or-unlink"}), encoding="utf-8")
            outside_md = root / "outside.md"
            outside_md.write_text("# outside\n", encoding="utf-8")

            cid_trav = "1111aaaa-1111-4111-8111-111111111101"
            cid_sym = "1111aaaa-1111-4111-8111-111111111102"
            cid_sym_md = "1111aaaa-1111-4111-8111-111111111103"
            _write_transcript(
                brain / cid_sym_md,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-04T08:00:00Z", "content": "/gravity build sym"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-04T08:00:10Z", "model": "gemini-4-neon", "input_tokens": 500, "output_tokens": 50, "tool_calls": [{"name": "edit_file"}]},
                ],
            )
            save_history(
                hist,
                [
                    {"conversation_id": cid_trav, "status": "archived", "label": "trav-run", "detail_slug": "../outside"},
                    {"conversation_id": cid_sym, "status": "archived", "label": "sym-run", "detail_slug": "sym-json"},
                ],
            )
            archive_conversation(
                cid_sym_md, store_dir=store, history_path=hist, brain_dir=brain, catalog_path=CATALOG_PATH, label="sym-md-only",
            )

            # 1) Traversal detail_slug must never read or unlink ../outside.{json,md}
            with self.assertRaises(FileNotFoundError):
                load_session_for_inspect("trav-run", store_dir=store, history_path=hist, brain_dir=brain, catalog_path=CATALOG_PATH)
            update_session_metadata("trav-run", store_dir=store, history_path=hist, label="trav-renamed")
            self.assertTrue(outside_json.is_file())
            self.assertTrue(outside_md.is_file())

            # 2) Symlinked reports/{slug}.json and reports/{slug}.md must never be followed or unlinked
            has_sym = False
            try:
                (reports_dir / "sym-json.json").symlink_to(outside_json)
                (reports_dir / "sym-md-only.md").unlink(missing_ok=True)
                (reports_dir / "sym-md-only.md").symlink_to(outside_md)
                has_sym = True
            except OSError:
                has_sym = False

            if has_sym:
                with self.assertRaises(FileNotFoundError):
                    load_session_for_inspect("sym-run", store_dir=store, history_path=hist, brain_dir=brain, catalog_path=CATALOG_PATH)
                update_session_metadata("sym-run", store_dir=store, history_path=hist, label="sym-renamed")
                self.assertTrue(outside_json.is_file())

                update_session_metadata("sym-md-only", store_dir=store, history_path=hist, project="ProjSym")
                self.assertEqual(outside_md.read_text(encoding="utf-8"), "# outside\n")

                update_session_metadata("sym-md-only", store_dir=store, history_path=hist, label="sym-md-renamed")
                self.assertTrue(outside_md.is_file())
                self.assertTrue((reports_dir / "sym-md-renamed.json").is_file())
                self.assertTrue((reports_dir / "sym-md-renamed.md").is_file())

    def test_archive_and_cli_add_propagate_continuous_session_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "store"
            brain = root / "brain"
            hist = store / "data" / "history.jsonl"

            cid = "2222bbbb-2222-4222-8222-222222222201"
            _write_transcript(
                brain / cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-04T09:00:00Z", "content": "/gravity build feature"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-04T09:00:10Z", "model": "gemini-4-neon", "input_tokens": 1_000, "output_tokens": 100, "tool_calls": [{"name": "edit_file", "arguments": {"Path": "a.py"}}]},
                ],
            )
            with mock.patch.object(metrics_store, "collect_run_metrics", wraps=collect_run_metrics) as m_collect:
                saved_rec, _, metrics = archive_conversation(
                    cid,
                    store_dir=store,
                    history_path=hist,
                    brain_dir=brain,
                    catalog_path=CATALOG_PATH,
                    label="cont-arch",
                    session_mode="continuous",
                )
            self.assertEqual(m_collect.call_args.kwargs.get("session_mode"), "continuous")
            self.assertEqual(saved_rec["session_mode"], "continuous")
            self.assertEqual(metrics["session_mode"], "continuous")
            self.assertEqual(metrics["milestones"]["mode"], "continuous")

            cid_cli = "2222bbbb-2222-4222-8222-222222222202"
            _write_transcript(
                brain / cid_cli,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-04T09:05:00Z", "content": "/gravity build cli"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-04T09:05:10Z", "model": "gemini-4-neon", "input_tokens": 800, "output_tokens": 80, "tool_calls": [{"name": "edit_file", "arguments": {"Path": "b.py"}}]},
                ],
            )
            proc = subprocess.run(
                [sys.executable, "-B", str(CLI_SCRIPT), "add", cid_cli, "--continuous", "-l", "cli-cont", "--store", str(store), "--brain-dir", str(brain), "--json"],
                text=True, encoding="utf-8", capture_output=True, timeout=15, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertTrue(out["ok"])
            self.assertEqual(out["record"]["session_mode"], "continuous")
            det = json.loads((store / "reports" / f"{out['record']['detail_slug']}.json").read_text(encoding="utf-8"))
            self.assertEqual(det["session_mode"], "continuous")
            self.assertEqual(det["milestones"]["mode"], "continuous")

            # Auto-detection of continuous mode (/goal) MUST NOT be overridden when session_mode=None
            # even if active_captures.json / session_meta.json carry default "cycle"
            cid_auto = "2222bbbb-2222-4222-8222-222222222203"
            _write_transcript(
                brain / cid_auto,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-04T09:10:00Z", "content": "/goal explore continuous signals"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-04T09:10:10Z", "model": "gemini-4-neon", "input_tokens": 900, "output_tokens": 90, "tool_calls": [{"name": "read_file", "arguments": {"Path": "README.md"}}]},
                ],
            )
            start_active_capture(cid_auto, start_step=0, label="auto-goal", store_dir=store)
            record_session_meta(cid_auto, project="ProjAuto", session_mode="cycle", store_dir=store)
            auto_rec, _, auto_metrics = archive_conversation(
                cid_auto,
                store_dir=store,
                history_path=hist,
                brain_dir=brain,
                catalog_path=CATALOG_PATH,
                label="auto-goal-arch",
                session_mode=None,
            )
            self.assertEqual(auto_rec["session_mode"], "continuous")
            self.assertEqual(auto_metrics["session_mode"], "continuous")
            self.assertEqual(auto_metrics["milestones"]["mode"], "continuous")

    def test_to_session_record_persists_compact_diaulos_and_cached_history_skips_report_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "store"
            brain = root / "brain"
            hist = store / "data" / "history.jsonl"

            cid = "3333cccc-3333-4333-8333-333333333301"
            _write_transcript(
                brain / cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-04T09:10:00Z", "content": '<bridge-message from="claude:abc" body="SECRET_BODY">ping</bridge-message>'},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-04T09:10:05Z", "model": "gemini-4-neon", "input_tokens": 500, "output_tokens": 50, "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": 'python3 bridge.py send claude:abc "SECRET_REPLY"'}}]},
                ],
            )
            saved_rec, _, metrics = archive_conversation(
                cid, store_dir=store, history_path=hist, brain_dir=brain, catalog_path=CATALOG_PATH, label="diaulos-hist",
            )
            rec_direct = to_session_record(metrics, label="diaulos-hist")
            for rec in (saved_rec, rec_direct):
                self.assertIsInstance(rec.get("diaulos"), dict)
                self.assertEqual(rec["diaulos"]["peer_turns_in"], 1)
                self.assertEqual(rec["diaulos"]["peer_turns_out"], 1)
                self.assertEqual(rec["diaulos"]["peer_turns_total"], 2)
                self.assertNotIn("SECRET_BODY", json.dumps(rec))
                self.assertNotIn("SECRET_REPLY", json.dumps(rec))

            clear_history_cache()
            with mock.patch.object(diaulos_metrics, "_read_report_diaulos_ro", side_effect=AssertionError("ne doit pas relire reports/*.json")) as m_read:
                cached = load_history_cached(hist, [])
                m_read.assert_not_called()
            self.assertEqual(len(cached), 1)
            self.assertEqual(cached[0]["diaulos"]["peer_turns_total"], 2)


if __name__ == "__main__":
    unittest.main()
