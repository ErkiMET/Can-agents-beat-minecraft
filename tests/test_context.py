"""Tests for bounded player prompt, turn call cap, and death notices (tasks 9.1, 9.2)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from google.adk.agents import Agent, RunConfig
from google.adk.models import LlmRequest, LlmResponse
from google.adk.runners import InMemoryRunner
from google.genai import types
from pydantic import Field

from mcteam.context import (
    TURN_RUN_CONFIG,
    DeathTracker,
    make_bounded_prompt_callback,
    run_bounded_turn,
)
from mcteam.fakes import FakeLlm
from mcteam.log import RunLogger
from mcteam.notes import TeamNotes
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
    notes = TeamNotes()
    notes.save("Gunther", "Base chest at spawn")

    def view_status(rationale: str = "") -> dict[str, Any]:
        return {"ok": True, "detail": "line1\nline2 " + ("x" * 240)}

    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=lambda: {
            "health": 20,
            "food": 18,
            "dimension": "overworld",
            "position": {"x": state["turn"], "y": 64, "z": 0},
            "inventory": [{"name": "oak_log", "count": state["turn"]}],
        },
        notes_fn=notes.read,
        chat_fn=lambda: [f"<WillSmith (Miner-Smith)> turn {state['turn']}"],
        max_turns=8,
        max_result_chars=160,
    )

    responses: list[LlmResponse] = []
    for _ in range(300):
        responses.append(FakeLlm.tool_call_response("view_status", {"rationale": "Check status"}))
        responses.append(FakeLlm.text_response("ok"))

    llm = _RecordingFakeLlm(responses=responses)
    agent = Agent(
        name=role.bot,
        model=llm,
        instruction=role.instructions,
        tools=[view_status],
        before_model_callback=cb,
    )

    async def _run_300_turns() -> None:
        runner = InMemoryRunner(agent=agent, app_name="test-bounded")
        session = await runner.session_service.create_session(app_name="test-bounded", user_id="u")
        for t in range(1, 301):
            state["turn"] = t
            msg = types.Content(role="user", parts=[types.Part(text=f"Turn {t} prompt")])
            ok = await run_bounded_turn(
                runner,
                user_id="u",
                session_id=session.id,
                new_message=msg,
            )
            assert ok

    asyncio.run(_run_300_turns())

    assert len(llm.recorded_requests) == 600
    last_req = llm.recorded_requests[-1]

    user_turns = [
        c for c in last_req.contents
        if c.role == "user" and not any(p.function_response for p in (c.parts or []))
    ]
    assert len(user_turns) <= 9  # 1 context header + at most 8 turns

    sys_instr = str(getattr(last_req.config, "system_instruction", "") or "")
    assert role.instructions in sys_instr
    assert "Gunther = Gatherer" in sys_instr

    all_text = "\n".join(p.text or "" for c in last_req.contents for p in (c.parts or []))
    assert "pos=(300,64,0)" in all_text
    assert "Gunther: Base chest at spawn" in all_text
    assert "{'player':" not in all_text
    assert "<WillSmith (Miner-Smith)> turn 300" in all_text

    # Earlier turns' tool results are shortened to one line within max_result_chars.
    all_responses = [
        p.function_response.response
        for c in last_req.contents
        for p in (c.parts or [])
        if p.function_response is not None and p.function_response.response is not None
    ]
    assert len(all_responses) == 8
    for old_resp in all_responses[:-1]:
        assert "summary" in old_resp
        assert "\n" not in old_resp["summary"]
        assert len(old_resp["summary"]) <= 160
    assert "detail" in all_responses[-1]


def test_bounded_prompt_shortens_old_tool_results_to_one_line():
    role = _gatherer()
    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=lambda: {"health": 20, "food": 20, "dimension": "overworld", "position": {"x": 0, "y": 64, "z": 0}},
        notes_fn=list,
        chat_fn=list,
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
    cb(cast(Any, SimpleNamespace(invocation_id="inv-1")), req)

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


def test_run_bounded_turn_stops_at_max_llm_calls_logs_recovery_and_continues(tmp_path: Path):
    role = _gatherer()
    logger = RunLogger(tmp_path / "run.jsonl")

    def view_status(rationale: str = "") -> dict[str, Any]:
        return {"ok": True}

    # Emit 3 tool calls in a row (the 4th step hits max_llm_calls=3 before calling the LLM),
    # then a normal text response on the next turn.
    responses = [FakeLlm.tool_call_response("view_status", {"rationale": "Loop"}) for _ in range(3)]
    responses.append(FakeLlm.text_response("Recovered next turn"))
    llm = _RecordingFakeLlm(responses=responses)
    agent = Agent(name=role.bot, model=llm, instruction=role.instructions, tools=[view_status])

    async def _run() -> tuple[bool, bool]:
        runner = InMemoryRunner(agent=agent, app_name="test-cap")
        session = await runner.session_service.create_session(app_name="test-cap", user_id="u")
        first = await run_bounded_turn(
            runner,
            user_id="u",
            session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text="Looping turn")]),
            run_config=RunConfig(max_llm_calls=3),
            logger=logger,
            agent=role.bot,
        )
        second = await run_bounded_turn(
            runner,
            user_id="u",
            session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text="Next turn")]),
            run_config=RunConfig(max_llm_calls=3),
            logger=logger,
            agent=role.bot,
        )
        return first, second

    first_ok, second_ok = asyncio.run(_run())
    logger.close()

    assert first_ok is False
    assert second_ok is True
    assert len(llm.recorded_requests) == 4  # 3 capped calls in turn 1 + 1 call in turn 2

    records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    recoveries = [r for r in records if r["type"] == "recovery"]
    assert len(recoveries) == 1
    assert recoveries[0]["agent"] == "Gunther"
    assert recoveries[0]["event"] == "max_llm_calls"
    assert recoveries[0]["max_llm_calls"] == 3


def test_bounded_prompt_formats_real_view_status_situation_shape():
    role = _gatherer()
    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=lambda: {
            "situation": {
                "dimension": "overworld",
                "vitals": {"health": 18, "food": 16},
                "position": {"x": 12, "y": 64, "z": -4},
                "inventory": {
                    "usedSlots": 1,
                    "freeSlots": 35,
                    "stacks": [{"name": "iron_pickaxe", "count": 1}],
                },
            }
        },
        notes_fn=list,
        chat_fn=list,
    )
    req = LlmRequest(contents=[types.Content(role="user", parts=[types.Part(text="Turn 1")])])
    cb(cast(Any, SimpleNamespace(invocation_id="inv-real")), req)
    assert req.contents[0].parts is not None
    header = req.contents[0].parts[0].text or ""
    assert "health=18 food=16 dim=overworld pos=(12,64,-4) inv=[iron_pickaxex1]" in header


def test_death_tracker_sources_dedup_empty_cause_and_per_turn_persistence():
    now = [100.0]
    tracker = DeathTracker(dedup_window_s=10.0, clock_fn=lambda: now[0])

    # Real mine-ai-mcp player_death event records death; log watcher duplicate within window is ignored.
    assert tracker.record_from_event({
        "type": "player_death",
        "observedAt": "2026-12-12T10:00:00Z",
        "summary": "Gunther died at 0, 64, 0 in overworld: slain by Zombie.",
        "payload": {"dimension": "overworld", "position": {"x": 0, "y": 64, "z": 0}, "cause": "slain by Zombie"},
    }) is True
    assert tracker.record_from_log("slain by Zombie") is False
    assert tracker.record_from_event({"type": "player_message", "payload": {"message": "not a death"}}) is False

    role = _gatherer()

    def view_status(rationale: str = "") -> dict[str, Any]:
        return {"ok": True}

    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=lambda: {"health": 20, "food": 20, "dimension": "overworld", "position": {"x": 0, "y": 64, "z": 0}},
        notes_fn=list,
        chat_fn=list,
        death_tracker=tracker,
    )

    # Turn 1 makes 2 LLM calls (tool call + final response): both must see the death notice.
    # Turn 2 must NOT see the death notice.
    llm = _RecordingFakeLlm(
        responses=[
            FakeLlm.tool_call_response("view_status", {"rationale": "Check after respawn"}),
            FakeLlm.text_response("Respawned"),
            FakeLlm.text_response("Continuing"),
        ]
    )
    agent = Agent(
        name=role.bot,
        model=llm,
        instruction=role.instructions,
        tools=[view_status],
        before_model_callback=cb,
    )

    async def _run() -> None:
        runner = InMemoryRunner(agent=agent, app_name="test-death")
        session = await runner.session_service.create_session(app_name="test-death", user_id="u")
        for turn_text in ("Turn 1", "Turn 2"):
            await run_bounded_turn(
                runner,
                user_id="u",
                session_id=session.id,
                new_message=types.Content(role="user", parts=[types.Part(text=turn_text)]),
            )

    asyncio.run(_run())

    assert len(llm.recorded_requests) == 3
    for idx in (0, 1):
        parts = llm.recorded_requests[idx].contents[0].parts
        assert parts is not None
        header = parts[0].text or ""
        assert "you died (slain by Zombie), items dropped at last position" in header
    parts_turn2 = llm.recorded_requests[2].contents[0].parts
    assert parts_turn2 is not None
    header_turn2 = parts_turn2[0].text or ""
    assert "you died" not in header_turn2

    # After dedup window expires, player_death with cause=None is upgraded by log watcher cause.
    now[0] += 15.0
    assert tracker.record_from_event({
        "type": "player_death",
        "observedAt": "2026-12-12T10:00:15Z",
        "summary": "Gunther died.",
        "payload": {"dimension": "overworld", "position": {"x": 1, "y": 64, "z": 1}, "cause": None},
    }) is True
    assert tracker.record_from_log("slain by Skeleton") is True
    notice = tracker.for_turn("inv-upgraded")
    assert notice is not None
    assert notice.cause == "slain by Skeleton"

    # After another window, log watcher alone with empty cause still produces unknown cause.
    now[0] += 15.0
    assert tracker.record_from_log("") is True
    req_empty = LlmRequest(contents=[types.Content(role="user", parts=[types.Part(text="Turn 4")])])
    cb(cast(Any, SimpleNamespace(invocation_id="inv-empty")), req_empty)
    assert req_empty.contents[0].parts is not None
    assert "you died (unknown cause), items dropped at last position" in (req_empty.contents[0].parts[0].text or "")


def test_bounded_prompt_requires_tool_call_on_turn_start_and_relaxes_after_tool_use():
    role = _gatherer()

    def view_status(rationale: str = "") -> dict[str, Any]:
        return {"ok": True}

    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=lambda: {"health": 20, "food": 20, "dimension": "overworld", "position": {"x": 0, "y": 64, "z": 0}},
        notes_fn=list,
        chat_fn=list,
    )
    llm = _RecordingFakeLlm(
        responses=[
            FakeLlm.tool_call_response("view_status", {"rationale": "Check status"}),
            FakeLlm.text_response("Checked status."),
            FakeLlm.tool_call_response("view_status", {"rationale": "Check again"}),
            FakeLlm.text_response("Done."),
        ]
    )
    agent = Agent(
        name=role.bot,
        model=llm,
        instruction=role.instructions,
        tools=[view_status],
        before_model_callback=cb,
    )

    async def _run() -> None:
        runner = InMemoryRunner(agent=agent, app_name="test-tool-mode")
        session = await runner.session_service.create_session(app_name="test-tool-mode", user_id="u")
        for turn_text in ("Turn 1", "Turn 2"):
            await run_bounded_turn(
                runner,
                user_id="u",
                session_id=session.id,
                new_message=types.Content(role="user", parts=[types.Part(text=turn_text)]),
            )

    asyncio.run(_run())

    assert len(llm.recorded_requests) == 4
    modes = [
        req.config.tool_config.function_calling_config.mode
        if req.config and req.config.tool_config and req.config.tool_config.function_calling_config
        else None
        for req in llm.recorded_requests
    ]
    assert modes == [
        types.FunctionCallingConfigMode.ANY,
        types.FunctionCallingConfigMode.AUTO,
        types.FunctionCallingConfigMode.ANY,
        types.FunctionCallingConfigMode.AUTO,
    ]


def test_bounded_prompt_drops_prior_text_only_turns_but_keeps_tool_turns_and_current():
    role = _gatherer()
    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=lambda: {"health": 20, "food": 20, "dimension": "overworld", "position": {"x": 0, "y": 64, "z": 0}},
        notes_fn=list,
        chat_fn=list,
        max_turns=8,
    )
    req = LlmRequest(
        contents=[
            types.Content(role="user", parts=[types.Part(text="Turn 1")]),
            types.Content(role="model", parts=[types.Part(text="Let")]),
            types.Content(role="user", parts=[types.Part(text="Turn 2")]),
            types.Content(
                role="model",
                parts=[types.Part(function_call=types.FunctionCall(name="view_status", args={"rationale": "Check"}))],
            ),
            types.Content(
                role="user",
                parts=[types.Part(function_response=types.FunctionResponse(name="view_status", response={"ok": True}))],
            ),
            types.Content(role="model", parts=[types.Part(text="Checked.")]),
            types.Content(role="user", parts=[types.Part(text="Turn 3")]),
            types.Content(role="model", parts=[types.Part(text="I")]),
            types.Content(role="user", parts=[types.Part(text="Turn 4")]),
        ]
    )
    cb(cast(Any, SimpleNamespace(invocation_id="inv-drop")), req)

    texts = [p.text for c in req.contents for p in (c.parts or []) if p.text]
    assert "Turn 1" not in texts
    assert "Let" not in texts
    assert "Turn 3" not in texts
    assert "I" not in texts
    assert "Turn 2" in texts
    assert "Turn 4" in texts
    assert any(p.function_call is not None for c in req.contents for p in (c.parts or []))

