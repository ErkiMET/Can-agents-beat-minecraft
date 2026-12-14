"""Run summary aggregation from `run.jsonl` (task 5.5, run-logging spec)."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from mcteam.ladder import STATS_POLL_INTERVAL_S, UnverifiedClaim
from mcteam.log import RunLogger

VALID_END_REASONS = frozenset({"time_box", "dragon_killed", "interrupted", "llm_unavailable"})
_DISCONNECT_REASONS = frozenset({"kick", "leave", "health_check_failed"})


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
    refusals_by_reason: Counter[str] = Counter()
    whispers_by_player: Counter[str] = Counter()
    filtered_whispers_by_sender: Counter[str] = Counter()
    server_filtered_chat_by_sender: Counter[str] = Counter()
    bot_filtered_chat: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    disconnects_by_player: Counter[str] = Counter()
    restarts_by_player: Counter[str] = Counter()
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

            elif rtype == "tool_result":
                err = rec.get("error")
                if err:
                    failed_tools[str(err)] += 1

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
                bucket = llm_acc[agent]
                bucket["requests"] += 1
                bucket["input_tokens"] += int(rec.get("input_tokens") or 0)
                bucket["output_tokens"] += int(rec.get("output_tokens") or 0)
                bucket["total_tokens"] += int(rec.get("total_tokens") or 0)
                bucket["latency_sum_ms"] += float(rec.get("duration_ms") or 0.0)
                if rec.get("ok") is False or rec.get("error"):
                    bucket["errors"] += 1
                if "attempt" in rec:
                    if int(rec.get("attempt") or 1) > 1:
                        bucket["retries"] += 1
                else:
                    bucket["retries"] += int(rec.get("retries") or 0)

            elif rtype == "recovery":
                player = str(rec.get("player") or rec.get("agent") or "unknown")
                if rec.get("reason") in _DISCONNECT_REASONS:
                    disconnects_by_player[player] += 1
                if rec.get("action") == "host_restarted":
                    restarts_by_player[player] += 1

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

    claims_list = [
        asdict(c) if isinstance(c, UnverifiedClaim) else dict(c)
        for c in unverified_claims
    ]

    return {
        "duration_s": round(float(duration_s), 3),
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
            "total": sum(deaths_by_player.values()),
            "by_cause": dict(deaths_by_cause),
            "by_player": dict(deaths_by_player),
        },
        "failed_tool_calls": {
            "total": sum(failed_tools.values()),
            "by_error": dict(failed_tools),
        },
        "refusals": {
            "total": sum(refusals_by_reason.values()),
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
