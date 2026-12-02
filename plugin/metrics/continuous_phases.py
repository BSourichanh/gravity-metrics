#!/usr/bin/env python3
"""Détection du mode continu (`/goal`, échanges pairs) et ventilation step-by-step par activité (100 % stdlib)."""

from collections import defaultdict
from datetime import datetime
import importlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

parse_iso_ts = importlib.import_module("_shared.transcript_reader").parse_iso_ts

from .lifecycle import normalize_session_mode
from .pricing import classify_agent
from .prompt_classifier import (
    _extract_shell_command_str,
    _parse_tool_call_args,
    _split_shell_segments,
    extract_user_request_text,
)
from .transcript_index import (
    intervals_duration_s,
    is_active_step_gap,
    merge_active_intervals,
)

CONTINUOUS_ACTIVITIES: Tuple[Tuple[str, str], ...] = (
    ("conception", "Conception"),
    ("planification", "Planification"),
    ("production", "Production"),
    ("validation", "Validation"),
)
_ACTIVITY_TIE_PRIORITY = {
    "production": 4,
    "validation": 3,
    "planification": 2,
    "conception": 1,
}

_CONCEPTION_AGENT_TYPES = frozenset({"research", "discovery", "teamwork_explorer", "teamwork_spec_miner"})
_PLAN_AGENT_TYPES = frozenset({"planner", "teamwork_interviewer"})
_VERIF_AGENT_TYPES = frozenset({"reviewer", "teamwork_reviewer", "teamwork_challenger", "teamwork_auditor"})

