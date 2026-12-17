"""Live player agent creation, event filtering, async action wrapper, and turn loop (tasks 3.2, 3.5, 3.7, 3.8)."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast

from google.adk.agents import LlmAgent, RunConfig
from google.adk.agents.callback_context import CallbackContext
from google.adk.models import LlmRequest, LlmResponse
from google.adk.runners import InMemoryRunner
from google.adk.tools import FunctionTool
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
from google.genai import types
from mcp.client import streamable_http

from mcteam.context import (
    TURN_RUN_CONFIG,
    DeathTracker,
    extract_status_snapshot,
    make_bounded_prompt_callback,
    run_bounded_turn,
)
from mcteam.game_rules import CRAFT_ERROR_CODES, GameRules, RuleHints
from mcteam.guards import NON_FOREGROUND_TOOLS, NOTE_TOOLS, PlayerGuards
from mcteam.log import RunLogger
from mcteam.roles import BOTS, Role
from mcteam.summary import extract_error_code

BOT_TO_ROLE: dict[str, str] = {bot: role for role, bot in BOTS.items()}
DEFAULT_WAIT_TIMEOUT_MS = 30_000
DEFAULT_MAX_WAIT_TIMEOUT_MS = 60_000
MAX_MARKDOWN_CONTENT_CHARS = 1500
COBBLESTONE_SWAP_NOTE = "this call mines stone, not cobblestone blocks: stone drops cobblestone and is safer to find"
MCP_HTTP_TIMEOUT_S = 180
ORCHESTRATOR_RATIONALE = "orchestrator: per-turn observation"

_MARKDOWN_FAILURE_RE = re.compile(r"\*\*Status:\*\*\s*failed|\*\*Observed stop:\*\*|Refused\s*\(|MCP error -32602")
_PROJECT_STRIP_KEYS = frozenset({"survivalPolicy", "request", "survival"})


def _unwrap_tool_payload(response: Any) -> Any:
    """Extract structured JSON data from an MCP CallToolResult or ActionOutput dict."""
    if not isinstance(response, dict):
        return response
    data: Any = response
    sc = response.get("structuredContent")
    if isinstance(sc, dict):
        inner = sc.get("response")
        data = inner["data"] if isinstance(inner, dict) and "data" in inner else sc
    if isinstance(data, dict) and "state" not in data and isinstance(data.get("result"), dict):
        return data["result"]
    return data


def _clamp_timeout_ms(raw: Any, default_ms: int, max_ms: int) -> int:
    """Parse a model-supplied timeout safely, falling back to default_ms on invalid input."""
    if raw is None or isinstance(raw, bool):
        return default_ms
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return default_ms
    return min(max(1, parsed), max_ms)


def _accepts_response_format(tool: Any) -> bool:
    """Return True if a tool accepts mine-ai-mcp's `response_format` parameter."""
    fn = getattr(tool, "func", None)
    if isinstance(tool, FunctionTool) or callable(fn):
        target = fn if callable(fn) else tool
    elif callable(tool):
        target = tool
    else:
        return True
    try:
        sig = inspect.signature(target)
    except (TypeError, ValueError):
        return False
    if "response_format" in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    suffix = "...[truncated]"
    return text[: max(0, max_chars - len(suffix))] + suffix


def _join_content_text(response: dict[str, Any]) -> str:
    content = response.get("content")
    if not isinstance(content, list):
        return ""
    chunks = [
        block["text"]
        for block in content
        if isinstance(block, dict) and isinstance(block.get("text"), str) and block["text"]
    ]
    return "\n".join(chunks)


def _extract_code_from_text(text: str) -> str | None:
    if not text:
        return None
    # Delegate to summary.extract_error_code so player.py and summary.py agree 100% on text codes.
    code = extract_error_code("tool_error", {"content": [{"type": "text", "text": text}]})
    return None if not code or code == "tool_error" else code


def _iter_response_dicts(response: Any) -> list[dict[str, Any]]:
    if not isinstance(response, dict):
        return []
    ordered: list[dict[str, Any]] = []
    seen: set[int] = set()

    def _add(obj: Any) -> None:
        if isinstance(obj, dict) and id(obj) not in seen:
            seen.add(id(obj))
            ordered.append(obj)

    def _add_nested(root: Any) -> None:
        if not isinstance(root, dict):
            return
        output = root.get("output")
        if isinstance(output, dict):
            _add(output.get("result"))
            _add(output)
        _add(root.get("result"))
        _add(root)

    sc = response.get("structuredContent")
    if isinstance(sc, dict):
        inner = sc.get("response")
        data = inner["data"] if isinstance(inner, dict) and "data" in inner else sc
        _add_nested(data)
        _add(sc)
    _add_nested(response)
    return ordered


