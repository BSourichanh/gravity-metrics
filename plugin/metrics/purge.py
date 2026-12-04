#!/usr/bin/env python3
"""Primitives de purge ciblée, signaux session-metrics et régénération atomique du store (100 % stdlib)."""

import importlib
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

_atomic_io = importlib.import_module("_shared.atomic_io")
_file_lock = importlib.import_module("_shared.file_lock")
_path_safety = importlib.import_module("_shared.path_safety")
_signal_bus = importlib.import_module("_shared.signal_bus")

from .history import history_lock, load_history, save_history
from .lifecycle import (
    clear_active_captures,
    clear_ignored_sessions,
    clear_session_meta,
    load_ignored_sessions,
    load_purge_state,
    load_session_meta,
    pop_active_capture,
    prune_active_captures,
    record_suppressed_cids,
    remove_session_meta,
    save_purge_state,
)
from .markdown_report import render_metrics_markdown
from .pricing import default_brain_dir, default_store_dir
from .prompt_classifier import slugify_label
from .transcript_index import _get_transcript_index

PURGE_SCOPES = ("history", "pending", "ignored", "workspace", "all")
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _normalize_signal_slug(project: str) -> str:
    raw = str(project or "").strip() or "global"
    return re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-") or "default"


def _resolve_signal_gravity_home(store_dir: Path) -> Optional[Path]:
    if os.environ.get("GRAVITY_HOME", "").strip():
        return None
    resolved_store = Path(store_dir).expanduser().resolve()
    return resolved_store.parent if resolved_store.name == "metrics" else resolved_store


def _safe_float(val: Any) -> float:
    if isinstance(val, bool) or val is None:
        return 0.0
    try:
        num = float(val)
        return num if math.isfinite(num) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _safe_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def _publish_session_metrics_signal(store_dir: Path, records: List[Dict[str, Any]], rec: Dict[str, Any]) -> None:
    """Émet le signal `signal_v1` (`session-metrics`) via `_shared.signal_bus` (`SPI-3`)."""
    slug = _normalize_signal_slug(str(rec.get("project") or ""))
    matched = [
        (str(r.get("ended_at") or r.get("archived_at") or r.get("added_at") or r.get("timestamp") or ""), idx, r)
        for idx, r in enumerate(records)
        if isinstance(r, dict)
        and str(r.get("status") or "archived").strip().lower() == "archived"
        and _normalize_signal_slug(str(r.get("project") or "")) == slug
    ]
    matched.sort(key=lambda item: (item[0], item[1]))
    window_limit = 5
    selected = [item[2] for item in matched[-window_limit:]] or [rec]
    sample_count = len(selected)
    total_cost = sum(max(0.0, _safe_float(r.get("cost_usd"))) for r in selected)
    total_out_cost = sum(max(0.0, _safe_float(r.get("cost_output_usd"))) for r in selected)
    out_ratio = round(max(0.0, min(1.0, total_out_cost / total_cost)), 4) if total_cost > 0.0 else 0.0
    payload = {
        "avg_error_rate_pct": round(sum(max(0.0, _safe_float(r.get("error_rate_pct"))) for r in selected) / sample_count, 2),
        "avg_cache_hit_rate_pct": round(sum(max(0.0, _safe_float(r.get("cache_hit_rate_pct"))) for r in selected) / sample_count, 2),
        "max_context_tokens": max(max(0, _safe_int(r.get("max_context_tokens"))) for r in selected),
        "recent_duplicate_spawns": sum(max(0, _safe_int(r.get("duplicate_spawns"))) for r in selected),
        "recent_rewind_calls": sum(max(0, _safe_int(r.get("rewind_calls"))) for r in selected),
        "recent_interrupted_agents": sum(max(0, _safe_int(r.get("interrupted_agents"))) for r in selected),
        "recent_bridge_sessions": 0,
        "high_output_cost_ratio": out_ratio,
    }
    _signal_bus.publish_signal(
        "session-metrics", slug, "metrics", payload,
        sample_count=sample_count, window_size=window_limit,
        gravity_home=_resolve_signal_gravity_home(store_dir),
    )


