#!/usr/bin/env python3
"""Tests unitaires SPI-1 pour plugin/scripts/dashboard_provider.py (100 % stdlib)."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = PROJECT_ROOT / "plugin"
PROVIDER_SCRIPT = PLUGIN_ROOT / "scripts" / "dashboard_provider.py"
CATALOG_PATH = PLUGIN_ROOT / "config" / "pricing_catalog.json"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from metrics import (  # noqa: E402
    archive_conversation,
    ignore_session,
    load_active_captures,
    load_history,
    load_ignored_sessions,
    load_session_meta,
    record_session_meta,
    start_active_capture,
)


def _write_transcript(conv_dir: Path, lines: list) -> Path:
    tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return tpath


def _invoke(args: list, *, stdin_obj: dict = None, env_extra: dict = None) -> dict:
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
        raise AssertionError(f"dashboard_provider failed (rc={proc.returncode}): {proc.stderr}")
    return json.loads(proc.stdout)


class TestDashboardProviderSpi1(unittest.TestCase):
    def test_metrics_view_session_detail_audit_detail_and_actions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_home = root / "gravity_home"
            m_home = g_home / "metrics"
            brain = root / "brain"
            ws = root / "ProjetDash"
            (ws / "audits" / "agents").mkdir(parents=True)
            (ws / "audits" / "code").mkdir(parents=True)
            (ws / "audits" / "agents" / "README.md").write_text("# Index Audits\n\nVerdict : PASS\n", encoding="utf-8")
            (ws / "audits" / "agents" / "2026-11-26-revue.md").write_text("# Revue Agent\n\nVerdict : PASS\n", encoding="utf-8")
            (ws / "audits" / "code" / "secret-code.md").write_text("# Code Secret\n\nVerdict : FAIL\n", encoding="utf-8")

            cid_rec = "11111111-aaaa-bbbb-cccc-000000000001"
            cid_pend = "22222222-aaaa-bbbb-cccc-000000000002"
            _write_transcript(
                brain / cid_rec,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-26T10:00:00Z", "content": "/gravity build api"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-26T10:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 12_000, "cache_read_tokens": 8_000, "output_tokens": 500, "tool_calls": []},
                ],
            )
            _write_transcript(
                brain / cid_pend,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-26T11:00:00Z", "content": "/gravity test ui"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-26T11:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 6_000, "cache_read_tokens": 0, "output_tokens": 200, "tool_calls": []},
                ],
            )
            record_session_meta(cid_pend, cwd=str(ws), project="ProjetDash", store_dir=m_home)
            start_active_capture(cid_pend, start_step=0, label="pend-cap", project="ProjetDash", store_dir=m_home)

            archive_conversation(
                cid_rec, store_dir=m_home, history_path=m_home / "data" / "history.jsonl",
                brain_dir=brain, catalog_path=CATALOG_PATH, label="dash-run", project="ProjetDash",
            )
            # Inject raw trajectory into report JSON to verify stripping
            rpt_path = m_home / "reports" / "dash-run.json"
            rpt_obj = json.loads(rpt_path.read_text(encoding="utf-8"))
            rpt_obj["raw_trajectory"] = [{"secret": True}]
            if rpt_obj.get("agents"):
                rpt_obj["agents"][0]["transcript"] = [{"huge": True}]
            rpt_path.write_text(json.dumps(rpt_obj), encoding="utf-8")

            env_extra = {"GRAVITY_HOME": str(g_home), "ANTIGRAVITY_BRAIN_DIR": str(brain)}
            env_extra.pop("GRAVITY_METRICS_HOME", None)

            # 1) --view metrics (all required keys + audits/code excluded)
            view_res = _invoke(
                ["--view", "metrics", "--json"],
                stdin_obj={"params": {"project": "ProjetDash", "limit": 10}, "context": {"metrics_home": str(m_home)}},
                env_extra=env_extra,
            )
            required_keys = {
                "changed", "unchanged", "signature", "metrics_home", "metrics_md_uri",
                "filters", "total_records", "total_matching", "truncated", "kpis",
                "projects", "by_project", "records", "active_captures",
                "pending_sessions", "ignored_sessions", "audits", "index_audit",
                "index_audits", "warnings",
            }
            self.assertTrue(required_keys.issubset(view_res.keys()), required_keys - set(view_res))
            self.assertTrue(view_res["changed"])
            self.assertFalse(view_res["unchanged"])
            self.assertEqual(view_res["total_matching"], 1)
            self.assertEqual(len(view_res["pending_sessions"]), 1)
            self.assertEqual([a["filename"] for a in view_res["audits"]], ["2026-11-26-revue.md"])
            self.assertEqual(view_res["index_audit"]["filename"], "README.md")

            # 2) --since-signature unchanged fast-path
            unch = _invoke(
                ["--view", "metrics", "--since-signature", view_res["signature"], "--json"],
                stdin_obj={"params": {"project": "ProjetDash", "limit": 10}, "context": {"metrics_home": str(m_home)}},
                env_extra=env_extra,
            )
            self.assertEqual(unch, {"changed": False, "unchanged": True, "signature": view_res["signature"]})

            # 3) --view session-detail (required keys + trajectory stripped)
            det = _invoke(
                ["--view", "session-detail", "--json"],
                stdin_obj={"params": {"target": "dash-run"}, "context": {"metrics_home": str(m_home)}},
                env_extra=env_extra,
            )
            for k in ("found", "source", "target", "slug", "conversation_id", "label", "report_md_uri", "detail", "record", "warnings"):
                self.assertIn(k, det)
            self.assertTrue(det["found"])
            self.assertEqual(det["source"], "report_json")
            self.assertNotIn("raw_trajectory", det["detail"])
            if det["detail"].get("agents"):
                self.assertNotIn("transcript", det["detail"]["agents"][0])

            # 4) --view audit-detail (allows agents audit, blocks audits/code & traversal)
            aud_ok = _invoke(
                ["--view", "audit-detail", "--json"],
                stdin_obj={"params": {"path": "2026-11-26-revue.md"}, "context": {"metrics_home": str(m_home)}},
                env_extra=env_extra,
            )
            self.assertTrue(aud_ok["found"])
            self.assertIn("Revue Agent", aud_ok["content"])
            for bad_aud in ("code/secret-code.md", "../code/secret-code.md"):
                aud_bad = _invoke(
                    ["--view", "audit-detail", "--json"],
                    stdin_obj={"params": {"path": bad_aud}, "context": {"metrics_home": str(m_home)}},
                    env_extra=env_extra,
                )
                self.assertFalse(aud_bad["found"])

            # 5) Actions: ignore -> unignore -> update-meta -> record -> remove
            ign = _invoke(
                ["--action", "ignore", "--json"],
                stdin_obj={"params": {"target": cid_pend[:8], "reason": "noise"}, "context": {"metrics_home": str(m_home), "brain_dir": str(brain)}},
                env_extra=env_extra,
            )
            self.assertTrue(ign["ok"])
            self.assertIn(cid_pend, load_ignored_sessions(m_home))

            unign = _invoke(
                ["--action", "unignore", "--json"],
                stdin_obj={"params": {"target": cid_pend[:8]}, "context": {"metrics_home": str(m_home), "brain_dir": str(brain)}},
                env_extra=env_extra,
            )
            self.assertTrue(unign["ok"])
            self.assertNotIn(cid_pend, load_ignored_sessions(m_home))

            upd_m = _invoke(
                ["--action", "update-meta", "--json"],
                stdin_obj={"params": {"target": "dash-run", "label": "dash-renamed", "note": "updated"}, "context": {"metrics_home": str(m_home)}},
                env_extra=env_extra,
            )
            self.assertTrue(upd_m["ok"])
            self.assertEqual(upd_m["record"]["label"], "dash-renamed")

            rec_act = _invoke(
                ["--action", "record", "--json"],
                stdin_obj={"params": {"target": cid_pend, "label": "pend-recorded", "project": "ProjetDash"}, "context": {"metrics_home": str(m_home), "brain_dir": str(brain)}},
                env_extra=env_extra,
            )
            self.assertTrue(rec_act["ok"])
            self.assertEqual(len(load_history(m_home / "data" / "history.jsonl")), 2)

            rm_act = _invoke(
                ["--action", "remove", "--json"],
                stdin_obj={"params": {"target": "pend-recorded", "purge_reports": True}, "context": {"metrics_home": str(m_home)}},
                env_extra=env_extra,
            )
            self.assertTrue(rm_act["ok"])
            self.assertFalse(rm_act["already_absent"])
            self.assertTrue(rm_act["cleaned_sources"]["history"])
            self.assertEqual(rm_act["remaining"], 1)

    def test_pending_excludes_session_meta_subagents_and_non_gravity_and_surfaces_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_home = root / "gravity_home"
            m_home = g_home / "metrics"
            brain = root / "brain"

            cid_grav = "aaaa1111-aaaa-bbbb-cccc-000000000001"
            cid_sub = "bbbb2222-aaaa-bbbb-cccc-000000000002"
            cid_nongrav = "cccc3333-aaaa-bbbb-cccc-000000000003"
            cid_meta_only = "dddd4444-aaaa-bbbb-cccc-000000000004"
            cid_orphan_cap = "eeee5555-aaaa-bbbb-cccc-000000000005"
            cid_orphan_ign = "ffff6666-aaaa-bbbb-cccc-000000000006"

            _write_transcript(
                brain / cid_grav,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-27T08:00:00Z", "content": "/gravity build feature"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T08:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 5_000, "cache_read_tokens": 0, "output_tokens": 200, "tool_calls": [{"name": "edit_file"}]},
                ],
            )
            _write_transcript(
                brain / cid_sub,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-27T08:01:00Z", "content": "[GRAVITY-BRIDGE] child worker"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T08:01:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 4_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "edit_file"}]},
                ],
            )
            _write_transcript(
                brain / cid_nongrav,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-27T08:02:00Z", "content": "Simple question sans gravity"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T08:02:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 3_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "edit_file"}]},
                ],
            )

            for cid in (cid_grav, cid_sub, cid_nongrav, cid_meta_only):
                record_session_meta(cid, cwd=str(root / "ProjA"), project="ProjA", store_dir=m_home)
            start_active_capture(cid_orphan_cap, start_step=0, label="orphan-cap", project="ProjA", store_dir=m_home)
            ignore_session(cid_orphan_ign, reason="old-orphan", store_dir=m_home)

            env_extra = {"GRAVITY_HOME": str(g_home)}
            ctx = {"metrics_home": str(m_home), "brain_dir": str(brain)}
            view = _invoke(["--view", "metrics", "--json"], stdin_obj={"params": {}, "context": ctx}, env_extra=env_extra)

            pending_by_cid = {p["conversation_id"]: p for p in view["pending_sessions"]}
            ignored_by_cid = {i["conversation_id"]: i for i in view["ignored_sessions"]}

            self.assertEqual(set(pending_by_cid), {cid_grav, cid_orphan_cap})
            self.assertTrue(pending_by_cid[cid_grav]["brain_exists"])
            self.assertFalse(pending_by_cid[cid_grav]["orphan"])
            self.assertFalse(pending_by_cid[cid_orphan_cap]["brain_exists"])
            self.assertTrue(pending_by_cid[cid_orphan_cap]["orphan"])

            self.assertEqual(set(ignored_by_cid), {cid_orphan_ign})
            self.assertFalse(ignored_by_cid[cid_orphan_ign]["brain_exists"])
            self.assertTrue(ignored_by_cid[cid_orphan_ign]["orphan"])
            for excluded in (cid_sub, cid_nongrav, cid_meta_only):
                self.assertNotIn(excluded, pending_by_cid)
                self.assertNotIn(excluded, ignored_by_cid)

            # Removing brain_dir triggers safe fallback (still zero session_meta pollution)
            missing_brain = root / "missing_brain"
            fb_view = _invoke(
                ["--view", "metrics", "--json"],
                stdin_obj={"params": {}, "context": {"metrics_home": str(m_home), "brain_dir": str(missing_brain)}},
                env_extra=env_extra,
            )
            self.assertEqual({p["conversation_id"] for p in fb_view["pending_sessions"]}, {cid_orphan_cap})
            self.assertEqual({i["conversation_id"] for i in fb_view["ignored_sessions"]}, {cid_orphan_ign})
            self.assertFalse(fb_view["pending_sessions"][0]["brain_exists"])
            self.assertTrue(fb_view["pending_sessions"][0]["orphan"])

            # Removing orphan capture & orphan ignored cleans them completely
            rm_cap = _invoke(
                ["--action", "remove", "--json"],
                stdin_obj={"params": {"target": cid_orphan_cap}, "context": ctx},
                env_extra=env_extra,
            )
            self.assertTrue(rm_cap["ok"])
            self.assertFalse(rm_cap["already_absent"])
            self.assertTrue(rm_cap["cleaned_sources"]["active_captures"])

            rm_ign = _invoke(
                ["--action", "remove", "--json"],
                stdin_obj={"params": {"target": cid_orphan_ign}, "context": ctx},
                env_extra=env_extra,
            )
            self.assertTrue(rm_ign["ok"])
            self.assertFalse(rm_ign["already_absent"])
            self.assertTrue(rm_ign["cleaned_sources"]["ignored"])

            view_after = _invoke(["--view", "metrics", "--json"], stdin_obj={"params": {}, "context": ctx}, env_extra=env_extra)
            self.assertEqual([p["conversation_id"] for p in view_after["pending_sessions"]], [cid_grav])
            self.assertEqual(view_after["ignored_sessions"], [])
            self.assertNotIn(cid_orphan_cap, load_active_captures(m_home))
            self.assertNotIn(cid_orphan_ign, load_ignored_sessions(m_home))

            # Brain dir appearance/mutation invalidates signature via _stat_token(brain_dir)
            sig_before = view_after["signature"]
            cid_new = "99990000-aaaa-bbbb-cccc-000000000009"
            _write_transcript(
                brain / cid_new,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-27T08:05:00Z", "content": "/gravity new"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T08:05:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 2_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "write_file"}]},
                ],
            )
            os.utime(brain, None)
            view_new = _invoke(
                ["--view", "metrics", "--since-signature", sig_before, "--json"],
                stdin_obj={"params": {}, "context": ctx},
                env_extra=env_extra,
            )
            self.assertTrue(view_new["changed"])
            self.assertNotEqual(view_new["signature"], sig_before)
            self.assertIn(cid_new, {p["conversation_id"] for p in view_new["pending_sessions"]})

    def test_remove_detail_slug_without_resurrection_and_idempotent_ghost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_home = root / "gravity_home"
            m_home = g_home / "metrics"
            brain = root / "brain"

            cid = "77778888-aaaa-bbbb-cccc-000000000007"
            _write_transcript(
                brain / cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-27T09:00:00Z", "content": "/gravity mixed"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T09:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 9_000, "cache_read_tokens": 0, "output_tokens": 300, "tool_calls": [{"name": "edit_file"}]},
                ],
            )
            record_session_meta(cid, cwd=str(root / "ProjMix"), project="ProjMix", store_dir=m_home)
            saved_rec, _, _ = archive_conversation(
                cid, store_dir=m_home, history_path=m_home / "data" / "history.jsonl",
                brain_dir=brain, catalog_path=CATALOG_PATH, label="Dash Run Mixed", project="ProjMix",
            )
            slug = saved_rec["detail_slug"]
            self.assertNotEqual(slug, "Dash Run Mixed")
            # Simulate leftover ignored/meta entries + deleted brain folder
            ignore_session(cid, reason="stale-ignore", store_dir=m_home)
            for p in sorted((brain / cid).rglob("*"), reverse=True):
                p.unlink() if p.is_file() else p.rmdir()
            (brain / cid).rmdir()

            env_extra = {"GRAVITY_HOME": str(g_home)}
            ctx = {"metrics_home": str(m_home), "brain_dir": str(brain)}

            rm_res = _invoke(
                ["--action", "remove", "--json"],
                stdin_obj={"params": {"target": slug, "conversation_id": cid}, "context": ctx},
                env_extra=env_extra,
            )
            self.assertTrue(rm_res["ok"])
            self.assertFalse(rm_res["already_absent"])
            self.assertEqual(rm_res["remaining"], 0)
            self.assertTrue(rm_res["cleaned_sources"]["history"])
            self.assertTrue(rm_res["cleaned_sources"]["reports"])
            self.assertTrue(rm_res["cleaned_sources"]["ignored"])
            self.assertTrue(rm_res["cleaned_sources"]["session_meta"])
            self.assertFalse((m_home / "reports" / f"{slug}.json").exists())
            self.assertFalse((m_home / "reports" / f"{slug}.md").exists())
            self.assertNotIn(cid, load_session_meta(m_home))
            self.assertNotIn(cid, load_ignored_sessions(m_home))

            # Zero resurrection in get_metrics_view
            view_clean = _invoke(["--view", "metrics", "--json"], stdin_obj={"params": {}, "context": ctx}, env_extra=env_extra)
            self.assertEqual(view_clean["total_records"], 0)
            self.assertEqual(view_clean["pending_sessions"], [])
            self.assertEqual(view_clean["ignored_sessions"], [])

            # Idempotent remove on already-removed slug & completely unknown ghost
            rm_again = _invoke(
                ["--action", "remove", "--json"],
                stdin_obj={"params": {"target": slug, "conversation_id": cid}, "context": ctx},
                env_extra=env_extra,
            )
            self.assertTrue(rm_again["ok"])
            self.assertTrue(rm_again["already_absent"])
            self.assertEqual(rm_again["remaining"], 0)
            self.assertFalse(any(rm_again["cleaned_sources"].values()))

            rm_ghost = _invoke(
                ["--action", "remove", "--json"],
                stdin_obj={"params": {"target": "ghost-session-absent"}, "context": ctx},
                env_extra=env_extra,
            )
            self.assertTrue(rm_ghost["ok"])
            self.assertTrue(rm_ghost["already_absent"])
            self.assertEqual(rm_ghost["remaining"], 0)

    def test_health_view_ro_states_and_symlink_safety(self) -> None:
        mod_cfg = json.loads((PLUGIN_ROOT / "config" / "module.json").read_text(encoding="utf-8"))
        self.assertIn("health", mod_cfg["dashboard"]["views"])
        self.assertIn("live-meta", mod_cfg["dashboard"]["views"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m_home = root / "metrics_uninit"

            # 1) Uninitialized metrics_home -> WARN, strictly RO (never creates m_home)
            h_missing = _invoke(["--view", "health", "--metrics-home", str(m_home), "--json"])
            self.assertTrue(h_missing["ok"])
            self.assertEqual(h_missing["status"], "WARN")
            self.assertEqual(h_missing["summary"], "history.jsonl/METRICS.md absent(s)")
            self.assertTrue(any("history.jsonl" in w and "/gravity-metrics" in w for w in h_missing["warnings"]))
            self.assertFalse(m_home.exists())

            # 2) Valid METRICS.md + history.jsonl -> OK with exact session count
            hist_path = m_home / "data" / "history.jsonl"
            md_path = m_home / "METRICS.md"
            hist_path.parent.mkdir(parents=True)
            md_path.write_text("# Metrics\n", encoding="utf-8")
            hist_path.write_text(
                '\ufeff{"conversation_id":"c1"}\n\n{"id":"c2"}\n',
                encoding="utf-8",
            )
            h_ok = _invoke(["--view", "health", "--metrics-home", str(m_home), "--json"])
            self.assertEqual(h_ok, {"ok": True, "status": "OK", "summary": "2 session(s)", "warnings": []})

            # 3) Corrupt JSONL / non-dict JSON -> WARN "history.jsonl invalide"
            hist_path.write_text('{"id":"c1"}\n[1, 2, 3]\n', encoding="utf-8")
            h_nondict = _invoke(["--view", "health", "--metrics-home", str(m_home), "--json"])
            self.assertTrue(h_nondict["ok"])
            self.assertEqual(h_nondict["status"], "WARN")
            self.assertEqual(h_nondict["summary"], "history.jsonl invalide")
            self.assertTrue(h_nondict["warnings"])

            hist_path.write_text("{corrupt\n", encoding="utf-8")
            h_bad = _invoke(["--view", "health", "--metrics-home", str(m_home), "--json"])
            self.assertTrue(h_bad["ok"])
            self.assertEqual(h_bad["status"], "WARN")
            self.assertEqual(h_bad["summary"], "history.jsonl invalide")
            self.assertTrue(h_bad["warnings"])

            # 4) Symlink refusal on history.jsonl and m_home
            hist_path.unlink()
            real_target = root / "real_history.jsonl"
            real_target.write_text('{"id":"ok"}\n', encoding="utf-8")
            try:
                hist_path.symlink_to(real_target)
            except (OSError, NotImplementedError):
                self.skipTest("Symlinks not supported in this environment")
            h_sym = _invoke(["--view", "health", "--metrics-home", str(m_home), "--json"])
            self.assertTrue(h_sym["ok"])
            self.assertEqual(h_sym["status"], "WARN")
            self.assertTrue(any("symlink" in w.lower() for w in h_sym["warnings"]))

            hist_path.unlink()
            hist_path.write_text('{"id":"ok"}\n', encoding="utf-8")
            sym_home = root / "sym_metrics"
            sym_home.symlink_to(m_home, target_is_directory=True)
            h_sym_home = _invoke(["--view", "health", "--metrics-home", str(sym_home), "--json"])
            self.assertTrue(h_sym_home["ok"])
            self.assertEqual(h_sym_home["status"], "WARN")
            self.assertTrue(any("symlink" in w.lower() for w in h_sym_home["warnings"]))

    def test_live_meta_view_filters_worktrees_signature_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m_home = root / "metrics_home"

            def _expected_sig(home: Path) -> str:
                def _tok(p: Path) -> str:
                    try:
                        st = p.stat()
                        return f"{st.st_mtime_ns}:{st.st_size}"
                    except FileNotFoundError:
                        return "missing"

                parts = [
                    str(home.resolve()),
                    _tok(home / "active_captures.json"),
                    _tok(home / "session_meta.json"),
                    _tok(home / "data" / "history.jsonl"),
                ]
                return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]

            # 1) Uninitialized m_home -> empty maps, compatible signature, zero writes
            empty_res = _invoke(["--view", "live-meta", "--metrics-home", str(m_home), "--json"])
            self.assertTrue(empty_res["ok"])
            self.assertEqual(empty_res["active_captures"], {})
            self.assertEqual(empty_res["session_meta"], {})
            self.assertEqual(empty_res["recorded_by_cid"], {})
            self.assertEqual(empty_res["recent_archived"], [])
            self.assertEqual(empty_res["signature"], _expected_sig(m_home))
            self.assertFalse(m_home.exists())

            # 2) active_captures + session_meta with worktree filtering
            m_home.mkdir(parents=True)
            cap_path = m_home / "active_captures.json"
            meta_path = m_home / "session_meta.json"
            cap_path.write_text(
                json.dumps({"schema_version": 1, "captures": {"cid-1": {"start_step": 2, "label": "cap-1"}}}),
                encoding="utf-8",
            )
            meta_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "sessions": {
                            "cid-1": {"cwd": str(root / "gravity-metrics"), "project": "gravity-metrics"},
                            "cid-wt1": {"cwd": "/home/user/gravity-worktrees/gravity-metrics-w1", "project": "wt1"},
                            "cid-wt2": {"cwd": "/tmp/.worktrees/gravity-workflow-fix", "project": "wt2"},
                        },
                    }
                ),
                encoding="utf-8",
            )
            res = _invoke(["--view", "live-meta", "--metrics-home", str(m_home), "--json"])
            self.assertTrue(res["ok"])
            self.assertEqual(res["active_captures"], {"cid-1": {"start_step": 2, "label": "cap-1"}})
            self.assertEqual(list(res["session_meta"].keys()), ["cid-1"])
            self.assertEqual(res["signature"], _expected_sig(m_home))

            # 3) --since-signature fast-path
            unch = _invoke(
                ["--view", "live-meta", "--metrics-home", str(m_home), "--since-signature", res["signature"], "--json"]
            )
            self.assertEqual(unch, {"ok": True, "changed": False, "unchanged": True, "signature": res["signature"]})

            # 4) Symlink safety on session_meta.json and m_home
            meta_path.unlink()
            real_meta = root / "real_meta.json"
            real_meta.write_text(json.dumps({"schema_version": 1, "sessions": {"cid-s": {"cwd": "/tmp/ws"}}}), encoding="utf-8")
            try:
                meta_path.symlink_to(real_meta)
            except (OSError, NotImplementedError):
                self.skipTest("Symlinks not supported in this environment")
            res_sym = _invoke(["--view", "live-meta", "--metrics-home", str(m_home), "--json"])
            self.assertTrue(res_sym["ok"])
            self.assertEqual(res_sym["active_captures"], {"cid-1": {"start_step": 2, "label": "cap-1"}})
            self.assertEqual(res_sym["session_meta"], {})
            self.assertTrue(any("symlink" in w.lower() for w in res_sym["warnings"]))

            sym_home = root / "sym_live_home"
            sym_home.symlink_to(m_home, target_is_directory=True)
            res_sym_home = _invoke(["--view", "live-meta", "--metrics-home", str(sym_home), "--json"])
            self.assertTrue(res_sym_home["ok"])
            self.assertEqual(res_sym_home["active_captures"], {})
            self.assertEqual(res_sym_home["session_meta"], {})
            self.assertEqual(res_sym_home["recorded_by_cid"], {})
            self.assertEqual(res_sym_home["recent_archived"], [])
            self.assertTrue(any("symlink" in w.lower() for w in res_sym_home["warnings"]))

    def test_live_meta_recorded_index_multi_window_and_history_invalidation(self) -> None:
        from metrics import save_history

        with tempfile.TemporaryDirectory() as tmp:
            m_home = Path(tmp) / "metrics_home"
            hist_path = m_home / "data" / "history.jsonl"

            records = [
                {
                    "conversation_id": "cid-multi-1",
                    "status": "archived",
                    "label": "multi-w1-updated",
                    "detail_slug": "multi-w1-updated",
                    "project": "ProjM",
                    "ended_at": "2026-11-27T08:00:00Z",
                    "archived_at": "2026-11-27T14:00:00Z",
                    "input_tokens": 900,
                    "cache_read_tokens": 100,
                    "output_tokens": 200,
                    "agents": 2,
                    "primary_model": "gemini-3.8-flash-tiered",
                    "current_phase": "Clôture / Enregistrée",
                    "window_mode": "gravity_session",
                    "features_used": ["gravity", "swarm"],
                    "user_inputs": 2,
                    "root_last_step_index": 7,
                },
                {
                    "conversation_id": "cid-multi-1",
                    "status": "archived",
                    "label": "multi-w2-earlier-archive",
                    "detail_slug": "multi-w2-earlier-archive",
                    "project": "ProjM",
                    "ended_at": "2026-11-27T11:00:00Z",
                    "archived_at": "2026-11-27T11:05:00Z",
                    "total_tokens": 5000,
                    "useful_tokens": 2500,
                    "agents": 3,
                    "primary_model": "gemini-3.8-flash-tiered",
                    "current_phase": "Clôture / Enregistrée",
                    "window_mode": "gravity_session",
                    "features_used": ["gravity", "swarm"],
                    "user_inputs": 2,
                    "root_last_step_index": 7,
                },
                {
                    "conversation_id": "cid-active-only",
                    "status": "active",
                    "label": "active-rec",
                    "project": "ProjM",
                    "ended_at": "2026-11-27T16:00:00Z",
                    "total_tokens": 300,
                },
            ]
            for i in range(34):
                records.append({
                    "conversation_id": f"cid-arch-{i:02d}",
                    "status": "archived",
                    "label": f"arch-{i:02d}",
                    "detail_slug": f"arch-{i:02d}",
                    "project": "ProjM",
                    "ended_at": f"2026-11-26T{i % 24:02d}:{i:02d}:00Z",
                    "archived_at": f"2026-11-26T{i % 24:02d}:{i:02d}:30Z",
                    "total_tokens": 100 + i,
                    "useful_tokens": 50 + i,
                    "agents": 1,
                    "primary_model": "gemini-3.8-flash-tiered",
                    "current_phase": "validation",
                })
            save_history(hist_path, records)

            res = _invoke(["--view", "live-meta", "--metrics-home", str(m_home), "--json"])
            self.assertTrue(res["ok"])
            rec_by_cid = res["recorded_by_cid"]
            self.assertIn("cid-multi-1", rec_by_cid)
            self.assertEqual(rec_by_cid["cid-multi-1"]["label"], "multi-w1-updated")
            self.assertEqual(rec_by_cid["cid-multi-1"]["archived_at"], "2026-11-27T14:00:00Z")
            self.assertEqual(rec_by_cid["cid-multi-1"]["total_tokens"], 1200)
            self.assertEqual(rec_by_cid["cid-multi-1"]["useful_tokens"], 1100)
            for k in (
                "label", "project", "status", "detail_slug", "ended_at", "archived_at",
                "total_tokens", "useful_tokens", "agents", "primary_model", "current_phase",
                "window_mode", "features_used", "user_inputs", "root_last_step_index",
            ):
                self.assertIn(k, rec_by_cid["cid-multi-1"])
            self.assertEqual(rec_by_cid["cid-multi-1"]["window_mode"], "gravity_session")
            self.assertEqual(rec_by_cid["cid-multi-1"]["features_used"], ["gravity", "swarm"])
            self.assertEqual(rec_by_cid["cid-multi-1"]["user_inputs"], 2)
            self.assertEqual(rec_by_cid["cid-multi-1"]["root_last_step_index"], 7)

            # Legacy/mock records without the extended fields preserve None/empty without false 0
            self.assertEqual(rec_by_cid["cid-arch-00"]["window_mode"], "")
            self.assertIsNone(rec_by_cid["cid-arch-00"]["features_used"])
            self.assertIsNone(rec_by_cid["cid-arch-00"]["user_inputs"])
            self.assertIsNone(rec_by_cid["cid-arch-00"]["root_last_step_index"])

            recent = res["recent_archived"]
            self.assertEqual(len(recent), 30)
            self.assertEqual(recent[0]["conversation_id"], "cid-multi-1")
            self.assertEqual(recent[0]["window_mode"], "gravity_session")
            self.assertEqual(recent[0]["features_used"], ["gravity", "swarm"])
            self.assertEqual(recent[0]["user_inputs"], 2)
            self.assertEqual(recent[0]["root_last_step_index"], 7)
            self.assertTrue(all(item["conversation_id"] != "cid-active-only" for item in recent))

            # Explicit zero values (user_inputs=0, root_last_step_index=0) are preserved
            records.append({
                "conversation_id": "cid-zero-inputs",
                "status": "archived",
                "label": "zero-ui-run",
                "ended_at": "2026-11-27T16:30:00Z",
                "archived_at": "2026-11-27T16:31:00Z",
                "window_mode": "full_conversation",
                "features_used": ["single"],
                "user_inputs": 0,
                "root_last_step_index": 0,
            })
            save_history(hist_path, records)
            res_zero = _invoke(["--view", "live-meta", "--metrics-home", str(m_home), "--json"])
            zero_entry = res_zero["recorded_by_cid"]["cid-zero-inputs"]
            self.assertEqual(zero_entry["window_mode"], "full_conversation")
            self.assertEqual(zero_entry["features_used"], ["single"])
            self.assertEqual(zero_entry["user_inputs"], 0)
            self.assertEqual(zero_entry["root_last_step_index"], 0)

            # Modifying history.jsonl invalidates live-meta signature
            sig_before = res["signature"]
            records.append({
                "conversation_id": "cid-newest",
                "status": "archived",
                "label": "newest-run",
                "ended_at": "2026-11-27T17:00:00Z",
                "archived_at": "2026-11-27T17:01:00Z",
                "total_tokens": 42,
            })
            save_history(hist_path, records)
            res_after = _invoke(
                ["--view", "live-meta", "--metrics-home", str(m_home), "--since-signature", sig_before, "--json"]
            )
            self.assertTrue(res_after["changed"])
            self.assertNotEqual(res_after["signature"], sig_before)
            self.assertEqual(res_after["recent_archived"][0]["conversation_id"], "cid-newest")

    def test_recent_first_resolution_update_meta_slug_and_sealed_update(self) -> None:
        from metrics import resolve_session_index, save_history

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m_home = root / "metrics"
            brain = root / "brain"
            hist_path = m_home / "data" / "history.jsonl"

            # Collision test: older vs newer record with identical label/slug
            save_history(hist_path, [
                {"conversation_id": "aaaa0000-1111-2222-3333-000000000001", "label": "dup-run", "detail_slug": "dup-run", "cost_usd": 1.0, "status": "archived"},
                {"conversation_id": "aaaa0000-1111-2222-3333-000000000002", "label": "dup-run", "detail_slug": "dup-run", "cost_usd": 5.0, "status": "archived"},
            ])
            self.assertEqual(resolve_session_index(load_history(hist_path), "dup-run"), 1)
            det_dup = _invoke(["--view", "session-detail", "--metrics-home", str(m_home), "--target", "dup-run", "--json"])
            self.assertTrue(det_dup["found"])
            self.assertEqual(det_dup["record"]["cost_usd"], 5.0)
            self.assertEqual(det_dup["source"], "history_fallback")
            self.assertTrue(det_dup["summary_only"])

            # Multi-window update-meta slug & run_action("update") targeting specific window
            m_home2 = root / "metrics2"
            hist2 = m_home2 / "data" / "history.jsonl"
            cid = "bbbb1111-2222-3333-4444-000000000010"
            tpath = _write_transcript(
                brain / cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-27T09:00:00Z", "content": "/gravity win1"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T09:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": []},
                ],
            )
            archive_conversation(
                cid, store_dir=m_home2, history_path=hist2, brain_dir=brain, catalog_path=CATALOG_PATH,
                label="Win Alpha 1", project="ProjW", from_step=0, gravity_window=True,
            )
            _write_transcript(
                brain / cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-27T09:00:00Z", "content": "/gravity win1"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T09:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": []},
                    {"step_index": 10, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-27T10:00:00Z", "content": "/gravity win2"},
                    {"step_index": 11, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T10:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 2_000, "cache_read_tokens": 0, "output_tokens": 200, "tool_calls": []},
                ],
            )
            archive_conversation(
                cid, store_dir=m_home2, history_path=hist2, brain_dir=brain, catalog_path=CATALOG_PATH,
                label="Win Alpha 2", project="ProjW", from_step=10, gravity_window=True,
            )

            # session-detail by cid returns latest window (Win Alpha 2)
            det_cid = _invoke(["--view", "session-detail", "--metrics-home", str(m_home2), "--target", cid, "--json"])
            self.assertEqual(det_cid["label"], "Win Alpha 2")
            self.assertEqual(det_cid["source"], "report_json")
            self.assertFalse(det_cid["summary_only"])

            # update-meta renames Win Alpha 1 and returns new detail_slug
            upd_meta = _invoke(
                ["--action", "update-meta", "--json"],
                stdin_obj={"params": {"target": "win-alpha-1", "label": "Win Alpha One"}, "context": {"metrics_home": str(m_home2)}},
            )
            self.assertTrue(upd_meta["ok"])
            self.assertEqual(upd_meta["detail_slug"], "win-alpha-one")
            self.assertEqual(upd_meta["record"]["detail_slug"], "win-alpha-one")
            det_new = _invoke(["--view", "session-detail", "--metrics-home", str(m_home2), "--target", "win-alpha-one", "--json"])
            self.assertTrue(det_new["found"])
            self.assertEqual(det_new["label"], "Win Alpha One")
            self.assertEqual(det_new["source"], "report_json")

            # run_action("update") targeting window 1 via slug updates window 1 without clobbering window 2
            upd_w1 = _invoke(
                ["--action", "update", "--json"],
                stdin_obj={
                    "params": {"target": "win-alpha-one", "conversation_id": cid, "note": "re-sealed w1"},
                    "context": {"metrics_home": str(m_home2), "brain_dir": str(brain)},
                },
            )
            self.assertTrue(upd_w1["ok"])
            self.assertEqual(upd_w1["detail_slug"], "win-alpha-one")
            self.assertEqual(upd_w1["record"]["window_start_step"], 0)
            self.assertEqual(upd_w1["record"]["label"], "Win Alpha One")
            self.assertEqual(upd_w1["record"]["note"], "re-sealed w1")

            # Mutate window 2 and run_action("update") targeting window 2 via label
            _write_transcript(
                brain / cid,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-27T09:00:00Z", "content": "/gravity win1"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T09:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": []},
                    {"step_index": 10, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-27T10:00:00Z", "content": "/gravity win2"},
                    {"step_index": 11, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T10:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 4_000, "cache_read_tokens": 0, "output_tokens": 400, "tool_calls": []},
                ],
            )
            upd_w2 = _invoke(
                ["--action", "update", "--json"],
                stdin_obj={
                    "params": {"target": cid, "label": "Win Alpha 2"},
                    "context": {"metrics_home": str(m_home2), "brain_dir": str(brain)},
                },
            )
            self.assertTrue(upd_w2["ok"])
            self.assertEqual(upd_w2["record"]["window_start_step"], 10)
            self.assertEqual(upd_w2["record"]["input_tokens"], 4_000)
            self.assertEqual(len(load_history(hist2)), 2)

            # Missing report JSON falls back cleanly with summary_only=True
            (m_home2 / "reports" / "win-alpha-one.json").unlink()
            det_fb = _invoke(["--view", "session-detail", "--metrics-home", str(m_home2), "--target", "win-alpha-one", "--json"])
            self.assertTrue(det_fb["found"])
            self.assertEqual(det_fb["source"], "history_fallback")
            self.assertTrue(det_fb["summary_only"])
            self.assertTrue(tpath.is_file())

    def test_metrics_filters_pending_ignored_and_transcript_signature_freshness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m_home = root / "metrics"
            brain = root / "brain"

            cid_pa = "cccc1111-2222-3333-4444-000000000001"
            cid_pb = "cccc2222-2222-3333-4444-000000000002"
            cid_ia = "cccc3333-2222-3333-4444-000000000003"
            cid_ib = "cccc4444-2222-3333-4444-000000000004"
            for cid, cmd in (
                (cid_pa, "/gravity alpha-pend"),
                (cid_pb, "/gravity beta-pend"),
                (cid_ia, "/gravity alpha-ign"),
                (cid_ib, "/gravity beta-ign"),
            ):
                _write_transcript(
                    brain / cid,
                    [
                        {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-27T12:00:00Z", "content": cmd},
                        {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T12:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "edit_file"}]},
                    ],
                )
            record_session_meta(cid_pa, cwd=str(root / "ProjA"), project="ProjA", store_dir=m_home)
            record_session_meta(cid_ia, cwd=str(root / "ProjA"), project="ProjA", store_dir=m_home)
            record_session_meta(cid_pb, cwd=str(root / "ProjB"), project="ProjB", store_dir=m_home)
            record_session_meta(cid_ib, cwd=str(root / "ProjB"), project="ProjB", store_dir=m_home)
            ignore_session(cid_ia, reason="noise-alpha", store_dir=m_home)
            ignore_session(cid_ib, reason="noise-beta", store_dir=m_home)

            ctx = {"metrics_home": str(m_home), "brain_dir": str(brain)}
            view_a = _invoke(["--view", "metrics", "--json"], stdin_obj={"params": {"project": "ProjA"}, "context": ctx})
            self.assertEqual([p["conversation_id"] for p in view_a["pending_sessions"]], [cid_pa])
            self.assertEqual([i["conversation_id"] for i in view_a["ignored_sessions"]], [cid_ia])

            view_q = _invoke(["--view", "metrics", "--json"], stdin_obj={"params": {"q": "noise-beta"}, "context": ctx})
            self.assertEqual(view_q["pending_sessions"], [])
            self.assertEqual([i["conversation_id"] for i in view_q["ignored_sessions"]], [cid_ib])

            # Mutating transcript.jsonl in existing brain/<cid> invalidates metrics signature
            view_all = _invoke(["--view", "metrics", "--json"], stdin_obj={"params": {}, "context": ctx})
            sig_before = view_all["signature"]
            _write_transcript(
                brain / cid_pa,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-11-27T12:00:00Z", "content": "/gravity alpha-pend"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T12:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "edit_file"}]},
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-11-27T12:01:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 2_000, "cache_read_tokens": 0, "output_tokens": 200, "tool_calls": [{"name": "edit_file"}]},
                ],
            )
            view_mut = _invoke(
                ["--view", "metrics", "--since-signature", sig_before, "--json"],
                stdin_obj={"params": {}, "context": ctx},
            )
            self.assertTrue(view_mut["changed"])
            self.assertNotEqual(view_mut["signature"], sig_before)
            pa_item = next(p for p in view_mut["pending_sessions"] if p["conversation_id"] == cid_pa)
            self.assertEqual(pa_item["llm_calls"], 2)

    def test_by_workspace_project_tokens_context_kpis_gravity_home_code_id_and_detail_truncation(self) -> None:
        from metrics import save_history

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_home = root / "g_home"
            m_home = g_home / "metrics"
            hist_path = m_home / "data" / "history.jsonl"
            ws = root / "AtelierProj"
            (ws / "audits" / "agents").mkdir(parents=True)
            (ws / "audits" / "code").mkdir(parents=True)
            (ws / "audits" / "agents" / "2026-11-30-ok.md").write_text("# Ok\n\nVerdict : PASS\n", encoding="utf-8")
            (ws / "audits" / "code" / "secret.md").write_text("# Secret\n", encoding="utf-8")

            records = [
                {
                    "conversation_id": "dddd0001-1111-2222-3333-000000000001",
                    "status": "archived",
                    "label": "multi-ws-run",
                    "detail_slug": "multi-ws-run",
                    "project": "AtelierProj",
                    "input_tokens": 6_000,
                    "cache_read_tokens": 2_000,
                    "output_tokens": 2_000,
                    "total_tokens": 10_000,
                    "useful_tokens": 8_000,
                    "max_context_tokens": 150_000,
                    "cost_usd": 1.0,
                    "cost_2027_usd": 0.8,
                    "llm_calls": 10,
                    "agents": 4,
                    "workspace_share_pct": {"AtelierProj": 60.0, "CodeRepo": 40.0},
                    "workspace_kinds": {"AtelierProj": "atelier", "CodeRepo": "code"},
                },
                {
                    "conversation_id": "dddd0002-1111-2222-3333-000000000002",
                    "status": "archived",
                    "label": "legacy-crit-run",
                    "detail_slug": "legacy-crit-run",
                    "project": "Legacy-Studio",
                    "input_tokens": 3_000,
                    "cache_read_tokens": 1_000,
                    "output_tokens": 1_000,
                    "max_context_tokens": 250_000,
                    "cost_usd": 0.5,
                    "llm_calls": 5,
                    "agents": 2,
                    "wall_clock_s": 300.0,
                },
                {
                    "conversation_id": "dddd0003-1111-2222-3333-000000000003",
                    "status": "archived",
                    "label": "active-new-run",
                    "detail_slug": "active-new-run",
                    "project": "Legacy-Studio",
                    "input_tokens": 1_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 200,
                    "max_context_tokens": 50_000,
                    "cost_usd": 0.2,
                    "llm_calls": 2,
                    "agents": 1,
                    "wall_clock_s": 600.0,
                    "active_s": 120.0,
                },
            ]
            save_history(hist_path, records)

            # Create oversized report JSON (10 agents < 20, still > MAX_PAYLOAD_BYTES)
            rpt_dir = m_home / "reports"
            rpt_dir.mkdir(parents=True, exist_ok=True)
            big_blob = "X" * 60_000
            (rpt_dir / "multi-ws-run.json").write_text(
                json.dumps({
                    "label": "multi-ws-run",
                    "agents": [{"role": f"ag-{i}", "summary": big_blob} for i in range(10)],
                }),
                encoding="utf-8",
            )

            # Honoring ctx.gravity_home when GRAVITY_HOME and GRAVITY_METRICS_HOME are unset
            env_clean = {"GRAVITY_HOME": "", "GRAVITY_METRICS_HOME": ""}
            view = _invoke(
                ["--view", "metrics", "--json"],
                stdin_obj={"params": {}, "context": {"gravity_home": str(g_home), "audits_dirs": [str(ws / "audits")]}},
                env_extra=env_clean,
            )
            self.assertEqual(view["total_records"], 3)
            kpis = view["kpis"]
            self.assertEqual(kpis["max_context_tokens"], 250_000)
            self.assertEqual(kpis["context_alerts_count"], 2)
            self.assertEqual(kpis["context_critical_count"], 1)

            by_proj = {p["project"]: p for p in view["by_project"]}
            self.assertEqual(by_proj["AtelierProj"]["total_tokens"], 10_000)
            self.assertEqual(by_proj["AtelierProj"]["useful_tokens"], 8_000)
            self.assertEqual(by_proj["AtelierProj"]["workspace_kind"], "atelier")
            self.assertEqual(by_proj["AtelierProj"]["active_s"], 0.0)
            self.assertEqual(by_proj["Legacy-Studio"]["total_tokens"], 6_200)
            self.assertEqual(by_proj["Legacy-Studio"]["useful_tokens"], 5_200)
            self.assertEqual(by_proj["Legacy-Studio"]["workspace_kind"], "atelier")
            self.assertEqual(by_proj["Legacy-Studio"]["wall_clock_s"], 900.0)
            self.assertEqual(by_proj["Legacy-Studio"]["active_s"], 420.0)

            by_ws = {w["workspace"]: w for w in view["by_workspace"]}
            self.assertEqual(set(by_ws), {"AtelierProj", "CodeRepo", "Legacy-Studio"})
            self.assertEqual(by_ws["AtelierProj"]["kind"], "atelier")
            self.assertEqual(by_ws["AtelierProj"]["useful_tokens"], 4_800)
            self.assertEqual(by_ws["CodeRepo"]["kind"], "code")
            self.assertEqual(by_ws["CodeRepo"]["useful_tokens"], 3_200)
            self.assertEqual(by_ws["Legacy-Studio"]["useful_tokens"], 5_200)

            # Reject <root_id>:code/ and <root_id>:audits/code/ in audit-detail
            root_id = view["audits"][0]["root_id"]
            for bad_id in (f"{root_id}:code/secret.md", f"{root_id}:audits/code/secret.md"):
                res_bad = _invoke(
                    ["--view", "audit-detail", "--json"],
                    stdin_obj={"params": {"audit_id": bad_id}, "context": {"gravity_home": str(g_home), "audits_dirs": [str(ws / "audits")]}},
                    env_extra=env_clean,
                )
                self.assertFalse(res_bad["found"])
                self.assertIn("forbidden", res_bad["error"].lower())

            # session-detail truncation re-loop sets truncated=True and enforces MAX_PAYLOAD_BYTES
            det = _invoke(
                ["--view", "session-detail", "--json"],
                stdin_obj={"params": {"target": "multi-ws-run"}, "context": {"gravity_home": str(g_home)}},
                env_extra=env_clean,
            )
            self.assertTrue(det["found"])
            self.assertTrue(det["truncated"])
            self.assertLess(len(json.dumps(det, ensure_ascii=False).encode("utf-8")), 450_000)

    def test_purge_action_fail_closed_scopes_live_meta_propagation_and_non_resurrection(self) -> None:
        from metrics.lifecycle import load_purge_state

        mod_cfg = json.loads((PLUGIN_ROOT / "config" / "module.json").read_text(encoding="utf-8"))
        self.assertIn("purge", mod_cfg["dashboard"]["actions"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_home = root / "g_home"
            m_home = g_home / "metrics"
            brain = root / "brain"
            ctx = {"metrics_home": str(m_home), "brain_dir": str(brain)}
            env_extra = {"GRAVITY_HOME": str(g_home), "GRAVITY_METRICS_HOME": str(m_home)}

            cid_hist = "eeee0001-1111-2222-3333-000000000001"
            cid_pend_done = "eeee0002-1111-2222-3333-000000000002"
            cid_pend_run = "eeee0003-1111-2222-3333-000000000003"
            cid_ign = "eeee0004-1111-2222-3333-000000000004"

            for cid, status in ((cid_hist, "DONE"), (cid_pend_done, "DONE"), (cid_pend_run, "RUNNING"), (cid_ign, "DONE")):
                _write_transcript(
                    brain / cid,
                    [
                        {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-01T10:00:00Z", "content": f"/gravity {cid[:8]}"},
                        {"step_index": 1, "type": "PLANNER_RESPONSE", "status": status, "created_at": "2026-12-01T10:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 1_000, "cache_read_tokens": 0, "output_tokens": 100, "tool_calls": [{"name": "edit_file"}]},
                    ],
                )

            archive_conversation(cid_hist, store_dir=m_home, history_path=m_home / "data" / "history.jsonl", brain_dir=brain, catalog_path=CATALOG_PATH, label="hist-purge", project="ProjP")
            start_active_capture(cid_pend_done, start_step=0, label="done-cap", project="ProjP", store_dir=m_home)
            start_active_capture(cid_pend_run, start_step=0, label="run-cap", project="ProjP", store_dir=m_home)
            ignore_session(cid_ign, reason="noise", store_dir=m_home)

            # Fail-closed: missing --confirm, non-bool confirm, missing/invalid scope
            for bad_args, bad_stdin in (
                (["--action", "purge", "--scope", "all", "--json"], {"params": {}, "context": ctx}),
                (["--action", "purge", "--json"], {"params": {"scope": "all", "confirm": "true"}, "context": ctx}),
                (["--action", "purge", "--confirm", "--json"], {"params": {}, "context": ctx}),
                (["--action", "purge", "--scope", "invalid", "--confirm", "--json"], {"params": {}, "context": ctx}),
            ):
                bad_res = _invoke(bad_args, stdin_obj=bad_stdin, env_extra=env_extra)
                self.assertFalse(bad_res["ok"])
            self.assertEqual(len(load_history(m_home / "data" / "history.jsonl")), 1)
            self.assertFalse((m_home / "purge_state.json").exists())

            # Before purge_state.json exists, live-meta exposes empty watermark fields
            lm_before = _invoke(["--view", "live-meta", "--metrics-home", str(m_home), "--json"], env_extra=env_extra)
            self.assertIsNone(lm_before["cleared_before"])
            self.assertIsNone(lm_before["cleared_before_epoch"])
            self.assertEqual(lm_before["suppressed_cids"], {})

            # Non-resurrection after remove while brain/<cid_hist> still exists
            rm_res = _invoke(["--action", "remove", "--json"], stdin_obj={"params": {"target": "hist-purge"}, "context": ctx}, env_extra=env_extra)
            self.assertTrue(rm_res["ok"])
            self.assertTrue((brain / cid_hist).is_dir())
            m_after_rm = _invoke(["--view", "metrics", "--json"], stdin_obj={"params": {}, "context": ctx}, env_extra=env_extra)
            self.assertNotIn(cid_hist, {p["conversation_id"] for p in m_after_rm["pending_sessions"]})
            self.assertIn(cid_hist, m_after_rm["purge_state"]["suppressed_cids"])

            # live-meta signature invalidates immediately once purge_state.json exists
            lm_after_rm = _invoke(["--view", "live-meta", "--metrics-home", str(m_home), "--since-signature", lm_before["signature"], "--json"], env_extra=env_extra)
            self.assertTrue(lm_after_rm["changed"])
            self.assertNotEqual(lm_after_rm["signature"], lm_before["signature"])
            self.assertIn(cid_hist, lm_after_rm["suppressed_cids"])

            # Scope pending: prunes DONE capture, keeps RUNNING capture, sets cleared_before_epoch
            p_pend = _invoke(["--action", "purge", "--scope", "pending", "--confirm", "--json"], stdin_obj={"params": {}, "context": ctx}, env_extra=env_extra)
            self.assertTrue(p_pend["ok"])
            self.assertEqual(p_pend["scope"], "pending")
            self.assertIsNotNone(p_pend["cleared_before_epoch"])
            self.assertEqual(set(load_active_captures(m_home)), {cid_pend_run})

            lm_after_pend = _invoke(["--view", "live-meta", "--metrics-home", str(m_home), "--since-signature", lm_after_rm["signature"], "--json"], env_extra=env_extra)
            self.assertTrue(lm_after_pend["changed"])
            self.assertEqual(lm_after_pend["cleared_before_epoch"], p_pend["cleared_before_epoch"])
            self.assertEqual(lm_after_pend["cleared_before"], p_pend["cleared_before"])

            # Scope ignored & history & all
            p_ign = _invoke(["--action", "purge", "--scope", "ignored", "--confirm", "--json"], stdin_obj={"params": {}, "context": ctx}, env_extra=env_extra)
            self.assertTrue(p_ign["ok"])
            self.assertEqual(load_ignored_sessions(m_home), {})
            self.assertIn(cid_ign, load_purge_state(m_home)["suppressed_cids"])

            archive_conversation(cid_hist, store_dir=m_home, history_path=m_home / "data" / "history.jsonl", brain_dir=brain, catalog_path=CATALOG_PATH, label="hist-re", project="ProjP")
            p_hist = _invoke(["--action", "purge", "--scope", "history", "--confirm", "--json"], stdin_obj={"params": {}, "context": ctx}, env_extra=env_extra)
            self.assertTrue(p_hist["ok"])
            self.assertEqual(load_history(m_home / "data" / "history.jsonl"), [])
            self.assertIn(cid_hist, load_purge_state(m_home)["suppressed_cids"])

            p_all = _invoke(["--action", "purge", "--json"], stdin_obj={"params": {"scope": "all", "confirm": True}, "context": ctx}, env_extra=env_extra)
            self.assertTrue(p_all["ok"])
            self.assertEqual(p_all["scope"], "all")
            self.assertEqual(p_all["suppressed_count"], 0)
            self.assertEqual(load_active_captures(m_home), {})
            self.assertEqual(load_session_meta(m_home), {})

            # Symlink safety for purge_state.json in live-meta
            purge_file = m_home / "purge_state.json"
            purge_file.unlink()
            outside = root / "outside_purge.json"
            outside.write_text(json.dumps({"schema_version": 1, "cleared_before_epoch": 9999999999.0, "suppressed_cids": {"evil": 1.0}}), encoding="utf-8")
            try:
                purge_file.symlink_to(outside)
            except (OSError, NotImplementedError):
                return
            lm_sym = _invoke(["--view", "live-meta", "--metrics-home", str(m_home), "--json"], env_extra=env_extra)
            self.assertIsNone(lm_sym["cleared_before_epoch"])
            self.assertEqual(lm_sym["suppressed_cids"], {})
            self.assertTrue(any("symlink" in w.lower() for w in lm_sym["warnings"]))

    def test_cli_purge_subcommand_and_unsuppress_lifecycle(self) -> None:
        from metrics.lifecycle import load_purge_state

        cli_script = PLUGIN_ROOT / "scripts" / "cli.py"

        def _run_cli(args: list, *, env_extra: dict) -> subprocess.CompletedProcess:
            env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **env_extra}
            return subprocess.run(
                [sys.executable, "-B", str(cli_script), *args],
                text=True, encoding="utf-8", capture_output=True, env=env, timeout=15, check=False,
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_home = root / "g_home"
            m_home = g_home / "metrics"
            brain = root / "brain"
            env_extra = {"GRAVITY_HOME": str(g_home), "GRAVITY_METRICS_HOME": str(m_home)}
            cid_h = "ffff0001-1111-2222-3333-000000000001"
            cid_i = "ffff0002-1111-2222-3333-000000000002"
            for cid in (cid_h, cid_i):
                _write_transcript(
                    brain / cid,
                    [
                        {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-01T11:00:00Z", "content": "/gravity cli"},
                        {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-01T11:00:10Z", "model": "gemini-3.8-flash-tiered", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 50, "tool_calls": [{"name": "edit_file"}]},
                    ],
                )
            archive_conversation(cid_h, store_dir=m_home, history_path=m_home / "data" / "history.jsonl", brain_dir=brain, catalog_path=CATALOG_PATH, label="cli-h", project="ProjC")
            ignore_session(cid_i, reason="cli-ign", store_dir=m_home)

            # Fail-closed without --confirm / --yes or with invalid --scope
            no_conf = _run_cli(["purge", "--scope", "all", "--store", str(m_home), "--brain-dir", str(brain), "--json"], env_extra=env_extra)
            self.assertNotEqual(no_conf.returncode, 0)
            self.assertFalse(json.loads(no_conf.stdout)["ok"])
            self.assertFalse((m_home / "purge_state.json").exists())

            bad_scope = _run_cli(["purge", "--scope", "bogus", "--confirm", "--store", str(m_home)], env_extra=env_extra)
            self.assertNotEqual(bad_scope.returncode, 0)

            # CLI purge --scope ignored --confirm --json, then unignore lifts suppression
            p_ign = _run_cli(["purge", "--scope", "ignored", "--confirm", "--store", str(m_home), "--brain-dir", str(brain), "--json"], env_extra=env_extra)
            self.assertEqual(p_ign.returncode, 0, p_ign.stderr)
            ign_out = json.loads(p_ign.stdout)
            self.assertTrue(ign_out["ok"])
            self.assertEqual(ign_out["scope"], "ignored")
            self.assertIn(cid_i, load_purge_state(m_home)["suppressed_cids"])

            unign = _run_cli(["unignore", cid_i[:8], "--store", str(m_home), "--brain-dir", str(brain), "--json"], env_extra=env_extra)
            self.assertEqual(unign.returncode, 0, unign.stderr)
            self.assertNotIn(cid_i, load_purge_state(m_home)["suppressed_cids"])

            # CLI purge --scope history --yes --json, then start lifts suppression
            p_hist = _run_cli(["purge", "--scope", "history", "--yes", "--store", str(m_home), "--brain-dir", str(brain), "--json"], env_extra=env_extra)
            self.assertEqual(p_hist.returncode, 0, p_hist.stderr)
            self.assertIn(cid_h, load_purge_state(m_home)["suppressed_cids"])

            st_res = _run_cli(["start", cid_h[:8], "--step", "0", "--store", str(m_home), "--brain-dir", str(brain), "--json"], env_extra=env_extra)
            self.assertEqual(st_res.returncode, 0, st_res.stderr)
            self.assertNotIn(cid_h, load_purge_state(m_home)["suppressed_cids"])

            # CLI purge default scope=all with --confirm --json
            p_all = _run_cli(["purge", "--confirm", "--store", str(m_home), "--brain-dir", str(brain), "--json"], env_extra=env_extra)
            self.assertEqual(p_all.returncode, 0, p_all.stderr)
            all_out = json.loads(p_all.stdout)
            self.assertTrue(all_out["ok"])
            self.assertEqual(all_out["scope"], "all")
            self.assertIsNotNone(all_out["cleared_before_epoch"])

    def test_workspace_and_repo_filters_catalog_audits_kpis_and_signature(self) -> None:
        from metrics import save_history

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_home = root / "g_home"
            m_home = g_home / "metrics"
            brain = root / "brain"
            ws_atelier = root / "gravity-workshop"
            ws_alone = root / "StandaloneRepo"
            (ws_atelier / "audits" / "agents").mkdir(parents=True)
            (ws_alone / "audits" / "agents").mkdir(parents=True)

            cid_m = "eeee1001-1111-2222-3333-000000000001"
            cid_w = "eeee1002-1111-2222-3333-000000000002"
            cid_s = "eeee1003-1111-2222-3333-000000000003"
            cid_act_alone = "eeee1004-1111-2222-3333-000000000004"
            cid_act_ws = "eeee1005-1111-2222-3333-000000000005"

            records = [
                {
                    "conversation_id": cid_m,
                    "status": "archived",
                    "label": "ws-metrics-run",
                    "detail_slug": "ws-metrics-run",
                    "project": "gravity-workshop",
                    "touched": ["gravity-metrics"],
                    "workspace_share_pct": {"gravity-workshop": 40.0, "gravity-metrics": 60.0},
                    "workspace_kinds": {"gravity-workshop": "atelier", "gravity-metrics": "code"},
                    "primary_model": "gemini-4-neon",
                    "input_tokens": 2_000,
                    "cache_read_tokens": 500,
                    "output_tokens": 500,
                    "total_tokens": 3_000,
                    "useful_tokens": 2_500,
                    "cost_usd": 0.6,
                    "llm_calls": 4,
                    "agents": 2,
                    "ended_at": "2026-12-04T08:00:00Z",
                    "efficiency": {"productive_new_tokens": 1_800, "meta_new_tokens": 200, "text_only_new_tokens": 0, "mutation_count": 3},
                },
                {
                    "conversation_id": cid_w,
                    "status": "archived",
                    "label": "ws-workflow-run",
                    "detail_slug": "ws-workflow-run",
                    "project": "gravity-workshop",
                    "touched": ["gravity-workflow"],
                    "workspace_share_pct": {"gravity-workshop": 50.0, "gravity-workflow": 50.0},
                    "workspace_kinds": {"gravity-workshop": "atelier", "gravity-workflow": "code"},
                    "primary_model": "gemini-3.8-flash-tiered",
                    "input_tokens": 4_000,
                    "cache_read_tokens": 1_000,
                    "output_tokens": 1_000,
                    "total_tokens": 6_000,
                    "useful_tokens": 5_000,
                    "cost_usd": 0.4,
                    "llm_calls": 6,
                    "agents": 3,
                    "ended_at": "2026-12-04T08:30:00Z",
                    "efficiency": {"productive_new_tokens": 3_500, "meta_new_tokens": 500, "text_only_new_tokens": 0, "mutation_count": 5},
                },
                {
                    "conversation_id": cid_s,
                    "status": "archived",
                    "label": "standalone-run",
                    "detail_slug": "standalone-run",
                    "project": "StandaloneRepo",
                    "primary_model": "gemini-3.8-flash-tiered",
                    "input_tokens": 1_000,
                    "cache_read_tokens": 0,
                    "output_tokens": 200,
                    "total_tokens": 1_200,
                    "useful_tokens": 1_200,
                    "cost_usd": 0.1,
                    "llm_calls": 2,
                    "agents": 1,
                    "ended_at": "2026-12-03T10:00:00Z",
                },
            ]
            save_history(m_home / "data" / "history.jsonl", records)
            record_session_meta(cid_m, cwd=str(ws_atelier), project="gravity-workshop", store_dir=m_home)
            record_session_meta(cid_w, cwd=str(ws_atelier), project="gravity-workshop", store_dir=m_home)
            record_session_meta(cid_s, cwd=str(ws_alone), project="StandaloneRepo", store_dir=m_home)

            _write_transcript(brain / cid_act_ws, [{"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-04T09:00:00Z", "content": "/gravity active ws"}])
            _write_transcript(brain / cid_act_alone, [{"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-04T08:50:00Z", "content": "/gravity active alone"}])
            record_session_meta(cid_act_ws, cwd=str(ws_atelier), project="gravity-workshop", store_dir=m_home)
            record_session_meta(cid_act_alone, cwd=str(ws_alone), project="StandaloneRepo", store_dir=m_home)
            start_active_capture(cid_act_alone, start_step=0, label="active-standalone", project="StandaloneRepo", store_dir=m_home)
            start_active_capture(cid_act_ws, start_step=0, label="active-ws-metrics", project="gravity-metrics", store_dir=m_home)

            (ws_atelier / "audits" / "agents" / "2026-12-04-audit-metrics.md").write_text(f"# Audit Metrics\n\nVerdict : PASS\n\nSession `{cid_m}`.\n", encoding="utf-8")
            (ws_atelier / "audits" / "agents" / "2026-12-03-audit-workflow.md").write_text(f"# Audit Workflow\n\nVerdict : PASS\n\nSession `{cid_w}`.\n", encoding="utf-8")
            (ws_alone / "audits" / "agents" / "2026-12-02-audit-standalone.md").write_text(f"# Audit Standalone\n\nVerdict : PASS\n\nSession `{cid_s}`.\n", encoding="utf-8")

            ctx = {"metrics_home": str(m_home), "brain_dir": str(brain), "audits_dirs": [str(ws_atelier / "audits"), str(ws_alone / "audits")]}
            env_clean = {"GRAVITY_HOME": str(g_home), "GRAVITY_METRICS_HOME": str(m_home)}

            # 1) Unfiltered view exposes sorted workspaces, default_workspace, repos_by_workspace
            v_all = _invoke(["--view", "metrics", "--json"], stdin_obj={"params": {}, "context": ctx}, env_extra=env_clean)
            self.assertEqual(v_all["workspaces"], ["gravity-workshop", "StandaloneRepo"])
            self.assertEqual(v_all["default_workspace"], "gravity-workshop")
            self.assertEqual(v_all["repos_by_workspace"]["gravity-workshop"], ["gravity-metrics", "gravity-workflow", "gravity-workshop"])
            self.assertEqual(v_all["repos_by_workspace"]["StandaloneRepo"], ["StandaloneRepo"])
            self.assertEqual(v_all["total_matching"], 3)

            # 2) Workspace filter (repo="" vs repo="all" are equivalent on results)
            v_ws = _invoke(["--view", "metrics", "--json"], stdin_obj={"params": {"workspace": "gravity-workshop"}, "context": ctx}, env_extra=env_clean)
            v_ws_all_repo = _invoke(["--view", "metrics", "--json"], stdin_obj={"params": {"workspace": "gravity-workshop", "repo": "all"}, "context": ctx}, env_extra=env_clean)
            for view_ws in (v_ws, v_ws_all_repo):
                self.assertEqual(view_ws["total_matching"], 2)
                self.assertEqual([r["label"] for r in view_ws["records"]], ["ws-workflow-run", "ws-metrics-run"])
                self.assertEqual(view_ws["kpis"]["sessions_count"], 2)
                self.assertEqual(view_ws["kpis"]["total_tokens"], 9_000)
                self.assertEqual([s["conversation_id"] for s in view_ws["active_sessions"]], [cid_act_ws])
                self.assertEqual([a["filename"] for a in view_ws["audits"]], ["2026-12-04-audit-metrics.md", "2026-12-03-audit-workflow.md"])
                self.assertEqual([p["project"] for p in view_ws["by_project"]], ["gravity-workshop"])
                self.assertEqual({w["workspace"] for w in view_ws["by_workspace"]}, {"gravity-workshop", "gravity-metrics", "gravity-workflow"})
            self.assertNotEqual(v_ws["signature"], v_ws_all_repo["signature"])

            # 3) Workspace + specific repo via CLI flags (--workspace, --repo)
            v_repo = _invoke(
                ["--view", "metrics", "--workspace", "gravity-workshop", "--repo", "gravity-metrics", "--json"],
                stdin_obj={"params": {}, "context": ctx},
                env_extra=env_clean,
            )
            self.assertEqual(v_repo["total_matching"], 1)
            self.assertEqual([r["label"] for r in v_repo["records"]], ["ws-metrics-run"])
            self.assertEqual(v_repo["kpis"]["sessions_count"], 1)
            self.assertEqual(v_repo["kpis"]["total_tokens"], 3_000)
            self.assertEqual(v_repo["efficiency"]["productive_new_tokens"], 1_800)
            self.assertEqual(list(v_repo["analytics"]["by_model"].keys()), ["gemini-4-neon"])
            self.assertEqual([s["conversation_id"] for s in v_repo["active_sessions"]], [cid_act_ws])
            self.assertEqual([a["filename"] for a in v_repo["audits"]], ["2026-12-04-audit-metrics.md"])
            self.assertEqual(set(v_repo["audit_links_by_session"].keys()), {cid_m})

            # 4) Signature cache fast-path and invalidation on workspace/repo change
            v_repo_cached = _invoke(
                ["--view", "metrics", "--workspace", "gravity-workshop", "--repo", "gravity-metrics", "--since-signature", v_repo["signature"], "--json"],
                stdin_obj={"params": {}, "context": ctx},
                env_extra=env_clean,
            )
            self.assertEqual(v_repo_cached, {"changed": False, "unchanged": True, "signature": v_repo["signature"]})
            v_repo_changed = _invoke(
                ["--view", "metrics", "--workspace", "gravity-workshop", "--repo", "gravity-workflow", "--since-signature", v_repo["signature"], "--json"],
                stdin_obj={"params": {}, "context": ctx},
                env_extra=env_clean,
            )
            self.assertTrue(v_repo_changed["changed"])
            self.assertEqual([r["label"] for r in v_repo_changed["records"]], ["ws-workflow-run"])
            self.assertEqual(v_repo_changed["active_sessions"], [])
            self.assertEqual([a["filename"] for a in v_repo_changed["audits"]], ["2026-12-03-audit-workflow.md"])

            # 5) Backwards compatibility with legacy `project` filter
            v_proj = _invoke(["--view", "metrics", "--json"], stdin_obj={"params": {"project": "StandaloneRepo"}, "context": ctx}, env_extra=env_clean)
            self.assertEqual(v_proj["total_matching"], 1)
            self.assertEqual([r["label"] for r in v_proj["records"]], ["standalone-run"])

    def test_records_expose_workspace_and_purge_workspace_action(self) -> None:
        from metrics import save_history
        from metrics.provider_cache import clear_history_cache, load_history_cached

        scripts_dir = str(PLUGIN_ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import dashboard_provider as dp  # noqa: E402

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_home = root / "g_home"
            m_home = g_home / "metrics"
            brain = root / "brain"
            hist_path = m_home / "data" / "history.jsonl"
            reports_dir = m_home / "reports"
            reports_dir.mkdir(parents=True, exist_ok=True)

            cid_1 = "aaaa2001-1111-2222-3333-000000000001"
            cid_2 = "aaaa2002-1111-2222-3333-000000000002"
            cid_3 = "aaaa2003-1111-2222-3333-000000000003"
            save_history(
                hist_path,
                [
                    {
                        "conversation_id": cid_1, "status": "archived", "label": "ws1-meta",
                        "detail_slug": "ws1-meta", "project": "Repo1", "ended_at": "2026-12-04T08:00:00Z",
                    },
                    {
                        "conversation_id": cid_2, "status": "archived", "label": "ws1-proj",
                        "detail_slug": "ws1-proj", "project": "WS-One", "ended_at": "2026-12-04T08:10:00Z",
                    },
                    {
                        "conversation_id": cid_3, "status": "archived", "label": "ws2-keep",
                        "detail_slug": "ws2-keep", "project": "Repo2", "ended_at": "2026-12-04T08:20:00Z",
                    },
                ],
            )
            record_session_meta(cid_1, cwd=str(root / "WS-One"), project="Repo1", store_dir=m_home)
            record_session_meta(cid_3, cwd=str(root / "WS-Two"), project="Repo2", store_dir=m_home)
            for slug in ("ws1-meta", "ws1-proj", "ws2-keep"):
                (reports_dir / f"{slug}.json").write_text(json.dumps({"label": slug}), encoding="utf-8")

            clear_history_cache()
            view = dp.get_metrics_view(m_home=m_home, brain_dir=brain)
            by_lbl = {r["label"]: r for r in view["records"]}
            self.assertEqual(by_lbl["ws1-meta"]["workspace"], "WS-One")
            self.assertEqual(by_lbl["ws1-proj"]["workspace"], "WS-One")
            self.assertEqual(by_lbl["ws2-keep"]["workspace"], "WS-Two")

            # Le cache LRU ne doit pas avoir été muté en place par l'enrichissement lecture seule
            cached_recs = load_history_cached(hist_path, [])
            self.assertTrue(all("workspace" not in rec for rec in cached_recs))

            # Rejet fail-closed si workspace vide
            bad = dp.run_action("purge", {"scope": "workspace", "workspace": "  ", "confirm": True}, m_home=m_home, brain_dir=brain)
            self.assertFalse(bad["ok"])

            # Purge ciblée via CLI --workspace (args.action)
            ctx = {"metrics_home": str(m_home), "brain_dir": str(brain)}
            env_clean = {"GRAVITY_HOME": str(g_home), "GRAVITY_METRICS_HOME": str(m_home)}
            cli_res = _invoke(
                ["--action", "purge", "--scope", "workspace", "--workspace", "WS-One", "--confirm", "--json"],
                stdin_obj={"params": {}, "context": ctx},
                env_extra=env_clean,
            )
            self.assertTrue(cli_res["ok"])
            self.assertEqual(cli_res["scope"], "workspace")
            self.assertEqual(cli_res["counts"]["history_records"], 2)
            self.assertFalse((reports_dir / "ws1-meta.json").exists())
            self.assertFalse((reports_dir / "ws1-proj.json").exists())
            self.assertTrue((reports_dir / "ws2-keep.json").is_file())
            self.assertFalse((m_home / "ignored.json").exists())

            # Purge via run_action direct sur WS-Two (workspace vide déjà purgé -> 0 puis WS-Two)
            act_res = dp.run_action("purge", {"scope": "workspace", "workspace": "ws-two", "confirm": True}, m_home=m_home, brain_dir=brain)
            self.assertTrue(act_res["ok"])
            self.assertEqual(act_res["counts"]["history_records"], 1)
            self.assertEqual(load_history(hist_path), [])
            self.assertFalse((reports_dir / "ws2-keep.json").exists())
            self.assertFalse((m_home / "ignored.json").exists())

    def test_include_pending_false_skips_list_pending_and_exposes_cache_hit_rate(self) -> None:
        from unittest import mock
        from metrics import save_history
        from metrics.provider_cache import clear_history_cache

        scripts_dir = str(PLUGIN_ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import dashboard_provider as dp  # noqa: E402

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g_home = root / "g_home"
            m_home = g_home / "metrics"
            brain = root / "brain"
            hist_path = m_home / "data" / "history.jsonl"

            cid_rec = "bbbb1001-1111-2222-3333-000000000001"
            cid_act = "bbbb1002-1111-2222-3333-000000000002"
            cid_pend = "bbbb1003-1111-2222-3333-000000000003"
            cid_ign = "bbbb1004-1111-2222-3333-000000000004"
            _write_transcript(
                brain / cid_act,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-04T09:00:00Z", "content": "/gravity build"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-04T09:00:10Z", "model": "gemini-4-neon", "input_tokens": 1_000, "output_tokens": 100, "tool_calls": [{"name": "edit_file"}]},
                ],
            )
            _write_transcript(
                brain / cid_pend,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-04T09:10:00Z", "content": "/gravity pending-only"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-04T09:10:10Z", "model": "gemini-4-neon", "input_tokens": 1_000, "output_tokens": 100, "tool_calls": [{"name": "edit_file"}]},
                ],
            )
            _write_transcript(
                brain / cid_ign,
                [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "created_at": "2026-12-04T09:20:00Z", "content": "/gravity ignored-only"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-04T09:20:10Z", "model": "gemini-4-neon", "input_tokens": 1_000, "output_tokens": 100, "tool_calls": [{"name": "edit_file"}]},
                ],
            )
            save_history(
                hist_path,
                [
                    {
                        "conversation_id": cid_rec, "status": "archived", "label": "rec-cache",
                        "detail_slug": "rec-cache", "project": "ProjCache", "cache_hit_rate_pct": 75.5,
                        "input_tokens": 1_000, "cache_read_tokens": 3_000, "output_tokens": 200,
                        "total_tokens": 4_200, "cost_usd": 0.25, "ended_at": "2026-12-04T08:00:00Z",
                    },
                ],
            )
            start_active_capture(cid_act, start_step=0, label="active-run", project="ProjCache", store_dir=m_home)
            ignore_session(cid_ign, reason="noise", store_dir=m_home)
            clear_history_cache()

            with mock.patch.object(dp, "list_pending_sessions", side_effect=AssertionError("list_pending_sessions ne doit pas être appelé")) as m_pend, \
                 mock.patch.object(dp, "_brain_stat_tokens", wraps=dp._brain_stat_tokens) as m_stat:
                v_fast = dp.get_metrics_view(m_home=m_home, brain_dir=brain, include_pending=False)
                m_pend.assert_not_called()
                self.assertEqual(m_stat.call_args.kwargs.get("only_cids"), [cid_act])

            self.assertEqual(v_fast["pending_sessions"], [])
            self.assertEqual(v_fast["ignored_sessions"], [])
            self.assertEqual([s["conversation_id"] for s in v_fast["active_sessions"]], [cid_act])
            self.assertEqual([r["label"] for r in v_fast["records"]], ["rec-cache"])
            self.assertEqual(len(v_fast["by_project"]), 1)
            self.assertEqual(v_fast["by_project"][0]["cache_hit_rate_pct"], 75.5)
            self.assertEqual(v_fast["by_project"][0]["avg_cache_hit_rate_pct"], 75.5)

            v_full = dp.get_metrics_view(m_home=m_home, brain_dir=brain)
            self.assertNotEqual(v_fast["signature"], v_full["signature"])
            self.assertEqual({p["conversation_id"] for p in v_full["pending_sessions"]}, {cid_act, cid_pend})
            self.assertEqual([i["conversation_id"] for i in v_full["ignored_sessions"]], [cid_ign])

            ctx = {"metrics_home": str(m_home), "brain_dir": str(brain)}
            env_clean = {"GRAVITY_HOME": str(g_home), "GRAVITY_METRICS_HOME": str(m_home)}
            cli_fast = _invoke(
                ["--view", "metrics", "--json", "--payload", json.dumps({"params": {"include_pending": False}, "context": ctx})],
                env_extra=env_clean,
            )
            self.assertEqual(cli_fast["pending_sessions"], [])
            self.assertEqual(cli_fast["ignored_sessions"], [])
            self.assertEqual([s["conversation_id"] for s in cli_fast["active_sessions"]], [cid_act])
            self.assertEqual(cli_fast["by_project"][0]["cache_hit_rate_pct"], 75.5)
            self.assertEqual(cli_fast["signature"], v_fast["signature"])

            cli_str_false = _invoke(
                ["--view", "metrics", "--json", "--payload", json.dumps({"params": {"include_pending": "false"}, "context": ctx})],
                env_extra=env_clean,
            )
            self.assertEqual(cli_str_false["pending_sessions"], [])
            self.assertEqual(cli_str_false["signature"], v_fast["signature"])

            cli_none = _invoke(
                ["--view", "metrics", "--json", "--payload", json.dumps({"params": {"include_pending": None}, "context": ctx})],
                env_extra=env_clean,
            )
            self.assertEqual({p["conversation_id"] for p in cli_none["pending_sessions"]}, {cid_act, cid_pend})
            self.assertEqual(cli_none["signature"], v_full["signature"])


if __name__ == "__main__":
    unittest.main()