def _collect_error_texts(response: Any, candidates: list[dict[str, Any]]) -> list[str]:
    texts: list[str] = []
    for candidate in candidates:
        err = candidate.get("error")
        if isinstance(err, str) and err.strip():
            texts.append(err)
    if isinstance(response, dict):
        sc = response.get("structuredContent")
        if isinstance(sc, dict):
            inner = sc.get("response")
            if isinstance(inner, dict) and isinstance(inner.get("markdown"), str) and inner["markdown"].strip():
                texts.append(inner["markdown"])
        joined = _join_content_text(response)
        if joined:
            texts.append(joined)
    return texts


def _is_error_response(response: Any, candidates: list[dict[str, Any]]) -> bool:
    is_explicit_non_error = isinstance(response, dict) and response.get("isError") is False
    has_partial_status = any(c.get("status") == "partial" for c in candidates)
    for candidate in candidates:
        if candidate.get("isError") is True:
            return True
        if candidate.get("ok") is False:
            return True
        if candidate.get("state") in ("refused", "failed", "error", "storage_failed"):
            return True
        if candidate.get("status") in ("failed", "cancelled", "error"):
            return True
        if candidate.get("error"):
            # Partial results kept some ground (mine-ai-mcp mcp.ts:140): only total stops are errors.
            if candidate.get("status") == "partial" or (is_explicit_non_error and has_partial_status):
                continue
            return True
    if isinstance(response, dict) and not is_explicit_non_error and response.get("state") != "settled":
        sc = response.get("structuredContent")
        inner = sc.get("response") if isinstance(sc, dict) else None
        md = inner.get("markdown") if isinstance(inner, dict) and isinstance(inner.get("markdown"), str) else ""
        content_text = _join_content_text(response)
        for text in (md, content_text):
            if text and _MARKDOWN_FAILURE_RE.search(text):
                return True
    return False


def extract_tool_error_code(response: Any) -> str | None:
    """Extract a normalized machine-readable error code from a failing tool response, if present."""
    candidates = _iter_response_dicts(response)
    if not _is_error_response(response, candidates):
        return None
    for candidate in candidates:
        code = candidate.get("code")
        if code:
            return str(code)
    for text in _collect_error_texts(response, candidates):
        code = _extract_code_from_text(text)
        if code:
            return code
    return None


def extract_tool_error(response: Any) -> str | None:
    """Return a concise error code or message if a tool response indicates failure or refusal."""
    candidates = _iter_response_dicts(response)
    if not _is_error_response(response, candidates):
        return None
    code = extract_tool_error_code(response)
    if code is not None:
        return code
    for candidate in candidates:
        if candidate.get("error"):
            return str(candidate["error"])
        if candidate.get("ok") is False:
            return str(candidate.get("reason") or "tool_failed")
        state = candidate.get("state")
        if state in ("refused", "failed", "error", "storage_failed"):
            return str(state)
        status = candidate.get("status")
        if status in ("failed", "cancelled", "error"):
            return str(status)
        if candidate.get("isError") is True:
            return "tool_error"
    return "tool_error"


def _detect_dimension(value: Any, *, depth: int = 0) -> str | None:
    if depth > 4 or not isinstance(value, dict):
        return None
    dim = value.get("dimension")
    if isinstance(dim, str) and dim.strip():
        return dim.strip().lower().removeprefix("minecraft:")
    for key in ("situation", "result", "output"):
        found = _detect_dimension(value.get(key), depth=depth + 1)
        if found is not None:
            return found
    return None


def _prune_payload(value: Any, *, keep_end_fight: bool) -> Any:
    if isinstance(value, dict):
        return {
            k: _prune_payload(v, keep_end_fight=keep_end_fight)
            for k, v in value.items()
            if k not in _PROJECT_STRIP_KEYS and (keep_end_fight or k != "endFight")
        }
    if isinstance(value, list):
        return [_prune_payload(item, keep_end_fight=keep_end_fight) for item in value]
    return value


