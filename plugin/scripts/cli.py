#!/usr/bin/env python3
"""CLI unique pour mesurer, historiser et comparer les sessions Gravity (100 % stdlib)."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from metrics import (  # noqa: E402
    apply_remove,
    archive_conversation,
    collect_run_metrics,
    default_brain_dir,
    history_lock,
    ignore_session,
    list_gravity_conversations,
    list_pending_sessions,
    load_active_captures,
    load_history,
    load_ignored_sessions,
    load_session_for_inspect,
    next_step_index_in_transcript,
    read_gravity_profile_summary,
    record_session_meta,
    record_session_metrics,
    regenerate_views,
    render_inspect_text,
    render_pending_table,
    render_terminal_table,
    resolve_conversation_id_in_brain,
    resolve_store_paths,
    slugify_label,
    start_active_capture,
    unignore_session,
    update_session_metadata,
)
from metrics.provider_cache import load_history_cached, resolve_active_capture_target  # noqa: E402
from metrics.store import PURGE_SCOPES, apply_purge, reopen_session_metrics  # noqa: E402

DEFAULT_CATALOG_PATH = PLUGIN_ROOT / "config" / "pricing_catalog.json"


def _configure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _workflow_home() -> Path:
    env_wf = os.environ.get("GRAVITY_WORKFLOW_HOME", "").strip()
    if env_wf:
        return Path(env_wf).expanduser()
    env_g = os.environ.get("GRAVITY_HOME", "").strip()
    if env_g:
        return Path(env_g).expanduser() / "workflow"
    return Path.home() / ".gemini" / "gravity" / "workflow"


def _discover_runs_jsonl(workspace: Optional[Path] = None) -> List[Path]:
    """Découvre `runs.jsonl` dans `$GRAVITY_HOME/workflow/workspaces/<slug>-<sha256[:8]>/` et `.agents/`."""
    candidates: List[Path] = []
    wf_ws_dir = _workflow_home() / "workspaces"
    targets: List[Path] = [workspace.expanduser()] if workspace is not None else [Path.cwd()]
    for base in targets:
        try:
            resolved = base.resolve()
        except OSError:
            resolved = base
        slug = re.sub(r"[^a-z0-9]+", "-", resolved.name.lower()).strip("-")[:32] or "workspace"
        digest = hashlib.sha256(os.path.normcase(str(resolved)).encode("utf-8")).hexdigest()[:8]
        candidates.append(wf_ws_dir / f"{slug}-{digest}" / "runs.jsonl")
        candidates.append(base / ".agents" / "gravity-workflow" / "runs.jsonl")
        candidates.append(base / ".agents" / "gravity-workflow" / "observability" / "runs.jsonl")
        candidates.append(base / ".agents" / "gravity" / "observability" / "runs.jsonl")
    if workspace is None:
        if wf_ws_dir.is_dir():
            try:
                candidates.extend(sorted(wf_ws_dir.glob("*/runs.jsonl")))
            except OSError:
                pass
        candidates.append(Path.cwd() / "gravity" / "observability" / "runs.jsonl")
    seen: set[Path] = set()
    found: List[Path] = []
    for cand in candidates:
        try:
            rcand = cand.resolve()
        except OSError:
            rcand = cand
        if rcand not in seen and cand.is_file():
            seen.add(rcand)
            found.append(cand)
    return found


def _pick_conversation_interactively(
    brain_dir: Path,
    include_all: bool,
    workspace: Optional[Path] = None,
) -> Tuple[str, str]:
    convs = list_gravity_conversations(
        brain_dir,
        include_all=include_all,
        runs_jsonl_paths=_discover_runs_jsonl(workspace),
    )
    if not convs:
        scope = "trouvée" if include_all else "liée à Gravity trouvée (essayez --all ou passez un UUID)"
        raise RuntimeError(f"Aucune conversation {scope} dans {brain_dir}")

    print("Sessions récentes disponibles :")
    for idx, item in enumerate(convs[:15], start=1):
        tag = "[Gravity]" if item["is_gravity"] else "[Autre]  "
        date_s = str(item["updated_at"])[:16].replace("T", " ")
        print(f"  {idx:2d}. {date_s} {tag} ({item['conversation_id'][:8]}) {item['title']}")

    raw_choice = input("Numéro de la session à ajouter [1] : ").strip()
    sel = 1 if not raw_choice else int(raw_choice)
    if sel < 1 or sel > min(len(convs), 15):
        raise ValueError(f"Choix hors plage : {sel}")
    chosen = convs[sel - 1]
    return chosen["conversation_id"], chosen["title"]


def _print_archived_summary(
    saved_rec: dict, cid: str, store_dir: Path, *, summary_only: bool
) -> None:
    slug = saved_rec["detail_slug"]
    reports_dir = store_dir / "reports"
    reports_msg = ""
    if not summary_only and not saved_rec.get("already_archived"):
        reports_msg = f"\n     Rapport session : {reports_dir / (slug + '.md')}"

    if saved_rec.get("already_archived"):
        print(
            f"[INFO] Session déjà enregistrée (immuable) : {saved_rec['label']} ({cid[:8]}) "
            "— utilisez --update ou --force pour mettre à jour"
        )
    else:
        print(f"[OK] Session enregistrée : {saved_rec['label']} ({cid[:8]})")
    print(
        f"     Coût: ${saved_rec['cost_usd']:.4f} | "
        f"Agents: {saved_rec['agents']} | Appels: {saved_rec['llm_calls']} | "
        f"Cache: {saved_rec['cache_hit_rate_pct']:.1f}%"
    )
    print(f"     Historique global: {store_dir / 'METRICS.md'}" + reports_msg)


def _emit_json(payload: object) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _emit_error(args: argparse.Namespace, msg: str, code: int = 1) -> int:
    if getattr(args, "json", False):
        _emit_json({"ok": False, "error": str(msg)})
    else:
        print(f"[ERREUR] {msg}", file=sys.stderr)
    return code


def _cmd_start(args: argparse.Namespace) -> int:
    store_dir, _ = resolve_store_paths(args.history, args.store)
    brain_dir = args.brain_dir.expanduser()
    cid = str(args.cid or "").strip()
    if not cid:
        return _emit_error(args, "Identifiant de conversation vide.")

    if brain_dir.is_dir():
        try:
            cid = resolve_conversation_id_in_brain(cid, brain_dir)
        except ValueError as exc:
            return _emit_error(args, str(exc))
        except FileNotFoundError as exc:
            if args.step is None:
                return _emit_error(args, str(exc))
    elif args.step is None:
        return _emit_error(args, f"Répertoire des conversations introuvable : {brain_dir}")

    start_step = (
        max(0, args.step)
        if args.step is not None
        else next_step_index_in_transcript(
            brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
        )
    )
    project = args.workspace.expanduser().resolve().name if args.workspace else ""
    session_mode = "continuous" if getattr(args, "continuous", False) else None
    cap = start_active_capture(
        cid,
        start_step=start_step,
        label=args.label,
        project=project,
        session_mode=session_mode,
        store_dir=store_dir,
        overwrite=True,
    )
    eff_mode = cap.get("session_mode", "cycle")
    if args.workspace or eff_mode == "continuous":
        record_session_meta(
            cid,
            cwd=str(args.workspace.expanduser().resolve()) if args.workspace else "",
            project=project,
            session_mode=eff_mode,
            store_dir=store_dir,
        )
    state_path = store_dir / "active_captures.json"
    if args.json:
        _emit_json({"ok": True, "conversation_id": cid, "session_mode": eff_mode, "capture": cap, "state_path": str(state_path)})
        return 0
    lbl_txt = cap.get("label") or "(auto)"
    proj_txt = cap.get("project") or "(aucun)"
    print(
        f"[OK] Capture démarrée : {cid[:8]} | step={cap['start_step']} | "
        f"mode={eff_mode} | label={lbl_txt} | projet={proj_txt}"
    )
    print(f"     État : {state_path}")
    return 0


def _cmd_add(args: argparse.Namespace) -> int:
    cid: Optional[str] = args.conversation_id
    label: str = (args.label or "").strip()
    note: str = (args.note or "").strip()
    store_dir, history_path = resolve_store_paths(args.history, args.store)
    ws_path: Optional[Path] = args.workspace.expanduser().resolve() if args.workspace else None
    brain_dir = args.brain_dir.expanduser()
    catalog_path = args.catalog.expanduser()

    if cid is None:
        if args.latest:
            convs = list_gravity_conversations(
                brain_dir,
                include_all=args.all,
                runs_jsonl_paths=_discover_runs_jsonl(ws_path),
            )
            if not convs:
                return _emit_error(args, f"Aucune session Gravity trouvée dans {brain_dir}.")
            cid = convs[0]["conversation_id"]
            if not label:
                label = f"session-{cid[:8]}"
        elif args.json:
            return _emit_error(args, "Identifiant de conversation ou --latest requis avec --json.")
        else:
            try:
                cid, _title = _pick_conversation_interactively(brain_dir, args.all, ws_path)
            except (EOFError, KeyboardInterrupt):
                print("\nAnnulé.", file=sys.stderr)
                return 1
            except Exception as exc:
                return _emit_error(args, str(exc))
            if not label:
                label = input(f"Label de la session [session-{cid[:8]}] : ").strip()
            if not note:
                note = input("Note courte (optionnel) : ").strip()
    else:
        try:
            cid = resolve_conversation_id_in_brain(cid, brain_dir)
        except (ValueError, FileNotFoundError) as exc:
            return _emit_error(args, str(exc))

    explicit_label = label
    if not label:
        label = f"session-{cid[:8]}"

    project = ws_path.name if ws_path else ""
    gravity_profile = read_gravity_profile_summary(ws_path)
    use_gravity_win = bool(args.gravity_window and not args.full)
    caller_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    self_archiving = bool(getattr(args, "self_archiving", False)) or bool(caller_cid and caller_cid == cid)
    session_mode = "continuous" if getattr(args, "continuous", False) else None

    try:
        metrics = collect_run_metrics(
            root_id=cid,
            brain_dir=brain_dir,
            pricing_catalog_path=catalog_path,
            pricing_profile=args.profile,
            label=label,
            gravity_window=use_gravity_win,
            full_conversation=bool(args.full),
            project=project,
            gravity_profile=gravity_profile,
            store_dir=store_dir,
            self_archiving=self_archiving,
            session_mode=session_mode,
        )
        saved_rec, _ = record_session_metrics(
            metrics,
            store_dir=store_dir,
            history_path=history_path,
            label=explicit_label if args.update_sealed else label,
            note=note,
            summary_only=args.summary_only,
            force=bool(args.force),
            update_sealed=bool(args.update_sealed),
            self_archiving=self_archiving,
            session_mode=session_mode,
        )
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        return _emit_error(args, str(exc))

    if args.json:
        _emit_json(
            {
                "ok": True,
                "conversation_id": cid,
                "already_archived": bool(saved_rec.get("already_archived")),
                "record": saved_rec,
            }
        )
        return 0
    _print_archived_summary(saved_rec, cid, store_dir, summary_only=args.summary_only)
    return 0


def _cmd_archive(args: argparse.Namespace) -> int:
    from_step: Optional[int] = getattr(args, "from_step", None)
    if from_step is not None:
        if from_step < 0:
            return _emit_error(args, "--from-step doit être >= 0.")
        if bool(args.full):
            return _emit_error(args, "--from-step est incompatible avec --full.")

    store_dir, history_path = resolve_store_paths(args.history, args.store)
    ws_path: Optional[Path] = args.workspace.expanduser().resolve() if args.workspace else None
    brain_dir = args.brain_dir.expanduser()
    catalog_path = args.catalog.expanduser()

    project = ws_path.name if ws_path else ""
    gravity_profile = read_gravity_profile_summary(ws_path)
    use_gravity_win = not bool(args.full)
    caller_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()

    try:
        resolved_cid = resolve_conversation_id_in_brain(args.target, brain_dir)
        self_archiving = bool(getattr(args, "self_archiving", False)) or bool(
            caller_cid and caller_cid == resolved_cid
        )
        saved_rec, _, metrics = archive_conversation(
            resolved_cid,
            store_dir=store_dir,
            history_path=history_path,
            brain_dir=brain_dir,
            catalog_path=catalog_path,
            label=(args.label or "").strip(),
            note=(args.note or "").strip(),
            pricing_profile=args.profile,
            gravity_window=use_gravity_win,
            full_conversation=bool(args.full),
            from_step=from_step,
            project=project,
            gravity_profile=gravity_profile,
            summary_only=args.summary_only,
            force=bool(args.force),
            update_sealed=bool(args.update_sealed),
            self_archiving=self_archiving,
            session_mode="continuous" if getattr(args, "continuous", False) else None,
        )
    except (FileNotFoundError, ValueError) as exc:
        return _emit_error(args, str(exc))

    if args.json:
        _emit_json(
            {
                "ok": True,
                "conversation_id": metrics["root_conversation_id"],
                "already_archived": bool(saved_rec.get("already_archived")),
                "record": saved_rec,
            }
        )
        return 0
    _print_archived_summary(
        saved_rec,
        metrics["root_conversation_id"],
        store_dir,
        summary_only=args.summary_only,
    )
    return 0


def _cmd_pending(args: argparse.Namespace) -> int:
    store_dir, history_path = resolve_store_paths(args.history, args.store)
    brain_dir = args.brain_dir.expanduser()
    pending = list_pending_sessions(
        brain_dir,
        history_path,
        store_dir=store_dir,
        include_noise=bool(args.all),
    )
    if args.json:
        _emit_json(pending)
    else:
        print(render_pending_table(pending))
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    store_dir, history_path = resolve_store_paths(args.history, args.store)
    if args.regen:
        with history_lock(history_path):
            records = load_history(history_path)
            regenerate_views(store_dir, records)
    else:
        records = load_history(history_path)
    if args.json:
        _emit_json({"ok": True, "count": len(records), "records": records})
    else:
        print(render_terminal_table(records))
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    store_dir, history_path = resolve_store_paths(args.history, args.store)
    brain_dir = args.brain_dir.expanduser()
    catalog_path = args.catalog.expanduser()
    try:
        active_captures = load_active_captures(store_dir)
        records = load_history_cached(history_path)
        active_match = resolve_active_capture_target(
            args.target,
            active_captures=active_captures,
            records=records,
        )
        if active_match is not None:
            cid, cap = active_match
            if not (brain_dir / cid).is_dir():
                raise FileNotFoundError(f"Conversation introuvable : {cid} dans {brain_dir}")
            eff_full = bool(cap.get("full_conversation") is True)
            eff_from_step: Optional[int] = None
            if not eff_full:
                if isinstance(cap.get("from_step"), int) and not isinstance(cap.get("from_step"), bool):
                    eff_from_step = cap["from_step"]
                elif isinstance(cap.get("start_step"), int) and not isinstance(cap.get("start_step"), bool):
                    eff_from_step = cap["start_step"]
            cap_label = str(cap.get("label") or "").strip()
            metrics = collect_run_metrics(
                root_id=cid,
                brain_dir=brain_dir,
                pricing_catalog_path=catalog_path,
                pricing_profile=args.profile,
                label=cap_label,
                gravity_window=not eff_full,
                full_conversation=eff_full,
                from_step=eff_from_step if not eff_full else None,
                project=str(cap.get("project") or "").strip(),
                store_dir=store_dir,
                session_mode=cap.get("session_mode"),
            )
            slug = slugify_label(cap_label, f"session-{cid[:8]}")
        else:
            metrics, slug = load_session_for_inspect(
                args.target,
                store_dir=store_dir,
                history_path=history_path,
                brain_dir=brain_dir,
                catalog_path=catalog_path,
                pricing_profile=args.profile,
            )
    except (ValueError, FileNotFoundError) as exc:
        return _emit_error(args, str(exc))
    if args.json:
        _emit_json({"ok": True, "slug": slug, "metrics": metrics})
    else:
        print(render_inspect_text(metrics))
    return 0


def _cmd_remove(args: argparse.Namespace) -> int:
    store_dir, history_path = resolve_store_paths(args.history, args.store)
    try:
        removed_rec, remaining = apply_remove(
            args.target,
            store_dir=store_dir,
            history_path=history_path,
            purge_reports=args.purge_reports,
            purge_state=args.purge_state,
            if_exists=args.if_exists,
        )
    except (KeyError, ValueError) as exc:
        return _emit_error(args, str(exc))
    if args.json:
        _emit_json(
            {
                "ok": True,
                "removed": removed_rec,
                "remaining": remaining,
                "already_absent": bool(removed_rec.get("already_absent", False)),
                "cleaned_sources": removed_rec.get("cleaned_sources") or {},
            }
        )
    else:
        if removed_rec.get("already_absent"):
            print(f"[INFO] Session déjà absente ({remaining} restante(s)).")
        else:
            print(f"[OK] Session supprimée ({remaining} restante(s)).")
    return 0


def _cmd_update_meta(args: argparse.Namespace) -> int:
    store_dir, history_path = resolve_store_paths(args.history, args.store)
    try:
        updated_rec, _ = update_session_metadata(
            args.target,
            store_dir=store_dir,
            history_path=history_path,
            label=args.label,
            project=args.project,
            note=args.note,
        )
    except (KeyError, ValueError) as exc:
        return _emit_error(args, str(exc))
    if args.json:
        _emit_json({"ok": True, "record": updated_rec})
    else:
        print(f"[OK] Métadonnées mises à jour : {updated_rec.get('label')}")
    return 0


def _resolve_target_cid(target: str, brain_dir: Path, known_ids: Optional[List[str]] = None) -> str:
    raw = str(target or "").strip()
    if not raw:
        raise ValueError("Identifiant de conversation vide.")
    if brain_dir.is_dir():
        try:
            return resolve_conversation_id_in_brain(raw, brain_dir)
        except FileNotFoundError:
            pass
    if known_ids:
        if raw in known_ids:
            return raw
        pref = [k for k in known_ids if k.startswith(raw)]
        if len(pref) == 1:
            return pref[0]
        if len(pref) > 1:
            raise ValueError(f"Préfixe ambigu ({len(pref)} correspondances) : {raw!r}")
    return raw


def _cmd_ignore(args: argparse.Namespace) -> int:
    store_dir, _ = resolve_store_paths(args.history, args.store)
    brain_dir = args.brain_dir.expanduser()
    try:
        cid = _resolve_target_cid(args.target, brain_dir)
        entry = ignore_session(cid, reason=args.reason, store_dir=store_dir)
    except ValueError as exc:
        return _emit_error(args, str(exc))
    if args.json:
        _emit_json({"ok": True, "conversation_id": cid, "ignored": entry})
    else:
        print(f"[OK] Session masquée : {cid[:8]}")
    return 0


def _cmd_unignore(args: argparse.Namespace) -> int:
    store_dir, _ = resolve_store_paths(args.history, args.store)
    brain_dir = args.brain_dir.expanduser()
    try:
        ignored_ids = list(load_ignored_sessions(store_dir).keys())
        cid = _resolve_target_cid(args.target, brain_dir, known_ids=ignored_ids)
        removed = unignore_session(cid, store_dir=store_dir)
    except ValueError as exc:
        return _emit_error(args, str(exc))
    if args.json:
        _emit_json({"ok": True, "conversation_id": cid, "removed": bool(removed)})
    else:
        print(f"[OK] Session restaurée : {cid[:8]}" if removed else f"[INFO] Session non ignorée : {cid[:8]}")
    return 0


def _cmd_purge(args: argparse.Namespace) -> int:
    if not getattr(args, "confirm", False):
        return _emit_error(args, "Confirmation requise : passez --confirm ou --yes pour exécuter la purge.")
    ws_clean = str(getattr(args, "workspace", "") or "").strip()
    if ws_clean and str(args.scope or "").strip().lower() != "workspace":
        return _emit_error(args, f"--workspace requiert --scope workspace (reçu --scope {args.scope!r}).")
    store_dir, history_path = resolve_store_paths(args.history, args.store)
    brain_dir = args.brain_dir.expanduser()
    try:
        res = apply_purge(
            args.scope,
            store_dir=store_dir,
            brain_dir=brain_dir,
            history_path=history_path,
            workspace=ws_clean,
        )
    except ValueError as exc:
        return _emit_error(args, str(exc))
    if args.json:
        _emit_json({"ok": True, "action": "purge", **res})
        return 0
    counts = res.get("counts") or {}
    print(
        f"[OK] Purge '{res['scope']}' effectuée : "
        f"history={counts.get('history_records', 0)}, reports={counts.get('reports', 0)}, "
        f"signals={counts.get('signals', 0)}, captures={counts.get('active_captures', 0)}, "
        f"ignored={counts.get('ignored', 0)}, meta={counts.get('session_meta', 0)}."
    )
    if res.get("cleared_before"):
        print(f"     Watermark : {res['cleared_before']}")
    return 0


def _cmd_reopen(args: argparse.Namespace) -> int:
    store_dir, history_path = resolve_store_paths(args.history, args.store)
    session_mode = "continuous" if getattr(args, "continuous", False) else None
    try:
        res = reopen_session_metrics(args.target, store_dir=store_dir, history_path=history_path, session_mode=session_mode)
    except (KeyError, ValueError) as exc:
        return _emit_error(args, str(exc))
    if args.json:
        _emit_json({"ok": True, "action": "reopen", **res})
    else:
        lbl = res.get("label") or res["conversation_id"][:8]
        print(f"[OK] Session rouverte : {lbl} ({res['conversation_id'][:8]}) | mode={res['session_mode']} | full={res['full_conversation']} | from_step={res['from_step']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    json_root = argparse.ArgumentParser(add_help=False)
    json_root.add_argument("--json", action="store_true", default=False, help="Sortie structurée au format JSON.")
    json_parent = argparse.ArgumentParser(add_help=False)
    json_parent.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Sortie structurée au format JSON.")
    mode_parent = argparse.ArgumentParser(add_help=False)
    mode_parent.add_argument("--continuous", "--no-phases", dest="continuous", action="store_true", help="Persiste session_mode='continuous' (sans phases séquentielles forcées).")

    parser = argparse.ArgumentParser(
        prog="cli.py",
        parents=[json_root],
        description="Outil CLI de collecte, d'historisation et d'analyse des métriques de sessions Gravity.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", parents=[json_parent, mode_parent], help="Démarre ou réinitialise une capture active pour une conversation.")
    p_start.add_argument("cid", help="UUID ou préfixe unique de la conversation.")
    p_start.add_argument("-l", "--label", default="", help="Label lisible de la capture.")
    p_start.add_argument("--step", type=int, default=None, help="Step de départ explicite (défaut: max(step_index)+1 du transcript).")
    p_start.add_argument("--workspace", type=Path, default=None, help="Workspace projet pour enregistrer le nom du projet.")
    p_start.add_argument("--brain-dir", type=Path, default=default_brain_dir(), help="Répertoire des conversations.")
    p_start.add_argument("--store", type=Path, default=None, help="Dossier centralisé (défaut: $GRAVITY_METRICS_HOME > $GRAVITY_HOME/metrics > ~/.gemini/gravity/metrics).")
    p_start.add_argument("--history", type=Path, default=None, help="Chemin explicite vers history.jsonl.")
    p_start.set_defaults(func=_cmd_start)

    p_add = sub.add_parser("add", parents=[json_parent, mode_parent], help="Ajoute et enregistre une session Gravity dans l'historique.")
    p_add.add_argument("conversation_id", nargs="?", default=None, help="UUID (ou préfixe) de la conversation (optionnel).")
    p_add.add_argument("-l", "--label", default="", help="Label lisible de la session.")
    p_add.add_argument("-n", "--note", default="", help="Note libre sur le changement testé.")
    p_add.add_argument("--latest", action="store_true", help="Sélectionne automatiquement la session Gravity la plus récente.")
    p_add.add_argument("--all", action="store_true", help="Inclut aussi les conversations hors Gravity dans le menu.")
    p_add.add_argument("--gravity-window", action="store_true", help="Mesure uniquement la fenêtre [début /gravity* → avant /gravity-metrics].")
    p_add.add_argument("--full", action="store_true", help="Mesure l'ensemble de la conversation.")
    p_add.add_argument("--workspace", type=Path, default=None, help="Workspace projet pour lire (en lecture seule) nom et profil Gravity.")
    p_add.add_argument("--profile", default="2026_nov_standard", help="Profil tarifaire (défaut: 2026_nov_standard).")
    p_add.add_argument("--brain-dir", type=Path, default=default_brain_dir(), help="Répertoire des conversations.")
    p_add.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH, help="Catalogue tarifaire JSON.")
    p_add.add_argument("--store", type=Path, default=None, help="Dossier centralisé (défaut: $GRAVITY_METRICS_HOME > $GRAVITY_HOME/metrics > ~/.gemini/gravity/metrics).")
    p_add.add_argument("--history", type=Path, default=None, help="Chemin explicite vers history.jsonl.")
    p_add.add_argument("--summary-only", action="store_true", help="N'écrit que dans l'historique global (sans fichiers reports/).")
    p_add.add_argument("--update", "--update-sealed", dest="update_sealed", action="store_true", help="Met à jour une fenêtre déjà enregistrée.")
    p_add.add_argument("--force", action="store_true", help="Autorise l'écrasement d'un enregistrement existant.")
    p_add.add_argument("--self-recording", "--self-archiving", dest="self_archiving", action="store_true", help="Indique un auto-enregistrement depuis la session racine active (clean_termination=True).")
    p_add.set_defaults(func=_cmd_add)

    p_arch = sub.add_parser("record", aliases=["archive"], parents=[json_parent, mode_parent], help="Analyse et enregistre a posteriori une session Gravity par UUID ou préfixe.")
    p_arch.add_argument("target", help="UUID ou préfixe unique de la conversation.")
    p_arch.add_argument("-l", "--label", default="", help="Label lisible de la session (auto-généré si omis).")
    p_arch.add_argument("-n", "--note", default="", help="Note libre sur le changement testé.")
    p_arch.add_argument("--gravity-window", action="store_true", default=True, help="Mesure la fenêtre Gravity (défaut).")
    p_arch.add_argument("--full", action="store_true", help="Mesure l'ensemble de la conversation.")
    p_arch.add_argument("--from-step", type=int, default=None, help="Borne inférieure explicite de step_index (>= 0, incompatible avec --full).")
    p_arch.add_argument("--workspace", type=Path, default=None, help="Workspace projet pour lire nom et profil Gravity.")
    p_arch.add_argument("--profile", default="2026_nov_standard", help="Profil tarifaire.")
    p_arch.add_argument("--brain-dir", type=Path, default=default_brain_dir(), help="Répertoire des conversations.")
    p_arch.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH, help="Catalogue tarifaire JSON.")
    p_arch.add_argument("--store", type=Path, default=None, help="Dossier centralisé.")
    p_arch.add_argument("--history", type=Path, default=None, help="Chemin explicite vers history.jsonl.")
    p_arch.add_argument("--summary-only", action="store_true", help="N'écrit que dans l'historique global.")
    p_arch.add_argument("--update", "--update-sealed", dest="update_sealed", action="store_true", help="Met à jour une fenêtre déjà enregistrée.")
    p_arch.add_argument("--force", action="store_true", help="Autorise le ré-enregistrement d'une session existante.")
    p_arch.add_argument("--self-recording", "--self-archiving", dest="self_archiving", action="store_true", help="Indique un auto-enregistrement depuis la session racine active (clean_termination=True).")
    p_arch.set_defaults(func=_cmd_archive)

    p_pend = sub.add_parser("pending", parents=[json_parent], help="Liste les sessions Gravity racines non encore enregistrées (zéro écriture).")
    p_pend.add_argument("--brain-dir", type=Path, default=default_brain_dir(), help="Répertoire des conversations.")
    p_pend.add_argument("--store", type=Path, default=None, help="Dossier centralisé.")
    p_pend.add_argument("--history", type=Path, default=None, help="Chemin explicite vers history.jsonl.")
    p_pend.add_argument("--all", action="store_true", help="Inclut aussi les sessions consultatives sans outil de travail.")
    p_pend.set_defaults(func=_cmd_pending)

    p_list = sub.add_parser("list", parents=[json_parent], help="Affiche la liste historique des sessions enregistrées.")
    p_list.add_argument("--store", type=Path, default=None, help="Dossier centralisé (défaut: $GRAVITY_METRICS_HOME > $GRAVITY_HOME/metrics > ~/.gemini/gravity/metrics).")
    p_list.add_argument("--history", type=Path, default=None, help="Chemin explicite vers history.jsonl.")
    p_list.add_argument("--regen", action="store_true", help="Régénère METRICS.md.")
    p_list.set_defaults(func=_cmd_list)

    p_insp = sub.add_parser("inspect", parents=[json_parent], help="Affiche le détail complet d'une session.")
    p_insp.add_argument("target", help="Label ou UUID (ou préfixe d'UUID) de la session.")
    p_insp.add_argument("--profile", default="2026_nov_standard", help="Profil tarifaire.")
    p_insp.add_argument("--brain-dir", type=Path, default=default_brain_dir(), help="Répertoire des conversations.")
    p_insp.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH, help="Catalogue tarifaire JSON.")
    p_insp.add_argument("--store", type=Path, default=None, help="Dossier centralisé (défaut: $GRAVITY_METRICS_HOME > $GRAVITY_HOME/metrics > ~/.gemini/gravity/metrics).")
    p_insp.add_argument("--history", type=Path, default=None, help="Chemin explicite vers history.jsonl.")
    p_insp.set_defaults(func=_cmd_inspect)

    p_rm = sub.add_parser("remove", parents=[json_parent], help="Retire une session de l'historique.")
    p_rm.add_argument("target", help="Label ou UUID (ou préfixe) de la session.")
    p_rm.add_argument("--store", type=Path, default=None, help="Dossier centralisé (défaut: $GRAVITY_METRICS_HOME > $GRAVITY_HOME/metrics > ~/.gemini/gravity/metrics).")
    p_rm.add_argument("--history", type=Path, default=None, help="Chemin explicite vers history.jsonl.")
    p_rm.add_argument("--purge-reports", "--purge-details", dest="purge_reports", action="store_true", help="Supprime aussi les rapports détaillés dans reports/.")
    p_rm.add_argument("--purge-state", action="store_true", help="Purge aussi les états lifecycle orphelins (active_captures, ignored, session_meta).")
    p_rm.add_argument("--if-exists", action="store_true", help="Ne lève pas d'erreur si la session est déjà absente (idempotent).")
    p_rm.set_defaults(func=_cmd_remove)

    p_reopen = sub.add_parser("reopen", parents=[json_parent, mode_parent], help="Rouvre une session archivée en capture active.")
    p_reopen.add_argument("target", help="Label, detail_slug, UUID ou préfixe unique de la session.")
    p_reopen.add_argument("--store", type=Path, default=None, help="Dossier centralisé.")
    p_reopen.add_argument("--history", type=Path, default=None, help="Chemin explicite vers history.jsonl.")
    p_reopen.set_defaults(func=_cmd_reopen)

    p_meta = sub.add_parser("update-meta", parents=[json_parent], help="Met à jour label, projet ou note d'une session enregistrée.")
    p_meta.add_argument("target", help="Label ou UUID (ou préfixe) de la session.")
    p_meta.add_argument("-l", "--label", default=None, help="Nouveau label.")
    p_meta.add_argument("-p", "--project", default=None, help="Nouveau projet.")
    p_meta.add_argument("-n", "--note", default=None, help="Nouvelle note.")
    p_meta.add_argument("--store", type=Path, default=None, help="Dossier centralisé.")
    p_meta.add_argument("--history", type=Path, default=None, help="Chemin explicite vers history.jsonl.")
    p_meta.set_defaults(func=_cmd_update_meta)

    p_ign = sub.add_parser("ignore", parents=[json_parent], help="Masque une session en attente dans ignored.json.")
    p_ign.add_argument("target", help="UUID ou préfixe unique de la conversation.")
    p_ign.add_argument("-r", "--reason", default="", help="Raison du masquage.")
    p_ign.add_argument("--brain-dir", type=Path, default=default_brain_dir(), help="Répertoire des conversations.")
    p_ign.add_argument("--store", type=Path, default=None, help="Dossier centralisé.")
    p_ign.add_argument("--history", type=Path, default=None, help="Chemin explicite vers history.jsonl.")
    p_ign.set_defaults(func=_cmd_ignore)

    p_unign = sub.add_parser("unignore", parents=[json_parent], help="Restaure une session masquée depuis ignored.json.")
    p_unign.add_argument("target", help="UUID ou préfixe unique de la conversation.")
    p_unign.add_argument("--brain-dir", type=Path, default=default_brain_dir(), help="Répertoire des conversations.")
    p_unign.add_argument("--store", type=Path, default=None, help="Dossier centralisé.")
    p_unign.add_argument("--history", type=Path, default=None, help="Chemin explicite vers history.jsonl.")
    p_unign.set_defaults(func=_cmd_unignore)

    p_purge = sub.add_parser("purge", parents=[json_parent], help="Purge atomiquement les données métriques ciblées avec watermark anti-résurrection.")
    p_purge.add_argument("--scope", choices=PURGE_SCOPES, default="all", help="Portée de purge : history, pending, ignored, workspace ou all (défaut).")
    p_purge.add_argument("--workspace", default="", help="Nom du workspace ciblé (requis avec --scope workspace).")
    p_purge.add_argument("--confirm", "--yes", "-y", dest="confirm", action="store_true", help="Confirme explicitement la purge (requis).")
    p_purge.add_argument("--brain-dir", type=Path, default=default_brain_dir(), help="Répertoire des conversations.")
    p_purge.add_argument("--store", type=Path, default=None, help="Dossier centralisé.")
    p_purge.add_argument("--history", type=Path, default=None, help="Chemin explicite vers history.jsonl.")
    p_purge.set_defaults(func=_cmd_purge)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
