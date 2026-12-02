#!/usr/bin/env python3
"""Tests unitaires et d'intégration TASK-UX-11 : capture démarrage, pending Conception, session_meta & has_plan_signal."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any, Dict, Optional
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = PROJECT_ROOT / "plugin"
CATALOG_PATH = PLUGIN_ROOT / "config" / "pricing_catalog.json"
PRE_HOOK = PLUGIN_ROOT / "hooks" / "pre_invocation_metrics.py"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from metrics import (  # noqa: E402
    archive_conversation,
    collect_run_metrics,
    list_pending_sessions,
    load_active_captures,
    load_known_child_conversation_ids,
    load_session_meta,
    start_active_capture,
)
from metrics.milestone_analyzer import _analyze_milestones_window  # noqa: E402
from metrics.transcript_index import _get_transcript_index  # noqa: E402


def _write_transcript(conv_dir: Path, lines: list) -> Path:
    tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    raw = "\n".join(item if isinstance(item, str) else json.dumps(item) for item in lines) + "\n"
    tpath.write_text(raw, encoding="utf-8")
    return tpath


def _run_pre_hook(
    payload: Dict[str, Any],
    store_dir: Path,
    brain_dir: Path,
    *,
    extra_env: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    env = dict(os.environ)
    env["GRAVITY_METRICS_HOME"] = str(store_dir)
    env["ANTIGRAVITY_BRAIN_DIR"] = str(brain_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, "-B", str(PRE_HOOK)],
        input=json.dumps(payload),
        text=True,
        encoding="utf-8",
        capture_output=True,
        cwd=str(PLUGIN_ROOT),
        env=env,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Hook failed (rc={proc.returncode}): {proc.stderr}")
    return json.loads(proc.stdout.strip())


class TestCaptureStartAndPending(unittest.TestCase):
    def test_ac4_pending_surfaces_all_active_captures_in_conception_ro(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain = root / "brain"
            store = root / "store"
            hist_path = store / "data" / "history.jsonl"

            cases = [
                ("ac400001-1111-4111-8111-111111111111", "architect_auto", "/gravity-architect spec ux", "Conception"),
                ("ac400002-1111-4111-8111-111111111111", "workflow_auto", "/gravity-workflow analyze bug", "Production"),
                ("ac400003-1111-4111-8111-111111111111", "manual", "/gravity-architect audit ro", "Production"),
            ]
            for cid, source, prompt, _ in cases:
                _write_transcript(
                    brain / cid,
                    [
                        {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-30T10:00:00Z", "content": prompt},
                        {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-30T10:00:05Z", "model": "gemini-4-neon", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "read_file"}]},
                    ],
                )
                start_active_capture(cid, start_step=0, label=f"lbl-{source}", project="gravity-workshop", source=source, store_dir=store)

            # Uncaptured RO noise session remains filtered out unless include_noise=True
            cid_noise = "ac400004-1111-4111-8111-111111111111"
            _write_transcript(
                brain / cid_noise,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-30T10:00:00Z", "content": "/gravity-architect spec uncaptured"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-30T10:00:05Z", "model": "gemini-4-neon", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50, "tool_calls": [{"name": "read_file"}]},
                ],
            )

            pending = list_pending_sessions(brain, hist_path, store_dir=store)
            by_cid = {p["conversation_id"]: p for p in pending}
            self.assertEqual(set(by_cid.keys()), {c[0] for c in cases})
            for cid, _, _, expected_phase in cases:
                self.assertEqual(by_cid[cid]["llm_calls"], 1)
                self.assertTrue(by_cid[cid]["is_active"])
                self.assertEqual(by_cid[cid]["current_phase"], expected_phase)

            pending_all = list_pending_sessions(brain, hist_path, store_dir=store, include_noise=True)
            self.assertIn(cid_noise, {p["conversation_id"] for p in pending_all})

    def test_ac5_session_meta_recorded_at_start_and_preserves_atelier_kind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain = root / "brain"
            store = root / "store"
            g_home = root / "gravity_home"
            atelier = root / "gravity-workshop"
            (atelier / "specs").mkdir(parents=True)
            (g_home / "core").mkdir(parents=True)
            (g_home / "core" / "modules.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "modules": [
                            {
                                "id": "architect",
                                "commands": ["/gravity-architect"],
                                "capture_policy": {
                                    "commands": ["/gravity-architect"],
                                    "exclude_subcommands": ["init", "sync", "status", "audit", "archive"],
                                    "consultative_bypass": True,
                                    "label_prefix": "architect",
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            env_g = {"GRAVITY_HOME": str(g_home)}

            # 1) architect_auto capture populates session_meta.json and preserves workspace_kind == "atelier"
            cid_auto = "ac500001-1111-4111-8111-111111111111"
            tpath_auto = _write_transcript(
                brain / cid_auto,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-30T10:00:00Z", "content": "/gravity-architect spec capture"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-30T10:00:05Z", "model": "gemini-4-neon", "input_tokens": 1_200, "cache_read_tokens": 0, "output_tokens": 120, "tool_calls": [{"name": "read_file"}]},
                ],
            )
            out_auto = _run_pre_hook(
                {"conversationId": cid_auto, "transcriptPath": str(tpath_auto), "cwd": str(atelier), "invocationNum": 0, "lastUserInput": "/gravity-architect spec capture"},
                store,
                brain,
                extra_env=env_g,
            )
            self.assertEqual(out_auto, {})
            caps = load_active_captures(store)
            self.assertEqual(caps[cid_auto]["source"], "architect_auto")

            meta = load_session_meta(store)
            self.assertIn(cid_auto, meta)
            self.assertEqual(meta[cid_auto]["cwd"], str(atelier.resolve()))
            self.assertEqual(meta[cid_auto]["project"], "gravity-workshop")

            metrics_auto = collect_run_metrics(cid_auto, brain, CATALOG_PATH, gravity_window=True, store_dir=store)
            root_ag_auto = next(a for a in metrics_auto["agents"] if a["conversation_id"] == cid_auto)
            self.assertEqual(root_ag_auto["workspace"], "gravity-workshop")
            self.assertEqual(root_ag_auto["workspace_kind"], "atelier")

            # 2) /gravity-metrics start also populates session_meta.json and preserves atelier kind
            cid_manual = "ac500002-1111-4111-8111-111111111111"
            tpath_manual = _write_transcript(
                brain / cid_manual,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-30T10:01:00Z", "content": "Init"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-30T10:01:05Z", "model": "gemini-4-neon", "input_tokens": 800, "cache_read_tokens": 0, "output_tokens": 80, "tool_calls": []},
                ],
            )
            out_start = _run_pre_hook(
                {"conversationId": cid_manual, "transcriptPath": str(tpath_manual), "cwd": str(atelier), "invocationNum": 0, "lastUserInput": "/gravity-metrics start lot-atelier"},
                store,
                brain,
                extra_env=env_g,
            )
            self.assertEqual(out_start.get("terminationBehavior"), "terminate")
            _write_transcript(
                brain / cid_manual,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-30T10:01:00Z", "content": "Init"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-30T10:01:05Z", "model": "gemini-4-neon", "input_tokens": 800, "cache_read_tokens": 0, "output_tokens": 80, "tool_calls": []},
                    {"step_index": 2, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-30T10:02:00Z", "content": "/gravity-architect spec ux"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-30T10:02:05Z", "model": "gemini-4-neon", "input_tokens": 1_500, "cache_read_tokens": 0, "output_tokens": 150, "tool_calls": []},
                ],
            )
            meta2 = load_session_meta(store)
            self.assertIn(cid_manual, meta2)
            self.assertEqual(meta2[cid_manual]["cwd"], str(atelier.resolve()))
            self.assertEqual(meta2[cid_manual]["project"], "gravity-workshop")

            metrics_manual = collect_run_metrics(cid_manual, brain, CATALOG_PATH, from_step=2, store_dir=store)
            root_ag_manual = next(a for a in metrics_manual["agents"] if a["conversation_id"] == cid_manual)
            self.assertEqual(root_ag_manual["workspace_kind"], "atelier")

            # 3) Worktree paths are still filtered out by record_session_meta
            cid_wt = "ac500003-1111-4111-8111-111111111111"
            wt_dir = root / "gravity-worktrees" / "gravity-metrics-1-sub"
            wt_dir.mkdir(parents=True)
            tpath_wt = _write_transcript(
                brain / cid_wt,
                [{"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-30T10:03:00Z", "content": "wt"}],
            )
            _run_pre_hook(
                {"conversationId": cid_wt, "transcriptPath": str(tpath_wt), "cwd": str(wt_dir), "invocationNum": 0, "lastUserInput": "/gravity-metrics start wt-cap"},
                store,
                brain,
                extra_env=env_g,
            )
            self.assertNotIn(cid_wt, load_session_meta(store))

    def test_ac6_has_plan_signal_detection_and_priority_over_early_update_steps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain = root / "brain"
            store = root / "store"
            hist_path = store / "data" / "history.jsonl"

            # 1) Transcript index exposes has_plan_signal for exit_plan_mode, tasks/, and waves.py only
            cid_idx = "ac600001-1111-4111-8111-111111111111"
            tpath_idx = _write_transcript(
                brain / cid_idx,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "/gravity-architect spec ux"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon", "input_tokens": 500, "output_tokens": 50, "tool_calls": [{"name": "update_steps"}]},
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon", "input_tokens": 500, "output_tokens": 50, "tool_calls": [{"name": "write_file", "arguments": {"Path": "specs/s1.md"}}]},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon", "input_tokens": 500, "output_tokens": 50, "tool_calls": [{"name": "exit_plan_mode"}]},
                    {"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon", "input_tokens": 500, "output_tokens": 50, "tool_calls": [{"name": "write_file", "arguments": {"Path": "tasks/2026-11-30-w1-test.md"}}]},
                    {"step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon", "input_tokens": 500, "output_tokens": 50, "tool_calls": [{"name": "edit_file", "arguments": {"Path": "/repo/tasks/t2.md"}}]},
                    {"step_index": 6, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon", "input_tokens": 500, "output_tokens": 50, "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python3 scripts/waves.py --check-waves"}}]},
                    {"step_index": 7, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon", "input_tokens": 500, "output_tokens": 50, "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "python3 -m unittest discover -s tests"}}]},
                ],
            )
            tx = _get_transcript_index(tpath_idx)
            by_step = {e["step_index"]: e for e in tx["entries"]}
            self.assertFalse(by_step[0]["has_plan_signal"])
            self.assertFalse(by_step[1]["has_plan_signal"])
            self.assertFalse(by_step[2]["has_plan_signal"])
            self.assertTrue(by_step[3]["has_plan_signal"])
            self.assertTrue(by_step[4]["has_plan_signal"])
            self.assertFalse(by_step[4]["has_direct_edit_tool"])
            self.assertTrue(by_step[5]["has_plan_signal"])
            self.assertTrue(by_step[6]["has_plan_signal"])
            self.assertFalse(by_step[7]["has_plan_signal"])

            # 2) Strong signal (tasks/, waves.py, exit_plan_mode) overrides early Conception update_steps
            for tag, plan_tc in (
                ("exit", {"name": "exit_plan_mode"}),
                ("tasks", {"name": "write_file", "arguments": {"Path": "tasks/2026-11-30-w1-lot.md"}}),
                ("waves", {"name": "run_command", "arguments": {"CommandLine": "python3 scripts/waves.py --tasks-dir tasks"}}),
            ):
                cid_p = f"ac6-{tag}-1111-4111-8111-111111111111"
                _write_transcript(
                    brain / cid_p,
                    [
                        {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-30T10:00:00Z", "content": "/gravity-architect spec ux"},
                        {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-30T10:00:05Z", "model": "gemini-4-neon", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "update_steps"}]},
                        {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-30T10:00:10Z", "model": "gemini-4-neon", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50, "tool_calls": [{"name": "read_file"}]},
                        {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-30T10:01:00Z", "model": "gemini-4-neon", "input_tokens": 2_000, "cache_read_tokens": 0, "output_tokens": 200, "tool_calls": [plan_tc]},
                    ],
                )
                start_active_capture(cid_p, start_step=0, label=f"plan-{tag}", source="architect_auto", store_dir=store)
                m = collect_run_metrics(cid_p, brain, CATALOG_PATH, gravity_window=True, store_dir=store)
                ms = m["milestones"]
                self.assertEqual(ms["mode"], "4_phases")
                self.assertEqual(ms["current_phase"], "Planification")
                by_pid = {p["id"]: p for p in ms["phases"]}
                # Steps 1 (1100) + 2 (550) stayed in Conception; step 3 (2200) is in Planification
                self.assertEqual(by_pid["conception"]["tokens"], 1_650)
                self.assertEqual(by_pid["planification"]["tokens"], 2_200)

            pending = list_pending_sessions(brain, hist_path, store_dir=store)
            self.assertTrue(all(p["current_phase"] == "Planification" for p in pending))

            # 3) Fallback to update_steps when NO strong anchor is present; plan_agents suppresses fallback
            win_fallback = [
                {"step_index": 0, "is_user": True, "is_architect": True, "clean_prompt": "/gravity-architect spec", "tool_names": []},
                {"step_index": 1, "is_user": False, "has_plan_signal": False, "tool_names": ["update_steps"]},
            ]
            sig_fb = _analyze_milestones_window(
                win_fallback, root_links=[], bridge_agents=[], wf_agents=[], prod_subagents=[], pending_jobs=[],
            )
            self.assertEqual(sig_fb["first_plan_step"], 1)
            self.assertTrue(sig_fb["has_plan_activity"])

            sig_plan_agent = _analyze_milestones_window(
                win_fallback,
                root_links=[],
                bridge_agents=[],
                wf_agents=[{"type_name": "planner", "role": "planner", "spawn_step_index": None}],
                prod_subagents=[],
                pending_jobs=[],
            )
            self.assertIsNone(sig_plan_agent["first_plan_step"])
            self.assertTrue(sig_plan_agent["has_plan_activity"])

    def test_spi2_strips_workflow_profile_and_mode_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain = root / "brain"
            store = root / "store"
            g_home = root / "gravity_home"
            ws = root / "RepoWF"
            ws.mkdir()
            (g_home / "core").mkdir(parents=True)
            (g_home / "core" / "modules.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "modules": [
                            {
                                "id": "workflow",
                                "commands": ["/gravity-workflow"],
                                "capture_policy": {
                                    "commands": ["/gravity-workflow"],
                                    "exclude_subcommands": ["status", "doctor", "help"],
                                    "consultative_bypass": True,
                                    "label_prefix": "workflow",
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            env_g = {"GRAVITY_HOME": str(g_home)}

            cid_skip = "wf000001-1111-4111-8111-111111111111"
            tpath_skip = _write_transcript(
                brain / cid_skip,
                [{"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "init"}],
            )
            for prompt in (
                "/gravity-workflow quick status",
                "/gravity-workflow standard doctor",
                "/gravity-workflow deep pourquoi ce test echoue ?",
                "/gravity-workflow unsafe",
                "/gravity-workflow slow /other-cmd",
                "/gravity-workflow fast evo --no-verify help",
            ):
                out = _run_pre_hook(
                    {"conversationId": cid_skip, "transcriptPath": str(tpath_skip), "cwd": str(ws), "invocationNum": 0, "lastUserInput": prompt},
                    store,
                    brain,
                    extra_env=env_g,
                )
                self.assertEqual(out, {})
            self.assertEqual(load_active_captures(store), {})

            for idx, (prefix, action_text) in enumerate(
                (
                    ("quick", "corrige le parser"),
                    ("standard", "implémente le cache"),
                    ("deep unsafe", "répare la fuite"),
                ),
                start=1,
            ):
                cid = f"wf00000{idx + 1}-1111-4111-8111-111111111111"
                tpath = _write_transcript(
                    brain / cid,
                    [
                        {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "init"},
                        {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "model": "gemini-4-neon", "input_tokens": 500, "output_tokens": 50, "tool_calls": []},
                    ],
                )
                _run_pre_hook(
                    {"conversationId": cid, "transcriptPath": str(tpath), "cwd": str(ws), "invocationNum": 0, "lastUserInput": f"/gravity-workflow {prefix} {action_text}"},
                    store,
                    brain,
                    extra_env=env_g,
                )
                caps = load_active_captures(store)
                self.assertIn(cid, caps)
                self.assertEqual(caps[cid]["source"], "workflow_auto")
                for tok in prefix.split():
                    self.assertNotIn(tok, caps[cid]["label"])

    def test_swarm_members_child_detection_and_archive_conversation_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain = root / "brain"
            store = root / "store"
            hist_path = store / "data" / "history.jsonl"

            cid_root = "swm00001-1111-4111-8111-111111111111"
            cid_worker = "swm00002-1111-4111-8111-111111111111"
            cid_coord_other = "swm00003-1111-4111-8111-111111111111"
            cid_sub = "swm00004-1111-4111-8111-111111111111"
            cid_bridge = "swm00005-1111-4111-8111-111111111111"
            cid_zero_ui = "swm00006-1111-4111-8111-111111111111"

            _write_transcript(
                brain / cid_root,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-01T10:00:00Z", "content": "/gravity-workflow implémente"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-01T10:00:10Z", "model": "gemini-4-neon", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "swarm"}]},
                ],
            )
            swarm_dir = brain / cid_root / ".system_generated" / "swarm"
            swarm_dir.mkdir(parents=True, exist_ok=True)
            (swarm_dir / "members.json").write_text(
                json.dumps(
                    {
                        "title": "Test Swarm",
                        "members": {
                            "coordinator": {"conversation_id": cid_coord_other, "role": "coordinator"},
                            "self-coord": {"conversation_id": cid_root, "role": "worker"},
                            "b-w1-worker": {"conversation_id": cid_worker, "role": "worker"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            sub_dir = brain / cid_root / ".system_generated" / "subagents"
            sub_dir.mkdir(parents=True, exist_ok=True)
            (sub_dir / f"{cid_sub}.json").write_text(
                json.dumps({"conversationId": cid_sub, "subagentDescriptor": {"typeName": "general", "role": "helper"}}),
                encoding="utf-8",
            )

            _write_transcript(
                brain / cid_worker,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-01T10:00:15Z", "content": "/gravity worker"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-01T10:00:20Z", "model": "gemini-4-neon", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50, "tool_calls": []},
                ],
            )
            _write_transcript(
                brain / cid_sub,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-01T10:00:25Z", "content": "Subagent task"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-01T10:00:30Z", "model": "gemini-4-neon", "input_tokens": 400, "cache_read_tokens": 0, "output_tokens": 40, "tool_calls": []},
                ],
            )
            _write_transcript(
                brain / cid_bridge,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-01T10:00:35Z", "content": "[GRAVITY-BRIDGE | job=1] worker"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-01T10:00:40Z", "model": "gemini-4-neon", "input_tokens": 400, "cache_read_tokens": 0, "output_tokens": 40, "tool_calls": []},
                ],
            )
            _write_transcript(
                brain / cid_zero_ui,
                [
                    {"step_index": 0, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-01T10:00:45Z", "model": "gemini-4-neon", "input_tokens": 300, "cache_read_tokens": 0, "output_tokens": 30, "tool_calls": []},
                ],
            )

            known_children = load_known_child_conversation_ids(brain)
            self.assertIn(cid_worker, known_children)
            self.assertIn(cid_sub, known_children)
            self.assertNotIn(cid_coord_other, known_children)
            self.assertNotIn(cid_root, known_children)

            pending_cids = {p["conversation_id"] for p in list_pending_sessions(brain, hist_path, store_dir=store, include_noise=True)}
            self.assertIn(cid_root, pending_cids)
            self.assertNotIn(cid_worker, pending_cids)
            self.assertNotIn(cid_sub, pending_cids)
            self.assertNotIn(cid_bridge, pending_cids)

            for blocked_cid in (cid_worker, cid_sub, cid_bridge, cid_zero_ui):
                with self.assertRaises(ValueError, msg=blocked_cid):
                    archive_conversation(
                        blocked_cid,
                        store_dir=store,
                        history_path=hist_path,
                        brain_dir=brain,
                        catalog_path=CATALOG_PATH,
                    )

            # Root coordinator conversation succeeds cleanly
            saved_root, _, _ = archive_conversation(
                cid_root,
                store_dir=store,
                history_path=hist_path,
                brain_dir=brain,
                catalog_path=CATALOG_PATH,
                label="root-swarm",
            )
            self.assertEqual(saved_root["conversation_id"], cid_root)

            # force=True bypasses the guard when explicitly requested
            forced_rec, _, _ = archive_conversation(
                cid_zero_ui,
                store_dir=store,
                history_path=hist_path,
                brain_dir=brain,
                catalog_path=CATALOG_PATH,
                label="forced-zero-ui",
                force=True,
            )
            self.assertEqual(forced_rec["conversation_id"], cid_zero_ui)

            # update_sealed=True does not reject missing USER_INPUT on existing root seal
            upd_rec, _, _ = archive_conversation(
                cid_zero_ui,
                store_dir=store,
                history_path=hist_path,
                brain_dir=brain,
                catalog_path=CATALOG_PATH,
                label="forced-zero-ui",
                update_sealed=True,
            )
            self.assertEqual(upd_rec["conversation_id"], cid_zero_ui)


if __name__ == "__main__":
    unittest.main()