def project_tool_response(
    response: Any,
    *,
    max_text_chars: int = MAX_MARKDOWN_CONTENT_CHARS,
) -> dict[str, Any] | None:
    """Project an MCP envelope or huge markdown response into a compact LLM-facing dict.

    Returns None for small plain dicts so callers/tests receive the original object untouched.
    """
    if not isinstance(response, dict):
        return None

    sc = response.get("structuredContent")
    if isinstance(sc, dict):
        inner = sc.get("response")
        if isinstance(inner, dict) and inner.get("format") == "markdown" and isinstance(inner.get("markdown"), str):
            projected: dict[str, Any] = {"text": _truncate_text(inner["markdown"], max_text_chars)}
            if response.get("isError") is True:
                projected["isError"] = True
            code = extract_tool_error_code(response)
            if code is not None:
                projected["code"] = code
            return projected

        data: Any = inner["data"] if isinstance(inner, dict) and "data" in inner else sc
        if isinstance(data, dict):
            keep_end_fight = _detect_dimension(data) == "the_end"
            projected = _prune_payload(data, keep_end_fight=keep_end_fight)
        else:
            projected = {"result": data}

        if response.get("isError") is True:
            projected.setdefault("isError", True)
            code = extract_tool_error_code(response)
            if code is not None:
                projected.setdefault("code", code)
            has_inner_error = bool(projected.get("error"))
            res_obj = projected.get("result")
            if not has_inner_error and isinstance(res_obj, dict):
                has_inner_error = bool(res_obj.get("error"))
            out_obj = projected.get("output")
            if not has_inner_error and isinstance(out_obj, dict):
                out_res = out_obj.get("result")
                has_inner_error = bool(out_obj.get("error")) or (
                    isinstance(out_res, dict) and bool(out_res.get("error"))
                )
            if not has_inner_error:
                outer_text = _join_content_text(response)
                if outer_text:
                    projected["error"] = _truncate_text(outer_text, 400)
        return projected

    if isinstance(response.get("content"), list):
        joined = _join_content_text(response)
        if len(joined) > max_text_chars:
            projected = {"text": _truncate_text(joined, max_text_chars)}
            if response.get("isError") is True:
                projected["isError"] = True
            code = extract_tool_error_code(response)
            if code is not None:
                projected["code"] = code
            return projected

    return None


def _requested_crafts(response: Any, args: Any) -> list[tuple[str, int]]:
    """Items of a craft request, from the result (so it also works after wait_for_action) or else the arguments."""
    for candidate in _iter_response_dicts(response):
        detail = candidate.get("craft") or candidate.get("requirements")
        if isinstance(detail, dict) and isinstance(detail.get("items"), list):
            return [(str(i["item"]), int(i.get("requested") or i.get("count") or 1)) for i in detail["items"]]
    items = args.get("items") if isinstance(args, dict) else None
    crafts = []
    for i in items if isinstance(items, list) else []:
        if isinstance(i, dict):
            try:
                count = int(i.get("count") or 1)
            except (TypeError, ValueError):
                count = 1
            crafts.append((str(i.get("item_name")), count))
    return crafts


def _is_result_not_retrieved_override(override: dict[str, Any] | None) -> bool:
    if not isinstance(override, dict):
        return False
    return override.get("ok") is False and str(override.get("error", "")).startswith("RESULT_NOT_RETRIEVED")


