#!/usr/bin/env python3
"""Tests unitaires pour TASK-UX-26 : reopen, session_mode (cycle/continuous) et --json global CLI."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = PROJECT_ROOT / "plugin"
CLI_SCRIPT = PLUGIN_ROOT / "scripts" / "cli.py"
PROVIDER_SCRIPT = PLUGIN_ROOT / "scripts" / "dashboard_provider.py"
CATALOG_PATH = PLUGIN_ROOT / "config" / "pricing_catalog.json"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from metrics import (  # noqa: E402
    archive_conversation,
    list_pending_sessions,
    load_active_captures,
    load_history,
    load_session_meta,
    record_session_meta,
    start_active_capture,
)
from metrics.lifecycle import load_purge_state, record_suppressed_cid, save_purge_state  # noqa: E402
from metrics.store import reopen_session_metrics  # noqa: E402


def _write_transcript(conv_dir: Path, steps: list) -> Path:
    tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text("\n".join(json.dumps(s, ensure_ascii=False) for s in steps) + "\n", encoding="utf-8")
    return tpath


def _run_cli(args: list, *, env_extra: dict = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-B", str(CLI_SCRIPT), *args],
        text=True,
        encoding="utf-8",
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )


def _run_provider(args: list, *, stdin_obj: dict = None, env_extra: dict = None) -> dict:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, "-B", str(PROVIDER_SCRIPT), *args],
        input=json.dumps(stdin_obj) if stdin_obj is not None else "",
        text=True,
        encoding="utf-8",
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"dashboard_provider rc={proc.returncode}: {proc.stderr}")
    return json.loads(proc.stdout)


class TestReopenAndCli(unittest.TestCase):
    def test_cli_global_json_before_and_after_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "store"
            brain = root / "brain"
            ws = root / "ProjCli"
            ws.mkdir()
            cid = "aa110000-1111-4111-8111-000000000001"
            _write_transcript(
                brain / cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T10:00:00Z", "content": "/gravity build cli"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T10:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 5_000, "cache_read_tokens": 1_000, "output_tokens": 200, "tool_calls": [{"name": "edit_file"}]},
                ],
            )
            env_extra = {"GRAVITY_METRICS_HOME": str(store), "ANTIGRAVITY_BRAIN_DIR": str(brain)}

            # Pre- and post-subcommand --json on start
            p_start_pre = _run_cli(["--json", "start", cid[:8], "--step", "0", "--store", str(store), "--brain-dir", str(brain), "--workspace", str(ws)], env_extra=env_extra)
            self.assertEqual(p_start_pre.returncode, 0, p_start_pre.stderr)
            d_start = json.loads(p_start_pre.stdout)
            self.assertTrue(d_start["ok"])
            self.assertEqual(d_start["session_mode"], "cycle")

            # Pre- and post-subcommand --json on pending
            p_pend_pre = _run_cli(["--json", "pending", "--store", str(store), "--brain-dir", str(brain)], env_extra=env_extra)
            p_pend_post = _run_cli(["pending", "--store", str(store), "--brain-dir", str(brain), "--json"], env_extra=env_extra)
            self.assertEqual(p_pend_pre.returncode, 0, p_pend_pre.stderr)
            self.assertEqual(p_pend_post.returncode, 0, p_pend_post.stderr)
            self.assertEqual(len(json.loads(p_pend_pre.stdout)), 1)
            self.assertEqual(json.loads(p_pend_pre.stdout), json.loads(p_pend_post.stdout))

            # Pre-subcommand --json on record, list, update-meta, inspect, remove, ignore, unignore, purge
            p_rec = _run_cli(["--json", "record", cid, "-l", "cli-run", "--store", str(store), "--brain-dir", str(brain), "--workspace", str(ws)], env_extra=env_extra)
            self.assertEqual(p_rec.returncode, 0, p_rec.stderr)
            self.assertTrue(json.loads(p_rec.stdout)["ok"])

            p_list_pre = _run_cli(["--json", "list", "--store", str(store)], env_extra=env_extra)
            p_list_post = _run_cli(["list", "--store", str(store), "--json"], env_extra=env_extra)
            p_list_both = _run_cli(["--json", "list", "--store", str(store), "--json"], env_extra=env_extra)
            p_list_txt = _run_cli(["list", "--store", str(store)], env_extra=env_extra)
            for proc in (p_list_pre, p_list_post, p_list_both):
                self.assertEqual(proc.returncode, 0, proc.stderr)
                parsed = json.loads(proc.stdout)
                self.assertTrue(parsed["ok"])
                self.assertEqual(parsed["count"], 1)
            self.assertEqual(p_list_txt.returncode, 0)
            self.assertIn("cli-run", p_list_txt.stdout)
            with self.assertRaises(ValueError):
                json.loads(p_list_txt.stdout)

            p_meta = _run_cli(["--json", "update-meta", "cli-run", "-n", "meta-note", "--store", str(store)], env_extra=env_extra)
            self.assertEqual(p_meta.returncode, 0, p_meta.stderr)
            self.assertEqual(json.loads(p_meta.stdout)["record"]["note"], "meta-note")

            p_insp = _run_cli(["--json", "inspect", "cli-run", "--store", str(store), "--brain-dir", str(brain)], env_extra=env_extra)
            self.assertEqual(p_insp.returncode, 0, p_insp.stderr)
            self.assertTrue(json.loads(p_insp.stdout)["ok"])

            p_ign = _run_cli(["--json", "ignore", cid, "--store", str(store), "--brain-dir", str(brain)], env_extra=env_extra)
            self.assertTrue(json.loads(p_ign.stdout)["ok"])
            p_unign = _run_cli(["--json", "unignore", cid, "--store", str(store), "--brain-dir", str(brain)], env_extra=env_extra)
            self.assertTrue(json.loads(p_unign.stdout)["ok"])

            p_rm = _run_cli(["--json", "remove", "cli-run", "--store", str(store)], env_extra=env_extra)
            self.assertTrue(json.loads(p_rm.stdout)["ok"])

            p_purge = _run_cli(["--json", "purge", "--scope", "pending", "--confirm", "--store", str(store), "--brain-dir", str(brain)], env_extra=env_extra)
            self.assertEqual(p_purge.returncode, 0, p_purge.stderr)
            self.assertTrue(json.loads(p_purge.stdout)["ok"])

    def test_session_mode_continuous_no_phases_and_legacy_cycle_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "store"
            brain = root / "brain"
            ws = root / "ProjMode"
            ws.mkdir()

            cid_cont = "bb220000-1111-4111-8111-000000000002"
            cid_noph = "bb220000-1111-4111-8111-000000000003"
            cid_leg = "bb220000-1111-4111-8111-000000000004"

            for cid in (cid_cont, cid_noph, cid_leg):
                _write_transcript(
                    brain / cid,
                    [
                        {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T11:00:00Z", "content": "/goal continuous work"},
                        {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T11:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 4_000, "cache_read_tokens": 0, "output_tokens": 150, "tool_calls": [{"name": "edit_file"}]},
                    ],
                )

            env_extra = {"GRAVITY_METRICS_HOME": str(store), "ANTIGRAVITY_BRAIN_DIR": str(brain)}

            # --continuous on start -> persisted in active_captures and session_meta
            p_start = _run_cli(["--json", "start", cid_cont, "--continuous", "-l", "cont-cap", "--store", str(store), "--brain-dir", str(brain)], env_extra=env_extra)
            self.assertEqual(p_start.returncode, 0, p_start.stderr)
            self.assertEqual(json.loads(p_start.stdout)["session_mode"], "continuous")
            self.assertEqual(load_active_captures(store)[cid_cont]["session_mode"], "continuous")
            self.assertEqual(load_session_meta(store)[cid_cont]["session_mode"], "continuous")

            # record without flag inherits continuous from active capture / session_meta
            p_rec = _run_cli(["--json", "record", cid_cont, "--store", str(store), "--brain-dir", str(brain)], env_extra=env_extra)
            self.assertEqual(p_rec.returncode, 0, p_rec.stderr)
            rec_cont = json.loads(p_rec.stdout)["record"]
            self.assertEqual(rec_cont["session_mode"], "continuous")
            rpt_cont = json.loads((store / "reports" / f"{rec_cont['detail_slug']}.json").read_text(encoding="utf-8"))
            self.assertEqual(rpt_cont["session_mode"], "continuous")

            # --no-phases on add -> persists continuous
            p_add = _run_cli(["add", cid_noph, "--no-phases", "-l", "noph-run", "--full", "--store", str(store), "--brain-dir", str(brain), "--json"], env_extra=env_extra)
            self.assertEqual(p_add.returncode, 0, p_add.stderr)
            self.assertEqual(json.loads(p_add.stdout)["record"]["session_mode"], "continuous")

            # Legacy history entry without session_mode defaults to "cycle" in dashboard_provider
            hist_path = store / "data" / "history.jsonl"
            legacy_rec = {
                "schema_version": 2,
                "status": "archived",
                "label": "legacy-cycle",
                "detail_slug": "legacy-cycle",
                "conversation_id": cid_leg,
                "project": "ProjMode",
                "window_mode": "full_conversation",
                "window_start_step": None,
                "cost_usd": 0.01,
                "agents": 1,
                "llm_calls": 1,
                "cache_hit_rate_pct": 0.0,
            }
            with hist_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(legacy_rec) + "\n")

            view = _run_provider(["--view", "metrics", "--json"], stdin_obj={"params": {}, "context": {"metrics_home": str(store), "brain_dir": str(brain)}}, env_extra=env_extra)
            by_lbl = {r["label"]: r for r in view["records"]}
            self.assertEqual(by_lbl["legacy-cycle"]["session_mode"], "cycle")
            self.assertEqual(by_lbl["cont-cap"]["session_mode"], "continuous")
            self.assertEqual(by_lbl["noph-run"]["session_mode"], "continuous")

            # Invalid session_mode fails closed without writing state
            with self.assertRaises(ValueError):
                start_active_capture("cid-bad", start_step=0, session_mode="bogus", store_dir=store)
            with self.assertRaises(ValueError):
                record_session_meta("cid-bad", project="P", session_mode="bogus", store_dir=store)
            self.assertNotIn("cid-bad", load_active_captures(store))
            self.assertNotIn("cid-bad", load_session_meta(store))

    def test_reopen_cli_and_spi_roundtrip_and_conflict_guard(self) -> None:
        mod_cfg = json.loads((PLUGIN_ROOT / "config" / "module.json").read_text(encoding="utf-8"))
        self.assertIn("reopen", mod_cfg["dashboard"]["actions"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_home = root / "g_home"
            store = g_home / "metrics"
            brain = root / "brain"
            hist_path = store / "data" / "history.jsonl"

            cid_win = "cc330000-1111-4111-8111-000000000001"
            cid_full = "cc330000-1111-4111-8111-000000000002"
            cid_suppressed = "cc330000-1111-4111-8111-000000000099"

            _write_transcript(
                brain / cid_win,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T09:00:00Z", "content": "pre-chat"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T09:00:05Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50, "tool_calls": []},
                    {"step_index": 2, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T09:05:00Z", "content": "/goal build widget"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T09:05:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 3_000, "cache_read_tokens": 500, "output_tokens": 120, "tool_calls": [{"name": "edit_file"}]},
                ],
            )
            _write_transcript(
                brain / cid_full,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T09:10:00Z", "content": "/gravity full task"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T09:10:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 2_000, "cache_read_tokens": 0, "output_tokens": 80, "tool_calls": [{"name": "edit_file"}]},
                ],
            )

            # Watermark + unrelated suppressed cid must remain untouched on reopen
            save_purge_state(store_dir=store, cleared_before_epoch=1700000000.0, suppressed_cids={cid_suppressed: 1700000100.0})

            archive_conversation(
                cid_win, store_dir=store, history_path=hist_path, brain_dir=brain, catalog_path=CATALOG_PATH,
                label="win-sess", note="win note", project="ProjW", from_step=2, session_mode="continuous",
            )
            archive_conversation(
                cid_full, store_dir=store, history_path=hist_path, brain_dir=brain, catalog_path=CATALOG_PATH,
                label="full-sess", note="full note", project="ProjF", full_conversation=True,
            )
            self.assertEqual(len(load_history(hist_path)), 2)

            env_extra = {"GRAVITY_HOME": str(g_home), "GRAVITY_METRICS_HOME": str(store), "ANTIGRAVITY_BRAIN_DIR": str(brain)}

            # 1) CLI reopen windowed session (--json before subcommand)
            p_reopen = _run_cli(["--json", "reopen", "win-sess", "--store", str(store)], env_extra=env_extra)
            self.assertEqual(p_reopen.returncode, 0, p_reopen.stderr)
            re_res = json.loads(p_reopen.stdout)
            self.assertTrue(re_res["ok"])
            self.assertEqual(re_res["conversation_id"], cid_win)
            self.assertEqual(re_res["from_step"], 2)
            self.assertFalse(re_res["full_conversation"])
            self.assertEqual(re_res["session_mode"], "continuous")
            self.assertEqual(re_res["label"], "win-sess")
            self.assertEqual(re_res["project"], "ProjW")

            caps = load_active_captures(store)
            self.assertIn(cid_win, caps)
            self.assertEqual(caps[cid_win]["from_step"], 2)
            self.assertEqual(caps[cid_win]["start_step"], 2)
            self.assertFalse(caps[cid_win]["full_conversation"])
            self.assertEqual(caps[cid_win]["label"], "win-sess")
            self.assertEqual(caps[cid_win]["project"], "ProjW")
            self.assertEqual(caps[cid_win]["session_mode"], "continuous")
            self.assertEqual(len(load_history(hist_path)), 1)

            # Pending + dashboard_provider surface reopened capture with session_mode
            pend = list_pending_sessions(brain, hist_path, store_dir=store)
            self.assertEqual([p["conversation_id"] for p in pend], [cid_win])
            view = _run_provider(["--view", "metrics", "--json"], stdin_obj={"params": {}, "context": {"metrics_home": str(store), "brain_dir": str(brain)}}, env_extra=env_extra)
            pend_dash = {p["conversation_id"]: p for p in view["pending_sessions"]}
            self.assertEqual(pend_dash[cid_win]["session_mode"], "continuous")

            # Re-archiving preserves from_step, label, project, note, session_mode
            re_arch, _, _ = archive_conversation(cid_win, store_dir=store, history_path=hist_path, brain_dir=brain, catalog_path=CATALOG_PATH)
            self.assertEqual(re_arch["window_start_step"], 2)
            self.assertEqual(re_arch["label"], "win-sess")
            self.assertEqual(re_arch["project"], "ProjW")
            self.assertEqual(re_arch["note"], "win note")
            self.assertEqual(re_arch["session_mode"], "continuous")
            self.assertNotIn(cid_win, load_active_captures(store))

            # 2) SPI action reopen on full_conversation session
            spi_res = _run_provider(
                ["--action", "reopen", "--json"],
                stdin_obj={"params": {"target": "full-sess"}, "context": {"metrics_home": str(store), "brain_dir": str(brain)}},
                env_extra=env_extra,
            )
            self.assertTrue(spi_res["ok"])
            self.assertTrue(spi_res["full_conversation"])
            self.assertIsNone(spi_res["from_step"])
            self.assertEqual(spi_res["session_mode"], "cycle")
            caps2 = load_active_captures(store)
            self.assertTrue(caps2[cid_full]["full_conversation"])
            self.assertIsNone(caps2[cid_full]["from_step"])

            # Re-archiving full reopened capture preserves full_conversation mode
            re_full, _, _ = archive_conversation(cid_full, store_dir=store, history_path=hist_path, brain_dir=brain, catalog_path=CATALOG_PATH)
            self.assertEqual(re_full["window_mode"], "full_conversation")
            self.assertIsNone(re_full["window_start_step"])
            self.assertEqual(re_full["label"], "full-sess")
            self.assertEqual(re_full["project"], "ProjF")

            # 3) Conflict guard: active capture already exists -> clean failure, zero data loss
            start_active_capture(cid_full, start_step=0, label="active-conflict", store_dir=store, overwrite=True)
            hist_before = load_history(hist_path)
            p_conflict = _run_cli(["reopen", "full-sess", "--store", str(store), "--json"], env_extra=env_extra)
            self.assertEqual(p_conflict.returncode, 1)
            self.assertFalse(json.loads(p_conflict.stdout)["ok"])
            spi_conflict = _run_provider(
                ["--action", "reopen", "--target", "full-sess", "--json"],
                stdin_obj={"params": {}, "context": {"metrics_home": str(store), "brain_dir": str(brain)}},
                env_extra=env_extra,
            )
            self.assertFalse(spi_conflict["ok"])
            self.assertEqual(load_history(hist_path), hist_before)
            self.assertEqual(load_active_captures(store)[cid_full]["label"], "active-conflict")

            # 4) Missing target & invalid session_mode fail cleanly
            p_miss = _run_cli(["reopen", "does-not-exist", "--store", str(store), "--json"], env_extra=env_extra)
            self.assertEqual(p_miss.returncode, 1)
            self.assertFalse(json.loads(p_miss.stdout)["ok"])
            with self.assertRaises(ValueError):
                reopen_session_metrics("win-sess", store_dir=store, history_path=hist_path, session_mode="invalid")

            # Watermark and unrelated suppressed cid were NOT resurrected
            pstate = load_purge_state(store)
            self.assertEqual(pstate["cleared_before_epoch"], 1700000000.0)
            self.assertIn(cid_suppressed, pstate["suppressed_cids"])


if __name__ == "__main__":
    unittest.main()
