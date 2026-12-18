"""Tests for FakeLlm and fake toolset integrated with guards and ADK InMemoryRunner (tasks 9.4, 9.6)."""

import asyncio
import json
from pathlib import Path

import pytest
from google.adk.agents import Agent
from google.adk.runners import InMemoryRunner
from google.genai import types

from mcteam.fakes import (
    FakeLlm,
    make_fake_read_recent_events,
    make_fake_toolset,
    make_scripted_responses,
)
from mcteam.guards import make_player_guards
from mcteam.log import RunLogger
from mcteam.roles import Role


def _gatherer() -> Role:
    return Role(
        role="Gatherer",
        bot="Gunther",
        port=25575,
        instructions="Gather wood and food.",
        tools=frozenset({
            "view_status", "navigate", "collect_block", "send_message", "wait_for_action",
        }),
    )


def test_fake_toolset_matches_role_tools_and_supports_pending_settled_and_unretrieved():
    role = _gatherer()
    state = {"pending_tools": {"collect_block"}, "events": [
        {"channel": "chat", "username": "WillSmith", "text": "Need wood", "direction": "incoming"},
        {"channel": "whisper", "username": "Rcon", "text": "Stay on role", "direction": "incoming"},
        {"channel": "chat", "username": "Gunther", "text": "On my way", "direction": "outgoing"},
    ]}
    tools = {fn.__name__: fn for fn in make_fake_toolset(role, state=state)}
    assert set(tools) == set(role.tools)

    # collect_block goes pending -> RESULT_NOT_RETRIEVED on next action -> wait_for_action settles it.
    res1 = tools["collect_block"](rationale="Chop oak log")
    assert res1["state"] == "pending"
    assert res1["actionId"]

    res_busy = tools["navigate"](rationale="Walk away before waiting")
    assert res_busy["state"] == "refused"
    assert res_busy["code"] == "RESULT_NOT_RETRIEVED"
    assert res_busy["unretrievedActionId"] == res1["actionId"]

    res_wait = tools["wait_for_action"](rationale="Wait for chop to finish", action_id=res1["actionId"])
    assert res_wait["state"] == "settled"

    # Now a new action succeeds.
    res2 = tools["navigate"](rationale="Walk to base")
    assert res2["state"] == "settled"


def test_fake_llm_with_adk_runner_and_guards_offline(tmp_path: Path):
    role = _gatherer()
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(role, logger)
    state: dict = {}
    tools = make_fake_toolset(role, state=state)

    responses = [
        # 1. Empty rationale -> refused by guard
        FakeLlm.tool_call_response("collect_block", {"rationale": ""}),
        # 2. Over-long rationale -> truncated by guard and executed
        FakeLlm.tool_call_response("collect_block", {"rationale": "r" * 201}),
        # 3. Two parallel game actions -> first allowed, second refused
        FakeLlm.parallel_tool_call_response([
            ("navigate", {"rationale": "Walk to oak tree"}),
            ("collect_block", {"rationale": "Chop oak tree"}),
        ]),
        # 4. Valid info + valid action -> both allowed
        FakeLlm.parallel_tool_call_response([
            ("view_status", {"rationale": "Check position before chopping"}),
            ("collect_block", {"rationale": "Chop oak log for crafting table"}),
        ]),
        # 5. Plain text final response
        FakeLlm.text_response("Collected oak logs."),
    ]
    llm = FakeLlm(responses=responses)
    agent = Agent(
        name=role.bot,
        model=llm,
        instruction=role.instructions,
        tools=tools,
        before_tool_callback=guards.before_tool_callback,
        after_model_callback=guards.after_model_callback,
        on_tool_error_callback=guards.on_tool_error_callback,
    )

    async def _run() -> str:
        runner = InMemoryRunner(agent=agent, app_name="test")
        session = await runner.session_service.create_session(app_name="test", user_id="u")
        msg = types.Content(role="user", parts=[types.Part(text="Start turn")])
        reply = ""
        async for event in runner.run_async(user_id="u", session_id=session.id, new_message=msg):
            if event.is_final_response() and event.content and event.content.parts:
                reply += "".join(p.text or "" for p in event.content.parts)
        return reply

    reply = asyncio.run(_run())
    logger.close()

    assert "Collected oak logs." in reply
    records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    refusals = [r for r in records if r["type"] == "refusal"]
    intents = [r for r in records if r["type"] == "intent"]
    assert [r["reason"] for r in refusals] == ["empty_rationale", "parallel_action"]
    assert [(i["tool"], i["kind"]) for i in intents] == [
        ("collect_block", "action"),
        ("navigate", "action"),
        ("view_status", "info"),
        ("collect_block", "action"),
    ]
    assert intents[0]["rationale_truncated"] is True
    assert len(intents[0]["rationale"]) == 200


