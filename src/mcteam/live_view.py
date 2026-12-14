"""Colourised terminal live view tailing `run.jsonl` (task 5.6, design decision 10)."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TextIO

from mcteam.roles import BOTS
from mcteam.server_log import BOT_ROLES

_SKIP_TYPES = frozenset({"position", "explored"})

_RESET = "\x1b[0m"
_DIM = "\x1b[2m"
_BOLD = "\x1b[1m"
_ROLE_COLORS: dict[str, str] = {
    "Gatherer": "\x1b[32m",          # green
    "Miner-Smith": "\x1b[36m",       # cyan
    "Portal-Nether": "\x1b[31m",     # red
    "Pearls-Navigator": "\x1b[35m",  # magenta
}
_AGENT_COLORS: dict[str, str] = {
    **{bot: _ROLE_COLORS.get(role, _BOLD) for role, bot in BOTS.items()},
    "Admin": "\x1b[33m",             # yellow
    "Proposer": "\x1b[34m",          # blue
    "Selector": "\x1b[34m",          # blue
}
_TYPE_COLORS: dict[str, str] = {
    "refusal": "\x1b[91m",
    "ladder": "\x1b[92m",
    "summary": "\x1b[93m",
    "recovery": "\x1b[93m",
    "game_event": "\x1b[95m",
}


def _agent_label(name: str | None, role: str | None = None) -> str:
    if not name:
        return "System"
    resolved_role = role or BOT_ROLES.get(name)
    return f"{name} ({resolved_role})" if resolved_role else name


def _paint(text: str, code: str, color: bool) -> str:
    return f"{code}{text}{_RESET}" if color and code else text


def _short_ts(ts: Any) -> str:
    s = str(ts or "")
    if "T" in s and len(s) >= 19:
        return s.split("T", 1)[1][:8]
    return s[:8] or "--:--:--"


def _summarize_value(val: Any, limit: int = 90) -> str:
    text = json.dumps(val, ensure_ascii=False, default=str) if isinstance(val, (dict, list)) else str(val)
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= limit else one_line[: limit - 3] + "..."


def format_record(record: Mapping[str, Any], *, color: bool = True) -> str | None:
    """Format one `run.jsonl` record as a compact colourised line, or None to skip."""
    rtype = str(record.get("type") or "")
    if rtype in _SKIP_TYPES or not rtype:
        return None

    ts = _paint(f"[{_short_ts(record.get('ts'))}]", _DIM, color)
    raw_actor = record.get("agent") or record.get("player") or record.get("sender")
    actor_name = str(raw_actor) if raw_actor else None
    label = _agent_label(actor_name, record.get("role"))
    actor_color = _AGENT_COLORS.get(actor_name or "", _BOLD)
    actor_tag = _paint(f"[{label}]", actor_color, color)

    body: str
    if rtype == "intent":
        kind = record.get("kind", "action")
        body = f"INTENT({kind}) {record.get('tool', '?')}: {record.get('rationale', '')}"
    elif rtype == "tool_call":
        args = _summarize_value(record.get("args", {}), 80)
        body = f"CALL {record.get('tool', '?')} {args}"
    elif rtype == "tool_result":
        if record.get("error"):
            body = _paint(f"RESULT {record.get('tool', '?')} ERROR: {record['error']}", _TYPE_COLORS["refusal"], color)
        else:
            res = _summarize_value(record.get("result", "ok"), 80)
            body = f"RESULT {record.get('tool', '?')}: {res}"
    elif rtype == "refusal":
        reason = record.get("reason", "refused")
        detail = record.get("detail") or record.get("text") or ""
        msg = f"REFUSAL {record.get('tool', '?')} ({reason})" + (f": {detail}" if detail else "")
        body = _paint(msg, _TYPE_COLORS["refusal"], color)
    elif rtype == "chat":
        prefix = "[FILTERED] " if record.get("filtered") is True else ""
        sender = _agent_label(str(record.get("sender") or actor_name or "?"), record.get("role"))
        actor_tag = _paint(f"[{sender}]", _AGENT_COLORS.get(str(record.get("sender") or ""), _BOLD), color)
        body = f"{prefix}CHAT: {record.get('text', '')}"
    elif rtype == "whisper":
        prefix = "[FILTERED] " if record.get("filtered") is True else ""
        target = _agent_label(str(record.get("player") or "?"))
        if record.get("filtered") is True:
            sender = str(record.get("sender") or "?")
            actor_tag = _paint(f"[{sender}]", _DIM, color)
        else:
            actor_tag = _paint("[Admin]", _AGENT_COLORS["Admin"], color)
        body = f"{prefix}WHISPER -> {target}: {record.get('text', '')}"
    elif rtype == "ladder":
        msg = f"LADDER #{record.get('step', '?')} {record.get('name', '')} ({record.get('elapsed_s', '?')}s)"
        body = _paint(msg, _TYPE_COLORS["ladder"], color)
    elif rtype == "game_event":
        ev = record.get("event", "event")
        detail = record.get("cause") or record.get("advancement") or record.get("count") or ""
        body = _paint(f"EVENT {ev}: {detail}", _TYPE_COLORS["game_event"], color)
    elif rtype == "drift":
        body = (
            f"DRIFT off_role={record.get('off_role_count', 0)}/{record.get('window_n', '?')} "
            f"triggered={record.get('triggered', False)}"
        )
    elif rtype == "recovery":
        detail = record.get("action") or record.get("event") or record.get("reason") or ""
        body = _paint(f"RECOVERY {detail}", _TYPE_COLORS["recovery"], color)
    elif rtype == "llm_call":
        status = "ok" if record.get("ok", True) else f"err={record.get('error', '?')}"
        body = f"LLM {status} ({record.get('duration_ms', '?')}ms, retries={record.get('retries', 0)})"
    elif rtype == "run_start":
        body = f"RUN START model={record.get('model', '?')} sim={record.get('sim_enabled', '?')} dry_run={record.get('dry_run', False)}"
    elif rtype == "sim":
        body = f"SIM {_summarize_value({k: v for k, v in record.items() if k not in {'ts', 'type'}}, 90)}"
    elif rtype == "summary":
        ladder_max = record.get("ladder", {}).get("max", 0) if isinstance(record.get("ladder"), Mapping) else 0
        msg = f"SUMMARY end_reason={record.get('end_reason', '?')} duration={record.get('duration_s', '?')}s ladder={ladder_max}"
        body = _paint(msg, _TYPE_COLORS["summary"], color)
    else:
        body = f"{rtype.upper()} {_summarize_value(record, 80)}"

    return f"{ts} {actor_tag} {body}"


def tail_run_log(
    path: Path | str,
    out: TextIO | None = None,
    *,
    stop_event: threading.Event | None = None,
    poll_interval_s: float = 0.25,
    color: bool = True,
    stop_on_summary: bool = True,
) -> int:
    """Tail `path` and print formatted records to `out` until stopped or summary is seen."""
    target = Path(path)
    stream = out if out is not None else sys.stdout
    printed = 0
    offset = 0

    def _stopped() -> bool:
        return stop_event is not None and stop_event.is_set()

    try:
        while not _stopped():
            saw_summary = False
            try:
                size = target.stat().st_size
                if size < offset:
                    offset = 0
                with target.open("rb") as f:
                    f.seek(offset)
                    chunk = f.read()
            except FileNotFoundError:
                chunk = b""
            last_nl = chunk.rfind(b"\n")
            if last_nl != -1:
                complete = chunk[: last_nl + 1]
                offset += len(complete)
                for raw_line in complete.decode("utf-8", errors="replace").splitlines():
                    if not raw_line.strip():
                        continue
                    try:
                        rec = json.loads(raw_line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    line = format_record(rec, color=color)
                    if line is not None:
                        stream.write(line + "\n")
                        stream.flush()
                        printed += 1
                    if rec.get("type") == "summary":
                        saw_summary = True
            if stop_on_summary and saw_summary:
                break
            if stop_event is not None:
                stop_event.wait(poll_interval_s)
            else:
                time.sleep(poll_interval_s)
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    return printed


def latest_run_log(runs_dir: Path = Path("runs")) -> Path:
    """Return the most recently modified `run.jsonl` under `runs_dir`."""
    candidates = sorted(runs_dir.glob("*/run.jsonl"), key=lambda p: p.stat().st_mtime)
    if not candidates:
        raise FileNotFoundError(f"no run.jsonl found under {runs_dir}")
    return candidates[-1]
