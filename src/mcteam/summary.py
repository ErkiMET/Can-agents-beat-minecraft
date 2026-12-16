"""Run summary aggregation from `run.jsonl` (task 5.5, run-logging spec)."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from mcteam.ladder import STATS_POLL_INTERVAL_S, UnverifiedClaim
from mcteam.log import RunLogger

VALID_END_REASONS = frozenset({"time_box", "dragon_killed", "interrupted", "llm_unavailable"})
_DISCONNECT_REASONS = frozenset({"kick", "leave", "health_check_failed"})
_GENERIC_ERROR_LABELS = frozenset({"", "tool_error", "tool_failed", "error", "failed", "refused"})
_IGNORED_BRACKET_TOKENS = frozenset({"REDACTED", "LOCATION"})
_REFUSED_CODE_RE = re.compile(r"Refused\s*\(\s*([A-Za-z][A-Za-z0-9_\\-]+)\s*\)", re.IGNORECASE)
_BRACKET_CODE_RE = re.compile(r"\[([A-Z][A-Z0-9_]{2,})\]")
_OBSERVED_STOP_RE = re.compile(r"\*{0,2}Observed stop:\*{0,2}\s*(.+)")
_RUNTIME_FAILURE_RE = re.compile(r"\*{0,2}Runtime failure:\*{0,2}\s*(.+)")
_UNREAD_SECTION_RE = re.compile(r"(?im)^\s*(?:\*{0,2}\d+\s+unread notifications?|#{1,3}\s*Unread)\b")


def _first_bracket_code(text: str) -> str | None:
    for match in _BRACKET_CODE_RE.finditer(text):
        token = match.group(1)
        if token not in _IGNORED_BRACKET_TOKENS:
            return token
    return None


def _extract_code_from_text(text: str) -> str | None:
    if not text:
        return None
    m_unread = _UNREAD_SECTION_RE.search(text)
    body = text[: m_unread.start()] if m_unread else text

    m_refused = _REFUSED_CODE_RE.search(body)
    if m_refused:
        code = m_refused.group(1).replace("\\", "").strip().upper()
        if code and code.lower() not in _GENERIC_ERROR_LABELS:
            return code

    lower_body = body.lower()
    if "mcp error -32602" in lower_body:
        return "INVALID_ARGUMENTS"

    unescaped = body.replace("\\_", "_")
    if "RESULT_NOT_RETRIEVED" in unescaped:
        return "RESULT_NOT_RETRIEVED"

    for header_re in (_OBSERVED_STOP_RE, _RUNTIME_FAILURE_RE):
        m_hdr = header_re.search(body)
        if m_hdr:
            segment = m_hdr.group(1)
            code = _first_bracket_code(segment)
            if code:
                return code
            seg_lower = segment.lower()
            if "stance=airborne" in seg_lower or "no stable stance was observed" in seg_lower:
                return "STANCE_AIRBORNE"

    code = _first_bracket_code(body)
    if code:
        return code
    if "stance=airborne" in lower_body or "no stable stance was observed" in lower_body:
        return "STANCE_AIRBORNE"
    if "final pathfinder node" in lower_body:
        return "NAVIGATION_RANGE_SHORT"
    return None


def _collect_result_dicts(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Return nested structured dicts from an MCP or plain tool result in priority order."""
    dicts: list[dict[str, Any]] = []
    sc = result.get("structuredContent")
    if isinstance(sc, dict):
        resp = sc.get("response")
        data = resp.get("data") if isinstance(resp, dict) else None
        if isinstance(data, dict):
            dicts.append(data)
            out = data.get("output")
            if isinstance(out, dict):
                dicts.append(out)
                out_res = out.get("result")
                if isinstance(out_res, dict):
                    dicts.append(out_res)
        dicts.append(sc)
    inner = result.get("result")
    if isinstance(inner, dict):
        dicts.append(inner)
    dicts.append(result)
    return dicts