def test_scripted_responses_include_malformed_json_and_unknown_tool_handled_safely(tmp_path: Path):
    role = _gatherer()
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(role, logger)

    scripted = make_scripted_responses()
    assert len(scripted) >= 7  # valid, empty, over-long, parallel, malformed JSON, unknown tool, plain text

    # Unknown tools are refused by the guard; a malformed call arrives as LiteLlm's flagged response.
    malformed = [r for r in scripted if r.error_message and "not a valid JSON object" in r.error_message]
    assert len(malformed) == 1
    for resp in scripted:
        for part in (resp.content.parts or []) if resp.content else []:
            fc = part.function_call
            if fc is not None and fc.name == "unknown_tool":
                err, _ = guards.validate_tool_call(fc.name, fc.args or {})
                assert err is not None and "error" in err
    logger.close()


def test_fake_read_recent_events_advances_cursor_and_is_not_in_toolset():
    role = _gatherer()
    state = {
        "events": [
            {"type": "player_message", "payload": {"channel": "chat", "username": "WillSmith", "message": "iron ready", "direction": "incoming", "addressed": False}},
            {"type": "player_message", "payload": {"channel": "whisper", "username": "Rcon", "message": "stay on gathering", "direction": "incoming", "addressed": True}},
            {"type": "player_message", "payload": {"channel": "chat", "username": "Gunther", "message": "omw", "direction": "outgoing", "addressed": False}},
        ]
    }
    tool_names = {t.__name__ for t in make_fake_toolset(role, state=state)}
    assert "read_recent_events" not in tool_names

    read_events = make_fake_read_recent_events(state)
    first = read_events(response_format="json", rationale="orchestrator: per-turn observation")
    assert len(first["result"]["events"]) == 3
    assert read_events(response_format="json", rationale="orchestrator: per-turn observation")["result"]["events"] == []

    state["events"].append(
        {"type": "player_message", "payload": {"channel": "chat", "username": "Fireboy", "message": "portal up", "direction": "incoming", "addressed": False}}
    )
    second = read_events(response_format="json", rationale="orchestrator: per-turn observation")
    assert [e["payload"]["message"] for e in second["result"]["events"]] == ["portal up"]


def _run_fake_turn(tmp_path: Path, responses: list) -> tuple[str, list[dict]]:
    role = _gatherer()
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(role, logger)
    agent = Agent(
        name=role.bot,
        model=FakeLlm(responses=responses),
        instruction=role.instructions,
        tools=make_fake_toolset(role),
        before_tool_callback=guards.before_tool_callback,
        after_model_callback=guards.after_model_callback,
        on_tool_error_callback=guards.on_tool_error_callback,
    )

    async def _run() -> str:
        runner = InMemoryRunner(agent=agent, app_name="test")
        sess = await runner.session_service.create_session(app_name="test", user_id=role.bot)
        parts: list[str] = []
        async for ev in runner.run_async(
            user_id=role.bot,
            session_id=sess.id,
            new_message=types.Content(role="user", parts=[types.Part(text="go")]),
        ):
            if ev.is_final_response() and ev.content and ev.content.parts:
                parts.extend(p.text or "" for p in ev.content.parts)
        return "".join(parts)

    reply = asyncio.run(_run())
    logger.close()
    records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    return reply, records


def test_in_memory_runner_routes_unknown_tool_to_error_and_recovers(tmp_path: Path):
    reply, records = _run_fake_turn(
        tmp_path,
        [
            FakeLlm.tool_call_response("unknown_tool", {"rationale": "Try nonexistent tool"}),
            FakeLlm.text_response("recovered"),
        ],
    )
    assert reply == "recovered"
    assert any(
        r["type"] == "refusal" and r["tool"] == "unknown_tool" and r["reason"] in ("out_of_role", "tool_error")
        for r in records
    )


@pytest.mark.parametrize("cut_off", [False, True], ids=["malformed", "cut_off_at_max_tokens"])
def test_in_memory_runner_refuses_malformed_call_and_model_retries_in_same_turn(tmp_path: Path, cut_off: bool):
    reply, records = _run_fake_turn(
        tmp_path,
        [
            FakeLlm.malformed_call_response("collect_block", cut_off=cut_off),
            FakeLlm.tool_call_response("collect_block", {"rationale": "Retry with valid JSON"}),
            FakeLlm.text_response("recovered"),
        ],
    )
    assert reply == "recovered"
    refusals = [r for r in records if r["type"] == "refusal"]
    assert [(r["tool"], r["reason"]) for r in refusals] == [("collect_block", "malformed_json")]
    intents = [r for r in records if r["type"] == "intent"]
    assert [(r["tool"], r["rationale"]) for r in intents] == [("collect_block", "Retry with valid JSON")]
