#!/usr/bin/env python3
"""Tests unitaires du moteur de purge, watermark `cleared_before` et anti-résurrection (100 % stdlib)."""

from datetime import datetime, timezone
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

T_DEC01 = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc).timestamp()
T_DEC02 = datetime(2026, 12, 2, 10, 0, 0, tzinfo=timezone.utc).timestamp()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_ROOT = PROJECT_ROOT / "plugin"
CATALOG_PATH = PLUGIN_ROOT / "config" / "pricing_catalog.json"

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

_signal_bus = importlib.import_module("_shared.signal_bus")

from metrics import (  # noqa: E402
    archive_conversation,
    ignore_session,
    list_pending_sessions,
    load_active_captures,
    load_history,
    load_ignored_sessions,
    load_session_meta,
    record_session_meta,
    start_active_capture,
    unignore_session,
)
from metrics.lifecycle import (  # noqa: E402
    MAX_SUPPRESSED_CIDS,
    clear_suppressed_cid,
    load_purge_state,
    record_suppressed_cid,
    record_suppressed_cids,
    save_purge_state,
)
from metrics.store import PURGE_SCOPES, apply_purge, apply_remove  # noqa: E402


def _write_transcript(
    conv_dir: Path,
    *,
    prompt: str = "/gravity build feature",
    ts: str = "2026-12-01T10:00:00Z",
    status: str = "DONE",
    mtime_epoch: float | None = None,
) -> Path:
    logs_dir = conv_dir / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    tpath = logs_dir / "transcript.jsonl"
    steps = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": ts,
            "content": prompt,
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": ts,
            "status": status,
            "model": "gemini-3.8-flash-tiered",
            "input_tokens": 500,
            "cache_read_tokens": 100,
            "output_tokens": 80,
            "tool_calls": [
                {
                    "name": "write_file",
                    "arguments": {"Path": "/tmp/demo.py", "Content": "print(1)\n"},
                }
            ],
        },
    ]
    tpath.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
    if mtime_epoch is not None:
        os.utime(tpath, (mtime_epoch, mtime_epoch))
    return tpath


