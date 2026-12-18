"""Tests for player guards: role allow-list, rationale, 1-action-per-response, chat rules, and malformed calls (tasks 3.3, 3.4, 9.4)."""

import json
from pathlib import Path
from types import SimpleNamespace

from mcteam.guards import INFO_TOOLS, make_player_guards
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


def _tool(name: str) -> SimpleNamespace:
    return SimpleNamespace(name=name)


def _ctx(call_id: str = "call-1") -> SimpleNamespace:
    return SimpleNamespace(function_call_id=call_id, invocation_id="inv-1")


def _records(log_path: Path) -> list[dict]:
    return [json.loads(line) for line in log_path.read_text().splitlines()]


def test_info_tools_constant():
    assert INFO_TOOLS == frozenset({
        "view_status", "view_blocks", "view_frontier", "view_crafting_requirements",
        "wait_for_action", "team_note_read", "team_note_save",
    })


def test_out_of_role_tool_is_refused_naming_allowed_tools(tmp_path: Path):
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(_gatherer(), logger)

    res = guards.before_tool_callback(_tool("smelt_item"), {"rationale": "Smelt iron ore"}, _ctx())
    logger.close()

    assert res is not None and "error" in res
    assert "view_status" in res["error"]
    assert "collect_block" in res["error"]
    recs = _records(tmp_path / "run.jsonl")
    assert len(recs) == 1
    assert recs[0]["type"] == "refusal"
    assert recs[0]["tool"] == "smelt_item"


def test_rationale_trimmed_and_multiline_joined_and_logged_as_intent(tmp_path: Path):
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(_gatherer(), logger)

    args = {"block": "oak_log", "rationale": "  Chop oak logs\nfor crafting table  "}
    res = guards.before_tool_callback(_tool("collect_block"), args, _ctx("c-42"))
    logger.close()

    assert res is None
    assert args["rationale"] == "Chop oak logs for crafting table"
    recs = _records(tmp_path / "run.jsonl")
    assert len(recs) == 1
    assert recs[0]["type"] == "intent"
    assert recs[0]["kind"] == "action"
    assert recs[0]["rationale"] == "Chop oak logs for crafting table"
    assert recs[0]["call_id"] == "c-42"


def test_empty_rationale_refused_and_overlong_rationale_truncated(tmp_path: Path):
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(_gatherer(), logger)

    empty_res = guards.before_tool_callback(_tool("collect_block"), {"rationale": "  \n  "}, _ctx())
    assert empty_res == {"error": "state why in rationale"}

    long_text = " ".join(["mining"] * 45)
    assert len(long_text) > 200
    long_args = {"rationale": long_text}
    long_res = guards.before_tool_callback(_tool("collect_block"), long_args, _ctx())
    logger.close()

    assert long_res is None
    assert len(long_args["rationale"]) <= 200
    assert long_args["rationale"].endswith("...")
    assert not long_args["rationale"][:-3].endswith(" ")
    recs = _records(tmp_path / "run.jsonl")
    assert [r["type"] for r in recs] == ["refusal", "intent"]
    assert recs[1]["rationale_truncated"] is True


def test_one_game_action_per_response_allows_info_tools_and_resets(tmp_path: Path):
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(_gatherer(), logger)

    # Info tool does not consume the action slot.
    assert guards.before_tool_callback(_tool("view_status"), {"rationale": "Check health"}, _ctx("c1")) is None
    # First game action is allowed.
    assert guards.before_tool_callback(_tool("navigate"), {"rationale": "Walk to trees"}, _ctx("c2")) is None
    # Another info tool is still allowed.
    assert guards.before_tool_callback(_tool("view_status"), {"rationale": "Check position"}, _ctx("c3")) is None
    # Second game action in the same response is refused.
    second = guards.before_tool_callback(_tool("collect_block"), {"rationale": "Chop tree"}, _ctx("c4"))
    assert second == {"error": "wait for the result of navigate first"}

    # Resetting for the next model response allows a new game action.
    guards.reset_response()
    assert guards.before_tool_callback(_tool("collect_block"), {"rationale": "Chop tree now"}, _ctx("c5")) is None
    logger.close()

    recs = _records(tmp_path / "run.jsonl")
    assert [r["type"] for r in recs] == ["intent", "intent", "intent", "refusal", "intent"]
    assert recs[0]["kind"] == "info"
    assert recs[1]["kind"] == "action"


