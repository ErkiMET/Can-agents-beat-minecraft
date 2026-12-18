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
    extract_status_snapshot,
    format_status_line,
    make_bounded_prompt_callback,
    run_bounded_turn,
)
from mcteam.fakes import FakeLlm
from mcteam.log import RunLogger
from mcteam.notes import TeamNotes
from mcteam.roles import END_GAME, Role, load_roles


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


def test_prompt_holds_one_roster_after_sim_moves_a_tool(tmp_path: Path):
    edit: dict[str, Any] = {"instructions": "", "add_tools": [], "remove_tools": []}
    harness = {role: dict(edit) for role in ("Portal-Nether", "Miner-Smith", "Pearls-Navigator")}
    harness["Portal-Nether"]["add_tools"] = ["barter"]
    path = tmp_path / "harness.json"
    path.write_text(json.dumps(harness))
    role = load_roles(path)[0]
    cb = make_bounded_prompt_callback(role, status_fn=lambda: None, notes_fn=list, chat_fn=list)
    request = LlmRequest()
    cb(cast(Any, SimpleNamespace(invocation_id="i")), request)
    assert str(request.config.system_instruction).count("Team (bot = role):") == 1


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
    assert "Fireboy = Portal-Nether" in sys_instr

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
            types.Content(role="model", parts=[types.Part(text="Done.")]),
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


def test_extract_status_snapshot_parses_real_view_status_and_mcp_envelope():
    raw_envelope = {
        "structuredContent": {
            "response": {
                "format": "json",
                "data": {
                    "action": "view_status",
                    "result": {
                        "situation": {
                            "dimension": "overworld",
                            "vitals": {"health": 17, "food": 15},
                            "position": {
                                "x": -45.5,
                                "y": 70.0,
                                "z": 9.5,
                                "onGround": False,
                                "inWater": False,
                                "inLava": False,
                            },
                            "clock": {"phase": "dusk", "timeOfDay": 12200},
                            "activity": {
                                "owner": "takeover",
                                "activeAction": {"action": "hostile_reflex", "startedAt": "2026-12-16T19:25:39Z"},
                            },
                            "inventory": {
                                "usedSlots": 2,
                                "freeSlots": 34,
                                "stacks": [
                                    {"name": "stone_pickaxe", "count": 1},
                                    {"name": "cobblestone", "count": 32},
                                ],
                            },
                            "nearby": {
                                "players": [
                                    {"username": "Fireboy", "distance": 13.4, "position": {"x": -43.5, "y": 72, "z": -0.5}},
                                ],
                                "hostiles": [
                                    {"name": "zombie", "distance": 6.4, "position": {"x": -40, "y": 70, "z": 9}},
                                ],
                                "mobs": [
                                    {"name": "cow", "kind": "animal", "count": 14, "nearest": {"distance": 14.5}},
                                    {"name": "bat", "kind": "ambient", "count": 6, "nearest": {"distance": 10.0}},
                                    {"name": "cod", "kind": "water_creature", "count": 8, "nearest": {"distance": 11.0}},
                                ],
                                "droppedItems": [
                                    {"name": "stick", "count": 2, "distance": 4.2},
                                ],
                            },
                        }
                    },
                },
            }
        }
    }

    snap = extract_status_snapshot(raw_envelope)
    assert snap["available"] is True
    assert snap["health"] == 17
    assert snap["food"] == 15
    assert snap["dimension"] == "overworld"
    assert snap["position"] == {"x": -45.5, "y": 70.0, "z": 9.5}
    assert snap["on_ground"] is False
    assert snap["in_water"] is False
    assert snap["in_lava"] is False
    assert snap["phase"] == "dusk"
    assert snap["activity"] == "takeover:hostile_reflex"
    assert snap["inventory"] == [{"name": "stone_pickaxe", "count": 1}, {"name": "cobblestone", "count": 32}]
    assert snap["nearby"]["players"][0]["username"] == "Fireboy"
    assert snap["nearby"]["hostiles"][0]["name"] == "zombie"
    assert len(snap["nearby"]["mobs"]) == 3
    assert snap["nearby"]["dropped_items"] == [{"name": "stick", "count": 2, "distance": 4.2}]

    empty = extract_status_snapshot(None)
    assert empty["available"] is False
    assert empty["dimension"] is None
    assert empty["inventory"] == []


