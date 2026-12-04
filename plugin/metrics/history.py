#!/usr/bin/env python3
"""Gestion de l'historique multi-sessions JSONL et verrous fail-closed (100 % stdlib)."""

import contextlib
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import sys
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

_atomic_io = importlib.import_module("_shared.atomic_io")
_file_lock = importlib.import_module("_shared.file_lock")
_token_eff = importlib.import_module("_shared.token_efficiency")

from .collector import _fmt_iso_utc, slugify_label
from .diaulos_metrics import normalize_diaulos_block
from .pricing import SCHEMA_VERSION, extract_record_tokens, safe_int


@contextlib.contextmanager
def history_lock(
    history_path: Union[Path, str],
    timeout_s: float = 5.0,
) -> Iterator[None]:
    """Verrou fichier inter-processus fail-closed (Windows/POSIX) pour history.jsonl."""
    lock_path = Path(history_path).with_suffix(".lock")
    with _file_lock.exclusive_file_lock(lock_path, timeout_s=timeout_s):
        yield


def to_session_record(
    metrics: Dict[str, Any],
    *,
    label: str = "",
    note: str = "",
) -> Dict[str, Any]:
    """Convertit les métriques complètes d'un run en entrée compacte pour history.jsonl."""
    s = metrics["summary"]
    c = s["cost_usd"]
    p = s.get("cost_usd_projection") or {}
    eff = metrics["efficiency_and_waste"]
    by_model = metrics.get("by_model") or {}
    win = metrics.get("window") or {}

    if by_model:
        primary_model = max(
            by_model.items(),
            key=lambda kv: (kv[1]["calls"], kv[1]["cost_usd"]["total_usd"]),
        )[0]
    else:
        primary_model = "unknown"

    models_compact: Dict[str, Dict[str, Any]] = {}
    for m_name, m_data in by_model.items():
        if not isinstance(m_data, dict):
            continue
        m_in = int(m_data.get("input_tokens") or 0)
        m_cache = int(m_data.get("cache_read_tokens") or 0)
        m_out = int(m_data.get("output_tokens") or 0)
        m_tot = int(m_data["total_tokens"]) if m_data.get("total_tokens") is not None else (m_in + m_cache + m_out)
        m_useful = int(m_data["useful_tokens"]) if m_data.get("useful_tokens") is not None else (m_in + m_out)
        m_cost = m_data.get("cost_usd")
        m_cost_val = float(m_cost.get("total_usd") or 0.0) if isinstance(m_cost, dict) else float(m_cost or 0.0)
        m_agents = m_data.get("agents_using") if m_data.get("agents_using") is not None else m_data.get("agents")
        models_compact[m_name] = {
            "calls": int(m_data.get("calls") or 0),
            "agents": int(m_agents or 0),
            "tokens": m_tot,
            "useful_tokens": m_useful,
            "cost_usd": m_cost_val,
        }
    cat_shares = {
        cat: data["cost_share_pct"]
        for cat, data in (metrics.get("by_category") or {}).items()
    }
    cat_tokens: Dict[str, Dict[str, int]] = {}
    for cat, data in (metrics.get("by_category") or {}).items():
        if not isinstance(data, dict):
            continue
        c_in = int(data.get("input_tokens") or 0)
        c_cache = int(data.get("cache_read_tokens") or 0)
        c_out = int(data.get("output_tokens") or 0)
        c_tot = int(data["total_tokens"]) if data.get("total_tokens") is not None else (c_in + c_cache + c_out)
        c_useful = int(data["useful_tokens"]) if data.get("useful_tokens") is not None else (c_in + c_out)
        cat_tokens[cat] = {
            "agents": int(data.get("agents") or 0),
            "tokens": c_tot,
            "useful_tokens": c_useful,
        }

    cid = metrics["root_conversation_id"]
    resolved_label = (label or metrics.get("label") or f"run-{cid[:8]}").strip()
    now_iso = _fmt_iso_utc(datetime.now(timezone.utc))

    bridge_meta = metrics.get("bridge") or {}
    agents_list = metrics.get("agents") or []
    bridge_children_count = int(
        bridge_meta["children_count"]
        if bridge_meta.get("children_count") is not None
        else sum(1 for a in agents_list if a.get("source") == "bridge")
    )
    bridge_workspaces = list(
        bridge_meta.get("workspaces")
        or sorted(
            {
                str(a.get("bridge_workspace") or a.get("workspace") or "").strip()
                for a in agents_list
                if a.get("source") == "bridge"
                and str(a.get("bridge_workspace") or a.get("workspace") or "").strip()
            }
        )
    )
    workspace_shares = {
        ws: data["cost_share_pct"]
        for ws, data in (metrics.get("by_workspace") or {}).items()
    }
    workspace_kinds = {
        ws: str(data.get("workspace_kind") or "code")
        for ws, data in (metrics.get("by_workspace") or {}).items()
        if isinstance(data, dict)
    }
    tech_sig = metrics.get("technical_signals") or s
    eff_raw = metrics.get("efficiency") or s.get("efficiency") or (tech_sig.get("efficiency") if isinstance(tech_sig, dict) else None)
    auto_c = int(
        tech_sig.get("auto_compact_count")
        if isinstance(tech_sig, dict) and tech_sig.get("auto_compact_count") is not None
        else ((eff_raw.get("auto_compact_count") if isinstance(eff_raw, dict) else 0) or 0)
    )
    manual_c = int(
        tech_sig.get("manual_compact_count")
        if isinstance(tech_sig, dict) and tech_sig.get("manual_compact_count") is not None
        else ((eff_raw.get("manual_compact_count") if isinstance(eff_raw, dict) else 0) or 0)
    )
    comp_c = int(
        tech_sig.get("compaction_count")
        if isinstance(tech_sig, dict) and tech_sig.get("compaction_count") is not None
        else ((eff_raw.get("compaction_count") if isinstance(eff_raw, dict) else 0) or 0)
    )
    if isinstance(eff_raw, dict):
        eff_out = dict(eff_raw)
    else:
        eff_out = _token_eff.finalize_efficiency(_token_eff.new_efficiency_acc())
        eff_out["auto_compact_count"] = auto_c
        eff_out["manual_compact_count"] = manual_c
        eff_out["compaction_count"] = comp_c
    ms_raw = metrics.get("milestones") or {}
    ms_compact = None
    if isinstance(ms_raw, dict) and isinstance(ms_raw.get("phases"), list):
        ms_compact = {
            "mode": str(ms_raw.get("mode") or "2_phases"),
            "current_phase": str(ms_raw.get("current_phase") or ""),
            "phases": [
                {
                    "id": str(ph.get("id") or ""),
                    "label": str(ph.get("label") or ""),
                    "status": str(ph.get("status") or "pending"),
                    "agents": int(ph.get("agents") or 0),
                    "llm_calls": int(ph.get("llm_calls") or 0),
                    "tokens": int(ph.get("tokens") or 0),
                    "cost_usd": float(ph.get("cost_usd") or 0.0),
                    "cost_2027_usd": float(ph.get("cost_2027_usd") or 0.0),
                    "cost_share_pct": float(ph.get("cost_share_pct") or 0.0),
                }
                for ph in ms_raw["phases"]
                if isinstance(ph, dict)
            ],
        }

    rec_out = {
        "schema_version": SCHEMA_VERSION,
        "status": "archived",
        "added_at": now_iso,
        "archived_at": now_iso,
        "label": resolved_label,
        "detail_slug": slugify_label(resolved_label, f"session-{cid[:8]}"),
        "conversation_id": cid,
        "note": note.strip(),
        "project": str(metrics.get("project") or ""),
        "gravity_profile": str(metrics.get("gravity_profile") or ""),
        "window_mode": str(win.get("mode") or "full_conversation"),
        "window_start_step": win.get("start_step_index"),
        "pricing_profile": metrics["pricing_profile"],
        "started_at": s["first_ts"],
        "ended_at": s["last_ts"],
        "wall_clock_s": s["wall_clock_s"],
        "active_s": s.get("active_s", s["wall_clock_s"]),
        "sum_agent_active_s": s.get("sum_agent_active_s", 0.0),
        "parallelism_factor": s.get("parallelism_factor", 1.0),
        "execution_mode": s.get("execution_mode", "single"),
        "features_used": s.get("features_used", ["single"]),
        "bridge_children_count": bridge_children_count,
        "bridge_workspaces": bridge_workspaces,
        "workspace_share_pct": workspace_shares,
        "workspace_kinds": workspace_kinds,
        "thinking_calls": int(tech_sig.get("thinking_calls") or 0),
        "thinking_est_tokens": int(tech_sig.get("thinking_est_tokens") or 0),
        "auto_compact_count": auto_c,
        "manual_compact_count": manual_c,
        "compaction_count": comp_c,
        "efficiency": eff_out,
        "latency_avg_ms": float(tech_sig.get("latency_avg_ms") or 0.0),
        "latency_p50_ms": int(tech_sig.get("latency_p50_ms") or 0),
        "latency_p95_ms": int(tech_sig.get("latency_p95_ms") or 0),
        "primary_model": primary_model,
        "models": models_compact,
        "agents": s["total_agents"],
        "max_depth": s["max_tree_depth"],
        "llm_calls": s["total_llm_calls"],
        "tool_calls": s["total_tool_calls"],
        "user_inputs": s["total_user_inputs"],
        "error_steps": s["total_error_steps"],
        "error_rate_pct": s["error_rate_pct"],
        "input_tokens": s["input_tokens"],
        "cache_read_tokens": s["cache_read_tokens"],
        "output_tokens": s["output_tokens"],
        "total_tokens": s["total_tokens"],
        "cache_hit_rate_pct": s["cache_hit_rate_pct"],
        "max_context_tokens": eff["context_bloat"]["max_context_tokens_overall"],
        "cost_usd": c["total_usd"],
        "cost_input_usd": c["input_usd"],
        "cost_cache_usd": c["cache_read_usd"],
        "cost_output_usd": c["output_usd"],
        "cache_savings_usd": c["cache_savings_usd"],
        "cost_2027_usd": p.get("total_usd", 0.0),
        "category_share_pct": cat_shares,
        "category_tokens": cat_tokens,
        "duplicate_spawns": eff["duplicate_role_spawns"]["duplicate_agent_count"],
        "rewind_calls": eff["rewind_waste"]["rewind_calls"],
        "interrupted_agents": eff["interrupted_agents"]["count"],
    }
    root_ag = next(
        (a for a in agents_list if isinstance(a, dict) and a.get("conversation_id") == cid),
        None,
    )
    root_last_step = metrics.get("root_last_step_index")
    if not _is_int_step(root_last_step):
        cand_step = root_ag.get("last_step_index") if isinstance(root_ag, dict) else None
        root_last_step = cand_step if _is_int_step(cand_step) else None
    root_llm_calls = metrics.get("root_llm_calls")
    if not _is_int_step(root_llm_calls):
        cand_calls = root_ag.get("llm_calls") if isinstance(root_ag, dict) else None
        root_llm_calls = int(cand_calls) if _is_int_step(cand_calls) else None
    if root_last_step is not None:
        rec_out["root_last_step_index"] = root_last_step
    if root_llm_calls is not None:
        rec_out["root_llm_calls"] = root_llm_calls
    if ms_compact is not None:
        rec_out["current_phase"] = ms_compact["current_phase"]
        rec_out["milestones"] = ms_compact
    rec_out["diaulos"] = normalize_diaulos_block(
        metrics.get("diaulos"),
        fallback_user_inputs=s.get("total_user_inputs"),
    )
    return rec_out


