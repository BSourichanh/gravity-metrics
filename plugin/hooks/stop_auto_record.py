#!/usr/bin/env python3
"""Hook Stop Gravity Metrics : auto-enregistrement silencieux par upsert (fail-safe, exit 0)."""

import importlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Dict, Optional

HOOKS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = HOOKS_DIR.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

_hook_rt = importlib.import_module("_shared.hook_runtime")
_tr_reader = importlib.import_module("_shared.transcript_reader")

_ERROR_STOP_REASONS = ("error", "fail", "abort", "cancel", "interrupt")
_SHELL_EXIT_HEADER_RE = re.compile(r"^(?:Command exited with code|Exit code)\s+(-?\d+)\b", re.MULTILINE | re.IGNORECASE)


def _extract_shell_exit_code(content: Any) -> Optional[int]:
    if not isinstance(content, str):
        return None
    nz = _tr_reader.extract_shell_nonzero_code(content)
    if nz is not None:
        return nz
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    header = normalized.split("\nCommand output:", 1)[0].split("\nShowing lines ", 1)[0]
    if header.lstrip().startswith("Showing lines "):
        return None
    m = _SHELL_EXIT_HEADER_RE.search(header)
    return int(m.group(1)) if m is not None else None


def _resolve_transcript_path(
    payload: Dict[str, Any], brain_dir: Path, cid: str
) -> Optional[Path]:
    tpath_raw = _hook_rt.first_not_none(
        payload.get("transcriptPath"), payload.get("transcript_path")
    )
    if isinstance(tpath_raw, str) and tpath_raw.strip():
        return Path(tpath_raw.strip()).expanduser()
    return brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"


def _payload_has_error(payload: Dict[str, Any]) -> bool:
    if payload.get("error") or payload.get("hasError") is True or payload.get("isError") is True:
        return True
    status = str(payload.get("status") or "").strip().upper()
    if status in ("ERROR", "FAILED", "INVALID", "CANCELLED", "ABORTED"):
        return True
    reason = str(
        _hook_rt.first_not_none(payload.get("stopReason"), payload.get("stop_reason"), "")
    ).strip().lower()
    return any(tok in reason for tok in _ERROR_STOP_REASONS)


def _window_error_or_validation_state(
    tpath: Path,
    *,
    start_line_idx: int,
    end_line_idx: Optional[int],
    cid: str = "",
    brain_dir: Optional[Path] = None,
    win_info: Optional[Dict[str, Any]] = None,
) -> tuple[bool, bool]:
    """Retourne `(window_clean, has_min_activity)` en un passage sur le transcript indexé/fenêtré."""
    from metrics.prompt_classifier import _is_reviewer_verdict_failed
    from metrics.transcript_index import _get_transcript_index

    _ = (cid, brain_dir, win_info)
    win_entries = [
        e for e in (_get_transcript_index(tpath).get("entries") or [])
        if e["line_idx"] >= start_line_idx
        and (end_line_idx is None or e["line_idx"] < end_line_idx)
    ]
    if not any(e.get("is_planner") for e in win_entries):
        return False, False
    if any(
        e.get("status") in ("ERROR", "INVALID") or e.get("type") == "ERROR_MESSAGE"
        for e in win_entries
    ):
        return False, False

    llm_calls = 0
    tool_calls = 0
    last_planner_raw: Optional[Dict[str, Any]] = None
    last_generic_raw: Optional[Dict[str, Any]] = None
    with tpath.open("r", encoding="utf-8", errors="replace") as fh:
        for line_idx, raw_line in enumerate(fh):
            if line_idx < start_line_idx:
                continue
            if end_line_idx is not None and line_idx >= end_line_idx:
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            stype = obj.get("type")
            if stype == "PLANNER_RESPONSE":
                last_planner_raw = obj
                llm_calls += 1
                tool_calls += sum(
                    1 for tc in (obj.get("tool_calls") or ()) if isinstance(tc, dict)
                )
            elif stype == "GENERIC":
                last_generic_raw = obj

    if _is_reviewer_verdict_failed(last_planner_raw):
        return False, False
    if last_generic_raw is not None:
        last_code = _extract_shell_exit_code(last_generic_raw.get("content"))
        if last_code is not None and last_code != 0:
            return False, False

    return True, (tool_calls >= 1 or llm_calls >= 2)