def _extract_code_from_result(result: Any) -> str | None:
    if isinstance(result, str):
        return _extract_code_from_text(result)
    if not isinstance(result, dict):
        return None

    dicts = _collect_result_dicts(result)
    for d in dicts:
        code = d.get("code")
        if isinstance(code, str):
            clean = code.strip()
            if clean and clean.lower() not in _GENERIC_ERROR_LABELS:
                return clean

    for d in dicts:
        sub_err = d.get("error")
        if isinstance(sub_err, str) and sub_err.strip():
            extracted = _extract_code_from_text(sub_err)
            if extracted:
                return extracted
            clean = sub_err.strip()
            if clean.lower() not in _GENERIC_ERROR_LABELS and " " not in clean and len(clean) <= 64:
                return clean

    text_parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                text_parts.append(item["text"])
    sc = result.get("structuredContent")
    if isinstance(sc, dict):
        resp = sc.get("response")
        if isinstance(resp, dict) and isinstance(resp.get("markdown"), str):
            md = resp["markdown"]
            if md not in text_parts:
                text_parts.append(md)
    if text_parts:
        extracted = _extract_code_from_text("\n".join(text_parts))
        if extracted:
            return extracted

    for d in dicts:
        reason = d.get("reason")
        if isinstance(reason, str):
            clean = reason.strip()
            if clean and clean.lower() not in _GENERIC_ERROR_LABELS and " " not in clean and len(clean) <= 64:
                return clean
    return None


def extract_error_code(error: Any, result: Any = None) -> str:
    """Resolve generic `tool_error`/`tool_failed` labels into specific error codes from `result`.

    Preserves already-specific error strings (e.g. `RESULT_NOT_RETRIEVED`, `NO_FLINT`), while
    extracting embedded codes from verbose wrapper errors or inspecting `result` when `error` is generic.
    """
    err_str = str(error).strip() if error is not None else ""
    if err_str.lower() not in _GENERIC_ERROR_LABELS:
        extracted = _extract_code_from_text(err_str)
        return extracted if extracted else err_str

    if result is not None:
        extracted = _extract_code_from_result(result)
        if extracted:
            return extracted

    return err_str or "unknown"


def _per_hour(count: int, duration_s: float) -> float:
    return round(count * 3600.0 / duration_s, 2) if duration_s > 0 else 0.0


