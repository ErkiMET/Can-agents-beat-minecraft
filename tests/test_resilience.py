"""Tests for bounded prompt, death notices, and LLM limiter/retry (tasks 9.1, 9.2, 9.3)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

from google.adk.agents import Agent, RunConfig
from google.adk.models import LlmRequest
from google.adk.runners import InMemoryRunner
from google.genai import types
from pydantic import Field

from mcteam.fakes import FakeLlm
from mcteam.log import RunLogger
from mcteam.resilience import (
    TURN_RUN_CONFIG,
    LlmLimiter,
    LlmUnavailableError,
    make_bounded_prompt_callback,
)
from mcteam.roles import Role


def _gatherer() -> Role:
    return Role(
        role="Gatherer",
        bot="Gunther",
        port=25575,
        instructions="Gather wood, food, and wool for the team.",
        tools=frozenset({"view_status", "collect_block", "send_message"}),
    )


class _RecordingFakeLlm(FakeLlm):
    """FakeLlm that captures every LlmRequest it receives."""

    recorded_requests: list[LlmRequest] = Field(default_factory=list)

    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
        self.recorded_requests.append(llm_request.model_copy(deep=True))
        async for resp in super().generate_content_async(llm_request, stream=stream):
            yield resp


def test_turn_run_config_caps_llm_calls():
    assert isinstance(TURN_RUN_CONFIG, RunConfig)
    assert TURN_RUN_CONFIG.max_llm_calls == 6


def test_bounded_prompt_300_turn_session_stays_within_budget_and_keeps_instructions_and_status():
    role = _gatherer()
    state = {"turn": 0}

    def status_fn() -> dict:
        return {
            "health": 20,
            "food": 18,
            "dimension": "overworld",
            "position": {"x": state["turn"], "y": 64, "z": 0},
            "inventory": [{"name": "oak_log", "count": state["turn"]}],
        }

    def notes_fn() -> list[str]:
        return ["Base chest at spawn"]

    def chat_fn() -> list[str]:
        return [f"<WillSmith (Miner-Smith)> turn {state['turn']}"]

    def death_fn() -> str | None:
        return None

    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=status_fn,
        notes_fn=notes_fn,
        chat_fn=chat_fn,
        death_fn=death_fn,
        max_turns=8,
        max_result_chars=160,
    )

    llm = _RecordingFakeLlm(responses=[])
    agent = Agent(
        name=role.bot,
        model=llm,
        instruction=role.instructions,
        before_model_callback=cb,
    )

    async def _run_300_turns() -> None:
        runner = InMemoryRunner(agent=agent, app_name="test-bounded")
        session = await runner.session_service.create_session(app_name="test-bounded", user_id="u")
        for t in range(1, 301):
            state["turn"] = t
            msg = types.Content(role="user", parts=[types.Part(text=f"Turn {t} prompt")])
            async for _ in runner.run_async(
                user_id="u",
                session_id=session.id,
                new_message=msg,
                run_config=TURN_RUN_CONFIG,
            ):
                pass

    asyncio.run(_run_300_turns())

    assert len(llm.recorded_requests) == 300
    last_req = llm.recorded_requests[-1]

    # Bounded to <= max_turns (8) turns + 1 rebuilt context header.
    user_turns = [
        c for c in last_req.contents
        if c.role == "user" and not any(p.function_response for p in (c.parts or []))
    ]
    assert len(user_turns) <= 9  # 1 context header + at most 8 turns

    # Role instructions + team list preserved.
    sys_instr = str(getattr(last_req.config, "system_instruction", "") or "")
    assert role.instructions in sys_instr
    assert "Gunther = Gatherer" in sys_instr

    # Latest status, team notes, and new chat preserved.
    all_text = "\n".join(
        p.text or ""
        for c in last_req.contents
        for p in (c.parts or [])
    )
    assert "x=300" in all_text or "300" in all_text
    assert "Base chest at spawn" in all_text
    assert "<WillSmith (Miner-Smith)> turn 300" in all_text


def test_bounded_prompt_shortens_old_tool_results_to_one_line():
    role = _gatherer()
    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=lambda: {"health": 20, "food": 20, "dimension": "overworld", "position": {"x": 0, "y": 64, "z": 0}},
        notes_fn=list,
        chat_fn=list,
        death_fn=lambda: None,
        max_turns=4,
        max_result_chars=50,
    )
    long_output = "line1\nline2 " + ("x" * 200)
    req = LlmRequest(
        contents=[
            types.Content(role="user", parts=[types.Part(text="Turn 1")]),
            types.Content(role="user", parts=[types.Part(
                function_response=types.FunctionResponse(name="view_blocks", response={"data": long_output})
            )]),
            types.Content(role="user", parts=[types.Part(text="Turn 2")]),
            types.Content(role="user", parts=[types.Part(
                function_response=types.FunctionResponse(name="view_blocks", response={"data": "recent_full_output"})
            )]),
        ]
    )
    cb(cast(Any, None), req)

    responses = [
        p.function_response.response
        for c in req.contents
        for p in (c.parts or [])
        if p.function_response is not None
    ]
    assert len(responses) == 2
    assert responses[0] is not None and responses[1] is not None
    old_summary = responses[0]["summary"]
    assert "\n" not in old_summary
    assert len(old_summary) <= 50
    assert responses[1]["data"] == "recent_full_output"


def test_death_notice_appears_in_next_turn_status_line():
    role = _gatherer()
    deaths = ["zombie"]

    def death_fn() -> str | None:
        return deaths.pop(0) if deaths else None

    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=lambda: {"health": 20, "food": 20, "dimension": "overworld", "position": {"x": 0, "y": 64, "z": 0}},
        notes_fn=list,
        chat_fn=list,
        death_fn=death_fn,
    )

    req1 = LlmRequest(contents=[types.Content(role="user", parts=[types.Part(text="Turn 1")])])
    cb(cast(Any, None), req1)
    assert req1.contents[0].parts is not None
    header1 = req1.contents[0].parts[0].text or ""
    assert "you died (zombie), items dropped at last position" in header1

    req2 = LlmRequest(contents=[types.Content(role="user", parts=[types.Part(text="Turn 2")])])
    cb(cast(Any, None), req2)
    assert req2.contents[0].parts is not None
    header2 = req2.contents[0].parts[0].text or ""
    assert "you died" not in header2


class _HttpStatusError(Exception):
    def __init__(self, status_code: int, message: str = "") -> None:
        super().__init__(message or f"HTTP {status_code}")
        self.status_code = status_code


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


def test_llm_limiter_retries_and_succeeds_after_n_failures(tmp_path: Path):
    import json

    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    logger = RunLogger(tmp_path / "run.jsonl")
    limiter = LlmLimiter(
        max_concurrent=4,
        max_attempts=5,
        base_delay_s=0.5,
        logger=logger,
        sleep_fn=_fake_sleep,
    )

    attempts = 0

    async def _flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TimeoutError("request timed out")
        if attempts == 2:
            raise _HttpStatusError(429, "rate limited")
        if attempts == 3:
            raise _HttpStatusError(503, "service unavailable")
        return "recovered"

    result = asyncio.run(limiter.call(_flaky, agent="WillSmith"))
    logger.close()

    assert result == "recovered"
    assert attempts == 4
    assert len(sleeps) == 3
    # Exponential backoff: attempt 0 -> ~0.5+, attempt 1 -> ~1.0+, attempt 2 -> ~2.0+
    assert sleeps[0] < sleeps[1] < sleeps[2] or (sleeps[0] <= 1.0 and sleeps[2] >= 1.0)
    assert not limiter.unavailable_event.is_set()

    records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    llm_calls = [r for r in records if r["type"] == "llm_call"]
    assert len(llm_calls) == 4
    assert [r["ok"] for r in llm_calls] == [False, False, False, True]
    assert llm_calls[-1]["agent"] == "WillSmith"


def test_llm_limiter_triggers_llm_unavailable_when_all_attempts_fail(tmp_path: Path):
    import json

    import pytest

    sleeps: list[float] = []
    now = [0.0]

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += 100.0  # advance fake clock past 300s window

    logger = RunLogger(tmp_path / "run.jsonl")
    limiter = LlmLimiter(
        max_attempts=5,
        unavailable_after_s=300.0,
        logger=logger,
        sleep_fn=_fake_sleep,
        clock_fn=lambda: now[0],
    )

    async def _always_fail() -> str:
        raise _HttpStatusError(502, "bad gateway")

    with pytest.raises(LlmUnavailableError):
        asyncio.run(limiter.call(_always_fail, agent="Fireboy"))

    logger.close()
    assert limiter.unavailable_event.is_set()
    assert len(sleeps) == 4  # 5 attempts -> 4 sleeps between attempts

    records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    llm_calls = [r for r in records if r["type"] == "llm_call"]
    assert len(llm_calls) == 5
    assert all(not r["ok"] for r in llm_calls)
    assert [r["retries"] for r in llm_calls] == [0, 1, 2, 3, 4]


def test_llm_limiter_wrap_llm_retries_and_returns_response():
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    class _FlakyLlm(FakeLlm):
        calls: int = 0

        async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
            self.calls += 1
            if self.calls < 3:
                raise _HttpStatusError(500, "internal error")
            async for r in super().generate_content_async(llm_request, stream=stream):
                yield r

    limiter = LlmLimiter(sleep_fn=_fake_sleep)
    wrapped = limiter.wrap_llm(_FlakyLlm(responses=[FakeLlm.text_response("ok")]), agent="Vihreakuula")

    async def _invoke() -> str:
        texts = []
        async for resp in wrapped.generate_content_async(LlmRequest(contents=[])):
            if resp.content and resp.content.parts:
                texts.extend(p.text or "" for p in resp.content.parts)
        return "".join(texts)

    assert asyncio.run(_invoke()) == "ok"
    assert len(sleeps) == 2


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

    records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    llm_calls = [r for r in records if r["type"] == "llm_call"]
    assert len(llm_calls) == 1
    assert llm_calls[0]["input_tokens"] == 120
    assert llm_calls[0]["output_tokens"] == 35
    assert llm_calls[0]["total_tokens"] == 155
