"""Tests for LLM concurrency semaphore, retry/backoff, and outage detection (task 9.3)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from google.adk.models import LlmRequest
from google.genai import types

from mcteam.fakes import FakeLlm
from mcteam.log import RunLogger
from mcteam.resilience import LlmLimiter, LlmUnavailableError


class _HttpStatusError(Exception):
    def __init__(self, status_code: int, message: str = "") -> None:
        super().__init__(message or f"HTTP {status_code}")
        self.status_code = status_code


def _read_records(tmp_path: Path, record_type: str) -> list[dict]:
    records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    return [r for r in records if r["type"] == record_type]


async def _invoke_text(llm) -> str:
    texts = []
    async for resp in llm.generate_content_async(LlmRequest(contents=[])):
        if resp.content and resp.content.parts:
            texts.extend(p.text or "" for p in resp.content.parts)
    return "".join(texts)


def test_llm_limiter_enforces_concurrency_semaphore():
    limiter = LlmLimiter(max_concurrent=4)
    active = 0
    peak = 0

    async def _worker() -> str:
        nonlocal active, peak

        async def _op() -> str:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return "ok"

        return await limiter.call(_op, agent="Gunther")

    async def _run() -> list[str]:
        return await asyncio.gather(*(_worker() for _ in range(10)))

    results = asyncio.run(_run())
    assert results == ["ok"] * 10
    assert peak <= 4


def test_llm_limiter_retries_408_and_any_5xx_and_fails_immediately_on_400():
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    class _MixedStatusLlm(FakeLlm):
        calls: int = 0

        async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
            self.calls += 1
            if self.calls == 1:
                raise _HttpStatusError(501, "not implemented")
            if self.calls == 2:
                raise _HttpStatusError(520, "unknown edge error")
            if self.calls == 3:
                raise _HttpStatusError(599, "network connect timeout")
            if self.calls == 4:
                raise _HttpStatusError(408, "request timed out")
            async for r in super().generate_content_async(llm_request, stream=stream):
                yield r

    limiter = LlmLimiter(sleep_fn=_fake_sleep)
    wrapped = limiter.wrap_llm(_MixedStatusLlm(responses=[FakeLlm.text_response("ok")]), agent="Gunther")

    assert asyncio.run(_invoke_text(wrapped)) == "ok"
    assert len(sleeps) == 4

    class _BadRequestLlm(FakeLlm):
        async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
            raise _HttpStatusError(400, "500 timeout")
            yield  # pragma: no cover

    sleeps.clear()
    bad_wrapped = limiter.wrap_llm(_BadRequestLlm(responses=[]), agent="Gunther")
    with pytest.raises(_HttpStatusError):
        asyncio.run(_invoke_text(bad_wrapped))
    assert sleeps == []


def test_llm_limiter_wrap_llm_retries_n_failures_then_succeeds(tmp_path: Path):
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    class _FlakyLlm(FakeLlm):
        calls: int = 0

        async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError("request timed out")
            if self.calls == 2:
                raise _HttpStatusError(429, "rate limited")
            if self.calls == 3:
                raise _HttpStatusError(503, "service unavailable")
            async for r in super().generate_content_async(llm_request, stream=stream):
                yield r

    logger = RunLogger(tmp_path / "run.jsonl")
    limiter = LlmLimiter(
        max_concurrent=4,
        max_attempts=5,
        base_delay_s=0.5,
        logger=logger,
        sleep_fn=_fake_sleep,
    )
    wrapped = limiter.wrap_llm(_FlakyLlm(responses=[FakeLlm.text_response("recovered")]), agent="WillSmith")

    result = asyncio.run(_invoke_text(wrapped))
    logger.close()

    assert result == "recovered"
    assert len(sleeps) == 3
    assert sleeps[0] <= 1.0 and sleeps[2] >= 1.0
    assert not limiter.unavailable_event.is_set()

    llm_calls = _read_records(tmp_path, "llm_call")
    assert len(llm_calls) == 4
    assert [r["ok"] for r in llm_calls] == [False, False, False, True]
    assert llm_calls[-1]["agent"] == "WillSmith"


def test_llm_limiter_never_succeeding_fake_llm_triggers_llm_unavailable_with_defaults(tmp_path: Path):
    sleeps: list[float] = []
    now = [0.0]

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    class _AlwaysFailLlm(FakeLlm):
        async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
            raise _HttpStatusError(502, "bad gateway")
            yield  # pragma: no cover

    logger = RunLogger(tmp_path / "run.jsonl")
    limiter = LlmLimiter(
        logger=logger,
        sleep_fn=_fake_sleep,
        clock_fn=lambda: now[0],
    )
    wrapped = limiter.wrap_llm(_AlwaysFailLlm(responses=[]), agent="Fireboy")

    async def _run_until_unavailable() -> int:
        calls = 0
        while not limiter.unavailable_event.is_set():
            calls += 1
            try:
                async for _ in wrapped.generate_content_async(LlmRequest(contents=[])):
                    pass
            except _HttpStatusError:
                assert not limiter.unavailable_event.is_set()
            except LlmUnavailableError:
                return calls
        return calls

    total_calls = asyncio.run(_run_until_unavailable())
    logger.close()

    assert total_calls > 1
    assert now[0] >= 300.0
    assert limiter.unavailable_event.is_set()

    llm_calls = _read_records(tmp_path, "llm_call")
    assert len(llm_calls) >= 5
    assert all(not r["ok"] for r in llm_calls)


def test_llm_limiter_logs_token_counts_from_usage_metadata(tmp_path: Path):
    logger = RunLogger(tmp_path / "run.jsonl")
    limiter = LlmLimiter(logger=logger)
    resp = FakeLlm.text_response("ok")
    resp.usage_metadata = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=120,
        candidates_token_count=35,
        total_token_count=155,
    )
    wrapped = limiter.wrap_llm(FakeLlm(responses=[resp]), agent="Gunther")

    async def _invoke() -> None:
        async for _ in wrapped.generate_content_async(LlmRequest(contents=[])):
            pass

    asyncio.run(_invoke())
    logger.close()

    llm_calls = _read_records(tmp_path, "llm_call")
    assert len(llm_calls) == 1
    assert llm_calls[0]["input_tokens"] == 120
    assert llm_calls[0]["output_tokens"] == 35
    assert llm_calls[0]["total_tokens"] == 155


def test_llm_limiter_splits_queue_wait_ms_and_inference_ms_under_contention(tmp_path: Path):
    now = [10.0]
    logger = RunLogger(tmp_path / "run.jsonl")
    limiter = LlmLimiter(max_concurrent=1, logger=logger, clock_fn=lambda: now[0])
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def _first_call() -> str:
        first_entered.set()
        await release_first.wait()
        now[0] += 0.15  # 150 ms inference
        return "first"

    async def _second_call() -> str:
        now[0] += 0.08  # 80 ms inference
        return "second"

    async def _run() -> list[str]:
        t1 = asyncio.create_task(limiter.call(_first_call, agent="Admin"))
        await first_entered.wait()
        t2 = asyncio.create_task(limiter.call(_second_call, agent="Gunther"))
        # Let t2 reach `async with self.semaphore:` and block at t=10.0.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        release_first.set()
        return list(await asyncio.gather(t1, t2))

    results = asyncio.run(_run())
    logger.close()

    assert results == ["first", "second"]
    by_agent = {r["agent"]: r for r in _read_records(tmp_path, "llm_call")}
    assert by_agent["Admin"]["queue_wait_ms"] == 0.0
    assert by_agent["Admin"]["inference_ms"] == 150.0
    assert by_agent["Admin"]["duration_ms"] == 150.0

    assert by_agent["Gunther"]["queue_wait_ms"] == 150.0
    assert by_agent["Gunther"]["inference_ms"] == 80.0
    assert by_agent["Gunther"]["duration_ms"] == 230.0


def test_llm_limiter_logs_queue_wait_and_inference_on_failure(tmp_path: Path):
    now = [0.0]
    logger = RunLogger(tmp_path / "run.jsonl")
    limiter = LlmLimiter(max_concurrent=1, max_attempts=1, logger=logger, clock_fn=lambda: now[0])

    async def _fail() -> str:
        now[0] += 0.04
        raise _HttpStatusError(400, "bad request")

    with pytest.raises(_HttpStatusError):
        asyncio.run(limiter.call(_fail, agent="Fireboy"))
    logger.close()

    (record,) = _read_records(tmp_path, "llm_call")
    assert record["ok"] is False
    assert record["queue_wait_ms"] == 0.0
    assert record["inference_ms"] == 40.0
    assert record["duration_ms"] == 40.0


def _log_one_response(tmp_path: Path, resp, output_tokens: int) -> dict:
    logger = RunLogger(tmp_path / "run.jsonl")
    limiter = LlmLimiter(logger=logger)
    resp.usage_metadata = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=21000,
        candidates_token_count=output_tokens,
        total_token_count=21000 + output_tokens,
    )
    wrapped = limiter.wrap_llm(FakeLlm(responses=[resp]), agent="Fireboy")

    async def _invoke() -> None:
        async for _ in wrapped.generate_content_async(LlmRequest(contents=[])):
            pass

    asyncio.run(_invoke())
    logger.close()
    (record,) = _read_records(tmp_path, "llm_call")
    return record


def test_llm_limiter_logs_response_preview_for_near_empty_output(tmp_path: Path):
    record = _log_one_response(tmp_path, FakeLlm.text_response("</s>"), output_tokens=2)

    assert record["finish_reason"] == "none"
    assert record["response_preview"] == "'</s>'"
    assert "queue_wait_ms" in record
    assert "inference_ms" in record


def test_llm_limiter_logs_finish_reason_and_empty_preview_for_cutoff_response(tmp_path: Path):
    resp = FakeLlm.malformed_call_response("collect_block", cut_off=True)
    record = _log_one_response(tmp_path, resp, output_tokens=5)

    assert record["finish_reason"] == "MAX_TOKENS"
    assert "error:" in record["response_preview"]


def test_llm_limiter_omits_response_preview_for_normal_output(tmp_path: Path):
    record = _log_one_response(tmp_path, FakeLlm.text_response("a normal reply"), output_tokens=35)

    assert "response_preview" not in record
    assert "finish_reason" not in record