def test_format_status_line_keeps_prefix_sums_all_stacks_and_shows_footing_and_nearby():
    stacks = [{"name": f"item_{i}", "count": i + 1} for i in range(18)] + [{"name": "item_0", "count": 64}]
    status = {
        "situation": {
            "dimension": "overworld",
            "vitals": {"health": 19, "food": 14},
            "position": {"x": -45.5, "y": 70.0, "z": 9.5, "onGround": False, "inWater": False, "inLava": False},
            "clock": {"phase": "night"},
            "activity": {"owner": "idle", "activeAction": None},
            "inventory": {"stacks": stacks},
            "nearby": {
                "hostiles": [{"name": "zombie", "distance": 6.4}],
                "mobs": [
                    {"name": "bat", "kind": "ambient", "count": 5, "nearest": {"distance": 5.0}},
                    {"name": "cod", "kind": "water_creature", "count": 10, "nearest": {"distance": 8.0}},
                    {"name": "cow", "kind": "animal", "count": 4, "nearest": {"distance": 14.2}},
                    {"name": "enderman", "kind": "hostile", "count": 1, "nearest": {"distance": 24.8}},
                ],
                "players": [{"username": "WillSmith", "distance": 19.6}],
                "droppedItems": [{"name": "oak_log", "count": 3, "distance": 4.7}],
            },
        }
    }
    line = format_status_line(status)
    assert line.startswith("Status: health=19 food=14 dim=overworld pos=(-45.5,70,9.5) inv=[")
    assert "item_0x65," in line and line.count("item_0x") == 1
    assert "item_17x18]" in line
    assert "stance=airborne" in line
    assert "phase=night" in line
    assert "activity=" not in line  # idle is omitted
    assert "hostiles=[zombie@6m]" in line
    assert "mobs=[cowx4@14m, endermanx1@25m]" in line
    assert "bat" not in line and "cod" not in line
    assert "players=[WillSmith@20m]" in line
    assert "drops=[oak_logx3@5m]" in line

    # Swimming (onGround=False, inWater=True) is NOT flagged as stance=airborne.
    swimming = {
        "situation": {
            "dimension": "overworld",
            "vitals": {"health": 20, "food": 20},
            "position": {"x": 0, "y": 62, "z": 0, "onGround": False, "inWater": True},
        }
    }
    swim_line = format_status_line(swimming)
    assert "stance=airborne" not in swim_line
    assert "in_water=true" in swim_line
    assert "inv=" not in swim_line  # unknown inventory is never called empty

    nothing = {"situation": {**swimming["situation"], "inventory": {"usedSlots": 0, "freeSlots": 36, "stacks": []}}}
    assert "inv=[empty]" in format_status_line(nothing)


def test_bounded_prompt_keeps_unread_last_result_of_capped_turn():
    def turn(text: str, *results: str) -> list[types.Content]:
        return [types.Content(role="user", parts=[types.Part(text=text)])] + [
            types.Content(role="user", parts=[types.Part(
                function_response=types.FunctionResponse(name="view_blocks", response={"data": r * 300})
            )])
            for r in results
        ]

    cb = make_bounded_prompt_callback(
        role=_gatherer(), status_fn=lambda: None, notes_fn=list, chat_fn=list, max_result_chars=50
    )
    # Turns 1 and 2 were both stopped at the call cap, so each ends on a tool result.
    req = LlmRequest(contents=[*turn("Turn 1", "a"), *turn("Turn 2", "b", "c"), *turn("Turn 3")])
    cb(cast(Any, SimpleNamespace(invocation_id="inv-1")), req)

    responses = [p.function_response.response for c in req.contents for p in c.parts or [] if p.function_response]
    assert [set(r or {}) for r in responses] == [{"summary"}, {"summary"}, {"data"}]
    assert (responses[2] or {})["data"] == "c" * 300