_GOAL_CMD_RE = re.compile(r"^/goal(?::[a-z0-9_-]+)?(?:\s|$)", re.IGNORECASE)
_BRIDGE_MSG_TAG_RE = re.compile(r"<bridge-message\b", re.IGNORECASE)
_BRIDGE_SEND_CMD_RE = re.compile(r"\bbridge\.py\b[^\n;|&]*\bsend\b", re.IGNORECASE)
_ARCHITECT_CMD_RE = re.compile(r"^/gravity-architect(?::gravity-architect)?(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)
_ARCHITECT_CONSULTATIVE_SUBCMDS = frozenset({"init", "add", "sync", "status", "archive", "audit", "help"})
_ARCHITECT_SPEC_RE = re.compile(r"^/gravity-architect(?::gravity-architect)?\s+spec\b", re.IGNORECASE)
_PLAN_PROMPT_RE = re.compile(
    r"^/(?:plan(?::[a-z0-9_-]+)?|grill-me(?::[a-z0-9_-]+)?|"
    r"gravity-architect(?::gravity-architect)?\s+(?:handoff|tasks?|plan))\b",
    re.IGNORECASE,
)

_WRITE_TOOLS = frozenset({"write_file", "write_to_file", "edit_file", "replace_file_content", "multi_replace_file_content"})
_READ_TOOLS = frozenset({"read_file", "view_file", "list_dir", "grep_search", "find_by_name", "search_web", "web_search"})
_PLAN_TOOLS = frozenset({"update_steps", "exit_plan_mode", "ask_question"})
_SHELL_TOOLS = frozenset({"run_command", "execute_command", "bash", "shell"})
_DISPATCH_TOOLS = frozenset({"invoke_subagent", "swarm", "run_workflow"})

_PLAN_PATH_RE = re.compile(r"(?:^|/)tasks/", re.IGNORECASE)
_AUDIT_PATH_RE = re.compile(r"(?:^|/)audits/", re.IGNORECASE)
_CONCEPTION_PATH_RE = re.compile(
    r"(?:^|/)(?:specs|tracking|docs)/|(?:^|/)(?:ECOSYSTEM|ROADMAP|README)\.md$",
    re.IGNORECASE,
)
_VALIDATION_CMD_RE = re.compile(
    r"(?:\b(?:validate\.py|unittest|pytest|audit_ecosystem\.py|ecosystem_install\.py|"
    r"ruff\s+check|mypy|flake8|tsc)\b|\bagy\s+plugin\s+validate\b|"
    r"\b(?:npm|pnpm|yarn|cargo|go)\s+test\b|\bgit\b[^\n;|&]*\bpush\b)",
    re.IGNORECASE,
)
_PLAN_CMD_RE = re.compile(r"\b(?:waves\.py|sync_tracking\.py)\b", re.IGNORECASE)
_READONLY_SHELL_RE = re.compile(
    r"^\s*(?:git\s+(?:status|diff|log|show|branch|rev-parse)\b|"
    r"(?:rg|grep|find|ls|wc|cat|head|tail|pwd)\b|[^\n;|&]*\bbridge\.py\b[^\n;|&]*\blist\b)",
    re.IGNORECASE,
)


def _read_window_steps(
    root_transcript_path: Optional[Union[Path, str]],
    start_line_idx: int = 0,
    end_line_idx: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Lit les steps bruts du transcript racine dans `[start_line_idx, end_line_idx)`."""
    if not root_transcript_path:
        return []
    tpath = Path(root_transcript_path)
    if not tpath.is_file():
        return []
    steps: List[Dict[str, Any]] = []
    try:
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
                raw_step = obj.get("step_index")
                step_idx = raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else None
                steps.append(
                    {
                        "line_idx": line_idx,
                        "step_index": step_idx,
                        "type": str(obj.get("type") or ""),
                        "status": str(obj.get("status") or ""),
                        "created_at": obj.get("created_at"),
                        "dt": parse_iso_ts(obj.get("created_at")),
                        "content": str(obj.get("content") or ""),
                        "tool_calls": obj.get("tool_calls") if isinstance(obj.get("tool_calls"), list) else [],
                    }
                )
    except OSError:
        return []
    return steps


def _steps_from_win_entries(win_entries: Optional[Sequence[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Construit une représentation de repli depuis `win_entries` si le JSONL brut est absent."""
    out: List[Dict[str, Any]] = []
    for e in win_entries or ():
        if not isinstance(e, dict):
            continue
        tool_calls: List[Dict[str, Any]] = []
        for tn in e.get("tool_names") or ():
            if tn:
                tool_calls.append({"name": str(tn), "arguments": {}})
        if e.get("has_push_or_verif"):
            tool_calls.append({"name": "run_command", "arguments": {"CommandLine": "python3 -m unittest"}})
        if e.get("has_plan_signal") and "update_steps" not in (e.get("tool_names") or ()):
            tool_calls.append({"name": "update_steps", "arguments": {}})
        if e.get("has_direct_edit_tool") and not any(t in _WRITE_TOOLS for t in (e.get("tool_names") or ())):
            tool_calls.append({"name": "edit_file", "arguments": {"Path": "plugin/code.py"}})
        out.append(
            {
                "line_idx": int(e.get("line_idx") or 0),
                "step_index": e.get("step_index") if isinstance(e.get("step_index"), int) else None,
                "type": str(e.get("type") or ""),
                "status": str(e.get("status") or ""),
                "created_at": e.get("created_at"),
                "dt": parse_iso_ts(e.get("created_at")),
                "content": str(e.get("clean_prompt") or ""),
                "tool_calls": tool_calls,
                "_entry": e,
            }
        )
    return out


def _is_non_consultative_architect_prompt(prompt_text: str) -> Tuple[bool, str]:
    """Retourne `(is_arch_session_cmd, subcmd)` pour un prompt utilisateur nettoyé."""
    m = _ARCHITECT_CMD_RE.match(prompt_text.strip())
    if m is None:
        return False, ""
    rest = (m.group(1) or "").strip()
    if not rest:
        return False, ""
    head = rest.split()[0].strip().lower()
    if head in _ARCHITECT_CONSULTATIVE_SUBCMDS:
        return False, head
    return True, head


def _classify_agent_activity(ag: Dict[str, Any]) -> str:
    """Classe un agent enfant dans l'une des 4 activités continues."""
    tn = str(ag.get("type_name") or "").strip().lower()
    rl = str(ag.get("role") or "").strip().lower()
    cat = classify_agent(tn, rl)
    if tn in _VERIF_AGENT_TYPES or cat == "verification":
        return "validation"
    if tn in _PLAN_AGENT_TYPES or "planner" in rl:
        return "planification"
    if tn in _CONCEPTION_AGENT_TYPES or cat == "discovery":
        return "conception"
    return "production"


def _classify_step_activity(
    step: Dict[str, Any],
    *,
    spawned_agents: Sequence[Dict[str, Any]] = (),
    fallback_activity: str = "conception",
) -> str:
    """Détermine l'activité (`conception|planification|production|validation`) d'un step `PLANNER_RESPONSE`."""
    scores: Dict[str, int] = defaultdict(int)
    max_w: Dict[str, int] = defaultdict(int)

    def _add_signal(act: str, weight: int) -> None:
        scores[act] += weight
        if weight > max_w[act]:
            max_w[act] = weight

    for tc in step.get("tool_calls") or ():
        if not isinstance(tc, dict):
            continue
        tname = str(tc.get("name") or "").strip().lower()
        if not tname:
            continue
        args = _parse_tool_call_args(tc)
        if tname in _WRITE_TOOLS:
            raw_path = str(
                args.get("Path") or args.get("TargetFile") or args.get("AbsolutePath")
                or args.get("path") or args.get("file_path") or args.get("target_file") or ""
            ).replace("\\", "/").strip()
            if _PLAN_PATH_RE.search(raw_path):
                _add_signal("planification", 4)
            elif _AUDIT_PATH_RE.search(raw_path):
                _add_signal("validation", 4)
            elif _CONCEPTION_PATH_RE.search(raw_path):
                _add_signal("conception", 4)
            else:
                _add_signal("production", 5)
        elif tname in _SHELL_TOOLS:
            cmd = _extract_shell_command_str(tc)
            segments = _split_shell_segments(cmd) or ([cmd] if cmd else [])
            for seg in segments:
                if _VALIDATION_CMD_RE.search(seg):
                    _add_signal("validation", 5)
                elif _PLAN_CMD_RE.search(seg):
                    _add_signal("planification", 4)
                elif _READONLY_SHELL_RE.match(seg):
                    _add_signal("conception", 2)
                elif _BRIDGE_SEND_CMD_RE.search(seg):
                    _add_signal("production", 1)
                elif seg.strip():
                    _add_signal("production", 3)
        elif tname in _PLAN_TOOLS:
            _add_signal("planification", 4 if tname == "exit_plan_mode" else 3)
        elif tname in _DISPATCH_TOOLS:
            if spawned_agents:
                for sag in spawned_agents:
                    _add_signal(_classify_agent_activity(sag), 4)
            else:
                desc = " ".join(
                    str(args.get(k) or "")
                    for k in ("subagent_type", "type", "role", "workflow", "name", "description")
                ).lower()
                if any(tok in desc for tok in ("review", "audit", "verif", "challeng")):
                    _add_signal("validation", 4)
                elif any(tok in desc for tok in ("plan", "interview")):
                    _add_signal("planification", 4)
                elif any(tok in desc for tok in ("research", "explor", "discov", "spec")):
                    _add_signal("conception", 4)
                else:
                    _add_signal("production", 4)
        elif tname in _READ_TOOLS:
            _add_signal("conception", 2)

    entry = step.get("_entry")
    if isinstance(entry, dict) and not scores:
        if entry.get("has_push_or_verif"):
            _add_signal("validation", 5)
        if entry.get("has_direct_edit_tool") or entry.get("is_swarm") or entry.get("is_workflow"):
            _add_signal("production", 5)
        if entry.get("has_plan_signal"):
            _add_signal("planification", 4)

    if not scores:
        return fallback_activity
    return max(
        scores.keys(),
        key=lambda act: (max_w[act], scores[act], _ACTIVITY_TIE_PRIORITY[act]),
    )


def detect_continuous_signals(
    *,
    root_transcript_path: Optional[Union[Path, str]] = None,
    window_info: Optional[Dict[str, Any]] = None,
    win_entries: Optional[Sequence[Dict[str, Any]]] = None,
    enriched_agents: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Détecte `/goal`, échanges pairs `<bridge-message>`/`bridge.py send` et structure de cycle architect."""
    win = window_info or {}
    s_line = int(win.get("start_line_idx") or 0)
    e_line = win.get("end_line_idx")
    steps = _read_window_steps(root_transcript_path, s_line, e_line)
    if not steps and win_entries:
        steps = _steps_from_win_entries(win_entries)

    child_by_step: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for ag in enriched_agents or ():
        sp = ag.get("spawn_step_index")
        if isinstance(sp, int) and not isinstance(sp, bool):
            child_by_step[sp].append(ag)

    has_goal = False
    has_peer_exchange = False
    has_architect = False
    arch_spec_count = 0
    saw_work_after_arch = False
    arch_restarted_after_work = False
    last_activity = "conception"

    for step in steps:
        stype = step["type"]
        content = step["content"]
        if stype == "USER_INPUT":
            txt = extract_user_request_text(content)
            if _GOAL_CMD_RE.match(txt):
                has_goal = True
            if _BRIDGE_MSG_TAG_RE.search(content) or _BRIDGE_SEND_CMD_RE.search(txt):
                has_peer_exchange = True
            is_arch, _ = _is_non_consultative_architect_prompt(txt)
            if is_arch:
                has_architect = True
                if _ARCHITECT_SPEC_RE.match(txt):
                    arch_spec_count += 1
                    if saw_work_after_arch:
                        arch_restarted_after_work = True
                elif saw_work_after_arch and arch_spec_count >= 1:
                    arch_restarted_after_work = True
        elif stype in ("SYSTEM_MESSAGE", "GENERIC"):
            if _BRIDGE_MSG_TAG_RE.search(content):
                has_peer_exchange = True
        elif stype == "PLANNER_RESPONSE":
            for tc in step.get("tool_calls") or ():
                if isinstance(tc, dict) and str(tc.get("name") or "").strip().lower() in _SHELL_TOOLS:
                    if _BRIDGE_SEND_CMD_RE.search(_extract_shell_command_str(tc)):
                        has_peer_exchange = True
            si = step.get("step_index")
            act = _classify_step_activity(
                step,
                spawned_agents=child_by_step.get(si, ()) if isinstance(si, int) else (),
                fallback_activity=last_activity,
            )
            last_activity = act
            if has_architect and act in ("production", "validation"):
                saw_work_after_arch = True

    single_architect_cycle = has_architect and not arch_restarted_after_work and arch_spec_count <= 1
    return {
        "has_goal": has_goal,
        "has_peer_exchange": has_peer_exchange,
        "has_architect": has_architect,
        "single_architect_cycle": single_architect_cycle,
        "auto_continuous": has_goal or (has_peer_exchange and not single_architect_cycle),
    }


def resolve_session_mode(
    *,
    explicit_mode: Optional[str] = None,
    persisted_mode: Optional[str] = None,
    root_transcript_path: Optional[Union[Path, str]] = None,
    window_info: Optional[Dict[str, Any]] = None,
    win_entries: Optional[Sequence[Dict[str, Any]]] = None,
    enriched_agents: Optional[Sequence[Dict[str, Any]]] = None,
) -> str:
    """Résout `session_mode` (`'cycle'` | `'continuous'`) : explicite > persisté `'continuous'` > auto-détection."""
    if explicit_mode is not None and (not isinstance(explicit_mode, str) or bool(explicit_mode.strip())):
        return normalize_session_mode(explicit_mode, strict=True)
    if persisted_mode is not None and (not isinstance(persisted_mode, str) or bool(persisted_mode.strip())):
        if normalize_session_mode(persisted_mode, strict=True) == "continuous":
            return "continuous"
    sig = detect_continuous_signals(
        root_transcript_path=root_transcript_path,
        window_info=window_info,
        win_entries=win_entries,
        enriched_agents=enriched_agents,
    )
    return "continuous" if sig["auto_continuous"] else "cycle"


def _classify_window_steps(
    steps: Sequence[Dict[str, Any]],
    child_by_step: Dict[int, List[Dict[str, Any]]],
) -> Tuple[Dict[int, str], Dict[int, str], str]:
    """Classe chaque step de fenêtre par activité et retourne `(by_line, by_step, last_activity)`."""
    by_line: Dict[int, str] = {}
    by_step: Dict[int, str] = {}
    current_user_act: Optional[str] = None
    last_activity = "conception"
    last_planner_act = "conception"
    saw_planner = False

    for step in steps:
        stype = step["type"]
        lidx = int(step["line_idx"])
        si = step.get("step_index")
        if stype == "USER_INPUT":
            txt = extract_user_request_text(step["content"])
            if _ARCHITECT_SPEC_RE.match(txt):
                current_user_act = "conception"
            elif _PLAN_PROMPT_RE.match(txt):
                current_user_act = "planification"
            else:
                current_user_act = None
            by_line[lidx] = current_user_act or last_activity
        elif stype == "PLANNER_RESPONSE":
            fallback = current_user_act or last_activity
            act = _classify_step_activity(
                step,
                spawned_agents=child_by_step.get(si, ()) if isinstance(si, int) else (),
                fallback_activity=fallback,
            )
            by_line[lidx] = act
            if isinstance(si, int):
                by_step[si] = act
            last_activity = act
            last_planner_act = act
            current_user_act = None
            saw_planner = True
        else:
            by_line[lidx] = last_planner_act if saw_planner else (current_user_act or last_activity)

    return by_line, by_step, last_activity


def _compute_continuous_buckets(
    *,
    steps: Sequence[Dict[str, Any]],
    by_line: Dict[int, str],
    child_agents: Sequence[Dict[str, Any]] = (),
    active_gap_cap_s: float = 120.0,
) -> Tuple[Dict[str, List[List[float]]], Dict[str, float]]:
    """Ventile les intervalles actifs du transcript racine et des agents enfants par activité."""
    intervals_by_act: Dict[str, List[List[float]]] = {pid: [] for pid, _ in CONTINUOUS_ACTIVITIES}
    fallback_active: Dict[str, float] = {pid: 0.0 for pid, _ in CONTINUOUS_ACTIVITIES}

    timed: List[Tuple[datetime, int, str, str]] = [
        (s["dt"], int(s["line_idx"]), s["type"], s["content"])
        for s in steps
        if isinstance(s.get("dt"), datetime)
    ]
    timed.sort(key=lambda item: (item[0], item[1]))
    for idx in range(1, len(timed)):
        t1, lidx, stype, scontent = timed[idx]
        d = max(0.0, (t1 - timed[idx - 1][0]).total_seconds())
        if d > 0.0 and is_active_step_gap(stype, scontent):
            t1_ep = t1.timestamp()
            act = by_line.get(lidx, "conception")
            intervals_by_act[act].append([t1_ep - min(d, active_gap_cap_s), t1_ep])

    for ag in child_agents:
        c_act = _classify_agent_activity(ag)
        ivs = ag.get("_active_intervals") or []
        if ivs:
            intervals_by_act[c_act].extend(ivs)
        elif float(ag.get("active_s") or 0.0) > 0.0:
            fallback_active[c_act] += float(ag["active_s"])

    return intervals_by_act, fallback_active


def compute_continuous_milestones(
    *,
    root_id: str,
    root_transcript_path: Optional[Union[Path, str]],
    window_info: Dict[str, Any],
    enriched_agents: List[Dict[str, Any]],
    total_cost_float: float,
    is_archived: bool = False,
    win_entries: Optional[List[Dict[str, Any]]] = None,
    active_gap_cap_s: float = 120.0,
) -> Dict[str, Any]:
    """Ventile tokens, appels LLM, coûts et durée active par activité sans verrou monotone."""
    s_line = int(window_info.get("start_line_idx") or 0)
    e_line = window_info.get("end_line_idx")
    steps = _read_window_steps(root_transcript_path, s_line, e_line)
    if not steps and win_entries:
        steps = _steps_from_win_entries(win_entries)

    root_agent = next((a for a in enriched_agents if a.get("conversation_id") == root_id), None)
    child_agents = [a for a in enriched_agents if a.get("conversation_id") != root_id]
    child_by_step: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for ag in child_agents:
        sp = ag.get("spawn_step_index")
        if isinstance(sp, int) and not isinstance(sp, bool):
            child_by_step[sp].append(ag)

    by_line, by_step, last_activity = _classify_window_steps(steps, child_by_step)
    intervals_by_act, fallback_active = _compute_continuous_buckets(
        steps=steps, by_line=by_line, child_agents=child_agents, active_gap_cap_s=active_gap_cap_s,
    )

    phases_map: Dict[str, Dict[str, Any]] = {
        pid: {
            "id": pid,
            "label": lbl,
            "status": "pending",
            "agents": 0,
            "llm_calls": 0,
            "tokens": 0,
            "active_s": 0.0,
            "active_share_pct": 0.0,
            "tokens_share_pct": 0.0,
            "llm_calls_share_pct": 0.0,
            "cost_usd": 0.0,
            "cost_2027_usd": 0.0,
            "cost_share_pct": 0.0,
        }
        for pid, lbl in CONTINUOUS_ACTIVITIES
    }

    if root_agent is not None:
        step_costs = root_agent.get("_step_costs") or []
        if not step_costs:
            tgt = phases_map[last_activity]
            tgt["agents"] += 1
            tgt["llm_calls"] += int(root_agent.get("llm_calls") or 0)
            tgt["tokens"] += int(root_agent.get("total_tokens") or 0)
            tgt["cost_usd"] += float((root_agent.get("_raw_cost") or {}).get("total_usd") or 0.0)
            tgt["cost_2027_usd"] += float((root_agent.get("_raw_proj") or {}).get("total_usd") or 0.0)
        else:
            touched: Set[str] = set()
            for sc in step_costs:
                li = sc.get("line_idx")
                si = sc.get("step_index")
                act = (
                    by_line.get(int(li)) if isinstance(li, int)
                    else (by_step.get(int(si)) if isinstance(si, int) else None)
                ) or last_activity
                tgt = phases_map[act]
                tgt["llm_calls"] += 1
                tgt["tokens"] += int(sc.get("tokens") or 0)
                tgt["cost_usd"] += float(sc.get("cost_usd") or 0.0)
                tgt["cost_2027_usd"] += float(sc.get("cost_2027_usd") or 0.0)
                if act not in touched:
                    tgt["agents"] += 1
                    touched.add(act)

    for ag in child_agents:
        c_act = _classify_agent_activity(ag)
        tgt = phases_map[c_act]
        tgt["agents"] += 1
        tgt["llm_calls"] += int(ag.get("llm_calls") or 0)
        tgt["tokens"] += int(ag.get("total_tokens") or 0)
        tgt["cost_usd"] += float((ag.get("_raw_cost") or {}).get("total_usd") or 0.0)
        tgt["cost_2027_usd"] += float((ag.get("_raw_proj") or {}).get("total_usd") or 0.0)

    for pid, _ in CONTINUOUS_ACTIVITIES:
        ph = phases_map[pid]
        merged_s = intervals_duration_s(merge_active_intervals([intervals_by_act[pid]])) if intervals_by_act[pid] else 0.0
        ph["active_s"] = round(merged_s + fallback_active[pid], 2)

    phases = [phases_map[pid] for pid, _ in CONTINUOUS_ACTIVITIES]
    tot_active = sum(ph["active_s"] for ph in phases)
    tot_tokens = sum(ph["tokens"] for ph in phases)
    tot_calls = sum(ph["llm_calls"] for ph in phases)

    for ph in phases:
        has_work = bool(ph["tokens"] or ph["llm_calls"] or ph["agents"] or ph["active_s"])
        if is_archived:
            ph["status"] = "done"
        elif ph["id"] == last_activity and has_work:
            ph["status"] = "active"
        elif has_work:
            ph["status"] = "done"
        ph["cost_usd"] = round(ph["cost_usd"], 6)
        ph["cost_2027_usd"] = round(ph["cost_2027_usd"], 6)
        ph["cost_share_pct"] = round((ph["cost_usd"] / total_cost_float) * 100.0, 2) if total_cost_float > 0 else 0.0
        ph["active_share_pct"] = round((ph["active_s"] / tot_active) * 100.0, 2) if tot_active > 0 else 0.0
        ph["tokens_share_pct"] = round((ph["tokens"] / tot_tokens) * 100.0, 2) if tot_tokens > 0 else 0.0
        ph["llm_calls_share_pct"] = round((ph["llm_calls"] / tot_calls) * 100.0, 2) if tot_calls > 0 else 0.0

    current_phase = "Clôture / Enregistrée" if is_archived else phases_map[last_activity]["label"]
    return {
        "mode": "continuous",
        "session_mode": "continuous",
        "current_phase": current_phase,
        "phases": phases,
    }


def compute_continuous_pending_milestones(
    *,
    root_transcript_path: Optional[Union[Path, str]] = None,
    start_line_idx: int = 0,
    end_line_idx: Optional[int] = None,
    win_entries: Optional[List[Dict[str, Any]]] = None,
    wf_children: Optional[List[Dict[str, Any]]] = None,
    subagent_children: Optional[List[Dict[str, Any]]] = None,
    active_gap_cap_s: float = 120.0,
) -> Dict[str, Any]:
    """Construit l'état `milestones` en mode continu pour `list_pending_sessions`."""
    steps = _read_window_steps(root_transcript_path, start_line_idx, end_line_idx)
    if not steps and win_entries:
        steps = _steps_from_win_entries(win_entries)

    children = list(wf_children or ()) + list(subagent_children or ())
    child_by_step: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for ag in children:
        sp = ag.get("spawn_step_index")
        if isinstance(sp, int) and not isinstance(sp, bool):
            child_by_step[sp].append(ag)

    by_line, _, last_activity = _classify_window_steps(steps, child_by_step)
    intervals_by_act, _ = _compute_continuous_buckets(
        steps=steps, by_line=by_line, child_agents=(), active_gap_cap_s=active_gap_cap_s,
    )
    calls_by_act: Dict[str, int] = {pid: 0 for pid, _ in CONTINUOUS_ACTIVITIES}
    for s in steps:
        if s["type"] == "PLANNER_RESPONSE":
            act = by_line.get(int(s["line_idx"]), "conception")
            calls_by_act[act] += 1

    phases: List[Dict[str, Any]] = []
    tot_calls = sum(calls_by_act.values())
    active_by_id = {
        pid: round(intervals_duration_s(merge_active_intervals([intervals_by_act[pid]])), 2)
        if intervals_by_act[pid] else 0.0
        for pid, _ in CONTINUOUS_ACTIVITIES
    }
    tot_active = sum(active_by_id.values())

    for pid, lbl in CONTINUOUS_ACTIVITIES:
        c_cnt = calls_by_act[pid]
        a_s = active_by_id[pid]
        has_work = bool(c_cnt or a_s)
        status = "active" if (pid == last_activity and has_work) else ("done" if has_work else "pending")
        phases.append(
            {
                "id": pid,
                "label": lbl,
                "status": status,
                "llm_calls": c_cnt,
                "active_s": a_s,
                "active_share_pct": round((a_s / tot_active) * 100.0, 2) if tot_active > 0 else 0.0,
                "llm_calls_share_pct": round((c_cnt / tot_calls) * 100.0, 2) if tot_calls > 0 else 0.0,
            }
        )

    cur_lbl = next((lbl for pid, lbl in CONTINUOUS_ACTIVITIES if pid == last_activity), "Conception")
    return {
        "mode": "continuous",
        "session_mode": "continuous",
        "current_phase": cur_lbl,
        "phases": phases,
    }
