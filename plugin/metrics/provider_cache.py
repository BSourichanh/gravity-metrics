#!/usr/bin/env python3
"""Cache LRU borné pour history.jsonl et résolution RO des captures actives (100 % stdlib)."""

from __future__ import annotations

from collections import OrderedDict
import importlib
import json
from pathlib import Path
import re
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

_path_safety = importlib.import_module("_shared.path_safety")

from .agent_tree import resolve_conversation_id_in_brain
from .diaulos_metrics import normalize_diaulos_record
from .lifecycle import load_active_captures, load_ignored_sessions, load_session_meta, normalize_session_mode
from .pricing import safe_int
from .prompt_classifier import slugify_label
from .transcript_index import _get_transcript_index

DEFAULT_HISTORY_CACHE_MAX_ENTRIES = 16
DEFAULT_MODEL_CACHE_MAX_ENTRIES = 64
_HEX_PREFIX_RE = re.compile(r"^[0-9a-fA-F]{8,}(?:-[0-9a-fA-F]{0,4}){0,4}$")

_cache_lock = threading.RLock()
_history_cache: "OrderedDict[Tuple[str, int, int, int], Tuple[List[Dict[str, Any]], List[str]]]" = OrderedDict()
_model_cache: "OrderedDict[Tuple[str, int, int, int], str]" = OrderedDict()
_cache_stats = {"hits": 0, "misses": 0}


def clear_history_cache() -> None:
    """Vide le cache LRU de history.jsonl et remet les compteurs à zéro."""
    with _cache_lock:
        _history_cache.clear()
        _model_cache.clear()
        _cache_stats["hits"] = _cache_stats["misses"] = 0


def history_cache_stats() -> Dict[str, int]:
    """Retourne un instantané des statistiques du cache LRU de history.jsonl."""
    with _cache_lock:
        return {"entries": len(_history_cache), "max_entries": DEFAULT_HISTORY_CACHE_MAX_ENTRIES, **_cache_stats}