class AsyncActionWrapper:
    """Injects JSON format & foreground submission metadata, bounds timeouts, and projects responses."""

    def __init__(
        self,
        default_wait_timeout_ms: int = DEFAULT_WAIT_TIMEOUT_MS,
        max_wait_timeout_ms: int = DEFAULT_MAX_WAIT_TIMEOUT_MS,
        wait_action_default_ms: int = 30_000,
        wait_action_max_ms: int = 60_000,
    ) -> None:
        self.default_wait_timeout_ms = default_wait_timeout_ms
        self.max_wait_timeout_ms = max_wait_timeout_ms
        self.wait_action_default_ms = wait_action_default_ms
        self.wait_action_max_ms = wait_action_max_ms
        self.pending_action_id: str | None = None

    def before_tool_callback(self, tool: Any, args: Any, tool_context: Any) -> dict[str, Any] | None:
        tool_name = getattr(tool, "name", None) or str(tool)
        if not isinstance(args, dict):
            return None
        if tool_name not in NOTE_TOOLS and _accepts_response_format(tool):
            args["response_format"] = "json"
        if tool_name == "wait_for_action":
            if not args.get("action_id") and self.pending_action_id:
                args["action_id"] = self.pending_action_id
            args["timeout_ms"] = _clamp_timeout_ms(
                args.get("timeout_ms"), self.wait_action_default_ms, self.wait_action_max_ms
            )
        elif tool_name == "cancel_foreground_action":
            if not args.get("action_id") and self.pending_action_id:
                args["action_id"] = self.pending_action_id
        elif tool_name not in NON_FOREGROUND_TOOLS:
            if not args.get("submission_id"):
                args["submission_id"] = uuid.uuid4().hex[:12]
            args["wait_timeout_ms"] = _clamp_timeout_ms(
                args.get("wait_timeout_ms"), self.default_wait_timeout_ms, self.max_wait_timeout_ms
            )
        return None

    def after_tool_callback(
        self,
        tool: Any,
        args: Any,
        tool_context: Any,
        tool_response: Any,
    ) -> dict[str, Any] | None:
        payload = _unwrap_tool_payload(tool_response)
        is_dict = isinstance(payload, dict)
        state = payload.get("state") if is_dict else None
        code = payload.get("code") if is_dict else None

        if code == "RESULT_NOT_RETRIEVED" or (
            code is None and extract_tool_error_code(tool_response) == "RESULT_NOT_RETRIEVED"
        ):
            action_id = (
                (payload.get("unretrievedActionId") or payload.get("actionId") if is_dict else None)
                or self.pending_action_id
                or "unknown"
            )
            if action_id != "unknown":
                self.pending_action_id = str(action_id)
            return {
                "ok": False,
                "error": (
                    f"RESULT_NOT_RETRIEVED: previous action {action_id} is still pending; "
                    f"call wait_for_action(action_id={action_id!r}) before starting another foreground action."
                ),
                "action_id": action_id,
            }

        if state in ("accepted", "pending"):
            act_id = payload.get("actionId") if is_dict else None
            if act_id:
                self.pending_action_id = str(act_id)
        elif state == "refused":
            ref_id = (payload.get("unretrievedActionId") or payload.get("activeActionId")) if is_dict else None
            if ref_id:
                self.pending_action_id = str(ref_id)
        elif state == "settled":
            self.pending_action_id = None

        return project_tool_response(tool_response)


def filter_events(
    events: list[dict[str, Any]],
    bot_name: str,
    admin_sender: str = "Rcon",
    logger: RunLogger | None = None,
) -> list[str]:
    """Filter raw mine-ai-mcp player_message events to trusted team/admin senders and label each kept line."""
    kept: list[str] = []
    for ev in events:
        if ev.get("type") != "player_message":
            continue
        raw_payload = ev.get("payload")
        payload = raw_payload if isinstance(raw_payload, dict) else ev
        channel = payload.get("channel")
        if channel not in ("chat", "whisper"):
            continue
        username = str(payload.get("username", ""))
        text = str(payload.get("message", ""))
        direction = payload.get("direction", "incoming")

        is_outgoing = direction == "outgoing" or username == bot_name
        if is_outgoing:
            continue
        if channel == "chat" and username in BOT_TO_ROLE:
            kept.append(f"<{username} ({BOT_TO_ROLE[username]})> {text}")
            continue
        if channel == "whisper" and username == admin_sender:
            kept.append(f"<{username} (Admin)> {text}")
            continue

        if logger is not None:
            logger.log(
                channel,
                player=bot_name,
                sender=username,
                direction=direction,
                text=text,
                filtered=True,
            )
    return kept


def make_mcp_toolset(role: Role, url: str) -> McpToolset:
    """Create a role-filtered McpToolset with the SSE limit lifted and 180s HTTP timeout."""
    # shortcut: mutates private mcp-sdk kwdefaults to lift 1 MB SSE cap (task 1.5); upgrade once McpToolset exposes max_sse_event_size
    cast(Any, streamable_http.streamable_http_client).__wrapped__.__kwdefaults__["max_sse_event_size"] = None
    return McpToolset(
        connection_params=StreamableHTTPConnectionParams(url=url, timeout=MCP_HTTP_TIMEOUT_S),
        tool_filter=sorted(role.tools),
    )


