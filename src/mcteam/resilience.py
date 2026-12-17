"""LLM concurrency semaphore, exponential backoff retry, and outage tracking (task 9.3)."""

from __future__ import annotations

import asyncio
import random
import re
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any, TypeVar

from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from pydantic import PrivateAttr

from mcteam.log import RunLogger

T = TypeVar("T")
_RETRYABLE_TOKENS = ("timeout", "timed out", "429", "rate limit")
_5XX_RE = re.compile(r"\b(?:http|status|error|code)\s*[:=]?\s*5\d{2}\b")


class LlmUnavailableError(RuntimeError):
    """Raised when LLM calls fail continuously past the configured unavailability window."""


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


_TINY_OUTPUT_TOKENS = 5
_PREVIEW_CHARS = 80


def _extract_response_preview(result: Any) -> dict[str, str]:
    """Describe what a near-empty response contained, so empty tool calls and stop tokens differ."""
    items = result if isinstance(result, (list, tuple)) else (result,)
    reasons: list[str] = []
    pieces: list[str] = []
    for item in items:
        reason = getattr(item, "finish_reason", None)
        if reason is not None:
            reasons.append(str(getattr(reason, "name", reason)))
        for part in getattr(getattr(item, "content", None), "parts", None) or []:
            call = getattr(part, "function_call", None)
            if call is not None:
                pieces.append(f"call:{call.name}")
            elif getattr(part, "text", None):
                pieces.append(repr(part.text))
        error = getattr(item, "error_code", None)
        if error:
            pieces.append(f"error:{error}")
    return {
        "finish_reason": ",".join(reasons) or "none",
        "response_preview": (" ".join(pieces) or "<empty>")[:_PREVIEW_CHARS],
    }


def _is_retryable_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return True
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if isinstance(status, int):
        return status in (408, 429) or 500 <= status < 600
    msg = str(exc).lower()
    return any(tok in msg for tok in _RETRYABLE_TOKENS) or bool(_5XX_RE.search(msg))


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
    ) -> None:
        self.semaphore = asyncio.Semaphore(max_concurrent)
        self.max_attempts = max_attempts
        self.base_delay_s = base_delay_s
        self.max_delay_s = max_delay_s
        self.unavailable_after_s = unavailable_after_s
        self.logger = logger
        self.sleep_fn = sleep_fn
        self.clock_fn = clock_fn
        self.unavailable_event = asyncio.Event()
        self._first_failure_at: float | None = None

    def _log_call(
        self,
        agent: str,
        attempt: int,
        ok: bool,
        duration_ms: float,
        *,
        queue_wait_ms: float = 0.0,
        inference_ms: float | None = None,
        error: str | None = None,
        tokens: dict[str, Any] | None = None,
    ) -> None:
        if self.logger is None:
            return
        fields: dict[str, Any] = {
            "agent": agent,
            "attempt": attempt,
            "retries": attempt - 1,
            "ok": ok,
            "duration_ms": round(duration_ms, 2),
            "queue_wait_ms": round(queue_wait_ms, 2),
            "inference_ms": round(duration_ms if inference_ms is None else inference_ms, 2),
        }
        if tokens:
            fields.update(tokens)
        if error is not None:
            fields["error"] = error
        self.logger.log("llm_call", **fields)

    async def call(self, fn: Callable[[], Awaitable[T]], *, agent: str = "") -> T:
        """Run an async LLM call under the shared semaphore with retry/backoff."""
        for attempt in range(1, self.max_attempts + 1):
            queued_at = self.clock_fn()
            acquired_at: float | None = None
            try:
                async with self.semaphore:
                    acquired_at = self.clock_fn()
                    result = await fn()
                    finished_at = self.clock_fn()
                self._first_failure_at = None
                tokens: dict[str, Any] = dict(_extract_token_counts(result))
                if tokens and tokens["output_tokens"] <= _TINY_OUTPUT_TOKENS:
                    tokens.update(_extract_response_preview(result))
                self._log_call(
                    agent,
                    attempt,
                    True,
                    (finished_at - queued_at) * 1000.0,
                    queue_wait_ms=(acquired_at - queued_at) * 1000.0,
                    inference_ms=(finished_at - acquired_at) * 1000.0,
                    tokens=tokens,
                )
                return result
            except Exception as exc:
                finished_at = self.clock_fn()
                eff_acquired = acquired_at if acquired_at is not None else finished_at
                self._log_call(
                    agent,
                    attempt,
                    False,
                    (finished_at - queued_at) * 1000.0,
                    queue_wait_ms=(eff_acquired - queued_at) * 1000.0,
                    inference_ms=(finished_at - eff_acquired) * 1000.0,
                    error=str(exc),
                )
                if not _is_retryable_error(exc):
                    raise
                now = finished_at
                if self._first_failure_at is None:
                    self._first_failure_at = now
                if (now - self._first_failure_at) >= self.unavailable_after_s:
                    self.unavailable_event.set()
                    raise LlmUnavailableError(
                        f"LLM unavailable after {now - self._first_failure_at:.1f}s: {exc}"
                    ) from exc
                if attempt < self.max_attempts:
                    delay = min(self.max_delay_s, self.base_delay_s * (2 ** (attempt - 1)))
                    delay *= 0.5 + random.random()
                    await self.sleep_fn(delay)
                    continue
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
