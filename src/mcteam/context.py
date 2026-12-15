"""Bounded player prompt, turn call cap, and death notices (tasks 9.1, 9.2)."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from google.adk.agents import RunConfig
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.adk.models import LlmRequest, LlmResponse
from google.adk.runners import Runner
from google.genai import types

from mcteam.log import RunLogger
from mcteam.roles import Role, team_list

TURN_RUN_CONFIG = RunConfig(max_llm_calls=6)


@dataclass(frozen=True)
class DeathNotice:
    """A player death waiting to be shown on the player's next turn."""

    cause: str


class DeathTracker:
    """Deduplicate death notices from bot events and server logs and bind them per turn."""

    def __init__(
        self,
        dedup_window_s: float = 10.0,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._dedup_window_s = dedup_window_s
        self._clock_fn = clock_fn
        self._pending: DeathNotice | None = None
        self._active_invocation_id: str | None = None
        self._active_notice: DeathNotice | None = None
        self._last_recorded_at: float | None = None

    def _record(self, cause: str) -> bool:
        now = self._clock_fn()
        cleaned = " ".join(cause.split()) or "unknown cause"
        if self._pending is not None:
            if self._pending.cause == "unknown cause" and cleaned != "unknown cause":
                self._pending = DeathNotice(cause=cleaned)
                return True
            return False
        if self._last_recorded_at is not None and (now - self._last_recorded_at) < self._dedup_window_s:
            return False
        self._pending = DeathNotice(cause=cleaned)
        self._last_recorded_at = now
        return True

    def record_from_event(self, event: dict[str, Any]) -> bool:
        """Record a death from a mine-ai-mcp player_death event if not a duplicate."""
        if event.get("type") != "player_death":
            return False
        payload = event.get("payload")
        cause = payload.get("cause") if isinstance(payload, dict) else None
        return self._record(str(cause or ""))

    def record_from_log(self, cause: str) -> bool:
        """Record a death from the server log watcher if not already recorded."""
        return self._record(cause)

    def for_turn(self, invocation_id: str) -> DeathNotice | None:
        """Return the death notice for this turn, preserving it across all LLM calls in the turn."""
        if invocation_id != self._active_invocation_id:
            self._active_invocation_id = invocation_id
            self._active_notice = self._pending
            self._pending = None
        return self._active_notice


def _format_status(status: Any, death: DeathNotice | None = None) -> str:
    """Format a compact one-line status, appending a death notice when present."""
    if isinstance(status, dict):
        situation = status["situation"] if isinstance(status.get("situation"), dict) else status
        vitals = situation["vitals"] if isinstance(situation.get("vitals"), dict) else situation
        pos = situation.get("position") or situation.get("pos")
        if isinstance(pos, dict):
            pos_str = f"({pos.get('x', '?')},{pos.get('y', '?')},{pos.get('z', '?')})"
        else:
            pos_str = str(pos) if pos is not None else "?"
        inv = situation.get("inventory")
        if isinstance(inv, dict) and isinstance(inv.get("stacks"), list):
            inv_items = inv["stacks"][:8]
        elif isinstance(inv, list):
            inv_items = inv[:8]
        else:
            inv_items = None
        if inv_items is not None:
            inv_str = ", ".join(
                f"{item.get('name', '?')}x{item.get('count', 1)}"
                if isinstance(item, dict)
                else str(item)
                for item in inv_items
            )
        else:
            inv_str = str(inv) if inv is not None else ""
        parts = [
            f"health={vitals.get('health', '?')}",
            f"food={vitals.get('food', '?')}",
            f"dim={situation.get('dimension', '?')}",
            f"pos={pos_str}",
        ]
        if inv_str:
            parts.append(f"inv=[{inv_str}]")
        line = " ".join(parts)
    elif status is None:
        line = "(unavailable)"
    else:
        line = " ".join(str(status).split())

    if death is not None:
        line = f"{line} | you died ({death.cause}), items dropped at last position"
    return f"Status: {line}"


def _format_notes(notes: Any) -> str:
    if not notes:
        return "Team notes: (none)"
    if isinstance(notes, str):
        return f"Team notes: {notes}"
    lines: list[str] = []
    for entry in notes:
        if isinstance(entry, dict) and "text" in entry:
            player = str(entry.get("player") or "").strip()
            text = str(entry.get("text") or "").strip()
            if text:
                lines.append(f"{player}: {text}" if player else text)
        else:
            text = str(entry).strip()
            if text:
                lines.append(text)
    if not lines:
        return "Team notes: (none)"
    return "Team notes:\n" + "\n".join(lines)


def _format_chat(items: Any) -> str:
    if not items:
        return "New chat: (none)"
    if isinstance(items, str):
        return f"New chat: {items}"
    lines = [str(x) for x in items if str(x).strip()]
    if not lines:
        return "New chat: (none)"
    return "New chat:\n" + "\n".join(lines)


def _is_turn_boundary(content: types.Content) -> bool:
    if content.role != "user":
        return False
    parts = content.parts or []
    return not parts or not all(p.function_response is not None for p in parts)


def _turn_has_tool_use(turn: list[types.Content]) -> bool:
    return any(
        part.function_call is not None or part.function_response is not None
        for content in turn
        for part in (content.parts or [])
    )


def _shorten_one_line(value: Any, max_chars: int) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str) if isinstance(value, (dict, list)) else str(value)
    one_line = " ".join(text.split())
    if len(one_line) <= max_chars:
        return one_line
    return one_line[: max(0, max_chars - 3)] + "..."