def resolve_store_paths(history_path: Optional[Path] = None, store_dir: Optional[Path] = None) -> Tuple[Path, Path]:
    """Résout `(store_dir, history_path)` en gardant la rétrocompatibilité avec `--history`."""
    if store_dir is not None:
        s_dir = Path(store_dir).expanduser()
        h_path = Path(history_path).expanduser() if history_path is not None else (s_dir / "data" / "history.jsonl")
        return s_dir, h_path
    if history_path is not None:
        h_path = Path(history_path).expanduser()
        s_dir = h_path.parent.parent if h_path.parent.name == "data" else h_path.parent
        return s_dir, h_path
    s_dir = default_store_dir()
    return s_dir, s_dir / "data" / "history.jsonl"


def regenerate_views(store_dir: Path, records: List[Dict[str, Any]]) -> Path:
    """Régénère atomiquement METRICS.md dans `store_dir`."""
    _atomic_io.write_text_atomic(store_dir / "METRICS.md", render_metrics_markdown(records))
    return store_dir


def _purge_all_reports(store_dir: Path) -> int:
    """Supprime les fichiers `reports/*.{json,md,html}` sous confinement strict `_path_safety`."""
    reports_dir = store_dir / "reports"
    if not reports_dir.exists() or _path_safety.is_symlink_or_junction(reports_dir) or not reports_dir.is_dir():
        return 0
    removed = 0
    for entry in sorted(reports_dir.iterdir(), key=lambda p: p.name):
        if _path_safety.is_symlink_or_junction(entry):
            continue
        if (
            entry.is_file()
            and entry.suffix.lower() in (".json", ".md", ".html")
            and _path_safety.is_within_root(reports_dir, entry)
        ):
            entry.unlink()
            removed += 1
    return removed


def _purge_session_signals(store_dir: Path, slug: Optional[str] = None) -> int:
    """Supprime sous verrou et confinement anti-symlink les signaux `session-metrics/*.json`."""
    signals_dir = _signal_bus.resolve_signals_dir(_resolve_signal_gravity_home(store_dir))
    topic_dir = signals_dir / "session-metrics"
    _path_safety.ensure_no_symlink_or_junction_under(signals_dir, topic_dir)
    if not topic_dir.exists() or not topic_dir.is_dir():
        return 0

    targets: List[Tuple[str, Path]] = []
    if slug is not None:
        clean_slug = _signal_bus.validate_signal_slug(slug, kind="slug")
        target = topic_dir / f"{clean_slug}.json"
        _path_safety.ensure_no_symlink_or_junction_under(topic_dir, target)
        if target.is_file():
            targets.append((clean_slug, target))
    else:
        for entry in sorted(topic_dir.iterdir(), key=lambda p: p.name):
            if _path_safety.is_symlink_or_junction(entry):
                continue
            if (
                entry.is_file()
                and entry.suffix == ".json"
                and _signal_bus.SLUG_RE.match(entry.stem)
                and _path_safety.is_within_root(topic_dir, entry)
            ):
                targets.append((entry.stem, entry))

    removed = 0
    for stem, target in targets:
        lock_path = topic_dir / f".{stem}.lock"
        _path_safety.ensure_no_symlink_or_junction_under(topic_dir, lock_path)
        with _file_lock.exclusive_file_lock(lock_path):
            if (
                _path_safety.is_within_root(topic_dir, target)
                and not _path_safety.is_symlink_or_junction(target)
                and target.is_file()
            ):
                target.unlink()
                removed += 1
    return removed


def _refresh_or_remove_project_signal(store_dir: Path, records: List[Dict[str, Any]], project: str) -> str:
    """Republie le signal projet s'il reste des sessions archivées, sinon supprime le fichier signal."""
    slug = _normalize_signal_slug(project)
    remaining = [
        r for r in records
        if isinstance(r, dict)
        and str(r.get("status") or "archived").strip().lower() == "archived"
        and _normalize_signal_slug(str(r.get("project") or "")) == slug
    ]
    if remaining:
        _publish_session_metrics_signal(store_dir, records, remaining[-1])
        return "refreshed"
    removed = _purge_session_signals(store_dir, slug=slug)
    return "removed" if removed else "none"