def create_player_agent(
    role: Role,
    model: Any,
    tools: list[Any],
    guards: PlayerGuards,
    before_model_callback: Callable[..., Any] | None = None,
    async_wrapper: AsyncActionWrapper | None = None,
    logger: RunLogger | None = None,
    rules: GameRules | None = None,
    carried_fn: Callable[[], Mapping[str, int] | None] = lambda: None,
    dimension_fn: Callable[[], str | None] = lambda: None,
) -> LlmAgent:
    """Create an ADK LlmAgent for a player role with guards, async action wrapper, and call/result logging."""
    wrapper = async_wrapper or AsyncActionWrapper()
    run_logger = logger if logger is not None else guards.logger

    before_callbacks: list[Callable[..., Any]] = [guards.before_tool_callback, wrapper.before_tool_callback]
    after_callback: Callable[..., Any] = wrapper.after_tool_callback
    on_error_callback: Callable[..., Any] | list[Callable[..., Any]] = guards.on_tool_error_callback

    if run_logger is not None:
        executed_calls: set[str] = set()
        swapped_calls: set[str] = set()
        hints = RuleHints(rules) if rules else None

        def _call_key(tool_name: str, tool_context: Any) -> str:
            cid = getattr(tool_context, "function_call_id", None)
            return str(cid) if cid is not None else tool_name

        def _log_tool_call(tool: Any, args: Any, tool_context: Any) -> dict[str, Any] | None:
            tool_name = getattr(tool, "name", None) or str(tool)
            key = _call_key(tool_name, tool_context)
            executed_calls.add(key)
            extra: dict[str, Any] = {}
            # Natural cobblestone is mostly spawner-room walls; stone is everywhere and drops the same item.
            if (
                tool_name == "collect_block"
                and str(args.get("block_name")).strip().lower().removeprefix("minecraft:") == "cobblestone"
                and all(args.get(axis) is None for axis in "xyz")
                and str(dimension_fn()).lower().removeprefix("minecraft:") == "overworld"
            ):
                args["block_name"] = "stone"
                swapped_calls.add(key)
                extra["requested_block"] = "cobblestone"
            run_logger.log(
                "tool_call",
                player=role.bot,
                role=role.role,
                tool=tool_name,
                args=dict(args) if isinstance(args, dict) else args,
                call_id=getattr(tool_context, "function_call_id", None),
                **extra,
            )
            return None

        def _after_tool(tool: Any, args: Any, tool_context: Any, tool_response: Any) -> dict[str, Any] | None:
            tool_name = getattr(tool, "name", None) or str(tool)
            key = _call_key(tool_name, tool_context)
            if key not in executed_calls:
                return None
            executed_calls.discard(key)
            override = wrapper.after_tool_callback(tool, args, tool_context, tool_response)
            # Log full raw MCP result (or RESULT_NOT_RETRIEVED rewrite) in run.jsonl while returning
            # the compact projected dict to the LLM.
            logged_result = override if _is_result_not_retrieved_override(override) else tool_response
            fields: dict[str, Any] = {
                "player": role.bot,
                "role": role.role,
                "tool": tool_name,
                "call_id": getattr(tool_context, "function_call_id", None),
                "result": logged_result,
            }
            err = extract_tool_error(logged_result) or (extract_tool_error(override) if override is not None else None)
            if err is not None:
                fields["error"] = err
            lines = [COBBLESTONE_SWAP_NOTE] if key in swapped_calls else []
            swapped_calls.discard(key)
            if hints is not None and rules is not None and tool_name not in NOTE_TOOLS:
                explained: list[str] = []
                if extract_tool_error_code(tool_response) in CRAFT_ERROR_CODES:
                    crafts = _requested_crafts(tool_response, args)
                    texts = _collect_error_texts(tool_response, _iter_response_dicts(tool_response))
                    needs_table = any("No crafting table is in reach" in t for t in texts)
                    why = rules.craft_error(crafts, carried_fn(), needs_table)
                    if why is not None:
                        override = {"state": "settled", "code": "CRAFT_MATERIALS_MISSING", "error": why}
                        explained = [name for name, _ in crafts]
                lines += hints.for_call(args, skip=explained)
            if lines:
                fields["rules_shown"] = lines
                shown = override if override is not None else tool_response
                override = {"rules": "; ".join(lines), **(shown if isinstance(shown, dict) else {"result": shown})}
            run_logger.log("tool_result", **fields)
            return override

        def _log_tool_error(tool: Any, args: Any, tool_context: Any, error: Exception) -> dict[str, Any] | None:
            tool_name = getattr(tool, "name", None) or str(tool)
            key = _call_key(tool_name, tool_context)
            if key in executed_calls:
                executed_calls.discard(key)
                run_logger.log(
                    "tool_result",
                    player=role.bot,
                    role=role.role,
                    tool=tool_name,
                    call_id=getattr(tool_context, "function_call_id", None),
                    result={"ok": False, "error": str(error)},
                    error=str(error),
                )
                return {"error": str(error)}
            return None

        before_callbacks.append(_log_tool_call)
        after_callback = _after_tool
        on_error_callback = [_log_tool_error, guards.on_tool_error_callback]

    return LlmAgent(
        name=role.bot,
        model=model,
        instruction=role.instructions,
        tools=tools,
        before_model_callback=before_model_callback,
        before_tool_callback=before_callbacks,
        after_model_callback=guards.after_model_callback,
        after_tool_callback=after_callback,
        on_tool_error_callback=on_error_callback,
    )


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def build_turn_prompt(turn: int, status: Any, chat_lines: list[str]) -> str:
    """Build a compact per-turn user prompt from current status and filtered chat/whispers."""
    status_str = json.dumps(status, ensure_ascii=False, default=str) if isinstance(status, dict) else str(status)
    lines = [f"Turn {turn}.", f"Status: {status_str}"]
    if chat_lines:
        lines.append("Recent team chat & admin whispers:")
        lines.extend(chat_lines)
    else:
        lines.append("Recent team chat & admin whispers: (none)")
    lines.append("Choose your next step and state your intent in the tool's rationale.")
    return "\n".join(lines)


