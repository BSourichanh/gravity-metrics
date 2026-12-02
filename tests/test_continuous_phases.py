#!/usr/bin/env python3
"""Tests unitaires et d'intégration TASK-UX-30 : mode continu, détection auto et ventilation step-by-step."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = PROJECT_ROOT / "plugin"
CATALOG_PATH = PLUGIN_ROOT / "config" / "pricing_catalog.json"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from metrics import (  # noqa: E402
    archive_conversation,
    collect_run_metrics,
    list_pending_sessions,
    load_history,
    record_session_meta,
    record_session_metrics,
    start_active_capture,
    to_session_record,
)
from metrics.continuous_phases import detect_continuous_signals, resolve_session_mode  # noqa: E402
from metrics.pricing import build_analytics  # noqa: E402


def _write_transcript(conv_dir: Path, steps: list) -> Path:
    tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text("\n".join(json.dumps(s, ensure_ascii=False) for s in steps) + "\n", encoding="utf-8")
    return tpath


def _write_subagent(parent_dir: Path, child_id: str, type_name: str, role: str, spawn_step: int) -> None:
    sub_dir = parent_dir / ".system_generated" / "subagents"
    sub_dir.mkdir(parents=True, exist_ok=True)
    (sub_dir / f"{child_id}.json").write_text(
        json.dumps(
            {
                "conversationId": child_id,
                "subagentDescriptor": {"typeName": type_name, "role": role},
                "state": "SUBAGENT_STATE_DONE",
                "spawnStepIndex": spawn_step,
                "workspaceUris": [],
            }
        ),
        encoding="utf-8",
    )


class TestContinuousPhases(unittest.TestCase):
    def test_auto_detection_goal_bridge_and_session_start_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"

            # 1) SessionStart boilerplate mentioning bridge.py send must NOT trigger continuous
            cid_boot = "cp010001-1111-4111-8111-111111111111"
            t_boot = _write_transcript(
                brain / cid_boot,
                [
                    {
                        "step_index": 0,
                        "type": "SYSTEM_MESSAGE",
                        "status": "DONE",
                        "created_at": "2026-12-02T10:00:00Z",
                        "content": 'SessionStart: Send with: /usr/bin/python3 /home/user/.agent-bridge/bridge.py send <to> "<text>"',
                    },
                    {"step_index": 1, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T10:00:02Z", "content": "/gravity-workflow build feature"},
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T10:00:12Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "edit_file", "arguments": {"Path": "plugin/a.py"}}]},
                ],
            )
            self.assertEqual(resolve_session_mode(root_transcript_path=t_boot), "cycle")

            # 2) /goal triggers continuous automatically
            cid_goal = "cp010002-1111-4111-8111-111111111111"
            t_goal = _write_transcript(
                brain / cid_goal,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T10:05:00Z", "content": "/goal ship continuous mode"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T10:05:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "read_file", "arguments": {"Path": "plugin/x.py"}}]},
                ],
            )
            self.assertEqual(resolve_session_mode(root_transcript_path=t_goal), "continuous")
            # Explicit cycle override still respected, invalid fails closed
            self.assertEqual(resolve_session_mode(explicit_mode="cycle", root_transcript_path=t_goal), "cycle")
            with self.assertRaises(ValueError):
                collect_run_metrics(cid_goal, brain, CATALOG_PATH, session_mode="invalid-mode")

            # 3) Active peer exchange (<bridge-message> or bridge.py send) without single architect cycle -> continuous
            cid_peer_in = "cp010003-1111-4111-8111-111111111111"
            t_peer_in = _write_transcript(
                brain / cid_peer_in,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T10:10:00Z", "content": '<bridge-message from="claude:1">Check API contract</bridge-message>'},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T10:10:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_200, "cache_read_tokens": 0, "output_tokens": 80, "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python3 /home/user/.agent-bridge/bridge.py send claude:1 ok"}}]},
                ],
            )
            sig_peer = detect_continuous_signals(root_transcript_path=t_peer_in)
            self.assertTrue(sig_peer["has_peer_exchange"])
            self.assertFalse(sig_peer["single_architect_cycle"])
            self.assertEqual(resolve_session_mode(root_transcript_path=t_peer_in), "continuous")

            # 4) Active peer exchange WITH single sequential /gravity-architect cycle -> stays cycle
            cid_arch_single = "cp010004-1111-4111-8111-111111111111"
            t_arch_single = _write_transcript(
                brain / cid_arch_single,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T10:20:00Z", "content": "/gravity-architect spec auth"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T10:20:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "read_file", "arguments": {"Path": "specs/auth.md"}}]},
                    {"step_index": 2, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T10:21:00Z", "content": "/gravity-architect handoff"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T10:21:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "edit_file", "arguments": {"Path": "plugin/auth.py"}}]},
                    {"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T10:21:20Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python3 -m unittest && bridge.py send claude done"}}]},
                ],
            )
            self.assertEqual(resolve_session_mode(root_transcript_path=t_arch_single), "cycle")

            # 5) Peer exchange with restarted /gravity-architect spec after production -> continuous
            cid_arch_multi = "cp010005-1111-4111-8111-111111111111"
            t_arch_multi = _write_transcript(
                brain / cid_arch_multi,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T10:30:00Z", "content": "/gravity-architect spec one"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T10:30:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "edit_file", "arguments": {"Path": "plugin/one.py"}}]},
                    {"step_index": 2, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T10:31:00Z", "content": '<bridge-message from="claude">Second iteration</bridge-message>'},
                    {"step_index": 3, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T10:31:05Z", "content": "/gravity-architect spec two"},
                    {"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T10:31:15Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "edit_file", "arguments": {"Path": "plugin/two.py"}}]},
                ],
            )
            self.assertEqual(resolve_session_mode(root_transcript_path=t_arch_multi), "continuous")

    def test_continuous_step_by_step_backtracking_tokens_calls_and_active_duration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain = root / "brain"
            store = root / "store"
            hist_path = store / "data" / "history.jsonl"
            cid = "cp020001-1111-4111-8111-111111111111"
            sub_res = "sub-c001-1111-4111-8111-111111111111"
            sub_rev = "sub-c002-1111-4111-8111-111111111111"

            # Sequence: conception -> planification -> production -> validation -> conception -> production -> validation
            _write_transcript(
                brain / cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T11:00:00Z", "content": "/goal iterative api"},
                    # Step 1: Conception (10s active, 1100 tokens)
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T11:00:10Z", "model": "gemini-4-neon", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "read_file", "arguments": {"Path": "specs/api.md"}}, {"name": "invoke_subagent"}]},
                    # Step 2: Planification (5s active, 2200 tokens)
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T11:00:15Z", "model": "gemini-4-neon", "input_tokens": 2_000, "cache_read_tokens": 0, "output_tokens": 200, "tool_calls": [{"name": "update_steps", "arguments": {"steps": []}}]},
                    # Step 3: Production (20s active, 3300 tokens)
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T11:00:35Z", "model": "gemini-4-neon", "input_tokens": 3_000, "cache_read_tokens": 0, "output_tokens": 300, "tool_calls": [{"name": "edit_file", "arguments": {"Path": "plugin/api.py"}}]},
                    # Step 4: Validation (15s active, 4400 tokens)
                    {"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T11:00:50Z", "model": "gemini-4-neon", "input_tokens": 4_000, "cache_read_tokens": 0, "output_tokens": 400, "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python3 -m unittest discover -s tests"}}]},
                    # Long idle wait before USER_INPUT (10 min) must NOT count as active_s
                    {"step_index": 5, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T11:10:50Z", "content": '<bridge-message from="claude">Revisit spec for pagination</bridge-message>'},
                    # Step 6: Back to Conception (12s active, 1600 tokens)
                    {"step_index": 6, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T11:11:02Z", "model": "gemini-4-neon", "input_tokens": 1_500, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "edit_file", "arguments": {"Path": "specs/api.md"}}]},
                    # Step 7: Back to Production (25s active, 5500 tokens)
                    {"step_index": 7, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T11:11:27Z", "model": "gemini-4-neon", "input_tokens": 5_000, "cache_read_tokens": 0, "output_tokens": 500, "tool_calls": [{"name": "edit_file", "arguments": {"Path": "plugin/api.py"}}]},
                    # Step 8: Back to Validation (8s active, 2700 tokens)
                    {"step_index": 8, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T11:11:35Z", "model": "gemini-4-neon", "input_tokens": 2_500, "cache_read_tokens": 0, "output_tokens": 200, "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python3 plugin/scripts/validate.py --strict"}}, {"name": "invoke_subagent"}]},
                ],
            )
            _write_subagent(brain / cid, sub_res, "research", "Explorer", spawn_step=1)
            _write_transcript(
                brain / sub_res,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T11:00:05Z", "content": "Explore"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T11:00:09Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 900, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "finish"}]},
                ],
            )
            _write_subagent(brain / cid, sub_rev, "reviewer", "Verifier", spawn_step=8)
            _write_transcript(
                brain / sub_rev,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T11:11:30Z", "content": "Review"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T11:11:36Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_800, "cache_read_tokens": 0, "output_tokens": 200, "tool_calls": [{"name": "finish"}]},
                ],
            )

            # Pending view before archive exposes continuous mode + breakdown
            start_active_capture(cid, start_step=0, label="goal-iter", store_dir=store)
            pend = list_pending_sessions(brain, hist_path, store_dir=store)
            self.assertEqual(len(pend), 1)
            self.assertEqual(pend[0]["session_mode"], "continuous")
            self.assertEqual(pend[0]["milestones"]["mode"], "continuous")
            self.assertEqual(pend[0]["current_phase"], "Validation")
            pend_by_id = {p["id"]: p for p in pend[0]["milestones"]["phases"]}
            self.assertEqual(pend_by_id["conception"]["llm_calls"], 2)
            self.assertEqual(pend_by_id["planification"]["llm_calls"], 1)
            self.assertEqual(pend_by_id["production"]["llm_calls"], 2)
            self.assertEqual(pend_by_id["validation"]["llm_calls"], 2)

            # Full collection via collector.py
            metrics = collect_run_metrics(cid, brain, CATALOG_PATH, gravity_window=True, store_dir=store)
            self.assertEqual(metrics["session_mode"], "continuous")
            ms = metrics["milestones"]
            self.assertEqual(ms["mode"], "continuous")
            self.assertEqual(ms["session_mode"], "continuous")
            self.assertEqual(ms["current_phase"], "Validation")
            self.assertEqual([p["id"] for p in ms["phases"]], ["conception", "planification", "production", "validation"])

            by_id = {p["id"]: p for p in ms["phases"]}
            # Conception: root step 1 (1100) + step 6 (1600) + sub_res (1000) = 3700
            self.assertEqual(by_id["conception"]["tokens"], 3_700)
            self.assertEqual(by_id["conception"]["llm_calls"], 3)
            self.assertEqual(by_id["conception"]["agents"], 2)
            self.assertGreater(by_id["conception"]["active_s"], 20.0)
            self.assertEqual(by_id["conception"]["status"], "done")

            # Planification: root step 2 (2200)
            self.assertEqual(by_id["planification"]["tokens"], 2_200)
            self.assertEqual(by_id["planification"]["llm_calls"], 1)
            self.assertAlmostEqual(by_id["planification"]["active_s"], 5.0, places=2)

            # Production: root step 3 (3300) + step 7 (5500) = 8800
            self.assertEqual(by_id["production"]["tokens"], 8_800)
            self.assertEqual(by_id["production"]["llm_calls"], 2)
            self.assertAlmostEqual(by_id["production"]["active_s"], 45.0, places=2)

            # Validation: root step 4 (4400) + step 8 (2700) + sub_rev (2000) = 9100
            self.assertEqual(by_id["validation"]["tokens"], 9_100)
            self.assertEqual(by_id["validation"]["llm_calls"], 3)
            self.assertEqual(by_id["validation"]["agents"], 2)
            self.assertEqual(by_id["validation"]["status"], "active")
            self.assertGreater(by_id["validation"]["active_s"], 20.0)

            self.assertEqual(sum(p["tokens"] for p in ms["phases"]), metrics["summary"]["total_tokens"])
            self.assertEqual(sum(p["llm_calls"] for p in ms["phases"]), metrics["summary"]["total_llm_calls"])
            self.assertAlmostEqual(sum(p["active_share_pct"] for p in ms["phases"]), 100.0, delta=0.1)
            self.assertAlmostEqual(sum(p["tokens_share_pct"] for p in ms["phases"]), 100.0, delta=0.1)

            # Record + history + analytics propagation & compatibility
            saved_rec, all_recs = record_session_metrics(
                metrics, store_dir=store, history_path=hist_path, label="goal-run",
            )
            self.assertEqual(len(all_recs), 1)
            self.assertEqual(saved_rec["session_mode"], "continuous")
            self.assertEqual(saved_rec["milestones"]["mode"], "continuous")
            self.assertEqual(saved_rec["current_phase"], "Clôture / Enregistrée")

            # Mix with legacy history entry without session_mode
            legacy_rec = {
                "conversation_id": "leg-0001",
                "status": "archived",
                "label": "legacy-cycle",
                "execution_mode": "single",
                "input_tokens": 1_000,
                "cache_read_tokens": 0,
                "output_tokens": 100,
                "total_tokens": 1_100,
                "llm_calls": 1,
                "agents": 1,
                "milestones": {
                    "mode": "2_phases",
                    "current_phase": "Clôture / Enregistrée",
                    "phases": [{"id": "production", "label": "Production", "status": "done", "agents": 1, "llm_calls": 1, "tokens": 1_100}],
                },
            }
            with hist_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(legacy_rec) + "\n")
            loaded = load_history(hist_path)
            self.assertEqual(len(loaded), 2)
            analytics = build_analytics(loaded)
            self.assertEqual(analytics["by_phase"]["conception"]["total_tokens"], 3_700)
            self.assertEqual(analytics["by_phase"]["production"]["total_tokens"], 9_900)

    def test_explicit_persisted_continuous_without_goal_and_milestone_analyzer_budget(self) -> None:
        ma_lines = len((PLUGIN_ROOT / "metrics" / "milestone_analyzer.py").read_text(encoding="utf-8").splitlines())
        self.assertLess(ma_lines, 800)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain = root / "brain"
            store = root / "store"
            cid = "cp030001-1111-4111-8111-111111111111"
            _write_transcript(
                brain / cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T12:00:00Z", "content": "Freeform session"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T12:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50, "tool_calls": [{"name": "edit_file", "arguments": {"Path": "plugin/x.py"}}]},
                ],
            )
            record_session_meta(cid, project="ProjX", session_mode="continuous", store_dir=store)
            metrics = collect_run_metrics(cid, brain, CATALOG_PATH, store_dir=store)
            self.assertEqual(metrics["session_mode"], "continuous")
            self.assertEqual(metrics["milestones"]["mode"], "continuous")
            rec = to_session_record(metrics, label="persisted-cont")
            self.assertEqual(rec["milestones"]["mode"], "continuous")
            arch_rec, _, _ = archive_conversation(
                cid, store_dir=store, history_path=store / "data" / "history.jsonl",
                brain_dir=brain, catalog_path=CATALOG_PATH, label="persisted-cont",
            )
            self.assertEqual(arch_rec["session_mode"], "continuous")
            self.assertEqual(arch_rec["milestones"]["mode"], "continuous")


if __name__ == "__main__":
    unittest.main()