def _is_active_capture_running(brain_dir: Path, cid: str) -> bool:
    """Retourne True uniquement si `brain_dir/<cid>` existe et `last_status == 'RUNNING'`."""
    conv_dir = brain_dir / cid
    if not conv_dir.is_dir() or _path_safety.is_symlink_or_junction(conv_dir):
        return False
    tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    if _path_safety.is_symlink_or_junction(tpath) or not tpath.is_file():
        return False
    tx = _get_transcript_index(tpath)
    return next((str(e["status"]) for e in reversed(tx.get("entries") or []) if e.get("status")), "") == "RUNNING"


def _resolve_record_workspace(rec: Dict[str, Any], session_meta: Dict[str, Dict[str, Any]]) -> str:
    ws = str(rec.get("workspace") or "").strip()
    if ws:
        return ws
    cid = str(rec.get("conversation_id") or "").strip()
    cwd = str(rec.get("cwd") or (session_meta.get(cid) or {}).get("cwd") or "").strip()
    if cwd:
        name = Path(cwd).name.strip()
        if name:
            return name
    return str(rec.get("project") or "").strip()


def _purge_record_reports(store_dir: Path, rec: Dict[str, Any]) -> int:
    """Supprime les rapports `reports/<slug>.{json,md,html}` d'un record sous confinement strict."""
    raw_slug = str(rec.get("detail_slug") or "").strip()
    if raw_slug:
        if not _SAFE_SLUG_RE.match(raw_slug) or ".." in raw_slug:
            return 0
        slug = raw_slug
    else:
        raw_lbl = str(rec.get("label") or "").strip()
        cid_prefix = re.sub(r"[^A-Za-z0-9._-]+", "", str(rec.get("conversation_id") or ""))[:8]
        fallback = f"session-{cid_prefix}" if cid_prefix else ""
        slug = slugify_label(raw_lbl, fallback) if (raw_lbl or fallback) else ""
    if not slug or not _SAFE_SLUG_RE.match(slug) or ".." in slug:
        return 0
    reports_dir = store_dir / "reports"
    if not reports_dir.is_dir() or _path_safety.is_symlink_or_junction(reports_dir):
        return 0
    removed = 0
    for ext in (".json", ".md", ".html"):
        fpath = reports_dir / f"{slug}{ext}"
        if (
            _path_safety.is_within_root(reports_dir, fpath)
            and not _path_safety.is_symlink_or_junction(fpath)
            and fpath.is_file()
        ):
            fpath.unlink()
            removed += 1
    return removed