def test_team_note_tools_require_rationale_and_log_intent(tmp_path: Path):
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(_gatherer(), logger)

    err_save = guards.before_tool_callback(_tool("team_note_save"), {"text": "Chest at spawn"}, _ctx())
    assert err_save is not None and "error" in err_save
    err_read = guards.before_tool_callback(_tool("team_note_read"), {"n": 10}, _ctx())
    assert err_read is not None and "error" in err_read

    assert (
        guards.before_tool_callback(
            _tool("team_note_save"),
            {"text": "Chest at spawn", "rationale": "Share chest location"},
            _ctx("n1"),
        )
        is None
    )
    assert (
        guards.before_tool_callback(
            _tool("team_note_read"),
            {"rationale": "Check team notes", "n": 10},
            _ctx("n2"),
        )
        is None
    )
    logger.close()

    recs = _records(tmp_path / "run.jsonl")
    assert [r["type"] for r in recs] == ["refusal", "refusal", "intent", "intent"]
    assert all(r["reason"] == "empty_rationale" for r in recs[:2])
    assert [(r["tool"], r["kind"]) for r in recs[2:]] == [
        ("team_note_save", "info"),
        ("team_note_read", "info"),
    ]


def test_chat_rules_command_length_and_rate_limit(tmp_path: Path):
    now = [100.0]
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(_gatherer(), logger, chat_limit=3, chat_window_s=10.0, clock=lambda: now[0])

    # Leading slash refused.
    cmd_res = guards.before_tool_callback(
        _tool("send_message"), {"message": "/gamemode creative", "rationale": "Try command"}, _ctx()
    )
    assert cmd_res is not None and "error" in cmd_res

    # Over 200 chars refused.
    long_res = guards.before_tool_callback(
        _tool("send_message"), {"message": "a" * 201, "rationale": "Too long"}, _ctx()
    )
    assert long_res is not None and "error" in long_res

    # Chat text outside `message` (the only field mine-ai-mcp accepts) is refused, not checked as empty.
    for args in ({"text": "/op me", "rationale": "Wrong field"}, {"rationale": "No text"}):
        res = guards.before_tool_callback(_tool("send_message"), args, _ctx())
        assert res is not None and "message" in res["error"]

    # 3 valid messages within 10s succeed; 4th is refused.
    for i in range(3):
        guards.reset_response()
        assert guards.before_tool_callback(
            _tool("send_message"), {"message": f"msg {i}", "rationale": "Coordinate"}, _ctx()
        ) is None
        now[0] += 1.0

    guards.reset_response()
    rate_res = guards.before_tool_callback(
        _tool("send_message"), {"message": "msg 3", "rationale": "Too fast"}, _ctx()
    )
    assert rate_res is not None and "error" in rate_res

    # Advancing past the 10s window allows sending again.
    now[0] += 10.0
    guards.reset_response()
    assert guards.before_tool_callback(
        _tool("send_message"), {"message": "msg after window", "rationale": "Update team"}, _ctx()
    ) is None
    logger.close()


def test_malformed_json_and_unknown_tool_return_error_dicts_not_exceptions(tmp_path: Path):
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(_gatherer(), logger)

    err_json, parsed = guards.validate_tool_call("collect_block", "{bad json")
    assert parsed is None
    assert err_json is not None and "error" in err_json

    err_unknown, parsed2 = guards.validate_tool_call("unknown_hallucinated_tool", '{"rationale": "hi"}')
    assert parsed2 is None
    assert err_unknown is not None and "error" in err_unknown

    # on_tool_error_callback turns exceptions into error dicts and logs refusal.
    cb_err = guards.on_tool_error_callback(_tool("collect_block"), {}, _ctx(), ValueError("boom"))
    assert cb_err == {"error": "boom"}
    logger.close()

    recs = _records(tmp_path / "run.jsonl")
    assert all(r["type"] == "refusal" for r in recs)
    assert len(recs) == 3


