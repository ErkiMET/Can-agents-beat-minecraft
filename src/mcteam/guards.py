"""Player guards: role allow-list, rationale checks, 1-action-per-response, chat rules (tasks 3.3, 3.4, 9.4)."""

from __future__ import annotations

import json
import time
from collections import Counter, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from google.adk.models import LlmResponse
from google.genai import types

from mcteam.context import extract_status_snapshot, position_tag
from mcteam.game_rules import GameRules
from mcteam.log import RunLogger
from mcteam.roles import Role

NOTE_TOOLS = frozenset({"team_note_save", "team_note_read"})
INFO_TOOLS = frozenset({
    "view_status", "view_blocks", "view_frontier", "view_crafting_requirements",
    "wait_for_action", "team_note_read", "team_note_save",
})
NON_FOREGROUND_TOOLS = INFO_TOOLS | frozenset({"cancel_foreground_action"})
MAX_RATIONALE_LEN = 200
STUCK_NUDGE_FAILURES = 8  # real failures in a row before the next action is refused once with a warning
STUCK_BLOCK_FAILURES = 16  # real failures in a row before the repeat offenders are blocked
STUCK_REPEAT_MIN = 3  # a tool must have failed this often in the streak to be blocked
STUCK_BLOCK_TURNS = 5  # model responses the block lasts
# Never blocked: the player may need these to survive, ask for help or finish a pending action.
NEVER_BLOCKED = INFO_TOOLS | frozenset({"eat_food", "equip", "send_message", "cancel_foreground_action"})
# Handshake errors of the async-action protocol say nothing about being stuck.
HANDSHAKE_ERRORS = frozenset({"ACTION_BUSY", "RESULT_NOT_RETRIEVED", "ACTION_NOT_FOUND", "SUBMISSION_CONFLICT"})
# Precondition/rule refusals that indicate a player is repeating an impossible action.
COUNTED_REFUSALS = frozenset({
    "tool_tier", "impossible_source", "no_drops_nearby", "no_furnace_carried", "out_of_role", "tool_error",
})
TRUNCATION_MARK = "..."
MAX_CHAT_LEN = 200
# Marks a call LiteLlm dropped for non-JSON arguments; set only by after_model_callback.
MALFORMED_ARGS_KEY = "_malformed_json_args"
MALFORMED_ARGS_TEXT = "not a valid JSON object"
# Models frequently prefix vanilla meat drops with "raw_" (by analogy with raw_iron).
_HUNT_DROP_ALIASES = {
    "raw_beef": "beef",
    "raw_porkchop": "porkchop",
    "raw_mutton": "mutton",
    "raw_chicken": "chicken",
    "raw_rabbit": "rabbit",
    "raw_cod": "cod",
    "raw_salmon": "salmon",
}


class RecordResultFn(Protocol):
    def __call__(self, tool_name: str, error: str | None, *, pending: bool = False) -> None: ...


@dataclass
class PlayerGuards:
    """Bundle of ADK callbacks and helpers enforcing player rules for one role."""

    before_tool_callback: Callable[[Any, Any, Any], dict[str, Any] | None]
    after_model_callback: Callable[[Any, Any], LlmResponse | None]
    on_tool_error_callback: Callable[[Any, Any, Any, Exception], dict[str, Any]]
    reset_response: Callable[[], None]
    record_result: RecordResultFn
    validate_tool_call: Callable[[str, Any], tuple[dict[str, Any] | None, dict[str, Any] | None]]
    logger: RunLogger | None = None