def apply_purge(
    scope: str,
    *,
    store_dir: Optional[Path] = None,
    brain_dir: Optional[Path] = None,
    now_epoch: Optional[float] = None,
    history_path: Optional[Path] = None,
    workspace: str = "",
) -> Dict[str, Any]:
    """Purge atomiquement les données ciblées (`history`, `pending`, `ignored`, `workspace`, `all`)."""
    if not isinstance(scope, str):
        raise ValueError(f"Portée de purge invalide : {scope!r} (attendu: {', '.join(PURGE_SCOPES)}).")
    clean_scope = scope.strip().lower()
    if clean_scope not in PURGE_SCOPES:
        raise ValueError(f"Portée de purge invalide : {scope!r} (attendu: {', '.join(PURGE_SCOPES)}).")
    if workspace is not None and not isinstance(workspace, str):
        raise ValueError(f"Workspace invalide : {workspace!r}")
    ws_clean = (workspace or "").strip()
    if clean_scope == "workspace" and not ws_clean:
        raise ValueError("Paramètre workspace requis pour scope='workspace'.")

    if now_epoch is None:
        eff_now = time.time()
    elif isinstance(now_epoch, bool) or not isinstance(now_epoch, (int, float)) or not math.isfinite(float(now_epoch)):
        raise ValueError(f"Horodatage now_epoch invalide : {now_epoch!r}")
    else:
        eff_now = float(now_epoch)

    s_dir, h_path = resolve_store_paths(history_path=history_path, store_dir=store_dir)
    b_dir = Path(brain_dir).expanduser() if brain_dir is not None else default_brain_dir()
    counts = {
        "history_records": 0,
        "reports": 0,
        "signals": 0,
        "active_captures": 0,
        "ignored": 0,
        "session_meta": 0,
    }

    if clean_scope in ("history", "all"):
        counts["signals"] = _purge_session_signals(s_dir)
        counts["reports"] = _purge_all_reports(s_dir)
        with history_lock(h_path):
            records = load_history(h_path)
            counts["history_records"] = len(records)
            hist_cids = sorted(
                {str(r.get("conversation_id") or "").strip() for r in records if isinstance(r, dict) and str(r.get("conversation_id") or "").strip()}
            )
            save_history(h_path, [])
            regenerate_views(s_dir, [])
        if clean_scope == "history":
            state = record_suppressed_cids(hist_cids, epoch=eff_now, store_dir=s_dir) if hist_cids else load_purge_state(s_dir)
        else:
            counts["active_captures"] = clear_active_captures(store_dir=s_dir)
            counts["ignored"] = clear_ignored_sessions(store_dir=s_dir)
            counts["session_meta"] = clear_session_meta(store_dir=s_dir)
            state = save_purge_state(store_dir=s_dir, cleared_before_epoch=eff_now, suppressed_cids={})
    elif clean_scope == "workspace":
        ws_cf = ws_clean.casefold()
        with history_lock(h_path):
            records = load_history(h_path)
            session_meta = load_session_meta(s_dir)
            removed_recs: List[Dict[str, Any]] = []
            remaining: List[Dict[str, Any]] = []
            for r in records:
                if isinstance(r, dict) and _resolve_record_workspace(r, session_meta).strip().casefold() == ws_cf:
                    removed_recs.append(r)
                else:
                    remaining.append(r)
            counts["history_records"] = len(removed_recs)
            if removed_recs:
                for rec in removed_recs:
                    counts["reports"] += _purge_record_reports(s_dir, rec)
                save_history(h_path, remaining)
                regenerate_views(s_dir, remaining)
                seen_sig_slugs = set()
                for rec in removed_recs:
                    proj = str(rec.get("project") or "").strip()
                    sig_slug = _normalize_signal_slug(proj)
                    if sig_slug not in seen_sig_slugs:
                        seen_sig_slugs.add(sig_slug)
                        if _refresh_or_remove_project_signal(s_dir, remaining, proj) == "removed":
                            counts["signals"] += 1
                removed_cids = {
                    str(r.get("conversation_id") or "").strip()
                    for r in removed_recs
                    if str(r.get("conversation_id") or "").strip()
                }
                remaining_cids = {
                    str(r.get("conversation_id") or "").strip()
                    for r in remaining
                    if isinstance(r, dict) and str(r.get("conversation_id") or "").strip()
                }
                for cid in sorted(removed_cids - remaining_cids):
                    if pop_active_capture(cid, store_dir=s_dir) is not None:
                        counts["active_captures"] += 1
                    if remove_session_meta(cid, store_dir=s_dir):
                        counts["session_meta"] += 1
        state = load_purge_state(s_dir)
    elif clean_scope == "pending":
        counts["active_captures"] = prune_active_captures(
            lambda cid, _entry: _is_active_capture_running(b_dir, cid),
            store_dir=s_dir,
        )
        cur_state = load_purge_state(s_dir)
        pruned_sup = {k: v for k, v in cur_state["suppressed_cids"].items() if v > eff_now}
        state = save_purge_state(store_dir=s_dir, cleared_before_epoch=eff_now, suppressed_cids=pruned_sup)
    else:
        ignored_cids = sorted(load_ignored_sessions(s_dir).keys())
        state = record_suppressed_cids(ignored_cids, epoch=eff_now, store_dir=s_dir) if ignored_cids else load_purge_state(s_dir)
        counts["ignored"] = clear_ignored_sessions(store_dir=s_dir)

    result: Dict[str, Any] = {
        "scope": clean_scope,
        "cleared_before": state.get("cleared_before"),
        "cleared_before_epoch": state.get("cleared_before_epoch"),
        "suppressed_count": len(state.get("suppressed_cids") or {}),
        "counts": counts,
        "purge_state": state,
    }
    if clean_scope == "workspace":
        result["workspace"] = ws_clean
    return result