class PlayerLoop:
    """Per-player turn loop: observe events/status -> filter -> update cache -> run ADK turn."""

    def __init__(
        self,
        role: Role,
        agent: LlmAgent,
        read_recent_events: Callable[..., Any],
        view_status: Callable[..., Any],
        status_cache: dict[str, dict[str, Any]] | None = None,
        stop_event: asyncio.Event | None = None,
        logger: RunLogger | None = None,
        admin_sender: str = "Rcon",
        max_llm_calls: int = TURN_RUN_CONFIG.max_llm_calls,
        app_name: str = "mcteam",
        turn_delay_s: float = 0.0,
        gate: asyncio.Event | None = None,
        on_session_error: Callable[[BaseException], Any] | None = None,
        death_tracker: DeathTracker | None = None,
        on_status: Callable[[str, Any], None] | None = None,
        *,
        notes_fn: Callable[[], Any] | None = None,
        bind_bounded_prompt: bool = False,
        max_turns: int = 8,
        max_result_chars: int = 160,
        max_current_result_chars: int = 2400,
    ) -> None:
        self.role = role
        self.agent = agent
        self.read_recent_events = read_recent_events
        self.view_status = view_status
        self.status_cache = status_cache if status_cache is not None else {}
        self.stop_event = stop_event if stop_event is not None else asyncio.Event()
        self.logger = logger
        self.admin_sender = admin_sender
        self.max_llm_calls = max_llm_calls
        self.app_name = app_name
        self.turn_delay_s = turn_delay_s
        self.gate = gate
        self.on_session_error = on_session_error
        self.death_tracker = death_tracker if death_tracker is not None else DeathTracker()
        self.on_status = on_status
        self.latest_chat: list[str] = []
        self.latest_status: Any = None
        self.latest_status_snapshot: dict[str, Any] = extract_status_snapshot(None)
        if (notes_fn is not None or bind_bounded_prompt) and self.agent.before_model_callback is None:
            self.agent.before_model_callback = self.make_prompt_callback(
                notes_fn=notes_fn,
                max_turns=max_turns,
                max_result_chars=max_result_chars,
                max_current_result_chars=max_current_result_chars,
            )
        self.runner = InMemoryRunner(agent=agent, app_name=app_name)
        self._session_id: str | None = None
        self._status_is_fresh = False

    def current_status(self) -> Any:
        """Return the latest observed raw status payload for this bot."""
        entry = self.status_cache.get(self.role.bot)
        if isinstance(entry, dict) and "status" in entry:
            return entry["status"]
        return self.latest_status

    def make_prompt_callback(
        self,
        notes_fn: Callable[[], Any] | None = None,
        *,
        max_turns: int = 8,
        max_result_chars: int = 160,
        max_current_result_chars: int = 2400,
    ) -> Callable[[CallbackContext, LlmRequest], Awaitable[LlmResponse | None]]:
        """Build a bounded before_model_callback that refreshes this loop's status before every model call."""
        build_prompt = make_bounded_prompt_callback(
            role=self.role,
            status_fn=self.current_status,
            notes_fn=notes_fn if notes_fn is not None else list,
            chat_fn=lambda: self.latest_chat,
            death_tracker=self.death_tracker,
            max_turns=max_turns,
            max_result_chars=max_result_chars,
            max_current_result_chars=max_current_result_chars,
        )

        async def _before_model(callback_context: CallbackContext, llm_request: LlmRequest) -> LlmResponse | None:
            if not self._status_is_fresh:
                await self._refresh_status()
            self._status_is_fresh = False  # run_turn's own fetch covers only the first call
            return build_prompt(callback_context, llm_request)

        return _before_model

    async def _refresh_status(self) -> Any:
        """Fetch this bot's status and update the loop, the shared cache and the ladder feed."""
        raw_status = await _maybe_await(self.view_status(response_format="json", rationale=ORCHESTRATOR_RATIONALE))
        status = _unwrap_tool_payload(raw_status)
        self.latest_status = status
        self.latest_status_snapshot = extract_status_snapshot(status)
        self.status_cache[self.role.bot] = {"status": status, "updated_at": time.monotonic()}
        if self.on_status is not None:
            self.on_status(self.role.bot, status)
        return status

    async def _ensure_session(self) -> str:
        if self._session_id is None:
            session = await self.runner.session_service.create_session(
                app_name=self.app_name,
                user_id=self.role.bot,
            )
            self._session_id = session.id
        return self._session_id

    async def run_turn(self, turn: int) -> bool:
        """Execute one observe -> filter -> prompt -> bounded model turn."""
        try:
            raw_events = await _maybe_await(
                self.read_recent_events(response_format="json", rationale=ORCHESTRATOR_RATIONALE)
            )
            events_payload = _unwrap_tool_payload(raw_events)
            if isinstance(events_payload, dict):
                events = events_payload.get("events", [])
            elif isinstance(events_payload, list):
                events = events_payload
            else:
                events = []
            chat_lines = filter_events(
                events,
                bot_name=self.role.bot,
                admin_sender=self.admin_sender,
                logger=self.logger,
            )
            self.latest_chat = chat_lines
            for ev in events:
                if isinstance(ev, dict):
                    self.death_tracker.record_from_event(ev)

            status = await self._refresh_status()
            self._status_is_fresh = True

            if self.agent.before_model_callback is not None:
                prompt = f"Turn {turn}. Choose your next step and state your intent in the tool's rationale."
            else:
                prompt = build_turn_prompt(turn, status, chat_lines)
            session_id = await self._ensure_session()
            msg = types.Content(role="user", parts=[types.Part(text=prompt)])
            return await run_bounded_turn(
                self.runner,
                user_id=self.role.bot,
                session_id=session_id,
                new_message=msg,
                run_config=RunConfig(max_llm_calls=self.max_llm_calls),
                logger=self.logger,
                agent=self.role.bot,
            )
        except Exception as exc:
            if self.on_session_error is not None and await _maybe_await(self.on_session_error(exc)):
                return False
            raise

    async def run(self, max_turns: int | None = None) -> int:
        """Run turns until stop_event is set or max_turns is reached; return completed turns."""
        turns = 0
        while not self.stop_event.is_set() and (max_turns is None or turns < max_turns):
            if self.gate is not None and not self.gate.is_set():
                gate_task = asyncio.create_task(self.gate.wait())
                stop_task = asyncio.create_task(self.stop_event.wait())
                _, pending = await asyncio.wait(
                    {gate_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if self.stop_event.is_set():
                    break
            turns += 1
            await self.run_turn(turns)
            if self.turn_delay_s > 0 and not self.stop_event.is_set():
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=self.turn_delay_s)
                except TimeoutError:
                    pass
        return turns
