#!/usr/bin/env python3
"""Tests unitaires et d'intégration TASK-DIA-02 : séparation user_turns/peer_turns et métriques Diaulos."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = PROJECT_ROOT / "plugin"
CATALOG_PATH = PLUGIN_ROOT / "config" / "pricing_catalog.json"
PROVIDER_SCRIPT = PLUGIN_ROOT / "scripts" / "dashboard_provider.py"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from metrics import (  # noqa: E402
    archive_conversation,
    collect_run_metrics,
    render_session_detail_markdown,
    save_history,
)
from metrics.diaulos_metrics import (  # noqa: E402
    extract_bridge_send_targets,
    merge_diaulos_metrics,
    normalize_diaulos_block,
    parse_bridge_messages,
)
from metrics.transcript_index import _get_transcript_index, parse_agent_transcript  # noqa: E402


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


def _invoke_provider(args: list, *, stdin_obj: dict) -> dict:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", str(PROVIDER_SCRIPT), *args],
        input=json.dumps(stdin_obj),
        text=True,
        encoding="utf-8",
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"dashboard_provider failed (rc={proc.returncode}): {proc.stderr}")
    return json.loads(proc.stdout)


class TestDiaulosMetrics(unittest.TestCase):
    def test_parsers_extract_only_addresses_never_bodies(self) -> None:
        secret = "SECRET_BODY_TOKEN_XYZ_999"
        raw_msg = f'<USER_REQUEST>\n<bridge-message id="m1" from="remote:collegue-pc/claude:MoonScape_Claude">{secret}</bridge-message>\n</USER_REQUEST>'
        self.assertEqual(parse_bridge_messages(raw_msg), ["remote:collegue-pc/claude:MoonScape_Claude"])
        self.assertNotIn(secret, json.dumps(parse_bridge_messages(raw_msg)))

        cmd = (
            f'python3 -m unittest && /usr/bin/python3 ~/.agent-bridge/bridge.py send --reply-to m1 '
            f'"claude:123" "{secret}" ; bridge.py list ; echo "bridge.py send fake {secret}"'
        )
        targets = extract_bridge_send_targets(cmd)
        self.assertEqual(targets, ["claude:123"])
        self.assertNotIn(secret, json.dumps(targets))

        # Whitelisting strips unknown fields from raw blocks
        sanitized = normalize_diaulos_block(
            {
                "user_turns": 2,
                "peer_turns_in": 1,
                "peer_turns_out": 0,
                "body": secret,
                "peers": [{"address": "vibe:7", "in_count": 1, "out_count": 0, "secret": secret}],
            }
        )
        self.assertNotIn(secret, json.dumps(sanitized))
        self.assertEqual(sanitized["peers"][0]["kind"], "vibe")
        self.assertTrue(sanitized["pending_reply"])
        self.assertEqual(sanitized["pending_peers"], ["vibe:7"])

    def test_mixed_transcript_kinds_interruptions_and_pending_transitions(self) -> None:
        secret_in = "SUPER_SECRET_INBOUND_BODY_sk-abc123"
        secret_out = "SUPER_SECRET_OUTBOUND_BODY_token-xyz"
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"
            cid = "d1a00001-1111-4111-8111-111111111111"
            steps = [
                {
                    "step_index": 0,
                    "type": "SYSTEM_MESSAGE",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:00:00Z",
                    "content": 'SessionStart: Send with: /usr/bin/python3 /home/user/.agent-bridge/bridge.py send <to> "<text>"',
                },
                # Human turn 1
                {
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:00:05Z",
                    "content": "/goal implement diaulos metrics",
                },
                # [plan review due] after human turn must NOT increment bridge_interruptions
                {
                    "step_index": 2,
                    "type": "SYSTEM_MESSAGE",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:00:06Z",
                    "content": "[plan review due] after human turn",
                },
                # Peer IN 1 (remote) + immediate [plan review due] -> interruption #1
                {
                    "step_index": 3,
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:01:00Z",
                    "content": f'<bridge-message from="remote:collegue-pc/claude:MoonScape_Claude">{secret_in}</bridge-message>',
                },
                {
                    "step_index": 4,
                    "type": "SYSTEM_MESSAGE",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:01:01Z",
                    "content": "[plan review due] interrupted during bridge message",
                },
                # Reply to remote peer -> clears remote pending
                {
                    "step_index": 5,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:01:30Z",
                    "model": "gemini-3.8-flash-tiered",
                    "input_tokens": 1_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 100,
                    "tool_calls": [
                        {
                            "name": "run_command",
                            "arguments": {
                                "CommandLine": f'/usr/bin/python3 ~/.agent-bridge/bridge.py send "remote:collegue-pc/claude:MoonScape_Claude" "{secret_out}"'
                            },
                        }
                    ],
                },
                # Peer IN 2 (agy:worker-1) + hook SYSTEM_MESSAGE + [plan review due] -> interruption #2
                {
                    "step_index": 6,
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:02:00Z",
                    "content": f'<bridge-message from="agy:worker-1">{secret_in}</bridge-message>',
                },
                {
                    "step_index": 7,
                    "type": "SYSTEM_MESSAGE",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:02:01Z",
                    "content": "Hook telemetry",
                },
                {
                    "step_index": 8,
                    "type": "SYSTEM_MESSAGE",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:02:02Z",
                    "content": "[plan review due]",
                },
                # Reply via bare kind alias 'agy' -> clears agy:worker-1 pending
                {
                    "step_index": 9,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:02:30Z",
                    "model": "gemini-3.8-flash-tiered",
                    "input_tokens": 1_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 100,
                    "tool_calls": [
                        {"name": "bash", "arguments": {"command": f'bridge.py send agy "{secret_out}"'}}
                    ],
                },
                # Peer IN 3 (ext:webhook) with NO reply yet -> pending_reply True!
                {
                    "step_index": 10,
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:03:00Z",
                    "content": f'<bridge-message from="ext:webhook">{secret_in}</bridge-message>',
                },
                # Human turn 2
                {
                    "step_index": 11,
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:04:00Z",
                    "content": "Continue local checks",
                },
                {
                    "step_index": 12,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:04:10Z",
                    "model": "gemini-3.8-flash-tiered",
                    "input_tokens": 1_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 100,
                    "tool_calls": [],
                },
            ]
            tpath = _write_transcript(brain / cid, steps)

            idx = _get_transcript_index(tpath)
            human_entries = [e for e in idx["entries"] if e.get("is_human_user")]
            bridge_entries = [e for e in idx["entries"] if e.get("is_bridge_in")]
            self.assertEqual(len(human_entries), 2)
            self.assertEqual(len(bridge_entries), 3)

            catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
            parsed = parse_agent_transcript(tpath, catalog=catalog, profile="2026_nov_standard")
            self.assertEqual(parsed["user_inputs"], 5)
            self.assertEqual(parsed["user_turns"], 2)
            d = parsed["_diaulos"]
            self.assertEqual(d["user_turns"], 2)
            self.assertEqual(d["peer_turns_in"], 3)
            self.assertEqual(d["peer_turns_out"], 2)
            self.assertEqual(d["peer_turns_total"], 5)
            self.assertEqual(d["bridge_interruptions"], 2)
            self.assertTrue(d["pending_reply"])
            self.assertEqual(d["pending_peers"], ["ext:webhook"])

            peers_by_addr = {p["address"]: p for p in d["peers"]}
            self.assertEqual(peers_by_addr["remote:collegue-pc/claude:MoonScape_Claude"]["kind"], "remote")
            self.assertEqual(peers_by_addr["remote:collegue-pc/claude:MoonScape_Claude"]["in_count"], 1)
            self.assertEqual(peers_by_addr["remote:collegue-pc/claude:MoonScape_Claude"]["out_count"], 1)
            self.assertEqual(peers_by_addr["agy:worker-1"]["kind"], "agy")
            self.assertEqual(peers_by_addr["agy:worker-1"]["out_count"], 1)
            self.assertEqual(peers_by_addr["ext:webhook"]["kind"], "ext")
            self.assertIsNone(peers_by_addr["ext:webhook"]["last_out_ts"])

            # Now append reply to ext:webhook -> pending_reply must flip to False
            steps.append(
                {
                    "step_index": 13,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-02T10:04:30Z",
                    "model": "gemini-3.8-flash-tiered",
                    "input_tokens": 500,
                    "cache_read_tokens": 0,
                    "output_tokens": 50,
                    "tool_calls": [
                        {"name": "run_command", "arguments": {"CommandLine": f'python3 bridge.py send ext:webhook "{secret_out}"'}}
                    ],
                }
            )
            _write_transcript(brain / cid, steps)
            metrics = collect_run_metrics(cid, brain, CATALOG_PATH, gravity_window=False)
            md = render_session_detail_markdown(metrics)
            self.assertFalse(metrics["diaulos"]["pending_reply"])
            self.assertEqual(metrics["diaulos"]["pending_peers"], [])
            self.assertEqual(metrics["diaulos"]["user_turns"], 2)
            self.assertEqual(metrics["diaulos"]["peer_turns_in"], 3)
            self.assertEqual(metrics["diaulos"]["peer_turns_out"], 3)
            self.assertIn("Tours humain / Échanges pairs", md)
            self.assertIn("Pairs Diaulos", md)
            self.assertIn("remote:collegue-pc/claude:MoonScape_Claude", md)

            # Zero body / zero secret invariant
            serialized = json.dumps(metrics, ensure_ascii=False)
            self.assertNotIn(secret_in, serialized)
            self.assertNotIn(secret_out, serialized)
            self.assertNotIn(secret_in, md)
            self.assertNotIn(secret_out, md)

    def test_merge_multi_agent_same_second_and_no_peers_markdown(self) -> None:
        merged = merge_diaulos_metrics(
            [
                {
                    "user_turns": 1,
                    "peer_turns_in": 1,
                    "peer_turns_out": 0,
                    "pending_reply": True,
                    "pending_peers": ["claude:1"],
                    "bridge_interruptions": 1,
                    "peers": [
                        {"address": "claude:1", "kind": "claude", "in_count": 1, "out_count": 0, "last_in_ts": "2026-12-02T12:00:00Z", "last_out_ts": None}
                    ],
                },
                {
                    "user_turns": 0,
                    "peer_turns_in": 0,
                    "peer_turns_out": 1,
                    "pending_reply": False,
                    "pending_peers": [],
                    "bridge_interruptions": 0,
                    "peers": [
                        {"address": "claude:1", "kind": "claude", "in_count": 0, "out_count": 1, "last_in_ts": None, "last_out_ts": "2026-12-02T12:00:00Z"}
                    ],
                },
            ]
        )
        self.assertFalse(merged["pending_reply"])
        self.assertEqual(merged["peer_turns_total"], 2)

        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"
            cid = "d1a00002-1111-4111-8111-111111111111"
            sub = "d1a00002-sub1-4111-8111-111111111111"
            _write_transcript(
                brain / cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T10:00:00Z", "content": "/gravity build"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T10:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": []},
                ],
            )
            _write_subagent(brain / cid, sub, "builder", "Dev", spawn_step=1)
            _write_transcript(
                brain / sub,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T10:00:02Z", "content": "Build"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T10:00:08Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50, "tool_calls": [{"name": "finish"}]},
                ],
            )
            metrics = collect_run_metrics(cid, brain, CATALOG_PATH)
            self.assertEqual(metrics["diaulos"]["peer_turns_total"], 0)
            self.assertEqual(metrics["diaulos"]["user_turns"], 2)
            md = render_session_detail_markdown(metrics)
            self.assertIn("Tours humain / Échanges pairs", md)
            self.assertNotIn("Pairs Diaulos (agent-bridge)", md)

    def test_dashboard_provider_relays_diaulos_and_legacy_history_compat(self) -> None:
        secret_body = "TOP_SECRET_BRIDGE_PAYLOAD_999"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_home = root / "gravity_home"
            m_home = g_home / "metrics"
            brain = root / "brain"
            hist_path = m_home / "data" / "history.jsonl"

            # Legacy history record without 'diaulos' field
            legacy_rec = {
                "schema_version": "2.1.0",
                "status": "archived",
                "label": "legacy-no-diaulos",
                "detail_slug": "legacy-no-diaulos",
                "conversation_id": "leg-0000-1111-2222-333333333333",
                "project": "Demo",
                "pricing_profile": "2026_nov_standard",
                "started_at": "2026-11-20T10:00:00Z",
                "ended_at": "2026-11-20T10:05:00Z",
                "wall_clock_s": 300.0,
                "primary_model": "gemini-3.8-flash-tiered",
                "agents": 1,
                "llm_calls": 2,
                "user_inputs": 4,
                "input_tokens": 1000,
                "cache_read_tokens": 0,
                "output_tokens": 100,
                "total_tokens": 1100,
                "cost_usd": 0.01,
                "cost_2027_usd": 0.01,
            }
            save_history(hist_path, [legacy_rec])

            # Diaulos session archived via archive_conversation
            cid_dia = "d1a00003-1111-4111-8111-111111111111"
            _write_transcript(
                brain / cid_dia,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T14:00:00Z", "content": "/goal co-dev"},
                    {"step_index": 1, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-02T14:01:00Z", "content": f'<bridge-message from="claude:peer1">{secret_body}</bridge-message>'},
                    {"step_index": 2, "type": "SYSTEM_MESSAGE", "status": "DONE", "created_at": "2026-12-02T14:01:01Z", "content": "[plan review due]"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-02T14:01:20Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1200, "cache_read_tokens": 0, "output_tokens": 120, "tool_calls": []},
                ],
            )
            archive_conversation(
                cid_dia,
                store_dir=m_home,
                history_path=hist_path,
                brain_dir=brain,
                catalog_path=CATALOG_PATH,
                label="diaulos-run",
                project="Demo",
            )

            view = _invoke_provider(
                ["--view", "metrics", "--json"],
                stdin_obj={"params": {}, "context": {"metrics_home": str(m_home), "brain_dir": str(brain)}},
            )
            by_lbl = {r["label"]: r for r in view["records"]}
            self.assertEqual(
                by_lbl["legacy-no-diaulos"]["diaulos"],
                {
                    "user_turns": 4,
                    "peer_turns_in": 0,
                    "peer_turns_out": 0,
                    "peer_turns_total": 0,
                    "pending_reply": False,
                    "pending_peers": [],
                    "bridge_interruptions": 0,
                    "peers": [],
                },
            )
            dia_rec = by_lbl["diaulos-run"]["diaulos"]
            self.assertEqual(dia_rec["user_turns"], 1)
            self.assertEqual(dia_rec["peer_turns_in"], 1)
            self.assertEqual(dia_rec["peer_turns_out"], 0)
            self.assertEqual(dia_rec["bridge_interruptions"], 1)
            self.assertTrue(dia_rec["pending_reply"])
            self.assertEqual(dia_rec["pending_peers"], ["claude:peer1"])

            kpis = view["kpis"]
            self.assertEqual(kpis["total_user_turns"], 5)
            self.assertEqual(kpis["diaulos_sessions_count"], 1)
            self.assertEqual(kpis["diaulos_peer_turns_total"], 1)
            self.assertEqual(kpis["diaulos_pending_reply_count"], 1)

            det_dia = _invoke_provider(
                ["--view", "session-detail", "--json"],
                stdin_obj={"params": {"target": "diaulos-run"}, "context": {"metrics_home": str(m_home)}},
            )
            self.assertTrue(det_dia["detail"]["diaulos"]["pending_reply"])
            self.assertEqual(det_dia["record"]["diaulos"]["peer_turns_in"], 1)

            det_leg = _invoke_provider(
                ["--view", "session-detail", "--json"],
                stdin_obj={"params": {"target": "legacy-no-diaulos"}, "context": {"metrics_home": str(m_home)}},
            )
            self.assertEqual(det_leg["detail"]["diaulos"]["user_turns"], 4)
            self.assertFalse(det_leg["detail"]["diaulos"]["pending_reply"])

            # Ensure secret body never leaks into SPI payloads, history.jsonl, or reports/*.md
            self.assertNotIn(secret_body, json.dumps(view, ensure_ascii=False))
            self.assertNotIn(secret_body, json.dumps(det_dia, ensure_ascii=False))
            self.assertNotIn(secret_body, hist_path.read_text(encoding="utf-8"))
            self.assertNotIn(secret_body, (m_home / "reports" / "diaulos-run.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