def _shorten_turn_results(turn: list[types.Content], max_result_chars: int) -> list[types.Content]:
    shortened: list[types.Content] = []
    for content in turn:
        parts = content.parts or []
        if not any(p.function_response is not None for p in parts):
            shortened.append(content)
            continue
        new_parts: list[types.Part] = []
        for part in parts:
            if part.function_response is None:
                new_parts.append(part)
                continue
            fr = part.function_response
            summary = _shorten_one_line(fr.response, max_result_chars)
            new_parts.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        id=fr.id,
                        name=fr.name,
                        response={"summary": summary},
                    )
                )
            )
        shortened.append(types.Content(role=content.role, parts=new_parts))
    return shortened


def make_bounded_prompt_callback(
    role: Role,
    status_fn: Callable[[], Any],
    notes_fn: Callable[[], Any],
    chat_fn: Callable[[], Any],
    death_tracker: DeathTracker | None = None,
    max_turns: int = 8,
    max_result_chars: int = 160,
) -> Callable[[CallbackContext, LlmRequest], LlmResponse | None]:
    """Create an ADK before_model_callback that keeps prompt context bounded to max_turns."""
    team = team_list()
    sys_text = role.instructions if team in role.instructions else f"{role.instructions}\n{team}"

    def _before_model(callback_context: CallbackContext, llm_request: LlmRequest) -> LlmResponse | None:
        if llm_request.config is None:
            llm_request.config = types.GenerateContentConfig()
        llm_request.config.system_instruction = sys_text

        death = death_tracker.for_turn(callback_context.invocation_id) if death_tracker is not None else None
        header = "\n".join([
            _format_status(status_fn(), death),
            _format_notes(notes_fn()),
            _format_chat(chat_fn()),
        ])

        turns: list[list[types.Content]] = []
        for content in llm_request.contents or []:
            if _is_turn_boundary(content) or not turns:
                turns.append([content])
            else:
                turns[-1].append(content)

        # Require a tool call on the first LLM call of a turn (and drop prior text-only turns)
        # so weak models cannot lock the sliding window into a short-text degeneration loop.
        current_needs_tool = bool(turns) and not _turn_has_tool_use(turns[-1])
        llm_request.config.tool_config = types.ToolConfig(
            function_calling_config=types.FunctionCallingConfig(
                mode=(
                    types.FunctionCallingConfigMode.ANY
                    if current_needs_tool
                    else types.FunctionCallingConfigMode.AUTO
                )
            )
        )

        useful_turns = [t for t in turns[:-1] if _turn_has_tool_use(t)] + turns[-1:] if turns else []
        kept_turns = useful_turns[-max_turns:] if max_turns > 0 else []
        trimmed_contents: list[types.Content] = [
            types.Content(role="user", parts=[types.Part(text=header)])
        ]
        for idx, turn in enumerate(kept_turns):
            is_older = idx < len(kept_turns) - 1
            trimmed_contents.extend(_shorten_turn_results(turn, max_result_chars) if is_older else turn)

        llm_request.contents = trimmed_contents
        return None

    return _before_model


async def run_bounded_turn(
    runner: Runner,
    *,
    user_id: str,
    session_id: str,
    new_message: types.Content,
    run_config: RunConfig = TURN_RUN_CONFIG,
    logger: RunLogger | None = None,
    agent: str = "",
) -> bool:
    """Run one turn capped by run_config.max_llm_calls; log recovery and return False if capped."""
    try:
        async for _ in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=new_message,
            run_config=run_config,
        ):
            pass
    except LlmCallsLimitExceededError:
        if logger is not None:
            logger.log(
                "recovery",
                agent=agent,
                event="max_llm_calls",
                max_llm_calls=run_config.max_llm_calls,
            )
        return False
    return True
