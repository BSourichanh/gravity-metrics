#!/usr/bin/env python3
"""Extraction et agrégation des signaux techniques (thinking, compactions, latences) (100 % stdlib)."""

from datetime import datetime, timezone
import importlib
import math
from pathlib import Path
import re
import sys
from typing import Any, Dict, Iterable, List, Optional

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

_token_eff = importlib.import_module("_shared.token_efficiency")

_COMPACT_CMD_RE = re.compile(r"^/compact(?::[a-z0-9_-]+)?(?:\s|$)", re.IGNORECASE)
_USER_REQ_OPEN = "<USER_REQUEST>"
_USER_REQ_CLOSE = "</USER_REQUEST>"
MAX_LATENCY_GAP_S = 600.0
COMPACTION_PREV_MIN_TOKENS = 40_000
COMPACTION_DROP_RATIO = 0.55


def _percentile_sorted(sorted_vals: List[int], pct: float) -> int:
    """Retourne le percentile `pct` (0..1) d'une liste triée d'entiers."""
    if not sorted_vals:
        return 0
    idx = min(len(sorted_vals) - 1, max(0, math.ceil(pct * len(sorted_vals)) - 1))
    return int(sorted_vals[idx])


def _parse_iso_dt(ts_str: Any) -> Optional[datetime]:
    if not ts_str or not isinstance(ts_str, str):
        return None
    raw = ts_str.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _extract_user_text_for_compact(raw: str) -> str:
    txt = str(raw or "")
    s_idx = txt.find(_USER_REQ_OPEN)
    if s_idx != -1:
        after = txt[s_idx + len(_USER_REQ_OPEN) :]
        e_idx = after.find(_USER_REQ_CLOSE)
        txt = after[:e_idx] if e_idx != -1 else after
    return txt.strip()


def _extract_thinking_chars(raw_thinking: Any) -> int:
    if isinstance(raw_thinking, str):
        return len(raw_thinking)
    if isinstance(raw_thinking, list):
        total = 0
        for item in raw_thinking:
            if isinstance(item, str):
                total += len(item)
            elif isinstance(item, dict):
                total += len(str(item.get("text") or item.get("thinking") or ""))
        return total
    if isinstance(raw_thinking, dict):
        return len(str(raw_thinking.get("text") or raw_thinking.get("thinking") or ""))
    return 0


class TechnicalSignalAccumulator:
    """Accumulateur en une passe des signaux techniques d'un transcript agent."""

    def __init__(self) -> None:
        self.thinking_calls = 0
        self.thinking_chars = 0
        self.compaction_count = 0
        self._prev_ctx = 0
        self._just_compacted = False
        self._prev_dt: Optional[datetime] = None
        self.latency_samples_ms: List[int] = []
        self.eff_acc: Dict[str, Any] = _token_eff.new_efficiency_acc()

    @property
    def auto_compact_count(self) -> int:
        return int(self.eff_acc.get("auto_compact_count") or 0)

    @property
    def manual_compact_count(self) -> int:
        return int(self.eff_acc.get("manual_compact_count") or 0)

    def feed(self, obj: Dict[str, Any], dt: Optional[datetime] = None) -> None:
        """Consomme une entrée JSON de transcript dans la fenêtre courante."""
        _token_eff.update_efficiency_acc(self.eff_acc, obj)
        eff_dt = dt if dt is not None else _parse_iso_dt(obj.get("created_at"))
        if eff_dt is not None:
            if self._prev_dt is not None:
                delta_s = (eff_dt - self._prev_dt).total_seconds()
                if 0.0 < delta_s <= MAX_LATENCY_GAP_S:
                    self.latency_samples_ms.append(int(round(delta_s * 1000.0)))
            self._prev_dt = eff_dt

        step_type = obj.get("type")
        if step_type == "CHECKPOINT":
            self._just_compacted = True
            return
        if step_type == "USER_INPUT":
            user_txt = _extract_user_text_for_compact(str(obj.get("content") or ""))
            if _COMPACT_CMD_RE.match(user_txt):
                self.compaction_count += 1
                self._just_compacted = True
            return

        if step_type != "PLANNER_RESPONSE":
            return

        t_chars = _extract_thinking_chars(obj.get("thinking"))
        if t_chars > 0:
            self.thinking_calls += 1
            self.thinking_chars += t_chars

        ctx = int(obj.get("input_tokens") or 0) + int(obj.get("cache_read_tokens") or 0)
        if ctx > 0:
            if (
                self._prev_ctx > COMPACTION_PREV_MIN_TOKENS
                and ctx < COMPACTION_DROP_RATIO * self._prev_ctx
                and not self._just_compacted
            ):
                self.compaction_count += 1
            self._just_compacted = False
            self._prev_ctx = ctx

    def finalize(self, *, include_samples: bool = True) -> Dict[str, Any]:
        """Calcule les agrégats thinking, compaction, latences et efficacité token."""
        sorted_ms = sorted(self.latency_samples_ms)
        avg_ms = round(sum(sorted_ms) / len(sorted_ms), 1) if sorted_ms else 0.0
        eff = _token_eff.finalize_efficiency(self.eff_acc)
        auto_c = int(eff["auto_compact_count"])
        manual_c = int(eff["manual_compact_count"])
        eff_comp = int(eff["compaction_count"])
        out: Dict[str, Any] = {
            "thinking_calls": self.thinking_calls,
            "thinking_chars": self.thinking_chars,
            "thinking_est_tokens": self.thinking_chars // 4,
            "auto_compact_count": auto_c,
            "manual_compact_count": manual_c,
            "compaction_count": eff_comp if eff_comp > 0 else self.compaction_count,
            "latency_avg_ms": avg_ms,
            "latency_p50_ms": _percentile_sorted(sorted_ms, 0.50),
            "latency_p95_ms": _percentile_sorted(sorted_ms, 0.95),
            "efficiency": eff,
        }
        if include_samples:
            out["_latency_samples_ms"] = list(self.latency_samples_ms)
            out["_eff_acc"] = {
                **{k: v for k, v in self.eff_acc.items() if k not in ("recent_steps", "context_samples", "error_breakdown")},
                "context_samples": list(self.eff_acc["context_samples"]),
                "error_breakdown": dict(self.eff_acc["error_breakdown"]),
            }
        return out


