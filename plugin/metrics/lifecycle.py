#!/usr/bin/env python3
"""Gestion atomique des états de cycle de vie sous $GRAVITY_METRICS_HOME (100 % stdlib)."""

import contextlib
from datetime import datetime, timezone
import importlib
import json
import math
from pathlib import Path
import sys
import time
from typing import Any, Dict, Iterable, Iterator, Optional, Union

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

_atomic_io = importlib.import_module("_shared.atomic_io")
_file_lock = importlib.import_module("_shared.file_lock")
_path_safety = importlib.import_module("_shared.path_safety")
_tr_reader = importlib.import_module("_shared.transcript_reader")

from .pricing import default_store_dir

MAX_SESSION_META_ENTRIES = 500
MAX_SUPPRESSED_CIDS = 500
PURGE_STATE_FILENAME = "purge_state.json"
SESSION_MODES = ("cycle", "continuous")


def normalize_session_mode(
    value: Any,
    *,
    default: str = "cycle",
    strict: bool = False,
) -> str:
    """Valide et normalise `session_mode` (`'cycle'` ou `'continuous'`, défaut `'cycle'`)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, str):
        clean = value.strip().lower()
        if clean in SESSION_MODES:
            return clean
    if strict:
        raise ValueError(f"session_mode invalide : {value!r} (attendu: {', '.join(SESSION_MODES)}).")
    return default


def _now_iso_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_epoch_iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_epoch(raw: Any) -> Optional[float]:
    """Parse un horodatage ISO-8601 en epoch float UTC (`None` si invalide)."""
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ep = dt.timestamp()
        return ep if math.isfinite(ep) else None
    except ValueError:
        return None


@contextlib.contextmanager
def state_file_lock(
    target_path: Union[Path, str],
    timeout_s: float = 5.0,
) -> Iterator[None]:
    """Verrou fichier inter-processus fail-closed (Windows/POSIX) via _shared.file_lock."""
    lock_path = Path(target_path).with_suffix(".lock")
    with _file_lock.exclusive_file_lock(lock_path, timeout_s=timeout_s):
        yield


def _read_json_dict(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    _atomic_io.write_json_atomic(path, payload, indent=2, ensure_ascii=False)


def _resolve_dir(store_dir: Optional[Union[Path, str]]) -> Path:
    return Path(store_dir).expanduser() if store_dir is not None else default_store_dir()


def _is_worktree_path(cwd: str) -> bool:
    """Retourne True si `cwd` correspond à un répertoire worktree temporaire."""
    return bool(_tr_reader.is_worktree_path(cwd))


def load_session_meta(store_dir: Optional[Union[Path, str]] = None) -> Dict[str, Dict[str, Any]]:
    """Retourne la carte `{conversation_id: {cwd, project, session_mode, started_at, updated_at}}`."""
    s_dir = _resolve_dir(store_dir)
    raw = _read_json_dict(s_dir / "session_meta.json")
    sessions = raw.get("sessions")
    if not isinstance(sessions, dict):
        return {}
    return {
        str(k): {**v, "session_mode": normalize_session_mode(v.get("session_mode"))}
        for k, v in sessions.items()
        if isinstance(k, str)
        and k.strip()
        and isinstance(v, dict)
        and not _is_worktree_path(str(v.get("cwd") or ""))
    }


def record_session_meta(
    conversation_id: str,
    *,
    cwd: str = "",
    project: str = "",
    session_mode: Optional[str] = None,
    store_dir: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Enregistre ou met à jour la provenance workspace et `session_mode` dans `session_meta.json`."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return {}
    has_explicit_mode = session_mode is not None and (not isinstance(session_mode, str) or bool(session_mode.strip()))
    explicit_mode = normalize_session_mode(session_mode, strict=True) if has_explicit_mode else None
    clean_cwd = str(cwd or "").strip()
    if _is_worktree_path(clean_cwd):
        return {}
    s_dir = _resolve_dir(store_dir)
    meta_path = s_dir / "session_meta.json"
    now_iso = _now_iso_utc()
    clean_proj = str(project or "").strip()
    if not clean_proj and clean_cwd:
        clean_proj = Path(clean_cwd).name

    with state_file_lock(meta_path):
        raw = _read_json_dict(meta_path)
        raw_sessions = raw.get("sessions") if isinstance(raw.get("sessions"), dict) else {}
        sessions = {
            str(k): v
            for k, v in raw_sessions.items()
            if isinstance(k, str)
            and k.strip()
            and isinstance(v, dict)
            and not _is_worktree_path(str(v.get("cwd") or ""))
        }
        prev = sessions.get(cid) if isinstance(sessions.get(cid), dict) else {}
        entry = {
            "cwd": clean_cwd or str(prev.get("cwd") or ""),
            "project": clean_proj or str(prev.get("project") or ""),
            "session_mode": explicit_mode or normalize_session_mode(prev.get("session_mode")),
            "started_at": str(prev.get("started_at") or now_iso),
            "updated_at": now_iso,
        }
        sessions[cid] = entry
        if len(sessions) > MAX_SESSION_META_ENTRIES:
            ordered = sorted(
                sessions.items(),
                key=lambda kv: str((kv[1] or {}).get("updated_at") or ""),
                reverse=True,
            )[:MAX_SESSION_META_ENTRIES]
            sessions = dict(ordered)
        _atomic_write_json(meta_path, {"schema_version": 1, "sessions": sessions})
    return entry


def remove_session_meta(
    conversation_id: str,
    *,
    store_dir: Optional[Union[Path, str]] = None,
) -> bool:
    """Retire `conversation_id` de `session_meta.json` sous verrou atomique. Retourne True si présent."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return False
    s_dir = _resolve_dir(store_dir)
    meta_path = s_dir / "session_meta.json"
    if not meta_path.is_file():
        return False
    with state_file_lock(meta_path):
        raw = _read_json_dict(meta_path)
        sessions = raw.get("sessions") if isinstance(raw.get("sessions"), dict) else {}
        removed = sessions.pop(cid, None)
        if removed is not None:
            _atomic_write_json(meta_path, {"schema_version": 1, "sessions": sessions})
            return True
    return False