def build_summary(
    log_path: Path | str,
    *,
    duration_s: float,
    end_reason: str,
    sim_enabled: bool,
    stats_poll_interval_s: float = STATS_POLL_INTERVAL_S,
    unverified_claims: Iterable[UnverifiedClaim | dict[str, Any]] = (),
) -> dict[str, Any]:
    """Aggregate all run-logging spec metrics from a run's JSONL log."""
    if end_reason not in VALID_END_REASONS:
        raise ValueError(f"invalid end_reason {end_reason!r}; must be one of {sorted(VALID_END_REASONS)}")

    steps: dict[str, dict[str, Any]] = {}
    highest_step = 0
    deaths_by_cause: Counter[str] = Counter()
    deaths_by_player: Counter[str] = Counter()
    failed_tools: Counter[str] = Counter()
    failed_codes: Counter[str] = Counter()
    refusals_by_reason: Counter[str] = Counter()
    whispers_by_player: Counter[str] = Counter()
    filtered_whispers_by_sender: Counter[str] = Counter()
    server_filtered_chat_by_sender: Counter[str] = Counter()
    bot_filtered_chat: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    disconnects_by_player: Counter[str] = Counter()
    restarts_by_player: Counter[str] = Counter()
    total_tool_calls = 0
    observed_agents: set[str] = set()
    queue_wait_ms_by_agent: dict[str, float] = defaultdict(float)
    tool_calls_by_agent: Counter[str] = Counter()
    wait_for_action_by_agent: Counter[str] = Counter()
    max_llm_calls_by_agent: Counter[str] = Counter()
    last_position_by_agent: dict[str, tuple[float, float, str | None]] = {}
    position_intervals_by_agent: Counter[str] = Counter()
    still_intervals_by_agent: Counter[str] = Counter()
    llm_acc: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "requests": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "latency_sum_ms": 0.0,
            "errors": 0,
            "retries": 0,
        }
    )

    path = Path(log_path)
    if path.exists():
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw_line.strip():
                continue
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")

            if rtype == "ladder":
                step_num = int(rec.get("step", 0))
                step_name = str(rec.get("name") or f"step_{step_num}")
                if step_name not in steps:
                    steps[step_name] = {
                        "step": step_num,
                        "player": rec.get("player"),
                        "elapsed_s": rec.get("elapsed_s"),
                        "source": rec.get("source"),
                    }
                highest_step = max(highest_step, step_num)

            elif rtype == "game_event" and rec.get("event") == "death":
                cause = str(rec.get("cause") or "unknown")
                player = str(rec.get("player") or "unknown")
                deaths_by_cause[cause] += 1
                deaths_by_player[player] += 1

            elif rtype == "tool_call":
                total_tool_calls += 1
                agent = str(rec.get("player") or rec.get("agent") or "unknown")
                observed_agents.add(agent)
                tool_calls_by_agent[agent] += 1
                if rec.get("tool") == "wait_for_action":
                    wait_for_action_by_agent[agent] += 1

            elif rtype == "tool_result":
                err = rec.get("error")
                if err:
                    failed_tools[str(err)] += 1
                    failed_codes[extract_error_code(err, rec.get("result"))] += 1

            elif rtype == "refusal":
                reason = str(rec.get("reason") or "unknown")
                refusals_by_reason[reason] += 1

            elif rtype == "whisper":
                if rec.get("filtered") is True:
                    sender = str(rec.get("sender") or "unknown")
                    filtered_whispers_by_sender[sender] += 1
                else:
                    player = str(rec.get("player") or "unknown")
                    whispers_by_player[player] += 1

            elif rtype == "chat":
                if rec.get("filtered") is True:
                    sender = str(rec.get("sender") or "unknown")
                    bot = rec.get("player")
                    if bot:
                        bot_filtered_chat[(sender, str(rec.get("text") or ""))][str(bot)] += 1
                    else:
                        server_filtered_chat_by_sender[sender] += 1

            elif rtype == "llm_call":
                agent = str(rec.get("agent") or "unknown")
                observed_agents.add(agent)
                bucket = llm_acc[agent]
                bucket["requests"] += 1
                bucket["input_tokens"] += int(rec.get("input_tokens") or 0)
                bucket["output_tokens"] += int(rec.get("output_tokens") or 0)
                bucket["total_tokens"] += int(rec.get("total_tokens") or 0)
                bucket["latency_sum_ms"] += float(rec.get("duration_ms") or 0.0)
                queue_wait_ms_by_agent[agent] += float(rec.get("queue_wait_ms") or 0.0)
                if rec.get("ok") is False or rec.get("error"):
                    bucket["errors"] += 1
                if "attempt" in rec:
                    if int(rec.get("attempt") or 1) > 1:
                        bucket["retries"] += 1
                else:
                    bucket["retries"] += int(rec.get("retries") or 0)

            elif rtype == "position":
                player = str(rec.get("player") or "unknown")
                observed_agents.add(player)
                raw_x, raw_z = rec.get("x"), rec.get("z")
                if raw_x is not None and raw_z is not None:
                    try:
                        fx, fz = float(raw_x), float(raw_z)
                    except (TypeError, ValueError):
                        continue
                    dim = str(rec["dimension"]) if rec.get("dimension") is not None else None
                    prev = last_position_by_agent.get(player)
                    if prev is not None:
                        prev_x, prev_z, prev_dim = prev
                        position_intervals_by_agent[player] += 1
                        same_dim = dim is None or prev_dim is None or dim == prev_dim
                        if same_dim and abs(fx - prev_x) < 0.5 and abs(fz - prev_z) < 0.5:
                            still_intervals_by_agent[player] += 1
                    last_position_by_agent[player] = (fx, fz, dim)

            elif rtype == "recovery":
                player = str(rec.get("player") or rec.get("agent") or "unknown")
                observed_agents.add(player)
                if rec.get("reason") in _DISCONNECT_REASONS:
                    disconnects_by_player[player] += 1
                if rec.get("action") == "host_restarted":
                    restarts_by_player[player] += 1
                if rec.get("event") == "max_llm_calls":
                    max_llm_calls_by_agent[player] += 1

    filtered_by_sender: Counter[str] = Counter(filtered_whispers_by_sender)
    bot_chat_by_sender: Counter[str] = Counter()
    for (sender, _text), per_bot_counts in bot_filtered_chat.items():
        bot_chat_by_sender[sender] += max(per_bot_counts.values())
    for sender in set(server_filtered_chat_by_sender) | set(bot_chat_by_sender):
        filtered_by_sender[sender] += max(server_filtered_chat_by_sender[sender], bot_chat_by_sender[sender])

    llm_usage: dict[str, dict[str, Any]] = {}
    for agent, b in sorted(llm_acc.items()):
        reqs = b["requests"]
        llm_usage[agent] = {
            "requests": reqs,
            "input_tokens": b["input_tokens"],
            "output_tokens": b["output_tokens"],
            "total_tokens": b["total_tokens"],
            "mean_latency_ms": round(b["latency_sum_ms"] / reqs, 2) if reqs else 0.0,
            "errors": b["errors"],
            "retries": b["retries"],
        }

    dur = float(duration_s)
    total_deaths = sum(deaths_by_player.values())
    total_failed_tools = sum(failed_tools.values())
    total_refusals = sum(refusals_by_reason.values())
    total_llm_calls = sum(b["requests"] for b in llm_acc.values())

    rates = {
        "deaths_per_hour": _per_hour(total_deaths, dur),
        "failed_tool_calls_per_hour": _per_hour(total_failed_tools, dur),
        "refusals_per_hour": _per_hour(total_refusals, dur),
        "tool_calls_per_hour": _per_hour(total_tool_calls, dur),
        "llm_calls_per_hour": _per_hour(total_llm_calls, dur),
    }

    time_budget: dict[str, dict[str, Any]] = {}
    for agent in sorted(observed_agents):
        llm_ms = llm_acc[agent]["latency_sum_ms"] if agent in llm_acc else 0.0
        llm_time_s = llm_ms / 1000.0
        intervals = position_intervals_by_agent[agent]
        time_budget[agent] = {
            "llm_time_s": round(llm_time_s, 2),
            "llm_time_pct": round(100.0 * llm_time_s / dur, 1) if dur > 0 else 0.0,
            "queue_wait_s": round(queue_wait_ms_by_agent[agent] / 1000.0, 2),
            "tool_calls": tool_calls_by_agent[agent],
            "wait_for_action_calls": wait_for_action_by_agent[agent],
            "max_llm_calls_hits": max_llm_calls_by_agent[agent],
            "still_pct": round(100.0 * still_intervals_by_agent[agent] / intervals, 1) if intervals > 0 else 0.0,
        }

    claims_list = [
        asdict(c) if isinstance(c, UnverifiedClaim) else dict(c)
        for c in unverified_claims
    ]

    return {
        "duration_s": round(dur, 3),
        "end_reason": end_reason,
        "sim_enabled": bool(sim_enabled),
        "baseline": not bool(sim_enabled),
        "ladder": {
            "max": highest_step,
            "highest_step": highest_step,
            "dragon_beaten": highest_step >= 13 or end_reason == "dragon_killed",
            "steps": steps,
            "stats_poll_interval_s": stats_poll_interval_s,
            "unverified_claims": claims_list,
        },
        "deaths": {
            "total": total_deaths,
            "by_cause": dict(deaths_by_cause),
            "by_player": dict(deaths_by_player),
        },
        "failed_tool_calls": {
            "total": total_failed_tools,
            "by_error": dict(failed_tools),
            "by_code": dict(failed_codes),
        },
        "refusals": {
            "total": total_refusals,
            "by_reason": dict(refusals_by_reason),
        },
        "admin_whispers": {
            "total": sum(whispers_by_player.values()),
            "by_player": dict(whispers_by_player),
        },
        "filtered_messages": {
            "total": sum(filtered_by_sender.values()),
            "by_sender": dict(filtered_by_sender),
        },
        "llm_usage": llm_usage,
        "rates": rates,
        "time_budget": time_budget,
        "disconnects": {
            "total": sum(disconnects_by_player.values()),
            "by_player": dict(disconnects_by_player),
        },
        "host_restarts": {
            "total": sum(restarts_by_player.values()),
            "by_player": dict(restarts_by_player),
        },
    }


def write_summary(
    logger: RunLogger,
    *,
    duration_s: float,
    end_reason: str,
    sim_enabled: bool,
    stats_poll_interval_s: float = STATS_POLL_INTERVAL_S,
    unverified_claims: Iterable[UnverifiedClaim | dict[str, Any]] = (),
) -> dict[str, Any]:
    """Build the run summary from `logger.path` and append it as a `summary` record."""
    summary = build_summary(
        logger.path,
        duration_s=duration_s,
        end_reason=end_reason,
        sim_enabled=sim_enabled,
        stats_poll_interval_s=stats_poll_interval_s,
        unverified_claims=unverified_claims,
    )
    logger.log("summary", **summary)
    return summary
