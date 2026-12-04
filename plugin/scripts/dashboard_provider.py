#!/usr/bin/env python3
"""Fournisseur SPI-1 pour Gravity Dashboard (vues metrics/session-detail/audit-detail & actions, 100 % stdlib)."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

_hook_rt = importlib.import_module("_shared.hook_runtime")
_path_safety = importlib.import_module("_shared.path_safety")
_tr_reader = importlib.import_module("_shared.transcript_reader")

from metrics import (  # noqa: E402
    apply_remove, archive_conversation, build_audit_links_by_session, build_recorded_index,
    default_brain_dir, discover_audit_roots, ignore_session, list_audits_bundle, list_pending_sessions,
    load_active_captures, load_ignored_sessions, load_session_meta, read_audit,
    resolve_store_paths, slugify_label, unignore_session, update_session_metadata,
)
from metrics.diaulos_metrics import normalize_diaulos_record, summarize_diaulos_kpis  # noqa: E402
from metrics.lifecycle import PURGE_STATE_FILENAME, load_purge_state, normalize_session_mode  # noqa: E402
from metrics.pricing import build_analytics, extract_record_tokens, safe_int  # noqa: E402
from metrics.provider_cache import (  # noqa: E402
    build_active_sessions, load_history_cached, resolve_cid_for_lifecycle, resolve_target_record,
)
from metrics.store import PURGE_SCOPES, apply_purge, reopen_session_metrics  # noqa: E402

DEFAULT_LIMIT, MAX_LIMIT, MAX_PAYLOAD_BYTES, MAX_AGENTS_IN_DETAIL = 100, 500, 450_000, 200
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_TRAJECTORY_KEYS = frozenset({"trajectory", "raw_trajectory", "steps", "transcript", "raw_transcript", "messages", "events_raw"})


def _clamp_limit(limit: Any) -> int:
    try:
        return max(1, min(MAX_LIMIT, int(limit)))
    except (TypeError, ValueError):
        return DEFAULT_LIMIT


def _coerce_bool_param(val: Any, default: bool = True) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        if (s := val.strip().lower()) in ("false", "0", "no", "off"):
            return False
        if s in ("true", "1", "yes", "on"):
            return True
    return bool(val)


def _stat_token(path: Optional[Path]) -> str:
    try:
        st = Path(path).stat() if path is not None else None
        return f"{st.st_mtime_ns}:{st.st_size}" if st else "missing"
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "error"


def _short_digest(parts: Sequence[Any]) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:12]


def _file_uri_if_exists(path: Path) -> str:
    try:
        return path.resolve().as_uri() if path.is_file() and not _path_safety.is_symlink_or_junction(path) else ""
    except OSError:
        return ""


def _read_json_ro(path: Path) -> Tuple[Any, Optional[str]]:
    if _path_safety.is_symlink_or_junction(path):
        return None, f"Refused symlink or junction: {path.name}."
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, f"Failed to read {path.name}: {exc}"
    warn = f"UTF-8 BOM detected in {path.name}." if raw.startswith(b"\xef\xbb\xbf") else None
    try:
        return json.loads((raw[3:] if warn else raw).decode("utf-8")), warn
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"Invalid JSON in {path.name}: {exc}"


def _enforce_payload_budget(payload: Dict[str, Any], list_keys: Sequence[str]) -> Dict[str, Any]:
    _size = lambda: len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    if _size() < MAX_PAYLOAD_BYTES:
        return payload
    payload["truncated"] = True
    for key in list_keys:
        items = payload.get(key)
        while _size() >= MAX_PAYLOAD_BYTES and isinstance(items, list) and items:
            items = items[: max(0, len(items) // 2)]
            payload[key] = items
    return payload


def _raw_metrics_home(*, metrics_home: Optional[str] = None, gravity_home: Optional[str] = None) -> Path:
    if metrics_home:
        p = Path(metrics_home).expanduser()
    elif env_m := os.environ.get("GRAVITY_METRICS_HOME", "").strip():
        p = Path(env_m).expanduser()
    elif gravity_home:
        p = Path(gravity_home).expanduser() / "metrics"
    elif env_g := os.environ.get("GRAVITY_HOME", "").strip():
        p = Path(env_g).expanduser() / "metrics"
    else:
        p = _path_safety.safe_home_dir() / ".gemini" / "gravity" / "metrics"
    return Path(os.path.abspath(os.fspath(p)))


def _load_history_ro(history_path: Path, warnings: List[str]) -> List[Dict[str, Any]]:
    return load_history_cached(history_path, warnings)


def _canonical_projects_map(records: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    grouped: Dict[str, Counter] = defaultdict(Counter)
    for rec in records:
        if proj := str(rec.get("project") or "").strip():
            grouped[proj.casefold()][proj] += 1
    return {cf: min(cnts.items(), key=lambda kv: (-kv[1], kv[0] != kv[0].lower(), kv[0]))[0] for cf, cnts in grouped.items()}


def _resolve_ws_kind(rec: Dict[str, Any], name: str, *, allow_single_map: bool = False) -> str:
    if isinstance(wk_map := rec.get("workspace_kinds"), dict) and wk_map:
        wk_cf = {str(k).strip().casefold(): str(v).strip().lower() for k, v in wk_map.items() if str(k).strip()}
        if (k := wk_cf.get(name.casefold())) in ("atelier", "code"):
            return k
        if allow_single_map and len(wk_cf) == 1 and (only := next(iter(wk_cf.values()))) in ("atelier", "code"):
            return only
    if (rk := str(rec.get("workspace_kind") or "").strip().lower()) in ("atelier", "code"):
        return rk
    return "atelier" if name.lower().endswith("-studio") else "code"


def _aggregate_by_project(records: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    proj_map, buckets, tot_26, tot_27 = _canonical_projects_map(records), {}, 0.0, 0.0
    for rec in records:
        raw_p = str(rec.get("project") or "").strip()
        canon_p = proj_map.get(raw_p.casefold(), raw_p) if raw_p else "(sans projet)"
        b = buckets.setdefault(canon_p.casefold(), {"project": canon_p, "sessions": 0, "cost_usd": 0.0, "cost_2027_usd": 0.0, "cache_sum": 0.0, "llm_calls": 0, "agents": 0, "wall_clock_s": 0.0, "active_s": 0.0, "total_tokens": 0, "useful_tokens": 0, "workspace_kind": "code"})
        c26, w_s = float(rec.get("cost_usd") or 0.0), float(rec.get("wall_clock_s") or 0.0)
        c27 = float(rec["cost_2027_usd"]) if rec.get("cost_2027_usd") is not None else c26
        _, _, r_tot, r_useful = extract_record_tokens(rec)
        b["sessions"], b["cost_usd"], b["cost_2027_usd"] = b["sessions"] + 1, b["cost_usd"] + c26, b["cost_2027_usd"] + c27
        b["cache_sum"] += float(rec.get("cache_hit_rate_pct") or 0.0)
        b["llm_calls"], b["agents"] = b["llm_calls"] + safe_int(rec.get("llm_calls")), b["agents"] + safe_int(rec.get("agents"))
        b["wall_clock_s"], b["active_s"] = b["wall_clock_s"] + w_s, b["active_s"] + (float(rec["active_s"]) if rec.get("active_s") is not None else w_s)
        b["total_tokens"], b["useful_tokens"] = b["total_tokens"] + r_tot, b["useful_tokens"] + r_useful
        if _resolve_ws_kind(rec, canon_p, allow_single_map=True) == "atelier":
            b["workspace_kind"] = "atelier"
        tot_26, tot_27 = tot_26 + c26, tot_27 + c27
    out = []
    for b in buckets.values():
        avg_c = round(b["cache_sum"] / b["sessions"], 2) if b["sessions"] else 0.0
        out.append({"project": b["project"], "sessions": b["sessions"], "cost_usd": round(b["cost_usd"], 6), "cost_2027_usd": round(b["cost_2027_usd"], 6), "share_pct": round((b["cost_usd"] / tot_26) * 100.0, 2) if tot_26 > 0 else 0.0, "share_2027_pct": round((b["cost_2027_usd"] / tot_27) * 100.0, 2) if tot_27 > 0 else 0.0, "cache_hit_rate_pct": avg_c, "avg_cache_hit_rate_pct": avg_c, "llm_calls": b["llm_calls"], "agents": b["agents"], "wall_clock_s": round(b["wall_clock_s"], 2), "active_s": round(b["active_s"], 2), "bridge_sessions": 0, "total_tokens": b["total_tokens"], "useful_tokens": b["useful_tokens"], "workspace_kind": b["workspace_kind"]})
    out.sort(key=lambda item: (-item["cost_usd"], -item["sessions"], item["project"].casefold()))
    return out


def _aggregate_by_workspace(records: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    proj_map, buckets, tot_useful, tot_cost = _canonical_projects_map(records), {}, 0.0, 0.0
    for rec in records:
        _, _, r_tot, r_useful = extract_record_tokens(rec)
        r_cost, r_calls, r_agents = float(rec.get("cost_usd") or 0.0), safe_int(rec.get("llm_calls")), safe_int(rec.get("agents"))
        ws_shares = rec.get("workspace_share_pct") if isinstance(rec.get("workspace_share_pct"), dict) else {}
        ws_kinds = rec.get("workspace_kinds") if isinstance(rec.get("workspace_kinds"), dict) else {}
        entries: List[Tuple[str, float]] = []
        if ws_shares and (pos := [(str(k).strip(), max(0.0, float(v or 0.0))) for k, v in ws_shares.items() if str(k).strip()]):
            s_sum = sum(w for _, w in pos)
            entries = [(k, (w / s_sum) if s_sum > 0 else (1.0 / len(pos))) for k, w in pos]
        elif ws_kinds and (keys := [str(k).strip() for k in ws_kinds if str(k).strip()]):
            entries = [(k, 1.0 / len(keys)) for k in keys]
        if not entries:
            raw_p = str(rec.get("project") or "").strip()
            entries = [(proj_map.get(raw_p.casefold(), raw_p) if raw_p else "(sans projet)", 1.0)]
        for ws_name, ratio in entries:
            b = buckets.setdefault(ws_name.casefold(), {"workspace": ws_name, "kind": "code", "sessions": 0, "total_tokens": 0, "useful_tokens": 0, "cost_usd": 0.0, "llm_calls": 0, "agents": 0})
            u_part, t_part, c_part = round(r_useful * ratio), round(r_tot * ratio), r_cost * ratio
            b["sessions"], b["total_tokens"], b["useful_tokens"], b["cost_usd"] = b["sessions"] + 1, b["total_tokens"] + t_part, b["useful_tokens"] + u_part, b["cost_usd"] + c_part
            b["llm_calls"], b["agents"] = b["llm_calls"] + round(r_calls * ratio), b["agents"] + round(r_agents * ratio)
            if _resolve_ws_kind(rec, ws_name) == "atelier":
                b["kind"] = "atelier"
            tot_useful, tot_cost = tot_useful + u_part, tot_cost + c_part
    out = [{"workspace": b["workspace"], "kind": b["kind"], "workspace_kind": b["kind"], "sessions": b["sessions"], "total_tokens": b["total_tokens"], "useful_tokens": b["useful_tokens"], "cost_usd": round(b["cost_usd"], 6), "llm_calls": b["llm_calls"], "agents": b["agents"], "share_pct": round((b["useful_tokens"] / tot_useful) * 100.0, 2) if tot_useful > 0 else (round((b["cost_usd"] / tot_cost) * 100.0, 2) if tot_cost > 0 else 0.0)} for b in buckets.values()]
    out.sort(key=lambda item: (-item["useful_tokens"], -item["cost_usd"], -item["sessions"], item["workspace"].casefold()))
    return out


def _summarize_efficiency(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    sums = dict.fromkeys((
        "auto_compact_count", "manual_compact_count", "compaction_count", "productive_new_tokens",
        "meta_new_tokens", "text_only_new_tokens", "total_new_tokens", "mutation_count", "image_reads_root_count",
        "model_switch_count", "model_switch_uncached_tokens", "cache_spike_count", "cache_spike_uncached_tokens", "turns_over_250k_count",
    ), 0)
    max_ctx, ctx_w_sum, pct_w_sum, w_total, errs = 0, 0.0, 0.0, 0.0, {"api_503": 0, "hook_denial": 0, "tool_error": 0}
    for r in records:
        eff = r.get("efficiency") if isinstance(r.get("efficiency"), dict) else {}
        ra = safe_int(r.get("auto_compact_count")) if r.get("auto_compact_count") is not None else safe_int(eff.get("auto_compact_count"))
        rm = safe_int(r.get("manual_compact_count")) if r.get("manual_compact_count") is not None else safe_int(eff.get("manual_compact_count"))
        rc = safe_int(r.get("compaction_count")) if r.get("compaction_count") is not None else (safe_int(eff.get("compaction_count")) if eff.get("compaction_count") is not None else ra + rm)
        sums["auto_compact_count"], sums["manual_compact_count"], sums["compaction_count"] = sums["auto_compact_count"] + ra, sums["manual_compact_count"] + rm, sums["compaction_count"] + rc
        for k in ("productive_new_tokens", "meta_new_tokens", "text_only_new_tokens", "total_new_tokens", "mutation_count", "image_reads_root_count", "model_switch_count", "model_switch_uncached_tokens", "cache_spike_count", "cache_spike_uncached_tokens", "turns_over_250k_count"):
            sums[k] += safe_int(eff.get(k))
        max_ctx = max(max_ctx, safe_int(eff.get("max_context_tokens")), safe_int(r.get("max_context_tokens")))
        if isinstance(eb := eff.get("error_breakdown"), dict):
            for ek in errs:
                errs[ek] += safe_int(eb.get(ek))
        r_avg_ctx, r_over, r_over_pct = safe_int(eff.get("avg_context_tokens")), safe_int(eff.get("turns_over_250k_count")), float(eff.get("turns_over_250k_pct") or 0.0)
        if eff and (r_avg_ctx > 0 or r_over > 0 or r_over_pct > 0.0):
            w = max(1, round(r_over * 100.0 / r_over_pct)) if (r_over > 0 and r_over_pct > 0.0) else (safe_int(r.get("llm_calls")) or len(eff.get("context_series") or ()) or 1)
            ctx_w_sum, pct_w_sum, w_total = ctx_w_sum + r_avg_ctx * w, pct_w_sum + r_over_pct * w, w_total + w
    total_new = (sums["productive_new_tokens"] + sums["meta_new_tokens"] + sums["text_only_new_tokens"]) or sums["total_new_tokens"]
    sums["total_new_tokens"] = total_new
    return {
        **sums,
        "efficiency_pct": round(100.0 * sums["productive_new_tokens"] / total_new, 1) if total_new > 0 else 0.0,
        "new_tokens_per_mutation": round(total_new / sums["mutation_count"]) if sums["mutation_count"] > 0 else None,
        "turns_over_250k_pct": round(pct_w_sum / w_total, 1) if w_total > 0 else 0.0,
        "avg_context_tokens": round(ctx_w_sum / w_total) if w_total > 0 else 0,
        "max_context_tokens": max_ctx, "error_breakdown": errs,
    }


def _compute_kpis(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    cnt = len(records)
    cost_usd = sum(float(r.get("cost_usd") or 0.0) for r in records)
    cost_2027 = sum(float(r["cost_2027_usd"]) if r.get("cost_2027_usd") is not None else float(r.get("cost_usd") or 0.0) for r in records)
    tok_tuples = [extract_record_tokens(r) for r in records]
    total_tokens, useful_tokens = sum(t[2] for t in tok_tuples), sum(t[3] for t in tok_tuples)
    ctx_vals, eff_sum = [safe_int(r.get("max_context_tokens")) for r in records], _summarize_efficiency(records)
    eff_kpis = {k: eff_sum[k] for k in ("auto_compact_count", "manual_compact_count", "compaction_count", "efficiency_pct", "productive_new_tokens", "meta_new_tokens", "text_only_new_tokens", "total_new_tokens", "mutation_count", "new_tokens_per_mutation", "model_switch_count", "cache_spike_count", "turns_over_250k_count", "turns_over_250k_pct", "avg_context_tokens")}
    return {
        "sessions_count": cnt,
        "archived_count": sum(1 for r in records if str(r.get("status") or "archived").strip().lower() == "archived"),
        "active_count": sum(1 for r in records if str(r.get("status") or "").strip().lower() == "active"),
        "cost_usd": round(cost_usd, 6), "cost_2027_usd": round(cost_2027, 6),
        "cache_savings_usd": round(sum(float(r.get("cache_savings_usd") or 0.0) for r in records), 6),
        "avg_cache_hit_rate_pct": round(sum(float(r.get("cache_hit_rate_pct") or 0.0) for r in records) / cnt, 2) if cnt else 0.0,
        "total_tokens": total_tokens, "useful_tokens": useful_tokens,
        "avg_tokens_per_session": round(total_tokens / cnt, 1) if cnt else 0.0,
        "avg_useful_tokens_per_session": round(useful_tokens / cnt, 1) if cnt else 0.0,
        "max_context_tokens": max(ctx_vals, default=0), "context_alerts_count": sum(1 for v in ctx_vals if v > 128_000),
        "context_critical_count": sum(1 for v in ctx_vals if v > 200_000), "total_llm_calls": sum(safe_int(r.get("llm_calls")) for r in records),
        "bridge_sessions_count": 0, "bridge_children_total": 0, **eff_kpis, **summarize_diaulos_kpis(records),
    }


def _matches_query(rec: Dict[str, Any], q_cf: str) -> bool:
    if not q_cf:
        return True
    fields = ("label", "project", "workspace", "model", "conversation_id", "note", "primary_model", "execution_mode", "current_phase", "ignored_reason")
    return any(isinstance(rec.get(f), str) and q_cf in rec[f].casefold() for f in fields)


def _has_brain_transcript(brain_dir: Optional[Path], cid: str) -> bool:
    if brain_dir is None or not cid or "/" in cid or "\\" in cid or ".." in cid:
        return False
    conv_dir = brain_dir / cid
    tpath = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    return conv_dir.is_dir() and tpath.is_file() and not _path_safety.is_symlink_or_junction(tpath)


def _derive_pending_states_ro(
    *, records: Sequence[Dict[str, Any]], active_captures: Dict[str, Dict[str, Any]],
    ignored_map: Dict[str, Dict[str, Any]], session_meta: Dict[str, Dict[str, Any]],
    brain_dir: Optional[Path] = None, m_home: Optional[Path] = None, history_path: Optional[Path] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    archived_cids = {str(r.get("conversation_id") or "").strip() for r in records if str(r.get("status") or "archived").strip().lower() == "archived"}
    active_hist = {str(r.get("conversation_id") or "").strip(): r for r in records if str(r.get("conversation_id") or "").strip() and str(r.get("status") or "").strip().lower() == "active"}
    pending: List[Dict[str, Any]] = []
    ignored: List[Dict[str, Any]] = []

    def _build_item(cid: str, *, lp_item: Optional[Dict[str, Any]] = None, brain_exists: bool, orphan: bool) -> Dict[str, Any]:
        lp, cap, ign, meta, hist_a = lp_item or {}, active_captures.get(cid), ignored_map.get(cid), session_meta.get(cid) or {}, active_hist.get(cid) or {}
        raw_step = (cap or {}).get("start_step")
        if not isinstance(raw_step, int) or isinstance(raw_step, bool):
            raw_step = lp.get("window_start_step") if isinstance(lp.get("window_start_step"), int) and not isinstance(lp.get("window_start_step"), bool) else None
        return {
            "conversation_id": cid, "label": str((cap or {}).get("label") or hist_a.get("label") or lp.get("title") or f"session-{cid[:8]}"),
            "project": str(lp.get("project") or (cap or {}).get("project") or meta.get("project") or hist_a.get("project") or ""),
            "cwd": str(meta.get("cwd") or ""), "active_capture": cap is not None, "start_step": raw_step,
            "started_at": str(lp.get("started_at") or (cap or {}).get("started_at") or meta.get("started_at") or hist_a.get("started_at") or ""),
            "updated_at": str(lp.get("updated_at") or (cap or {}).get("updated_at") or meta.get("updated_at") or hist_a.get("ended_at") or ""),
            "ignored": ign is not None or bool(lp.get("ignored")), "ignored_reason": str((ign or {}).get("reason") or lp.get("ignored_reason") or ""),
            "ignored_at": str((ign or {}).get("ignored_at") or lp.get("ignored_at") or ""), "window_mode": str(lp.get("window_mode") or hist_a.get("window_mode") or ""),
            "session_mode": normalize_session_mode((cap or {}).get("session_mode") or meta.get("session_mode") or hist_a.get("session_mode") or lp.get("session_mode")),
            "current_phase": str(lp.get("current_phase") or hist_a.get("current_phase") or ""),
            "milestones": dict(lp["milestones"]) if isinstance(lp.get("milestones"), dict) else (dict(hist_a["milestones"]) if isinstance(hist_a.get("milestones"), dict) else None),
            "llm_calls": int(lp.get("llm_calls") or hist_a.get("llm_calls") or 0), "bridge_children_count": 0, "brain_exists": brain_exists, "orphan": orphan,
        }

    if brain_dir is not None and brain_dir.is_dir():
        eff_history = history_path if history_path is not None else (m_home / "data" / "history.jsonl" if m_home is not None else None)
        live_cids = set()
        for lp in list_pending_sessions(brain_dir, eff_history, store_dir=m_home, include_ignored=True):
            if cid := str(lp.get("conversation_id") or "").strip():
                live_cids.add(cid)
                item = _build_item(cid, lp_item=lp, brain_exists=True, orphan=False)
                (ignored if item["ignored"] else pending).append(item)
        for cid in sorted(c for c in (set(active_captures) - live_cids) if c):
            item = _build_item(cid, brain_exists=(bx := _has_brain_transcript(brain_dir, cid)), orphan=not bx)
            (ignored if item["ignored"] else pending).append(item)
        for cid in sorted(c for c in (set(ignored_map) - set(active_captures) - live_cids - archived_cids) if c):
            if not _has_brain_transcript(brain_dir, cid):
                ignored.append(_build_item(cid, brain_exists=False, orphan=True))
        for cid in sorted(c for c in (set(active_hist) - live_cids - archived_cids - set(active_captures) - set(ignored_map)) if c):
            pending.append(_build_item(cid, brain_exists=_has_brain_transcript(brain_dir, cid), orphan=False))
    else:
        for cid in sorted(c for c in (set(active_captures) | ((set(ignored_map) | set(active_hist)) - archived_cids)) if c):
            item = _build_item(cid, brain_exists=False, orphan=(cid in active_captures or cid in ignored_map))
            (ignored if item["ignored"] else pending).append(item)

    sort_k = lambda e: (str(e.get("updated_at") or e.get("ignored_at") or ""), str(e.get("conversation_id") or ""))
    pending.sort(key=sort_k, reverse=True)
    ignored.sort(key=sort_k, reverse=True)
    return pending, ignored


def _workspace_dirs_from_meta(session_meta: Dict[str, Dict[str, Any]]) -> List[Path]:
    dirs, seen = [], set()
    for meta in session_meta.values():
        if (cwd := str(meta.get("cwd") or "").strip()) and (key := os.path.normcase(cwd)) not in seen:
            seen.add(key)
            dirs.append(Path(cwd).expanduser())
    return dirs


def _coerce_audits_dirs(raw: Any) -> Optional[List[Path]]:
    if isinstance(raw, (str, Path)):
        return [Path(raw).expanduser()]
    return [Path(p).expanduser() for p in raw if isinstance(p, (str, Path)) and str(p).strip()] if isinstance(raw, list) else None


def _audit_stat_tokens(audits_dirs: Optional[List[Path]], ws_dirs: List[Path]) -> List[Tuple[str, str]]:
    tokens: List[Tuple[str, str]] = []
    for r in discover_audit_roots(audits_dir=audits_dirs, workspace_dirs=ws_dirs if audits_dirs is None else None, include_cwd=False):
        try:
            for fp in sorted(r["path"].rglob("*.md")):
                if fp.is_file() and not fp.name.startswith("_") and not _path_safety.is_symlink_or_junction(fp):
                    rel = fp.resolve().relative_to(r["path"].resolve()).as_posix()
                    if "code/" not in rel.lower():
                        tokens.append((f"{r['root_id']}:{rel}", _stat_token(fp)))
        except (OSError, ValueError):
            continue
    return tokens


def _brain_stat_tokens(brain_dir: Optional[Path], *, only_cids: Optional[Sequence[str]] = None) -> List[str]:
    if brain_dir is None or not brain_dir.is_dir() or _path_safety.is_symlink_or_junction(brain_dir):
        return []
    if only_cids is not None:
        return [
            f"{c}:{_stat_token(brain_dir / c / '.system_generated' / 'logs' / 'transcript.jsonl')}"
            for c in sorted({str(x).strip() for x in only_cids if str(x).strip()})
            if "/" not in c and "\\" not in c and ".." not in c and not _path_safety.is_symlink_or_junction(brain_dir / c)
        ]
    try:
        return [f"{e.name}:{_stat_token(Path(e.path) / '.system_generated' / 'logs' / 'transcript.jsonl')}" for e in sorted(os.scandir(brain_dir), key=lambda d: d.name) if e.is_dir(follow_symlinks=False)]
    except OSError:
        return []


def _extract_str_tokens(val: Any) -> List[str]:
    if isinstance(val, str):
        return [s] if (s := val.strip()) else []
    if isinstance(val, dict):
        return [str(k).strip() for k in val if str(k).strip()]
    if isinstance(val, (list, tuple, set)):
        out: List[str] = []
        for elem in val:
            if isinstance(elem, str) and elem.strip():
                out.append(elem.strip())
            elif isinstance(elem, dict) and (name := str(elem.get("repo") or elem.get("name") or elem.get("workspace") or elem.get("project") or "").strip()):
                out.append(name)
        return out
    return []


def _item_workspace(item: Dict[str, Any], session_meta: Optional[Dict[str, Dict[str, Any]]] = None) -> str:
    if ws := str(item.get("workspace") or "").strip():
        return ws
    cid = str(item.get("conversation_id") or "").strip()
    cwd = str(item.get("cwd") or ((session_meta or {}).get(cid) or {}).get("cwd") or "").strip()
    if cwd and (name := Path(cwd).name.strip()):
        return name
    return str(item.get("project") or "").strip()


def _item_repos(item: Dict[str, Any], extra: Optional[Dict[str, Any]] = None) -> List[str]:
    seen, out = set(), []
    for src in ((item, extra) if isinstance(extra, dict) else (item,)):
        for key in ("project", "repo", "repository", "repos", "touched", "touched_repos", "bridge_workspaces", "workspace_kinds", "workspace_share_pct"):
            for tok in _extract_str_tokens(src.get(key)):
                if (cf := tok.casefold()) not in seen:
                    seen.add(cf)
                    out.append(tok)
    return out


def _build_workspace_catalog(
    *, all_records: Sequence[Dict[str, Any]], active_raw: Sequence[Dict[str, Any]],
    pending_raw: Sequence[Dict[str, Any]], ignored_raw: Sequence[Dict[str, Any]],
    session_meta: Dict[str, Dict[str, Any]], active_captures: Dict[str, Dict[str, Any]], audits_bundle: Dict[str, Any],
) -> Tuple[List[str], str, Dict[str, List[str]]]:
    ws_counts: Dict[str, Counter] = defaultdict(Counter)
    repo_counts: Dict[str, Dict[str, Counter]] = defaultdict(lambda: defaultdict(Counter))

    def _reg(raw_ws: str, item: Optional[Dict[str, Any]] = None, extra: Optional[Dict[str, Any]] = None) -> None:
        if not (ws := raw_ws.strip()):
            return
        ws_cf = ws.casefold()
        ws_counts[ws_cf][ws] += 1
        if item is not None:
            for r in _item_repos(item, extra):
                repo_counts[ws_cf][r.casefold()][r] += 1

    for rec in all_records:
        _reg(_item_workspace(rec, session_meta), rec)
    for item in (*active_raw, *pending_raw, *ignored_raw):
        _reg(_item_workspace(item, session_meta), item, active_captures.get(str(item.get("conversation_id") or "").strip()))
    for meta in session_meta.values():
        cwd = str(meta.get("cwd") or "").strip()
        _reg(Path(cwd).name.strip() if cwd else str(meta.get("project") or ""), meta)
    for entry in (*(audits_bundle.get("roots") or ()), *(audits_bundle.get("audits") or ())):
        if isinstance(entry, dict):
            _reg(str(entry.get("workspace") or ""))

    _pick = lambda cnts: min(cnts.items(), key=lambda kv: (-kv[1], kv[0] != kv[0].lower(), kv[0]))[0]
    ws_canon = {cf: _pick(cnts) for cf, cnts in ws_counts.items()}
    workspaces = sorted(ws_canon.values(), key=lambda s: (s.casefold(), s))
    repos_by_workspace = {ws: sorted((_pick(c) for c in repo_counts.get(ws.casefold(), {}).values()), key=lambda s: (s.casefold(), s)) for ws in workspaces}

    default_ws = ""
    if active_raw and (cand := _item_workspace(active_raw[0], session_meta)):
        default_ws = ws_canon.get(cand.casefold(), cand)
    elif all_records:
        latest = max(enumerate(all_records), key=lambda iv: (str(iv[1].get("ended_at") or iv[1].get("archived_at") or iv[1].get("started_at") or iv[1].get("added_at") or ""), iv[0]))[1]
        if cand := _item_workspace(latest, session_meta):
            default_ws = ws_canon.get(cand.casefold(), cand)
    elif session_meta:
        lm = max(session_meta.values(), key=lambda m: str(m.get("updated_at") or m.get("started_at") or ""))
        cwd = str(lm.get("cwd") or "").strip()
        if cand := (Path(cwd).name.strip() if cwd else str(lm.get("project") or "").strip()):
            default_ws = ws_canon.get(cand.casefold(), cand)
    if not default_ws and workspaces:
        default_ws = workspaces[0]
    return workspaces, default_ws, repos_by_workspace


def get_metrics_view(
    *, project: str = "", workspace: str = "", repo: str = "", limit: int = DEFAULT_LIMIT, q: str = "", since_signature: str = "",
    m_home: Path, audits_dirs: Optional[List[Path]] = None, brain_dir: Optional[Path] = None, include_pending: bool = True,
) -> Dict[str, Any]:
    eff_limit, project_clean, ws_clean, repo_clean, q_clean = _clamp_limit(limit), project.strip(), workspace.strip(), repo.strip(), q.strip()
    eff_include_pending = _coerce_bool_param(include_pending, True)
    eff_brain = Path(brain_dir).expanduser().resolve() if brain_dir is not None else None
    history_path, md_path, purge_path = m_home / "data" / "history.jsonl", m_home / "METRICS.md", m_home / PURGE_STATE_FILENAME
    session_meta = load_session_meta(m_home)
    ws_dirs = _workspace_dirs_from_meta(session_meta)
    active_captures = None if eff_include_pending else load_active_captures(m_home)
    brain_tokens = _brain_stat_tokens(eff_brain, only_cids=None if eff_include_pending else list(active_captures or ()))
    sig = _short_digest([
        str(m_home), str(eff_brain) if eff_brain is not None else "",
        project_clean.casefold(), ws_clean.casefold(), repo_clean.casefold(), eff_limit, q_clean.casefold(), int(eff_include_pending),
        _stat_token(history_path), _stat_token(m_home / "active_captures.json"), _stat_token(m_home / "ignored.json"),
        _stat_token(m_home / "session_meta.json"), _stat_token(purge_path), _stat_token(md_path), _stat_token(eff_brain),
        *brain_tokens, *_audit_stat_tokens(audits_dirs, ws_dirs),
    ])
    if since_signature and since_signature == sig:
        return {"changed": False, "unchanged": True, "signature": sig}

    warnings: List[str] = []
    all_records = _load_history_ro(history_path, warnings)
    if active_captures is None:
        active_captures = load_active_captures(m_home)
    purge_state = load_purge_state(m_home)
    audits_bundle = list_audits_bundle(records=all_records, audits_dir=audits_dirs, workspace_dirs=ws_dirs if audits_dirs is None else None, include_cwd=False)
    proj_cf, q_cf = project_clean.casefold(), q_clean.casefold()
    ws_cf = "" if ws_clean.casefold() in ("", "all") else ws_clean.casefold()
    repo_cf = "" if repo_clean.casefold() in ("", "all") else repo_clean.casefold()

    def _match_f(item: Dict[str, Any], *, extra: Optional[Dict[str, Any]] = None) -> bool:
        if proj_cf and str(item.get("project") or "").strip().casefold() != proj_cf:
            return False
        if ws_cf and _item_workspace(item, session_meta).casefold() != ws_cf:
            return False
        if repo_cf and repo_cf not in {r.casefold() for r in _item_repos(item, extra)}:
            return False
        return _matches_query(item, q_cf)

    filtered = [r for r in all_records if _match_f(r)]
    if eff_include_pending:
        ignored_map = load_ignored_sessions(m_home)
        pending_raw, ignored_raw = _derive_pending_states_ro(records=all_records, active_captures=active_captures, ignored_map=ignored_map, session_meta=session_meta, brain_dir=eff_brain, m_home=m_home, history_path=history_path)
    else:
        pending_raw, ignored_raw = [], []
    active_raw = build_active_sessions(active_captures=active_captures, records=all_records, session_meta=session_meta, brain_dir=eff_brain)
    workspaces, default_workspace, repos_by_workspace = _build_workspace_catalog(
        all_records=all_records, active_raw=active_raw, pending_raw=pending_raw, ignored_raw=ignored_raw,
        session_meta=session_meta, active_captures=active_captures, audits_bundle=audits_bundle,
    )
    matching_cids = {str(r.get("conversation_id") or "").strip() for r in filtered if str(r.get("conversation_id") or "").strip()}

    def _match_audit(audit: Dict[str, Any]) -> bool:
        a_ws = str(audit.get("workspace") or "").strip().casefold()
        if ws_cf and a_ws != ws_cf:
            return False
        if repo_cf:
            if a_ws == repo_cf or repo_cf in {r.casefold() for r in _item_repos(audit)}:
                return True
            return any(
                isinstance(ls, dict) and ((str(ls.get("conversation_id") or "").strip() in matching_cids) or str(ls.get("project") or "").strip().casefold() == repo_cf)
                for ls in (audit.get("linked_sessions") or ())
            )
        return True

    filtered_audits = [a for a in audits_bundle["audits"] if _match_audit(a)] if (ws_cf or repo_cf) else audits_bundle["audits"]
    filtered_index_audits = [ia for ia in audits_bundle["index_audits"] if str(ia.get("workspace") or "").strip().casefold() == ws_cf] if ws_cf else audits_bundle["index_audits"]
    payload: Dict[str, Any] = {
        "available": True, "changed": True, "unchanged": False, "signature": sig,
        "metrics_home": str(m_home), "metrics_md_uri": _file_uri_if_exists(md_path),
        "filters": {"project": project_clean, "workspace": ws_clean, "repo": repo_clean, "limit": eff_limit, "q": q_clean},
        "total_records": len(all_records), "total_matching": len(filtered), "truncated": False,
        "kpis": _compute_kpis(filtered), "efficiency": _summarize_efficiency(filtered), "analytics": build_analytics(filtered),
        "projects": sorted(_canonical_projects_map(all_records).values(), key=lambda s: (s.casefold(), s)),
        "workspaces": workspaces, "default_workspace": default_workspace, "repos_by_workspace": repos_by_workspace,
        "by_project": _aggregate_by_project(filtered), "by_workspace": _aggregate_by_workspace(filtered),
        "records": [{**r, "workspace": _item_workspace(r, session_meta)} for r in list(reversed(filtered))[:eff_limit]], "active_captures": active_captures,
        "active_sessions": [s for s in active_raw if _match_f(s, extra=active_captures.get(str(s.get("conversation_id") or "").strip()))],
        "pending_sessions": [p for p in pending_raw if _match_f(p)], "ignored_sessions": [i for i in ignored_raw if _match_f(i)],
        "audits": filtered_audits, "index_audit": filtered_index_audits[0] if filtered_index_audits else None, "index_audits": filtered_index_audits,
        "audit_links_by_session": build_audit_links_by_session(filtered_audits),
        "purge_state": purge_state, "warnings": warnings,
    }
    return _enforce_payload_budget(payload, ("records", "audits", "pending_sessions", "ignored_sessions", "active_sessions"))


def _strip_raw_trajectories(data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    return {
        k: ([{ak: av for ak, av in ag.items() if ak not in _TRAJECTORY_KEYS} if isinstance(ag, dict) else ag for ag in v[:MAX_AGENTS_IN_DETAIL]] if k == "agents" and isinstance(v, list) else v)
        for k, v in data.items() if k not in _TRAJECTORY_KEYS
    }


def get_session_detail_view(target: str, *, m_home: Path) -> Dict[str, Any]:
    if not (clean_target := str(target or "").strip()):
        return {"found": False, "error": "Target is required.", "warnings": []}
    warnings: List[str] = []
    rec, err = resolve_target_record(_load_history_ro(m_home / "data" / "history.jsonl", warnings), clean_target)
    if rec is None:
        return {"found": False, "target": clean_target, "error": err or "Session not found.", "warnings": warnings}
    cid, label = str(rec.get("conversation_id") or ""), str(rec.get("label") or str(rec.get("conversation_id") or "")[:8])
    slug = str(rec.get("detail_slug") or slugify_label(label, f"session-{cid[:8]}")).strip()
    reports_dir, detail_data, source, report_md_uri = (m_home / "reports").resolve(), dict(rec), "history_fallback", ""
    if not _SAFE_SLUG_RE.match(slug):
        warnings.append(f"Unsafe detail_slug {slug!r} ignored; using history fallback.")
    elif reports_dir.is_dir() and not _path_safety.is_symlink_or_junction(reports_dir):
        json_cand = reports_dir / f"{slug}.json"
        if _path_safety.is_symlink_or_junction(json_cand) or not _path_safety.is_within_root(reports_dir, json_cand):
            warnings.append(f"Confined report path check failed for {slug!r}; using history fallback.")
        elif json_cand.is_file():
            loaded, warn = _read_json_ro(json_cand)
            if warn:
                warnings.append(warn)
            if isinstance(loaded, dict):
                detail_data, source = _strip_raw_trajectories(loaded), "report_json"
            elif loaded is not None:
                warnings.append(f"Invalid structure in {json_cand.name}; using history fallback.")
        if _path_safety.is_within_root(reports_dir, md_cand := reports_dir / f"{slug}.md"):
            report_md_uri = _file_uri_if_exists(md_cand)
    normalize_diaulos_record(detail_data)
    result: Dict[str, Any] = {"found": True, "source": source, "summary_only": source == "history_fallback", "truncated": False, "target": clean_target, "slug": slug, "conversation_id": cid, "label": label, "report_md_uri": report_md_uri, "detail": detail_data, "record": rec, "warnings": warnings}
    _sz = lambda: len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    if _sz() >= MAX_PAYLOAD_BYTES and isinstance(detail_data.get("agents"), list):
        result["truncated"], detail_data["agents"] = True, detail_data["agents"][:20]
        while _sz() >= MAX_PAYLOAD_BYTES and detail_data["agents"]:
            detail_data["agents"] = detail_data["agents"][: len(detail_data["agents"]) // 2]
    return result


def get_audit_detail_view(rel_path: str, *, m_home: Path, audits_dirs: Optional[List[Path]]) -> Dict[str, Any]:
    clean = str(rel_path or "").strip()
    try:
        validated = _path_safety.validate_rel_member_path(clean, label="audit target")
    except ValueError as exc:
        return {"found": False, "path": clean, "error": str(exc)}
    rel_low = validated.lower().split(":", 1)[1] if ":" in validated else validated.lower()
    if rel_low == "code" or rel_low.startswith(("code/", "audits/code/")) or "/code/" in rel_low:
        return {"found": False, "path": validated, "error": "Access to audits/code/ is forbidden."}
    warnings: List[str] = []
    records = _load_history_ro(m_home / "data" / "history.jsonl", warnings)
    ws_dirs = _workspace_dirs_from_meta(load_session_meta(m_home))
    try:
        return {"found": True, "path": validated, **read_audit(validated, records=records, audits_dir=audits_dirs, workspace_dirs=ws_dirs if audits_dirs is None else None, include_cwd=False), "warnings": warnings}
    except (ValueError, FileNotFoundError, OSError) as exc:
        return {"found": False, "path": validated, "error": str(exc), "warnings": warnings}


def run_action(action: str, params: Dict[str, Any], *, m_home: Path, brain_dir: Path) -> Dict[str, Any]:
    clean_act = action.strip().lower()
    store_dir, history_path = resolve_store_paths(store_dir=m_home)
    target = str(params.get("target") or params.get("conversation_id") or params.get("slug") or params.get("detail_slug") or "").strip()
    try:
        s_mode = "continuous" if (params.get("continuous") or params.get("no_phases")) else (str(params["session_mode"]).strip().lower() if params.get("session_mode") is not None else None)
        if clean_act in ("record", "archive", "update"):
            cid_target = str(params.get("conversation_id") or target).strip()
            if not cid_target:
                raise ValueError("Target or conversation_id is required.")
            ws_raw, full, raw_from = str(params.get("workspace") or "").strip(), bool(params.get("full", False)), params.get("from_step")
            proj = str(params.get("project") or "").strip() or (Path(ws_raw).expanduser().name if ws_raw else "")
            from_step = raw_from if isinstance(raw_from, int) and not isinstance(raw_from, bool) else None
            slug_hint = str(params.get("detail_slug") or params.get("slug") or (target if params.get("conversation_id") and target != cid_target else "")).strip()
            saved_rec, _, _ = archive_conversation(
                cid_target, store_dir=store_dir, history_path=history_path, brain_dir=brain_dir, catalog_path=PLUGIN_ROOT / "config" / "pricing_catalog.json",
                label=str(params.get("label") or "").strip(), note=str(params.get("note") or "").strip(), gravity_window=not full, full_conversation=full,
                from_step=from_step, project=proj, force=bool(params.get("force", False)), update_sealed=(clean_act == "update" or bool(params.get("update", False))),
                detail_slug=slug_hint, session_mode=s_mode,
            )
            already = bool(saved_rec.get("already_archived"))
            msg = f"Session '{saved_rec.get('label')}' déjà enregistrée." if already else f"Session '{saved_rec.get('label')}' enregistrée."
            return {"ok": True, "action": clean_act, "conversation_id": saved_rec.get("conversation_id"), "detail_slug": saved_rec.get("detail_slug", ""), "already_archived": already, "record": saved_rec, "message": msg}
        if clean_act == "reopen":
            res = reopen_session_metrics(target, store_dir=store_dir, history_path=history_path, session_mode=s_mode)
            return {"ok": True, "action": clean_act, **res, "message": f"Session '{res.get('label') or res['conversation_id'][:8]}' rouverte en capture active."}
        if clean_act == "update-meta":
            updated_rec, _ = update_session_metadata(target, store_dir=store_dir, history_path=history_path, label=str(params["label"]) if params.get("label") is not None else None, project=str(params["project"]) if params.get("project") is not None else None, note=str(params["note"]) if params.get("note") is not None else None)
            return {"ok": True, "action": clean_act, "detail_slug": updated_rec.get("detail_slug", ""), "record": updated_rec, "message": f"Métadonnées de '{updated_rec.get('label')}' mises à jour."}
        if clean_act in ("ignore", "unignore"):
            cid = resolve_cid_for_lifecycle(str(params.get("conversation_id") or target), brain_dir, m_home)
            if clean_act == "ignore":
                return {"ok": True, "action": clean_act, "conversation_id": cid, "entry": ignore_session(cid, reason=str(params.get("reason") or ""), store_dir=store_dir), "message": f"Session '{cid[:8]}' masquée."}
            return {"ok": True, "action": clean_act, "conversation_id": cid, "removed": unignore_session(cid, store_dir=store_dir), "message": f"Session '{cid[:8]}' restaurée."}
        if clean_act == "remove":
            removed_rec, remaining = apply_remove(target, store_dir=store_dir, history_path=history_path, conversation_id=str(params.get("conversation_id") or "").strip(), purge_reports=bool(params.get("purge_reports", True)), purge_state=True, if_exists=True)
            already_absent, lbl = bool(removed_rec.get("already_absent", False)), removed_rec.get("label") or target
            return {"ok": True, "action": clean_act, "removed": removed_rec, "remaining": remaining, "already_absent": already_absent, "cleaned_sources": dict(removed_rec.get("cleaned_sources") or {}), "message": f"Session '{lbl}' déjà absente." if already_absent else f"Session '{lbl}' supprimée."}
        if clean_act == "purge":
            if params.get("confirm") is not True:
                raise ValueError("Confirmation (--confirm) is required for purge.")
            scope = params.get("scope").strip().lower() if isinstance(params.get("scope"), str) else ""
            if scope not in PURGE_SCOPES:
                raise ValueError(f"Invalid purge scope {params.get('scope')!r} (expected: {', '.join(PURGE_SCOPES)}).")
            ws_param = str(params.get("workspace") or "").strip()
            if ws_param and scope != "workspace":
                raise ValueError(f"--workspace requires --scope workspace (got scope={scope!r}).")
            return {"ok": True, "action": clean_act, **apply_purge(scope, store_dir=store_dir, brain_dir=brain_dir, history_path=history_path, workspace=ws_param), "message": f"Purge '{scope}' effectuée."}
        raise ValueError(f"Unsupported action: {action!r}")
    except (FileNotFoundError, KeyError, ValueError, RuntimeError, TimeoutError) as exc:
        return {"ok": False, "action": clean_act, "error": str(exc), "message": str(exc)}


def _read_request_payload(payload_arg: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    raw_text = payload_arg.strip() if payload_arg.strip() else _hook_rt.read_stdin_text(timeout_s=0.5)
    try:
        parsed = json.loads(raw_text) if raw_text else {}
    except ValueError:
        return {}, {}
    if not isinstance(parsed, dict):
        return {}, {}
    if "params" in parsed or "context" in parsed:
        return dict(parsed.get("params") if isinstance(parsed.get("params"), dict) else {}), dict(parsed.get("context") if isinstance(parsed.get("context"), dict) else {})
    return dict(parsed), {}


def _validate_jsonl_ro(path: Path) -> Tuple[int, Optional[str]]:
    if _path_safety.is_symlink_or_junction(path):
        return 0, f"{path} est un symlink (refusé en lecture seule)."
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        return 0, f"{path} illisible ({exc})."
    count = 0
    for idx, raw_ln in enumerate(lines, start=1):
        if not (line := raw_ln.lstrip("\ufeff").strip()):
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            return count, f"{path} ligne {idx} corrompue ({exc})."
        if not isinstance(obj, dict):
            return count, f"{path} ligne {idx} n'est pas un objet JSON."
        count += 1
    return count, None


def get_health_view(*, m_home: Path, raw_m_home: Optional[Path] = None) -> Dict[str, Any]:
    """Inspecte la santé du stockage metrics en lecture seule stricte (zéro symlink, zéro écriture)."""
    history_path, metrics_md = m_home / "data" / "history.jsonl", m_home / "METRICS.md"
    candidates = ([raw_m_home] if raw_m_home is not None else []) + [m_home, history_path.parent, history_path, metrics_md]
    if (sym_hit := next((p for p in candidates if _path_safety.is_symlink_or_junction(p)), None)) is not None:
        return {"ok": True, "status": "WARN", "summary": "symlink refusé", "warnings": [f"Module 'metrics' : {sym_hit} est un symlink ou une jonction (refusé en lecture seule)."]}
    if not (history_path.is_file() and metrics_md.is_file()):
        return {"ok": True, "status": "WARN", "summary": "history.jsonl/METRICS.md absent(s)", "warnings": [f"Module 'metrics' actif mais {history_path} ou {metrics_md} absent : exécutez /gravity-metrics pour initialiser la télémétrie."]}
    sessions, jerr = _validate_jsonl_ro(history_path)
    return {"ok": True, "status": "WARN", "summary": "history.jsonl invalide", "warnings": [f"Module 'metrics' : {jerr}"]} if jerr else {"ok": True, "status": "OK", "summary": f"{sessions} session(s)", "warnings": []}


def get_live_meta_view(*, m_home: Path, since_signature: str = "", raw_m_home: Optional[Path] = None) -> Dict[str, Any]:
    """Retourne `active_captures`, `session_meta` (worktrees filtrés) et index léger `recorded_by_cid`/`recent_archived` en RO strict."""
    cap_path, meta_path, hist_path, purge_path = m_home / "active_captures.json", m_home / "session_meta.json", m_home / "data" / "history.jsonl", m_home / PURGE_STATE_FILENAME
    sig_parts: List[Any] = [str(m_home), _stat_token(cap_path), _stat_token(meta_path), _stat_token(hist_path)]
    if purge_path.exists() or _path_safety.is_symlink_or_junction(purge_path):
        sig_parts.append(_stat_token(purge_path))
    sig = _short_digest(sig_parts)
    if since_signature and since_signature == sig:
        return {"ok": True, "changed": False, "unchanged": True, "signature": sig}
    warnings: List[str] = []
    if (sym_home := next((p for p in (raw_m_home, m_home) if p is not None and _path_safety.is_symlink_or_junction(p)), None)) is not None:
        return {"ok": True, "changed": True, "unchanged": False, "active_captures": {}, "session_meta": {}, "recorded_by_cid": {}, "recent_archived": [], "cleared_before": None, "cleared_before_epoch": None, "suppressed_cids": {}, "signature": sig, "warnings": [f"Refused symlink or junction: {sym_home.name}."]}

    def _load_map_ro(path: Path, key: str) -> Dict[str, Dict[str, Any]]:
        if _path_safety.is_symlink_or_junction(path):
            warnings.append(f"Refused symlink or junction: {path.name}.")
            return {}
        if not path.is_file():
            return {}
        raw, warn = _read_json_ro(path)
        if warn:
            warnings.append(warn)
        bucket = raw.get(key) if isinstance(raw, dict) and isinstance(raw.get(key), dict) else {}
        return {str(k): dict(v) for k, v in bucket.items() if isinstance(k, str) and k.strip() and isinstance(v, dict)}

    active_captures = _load_map_ro(cap_path, "captures")
    session_meta = {cid: meta for cid, meta in _load_map_ro(meta_path, "sessions").items() if not _tr_reader.is_worktree_path(str(meta.get("cwd") or ""))}
    recorded_by_cid, recent_archived = build_recorded_index(_load_history_ro(hist_path, warnings))
    purge_state = {"cleared_before": None, "cleared_before_epoch": None, "suppressed_cids": {}} if _path_safety.is_symlink_or_junction(purge_path) else load_purge_state(m_home)
    if _path_safety.is_symlink_or_junction(purge_path):
        warnings.append(f"Refused symlink or junction: {purge_path.name}.")
    return {"ok": True, "changed": True, "unchanged": False, "active_captures": active_captures, "session_meta": session_meta, "recorded_by_cid": recorded_by_cid, "recent_archived": recent_archived, "cleared_before": purge_state.get("cleared_before"), "cleared_before_epoch": purge_state.get("cleared_before_epoch"), "suppressed_cids": purge_state.get("suppressed_cids") or {}, "signature": sig, "warnings": warnings}


def main(argv: Optional[Sequence[str]] = None) -> int:
    _hook_rt.configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Gravity Metrics SPI-1 dashboard provider")
    for name, kw in (("--view", {"default": ""}), ("--since-signature", {"default": ""}), ("--project", {"default": None}), ("--workspace", {"default": None}), ("--repo", {"default": None}), ("--limit", {"type": int, "default": None}), ("--q", {"default": None}), ("--target", {"default": None}), ("--path", {"default": None}), ("--action", {"default": ""}), ("--scope", {"default": None}), ("--confirm", {"action": "store_true"}), ("--payload", {"default": ""}), ("--metrics-home", {"default": None}), ("--gravity-home", {"default": None}), ("--brain-dir", {"default": None}), ("--json", {"action": "store_true"})):
        parser.add_argument(name, **kw)
    args = parser.parse_args(argv)
    params, ctx = _read_request_payload(args.payload)
    raw_m_home = _raw_metrics_home(metrics_home=args.metrics_home or (str(ctx["metrics_home"]) if ctx.get("metrics_home") else None), gravity_home=args.gravity_home or (str(ctx["gravity_home"]) if ctx.get("gravity_home") else None))
    m_home, audits_dirs = raw_m_home.resolve(), _coerce_audits_dirs(ctx.get("audits_dirs"))
    brain_dir = Path(args.brain_dir).expanduser().resolve() if args.brain_dir else (Path(str(ctx["brain_dir"])).expanduser().resolve() if ctx.get("brain_dir") else default_brain_dir())

    if args.action:
        for k, v in (("target", args.target), ("scope", args.scope), ("workspace", args.workspace)):
            if v is not None:
                params[k] = v
        if args.confirm:
            params["confirm"] = True
        out = run_action(args.action, params, m_home=m_home, brain_dir=brain_dir)
    elif args.view == "health":
        out = get_health_view(m_home=m_home, raw_m_home=raw_m_home)
    elif args.view == "live-meta":
        out = get_live_meta_view(m_home=m_home, since_signature=args.since_signature or str(params.get("since_signature") or ""), raw_m_home=raw_m_home)
    elif args.view == "session-detail":
        out = get_session_detail_view(args.target if args.target is not None else str(params.get("target") or ""), m_home=m_home)
    elif args.view == "audit-detail":
        out = get_audit_detail_view(args.path or args.target or str(params.get("path") or params.get("audit_id") or ""), m_home=m_home, audits_dirs=audits_dirs)
    elif args.view in ("metrics", ""):
        out = get_metrics_view(
            project=args.project if args.project is not None else str(params.get("project") or ""),
            workspace=args.workspace if args.workspace is not None else str(params.get("workspace") or ""),
            repo=args.repo if args.repo is not None else str(params.get("repo") or ""),
            limit=args.limit if args.limit is not None else params.get("limit", DEFAULT_LIMIT),
            q=args.q if args.q is not None else str(params.get("q") or ""),
            since_signature=args.since_signature, m_home=m_home, audits_dirs=audits_dirs, brain_dir=brain_dir,
            include_pending=_coerce_bool_param(params.get("include_pending"), True),
        )
    else:
        out = {"available": False, "error": f"Unknown view: {args.view!r}"}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