def load_history(history_path: Union[Path, str]) -> List[Dict[str, Any]]:
    """Charge la liste chronologique des sessions depuis history.jsonl (rétrocompatible 2.0.0)."""
    hpath = Path(history_path)
    if not hpath.is_file():
        return []
    records: List[Dict[str, Any]] = []
    for raw_line in hpath.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("conversation_id"):
            if not obj.get("status"):
                obj["status"] = "archived"
            records.append(obj)
    return records


def _is_int_step(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def find_archived_session(
    records: List[Dict[str, Any]],
    conversation_id: str,
    window_start_step: Optional[int],
    window_end_step: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Retourne l'enregistrement archivé correspondant à `(conversation_id, window_start_step)` (tolérance ±2 steps ou chevauchement d'intervalle scellé) ou couvert par `--full`."""
    exact_match: Optional[Dict[str, Any]] = None
    tolerant_match: Optional[Dict[str, Any]] = None
    tolerant_dist = 3
    overlap_match: Optional[Dict[str, Any]] = None
    full_match: Optional[Dict[str, Any]] = None
    any_match: Optional[Dict[str, Any]] = None

    for rec in records:
        if (
            rec.get("conversation_id") != conversation_id
            or str(rec.get("status") or "archived").lower() != "archived"
        ):
            continue
        rec_wstep = rec.get("window_start_step")
        if rec_wstep == window_start_step:
            exact_match = dict(rec)
            break
        if _is_int_step(window_start_step) and _is_int_step(rec_wstep):
            dist = abs(rec_wstep - window_start_step)
            if dist <= 2 and dist < tolerant_dist:
                tolerant_dist = dist
                tolerant_match = dict(rec)
            rec_end = rec.get("root_last_step_index")
            if _is_int_step(rec_end) and rec_end >= rec_wstep and overlap_match is None:
                eff_win_end = (
                    window_end_step
                    if (_is_int_step(window_end_step) and window_end_step >= window_start_step)
                    else window_start_step
                )
                if window_start_step <= rec_end and eff_win_end >= rec_wstep:
                    overlap_match = dict(rec)
        if rec_wstep is None and full_match is None:
            full_match = dict(rec)
        if any_match is None:
            any_match = dict(rec)

    if exact_match is not None:
        return exact_match
    if tolerant_match is not None:
        return tolerant_match
    if overlap_match is not None:
        return overlap_match
    if full_match is not None:
        return full_match
    if window_start_step is None and any_match is not None:
        return any_match
    return None


def save_history(history_path: Union[Path, str], records: List[Dict[str, Any]]) -> None:
    """Sauvegarde atomiquement la liste des sessions dans history.jsonl (UTF-8 sans BOM, LF)."""
    hpath = Path(history_path)
    payload = (
        "\n".join(json.dumps(rec, ensure_ascii=False) for rec in records) + "\n"
        if records
        else ""
    )
    _atomic_io.write_text_atomic(hpath, payload)


def _parse_iso_epoch(ts: str) -> Optional[float]:
    raw = str(ts or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def record_max_timestamp(rec: Dict[str, Any]) -> Tuple[float, str]:
    """Retourne `(epoch, iso)` maximal parmi `ended_at`, `archived_at`, `added_at`, `started_at`."""
    best_epoch = float("-inf")
    best_iso = ""
    for field in ("ended_at", "archived_at", "added_at", "started_at"):
        ts = str(rec.get(field) or "").strip()
        if not ts:
            continue
        ep = _parse_iso_epoch(ts)
        if ep is not None:
            if ep > best_epoch or (ep == best_epoch and ts > best_iso):
                best_epoch, best_iso = ep, ts
        elif best_epoch == float("-inf") and ts > best_iso:
            best_iso = ts
    return best_epoch, best_iso


def build_recorded_index(
    records: Sequence[Dict[str, Any]],
    *,
    recent_limit: int = 30,
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """Construit l'index léger `recorded_by_cid` (max timestamp multi-fenêtres) et `recent_archived`."""
    best_by_cid: Dict[str, Tuple[Tuple[int, float, str, int], Dict[str, Any]]] = {}
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        cid = str(rec.get("conversation_id") or "").strip()
        if not cid:
            continue
        status = str(rec.get("status") or "archived").strip().lower() or "archived"
        label = str(rec.get("label") or "").strip()
        slug = str(rec.get("detail_slug") or "").strip() or slugify_label(label, f"session-{cid[:8]}")
        archived_at = str(rec.get("archived_at") or (rec.get("added_at") if status == "archived" else "") or "").strip()
        _, _, tot_tokens, useful_tokens = extract_record_tokens(rec)
        raw_ui = rec.get("user_inputs")
        raw_feats = rec.get("features_used")
        raw_rls = rec.get("root_last_step_index")
        summary = {
            "conversation_id": cid,
            "label": label,
            "project": str(rec.get("project") or "").strip(),
            "status": status,
            "detail_slug": slug,
            "ended_at": str(rec.get("ended_at") or "").strip(),
            "archived_at": archived_at,
            "total_tokens": tot_tokens,
            "useful_tokens": useful_tokens,
            "agents": safe_int(rec.get("agents")),
            "primary_model": str(rec.get("primary_model") or "").strip(),
            "current_phase": str(rec.get("current_phase") or "").strip(),
            "window_mode": str(rec.get("window_mode") or "").strip(),
            "features_used": (
                [str(f).strip() for f in raw_feats if isinstance(f, str) and f.strip()]
                if isinstance(raw_feats, list)
                else None
            ),
            "user_inputs": safe_int(raw_ui) if (raw_ui is not None and not isinstance(raw_ui, bool)) else None,
            "root_last_step_index": raw_rls if _is_int_step(raw_rls) else None,
            "auto_compact_count": safe_int(rec.get("auto_compact_count")),
            "manual_compact_count": safe_int(rec.get("manual_compact_count")),
            "compaction_count": safe_int(rec.get("compaction_count")),
        }
        max_ep, max_iso = record_max_timestamp(rec)
        cand_key = (1 if status == "archived" else 0, max_ep, max_iso, idx)
        prev = best_by_cid.get(cid)
        if prev is None or cand_key > prev[0]:
            best_by_cid[cid] = (cand_key, summary)

    recorded_by_cid = {cid: entry for cid, (_, entry) in best_by_cid.items()}
    archived_items = [
        (key, entry)
        for key, entry in best_by_cid.values()
        if entry["status"] == "archived"
    ]
    archived_items.sort(key=lambda item: (item[0][1], item[0][2], item[1]["conversation_id"]), reverse=True)
    cap = max(0, int(recent_limit))
    recent_archived = [entry for _, entry in archived_items[:cap]]
    return recorded_by_cid, recent_archived


def resolve_session_index(records: List[Dict[str, Any]], key: str) -> int:
    """Trouve l'indice le plus récent d'une session par label, detail_slug, UUID ou préfixe unique."""
    target = key.strip()
    if not target:
        raise KeyError("Clé de session vide.")

    rev_indices = range(len(records) - 1, -1, -1)
    for idx in rev_indices:
        rec = records[idx]
        if (
            rec.get("label") == target
            or rec.get("detail_slug") == target
            or rec.get("conversation_id") == target
        ):
            return idx

    t_low = target.lower()
    for idx in rev_indices:
        rec = records[idx]
        if (
            str(rec.get("label") or "").lower() == t_low
            or str(rec.get("detail_slug") or "").lower() == t_low
        ):
            return idx

    for idx in rev_indices:
        if str(records[idx].get("conversation_id") or "").lower() == t_low:
            return idx

    prefix_by_cid: Dict[str, int] = {}
    for idx in rev_indices:
        cid = str(records[idx].get("conversation_id") or "").strip()
        if cid.lower().startswith(t_low):
            prefix_by_cid.setdefault(cid, idx)
    if not prefix_by_cid:
        raise KeyError(f"Session introuvable : {key!r}")
    if len(prefix_by_cid) > 1:
        raise ValueError(f"Plusieurs sessions correspondent à {key!r} ; précisez le label complet.")
    return next(iter(prefix_by_cid.values()))


def upsert_session(records: List[Dict[str, Any]], record: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Ajoute ou met à jour une session dans la liste historique (tolérance ±2 steps sans doublon)."""
    updated = [dict(r) for r in records]
    new_rec = dict(record)
    new_cid = new_rec.get("conversation_id")
    new_wstep = new_rec.get("window_start_step")

    match_idx: Optional[int] = None
    for idx, r in enumerate(updated):
        if r.get("conversation_id") == new_cid and r.get("window_start_step") == new_wstep:
            match_idx = idx
            break
    if match_idx is None and _is_int_step(new_wstep):
        best_dist = 3
        for idx, r in enumerate(updated):
            if r.get("conversation_id") != new_cid:
                continue
            r_wstep = r.get("window_start_step")
            if _is_int_step(r_wstep):
                dist = abs(r_wstep - new_wstep)
                if dist <= 2 and dist < best_dist:
                    best_dist = dist
                    match_idx = idx
    if match_idx is None and new_rec.get("label"):
        for idx, r in enumerate(updated):
            if r.get("label") == new_rec.get("label"):
                match_idx = idx
                break

    if match_idx is not None:
        updated[match_idx] = new_rec
    else:
        updated.append(new_rec)
    return updated


def remove_session(records: List[Dict[str, Any]], key: str) -> List[Dict[str, Any]]:
    """Supprime une session par label ou préfixe d'UUID."""
    idx = resolve_session_index(records, key)
    return [dict(r) for i, r in enumerate(records) if i != idx]