def test_intent_is_logged_and_never_sent_to_chat(tmp_path: Path):
    from mcteam.fakes import make_fake_toolset

    role = _gatherer()
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(role, logger)
    state: dict = {}
    tools = {fn.__name__: fn for fn in make_fake_toolset(role, state=state)}

    args = {"message": "logs ready at spawn", "rationale": "SECRET_INTENT_NEVER_CHAT"}
    assert guards.before_tool_callback(_tool("send_message"), args, _ctx("call-chat")) is None
    tools["send_message"](**args)

    # Non-chat tool calls also never emit chat messages.
    guards.reset_response()
    collect_args = {"block": "oak_log", "rationale": "Gather wood for crafting"}
    assert guards.before_tool_callback(_tool("collect_block"), collect_args, _ctx("call-collect")) is None
    tools["collect_block"](**collect_args)
    logger.close()

    assert len(state["chat"]) == 1
    assert state["chat"][0]["text"] == "logs ready at spawn"
    assert "SECRET_INTENT_NEVER_CHAT" not in state["chat"][0]["text"]

    intents = [r for r in _records(tmp_path / "run.jsonl") if r["type"] == "intent"]
    assert [i["rationale"] for i in intents] == ["SECRET_INTENT_NEVER_CHAT", "Gather wood for crafting"]


def test_stuck_guard_nudges_blocks_ignores_pending_and_counts_rule_refusals(tmp_path: Path):
    from mcteam.game_rules import GameRules

    role = Role(
        role="Portal-Nether",
        bot="Fireboy",
        port=25575,
        instructions="Portal",
        tools=frozenset({"view_status", "navigate", "collect_block", "eat_food", "send_message", "wait_for_action"}),
    )
    logger = RunLogger(tmp_path / "run.jsonl")
    rules = GameRules(tiers={"obsidian": "diamond"})
    guards = make_player_guards(role, logger, rules=rules, carried_fn=lambda: {"iron_pickaxe": 1})

    # 7 failures + pending wait_for_action does NOT reset streak; 8th failure triggers nudge.
    for _ in range(7):
        guards.record_result("collect_block", "STANCE_AIRBORNE")
    guards.record_result("wait_for_action", None, pending=True)
    guards.record_result("collect_block", "ACTION_BUSY")  # handshake ignored
    guards.record_result("collect_block", "STANCE_AIRBORNE")

    # Nudge refuses one non-survival action once, while survival tools remain open.
    assert guards.before_tool_callback(_tool("eat_food"), {"rationale": "Stay alive"}, _ctx()) is None
    guards.reset_response()
    nudge = guards.before_tool_callback(_tool("navigate"), {"rationale": "Move"}, _ctx())
    assert nudge is not None and "8 actions all failed" in nudge["error"]
    guards.reset_response()
    assert guards.before_tool_callback(_tool("navigate"), {"rationale": "Move anyway"}, _ctx()) is None

    # 8 more tool_tier refusals reach 16 and block collect_block for 5 turns.
    for _ in range(8):
        guards.reset_response()
        res = guards.before_tool_callback(
            _tool("collect_block"), {"block_name": "obsidian", "rationale": "Mine obsidian"}, _ctx()
        )
        assert res is not None and "diamond" in res["error"]

    guards.reset_response()
    blocked = guards.before_tool_callback(_tool("collect_block"), {"block_name": "oak_log", "rationale": "Chop"}, _ctx())
    assert blocked is not None and "blocked" in blocked["error"]
    # Survival and chat remain unblocked.
    assert guards.before_tool_callback(_tool("send_message"), {"message": "need help", "rationale": "Ask"}, _ctx()) is None

    # After 5 turns the block expires; a settled success clears the streak.
    for _ in range(5):
        guards.reset_response()
    assert guards.before_tool_callback(_tool("collect_block"), {"block_name": "oak_log", "rationale": "Chop"}, _ctx()) is None
    guards.record_result("collect_block", None)
    logger.close()

    stuck_recs = [r for r in _records(tmp_path / "run.jsonl") if r["type"] == "stuck"]
    assert [r["action"] for r in stuck_recs] == ["nudge", "block"]
    assert stuck_recs[1]["blocked"] == ["collect_block"]


