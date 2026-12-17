"""Player guards: role allow-list, rationale checks, 1-action-per-response, chat rules (tasks 3.3, 3.4, 9.4)."""

from __future__ import annotations

import json
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from google.adk.models import LlmResponse
from google.genai import types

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
MAX_CHAT_LEN = 200
# Marks a call LiteLlm dropped for non-JSON arguments; set only by after_model_callback.
MALFORMED_ARGS_KEY = "_malformed_json_args"
MALFORMED_ARGS_TEXT = "not a valid JSON object"


@dataclass
class PlayerGuards:
    """Bundle of ADK callbacks and helpers enforcing player rules for one role."""

    before_tool_callback: Callable[[Any, Any, Any], dict[str, Any] | None]
    after_model_callback: Callable[[Any, Any], LlmResponse | None]
    on_tool_error_callback: Callable[[Any, Any, Any, Exception], dict[str, Any]]
    reset_response: Callable[[], None]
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
) -> PlayerGuards:
    """Build ADK callbacks and tool-call guards for a single role."""
    allowed = role.tools | NOTE_TOOLS
    allowed_csv = ", ".join(sorted(allowed))
    chat_times: deque[float] = deque()
    first_action: str | None = None

    def _refuse(tool_name: str, reason: str, message: str) -> dict[str, str]:
        logger.log("refusal", player=role.bot, role=role.role, tool=tool_name, reason=reason, detail=message)
        return {"error": message}

    def reset_response() -> None:
        nonlocal first_action
        first_action = None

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
        nonlocal first_action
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
        if len(rationale) > MAX_RATIONALE_LEN:
            return _refuse(
                tool_name,
                "rationale_too_long",
                f"rationale too long ({len(rationale)} chars, max {MAX_RATIONALE_LEN}); make it shorter",
            )
        parsed["rationale"] = rationale

        if tool_name not in INFO_TOOLS and first_action is not None:
            return _refuse(tool_name, "parallel_action", f"wait for the result of {first_action} first")

        if rules is not None and tool_name == "collect_mob_drop":
            why = rules.refuse_drop(parsed.get("mob_name"), parsed.get("drop_name"))
            if why is not None:
                return _refuse(tool_name, "impossible_source", why)
        if rules is not None and tool_name == "collect_block":
            why = rules.refuse_block(parsed.get("block_name"), carried_fn())
            if why is not None:
                return _refuse(tool_name, "tool_tier", why)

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
        validate_tool_call=validate_tool_call,
        logger=logger,
    )
