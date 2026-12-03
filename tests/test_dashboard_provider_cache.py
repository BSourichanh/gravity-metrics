#!/usr/bin/env python3
"""Tests unitaires et d'intégration pour TASK-UX-11-W3A : provider_cache, active_sessions, KPIs efficacité & cli inspect."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
PLUGIN_ROOT = REPO_ROOT / "plugin"
CLI_SCRIPT = PLUGIN_ROOT / "scripts" / "cli.py"
CATALOG_PATH = PLUGIN_ROOT / "config" / "pricing_catalog.json"

for p in (str(PLUGIN_ROOT), str(PLUGIN_ROOT / "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

import dashboard_provider  # noqa: E402
from metrics import (  # noqa: E402
    archive_conversation,
    record_session_meta,
    save_history,
    start_active_capture,
)
from metrics.provider_cache import (  # noqa: E402
    clear_history_cache,
    history_cache_stats,
    load_history_cached,
)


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


class TestDashboardProviderCacheAndCli(unittest.TestCase):
    def setUp(self) -> None:
        clear_history_cache()

    def test_history_cache_hit_invalidation_lru_and_symlink_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            h1 = root / "s1" / "data" / "history.jsonl"
            h2 = root / "s2" / "data" / "history.jsonl"
            h3 = root / "s3" / "data" / "history.jsonl"
            for hp, cid in ((h1, "11111111-1111-4111-8111-111111111111"), (h2, "22222222-2222-4222-8222-222222222222"), (h3, "33333333-3333-4333-8333-333333333333")):
                save_history(hp, [{"conversation_id": cid, "label": f"run-{cid[:4]}", "status": "archived"}])

            w1: list = []
            r1 = load_history_cached(h1, w1, max_entries=2)
            self.assertEqual(len(r1), 1)
            self.assertEqual(history_cache_stats()["misses"], 1)
            self.assertEqual(history_cache_stats()["hits"], 0)

            # Mutating returned record must not corrupt cached record
            r1[0]["label"] = "mutated"
            r1_hit = load_history_cached(h1, max_entries=2)
            self.assertEqual(r1_hit[0]["label"], "run-1111")
            self.assertEqual(history_cache_stats()["hits"], 1)

            # LRU eviction: load h2, touch h1 (hit), load h3 (evicts h2)
            load_history_cached(h2, max_entries=2)
            load_history_cached(h1, max_entries=2)
            load_history_cached(h3, max_entries=2)
            self.assertEqual(history_cache_stats()["entries"], 2)
            misses_before = history_cache_stats()["misses"]
            load_history_cached(h1, max_entries=2)  # still cached
            self.assertEqual(history_cache_stats()["misses"], misses_before)
            load_history_cached(h2, max_entries=2)  # evicted -> miss
            self.assertEqual(history_cache_stats()["misses"], misses_before + 1)

            # Invalidation on (st_mtime_ns, st_size) change
            save_history(h1, [
                {"conversation_id": "11111111-1111-4111-8111-111111111111", "label": "run-1111", "status": "archived"},
                {"conversation_id": "44444444-4444-4444-8444-444444444444", "label": "run-4444", "status": "archived"},
            ])
            misses_before = history_cache_stats()["misses"]
            r1_updated = load_history_cached(h1, max_entries=2)
            self.assertEqual(len(r1_updated), 2)
            self.assertEqual(history_cache_stats()["misses"], misses_before + 1)

            # Invalidation on st_ino change even with identical st_size and st_mtime_ns
            st_orig = h1.stat()
            alt = h1.with_name("history.tmp")
            alt.write_text(h1.read_text(encoding="utf-8").replace("run-4444", "run-4445"), encoding="utf-8")
            os.utime(alt, ns=(st_orig.st_atime_ns, st_orig.st_mtime_ns))
            os.replace(alt, h1)
            st_new = h1.stat()
            self.assertNotEqual(st_orig.st_ino, st_new.st_ino)
            self.assertEqual(st_orig.st_size, st_new.st_size)
            misses_before = history_cache_stats()["misses"]
            r1_ino = load_history_cached(h1, max_entries=2)
            self.assertEqual(r1_ino[1]["label"], "run-4445")
            self.assertEqual(history_cache_stats()["misses"], misses_before + 1)

            # Symlink rejection
            sym_hist = root / "sym" / "data" / "history.jsonl"
            sym_hist.parent.mkdir(parents=True, exist_ok=True)
            try:
                sym_hist.symlink_to(h1)
            except (OSError, NotImplementedError):
                return
            w_sym: list = []
            self.assertEqual(load_history_cached(sym_hist, w_sym), [])
            self.assertTrue(any("symlink" in w.lower() for w in w_sym))

    def test_reopened_active_session_visible_without_kpi_double_counting_and_efficiency_kpis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m_home = root / "metrics_home"
            brain = root / "brain"
            ws = root / "ProjReopen"
            ws.mkdir()
            cid = "aaaa1111-2222-4333-8444-000000000001"
            hist_path = m_home / "data" / "history.jsonl"

            steps = [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-03T10:00:00Z", "content": "/gravity build core"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-03T10:00:10Z", "model": "gemini-4-neon", "input_tokens": 10_000, "cache_read_tokens": 250_000, "output_tokens": 500, "tool_calls": [{"name": "edit_file", "args": {"Path": "a.py"}}]},
                {"step_index": 2, "type": "CHECKPOINT", "status": "DONE", "created_at": "2026-12-03T10:00:15Z"},
                {"step_index": 3, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-03T10:01:00Z", "content": "/compact focus"},
                {"step_index": 4, "type": "CHECKPOINT", "status": "DONE", "created_at": "2026-12-03T10:01:01Z"},
                {"step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-03T10:01:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 35_000, "cache_read_tokens": 5_000, "output_tokens": 200, "tool_calls": []},
                {"step_index": 6, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-03T10:01:20Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 32_000, "cache_read_tokens": 10_000, "output_tokens": 300, "tool_calls": [{"name": "write_file", "args": {"Path": "b.py"}}]},
            ]
            _write_transcript(brain / cid, steps)
            record_session_meta(cid, cwd=str(ws), project="ProjReopen", session_mode="continuous", store_dir=m_home)

            # Archive slice 1 (steps 0..4) — simulate by archiving with slice 1 first, then adding slice 2 steps
            _write_transcript(brain / cid, steps[:5])
            saved_rec, _, _ = archive_conversation(
                cid, store_dir=m_home, history_path=hist_path, brain_dir=brain,
                catalog_path=CATALOG_PATH, label="slice-1", project="ProjReopen", full_conversation=True,
            )

            # Now conversation continues and has an active capture in active_captures.json
            _write_transcript(brain / cid, steps)
            start_active_capture(cid, start_step=5, label="active-slice-2", project="ProjReopen", session_mode="continuous", store_dir=m_home)

            view = dashboard_provider.get_metrics_view(m_home=m_home, brain_dir=brain)
            self.assertEqual(view["total_records"], 1)
            self.assertEqual(len(view["records"]), 1)

            # Visible in active_sessions, active_captures, AND pending_sessions despite cid in archived_cids
            self.assertIn(cid, view["active_captures"])
            self.assertEqual([s["conversation_id"] for s in view["active_sessions"]], [cid])
            self.assertEqual([p["conversation_id"] for p in view["pending_sessions"]], [cid])

            act = view["active_sessions"][0]
            self.assertEqual(act["label"], "active-slice-2")
            self.assertEqual(act["workspace"], "ProjReopen")
            self.assertEqual(act["project"], "ProjReopen")
            self.assertEqual(act["session_mode"], "continuous")
            self.assertTrue(act["started_at"])
            self.assertEqual(act["step_count"], 2)  # steps 5..6
            self.assertEqual(act["model"], "gemini-3.8-flash-tiered")
            self.assertTrue(act["has_archived_slice"])
            self.assertEqual(act["auto_compact_count"], 1)
            self.assertEqual(act["manual_compact_count"], 1)
            self.assertEqual(act["compaction_count"], 2)
            self.assertIn("efficiency", act)

            # Zero double-counting in archived kpis and efficiency summary
            kpis = view["kpis"]
            eff = view["efficiency"]
            self.assertEqual(kpis["sessions_count"], 1)
            self.assertEqual(kpis["archived_count"], 1)
            self.assertEqual(kpis["total_tokens"], saved_rec["total_tokens"])
            self.assertAlmostEqual(kpis["cost_usd"], saved_rec["cost_usd"], places=6)
            self.assertEqual(kpis["auto_compact_count"], 1)
            self.assertEqual(kpis["manual_compact_count"], 1)
            self.assertEqual(kpis["compaction_count"], 2)
            self.assertEqual(kpis["productive_new_tokens"], 10_500)
            self.assertEqual(kpis["meta_new_tokens"], 0)
            self.assertEqual(kpis["text_only_new_tokens"], 0)
            self.assertEqual(kpis["efficiency_pct"], 100.0)
            self.assertEqual(kpis["mutation_count"], 1)
            self.assertEqual(kpis["new_tokens_per_mutation"], 10_500)
            self.assertEqual(kpis["model_switch_count"], 0)
            self.assertEqual(kpis["cache_spike_count"], 0)
            self.assertEqual(kpis["turns_over_250k_pct"], 100.0)
            self.assertEqual(kpis["avg_context_tokens"], 260_000)
            self.assertEqual(eff["compaction_count"], 2)
            self.assertEqual(eff["efficiency_pct"], 100.0)

            # Fallback without brain_dir also keeps active_sessions & pending_sessions visible
            fb_view = dashboard_provider.get_metrics_view(m_home=m_home, brain_dir=root / "missing_brain")
            self.assertEqual([s["conversation_id"] for s in fb_view["active_sessions"]], [cid])
            self.assertEqual([p["conversation_id"] for p in fb_view["pending_sessions"]], [cid])
            self.assertTrue(fb_view["active_sessions"][0]["has_archived_slice"])

    def test_cli_inspect_prefers_active_capture_unless_archived_detail_slug_requested(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m_home = root / "store"
            brain = root / "brain"
            hist_path = m_home / "data" / "history.jsonl"
            cid = "bbbb1111-2222-4333-8444-000000000002"
            cid_arch_only = "cccc1111-2222-4333-8444-000000000003"

            steps_slice1 = [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-03T12:00:00Z", "content": "/gravity slice1"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-03T12:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 2_000, "cache_read_tokens": 1_000, "output_tokens": 100, "tool_calls": [{"name": "edit_file"}]},
            ]
            steps_full = steps_slice1 + [
                {"step_index": 2, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-03T12:05:00Z", "content": "/gravity slice2"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-03T12:05:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 8_000, "cache_read_tokens": 4_000, "output_tokens": 400, "tool_calls": [{"name": "write_file"}]},
            ]
            _write_transcript(brain / cid, steps_slice1)
            arch_rec, _, _ = archive_conversation(
                cid, store_dir=m_home, history_path=hist_path, brain_dir=brain,
                catalog_path=CATALOG_PATH, label="Slice One", project="ProjCli", full_conversation=True,
            )
            self.assertEqual(arch_rec["detail_slug"], "slice-one")

            # Add new steps & start active capture on same cid
            _write_transcript(brain / cid, steps_full)
            start_active_capture(cid, start_step=2, label="Active Slice Two", project="ProjCli", store_dir=m_home)

            # Archive-only session for fallback verification
            _write_transcript(brain / cid_arch_only, steps_slice1)
            archive_conversation(
                cid_arch_only, store_dir=m_home, history_path=hist_path, brain_dir=brain,
                catalog_path=CATALOG_PATH, label="Archived Only", project="ProjCli", full_conversation=True,
            )

            env_extra = {"GRAVITY_METRICS_HOME": str(m_home), "ANTIGRAVITY_BRAIN_DIR": str(brain)}

            # 1) inspect <cid> resolves active capture by default
            p_cid = _run_cli(["--json", "inspect", cid, "--store", str(m_home), "--brain-dir", str(brain)], env_extra=env_extra)
            self.assertEqual(p_cid.returncode, 0, p_cid.stderr)
            d_cid = json.loads(p_cid.stdout)
            self.assertTrue(d_cid["ok"])
            self.assertEqual(d_cid["metrics"]["label"], "Active Slice Two")
            self.assertEqual(d_cid["metrics"]["summary"]["input_tokens"], 8_000)

            # 2) inspect <cid_prefix> resolves active capture
            p_pref = _run_cli(["--json", "inspect", cid[:8], "--store", str(m_home), "--brain-dir", str(brain)], env_extra=env_extra)
            self.assertEqual(p_pref.returncode, 0, p_pref.stderr)
            self.assertEqual(json.loads(p_pref.stdout)["metrics"]["label"], "Active Slice Two")

            # 3) inspect <active_label> resolves active capture
            p_lbl = _run_cli(["--json", "inspect", "Active Slice Two", "--store", str(m_home), "--brain-dir", str(brain)], env_extra=env_extra)
            self.assertEqual(p_lbl.returncode, 0, p_lbl.stderr)
            self.assertEqual(json.loads(p_lbl.stdout)["metrics"]["summary"]["input_tokens"], 8_000)

            # 4) inspect <archived detail_slug> still resolves the archived slice!
            p_slug = _run_cli(["--json", "inspect", "slice-one", "--store", str(m_home), "--brain-dir", str(brain)], env_extra=env_extra)
            self.assertEqual(p_slug.returncode, 0, p_slug.stderr)
            d_slug = json.loads(p_slug.stdout)
            self.assertEqual(d_slug["slug"], "slice-one")
            self.assertEqual(d_slug["metrics"]["label"], "Slice One")
            self.assertEqual(d_slug["metrics"]["summary"]["input_tokens"], 2_000)

            # 5) inspect archived-only cid works as before
            p_arch = _run_cli(["--json", "inspect", cid_arch_only, "--store", str(m_home), "--brain-dir", str(brain)], env_extra=env_extra)
            self.assertEqual(p_arch.returncode, 0, p_arch.stderr)
            self.assertEqual(json.loads(p_arch.stdout)["metrics"]["label"], "Archived Only")


if __name__ == "__main__":
    unittest.main()