def purge_lifecycle_state(
    conversation_id: str,
    *,
    store_dir: Optional[Union[Path, str]] = None,
) -> Dict[str, bool]:
    """Purge atomiquement `conversation_id` de `active_captures.json`, `ignored.json` et `session_meta.json`."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return {"active_captures": False, "ignored": False, "session_meta": False}
    return {
        "active_captures": pop_active_capture(cid, store_dir=store_dir) is not None,
        "ignored": unignore_session(cid, store_dir=store_dir),
        "session_meta": remove_session_meta(cid, store_dir=store_dir),
    }


def next_step_index_in_transcript(
    transcript_path: Optional[Union[Path, str]],
) -> int:
    """Retourne `max(step_index) + 1` depuis un `transcript.jsonl` (repli `0` si absent/illisible)."""
    return int(_tr_reader.next_step_index(transcript_path))


def _normalize_user_prompt(text: Optional[str]) -> str:
    """Normalise un prompt utilisateur en retirant métadonnées/balises et en compressant les espaces."""
    return str(_tr_reader.normalize_user_prompt(text))


def current_turn_start_step_in_transcript(
    transcript_path: Optional[Union[Path, str]],
    *,
    expected_prompt: Optional[str] = None,
) -> int:
    """Retourne le `step_index` du `USER_INPUT` courant (ancré par `expected_prompt` si fourni)."""
    return int(_tr_reader.current_turn_start_step(transcript_path, expected_prompt=expected_prompt))


def load_active_captures(store_dir: Optional[Union[Path, str]] = None) -> Dict[str, Dict[str, Any]]:
    """Retourne les captures actives démarrées via `/gravity-metrics start` ou `reopen`."""
    s_dir = _resolve_dir(store_dir)
    raw = _read_json_dict(s_dir / "active_captures.json")
    captures = raw.get("captures")
    if not isinstance(captures, dict):
        return {}
    return {
        str(k): {**v, "session_mode": normalize_session_mode(v.get("session_mode"))}
        for k, v in captures.items()
        if isinstance(k, str) and k.strip() and isinstance(v, dict)
    }


def start_active_capture(
    conversation_id: str,
    *,
    start_step: int,
    label: str = "",
    project: str = "",
    source: str = "manual",
    session_mode: Optional[str] = None,
    store_dir: Optional[Union[Path, str]] = None,
    overwrite: bool = False,
) -> Dict[str, Any]:
    """Enregistre une fenêtre de capture active pour `conversation_id` (idempotente si `overwrite=False`)."""
    cid = str(conversation_id or "").strip()
    if not cid:
        raise ValueError("conversation_id requis pour démarrer une capture.")
    has_explicit_mode = session_mode is not None and (not isinstance(session_mode, str) or bool(session_mode.strip()))
    explicit_mode = normalize_session_mode(session_mode, strict=True) if has_explicit_mode else None
    s_dir = _resolve_dir(store_dir)
    eff_mode = explicit_mode or normalize_session_mode((load_session_meta(s_dir).get(cid) or {}).get("session_mode"))
    cap_path = s_dir / "active_captures.json"
    now_iso = _now_iso_utc()
    entry = {
        "start_step": max(0, int(start_step)),
        "label": str(label or "").strip(),
        "project": str(project or "").strip(),
        "source": str(source or "manual").strip() or "manual",
        "session_mode": eff_mode,
        "started_at": now_iso,
        "updated_at": now_iso,
    }
    result_entry: Optional[Dict[str, Any]] = None
    with state_file_lock(cap_path):
        raw = _read_json_dict(cap_path)
        captures = raw.get("captures") if isinstance(raw.get("captures"), dict) else {}
        if not overwrite and isinstance(captures.get(cid), dict):
            result_entry = {**captures[cid], "session_mode": normalize_session_mode(captures[cid].get("session_mode"))}
        else:
            captures[cid] = entry
            _atomic_write_json(cap_path, {"schema_version": 1, "captures": captures})
            result_entry = entry
    clear_suppressed_cid(cid, store_dir=store_dir)
    return result_entry


def reopen_active_capture(
    conversation_id: str,
    *,
    from_step: Optional[int] = None,
    label: str = "",
    project: str = "",
    full_conversation: bool = False,
    session_mode: Optional[str] = None,
    note: str = "",
    started_at: str = "",
    window_mode: str = "",
    store_dir: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Recrée atomiquement une capture active dans `active_captures.json` (échoue si déjà active)."""
    cid = str(conversation_id or "").strip()
    if not cid:
        raise ValueError("conversation_id requis pour rouvrir une capture.")
    eff_mode = normalize_session_mode(session_mode, strict=True)
    eff_from = (
        max(0, int(from_step))
        if isinstance(from_step, int) and not isinstance(from_step, bool)
        else None
    )
    eff_full = bool(full_conversation) or (eff_from is None)
    s_dir = _resolve_dir(store_dir)
    cap_path = s_dir / "active_captures.json"
    now_iso = _now_iso_utc()
    entry: Dict[str, Any] = {
        "start_step": eff_from if eff_from is not None else 0,
        "from_step": eff_from,
        "full_conversation": eff_full,
        "label": str(label or "").strip(),
        "project": str(project or "").strip(),
        "session_mode": eff_mode,
        "source": "reopen",
        "started_at": str(started_at or "").strip() or now_iso,
        "reopened_at": now_iso,
        "updated_at": now_iso,
    }
    if str(note or "").strip():
        entry["note"] = str(note).strip()
    if str(window_mode or "").strip():
        entry["window_mode"] = str(window_mode).strip()
    with state_file_lock(cap_path):
        raw = _read_json_dict(cap_path)
        captures = raw.get("captures") if isinstance(raw.get("captures"), dict) else {}
        if isinstance(captures.get(cid), dict):
            raise ValueError(f"Une capture active existe déjà pour la conversation {cid!r}.")
        captures[cid] = entry
        _atomic_write_json(cap_path, {"schema_version": 1, "captures": captures})
    clear_suppressed_cid(cid, store_dir=s_dir)
    unignore_session(cid, store_dir=s_dir)
    return dict(entry)


