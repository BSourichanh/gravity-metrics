#!/usr/bin/env python3
"""Tests d'intégration du moteur d'efficacité token & autocompact (`TASK-UX-11-W2B`, 100 % stdlib)."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
PLUGIN_ROOT = REPO_ROOT / "plugin"
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from metrics import (  # noqa: E402
    aggregate_technical_signals,
    build_recorded_index,
    collect_run_metrics,
    extract_technical_signals,
    load_history,
    parse_agent_transcript,
    record_session_metrics,
    save_history,
    to_session_record,
)
from metrics.transcript_index import _get_transcript_index  # noqa: E402

CATALOG_PATH = PLUGIN_ROOT / "config" / "pricing_catalog.json"


def _write_transcript(conv_dir: Path, lines: list) -> Path:
    tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text("\n".join(json.dumps(item) for item in lines) + "\n", encoding="utf-8")
    return tpath


def _write_subagent_meta(
    parent_dir: Path,
    child_id: str,
    type_name: str,
    role: str,
    spawn_step: int = 1,
    state: str = "SUBAGENT_STATE_DONE",
) -> None:
    sub_dir = parent_dir / ".system_generated" / "subagents"
    sub_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "conversationId": child_id,
        "subagentDescriptor": {"typeName": type_name, "role": role},
        "state": state,
        "spawnStepIndex": spawn_step,
        "workspaceUris": [],
    }
    (sub_dir / f"{child_id}.json").write_text(json.dumps(payload), encoding="utf-8")


class TestTokenEfficiencyMetrics(unittest.TestCase):
    def test_technical_signals_auto_vs_manual_compact_and_efficiency(self) -> None:
        steps = [
            {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-03T10:00:00Z", "content": "Start"},
            {
                "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-03T10:00:05Z",
                "model": "gemini-4-neon", "input_tokens": 20_000, "cache_read_tokens": 240_000, "output_tokens": 500,
                "tool_calls": [{"name": "manage_task"}],
            },
            # Autocompact 1: plain CHECKPOINT (no /compact USER_INPUT)
            {"step_index": 2, "type": "CHECKPOINT", "status": "DONE", "created_at": "2026-12-03T10:00:10Z"},
            # Immediate post-checkpoint turn with high input_tokens -> NOT a cache_spike
            {
                "step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-03T10:00:15Z",
                "model": "gemini-4-neon", "input_tokens": 45_000, "cache_read_tokens": 10_000, "output_tokens": 400,
                "tool_calls": [{"name": "edit_file", "args": {"Path": "plugin/a.py"}}],
            },
            # Manual compact 1: USER_INPUT /compact + SYSTEM_MESSAGE + CHECKPOINT
            {"step_index": 4, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-03T10:01:00Z", "content": "<USER_REQUEST>/compact focus</USER_REQUEST>"},
            {"step_index": 5, "type": "SYSTEM_MESSAGE", "status": "DONE", "created_at": "2026-12-03T10:01:01Z", "content": "Compacting"},
            {"step_index": 6, "type": "CHECKPOINT", "status": "DONE", "created_at": "2026-12-03T10:01:02Z"},
            # Autocompact 2: /compact inside SYSTEM_MESSAGE must be ignored
            {"step_index": 7, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-03T10:02:00Z", "content": "<SYSTEM_MESSAGE>Hint /compact</SYSTEM_MESSAGE><USER_REQUEST>go</USER_REQUEST>"},
            {"step_index": 8, "type": "CHECKPOINT", "status": "DONE", "created_at": "2026-12-03T10:02:01Z"},
            # Model switch + text_only
            {
                "step_index": 9, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-03T10:02:05Z",
                "model": "gemini-3.8-flash-tiered", "input_tokens": 35_000, "cache_read_tokens": 5_000, "output_tokens": 100,
                "tool_calls": [],
            },
            # Cache spike > 30k on same model
            {
                "step_index": 10, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-03T10:02:10Z",
                "model": "gemini-3.8-flash-tiered", "input_tokens": 32_000, "cache_read_tokens": 220_000, "output_tokens": 300,
                "tool_calls": [{"name": "write_file", "args": {"Path": "plugin/b.py"}}],
            },
            {"step_index": 11, "type": "ERROR_MESSAGE", "status": "ERROR", "created_at": "2026-12-03T10:02:12Z", "content": "HTTP 503 UNAVAILABLE"},
        ]

        sig = extract_technical_signals(steps)
        self.assertEqual(sig["auto_compact_count"], 2)
        self.assertEqual(sig["manual_compact_count"], 1)
        self.assertEqual(sig["compaction_count"], 3)
        eff = sig["efficiency"]
        self.assertEqual(eff["auto_compact_count"], 2)
        self.assertEqual(eff["manual_compact_count"], 1)
        self.assertEqual(eff["compaction_count"], 3)
        self.assertEqual(eff["meta_new_tokens"], 20_500)
        self.assertEqual(eff["text_only_new_tokens"], 35_100)
        self.assertEqual(eff["productive_new_tokens"], 45_400 + 32_300)
        self.assertEqual(eff["mutation_count"], 2)
        self.assertEqual(eff["model_switch_count"], 1)
        self.assertEqual(eff["model_switch_uncached_tokens"], 35_000)
        self.assertEqual(eff["cache_spike_count"], 1)
        self.assertEqual(eff["cache_spike_uncached_tokens"], 32_000)
        self.assertEqual(eff["turns_over_250k_count"], 2)
        self.assertEqual(eff["turns_over_250k_pct"], 50.0)
        self.assertEqual(eff["error_breakdown"], {"api_503": 1, "hook_denial": 0, "tool_error": 0})

    def test_transcript_index_and_parse_agent_transcript_expose_efficiency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing_idx = _get_transcript_index(root / "missing.jsonl")
            self.assertFalse(missing_idx["exists"])
            self.assertEqual(missing_idx["auto_compact_count"], 0)
            self.assertEqual(missing_idx["manual_compact_count"], 0)
            self.assertEqual(missing_idx["efficiency"]["compaction_count"], 0)

            cid = "idx00001-1111-4111-8111-111111111111"
            tpath = _write_transcript(
                root / cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-03T11:00:00Z", "content": "/compact"},
                    {"step_index": 1, "type": "CHECKPOINT", "status": "DONE", "created_at": "2026-12-03T11:00:01Z"},
                    {
                        "step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-03T11:00:05Z",
                        "model": "gemini-4-neon", "input_tokens": 10_000, "cache_read_tokens": 50_000, "output_tokens": 500,
                        "tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/shot.png"}}, {"name": "edit_file", "args": {"Path": "a.py"}}],
                    },
                    {"step_index": 3, "type": "CHECKPOINT", "status": "DONE", "created_at": "2026-12-03T11:00:10Z"},
                ],
            )
            idx = _get_transcript_index(tpath)
            self.assertEqual(idx["manual_compact_count"], 1)
            self.assertEqual(idx["auto_compact_count"], 1)
            self.assertEqual(idx["compaction_count"], 2)
            self.assertEqual(idx["efficiency"]["image_reads_root_count"], 1)
            self.assertEqual(idx["efficiency"]["mutation_count"], 1)

            from metrics.pricing import load_pricing_catalog
            cat = load_pricing_catalog(CATALOG_PATH)
            parsed = parse_agent_transcript(tpath, cat, "2026_nov_standard")
            self.assertEqual(parsed["manual_compact_count"], 1)
            self.assertEqual(parsed["auto_compact_count"], 1)
            self.assertEqual(parsed["compaction_count"], 2)
            self.assertEqual(parsed["efficiency"]["productive_new_tokens"], 10_500)
            self.assertEqual(parsed["efficiency"]["image_reads_root_count"], 1)

            # Windowed parsing excludes earlier manual compact
            windowed = parse_agent_transcript(tpath, cat, "2026_nov_standard", start_line_idx=2)
            self.assertEqual(windowed["manual_compact_count"], 0)
            self.assertEqual(windowed["auto_compact_count"], 1)
            self.assertEqual(windowed["compaction_count"], 1)

    def test_collect_run_metrics_and_history_roundtrip_plus_legacy_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain = root / "brain"
            store = root / "store"
            hist = store / "data" / "history.jsonl"
            root_id = "effroot1-1111-4111-8111-111111111111"
            child_id = "effsub02-2222-4222-8222-222222222222"

            _write_transcript(
                brain / root_id,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-03T12:00:00Z", "content": "/gravity-workflow fix"},
                    {
                        "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-03T12:00:05Z",
                        "model": "gemini-4-neon", "input_tokens": 2_800, "cache_read_tokens": 10_000, "output_tokens": 200,
                        "tool_calls": [{"name": "read_file", "args": {"Path": "ui.png"}}, {"name": "invoke_subagent"}],
                    },
                    {"step_index": 2, "type": "CHECKPOINT", "status": "DONE", "created_at": "2026-12-03T12:00:10Z"},
                ],
            )
            _write_subagent_meta(brain / root_id, child_id, "worker", "Swarm Worker (builder)", spawn_step=1)
            _write_transcript(
                brain / child_id,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-03T12:00:06Z", "content": "/compact"},
                    {"step_index": 1, "type": "CHECKPOINT", "status": "DONE", "created_at": "2026-12-03T12:00:07Z"},
                    {
                        "step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-03T12:00:08Z",
                        "model": "gemini-3.8-flash-tiered", "input_tokens": 900, "cache_read_tokens": 5_000, "output_tokens": 100,
                        # Subagent image read must NOT inflate image_reads_root_count
                        "tool_calls": [{"name": "read_file", "args": {"Path": "child.png"}}, {"name": "edit_file", "args": {"Path": "x.py"}}],
                    },
                ],
            )

            m = collect_run_metrics(root_id, brain, CATALOG_PATH, project="gravity-metrics", store_dir=store)
            # Root useful = 2800 + 200 = 3000 ; Total useful = 3000 + (900 + 100) = 4000 -> 75.0%
            self.assertEqual(m["summary"]["auto_compact_count"], 1)
            self.assertEqual(m["summary"]["manual_compact_count"], 1)
            self.assertEqual(m["summary"]["compaction_count"], 2)
            self.assertGreater(m["summary"]["cost_usd"]["total_usd"], 0.0)
            self.assertEqual(m["technical_signals"]["auto_compact_count"], 1)
            self.assertEqual(m["technical_signals"]["manual_compact_count"], 1)

            eff = m["efficiency"]
            self.assertEqual(eff, m["summary"]["efficiency"])
            self.assertEqual(eff, m["technical_signals"]["efficiency"])
            self.assertEqual(eff["root_token_share_pct"], 75.0)
            self.assertEqual(eff["image_reads_root_count"], 1)
            self.assertEqual(eff["mutation_count"], 1)
            self.assertEqual(eff["productive_new_tokens"], 4_000)
            self.assertEqual(eff["efficiency_pct"], 100.0)
            self.assertEqual(eff["context_series"], [12_800])

            # History serialization + round-trip
            rec = to_session_record(m, label="eff-run")
            self.assertEqual(rec["auto_compact_count"], 1)
            self.assertEqual(rec["manual_compact_count"], 1)
            self.assertEqual(rec["compaction_count"], 2)
            self.assertEqual(rec["efficiency"]["root_token_share_pct"], 75.0)
            self.assertGreater(rec["cost_usd"], 0.0)

            record_session_metrics(m, store_dir=store, history_path=hist, label="eff-run")
            # Append a legacy record without efficiency/auto_compact_count/manual_compact_count
            legacy_rec = {
                "schema_version": "2.1.0",
                "status": "archived",
                "label": "legacy-no-eff",
                "conversation_id": "leg00001-1111-4111-8111-111111111111",
                "ended_at": "2026-11-20T10:00:00Z",
                "input_tokens": 1000,
                "cache_read_tokens": 0,
                "output_tokens": 100,
                "compaction_count": 1,
                "cost_usd": 0.05,
            }
            existing = load_history(hist)
            save_history(hist, [legacy_rec, *existing])
            reloaded = load_history(hist)
            self.assertEqual(len(reloaded), 2)
            self.assertIsNone(reloaded[0].get("efficiency"))
            self.assertIsNone(reloaded[0].get("auto_compact_count"))
            self.assertEqual(reloaded[1]["efficiency"]["root_token_share_pct"], 75.0)

            rec_by_cid, recent = build_recorded_index(reloaded)
            self.assertEqual(rec_by_cid[legacy_rec["conversation_id"]]["auto_compact_count"], 0)
            self.assertEqual(rec_by_cid[legacy_rec["conversation_id"]]["compaction_count"], 1)
            self.assertEqual(rec_by_cid[root_id]["auto_compact_count"], 1)
            self.assertEqual(rec_by_cid[root_id]["manual_compact_count"], 1)
            self.assertEqual(len(recent), 2)


if __name__ == "__main__":
    unittest.main()
