"""Bounded player prompt, death notices, and LLM concurrency/retry limiter (tasks 9.1, 9.2, 9.3)."""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import AsyncGenerator, Awaitable
from typing import Any, Callable, TypeVar

from google.adk.agents import RunConfig
from google.adk.agents.callback_context import CallbackContext
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.genai import types
from pydantic import PrivateAttr

from mcteam.log import RunLogger
from mcteam.roles import Role, team_list

T = TypeVar("T")
TURN_RUN_CONFIG = RunConfig(max_llm_calls=6)
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_RETRYABLE_TOKENS = ("timeout", "timed out", "429", "rate limit", "500", "502", "503", "504")


class LlmUnavailableError(RuntimeError):
    """Raised when LLM calls fail continuously past the configured unavailability window."""


def _format_status(status: Any, death_cause: Any = None) -> str:
    """Format a compact one-line status, appending death notice when present."""
    if isinstance(status, dict):
        pos = status.get("position") or status.get("pos")
        if isinstance(pos, dict):
            pos_str = f"({pos.get('x', '?')},{pos.get('y', '?')},{pos.get('z', '?')})"
        else:
            pos_str = str(pos) if pos is not None else "?"
        inv = status.get("inventory")
        if isinstance(inv, list):
            inv_str = ", ".join(
                f"{item.get('name', '?')}x{item.get('count', 1)}"
                if isinstance(item, dict)
                else str(item)
                for item in inv[:8]
            )
        else:
            inv_str = str(inv) if inv is not None else ""
        parts = [
            f"health={status.get('health', '?')}",
            f"food={status.get('food', '?')}",
            f"dim={status.get('dimension', '?')}",
            f"pos={pos_str}",
        ]
        if inv_str:
            parts.append(f"inv=[{inv_str}]")
        line = " ".join(parts)
    elif status is None:
        line = "(unavailable)"
    else:
        line = " ".join(str(status).split())

    cause = _extract_death_cause(death_cause)
    if cause:
        line = f"{line} | you died ({cause}), items dropped at last position"
    return f"Status: {line}"


def _extract_death_cause(death: Any) -> str:
    if not death:
        return ""
    if isinstance(death, dict):
        return str(death.get("cause") or death.get("reason") or death.get("text") or "").strip()
    return str(death).strip()


def _format_lines(label: str, items: Any) -> str:
    if not items:
        return f"{label}: (none)"
    if isinstance(items, str):
        return f"{label}: {items}"
    lines = [str(x) for x in items if str(x).strip()]
    if not lines:
        return f"{label}: (none)"
    return f"{label}:\n" + "\n".join(lines)


def _is_turn_boundary(content: types.Content) -> bool:
    if content.role != "user":
        return False
    parts = content.parts or []
    return not parts or not all(p.function_response is not None for p in parts)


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
    death_fn: Callable[[], Any],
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

        header = "\n".join([
            _format_status(status_fn(), death_fn()),
            _format_lines("Team notes", notes_fn()),
            _format_lines("New chat", chat_fn()),
        ])

        turns: list[list[types.Content]] = []
        for content in llm_request.contents or []:
            if _is_turn_boundary(content) or not turns:
                turns.append([content])
            else:
                turns[-1].append(content)

        kept_turns = turns[-max_turns:] if max_turns > 0 else []
        trimmed_contents: list[types.Content] = [
            types.Content(role="user", parts=[types.Part(text=header)])
        ]
        for idx, turn in enumerate(kept_turns):
            is_older = idx < len(kept_turns) - 1
            for item in (_shorten_turn_results(turn, max_result_chars) if is_older else turn):
                trimmed_contents.append(item)

        llm_request.contents = trimmed_contents
        return None

    return _before_model


def _extract_token_counts(result: Any) -> dict[str, int]:
    """Sum usage_metadata token counts from an LlmResponse or sequence of responses."""
    items = result if isinstance(result, (list, tuple)) else (result,)
    in_tok = out_tok = tot_tok = 0
    found = False
    for item in items:
        usage = getattr(item, "usage_metadata", None)
        if usage is None:
            continue
        found = True
        in_tok += getattr(usage, "prompt_token_count", 0) or 0
        out_tok += getattr(usage, "candidates_token_count", 0) or 0
        tot_tok += getattr(usage, "total_token_count", 0) or 0
    if not found:
        return {}
    return {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": tot_tok or (in_tok + out_tok),
    }