def load_history_cached(
    history_path: Union[Path, str],
    warnings: Optional[List[str]] = None,
    *,
    max_entries: int = DEFAULT_HISTORY_CACHE_MAX_ENTRIES,
) -> List[Dict[str, Any]]:
    """Charge et normalise history.jsonl avec cache LRU borné `(resolved_path, st_ino, st_mtime_ns, st_size)`."""
    hpath = Path(history_path)
    if _path_safety.is_symlink_or_junction(hpath):
        if warnings is not None:
            warnings.append(f"Refused symlink or junction: {hpath.name}.")
        return []
    try:
        if not hpath.is_file():
            return []
        st = hpath.stat()
        key = (str(hpath.resolve()), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
    except OSError as exc:
        if warnings is not None:
            warnings.append(f"Failed to stat {hpath.name}: {exc}")
        return []

    with _cache_lock:
        if (cached := _history_cache.get(key)) is not None:
            _history_cache.move_to_end(key)
            _cache_stats["hits"] += 1
            if warnings is not None and cached[1]:
                warnings.extend(cached[1])
            return [dict(r) for r in cached[0]]
        _cache_stats["misses"] += 1

    try:
        text = hpath.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        if warnings is not None:
            warnings.append(f"Failed to read history.jsonl: {exc}")
        return []

    records, local_warnings, reports_dir = [], [], hpath.parent.parent / "reports"
    for idx, raw_line in enumerate(text.splitlines(), start=1):
        if not (line := raw_line.lstrip("\ufeff").strip()):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            local_warnings.append(f"Ignored corrupted JSONL line {idx} in history.jsonl.")
            continue
        if not isinstance(obj, dict) or not obj.get("conversation_id"):
            local_warnings.append(f"Ignored invalid history.jsonl record at line {idx}.")
            continue
        rec = dict(obj)
        rec["status"] = str(rec.get("status") or "archived")
        rec["session_mode"] = normalize_session_mode(rec.get("session_mode"))
        if rec.get("bridge_children_count") is None:
            rec["bridge_children_count"] = 0
        if not rec.get("detail_slug"):
            rec["detail_slug"] = slugify_label(str(rec.get("label") or ""), f"session-{str(rec['conversation_id'])[:8]}")
        normalize_diaulos_record(rec, reports_dir=reports_dir)
        records.append(rec)

    cap = max(1, int(max_entries))
    with _cache_lock:
        _history_cache[key] = ([dict(r) for r in records], list(local_warnings))
        _history_cache.move_to_end(key)
        while len(_history_cache) > cap:
            _history_cache.popitem(last=False)
    if warnings is not None and local_warnings:
        warnings.extend(local_warnings)
    return records


def resolve_target_record(records: Sequence[Dict[str, Any]], target: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Résout le record archivé le plus récent par `detail_slug`, `label`, `conversation_id` ou préfixe hex."""
    if not (clean := target.strip()):
        return None, "Target is required."
    rev, cf, low = list(reversed(records)), clean.casefold(), clean.lower()
    for rec in rev:
        if str(rec.get("detail_slug") or "") == clean or str(rec.get("label") or "").strip() == clean:
            return rec, None
    for rec in rev:
        if str(rec.get("detail_slug") or "").strip().casefold() == cf or str(rec.get("label") or "").strip().casefold() == cf:
            return rec, None
    for rec in rev:
        if str(rec.get("conversation_id") or "").strip().lower() == low:
            return rec, None
    if len(clean) >= 8 and _HEX_PREFIX_RE.match(clean):
        matches: Dict[str, Dict[str, Any]] = {}
        for rec in rev:
            if (rcid := str(rec.get("conversation_id") or "").strip()).lower().startswith(low):
                matches.setdefault(rcid, rec)
        if len(matches) == 1:
            return next(iter(matches.values())), None
        if len(matches) > 1:
            return None, f"Ambiguous conversation_id prefix {target!r}."
    return None, f"Session not found: {target!r}."


def resolve_cid_for_lifecycle(target: str, brain_dir: Path, m_home: Path) -> str:
    """Résout un `conversation_id` via `brain_dir`, `session_meta`, `active_captures` ou `ignored`."""
    if not (raw := str(target or "").strip()):
        raise ValueError("Conversation target is required.")
    if brain_dir.is_dir():
        try:
            return resolve_conversation_id_in_brain(raw, brain_dir)
        except FileNotFoundError:
            pass
    known = sorted(set(load_session_meta(m_home)) | set(load_active_captures(m_home)) | set(load_ignored_sessions(m_home)))
    if raw in known:
        return raw
    pref = [k for k in known if k.lower().startswith(raw.lower())]
    if len(pref) == 1:
        return pref[0]
    if len(pref) > 1:
        raise ValueError(f"Ambiguous conversation prefix: {raw!r}")
    return raw


def resolve_active_capture_target(
    target: str, *, active_captures: Dict[str, Dict[str, Any]], records: Sequence[Dict[str, Any]] = (),
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Résout une capture active par `conversation_id` ou label, sauf si un `detail_slug` archivé explicite est demandé."""
    clean = str(target or "").strip()
    if not clean or not active_captures or any(str(r.get("detail_slug") or "").strip() == clean for r in records):
        return None
    ordered = sorted(active_captures.items(), key=lambda kv: (str(kv[1].get("updated_at") or kv[1].get("started_at") or ""), kv[0]), reverse=True)
    low, cf = clean.lower(), clean.casefold()
    for cid, cap in ordered:
        if cid == clean or cid.lower() == low:
            return cid, dict(cap)
    for cid, cap in ordered:
        if str(cap.get("label") or "").strip() == clean:
            return cid, dict(cap)
    if any(str(r.get("detail_slug") or "").strip().casefold() == cf for r in records if r.get("detail_slug")):
        return None
    for cid, cap in ordered:
        if str(cap.get("label") or "").strip().casefold() == cf:
            return cid, dict(cap)
    if len(clean) >= 4:
        pref = [(cid, cap) for cid, cap in ordered if cid.lower().startswith(low)]
        if len(pref) == 1:
            return pref[0][0], dict(pref[0][1])
        if len(pref) > 1:
            raise ValueError(f"Plusieurs captures actives correspondent à {target!r} ; précisez l'identifiant complet.")
    return None


def _extract_last_model_cached(tpath: Path) -> str:
    if not tpath.is_file() or _path_safety.is_symlink_or_junction(tpath):
        return ""
    try:
        st = tpath.stat()
        key = (str(tpath.resolve()), int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return ""
    with _cache_lock:
        if key in _model_cache:
            _model_cache.move_to_end(key)
            return _model_cache[key]
    last_model = ""
    try:
        with tpath.open("r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                if '"PLANNER_RESPONSE"' not in raw:
                    continue
                try:
                    obj = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("type") == "PLANNER_RESPONSE":
                    pr = obj.get("plannerResponse") if isinstance(obj.get("plannerResponse"), dict) else {}
                    pm = pr.get("metadata") if isinstance(pr.get("metadata"), dict) else {}
                    m = obj.get("model") or obj.get("modelName") or pr.get("model") or pm.get("model")
                    if isinstance(m, str) and m.strip():
                        last_model = m.strip()
    except OSError:
        return ""
    with _cache_lock:
        _model_cache[key] = last_model
        _model_cache.move_to_end(key)
        while len(_model_cache) > DEFAULT_MODEL_CACHE_MAX_ENTRIES:
            _model_cache.popitem(last=False)
    return last_model


def build_active_sessions(
    *, active_captures: Dict[str, Dict[str, Any]], records: Sequence[Dict[str, Any]],
    session_meta: Dict[str, Dict[str, Any]], brain_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Construit la liste `active_sessions` enrichie sans double-compter les tranches déjà archivées."""
    archived_by_cid = {
        str(r.get("conversation_id") or "").strip(): r for r in records
        if str(r.get("conversation_id") or "").strip() and str(r.get("status") or "archived").strip().lower() == "archived"
    }
    sessions: List[Dict[str, Any]] = []
    brain_ok = brain_dir is not None and brain_dir.is_dir() and not _path_safety.is_symlink_or_junction(brain_dir)
    for cid, cap in active_captures.items():
        if not isinstance(cap, dict):
            continue
        meta, arch = session_meta.get(cid) or {}, archived_by_cid.get(cid) or {}
        project = str(cap.get("project") or meta.get("project") or arch.get("project") or "").strip()
        cwd = str(meta.get("cwd") or cap.get("cwd") or "").strip()
        started_at = str(cap.get("started_at") or meta.get("started_at") or "").strip()
        updated_at = str(cap.get("updated_at") or meta.get("updated_at") or started_at).strip()
        step_count, model, tx = safe_int(cap.get("step_count")), str(cap.get("model") or "").strip(), None
        if brain_ok and "/" not in cid and "\\" not in cid and ".." not in cid:
            tpath = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"  # type: ignore[operator]
            if tpath.is_file() and not _path_safety.is_symlink_or_junction(tpath):
                tx = _get_transcript_index(tpath)
                entries = tx.get("entries") or []
                if not started_at and entries:
                    started_at = str(next((e.get("created_at") for e in entries if e.get("created_at")), "") or "")
                from_s = cap.get("from_step") if isinstance(cap.get("from_step"), int) and not isinstance(cap.get("from_step"), bool) else cap.get("start_step")
                if cap.get("full_conversation") is True or not (isinstance(from_s, int) and not isinstance(from_s, bool)):
                    step_count = len(entries)
                else:
                    start_pos = next((i for i, e in enumerate(entries) if isinstance(e.get("step_index"), int) and e["step_index"] >= from_s), len(entries))
                    step_count = max(0, len(entries) - start_pos)
                if not model:
                    model = _extract_last_model_cached(tpath)
        item: Dict[str, Any] = {
            "conversation_id": cid, "label": str(cap.get("label") or arch.get("label") or f"session-{cid[:8]}").strip(),
            "workspace": str(cap.get("workspace") or (Path(cwd).name if cwd else "") or project).strip(),
            "project": project, "cwd": cwd,
            "session_mode": normalize_session_mode(cap.get("session_mode") or meta.get("session_mode") or arch.get("session_mode")),
            "started_at": started_at, "updated_at": updated_at, "start_step": cap.get("start_step"),
            "from_step": cap.get("from_step"), "full_conversation": bool(cap.get("full_conversation", False)),
            "source": str(cap.get("source") or "manual"), "step_count": step_count,
            "model": model or str(arch.get("primary_model") or "").strip(), "has_archived_slice": cid in archived_by_cid,
        }
        if (tx and tx.get("exists")) or isinstance(cap.get("efficiency"), dict) or cap.get("compaction_count") is not None:
            auto_c = int(cap["auto_compact_count"]) if cap.get("auto_compact_count") is not None else int((tx or {}).get("auto_compact_count") or 0)
            man_c = int(cap["manual_compact_count"]) if cap.get("manual_compact_count") is not None else int((tx or {}).get("manual_compact_count") or 0)
            item["auto_compact_count"], item["manual_compact_count"] = auto_c, man_c
            item["compaction_count"] = int(cap["compaction_count"]) if cap.get("compaction_count") is not None else int((tx or {}).get("compaction_count") or (auto_c + man_c))
            if eff_d := (dict(cap["efficiency"]) if isinstance(cap.get("efficiency"), dict) else dict((tx or {}).get("efficiency") or {})):
                item["efficiency"] = eff_d
        sessions.append(item)

    sessions.sort(key=lambda s: (str(s.get("updated_at") or s.get("started_at") or ""), str(s.get("conversation_id") or "")), reverse=True)
    return sessions
