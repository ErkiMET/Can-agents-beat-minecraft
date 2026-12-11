"""Live player agent creation, event filtering, async action wrapper, and turn loop (tasks 3.2, 3.5, 3.7, 3.8)."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
from typing import Any, Callable

from google.adk.agents import LlmAgent, RunConfig
from google.adk.runners import InMemoryRunner
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
from google.genai import types
from mcp.client import streamable_http

from mcteam.guards import INFO_TOOLS, PlayerGuards
from mcteam.log import RunLogger
from mcteam.roles import BOTS, Role

BOT_TO_ROLE: dict[str, str] = {bot: role for role, bot in BOTS.items()}
DEFAULT_WAIT_TIMEOUT_MS = 5000
MCP_HTTP_TIMEOUT_S = 180
ORCHESTRATOR_RATIONALE = "orchestrator: per-turn observation"


def _unwrap_tool_payload(response: Any) -> Any:
    """Extract structured JSON data from an MCP CallToolResult dict or return plain dicts as-is."""
    if not isinstance(response, dict):
        return response
    sc = response.get("structuredContent")
    if isinstance(sc, dict):
        inner = sc.get("response")
        if isinstance(inner, dict) and "data" in inner:
            return inner["data"]
        return sc
    return response


class AsyncActionWrapper:
    """Injects submission_id + bounded wait_timeout_ms and formats RESULT_NOT_RETRIEVED errors."""

    def __init__(
        self,
        default_wait_timeout_ms: int = DEFAULT_WAIT_TIMEOUT_MS,
        max_wait_timeout_ms: int = DEFAULT_WAIT_TIMEOUT_MS,
    ) -> None:
        self.default_wait_timeout_ms = default_wait_timeout_ms
        self.max_wait_timeout_ms = max_wait_timeout_ms
        self.pending_submission_id: str | None = None

    def before_tool_callback(self, tool: Any, args: Any, tool_context: Any) -> dict[str, Any] | None:
        tool_name = getattr(tool, "name", None) or str(tool)
        if tool_name not in INFO_TOOLS and isinstance(args, dict):
            if not args.get("submission_id"):
                args["submission_id"] = uuid.uuid4().hex[:12]
            raw_wait = args.get("wait_timeout_ms")
            if raw_wait is None:
                args["wait_timeout_ms"] = self.default_wait_timeout_ms
            else:
                args["wait_timeout_ms"] = min(max(1, int(raw_wait)), self.max_wait_timeout_ms)
        return None

    def after_tool_callback(
        self,
        tool: Any,
        args: Any,
        tool_context: Any,
        tool_response: Any,
    ) -> dict[str, Any] | None:
        tool_name = getattr(tool, "name", None) or str(tool)
        payload = _unwrap_tool_payload(tool_response)
        raw_text = json.dumps(tool_response, default=str) if isinstance(tool_response, dict) else str(tool_response)

        if "RESULT_NOT_RETRIEVED" in raw_text:
            sub_id = (
                (payload.get("submission_id") if isinstance(payload, dict) else None)
                or self.pending_submission_id
                or "unknown"
            )
            return {
                "ok": False,
                "error": (
                    f"RESULT_NOT_RETRIEVED: previous action {sub_id} is still pending; "
                    f"call wait_for_action(submission_id={sub_id!r}) before starting another foreground action."
                ),
                "submission_id": sub_id,
            }

        status = payload.get("status") if isinstance(payload, dict) else None
        resp_sub_id = payload.get("submission_id") if isinstance(payload, dict) else None
        if status == "pending":
            self.pending_submission_id = resp_sub_id or (args.get("submission_id") if isinstance(args, dict) else None)
        elif status == "settled" or (tool_name == "wait_for_action" and (not isinstance(payload, dict) or payload.get("ok", True))):
            self.pending_submission_id = None
        return None


def filter_events(
    events: list[dict[str, Any]],
    bot_name: str,
    admin_sender: str = "Server",
    logger: RunLogger | None = None,
) -> list[str]:
    """Filter raw chat/whisper events to trusted team/admin senders and label each kept line."""
    kept: list[str] = []
    for ev in events:
        channel = ev.get("channel")
        if channel not in ("chat", "whisper"):
            continue
        username = str(ev.get("username", ""))
        text = str(ev.get("text", ""))
        direction = ev.get("direction", "incoming")

        is_outgoing = direction == "outgoing" or username == bot_name
        if not is_outgoing and channel == "chat" and username in BOT_TO_ROLE:
            kept.append(f"<{username} ({BOT_TO_ROLE[username]})> {text}")
            continue
        if not is_outgoing and channel == "whisper" and username == admin_sender:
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
    # Host tools/list exceeds MCP SDK's 1 MB default SSE event limit (task 1.5).
    streamable_http.streamable_http_client.__wrapped__.__kwdefaults__["max_sse_event_size"] = None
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
) -> LlmAgent:
    """Create an ADK LlmAgent for a player role with guards and async action wrapper."""
    wrapper = async_wrapper or AsyncActionWrapper()
    return LlmAgent(
        name=role.bot,
        model=model,
        instruction=role.instructions,
        tools=tools,
        before_model_callback=before_model_callback,
        before_tool_callback=[guards.before_tool_callback, wrapper.before_tool_callback],
        after_model_callback=guards.after_model_callback,
        after_tool_callback=wrapper.after_tool_callback,
        on_tool_error_callback=guards.on_tool_error_callback,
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
        admin_sender: str = "Server",
        max_llm_calls: int = 6,
        app_name: str = "mcteam",
        turn_delay_s: float = 0.0,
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
        self.runner = InMemoryRunner(agent=agent, app_name=app_name)
        self._session_id: str | None = None

    async def _ensure_session(self) -> str:
        if self._session_id is None:
            session = await self.runner.session_service.create_session(
                app_name=self.app_name,
                user_id=self.role.bot,
            )
            self._session_id = session.id
        return self._session_id

    async def run_turn(self, turn: int) -> str:
        """Execute one observe -> filter -> prompt -> model turn."""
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

        raw_status = await _maybe_await(
            self.view_status(response_format="json", rationale=ORCHESTRATOR_RATIONALE)
        )
        status = _unwrap_tool_payload(raw_status)
        self.status_cache[self.role.bot] = {"status": status, "updated_at": time.monotonic()}

        prompt = build_turn_prompt(turn, status, chat_lines)
        session_id = await self._ensure_session()
        msg = types.Content(role="user", parts=[types.Part(text=prompt)])
        reply_parts: list[str] = []
        async for event in self.runner.run_async(
            user_id=self.role.bot,
            session_id=session_id,
            new_message=msg,
            run_config=RunConfig(max_llm_calls=self.max_llm_calls),
        ):
            if event.is_final_response() and event.content and event.content.parts:
                reply_parts.extend(p.text or "" for p in event.content.parts)
        return "".join(reply_parts).strip()

    async def run(self, max_turns: int | None = None) -> int:
        """Run turns until stop_event is set or max_turns is reached; return completed turns."""
        turns = 0
        while not self.stop_event.is_set() and (max_turns is None or turns < max_turns):
            turns += 1
            await self.run_turn(turns)
            if self.turn_delay_s > 0 and not self.stop_event.is_set():
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=self.turn_delay_s)
                except TimeoutError:
                    pass
        return turns