def make_player_guards(
    role: Role,
    logger: RunLogger,
    chat_limit: int = 3,
    chat_window_s: float = 10.0,
    clock: Callable[[], float] = time.monotonic,
    on_intent: Callable[[dict[str, Any]], None] | None = None,
    rules: GameRules | None = None,
    carried_fn: Callable[[], Mapping[str, int] | None] = lambda: None,
    status_fn: Callable[[], Any] = lambda: None,
) -> PlayerGuards:
    """Build ADK callbacks and tool-call guards for a single role."""
    allowed = role.tools | NOTE_TOOLS
    allowed_csv = ", ".join(sorted(allowed))
    chat_times: deque[float] = deque()
    first_action: str | None = None
    turn = 0
    streak = 0
    streak_tools: Counter[str] = Counter()  # failures per tool in the current streak
    nudge_pending = False
    blocked: set[str] = set()
    blocked_until = 0

    def _shorten(text: str) -> str:
        """Cut at a word boundary so the result, with the mark, fits MAX_RATIONALE_LEN."""
        cut = text[: MAX_RATIONALE_LEN - len(TRUNCATION_MARK)]
        if " " in cut and not text[len(cut)].isspace():
            cut = cut.rsplit(" ", 1)[0]
        return cut.rstrip() + TRUNCATION_MARK

    def record_result(tool_name: str, error: str | None, *, pending: bool = False) -> None:
        """Feed one tool result: real failures extend the streak, a settled success resets it."""
        nonlocal streak, blocked, blocked_until, nudge_pending
        if pending:
            return
        if tool_name in INFO_TOOLS and tool_name != "wait_for_action":
            return
        if error in HANDSHAKE_ERRORS:
            return
        if error is None:
            streak = 0
            streak_tools.clear()
            nudge_pending = False
            return
        streak += 1
        streak_tools[tool_name] += 1
        if streak == STUCK_NUDGE_FAILURES:
            nudge_pending = True
            logger.log("stuck", player=role.bot, role=role.role, action="nudge", blocked=[], failures=streak, last_error=error)
        if streak >= STUCK_BLOCK_FAILURES and streak % STUCK_BLOCK_FAILURES == 0:
            offenders = {t for t, n in streak_tools.items() if n >= STUCK_REPEAT_MIN and t not in NEVER_BLOCKED}
            if offenders:
                blocked = offenders
                blocked_until = turn + STUCK_BLOCK_TURNS
                nudge_pending = False  # the block already carries the warning
                logger.log(
                    "stuck", player=role.bot, role=role.role, action="block",
                    blocked=sorted(blocked), failures=streak, last_error=error,
                )

    def _refuse(tool_name: str, reason: str, message: str) -> dict[str, str]:
        logger.log("refusal", player=role.bot, role=role.role, tool=tool_name, reason=reason, detail=message)
        if reason in COUNTED_REFUSALS:
            record_result(tool_name, reason)
        return {"error": message}

    def reset_response() -> None:
        nonlocal first_action, turn
        first_action = None
        turn += 1

    def after_model_callback(callback_context: Any, llm_response: Any) -> LlmResponse | None:
        reset_response()
        # LiteLlm drops calls whose arguments are not a JSON object and only reports them in error_message
        # (error_code is MALFORMED_FUNCTION_CALL, or MAX_TOKENS when the model was cut off mid-call).
        # Put each one back as a marked call so before_tool_callback refuses it with an error result
        # and the model can retry within the same turn.
        detail = getattr(llm_response, "error_message", None) or ""
        if MALFORMED_ARGS_TEXT not in detail:
            return None
        # shortcut: tool names exist only in ADK's message wording; google-adk is pinned to ~=2.16 for this.
        names = detail.rsplit(": ", 1)[-1].split(", ")
        parts = list(llm_response.content.parts or []) if llm_response.content else []
        parts += [types.Part(function_call=types.FunctionCall(name=n, args={MALFORMED_ARGS_KEY: True})) for n in names]
        llm_response.content = types.Content(role="model", parts=parts)
        llm_response.error_code = None
        llm_response.error_message = None
        return llm_response

    def validate_tool_call(tool_name: str, raw_args: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        if tool_name not in allowed:
            return _refuse(
                tool_name,
                "out_of_role",
                f"tool {tool_name!r} is not allowed for {role.role}; allowed tools: {allowed_csv}",
            ), None
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
            except json.JSONDecodeError as exc:
                return _refuse(tool_name, "malformed_json", f"malformed JSON arguments: {exc.msg}"), None
        else:
            parsed = raw_args
        if not isinstance(parsed, dict):
            return _refuse(tool_name, "malformed_args", "tool arguments must be a JSON object"), None
        if parsed.get(MALFORMED_ARGS_KEY) is True:
            return _refuse(
                tool_name,
                "malformed_json",
                f"arguments for {tool_name} were {MALFORMED_ARGS_TEXT}; call it again with a JSON object",
            ), None
        return None, parsed

    def before_tool_callback(tool: Any, args: Any, tool_context: Any) -> dict[str, Any] | None:
        nonlocal first_action, nudge_pending
        tool_name = getattr(tool, "name", None) or str(tool)
        err, parsed = validate_tool_call(tool_name, args)
        if err is not None:
            return err
        assert parsed is not None

        raw_rationale = parsed.get("rationale")
        if not isinstance(raw_rationale, str):
            return _refuse(tool_name, "empty_rationale", "state why in rationale")
        rationale = " ".join(raw_rationale.splitlines()).strip()
        if not rationale:
            return _refuse(tool_name, "empty_rationale", "state why in rationale")
        truncated = len(rationale) > MAX_RATIONALE_LEN
        if truncated:
            rationale = _shorten(rationale)
        parsed["rationale"] = rationale

        if tool_name in blocked and turn <= blocked_until:
            names = ", ".join(sorted(blocked))
            return _refuse(
                tool_name,
                "stuck_blocked",
                f"{names} failed {streak} times in a row without any success, so they are blocked for a few turns; "
                "look around with view_status, then try a different kind of action or help a teammate with their step",
            )
        if nudge_pending and tool_name not in NEVER_BLOCKED:
            nudge_pending = False
            return _refuse(
                tool_name,
                "stuck_nudge",
                f"your last {streak} actions all failed ({', '.join(f'{t} x{n}' for t, n in streak_tools.most_common(3))}); "
                "check view_status, change what you are doing, or help a teammate with their step. You may repeat this call if it is really needed",
            )

        if tool_name not in INFO_TOOLS and first_action is not None:
            return _refuse(tool_name, "parallel_action", f"wait for the result of {first_action} first")

        if tool_name in NON_FOREGROUND_TOOLS:
            # Read-only and cancel tools reject submission_id with MCP -32602.
            parsed.pop("submission_id", None)

        if tool_name == "collect_mob_drop" and isinstance(parsed.get("drop_name"), str):
            raw_drop = parsed["drop_name"].strip().lower().removeprefix("minecraft:")
            if raw_drop in _HUNT_DROP_ALIASES:
                parsed["drop_name"] = _HUNT_DROP_ALIASES[raw_drop]

        if rules is not None and tool_name == "collect_mob_drop":
            why = rules.refuse_drop(parsed.get("mob_name"), parsed.get("drop_name"))
            if why is not None:
                return _refuse(tool_name, "impossible_source", why)
        if rules is not None and tool_name == "collect_block":
            why = rules.refuse_block(parsed.get("block_name"), carried_fn())
            if why is not None:
                return _refuse(tool_name, "tool_tier", why)

        if tool_name == "pick_up_items":
            snap = extract_status_snapshot(status_fn())
            if snap["available"] and len(snap["nearby"]["dropped_items"]) == 0:
                return _refuse(
                    tool_name,
                    "no_drops_nearby",
                    "your latest status shows no dropped items nearby, so there is nothing to pick up; "
                    "if a teammate is handing you something, wait for their chat message and check view_status again",
                )

        if tool_name == "drop_item" and parsed.get("to_player") and "allow_equipped" not in parsed:
            # Handing over what is in hand is the usual request; without this it fails with DROP_HELD.
            parsed["allow_equipped"] = True

        if parsed.get("temporary_workstation") is True and tool_name in ("craft_item", "smelt_item"):
            carried = carried_fn()
            if carried is not None:
                if tool_name == "craft_item" and not carried.get("crafting_table"):
                    # Without a carried table the flag fails (WORKSTATION_NOT_CARRIED); without it the host
                    # uses a table in reach or crafts and places one.
                    del parsed["temporary_workstation"]
                elif tool_name == "smelt_item" and not carried.get("furnace"):
                    return _refuse(
                        tool_name,
                        "no_furnace_carried",
                        "you carry no furnace; craft one first with craft_item (8 cobblestone), then smelt",
                    )

        if tool_name == "send_message":
            # mine-ai-mcp's send_message input is a strict object whose only field is `message`.
            text = parsed.get("message")
            if not isinstance(text, str):
                return _refuse(tool_name, "invalid_chat", "put the chat text in the 'message' string argument")
            if text.startswith("/"):
                return _refuse(tool_name, "chat_command", "server/chat commands starting with '/' are not allowed")
            if len(text) > MAX_CHAT_LEN:
                return _refuse(
                    tool_name,
                    "chat_too_long",
                    f"chat message too long ({len(text)} chars, max {MAX_CHAT_LEN})",
                )
            now = clock()
            while chat_times and chat_times[0] <= now - chat_window_s:
                chat_times.popleft()
            if len(chat_times) >= chat_limit:
                return _refuse(
                    tool_name,
                    "chat_rate_limit",
                    f"chat rate limit exceeded (max {chat_limit} messages per {chat_window_s:g}s)",
                )
            chat_times.append(now)
            tag = position_tag(extract_status_snapshot(status_fn()))
            if tag is not None and tag not in text:
                # Appended after the length check so teammates always see where the sender is.
                parsed["message"] = f"{text} {tag}"

        if tool_name not in INFO_TOOLS:
            first_action = tool_name

        call_id = getattr(tool_context, "function_call_id", None)
        kind = "info" if tool_name in INFO_TOOLS else "action"
        rec = logger.log(
            "intent",
            player=role.bot,
            role=role.role,
            tool=tool_name,
            kind=kind,
            rationale=rationale,
            call_id=call_id,
            **({"rationale_truncated": True} if truncated else {}),
        )
        if on_intent is not None:
            on_intent(rec)
        return None

    def on_tool_error_callback(tool: Any, args: Any, tool_context: Any, error: Exception) -> dict[str, Any]:
        tool_name = getattr(tool, "name", None) or str(tool)
        return _refuse(tool_name, "tool_error", str(error))

    return PlayerGuards(
        before_tool_callback=before_tool_callback,
        after_model_callback=after_model_callback,
        on_tool_error_callback=on_tool_error_callback,
        reset_response=reset_response,
        record_result=record_result,
        validate_tool_call=validate_tool_call,
        logger=logger,
    )
