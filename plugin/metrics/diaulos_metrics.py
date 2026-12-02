#!/usr/bin/env python3
"""Extraction, corrélation et normalisation Diaulos (agent-bridge) sans corps de message (100 % stdlib)."""

from __future__ import annotations

from datetime import datetime
import importlib
import json
from pathlib import Path
import re
import shlex
from typing import Any, Dict, List, Optional, Sequence, Tuple

_diaulos_reader = importlib.import_module("_shared.diaulos_reader")
_path_safety = importlib.import_module("_shared.path_safety")
_tr_reader = importlib.import_module("_shared.transcript_reader")

classify_peer_kind = _diaulos_reader.classify_peer_kind
parse_iso_ts = _tr_reader.parse_iso_ts

from .prompt_classifier import _extract_shell_command_str, _fmt_iso_utc, _split_shell_segments

PEER_KINDS: Tuple[str, ...] = ("claude", "agy", "vibe", "remote", "ext")
_BRIDGE_MSG_TAG_RE = re.compile(r"<bridge-message\b([^>]*)>", re.IGNORECASE)
_BRIDGE_FROM_ATTR_RE = re.compile(r"""\bfrom\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)
_SHELL_TOOLS = frozenset({"run_command", "execute_command", "bash", "shell"})
_SEND_VALUE_FLAGS = frozenset({"--reply-to", "--from", "--subject", "--priority", "--type", "--thread", "--home", "--bridge-home", "-f"})
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_ADDR_LEN = 160
_MAX_REPORT_BYTES = 8 * 1024 * 1024


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def sanitize_peer_address(raw: Any, *, fallback: str = "") -> str:
    """Normalise une adresse de pair Diaulos (zéro corps, zéro caractère de contrôle)."""
    if not isinstance(raw, str):
        return fallback
    cleaned = _CTRL_CHARS_RE.sub("", raw).strip().strip("\"'")
    if not cleaned:
        return fallback
    return cleaned[:_MAX_ADDR_LEN]


def parse_bridge_messages(content: Any) -> List[str]:
    """Extrait les adresses `from` des balises `<bridge-message ...>` sans conserver le corps."""
    if not isinstance(content, str) or "<bridge-message" not in content.lower():
        return []
    addrs: List[str] = []
    for match in _BRIDGE_MSG_TAG_RE.finditer(content):
        attrs = match.group(1) or ""
        from_m = _BRIDGE_FROM_ATTR_RE.search(attrs)
        raw_from = ""
        if from_m:
            raw_from = from_m.group(1) or from_m.group(2) or from_m.group(3) or ""
        addrs.append(sanitize_peer_address(raw_from, fallback="unknown"))
    return addrs


def extract_bridge_send_targets(cmd_raw: Any) -> List[str]:
    """Extrait les destinataires `<dest>` de `bridge.py send <dest>` (zéro corps de message)."""
    if not isinstance(cmd_raw, str) or "bridge.py" not in cmd_raw.lower():
        return []
    targets: List[str] = []
    for seg in _split_shell_segments(cmd_raw):
        if "bridge.py" not in seg.lower():
            continue
        try:
            toks = shlex.split(seg, posix=True)
        except ValueError:
            toks = seg.split()
        bridge_idx = next(
            (i for i, t in enumerate(toks) if Path(t.replace("\\", "/")).name.lower() == "bridge.py"),
            None,
        )
        if bridge_idx is None:
            continue
        idx = bridge_idx + 1
        while idx < len(toks) and toks[idx].startswith("-"):
            flag = toks[idx]
            idx += 2 if ("=" not in flag and flag.lower() in _SEND_VALUE_FLAGS) else 1
        if idx >= len(toks) or toks[idx].lower() != "send":
            continue
        idx += 1
        while idx < len(toks) and toks[idx].startswith("-"):
            flag = toks[idx]
            idx += 2 if ("=" not in flag and flag.lower() in _SEND_VALUE_FLAGS) else 1
        if idx < len(toks):
            dest = sanitize_peer_address(toks[idx])
            if dest:
                targets.append(dest)
    return targets


def _norm_kind(address: str, raw_kind: Any = None) -> str:
    if isinstance(raw_kind, str) and raw_kind.strip().lower() in PEER_KINDS:
        return raw_kind.strip().lower()
    k = classify_peer_kind(address)
    return k if k in PEER_KINDS else "ext"


def empty_diaulos_metrics(user_turns: int = 0) -> Dict[str, Any]:
    """Retourne un bloc `diaulos` vide rétrocompatible."""
    return {
        "user_turns": max(0, _safe_int(user_turns)),
        "peer_turns_in": 0,
        "peer_turns_out": 0,
        "peer_turns_total": 0,
        "pending_reply": False,
        "pending_peers": [],
        "bridge_interruptions": 0,
        "peers": [],
    }


def _resolve_send_target(dest: str, peers: Dict[str, Dict[str, Any]]) -> str:
    if dest in peers or ":" in dest:
        return dest
    kind = _norm_kind(dest)
    candidates = [addr for addr, p in peers.items() if p["kind"] == kind and p["in_count"] > 0]
    if len(candidates) == 1:
        return candidates[0]
    return dest


def _peer_is_pending(
    *,
    in_count: int,
    out_count: int,
    in_dt: Optional[datetime],
    out_dt: Optional[datetime],
    in_order: Tuple[int, int],
    out_order: Tuple[int, int],
) -> bool:
    if in_count <= 0:
        return False
    if out_count <= 0:
        return True
    if in_dt is not None and out_dt is not None and in_dt != out_dt:
        return in_dt > out_dt
    return in_order > out_order


class DiaulosAccumulator:
    """Accumule `user_turns` vs `peer_turns_in`/`peer_turns_out` et `pending_reply` par step."""

    def __init__(self) -> None:
        self.user_turns = 0
        self.peer_turns_in = 0
        self.peer_turns_out = 0
        self.bridge_interruptions = 0
        self._awaiting_interrupt = False
        self._seq = 0
        self._peers: Dict[str, Dict[str, Any]] = {}

    def _get_peer(self, addr: str) -> Dict[str, Any]:
        entry = self._peers.get(addr)
        if entry is None:
            entry = {
                "address": addr,
                "kind": _norm_kind(addr),
                "in_count": 0,
                "out_count": 0,
                "last_in_dt": None,
                "last_out_dt": None,
                "last_in_order": (-1, -1),
                "last_out_order": (-1, -1),
            }
            self._peers[addr] = entry
        return entry

    def _record_in(self, addr: str, dt: Optional[datetime], line_idx: int) -> None:
        self._seq += 1
        order = (line_idx, self._seq)
        p = self._get_peer(addr)
        p["in_count"] += 1
        if dt is not None and (p["last_in_dt"] is None or dt >= p["last_in_dt"]):
            p["last_in_dt"] = dt
        if order > p["last_in_order"]:
            p["last_in_order"] = order

    def _record_out(self, dest: str, dt: Optional[datetime], line_idx: int) -> None:
        self._seq += 1
        order = (line_idx, self._seq)
        addr = _resolve_send_target(dest, self._peers)
        p = self._get_peer(addr)
        p["out_count"] += 1
        if dt is not None and (p["last_out_dt"] is None or dt >= p["last_out_dt"]):
            p["last_out_dt"] = dt
        if order > p["last_out_order"]:
            p["last_out_order"] = order

    def feed(self, obj: Dict[str, Any], dt: Optional[datetime] = None, line_idx: int = 0) -> None:
        """Traite un step du transcript sans stocker le contenu des messages."""
        stype = str(obj.get("type") or "")
        content = obj.get("content")
        text = content if isinstance(content, str) else str(content or "")
        has_prd = "[plan review due]" in text.lower()
        eff_dt = dt if dt is not None else parse_iso_ts(obj.get("created_at"))

        if stype == "USER_INPUT":
            if self._awaiting_interrupt and has_prd:
                self.bridge_interruptions += 1
                self._awaiting_interrupt = False
            addrs = parse_bridge_messages(text)
            if addrs:
                for addr in addrs:
                    self.peer_turns_in += 1
                    self._record_in(addr, eff_dt, line_idx)
                self._awaiting_interrupt = True
            else:
                self.user_turns += 1
                self._awaiting_interrupt = False
            return

        if stype == "SYSTEM_MESSAGE":
            if self._awaiting_interrupt and has_prd:
                self.bridge_interruptions += 1
                self._awaiting_interrupt = False
            return

        if self._awaiting_interrupt:
            if has_prd:
                self.bridge_interruptions += 1
            self._awaiting_interrupt = False

        if stype == "PLANNER_RESPONSE":
            for tc in obj.get("tool_calls") or ():
                if not isinstance(tc, dict):
                    continue
                tname = str(tc.get("name") or "").strip().lower()
                if tname in _SHELL_TOOLS:
                    cmd_raw = _extract_shell_command_str(tc)
                    for dest in extract_bridge_send_targets(cmd_raw):
                        self.peer_turns_out += 1
                        self._record_out(dest, eff_dt, line_idx)

    def finalize(self) -> Dict[str, Any]:
        """Retourne l'agrégat Diaulos normalisé (sans corps de message)."""
        peers_out: List[Dict[str, Any]] = []
        pending_peers: List[str] = []
        for p in sorted(
            self._peers.values(),
            key=lambda item: (-(item["in_count"] + item["out_count"]), item["address"]),
        ):
            is_pend = _peer_is_pending(
                in_count=p["in_count"],
                out_count=p["out_count"],
                in_dt=p["last_in_dt"],
                out_dt=p["last_out_dt"],
                in_order=p["last_in_order"],
                out_order=p["last_out_order"],
            )
            if is_pend:
                pending_peers.append(p["address"])
            peers_out.append(
                {
                    "address": p["address"],
                    "kind": p["kind"],
                    "in_count": p["in_count"],
                    "out_count": p["out_count"],
                    "last_in_ts": _fmt_iso_utc(p["last_in_dt"]),
                    "last_out_ts": _fmt_iso_utc(p["last_out_dt"]),
                }
            )
        return {
            "user_turns": self.user_turns,
            "peer_turns_in": self.peer_turns_in,
            "peer_turns_out": self.peer_turns_out,
            "peer_turns_total": self.peer_turns_in + self.peer_turns_out,
            "pending_reply": bool(pending_peers),
            "pending_peers": sorted(pending_peers),
            "bridge_interruptions": self.bridge_interruptions,
            "peers": peers_out,
        }


def _max_iso_ts(cur: Optional[str], cand: Optional[str]) -> Optional[str]:
    if not cand:
        return cur
    if not cur:
        return cand
    dt_cur, dt_cand = parse_iso_ts(cur), parse_iso_ts(cand)
    if dt_cur is not None and dt_cand is not None:
        return cand if dt_cand >= dt_cur else cur
    return cand if cand >= cur else cur


def merge_diaulos_metrics(items: Sequence[Optional[Dict[str, Any]]]) -> Dict[str, Any]:
    """Fusionne les blocs `_diaulos` de plusieurs agents (root + enfants)."""
    user_turns = peer_in = peer_out = interruptions = 0
    peers_map: Dict[str, Dict[str, Any]] = {}
    pending_hint: Dict[str, bool] = {}

    for raw in items:
        if not isinstance(raw, dict):
            continue
        d = normalize_diaulos_block(raw)
        user_turns += d["user_turns"]
        peer_in += d["peer_turns_in"]
        peer_out += d["peer_turns_out"]
        interruptions += d["bridge_interruptions"]
        item_pend = set(d["pending_peers"])
        for p in d["peers"]:
            addr = p["address"]
            cur = peers_map.get(addr)
            if cur is None:
                peers_map[addr] = dict(p)
            else:
                cur["in_count"] += p["in_count"]
                cur["out_count"] += p["out_count"]
                cur["last_in_ts"] = _max_iso_ts(cur["last_in_ts"], p["last_in_ts"])
                cur["last_out_ts"] = _max_iso_ts(cur["last_out_ts"], p["last_out_ts"])
            if addr in item_pend:
                pending_hint[addr] = True
            elif p["out_count"] > 0:
                pending_hint[addr] = False

    peers_out = sorted(
        peers_map.values(),
        key=lambda item: (-(item["in_count"] + item["out_count"]), item["address"]),
    )
    pending_peers: List[str] = []
    for p in peers_out:
        if p["in_count"] <= 0:
            continue
        if p["out_count"] <= 0:
            pending_peers.append(p["address"])
            continue
        dt_in, dt_out = parse_iso_ts(p["last_in_ts"]), parse_iso_ts(p["last_out_ts"])
        if dt_in is not None and dt_out is not None and dt_in != dt_out:
            if dt_in > dt_out:
                pending_peers.append(p["address"])
        elif pending_hint.get(p["address"]):
            pending_peers.append(p["address"])

    return {
        "user_turns": user_turns,
        "peer_turns_in": peer_in,
        "peer_turns_out": peer_out,
        "peer_turns_total": peer_in + peer_out,
        "pending_reply": bool(pending_peers),
        "pending_peers": sorted(pending_peers),
        "bridge_interruptions": interruptions,
        "peers": peers_out,
    }


def normalize_diaulos_block(raw: Any, *, fallback_user_inputs: Any = 0) -> Dict[str, Any]:
    """Normalise un bloc `diaulos` (liste blanche stricte, rétrocompatible si absent)."""
    if not isinstance(raw, dict):
        return empty_diaulos_metrics(user_turns=max(0, _safe_int(fallback_user_inputs)))

    peers_norm: List[Dict[str, Any]] = []
    seen_addrs: Dict[str, Dict[str, Any]] = {}
    for p in raw.get("peers") or ():
        if not isinstance(p, dict):
            continue
        addr = sanitize_peer_address(p.get("address"))
        if not addr:
            continue
        in_c = max(0, _safe_int(p.get("in_count")))
        out_c = max(0, _safe_int(p.get("out_count")))
        in_ts = _fmt_iso_utc(parse_iso_ts(p.get("last_in_ts")))
        out_ts = _fmt_iso_utc(parse_iso_ts(p.get("last_out_ts")))
        existing = seen_addrs.get(addr)
        if existing is None:
            entry = {
                "address": addr,
                "kind": _norm_kind(addr, p.get("kind")),
                "in_count": in_c,
                "out_count": out_c,
                "last_in_ts": in_ts,
                "last_out_ts": out_ts,
            }
            seen_addrs[addr] = entry
            peers_norm.append(entry)
        else:
            existing["in_count"] += in_c
            existing["out_count"] += out_c
            existing["last_in_ts"] = _max_iso_ts(existing["last_in_ts"], in_ts)
            existing["last_out_ts"] = _max_iso_ts(existing["last_out_ts"], out_ts)

    peers_norm.sort(key=lambda item: (-(item["in_count"] + item["out_count"]), item["address"]))
    p_in = max(0, _safe_int(raw.get("peer_turns_in"), sum(p["in_count"] for p in peers_norm)))
    p_out = max(0, _safe_int(raw.get("peer_turns_out"), sum(p["out_count"] for p in peers_norm)))
    raw_ut = raw.get("user_turns")
    u_turns = max(0, _safe_int(raw_ut if raw_ut is not None else fallback_user_inputs))
    raw_pend = raw.get("pending_peers")
    if isinstance(raw_pend, list):
        pend_peers = sorted({a for item in raw_pend if (a := sanitize_peer_address(item))})
    else:
        pend_peers = sorted(
            p["address"]
            for p in peers_norm
            if p["in_count"] > 0
            and (
                p["out_count"] <= 0
                or (
                    (dt_i := parse_iso_ts(p["last_in_ts"])) is not None
                    and (dt_o := parse_iso_ts(p["last_out_ts"])) is not None
                    and dt_i > dt_o
                )
            )
        )
    pend_flag = bool(raw["pending_reply"]) if isinstance(raw.get("pending_reply"), bool) else bool(pend_peers)
    return {
        "user_turns": u_turns,
        "peer_turns_in": p_in,
        "peer_turns_out": p_out,
        "peer_turns_total": p_in + p_out,
        "pending_reply": pend_flag or bool(pend_peers),
        "pending_peers": pend_peers,
        "bridge_interruptions": max(0, _safe_int(raw.get("bridge_interruptions"))),
        "peers": peers_norm,
    }


def _read_report_diaulos_ro(reports_dir: Optional[Path], slug: str) -> Any:
    if reports_dir is None or not slug or not _SAFE_SLUG_RE.match(slug) or ".." in slug:
        return None
    try:
        rdir = reports_dir.resolve()
        if not rdir.is_dir() or _path_safety.is_symlink_or_junction(rdir):
            return None
        jpath = rdir / f"{slug}.json"
        if _path_safety.is_symlink_or_junction(jpath) or not _path_safety.is_within_root(rdir, jpath) or not jpath.is_file():
            return None
        if jpath.stat().st_size > _MAX_REPORT_BYTES:
            return None
        data = json.loads(jpath.read_text(encoding="utf-8", errors="replace"))
        return data.get("diaulos") if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def normalize_diaulos_record(rec: Dict[str, Any], *, reports_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Attache un bloc `diaulos` normalisé sur une session `history.jsonl` ou `detail` (rétrocompatible)."""
    raw_d = rec.get("diaulos")
    if not isinstance(raw_d, dict) and reports_dir is not None:
        raw_d = _read_report_diaulos_ro(reports_dir, str(rec.get("detail_slug") or "").strip())
    fallback_ui = rec.get("user_inputs")
    if fallback_ui is None and isinstance(rec.get("summary"), dict):
        fallback_ui = rec["summary"].get("total_user_inputs")
    norm = normalize_diaulos_block(raw_d, fallback_user_inputs=fallback_ui)
    rec["diaulos"] = norm
    return norm


def summarize_diaulos_kpis(records: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Agrège les compteurs Diaulos pour `dashboard_provider.py::_compute_kpis`."""
    user_turns = peer_turns_total = diaulos_sessions = pending_sessions = 0
    for rec in records:
        if not isinstance(rec, dict):
            continue
        d = normalize_diaulos_block(rec.get("diaulos"), fallback_user_inputs=rec.get("user_inputs"))
        user_turns += d["user_turns"]
        peer_turns_total += d["peer_turns_total"]
        if d["peer_turns_total"] > 0:
            diaulos_sessions += 1
        if d["pending_reply"]:
            pending_sessions += 1
    return {
        "total_user_turns": user_turns,
        "diaulos_sessions_count": diaulos_sessions,
        "diaulos_peer_turns_total": peer_turns_total,
        "diaulos_pending_reply_count": pending_sessions,
    }


def _md_safe(val: Any, fallback: str = "—") -> str:
    txt = str(val if val is not None else "").replace("|", "/").replace("\r", " ").replace("\n", " ").strip()
    return txt or fallback


def render_diaulos_markdown_section(diaulos: Dict[str, Any], *, section_num: int = 11) -> List[str]:
    """Génère la section Markdown des pairs Diaulos (0 corps de message) si `peer_turns > 0`."""
    d = normalize_diaulos_block(diaulos)
    if d["peer_turns_total"] <= 0 and not d["peers"]:
        return []
    pend_set = set(d["pending_peers"])
    pend_txt = (
        "Oui (" + ", ".join(f"`{_md_safe(a)}`" for a in d["pending_peers"]) + ")"
        if d["pending_reply"] and d["pending_peers"]
        else ("Oui" if d["pending_reply"] else "Non")
    )
    lines = [
        "",
        f"## {section_num}. Pairs Diaulos (agent-bridge)",
        "",
        f"- **Tours humain / Échanges pairs** : **{d['user_turns']}** / **{d['peer_turns_total']}** ({d['peer_turns_in']} entrants · {d['peer_turns_out']} sortants)",
        f"- **Interruptions `[plan review due]`** : **{d['bridge_interruptions']}**",
        f"- **Réponse attendue** : **{pend_txt}**",
        "",
        "| Adresse | Type | Entrants | Sortants | Dernier entrant (UTC) | Dernier sortant (UTC) | Statut |",
        "|---|---|---:|---:|---|---|---|",
    ]
    for p in d["peers"]:
        st = "Réponse attendue" if p["address"] in pend_set else "À jour"
        in_ts = f"`{p['last_in_ts']}`" if p.get("last_in_ts") else "—"
        out_ts = f"`{p['last_out_ts']}`" if p.get("last_out_ts") else "—"
        lines.append(
            f"| `{_md_safe(p['address'])}` | `{_md_safe(p['kind'], 'ext')}` | "
            f"{p['in_count']} | {p['out_count']} | {in_ts} | {out_ts} | {st} |"
        )
    return lines