def test_pickup_drop_workstation_and_chat_position_guards(tmp_path: Path):
    from mcteam.context import carried_items

    role = Role(
        role="Miner-Smith",
        bot="WillSmith",
        port=25576,
        instructions="Mine",
        tools=frozenset({"pick_up_items", "drop_item", "craft_item", "smelt_item", "send_message", "collect_mob_drop", "view_status"}),
    )
    status: dict = {
        "situation": {
            "dimension": "overworld",
            "position": {"x": 10.4, "y": 64.0, "z": -5.6},
            "inventory": {"stacks": [{"name": "minecraft:iron_ingot", "count": 3}]},
            "nearby": {"dropped_items": []},
        }
    }
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(
        role,
        logger,
        carried_fn=lambda: carried_items(status),
        status_fn=lambda: status,
    )

    # pick_up_items refused when status shows 0 drops, allowed once drops appear.
    refused_pickup = guards.before_tool_callback(_tool("pick_up_items"), {"rationale": "Grab drops"}, _ctx())
    assert refused_pickup is not None and "no dropped items" in refused_pickup["error"]
    status["situation"]["nearby"]["dropped_items"] = [{"name": "iron_ingot", "distance": 2}]
    assert guards.before_tool_callback(_tool("pick_up_items"), {"rationale": "Grab drops"}, _ctx()) is None
    guards.reset_response()

    # drop_item with to_player defaults allow_equipped=True.
    drop_args = {"to_player": "Fireboy", "item_name": "iron_ingot", "rationale": "Hand over iron"}
    assert guards.before_tool_callback(_tool("drop_item"), drop_args, _ctx()) is None
    assert drop_args["allow_equipped"] is True
    guards.reset_response()

    # temporary_workstation dropped on craft_item without table, refused on smelt_item without furnace.
    craft_args = {"item_name": "iron_pickaxe", "temporary_workstation": True, "rationale": "Craft pick"}
    assert guards.before_tool_callback(_tool("craft_item"), craft_args, _ctx()) is None
    assert "temporary_workstation" not in craft_args
    guards.reset_response()

    smelt_args = {"item_name": "raw_iron", "temporary_workstation": True, "rationale": "Smelt iron"}
    refused_smelt = guards.before_tool_callback(_tool("smelt_item"), smelt_args, _ctx())
    assert refused_smelt is not None and "no furnace" in refused_smelt["error"]

    # Carrying minecraft:furnace lets smelt_item through (prefix stripped by carried_items).
    status["situation"]["inventory"]["stacks"].append({"name": "minecraft:furnace", "count": 1})
    assert guards.before_tool_callback(_tool("smelt_item"), smelt_args, _ctx()) is None
    guards.reset_response()

    # send_message appends sender position tag.
    chat_args = {"message": "bringing iron", "rationale": "Share update"}
    assert guards.before_tool_callback(_tool("send_message"), chat_args, _ctx()) is None
    assert chat_args["message"] == "bringing iron (10,64,-6 overworld)"
    guards.reset_response()

    # collect_mob_drop normalizes raw_<meat> aliases to vanilla item IDs.
    hunt_args = {"mob_name": "cow", "drop_name": "raw_beef", "count": 4, "rationale": "Get food"}
    assert guards.before_tool_callback(_tool("collect_mob_drop"), hunt_args, _ctx()) is None
    assert hunt_args["drop_name"] == "beef"
    guards.reset_response()

    # Non-foreground tools strip stray submission_id to avoid MCP -32602.
    status_args = {"submission_id": "bad_id", "rationale": "Check inventory"}
    assert guards.before_tool_callback(_tool("view_status"), status_args, _ctx()) is None
    assert "submission_id" not in status_args
    logger.close()