def extract_technical_signals(steps: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Extrait les signaux techniques depuis une séquence de steps de transcript."""
    acc = TechnicalSignalAccumulator()
    for step in steps:
        if isinstance(step, dict):
            acc.feed(step)
    return acc.finalize(include_samples=False)


def _merge_agent_efficiency(
    agents: List[Dict[str, Any]],
    *,
    root_id: Optional[str] = None,
    root_useful_tokens: Optional[int] = None,
    total_useful_tokens: Optional[int] = None,
) -> Dict[str, Any]:
    """Agrège les accumulateurs d'efficacité token sur tous les agents d'une session."""
    merged = _token_eff.new_efficiency_acc()
    root_ag: Optional[Dict[str, Any]] = None
    for ag in agents:
        if root_id and ag.get("conversation_id") == root_id:
            root_ag = ag
            break
        if not root_id and ag.get("parent_id") is None and ag.get("depth") == 0:
            root_ag = ag
            break

    sum_keys = (
        "auto_compact_count", "manual_compact_count",
        "productive_new_tokens", "meta_new_tokens", "text_only_new_tokens",
        "mutation_count", "model_switch_count", "model_switch_uncached_tokens",
        "cache_spike_count", "cache_spike_uncached_tokens", "turns_over_250k_count",
    )
    fallback_samples: List[int] = []
    fallback_last_ctx = 0
    for ag in agents:
        raw_acc = ag.get("_eff_acc") if isinstance(ag.get("_eff_acc"), dict) else None
        raw_eff = ag.get("efficiency") if isinstance(ag.get("efficiency"), dict) else None
        src = raw_acc or raw_eff
        if src is None:
            continue
        for k in sum_keys:
            merged[k] += int(src.get(k) or 0)
        merged["max_context_tokens"] = max(merged["max_context_tokens"], int(src.get("max_context_tokens") or 0))
        if raw_acc is not None:
            merged["context_turns"] += int(raw_acc.get("context_turns") or 0)
            merged["context_sum"] += int(raw_acc.get("context_sum") or 0)
        elif raw_eff is not None:
            avg_c = int(raw_eff.get("avg_context_tokens") or 0)
            pts = raw_eff.get("context_series") or []
            turns_est = len(pts) if isinstance(pts, list) and pts else (1 if avg_c > 0 else 0)
            merged["context_turns"] += turns_est
            merged["context_sum"] += avg_c * turns_est
        err = src.get("error_breakdown")
        if isinstance(err, dict):
            for ek in ("api_503", "hook_denial", "tool_error"):
                merged["error_breakdown"][ek] += int(err.get(ek) or 0)
        if root_ag is None:
            merged["image_reads_root_count"] += int(src.get("image_reads_root_count") or 0)
        samps = src.get("context_samples") if raw_acc is not None else src.get("context_series")
        if isinstance(samps, list) and samps and not fallback_samples:
            fallback_samples = [int(v) for v in samps]
            fallback_last_ctx = int(src.get("last_context_tokens") or fallback_samples[-1])

    if root_ag is not None:
        r_src = (
            root_ag.get("_eff_acc")
            if isinstance(root_ag.get("_eff_acc"), dict)
            else (root_ag.get("efficiency") if isinstance(root_ag.get("efficiency"), dict) else {})
        )
        merged["image_reads_root_count"] = int(r_src.get("image_reads_root_count") or 0)
        r_samps = r_src.get("context_samples") if "_eff_acc" in root_ag else r_src.get("context_series")
        if isinstance(r_samps, list) and r_samps:
            merged["context_samples"] = [int(v) for v in r_samps]
            merged["last_context_tokens"] = int(r_src.get("last_context_tokens") or merged["context_samples"][-1])
    if not merged["context_samples"] and fallback_samples:
        merged["context_samples"] = fallback_samples
        merged["last_context_tokens"] = fallback_last_ctx

    return _token_eff.finalize_efficiency(
        merged,
        root_useful_tokens=root_useful_tokens,
        total_useful_tokens=total_useful_tokens,
    )


def aggregate_technical_signals(
    agents: Iterable[Dict[str, Any]],
    *,
    root_id: Optional[str] = None,
    root_useful_tokens: Optional[int] = None,
    total_useful_tokens: Optional[int] = None,
) -> Dict[str, Any]:
    """Agrège les signaux techniques et l'efficacité token de tous les agents d'une session."""
    t_calls = t_chars = t_est = auto_compacts = manual_compacts = compactions = 0
    samples_ms: List[int] = []
    fallback_p50: List[int] = []
    fallback_p95: List[int] = []
    fallback_avg: List[float] = []
    agent_list: List[Dict[str, Any]] = []

    for ag in agents:
        if not isinstance(ag, dict):
            continue
        agent_list.append(ag)
        t_calls += int(ag.get("thinking_calls") or 0)
        t_chars += int(ag.get("thinking_chars") or 0)
        t_est += int(ag.get("thinking_est_tokens") or 0)
        ag_eff = ag.get("_eff_acc") if isinstance(ag.get("_eff_acc"), dict) else (ag.get("efficiency") if isinstance(ag.get("efficiency"), dict) else {})
        auto_compacts += int(ag.get("auto_compact_count") if ag.get("auto_compact_count") is not None else (ag_eff.get("auto_compact_count") or 0))
        manual_compacts += int(ag.get("manual_compact_count") if ag.get("manual_compact_count") is not None else (ag_eff.get("manual_compact_count") or 0))
        compactions += int(ag.get("compaction_count") or 0)
        raw_samples = ag.get("_latency_samples_ms")
        if isinstance(raw_samples, list) and raw_samples:
            samples_ms.extend(int(v) for v in raw_samples if isinstance(v, (int, float)) and v > 0)
        elif int(ag.get("latency_p95_ms") or 0) > 0:
            fallback_avg.append(float(ag.get("latency_avg_ms") or 0.0))
            fallback_p50.append(int(ag.get("latency_p50_ms") or 0))
            fallback_p95.append(int(ag.get("latency_p95_ms") or 0))

    if samples_ms:
        sorted_ms = sorted(samples_ms)
        avg_ms = round(sum(sorted_ms) / len(sorted_ms), 1)
        p50_ms = _percentile_sorted(sorted_ms, 0.50)
        p95_ms = _percentile_sorted(sorted_ms, 0.95)
        samples_count = len(sorted_ms)
    elif fallback_p95:
        avg_ms = round(sum(fallback_avg) / len(fallback_avg), 1)
        p50_ms = _percentile_sorted(sorted(fallback_p50), 0.50)
        p95_ms = max(fallback_p95)
        samples_count = len(fallback_p95)
    else:
        avg_ms, p50_ms, p95_ms, samples_count = 0.0, 0, 0, 0

    eff_agg = _merge_agent_efficiency(
        agent_list,
        root_id=root_id,
        root_useful_tokens=root_useful_tokens,
        total_useful_tokens=total_useful_tokens,
    )
    return {
        "thinking_calls": t_calls,
        "thinking_chars": t_chars,
        "thinking_est_tokens": t_est,
        "auto_compact_count": auto_compacts,
        "manual_compact_count": manual_compacts,
        "compaction_count": compactions,
        "latency_avg_ms": avg_ms,
        "latency_p50_ms": p50_ms,
        "latency_p95_ms": p95_ms,
        "latency_samples_count": samples_count,
        "efficiency": eff_agg,
    }