def _is_retryable_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return True
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if isinstance(status, int) and status in _RETRYABLE_STATUS_CODES:
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in _RETRYABLE_TOKENS)


class LlmLimiter:
    """Shared concurrency semaphore, exponential backoff retry, and unavailability tracker."""

    def __init__(
        self,
        max_concurrent: int = 4,
        max_attempts: int = 5,
        base_delay_s: float = 0.5,
        max_delay_s: float = 30.0,
        unavailable_after_s: float = 300.0,
        logger: RunLogger | None = None,
        sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self.semaphore = asyncio.Semaphore(max_concurrent)
        self.max_attempts = max_attempts
        self.base_delay_s = base_delay_s
        self.max_delay_s = max_delay_s
        self.unavailable_after_s = unavailable_after_s
        self.logger = logger
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self.rng = rng or random.Random()
        self.unavailable_event = asyncio.Event()
        self._first_failure_at: float | None = None

    def _log_call(
        self,
        agent: str,
        attempt: int,
        ok: bool,
        duration_ms: float,
        error: str | None = None,
        tokens: dict[str, int] | None = None,
    ) -> None:
        if self.logger is None:
            return
        fields: dict[str, Any] = {
            "agent": agent,
            "attempt": attempt,
            "retries": attempt - 1,
            "ok": ok,
            "duration_ms": round(duration_ms, 2),
        }
        if tokens:
            fields.update(tokens)
        if error is not None:
            fields["error"] = error
        self.logger.log("llm_call", **fields)

    async def call(self, fn: Callable[[], Awaitable[T]], *, agent: str = "") -> T:
        """Run an async LLM call under the shared semaphore with retry/backoff."""
        for attempt in range(1, self.max_attempts + 1):
            start = self.clock_fn()
            try:
                async with self.semaphore:
                    result = await fn()
                self._first_failure_at = None
                self._log_call(
                    agent,
                    attempt,
                    True,
                    (self.clock_fn() - start) * 1000.0,
                    tokens=_extract_token_counts(result),
                )
                return result
            except Exception as exc:
                self._log_call(agent, attempt, False, (self.clock_fn() - start) * 1000.0, error=str(exc))
                if not _is_retryable_error(exc):
                    raise
                now = self.clock_fn()
                if self._first_failure_at is None:
                    self._first_failure_at = now
                if attempt < self.max_attempts:
                    delay = min(self.max_delay_s, self.base_delay_s * (2 ** (attempt - 1)))
                    delay *= 0.5 + self.rng.random()
                    await self.sleep_fn(delay)
                    continue
                if (now - self._first_failure_at) >= self.unavailable_after_s:
                    self.unavailable_event.set()
                    raise LlmUnavailableError(
                        f"LLM unavailable after {self.max_attempts} attempts: {exc}"
                    ) from exc
                raise
        raise RuntimeError("unreachable")  # pragma: no cover

    def wrap_llm(self, llm: BaseLlm, agent: str = "") -> BaseLlm:
        """Wrap an ADK BaseLlm so every generate_content_async call uses this limiter."""
        return _LimitedLlm(model=llm.model, inner=llm, limiter=self, agent=agent)


class _LimitedLlm(BaseLlm):
    """BaseLlm proxy delegating generate_content_async through LlmLimiter."""

    model: str
    _inner: BaseLlm = PrivateAttr()
    _limiter: LlmLimiter = PrivateAttr()
    _agent: str = PrivateAttr()

    def __init__(self, model: str, inner: BaseLlm, limiter: LlmLimiter, agent: str = "") -> None:
        super().__init__(model=model)
        self._inner = inner
        self._limiter = limiter
        self._agent = agent

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        async def _collect() -> list[LlmResponse]:
            return [resp async for resp in self._inner.generate_content_async(llm_request, stream=stream)]

        responses = await self._limiter.call(_collect, agent=self._agent)
        for resp in responses:
            yield resp