def pop_active_capture(
    conversation_id: str,
    *,
    store_dir: Optional[Union[Path, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Retire et retourne la capture active de `conversation_id` si elle existe."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return None
    s_dir = _resolve_dir(store_dir)
    cap_path = s_dir / "active_captures.json"
    if not cap_path.is_file():
        return None
    with state_file_lock(cap_path):
        raw = _read_json_dict(cap_path)
        captures = raw.get("captures") if isinstance(raw.get("captures"), dict) else {}
        removed = captures.pop(cid, None)
        if removed is not None:
            _atomic_write_json(cap_path, {"schema_version": 1, "captures": captures})
    return dict(removed) if isinstance(removed, dict) else None


def load_ignored_sessions(store_dir: Optional[Union[Path, str]] = None) -> Dict[str, Dict[str, Any]]:
    """Retourne les sessions masquées depuis `ignored.json`."""
    s_dir = _resolve_dir(store_dir)
    raw = _read_json_dict(s_dir / "ignored.json")
    ignored = raw.get("ignored")
    if not isinstance(ignored, dict):
        return {}
    return {
        str(k): dict(v)
        for k, v in ignored.items()
        if isinstance(k, str) and k.strip() and isinstance(v, dict)
    }


def ignore_session(
    conversation_id: str,
    *,
    reason: str = "",
    store_dir: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Ajoute `conversation_id` dans `ignored.json`."""
    cid = str(conversation_id or "").strip()
    if not cid:
        raise ValueError("conversation_id requis pour ignorer une session.")
    s_dir = _resolve_dir(store_dir)
    ign_path = s_dir / "ignored.json"
    entry = {
        "ignored_at": _now_iso_utc(),
        "reason": str(reason or "").strip(),
    }
    with state_file_lock(ign_path):
        raw = _read_json_dict(ign_path)
        ignored = raw.get("ignored") if isinstance(raw.get("ignored"), dict) else {}
        ignored[cid] = entry
        _atomic_write_json(ign_path, {"schema_version": 1, "ignored": ignored})
    return entry


def unignore_session(
    conversation_id: str,
    *,
    store_dir: Optional[Union[Path, str]] = None,
) -> bool:
    """Retire `conversation_id` de `ignored.json` et lève son éventuelle suppression. Retourne True si présent."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return False
    s_dir = _resolve_dir(store_dir)
    ign_path = s_dir / "ignored.json"
    was_ignored = False
    if ign_path.is_file():
        with state_file_lock(ign_path):
            raw = _read_json_dict(ign_path)
            ignored = raw.get("ignored") if isinstance(raw.get("ignored"), dict) else {}
            removed = ignored.pop(cid, None)
            if removed is not None:
                _atomic_write_json(ign_path, {"schema_version": 1, "ignored": ignored})
                was_ignored = True
    clear_suppressed_cid(cid, store_dir=store_dir)
    return was_ignored


def _clear_map_file(path: Path, map_key: str) -> int:
    if not path.is_file() and not _path_safety.is_symlink_or_junction(path):
        return 0
    with state_file_lock(path):
        raw = _read_json_dict(path)
        items = raw.get(map_key) if isinstance(raw.get(map_key), dict) else {}
        count = len(items)
        _atomic_write_json(path, {"schema_version": 1, map_key: {}})
        return count


def clear_active_captures(*, store_dir: Optional[Union[Path, str]] = None) -> int:
    """Vide atomiquement `active_captures.json` sous verrou et retourne le nombre d'entrées supprimées."""
    return _clear_map_file(_resolve_dir(store_dir) / "active_captures.json", "captures")


def clear_ignored_sessions(*, store_dir: Optional[Union[Path, str]] = None) -> int:
    """Vide atomiquement `ignored.json` sous verrou et retourne le nombre d'entrées supprimées."""
    return _clear_map_file(_resolve_dir(store_dir) / "ignored.json", "ignored")


def clear_session_meta(*, store_dir: Optional[Union[Path, str]] = None) -> int:
    """Vide atomiquement `session_meta.json` sous verrou et retourne le nombre d'entrées supprimées."""
    return _clear_map_file(_resolve_dir(store_dir) / "session_meta.json", "sessions")


def prune_active_captures(
    keep_predicate: Any,
    *,
    store_dir: Optional[Union[Path, str]] = None,
) -> int:
    """Retire sous verrou les captures ne satisfaisant pas `keep_predicate(cid, entry)`."""
    s_dir = _resolve_dir(store_dir)
    cap_path = s_dir / "active_captures.json"
    if not cap_path.is_file() and not _path_safety.is_symlink_or_junction(cap_path):
        return 0
    with state_file_lock(cap_path):
        raw = _read_json_dict(cap_path)
        captures = raw.get("captures") if isinstance(raw.get("captures"), dict) else {}
        kept: Dict[str, Any] = {}
        removed = 0
        for raw_cid, entry in captures.items():
            cid = str(raw_cid or "").strip()
            if cid and isinstance(entry, dict) and keep_predicate(cid, entry):
                kept[cid] = entry
            else:
                removed += 1
        if removed > 0:
            _atomic_write_json(cap_path, {"schema_version": 1, "captures": kept})
        return removed


def _normalize_suppressed_cids(
    raw_map: Any,
    *,
    max_entries: int = MAX_SUPPRESSED_CIDS,
) -> Dict[str, float]:
    if not isinstance(raw_map, dict):
        return {}
    cleaned: Dict[str, float] = {}
    for raw_k, raw_v in raw_map.items():
        if not isinstance(raw_k, str):
            continue
        cid = raw_k.strip()
        if not cid:
            continue
        ep: Optional[float] = None
        if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool):
            val = float(raw_v)
            if math.isfinite(val):
                ep = val
        elif isinstance(raw_v, str):
            ep = parse_iso_epoch(raw_v)
        if ep is not None:
            cleaned[cid] = ep
    if len(cleaned) > max_entries:
        ordered = sorted(cleaned.items(), key=lambda kv: (-kv[1], kv[0]))[:max_entries]
        cleaned = dict(ordered)
    return cleaned


def _parse_purge_state_dict(raw: Dict[str, Any]) -> Dict[str, Any]:
    raw_cb = raw.get("cleared_before")
    cb_str = raw_cb.strip() if isinstance(raw_cb, str) and raw_cb.strip() else None
    raw_ep = raw.get("cleared_before_epoch")
    ep_val: Optional[float] = None
    if isinstance(raw_ep, (int, float)) and not isinstance(raw_ep, bool) and math.isfinite(float(raw_ep)):
        ep_val = float(raw_ep)
    elif cb_str is not None:
        ep_val = parse_iso_epoch(cb_str)
    if cb_str is None and ep_val is not None:
        cb_str = _format_epoch_iso_utc(ep_val)
    raw_upd = raw.get("updated_at")
    upd_str = raw_upd.strip() if isinstance(raw_upd, str) and raw_upd.strip() else None
    return {
        "schema_version": 1,
        "cleared_before": cb_str,
        "cleared_before_epoch": ep_val,
        "suppressed_cids": _normalize_suppressed_cids(raw.get("suppressed_cids")),
        "updated_at": upd_str,
    }


def load_purge_state(store_dir: Optional[Union[Path, str]] = None) -> Dict[str, Any]:
    """Charge l'état de purge (`cleared_before`, `cleared_before_epoch`, `suppressed_cids`) depuis `purge_state.json`."""
    purge_path = _resolve_dir(store_dir) / PURGE_STATE_FILENAME
    if _path_safety.is_symlink_or_junction(purge_path):
        return _parse_purge_state_dict({})
    return _parse_purge_state_dict(_read_json_dict(purge_path))


def save_purge_state(
    state: Optional[Dict[str, Any]] = None,
    *,
    store_dir: Optional[Union[Path, str]] = None,
    cleared_before: Optional[str] = None,
    cleared_before_epoch: Optional[float] = None,
    suppressed_cids: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Persiste atomiquement `purge_state.json` sous verrou `purge_state.lock`."""
    purge_path = _resolve_dir(store_dir) / PURGE_STATE_FILENAME
    base = dict(state) if isinstance(state, dict) else {}
    if cleared_before is not None:
        base["cleared_before"] = cleared_before
    if cleared_before_epoch is not None:
        base["cleared_before_epoch"] = cleared_before_epoch
    if suppressed_cids is not None:
        base["suppressed_cids"] = suppressed_cids
    normalized = _parse_purge_state_dict(base)
    normalized["updated_at"] = _now_iso_utc()
    with state_file_lock(purge_path):
        _atomic_write_json(purge_path, normalized)
    return normalized


def record_suppressed_cids(
    conversation_ids: Iterable[str],
    epoch: Optional[float] = None,
    *,
    store_dir: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Ajoute atomiquement des `conversation_id` à `suppressed_cids` (plafonné à 500)."""
    clean_cids = [str(c or "").strip() for c in (conversation_ids or ()) if str(c or "").strip()]
    if not clean_cids:
        return load_purge_state(store_dir)
    if epoch is None:
        eff_epoch = time.time()
    elif isinstance(epoch, bool) or not isinstance(epoch, (int, float)) or not math.isfinite(float(epoch)):
        raise ValueError(f"Epoch de suppression invalide : {epoch!r}")
    else:
        eff_epoch = float(epoch)
    purge_path = _resolve_dir(store_dir) / PURGE_STATE_FILENAME
    with state_file_lock(purge_path):
        cur = _parse_purge_state_dict(_read_json_dict(purge_path))
        sup = dict(cur["suppressed_cids"])
        for cid in clean_cids:
            sup[cid] = eff_epoch
        cur["suppressed_cids"] = _normalize_suppressed_cids(sup)
        cur["updated_at"] = _now_iso_utc()
        _atomic_write_json(purge_path, cur)
    return cur


def record_suppressed_cid(
    conversation_id: str,
    epoch: Optional[float] = None,
    *,
    store_dir: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """Ajoute atomiquement un `conversation_id` dans `suppressed_cids`."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return load_purge_state(store_dir)
    return record_suppressed_cids([cid], epoch=epoch, store_dir=store_dir)


def clear_suppressed_cid(
    conversation_id: str,
    *,
    store_dir: Optional[Union[Path, str]] = None,
) -> bool:
    """Retire `conversation_id` de `suppressed_cids`. Retourne True si présent."""
    cid = str(conversation_id or "").strip()
    if not cid:
        return False
    purge_path = _resolve_dir(store_dir) / PURGE_STATE_FILENAME
    if _path_safety.is_symlink_or_junction(purge_path):
        raise ValueError(f"Refusing symlink or junction purge state: {purge_path}")
    if not purge_path.is_file():
        return False
    with state_file_lock(purge_path):
        cur = _parse_purge_state_dict(_read_json_dict(purge_path))
        sup = dict(cur["suppressed_cids"])
        if cid not in sup:
            return False
        sup.pop(cid, None)
        cur["suppressed_cids"] = sup
        cur["updated_at"] = _now_iso_utc()
        _atomic_write_json(purge_path, cur)
        return True