def test_bounded_prompt_prefix_cache_ordering_places_older_turns_before_live_header():
    role = _gatherer()
    pos_x = [10]
    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=lambda: {
            "health": 20,
            "food": 20,
            "dimension": "overworld",
            "position": {"x": pos_x[0], "y": 64, "z": 0},
        },
        notes_fn=list,
        chat_fn=list,
        max_turns=8,
        max_result_chars=80,
    )

    turn1 = [
        types.Content(role="user", parts=[types.Part(text="Turn 1")]),
        types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(name="view_status", args={"rationale": "c1"}))]),
        types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(name="view_status", response={"ok": True, "detail": "a" * 200}))]),
        types.Content(role="model", parts=[types.Part(text="Turn 1 done")]),
    ]
    turn2 = [
        types.Content(role="user", parts=[types.Part(text="Turn 2")]),
        types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(name="collect_block", args={"rationale": "c2"}))]),
        types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(name="collect_block", response={"state": "settled"}))]),
        types.Content(role="model", parts=[types.Part(text="Turn 2 done")]),
    ]

    # Turn 3 call 1 (before tool use) with pos_x=10
    req_t3 = LlmRequest(contents=[*turn1, *turn2, types.Content(role="user", parts=[types.Part(text="Turn 3")])])
    cb(cast(Any, SimpleNamespace(invocation_id="inv-3")), req_t3)

    texts_t3 = [p.text for c in req_t3.contents for p in (c.parts or []) if p.text]
    assert texts_t3[0] == "Turn 1"
    header_idx = next(i for i, c in enumerate(req_t3.contents) if c.parts and (c.parts[0].text or "").startswith("Status: "))
    turn3_idx = next(i for i, c in enumerate(req_t3.contents) if c.parts and c.parts[0].text == "Turn 3")
    # Older turns precede header; header immediately precedes current turn.
    assert header_idx == len(turn1) + len(turn2)
    assert turn3_idx == header_idx + 1
    header_parts_t3 = req_t3.contents[header_idx].parts
    assert header_parts_t3 is not None
    assert "pos=(10,64,0)" in (header_parts_t3[0].text or "")

    # Turn 4 with mutated status pos_x=25: Turn 1 & Turn 2 prefix remains identical!
    pos_x[0] = 25
    req_t4 = LlmRequest(contents=[*turn1, *turn2, types.Content(role="user", parts=[types.Part(text="Turn 4")])])
    cb(cast(Any, SimpleNamespace(invocation_id="inv-4")), req_t4)
    assert req_t4.contents[:header_idx] == req_t3.contents[:header_idx]
    header_parts_t4 = req_t4.contents[header_idx].parts
    assert header_parts_t4 is not None
    assert "pos=(25,64,0)" in (header_parts_t4[0].text or "")


def test_bounded_prompt_bounds_oversized_current_turn_tool_responses():
    role = _gatherer()
    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=lambda: {"health": 20, "food": 20, "dimension": "overworld", "position": {"x": 0, "y": 64, "z": 0}},
        notes_fn=list,
        chat_fn=list,
        max_current_result_chars=500,
    )
    huge_blocks = [{"x": i, "y": 64, "z": i, "name": "cobblestone"} for i in range(100)]
    req = LlmRequest(
        contents=[
            types.Content(role="user", parts=[types.Part(text="Turn 1")]),
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            name="view_status",
                            response={"data": "small_ok"},
                        )
                    ),
                    types.Part(
                        function_response=types.FunctionResponse(
                            name="view_blocks",
                            response={"state": "settled", "actionId": "act-9", "blocks": huge_blocks},
                        )
                    ),
                ],
            ),
        ]
    )
    cb(cast(Any, SimpleNamespace(invocation_id="inv-cap")), req)

    responses = [
        p.function_response.response
        for c in req.contents
        for p in (c.parts or [])
        if p.function_response is not None
    ]
    assert len(responses) == 2
    assert responses[0] == {"data": "small_ok"}
    bounded = responses[1]
    assert bounded is not None
    assert bounded["truncated"] is True
    assert bounded["state"] == "settled"
    assert bounded["actionId"] == "act-9"
    assert len(json.dumps(bounded)) <= 500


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


def test_bounded_prompt_gates_end_game_tools_by_dimension():
    role = _gatherer()
    dim_box: list[Any] = [{"dimension": "overworld"}]
    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=lambda: dim_box[0],
        notes_fn=list,
        chat_fn=list,
    )

    all_decls = [types.FunctionDeclaration(name=n) for n in ("collect_block", "view_status", *sorted(END_GAME))]
    base_tool = types.Tool(function_declarations=all_decls)

    def _run_for(status: Any) -> set[str]:
        dim_box[0] = status
        req = LlmRequest(
            contents=[types.Content(role="user", parts=[types.Part(text="Turn 1")])],
            config=types.GenerateContentConfig(tools=[base_tool]),
        )
        cb(cast(Any, SimpleNamespace(invocation_id="inv-dim")), req)
        assert req.config is not None and req.config.tools is not None
        return {
            fd.name
            for t in req.config.tools
            if isinstance(t, types.Tool)
            for fd in (t.function_declarations or [])
            if fd.name
        }

    # Overworld and Nether filter END_GAME out without mutating base_tool.
    assert _run_for({"dimension": "overworld"}) == {"collect_block", "view_status"}
    assert _run_for({"dimension": "minecraft:the_nether"}) == {"collect_block", "view_status"}
    assert len(base_tool.function_declarations or []) == 2 + len(END_GAME)

    # The End and unknown dimension keep END_GAME tools.
    assert _run_for({"dimension": "the_end"}) == {"collect_block", "view_status", *END_GAME}
    assert _run_for({"dimension": "minecraft:the_end"}) == {"collect_block", "view_status", *END_GAME}
    assert _run_for(None) == {"collect_block", "view_status", *END_GAME}
    assert _run_for({"health": 20}) == {"collect_block", "view_status", *END_GAME}