class TestPurgeAndWatermark(unittest.TestCase):
    def test_purge_state_persistence_cap_and_iso_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "metrics"
            empty = load_purge_state(store)
            self.assertEqual(empty["schema_version"], 1)
            self.assertIsNone(empty["cleared_before"])
            self.assertIsNone(empty["cleared_before_epoch"])
            self.assertEqual(empty["suppressed_cids"], {})

            saved = save_purge_state(
                store_dir=store,
                cleared_before_epoch=T_DEC02 + 0.25,
                suppressed_cids={"cid-a": T_DEC02 - 100.5},
            )
            self.assertEqual(saved["cleared_before_epoch"], T_DEC02 + 0.25)
            self.assertTrue(saved["cleared_before"].endswith("Z"))
            purge_path = store / "purge_state.json"
            raw = purge_path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r", raw)
            self.assertTrue((store / "purge_state.lock").exists())

            # Fallback ISO si cleared_before_epoch absent
            purge_path.write_text(
                json.dumps({"schema_version": 1, "cleared_before": "2026-12-02T10:00:00Z", "suppressed_cids": {}}),
                encoding="utf-8",
            )
            loaded_fb = load_purge_state(store)
            self.assertIsNotNone(loaded_fb["cleared_before_epoch"])
            self.assertGreater(loaded_fb["cleared_before_epoch"], 0.0)

            # Cap à 500 entrées (conserve les plus récentes)
            batch_old = [f"old-{i:04d}" for i in range(50)]
            batch_new = [f"new-{i:04d}" for i in range(MAX_SUPPRESSED_CIDS)]
            record_suppressed_cids(batch_old, epoch=100.0, store_dir=store)
            capped = record_suppressed_cids(batch_new, epoch=200.0, store_dir=store)
            self.assertEqual(len(capped["suppressed_cids"]), MAX_SUPPRESSED_CIDS)
            self.assertIn("new-0000", capped["suppressed_cids"])
            self.assertNotIn("old-0000", capped["suppressed_cids"])

            self.assertTrue(clear_suppressed_cid("new-0000", store_dir=store))
            self.assertFalse(clear_suppressed_cid("new-0000", store_dir=store))

    def test_apply_purge_invalid_scope_and_epoch_fail_closed(self) -> None:
        self.assertEqual(PURGE_SCOPES, ("history", "pending", "ignored", "workspace", "all"))
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "metrics"
            brain = Path(tmp) / "brain"
            for bad_scope in ("", "sessions", "unknown", "../all", None):
                with self.assertRaises(ValueError):
                    apply_purge(bad_scope, store_dir=store, brain_dir=brain)  # type: ignore[arg-type]
            for bad_epoch in (True, float("nan"), float("inf"), "123"):
                with self.assertRaises(ValueError):
                    apply_purge("pending", store_dir=store, brain_dir=brain, now_epoch=bad_epoch)  # type: ignore[arg-type]

    def test_apply_purge_history_suppresses_cids_and_cleans_reports_and_signals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            grav_home = root / "gravity_home"
            store = grav_home / "metrics"
            hist = store / "data" / "history.jsonl"
            brain = root / "brain"
            cid = "11111111-1111-4111-8111-111111111111"
            tpath = _write_transcript(brain / cid, ts="2026-12-01T10:00:00Z", mtime_epoch=T_DEC01)

            old_gh = os.environ.get("GRAVITY_HOME")
            os.environ["GRAVITY_HOME"] = str(grav_home)
            try:
                rec, _, _ = archive_conversation(
                    cid, store_dir=store, history_path=hist, brain_dir=brain,
                    catalog_path=CATALOG_PATH, label="hist-run", project="ProjOne",
                )
                slug = rec["detail_slug"]
                reports_dir = store / "reports"
                (reports_dir / f"{slug}.html").write_text("<html></html>\n", encoding="utf-8")
                self.assertIsNotNone(_signal_bus.read_signal("session-metrics", "projone", gravity_home=grav_home))

                res = apply_purge("history", store_dir=store, brain_dir=brain, now_epoch=T_DEC02)
                self.assertEqual(res["scope"], "history")
                self.assertEqual(res["counts"]["history_records"], 1)
                self.assertGreaterEqual(res["counts"]["reports"], 3)
                self.assertEqual(res["counts"]["signals"], 1)
                self.assertEqual(load_history(hist), [])
                self.assertFalse((reports_dir / f"{slug}.json").exists())
                self.assertFalse((reports_dir / f"{slug}.md").exists())
                self.assertFalse((reports_dir / f"{slug}.html").exists())
                self.assertIsNone(_signal_bus.read_signal("session-metrics", "projone", gravity_home=grav_home))
                self.assertTrue((store / "METRICS.md").is_file())
                # brain/ intact (RO) et non-résurrection dans pending
                self.assertTrue(tpath.is_file())
                self.assertEqual(list_pending_sessions(brain, hist, store_dir=store), [])
                self.assertIn(cid, load_purge_state(store)["suppressed_cids"])
            finally:
                if old_gh is None:
                    os.environ.pop("GRAVITY_HOME", None)
                else:
                    os.environ["GRAVITY_HOME"] = old_gh

    def test_purge_signals_anti_symlink_confinement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            grav_home = root / "gravity_home"
            store = grav_home / "metrics"
            hist = store / "data" / "history.jsonl"
            brain = root / "brain"
            outside_file = root / "outside_secret.json"
            outside_file.write_text('{"secret": true}\n', encoding="utf-8")

            old_gh = os.environ.get("GRAVITY_HOME")
            os.environ["GRAVITY_HOME"] = str(grav_home)
            try:
                _signal_bus.publish_signal("session-metrics", "proj-safe", "metrics", {"v": 1}, gravity_home=grav_home)
                topic_dir = grav_home / "signals" / "session-metrics"
                (topic_dir / "notes.txt").write_text("keep\n", encoding="utf-8")
                symlink_json = topic_dir / "escape.json"
                try:
                    symlink_json.symlink_to(outside_file)
                    has_symlink = True
                except OSError:
                    has_symlink = False

                res = apply_purge("history", store_dir=store, brain_dir=brain, now_epoch=T_DEC02)
                self.assertEqual(res["counts"]["signals"], 1)
                self.assertFalse((topic_dir / "proj-safe.json").exists())
                self.assertTrue((topic_dir / "notes.txt").is_file())
                if has_symlink:
                    self.assertTrue(outside_file.is_file())

                # Symlink sur le dossier session-metrics doit échouer fail-closed sans toucher history.jsonl
                hist.parent.mkdir(parents=True, exist_ok=True)
                hist.write_text('{"conversation_id": "abc"}\n', encoding="utf-8")
                outside_dir = root / "outside_signals"
                outside_dir.mkdir()
                (outside_dir / "victim.json").write_text("{}\n", encoding="utf-8")
                for p in list(topic_dir.iterdir()):
                    p.unlink()
                topic_dir.rmdir()
                try:
                    topic_dir.symlink_to(outside_dir, target_is_directory=True)
                except OSError:
                    return
                with self.assertRaises(ValueError):
                    apply_purge("history", store_dir=store, brain_dir=brain, now_epoch=T_DEC02)
                self.assertTrue((outside_dir / "victim.json").is_file())
                self.assertEqual(len(load_history(hist)), 1)
            finally:
                if old_gh is None:
                    os.environ.pop("GRAVITY_HOME", None)
                else:
                    os.environ["GRAVITY_HOME"] = old_gh

    def test_apply_purge_pending_watermark_and_reappearance_post_purge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "metrics"
            hist = store / "data" / "history.jsonl"
            brain = root / "brain"

            cid_old = "22222222-2222-4222-8222-222222222222"
            cid_run = "33333333-3333-4333-8333-333333333333"
            cid_orp = "44444444-4444-4444-8444-444444444444"

            t_old = _write_transcript(brain / cid_old, ts="2026-12-01T10:00:00Z", status="DONE", mtime_epoch=T_DEC01)
            _write_transcript(brain / cid_run, ts="2026-12-01T10:00:00Z", status="RUNNING", mtime_epoch=T_DEC01)

            start_active_capture(cid_old, start_step=0, label="old-cap", store_dir=store)
            start_active_capture(cid_run, start_step=0, label="run-cap", store_dir=store)
            start_active_capture(cid_orp, start_step=0, label="orp-cap", store_dir=store)
            record_suppressed_cids(["sup-old"], epoch=T_DEC02 - 100.0, store_dir=store)
            record_suppressed_cids(["sup-future"], epoch=T_DEC02 + 1000.0, store_dir=store)

            cutoff = T_DEC02 + 0.25
            res = apply_purge("pending", store_dir=store, brain_dir=brain, now_epoch=cutoff)
            self.assertEqual(res["scope"], "pending")
            self.assertEqual(res["counts"]["active_captures"], 2)
            self.assertEqual(res["cleared_before_epoch"], cutoff)

            caps = load_active_captures(store)
            self.assertEqual(list(caps.keys()), [cid_run])
            sup = load_purge_state(store)["suppressed_cids"]
            self.assertNotIn("sup-old", sup)
            self.assertIn("sup-future", sup)

            # cid_old masqué (<= cutoff), cid_run conservé (active capture + RUNNING)
            pend_1 = list_pending_sessions(brain, hist, store_dir=store)
            self.assertEqual([p["conversation_id"] for p in pend_1], [cid_run])

            # Réapparition dès que mtime > cutoff (même dans la même seconde float!)
            os.utime(t_old, (cutoff + 0.05, cutoff + 0.05))
            pend_2 = list_pending_sessions(brain, hist, store_dir=store)
            self.assertEqual({p["conversation_id"] for p in pend_2}, {cid_old, cid_run})

    def test_apply_purge_ignored_and_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            grav_home = root / "gravity_home"
            store = grav_home / "metrics"
            hist = store / "data" / "history.jsonl"
            brain = root / "brain"

            cid_ign = "55555555-5555-4555-8555-555555555555"
            cid_act = "66666666-6666-4666-8666-666666666666"
            _write_transcript(brain / cid_ign, ts="2026-12-01T10:00:00Z", status="DONE", mtime_epoch=T_DEC01)
            _write_transcript(brain / cid_act, ts="2026-12-01T10:00:00Z", status="RUNNING", mtime_epoch=T_DEC01)
            ignore_session(cid_ign, reason="noise", store_dir=store)
            start_active_capture(cid_act, start_step=0, label="active", store_dir=store)
            record_session_meta(cid_act, cwd=str(root / "Proj"), project="Proj", store_dir=store)

            res_ign = apply_purge("ignored", store_dir=store, brain_dir=brain, now_epoch=T_DEC02)
            self.assertEqual(res_ign["counts"]["ignored"], 1)
            self.assertEqual(load_ignored_sessions(store), {})
            self.assertIn(cid_ign, load_purge_state(store)["suppressed_cids"])
            self.assertEqual([p["conversation_id"] for p in list_pending_sessions(brain, hist, store_dir=store)], [cid_act])

            res_all = apply_purge("all", store_dir=store, brain_dir=brain, now_epoch=T_DEC02 + 3000.0)
            self.assertEqual(res_all["scope"], "all")
            self.assertEqual(load_active_captures(store), {})
            self.assertEqual(load_ignored_sessions(store), {})
            self.assertEqual(load_session_meta(store), {})
            state_all = load_purge_state(store)
            self.assertEqual(state_all["cleared_before_epoch"], T_DEC02 + 3000.0)
            self.assertEqual(state_all["suppressed_cids"], {})
            # cid_act a status=RUNNING dans transcript donc reste actif, tandis que cid_ign (DONE) reste masqué par cleared_before_epoch.
            self.assertEqual([p["conversation_id"] for p in list_pending_sessions(brain, hist, store_dir=store)], [cid_act])

    def test_apply_remove_anti_resurrection_and_signal_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            grav_home = root / "gravity_home"
            store = grav_home / "metrics"
            hist = store / "data" / "history.jsonl"
            brain = root / "brain"

            cid_1 = "77777777-7777-4777-8777-777777777777"
            cid_2 = "88888888-8888-4888-8888-888888888888"
            cid_pend = "99999999-9999-4999-8999-999999999999"
            _write_transcript(brain / cid_1, ts="2026-12-01T10:00:00Z", mtime_epoch=T_DEC01)
            _write_transcript(brain / cid_2, ts="2026-12-01T10:05:00Z", mtime_epoch=T_DEC01 + 300.0)
            _write_transcript(brain / cid_pend, ts="2026-12-01T10:10:00Z", mtime_epoch=T_DEC01 + 600.0)

            old_gh = os.environ.get("GRAVITY_HOME")
            os.environ["GRAVITY_HOME"] = str(grav_home)
            try:
                archive_conversation(
                    cid_1, store_dir=store, history_path=hist, brain_dir=brain,
                    catalog_path=CATALOG_PATH, label="run-1", project="ProjAlpha",
                )
                archive_conversation(
                    cid_2, store_dir=store, history_path=hist, brain_dir=brain,
                    catalog_path=CATALOG_PATH, label="run-2", project="ProjAlpha",
                )
                sig_before = _signal_bus.read_signal("session-metrics", "projalpha", gravity_home=grav_home)
                self.assertEqual(sig_before["sample_count"], 2)

                # Supprimer run-1 rafraîchit projalpha (sample_count=1) et supprime cid_1 contre résurrection
                apply_remove("run-1", store_dir=store, history_path=hist, purge_reports=True)
                sig_mid = _signal_bus.read_signal("session-metrics", "projalpha", gravity_home=grav_home)
                self.assertEqual(sig_mid["sample_count"], 1)
                self.assertIn(cid_1, load_purge_state(store)["suppressed_cids"])

                # Supprimer run-2 supprime le signal projalpha
                apply_remove("run-2", store_dir=store, history_path=hist, purge_reports=True)
                self.assertIsNone(_signal_bus.read_signal("session-metrics", "projalpha", gravity_home=grav_home))

                # Supprimer une session pending pure (brain/<cid_pend> présent, hors historique/lifecycle)
                apply_remove("", store_dir=store, history_path=hist, conversation_id=cid_pend, purge_state=True, if_exists=True)
                self.assertIn(cid_pend, load_purge_state(store)["suppressed_cids"])
                self.assertEqual(list_pending_sessions(brain, hist, store_dir=store), [])
            finally:
                if old_gh is None:
                    os.environ.pop("GRAVITY_HOME", None)
                else:
                    os.environ["GRAVITY_HOME"] = old_gh

    def test_start_record_unignore_lift_suppression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "metrics"
            hist = store / "data" / "history.jsonl"
            brain = root / "brain"

            cid_a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            cid_b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
            cid_c = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
            for cid in (cid_a, cid_b, cid_c):
                _write_transcript(brain / cid, ts="2026-12-01T10:00:00Z", mtime_epoch=T_DEC01)

            record_suppressed_cid(cid_a, 9999999999.0, store_dir=store)
            record_suppressed_cid(cid_b, 9999999999.0, store_dir=store)
            record_suppressed_cid(cid_c, 9999999999.0, store_dir=store)

            # 1) start_active_capture lève la suppression
            start_active_capture(cid_a, start_step=0, label="cap-a", store_dir=store)
            self.assertNotIn(cid_a, load_purge_state(store)["suppressed_cids"])
            self.assertEqual([p["conversation_id"] for p in list_pending_sessions(brain, hist, store_dir=store)], [cid_a])

            # 2) unignore_session lève la suppression
            unignore_session(cid_b, store_dir=store)
            self.assertNotIn(cid_b, load_purge_state(store)["suppressed_cids"])

            # 3) archive_conversation / record_session_metrics lève la suppression
            archive_conversation(
                cid_c, store_dir=store, history_path=hist, brain_dir=brain,
                catalog_path=CATALOG_PATH, label="rec-c", project="ProjC",
            )
            self.assertNotIn(cid_c, load_purge_state(store)["suppressed_cids"])

    def test_apply_purge_workspace_targeted_reports_signals_and_zero_ignored(self) -> None:
        from metrics import save_history

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            grav_home = root / "gravity_home"
            store = grav_home / "metrics"
            hist = store / "data" / "history.jsonl"
            brain = root / "brain"
            reports_dir = store / "reports"

            for bad_ws in ("", "   ", None):
                with self.assertRaises(ValueError):
                    apply_purge("workspace", store_dir=store, brain_dir=brain, workspace=bad_ws)  # type: ignore[arg-type]

            cid_a = "1111aaaa-1111-4111-8111-111111111111"
            cid_multi = "2222bbbb-2222-4222-8222-222222222222"
            cid_proj = "3333cccc-3333-4333-8333-333333333333"
            cid_beta = "4444dddd-4444-4444-8444-444444444444"

            for cid, ts in ((cid_a, "2026-12-01T10:00:00Z"), (cid_proj, "2026-12-01T10:05:00Z"), (cid_beta, "2026-12-01T10:10:00Z")):
                _write_transcript(brain / cid, ts=ts, mtime_epoch=T_DEC01)

            old_gh = os.environ.get("GRAVITY_HOME")
            os.environ["GRAVITY_HOME"] = str(grav_home)
            try:
                rec_a, _, _ = archive_conversation(
                    cid_a, store_dir=store, history_path=hist, brain_dir=brain,
                    catalog_path=CATALOG_PATH, label="alpha-run", project="RepoAlpha",
                )
                rec_proj, _, _ = archive_conversation(
                    cid_proj, store_dir=store, history_path=hist, brain_dir=brain,
                    catalog_path=CATALOG_PATH, label="proj-only-run", project="ws-alpha",
                )
                rec_beta, _, _ = archive_conversation(
                    cid_beta, store_dir=store, history_path=hist, brain_dir=brain,
                    catalog_path=CATALOG_PATH, label="beta-run", project="RepoShared",
                )

                # Ajout d'un CID multi-sessions (WS-Alpha + WS-Beta) + symlink report protégé
                recs = load_history(hist)
                recs.extend([
                    {
                        "conversation_id": cid_multi, "status": "archived", "label": "multi-alpha",
                        "detail_slug": "multi-alpha", "workspace": "WS-Alpha", "project": "RepoShared",
                        "input_tokens": 100, "output_tokens": 50, "cost_usd": 0.1,
                    },
                    {
                        "conversation_id": cid_multi, "status": "archived", "label": "multi-beta",
                        "detail_slug": "multi-beta", "workspace": "WS-Beta", "project": "RepoShared",
                        "input_tokens": 100, "output_tokens": 50, "cost_usd": 0.1,
                    },
                ])
                save_history(hist, recs)

                # Rapports supplémentaires + symlink hors racine qui ne doit pas être suivi
                (reports_dir / f"{rec_a['detail_slug']}.html").write_text("<html>a</html>\n", encoding="utf-8")
                (reports_dir / "multi-alpha.json").write_text('{"ok": true}\n', encoding="utf-8")
                (reports_dir / "multi-alpha.md").write_text("# multi-alpha\n", encoding="utf-8")
                (reports_dir / "multi-beta.json").write_text('{"ok": true}\n', encoding="utf-8")
                outside_secret = root / "outside_report.json"
                outside_secret.write_text('{"keep": true}\n', encoding="utf-8")
                sym_slug = "sym-alpha"
                recs_with_sym = load_history(hist)
                recs_with_sym.append({
                    "conversation_id": "5555eeee-5555-4555-8555-555555555555", "status": "archived",
                    "label": sym_slug, "detail_slug": sym_slug, "workspace": "WS-Alpha", "project": "RepoAlpha",
                })
                save_history(hist, recs_with_sym)
                has_sym = False
                try:
                    (reports_dir / f"{sym_slug}.json").symlink_to(outside_secret)
                    has_sym = True
                except OSError:
                    has_sym = False

                record_session_meta(cid_a, cwd=str(root / "WS-Alpha"), project="RepoAlpha", store_dir=store)
                record_session_meta(cid_multi, cwd=str(root / "WS-Beta"), project="RepoShared", store_dir=store)
                record_session_meta(cid_beta, cwd=str(root / "WS-Beta"), project="RepoShared", store_dir=store)
                start_active_capture(cid_a, start_step=0, label="cap-a", store_dir=store)
                start_active_capture(cid_multi, start_step=0, label="cap-m", store_dir=store)
                start_active_capture(cid_beta, start_step=0, label="cap-b", store_dir=store)

                self.assertFalse((store / "ignored.json").exists())

                res = apply_purge("workspace", store_dir=store, brain_dir=brain, workspace="  ws-alpha  ")
                self.assertEqual(res["scope"], "workspace")
                self.assertEqual(res["workspace"], "ws-alpha")
                self.assertEqual(res["counts"]["history_records"], 4)
                self.assertGreaterEqual(res["counts"]["reports"], 7)
                self.assertEqual(res["counts"]["signals"], 2)
                self.assertEqual(res["counts"]["active_captures"], 1)
                self.assertEqual(res["counts"]["session_meta"], 1)
                self.assertEqual(res["counts"]["ignored"], 0)

                # Historique restant : uniquement WS-Beta
                rem = load_history(hist)
                self.assertEqual([r["label"] for r in rem], ["beta-run", "multi-beta"])

                # Rapports purgés vs conservés, et cible symlink intacte
                for slug in (rec_a["detail_slug"], rec_proj["detail_slug"], "multi-alpha"):
                    for ext in (".json", ".md", ".html"):
                        self.assertFalse((reports_dir / f"{slug}{ext}").exists())
                self.assertTrue((reports_dir / f"{rec_beta['detail_slug']}.json").is_file())
                self.assertTrue((reports_dir / "multi-beta.json").is_file())
                if has_sym:
                    self.assertTrue(outside_secret.is_file())

                # Signaux : RepoAlpha & ws-alpha supprimés, RepoShared conservé/rafraîchi
                self.assertIsNone(_signal_bus.read_signal("session-metrics", "repoalpha", gravity_home=grav_home))
                self.assertIsNone(_signal_bus.read_signal("session-metrics", "ws-alpha", gravity_home=grav_home))
                self.assertIsNotNone(_signal_bus.read_signal("session-metrics", "reposhared", gravity_home=grav_home))

                # active_captures & session_meta : cid_a purgé, cid_multi & cid_beta conservés
                self.assertEqual(set(load_active_captures(store)), {cid_multi, cid_beta})
                self.assertEqual(set(load_session_meta(store)), {cid_multi, cid_beta})

                # 0 écriture dans ignored.json et 0 suppressed_cids bloquant
                self.assertFalse((store / "ignored.json").exists())
                self.assertFalse((store / "purge_state.json").exists())
                self.assertEqual(load_purge_state(store)["suppressed_cids"], {})
            finally:
                if old_gh is None:
                    os.environ.pop("GRAVITY_HOME", None)
                else:
                    os.environ["GRAVITY_HOME"] = old_gh

    def test_cli_purge_scope_workspace(self) -> None:
        import subprocess
        import sys
        from metrics.history import save_history

        cli_script = PLUGIN_ROOT / "scripts" / "cli.py"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = root / "store"
            brain = root / "brain"
            hist = store / "data" / "history.jsonl"
            cid_ws1 = "6666aaaa-6666-4666-8666-666666666661"
            cid_ws2 = "6666bbbb-6666-4666-8666-666666666662"
            _write_transcript(brain / cid_ws1, prompt="/gravity task 1")
            _write_transcript(brain / cid_ws2, prompt="/gravity task 2")
            save_history(
                hist,
                [
                    {"conversation_id": cid_ws1, "status": "archived", "label": "ws1-rec", "detail_slug": "ws1-rec", "project": "WS-One"},
                    {"conversation_id": cid_ws2, "status": "archived", "label": "ws2-rec", "detail_slug": "ws2-rec", "project": "WS-Two"},
                ],
            )
            missing_ws = subprocess.run(
                [sys.executable, "-B", str(cli_script), "purge", "--scope", "workspace", "--confirm", "--store", str(store), "--brain-dir", str(brain), "--json"],
                text=True, encoding="utf-8", capture_output=True, timeout=15, check=False,
            )
            self.assertNotEqual(missing_ws.returncode, 0)
            self.assertFalse(json.loads(missing_ws.stdout)["ok"])

            # Fail-closed guard: --workspace passed with scope != 'workspace' (default 'all') MUST fail without purging
            mismatch_ws = subprocess.run(
                [sys.executable, "-B", str(cli_script), "purge", "--workspace", "WS-One", "--confirm", "--store", str(store), "--brain-dir", str(brain), "--json"],
                text=True, encoding="utf-8", capture_output=True, timeout=15, check=False,
            )
            self.assertNotEqual(mismatch_ws.returncode, 0)
            self.assertFalse(json.loads(mismatch_ws.stdout)["ok"])
            self.assertEqual([r["label"] for r in load_history(hist)], ["ws1-rec", "ws2-rec"])

            scripts_dir = str(PLUGIN_ROOT / "scripts")
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
            import dashboard_provider as dp  # noqa: E402
            dp_mismatch = dp.run_action("purge", {"scope": "all", "workspace": "WS-One", "confirm": True}, m_home=store, brain_dir=brain)
            self.assertFalse(dp_mismatch["ok"])
            self.assertEqual([r["label"] for r in load_history(hist)], ["ws1-rec", "ws2-rec"])

            ok_ws = subprocess.run(
                [sys.executable, "-B", str(cli_script), "purge", "--scope", "workspace", "--workspace", "WS-One", "--confirm", "--store", str(store), "--brain-dir", str(brain), "--json"],
                text=True, encoding="utf-8", capture_output=True, timeout=15, check=False,
            )
            self.assertEqual(ok_ws.returncode, 0, ok_ws.stderr)
            res = json.loads(ok_ws.stdout)
            self.assertTrue(res["ok"])
            self.assertEqual(res["scope"], "workspace")
            self.assertEqual(res["workspace"], "WS-One")
            self.assertEqual(res["counts"]["history_records"], 1)
            self.assertEqual([r["label"] for r in load_history(hist)], ["ws2-rec"])


if __name__ == "__main__":
    unittest.main()
