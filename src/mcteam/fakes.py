"""Offline fakes: FakeLlm (BaseLlm subclass) and fake mine-ai-mcp toolset (design decision 16)."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from types import FunctionType
from typing import Any

from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.models._malformed_function_calls import report_malformed_function_calls
from google.genai import types
from pydantic import Field, PrivateAttr

from mcteam.guards import INFO_TOOLS
from mcteam.roles import Role

NON_FOREGROUND_TOOLS = INFO_TOOLS | frozenset({"cancel_foreground_action"})


class FakeLlm(BaseLlm):
    """ADK BaseLlm subclass replaying scripted LlmResponses offline."""

    model: str = "fake-llm"
    responses: list[LlmResponse] = Field(default_factory=list)
    _index: int = PrivateAttr(default=0)

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        if self._index < len(self.responses):
            resp = self.responses[self._index]
            self._index += 1
        else:
            resp = self.text_response("done")
        yield resp

    @staticmethod
    def text_response(text: str) -> LlmResponse:
        return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))

    @staticmethod
    def tool_call_response(name: str, args: dict[str, Any]) -> LlmResponse:
        return LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part(function_call=types.FunctionCall(name=name, args=args))],
            )
        )

    @staticmethod
    def malformed_call_response(name: str, cut_off: bool = False) -> LlmResponse:
        """What LiteLlm returns when a call's arguments are not a JSON object: the call dropped, the error flagged.

        cut_off=True is the same failure when the model hit its output limit mid-call (finish reason MAX_TOKENS).
        """
        reason = types.FinishReason.MAX_TOKENS if cut_off else None
        empty = LlmResponse(content=types.Content(role="model", parts=[]), finish_reason=reason)
        return report_malformed_function_calls(empty, [name])

    @staticmethod
    def parallel_tool_call_response(calls: list[tuple[str, dict[str, Any]]]) -> LlmResponse:
        parts = [types.Part(function_call=types.FunctionCall(name=n, args=a)) for n, a in calls]
        return LlmResponse(content=types.Content(role="model", parts=parts))


def make_scripted_responses() -> list[LlmResponse]:
    """Return scripted responses covering all FakeLlm cases from design decision 16."""
    return [
        FakeLlm.tool_call_response("view_status", {"rationale": "Check bot health and position"}),
        FakeLlm.tool_call_response("collect_block", {"rationale": ""}),
        FakeLlm.tool_call_response("collect_block", {"rationale": "x" * 201}),
        FakeLlm.parallel_tool_call_response([
            ("navigate", {"rationale": "Walk to oak tree"}),
            ("collect_block", {"rationale": "Chop oak log"}),
        ]),
        FakeLlm.malformed_call_response("collect_block"),
        FakeLlm.tool_call_response("unknown_tool", {"rationale": "Try nonexistent tool"}),
        FakeLlm.text_response("Turn complete."),
    ]


def make_fake_toolset(role: Role, state: dict[str, Any] | None = None) -> list[FunctionType]:
    """Return Python function tools matching the real mine-ai-mcp tool names in role.tools."""
    shared = state if state is not None else {}
    shared.setdefault("position", {"x": 0, "y": 64, "z": 0})
    shared.setdefault("health", 20)
    shared.setdefault("food", 20)
    shared.setdefault("chat", [])
    shared.setdefault("events", [])
    shared.setdefault("pending_tools", set())
    shared.setdefault("unretrieved", None)
    shared.setdefault("seq", 0)

    def _make_tool(tool_name: str) -> FunctionType:
        def _fn(
            rationale: str = "",
            message: str = "",
            block: str = "",
            item: str = "",
            x: int | None = None,
            y: int | None = None,
            z: int | None = None,
            wait_timeout_ms: int = 5000,
            submission_id: str = "",
            action_id: str = "",
            timeout_ms: int = 30_000,
            reason: str = "",
            response_format: str = "json",
        ) -> dict[str, Any]:
            if tool_name == "view_status":
                return {
                    "action": "view_status",
                    "durationMs": 1,
                    "result": {
                        "situation": {
                            "vitals": {"health": shared["health"], "food": shared["food"]},
                            "position": dict(shared["position"]),
                            "dimension": "overworld",
                        },
                    },
                }
            if tool_name == "wait_for_action":
                act_id = shared.pop("unretrieved", None) or action_id or "none"
                return {"state": "settled", "wakeReason": "settled", "actionId": act_id}
            if tool_name == "cancel_foreground_action":
                act_id = action_id or shared.get("unretrieved") or "none"
                return {"state": "cancellation_requested", "actionId": act_id}

            if tool_name not in NON_FOREGROUND_TOOLS and shared.get("unretrieved") is not None:
                return {
                    "state": "refused",
                    "code": "RESULT_NOT_RETRIEVED",
                    "error": "No new action started. Call wait_for_action with unretrievedActionId.",
                    "unretrievedActionId": shared["unretrieved"],
                }

            if tool_name == "send_message":
                shared["chat"].append({"player": role.bot, "text": message})
                return {"state": "settled", "wakeReason": "settled", "actionId": "act-msg", "output": {"sent": message}}

            if tool_name in shared.get("pending_tools", ()):
                shared["seq"] += 1
                act_id = f"act-{shared['seq']}"
                shared["unretrieved"] = act_id
                return {"state": "pending", "wakeReason": "timeout", "actionId": act_id}

            return {"state": "settled", "wakeReason": "settled", "actionId": f"act-{tool_name}"}

        _fn.__name__ = tool_name
        _fn.__doc__ = f"Fake mine-ai-mcp tool `{tool_name}` for offline testing."
        return _fn

    return [_make_tool(name) for name in sorted(role.tools)]


def make_fake_read_recent_events(state: dict[str, Any]) -> Callable[..., dict[str, Any]]:
    """Return a fake orchestrator-only `read_recent_events` callable with an advancing cursor."""
    state.setdefault("events", [])
    state.setdefault("events_cursor", 0)

    def read_recent_events(*, response_format: str = "json", rationale: str = "") -> dict[str, Any]:
        events = state["events"]
        cursor = int(state["events_cursor"])
        unread = list(events[cursor:])
        state["events_cursor"] = len(events)
        return {
            "action": "read_recent_events",
            "durationMs": 1,
            "result": {
                "events": unread,
                "readThroughEventId": state["events_cursor"],
                "remainingEventCount": 0,
            },
        }

    return read_recent_events