def test_bounded_prompt_hoists_nested_async_and_sync_status_and_error_past_truncation_cap():
    role = _gatherer()
    cb = make_bounded_prompt_callback(
        role=role,
        status_fn=lambda: {"health": 20, "food": 20, "dimension": "overworld", "position": {"x": 0, "y": 64, "z": 0}},
        notes_fn=list,
        chat_fn=list,
        max_current_result_chars=2400,
    )

    # Settled async envelope (>2400 chars) whose output.result.status/error sit AFTER a huge hunt array.
    huge_hunt = [{"step": i, "entityId": 100 + i, "note": "tracking mob across chunk"} for i in range(60)]
    long_error = "[HUNT_APPROACH_STOPPED] Target escaped behind cliff " + ("detail " * 50)
    async_envelope = {
        "rules": "string: dropped by spider",
        "state": "settled",
        "wakeReason": "settled",
        "actionId": "act-hunt-1",
        "output": {
            "action": "collect_mob_drop",
            "durationMs": 28_500,
            "result": {
                "hunt": huge_hunt,
                "status": "failed",
                "error": long_error,
            },
        },
    }
    assert len(json.dumps(async_envelope)) > 2400

    # Sync tool response (>2400 chars) whose result.status/error sit past char 2400.
    sync_payload = {
        "action": "view_blocks",
        "result": {
            "blocks": [{"x": i, "y": 64, "z": i, "name": "stone"} for i in range(80)],
            "status": "partial",
            "error": "scan truncated at chunk boundary",
        },
    }
    assert len(json.dumps(sync_payload)) > 2400

    req = LlmRequest(
        contents=[
            types.Content(role="user", parts=[types.Part(text="Turn 1")]),
            types.Content(
                role="user",
                parts=[
                    types.Part(function_response=types.FunctionResponse(name="wait_for_action", response=async_envelope)),
                    types.Part(function_response=types.FunctionResponse(name="view_blocks", response=sync_payload)),
                ],
            ),
        ]
    )
    cb(cast(Any, SimpleNamespace(invocation_id="inv-nested")), req)

    responses = [
        p.function_response.response
        for c in req.contents
        for p in (c.parts or [])
        if p.function_response is not None
    ]
    assert len(responses) == 2

    bounded_async = responses[0]
    assert bounded_async is not None
    assert bounded_async["truncated"] is True
    assert bounded_async["rules"] == "string: dropped by spider"
    assert bounded_async["state"] == "settled"
    assert bounded_async["actionId"] == "act-hunt-1"
    assert bounded_async["action"] == "collect_mob_drop"
    assert bounded_async["status"] == "failed"
    assert bounded_async["error"].startswith("[HUNT_APPROACH_STOPPED]")
    assert len(bounded_async["error"]) <= 240
    assert len(json.dumps(bounded_async)) <= 2400

    bounded_sync = responses[1]
    assert bounded_sync is not None
    assert bounded_sync["truncated"] is True
    assert bounded_sync["action"] == "view_blocks"
    assert bounded_sync["status"] == "partial"
    assert bounded_sync["error"] == "scan truncated at chunk boundary"
    assert len(json.dumps(bounded_sync)) <= 2400


def test_position_tag_formats_rounded_coords_and_dimension():
    from mcteam.context import position_tag

    assert position_tag({"position": {"x": 12.6, "y": 64.1, "z": -3.7}, "dimension": "overworld"}) == "(13,64,-4 overworld)"
    assert position_tag({"position": {"x": 1, "y": 2, "z": 3}}) == "(1,2,3)"
    assert position_tag({"position": {"x": True, "y": 2, "z": 3}}) is None
    assert position_tag({}) is None