def _preserve_active_capture(
    store_dir: Path,
    cid: str,
    active_cap: Dict[str, Any],
    *,
    label: str = "",
    project: str = "",
    session_mode: Optional[str] = None,
) -> None:
    """Conserve l'entrée `active_captures.json` active après upsert silencieux."""
    from metrics.lifecycle import (
        _atomic_write_json,
        _now_iso_utc,
        _read_json_dict,
        normalize_session_mode,
        state_file_lock,
    )

    cap_path = store_dir / "active_captures.json"
    restored = dict(active_cap)
    if label and not str(restored.get("label") or "").strip():
        restored["label"] = label
    if project and not str(restored.get("project") or "").strip():
        restored["project"] = project
    if session_mode:
        restored["session_mode"] = normalize_session_mode(session_mode)
    restored["updated_at"] = _now_iso_utc()
    with state_file_lock(cap_path):
        raw = _read_json_dict(cap_path)
        captures = raw.get("captures") if isinstance(raw.get("captures"), dict) else {}
        if not isinstance(captures.get(cid), dict):
            captures[cid] = restored
            _atomic_write_json(cap_path, {"schema_version": 1, "captures": captures})


def _maybe_auto_record(payload: Dict[str, Any]) -> None:
    fully_idle = _hook_rt.first_not_none(payload.get("fullyIdle"), payload.get("fully_idle"))
    if fully_idle is not True or _payload_has_error(payload):
        return
    cid = _hook_rt.resolve_conversation_id(payload)
    if not cid:
        return

    from metrics import (
        archive_conversation,
        default_brain_dir,
        load_active_captures,
        resolve_gravity_window,
        resolve_store_paths,
    )

    store_dir, history_path = resolve_store_paths()
    active_cap = load_active_captures(store_dir).get(cid)
    if not isinstance(active_cap, dict):
        return

    brain_dir = _hook_rt.resolve_brain_dir(payload) or default_brain_dir()
    tpath = _resolve_transcript_path(payload, brain_dir, cid)
    if tpath is None or not tpath.is_file():
        return

    eff_full = active_cap.get("full_conversation") is True
    raw_step = active_cap.get("from_step")
    if not isinstance(raw_step, int) or isinstance(raw_step, bool):
        raw_step = active_cap.get("start_step")
    from_step = None if eff_full else (raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else None)
    win = resolve_gravity_window(
        tpath,
        current_prompt_is_metrics=False,
        full_conversation=eff_full,
        from_step=from_step,
    )
    if win.get("window_empty"):
        return

    start_line_idx = int(win.get("start_line_idx") or 0)
    end_line_idx = win.get("end_line_idx")
    clean_ok, has_min_activity = _window_error_or_validation_state(
        tpath,
        cid=cid,
        brain_dir=brain_dir,
        start_line_idx=start_line_idx,
        end_line_idx=end_line_idx,
        win_info=win,
    )
    if not (clean_ok and has_min_activity):
        return

    saved_rec, _, _ = archive_conversation(
        cid,
        store_dir=store_dir,
        history_path=history_path,
        brain_dir=brain_dir,
        catalog_path=PLUGIN_ROOT / "config" / "pricing_catalog.json",
        gravity_window=not eff_full,
        full_conversation=eff_full,
        from_step=from_step,
        update_sealed=True,
    )
    _preserve_active_capture(
        store_dir,
        cid,
        active_cap,
        label=str(saved_rec.get("label") or "").strip(),
        project=str(saved_rec.get("project") or "").strip(),
        session_mode=str(saved_rec.get("session_mode") or "").strip() or None,
    )


def main() -> int:
    _hook_rt.configure_utf8_stdio()
    try:
        raw = _hook_rt.read_stdin_text(timeout_s=0.5)
        if raw:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                _maybe_auto_record(payload)
    except Exception:
        pass
    try:
        _hook_rt.emit_ok()
    except Exception:
        try:
            sys.stdout.write("{}\n")
            sys.stdout.flush()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
