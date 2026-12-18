"""Water, food and fuel helpers from the run of 2026-12-18 (design decision 17, use 5)."""

import asyncio
from typing import Any

import pytest

from mcteam.fakes import FakeLlm
from mcteam.guards import make_player_guards
from mcteam.log import RunLogger
from mcteam.player import PlayerLoop, create_player_agent, water_hint
from mcteam.roles import Role


def _status(stacks: dict[str, int], dimension: str = "overworld") -> dict[str, Any]:
    return {
        "situation": {
            "dimension": dimension,
            "vitals": {"health": 20, "food": 20},
            "position": {"x": 0, "y": 64, "z": 0},
            "inventory": {"stacks": [{"name": n, "count": c} for n, c in stacks.items()]},
        }
    }


def _water_at(distance: float | None, level: int = 0) -> dict[str, Any]:
    listed = [] if distance is None else [
        {"x": 6, "y": 63, "z": -2, "name": "water", "shape": "liquid", "level": level,
         "distance": distance, "above": "air", "below": "sand"},
    ]
    return {"blocks": {"find": [{"name": "water", "found": len(listed), "listed": listed}]}}


def _finder(result: dict[str, Any], searches: list[list[str]]):
    async def find_blocks(block_names: list[str], *, rationale: str = "") -> dict[str, Any]:
        searches.append(list(block_names))
        return result
    return find_blocks


def test_water_nearby_is_pointed_out_to_an_empty_bucket():
    """Scenario "Water nearby" (player-agents requirement "Water is pointed out to an empty bucket")."""
    searches: list[list[str]] = []
    line = asyncio.run(water_hint(_status({"bucket": 1}), _finder(_water_at(6.0), searches)))
    assert searches == [["water"]]
    assert line is not None and "6 blocks" in line and "(6, 63, -2)" in line and "use_bucket" in line


@pytest.mark.parametrize(
    ("stacks", "dimension", "searched"),
    [
        ({"cobblestone": 3}, "overworld", False),
        ({"bucket": 1, "water_bucket": 1}, "overworld", False),
        ({"bucket": 1}, "the_nether", False),
        ({"bucket": 1}, "overworld", True),
    ],
    ids=["no_bucket", "water_bucket_carried", "nether", "water_far"],
)
def test_no_water_line(stacks: dict[str, int], dimension: str, searched: bool):
    """Scenario "No bucket or water far away": the search runs only for an empty bucket in the Overworld."""
    searches: list[list[str]] = []
    line = asyncio.run(water_hint(_status(stacks, dimension), _finder(_water_at(16.5), searches)))
    assert line is None
    assert bool(searches) == searched


def test_flowing_water_is_not_offered():
    searches: list[list[str]] = []
    assert asyncio.run(water_hint(_status({"bucket": 1}), _finder(_water_at(4.0, level=3), searches))) is None


def test_unknown_inventory_or_failed_search_gives_no_line():
    async def broken(block_names: list[str], *, rationale: str = "") -> dict[str, Any]:
        raise RuntimeError("host gone")

    assert asyncio.run(water_hint({"situation": {"dimension": "overworld"}}, broken)) is None
    assert asyncio.run(water_hint(_status({"bucket": 1}), broken)) is None


def test_water_line_reaches_the_prompt_header(tmp_path):
    role = Role(role="Portal-Nether", bot="Fireboy", port=25575, instructions="You are Fireboy.", tools=frozenset({"view_status"}))
    logger = RunLogger(tmp_path / "run.jsonl")
    seen: list[str] = []

    class _Llm(FakeLlm):
        async def generate_content_async(self, llm_request, stream: bool = False):
            seen.extend(p.text for c in llm_request.contents or [] for p in c.parts or [] if p.text)
            async for r in super().generate_content_async(llm_request, stream=stream):
                yield r

    agent = create_player_agent(role, model=_Llm(responses=[FakeLlm.text_response("ok")]), tools=[], guards=make_player_guards(role, logger))

    async def read_events(*, response_format: str, rationale: str) -> dict[str, Any]:
        return {"events": []}

    async def read_status(*, response_format: str, rationale: str) -> dict[str, Any]:
        return _status({"bucket": 1})

    loop = PlayerLoop(
        role, agent, read_events, read_status, logger=logger, bind_bounded_prompt=True,
        find_blocks=_finder(_water_at(6.0), []),
    )
    asyncio.run(loop.run_turn(1))
    logger.close()
    assert any("fill your bucket now with use_bucket" in text for text in seen)


def _eaten(food: str, hunger_after: float, left: int) -> dict[str, Any]:
    eating = {
        "food": food, "inventoryBefore": left + 1, "inventoryAfter": left, "confirmed": True,
        "hungerBefore": max(hunger_after - 6, 0), "hungerAfter": hunger_after,
        "saturationBefore": 0, "saturationAfter": 1.0, "consumed": True,
    }
    return {"state": "settled", "output": {"action": "eat_food", "result": {"eating": eating, "status": "succeeded"}}}


def _failed(code: str) -> dict[str, Any]:
    return {"state": "settled", "output": {"result": {"status": "failed", "error": f"[{code}] stopped"}}}


def _run_call(
    tmp_path,
    tool_name: str,
    args: dict[str, Any],
    result: dict[str, Any],
    *,
    carried: dict[str, int] | None = None,
    bites: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[Any], list[str], list[str]]:
    """Run one player turn with one model call; return log records, results the model saw, foods eaten by the
    model's call, and foods eaten by code."""
    import json

    ran: list[str] = []
    code_bites: list[str] = []
    seen: list[Any] = []
    queued = list(bites or [])

    def eat_food(food_name: str, rationale: str = "", **kwargs: Any) -> dict[str, Any]:
        ran.append(food_name)
        return result

    def smelt_item(item_name: str, fuel_item_name: str = "", rationale: str = "", **kwargs: Any) -> dict[str, Any]:
        ran.append(item_name)
        return result

    async def eat_more(food_name: str, *, rationale: str = "") -> dict[str, Any]:
        code_bites.append(food_name)
        return queued.pop(0) if queued else _failed("EAT_FOOD_MISSING")

    class _Llm(FakeLlm):
        async def generate_content_async(self, llm_request, stream: bool = False):
            for c in llm_request.contents or []:
                seen.extend(p.function_response.response for p in c.parts or [] if p.function_response is not None)
            async for r in super().generate_content_async(llm_request, stream=stream):
                yield r

    role = Role(role="Miner-Smith", bot="WillSmith", port=25576, instructions="You are WillSmith.",
                tools=frozenset({"eat_food", "smelt_item"}))
    logger = RunLogger(tmp_path / "run.jsonl")
    agent = create_player_agent(
        role,
        model=_Llm(responses=[FakeLlm.tool_call_response(tool_name, args), FakeLlm.text_response("ok")]),
        tools=[eat_food, smelt_item],
        guards=make_player_guards(role, logger),
        logger=logger,
        carried_fn=lambda: carried,
        eat_food=eat_more,
    )

    async def read_events(*, response_format: str, rationale: str) -> dict[str, Any]:
        return {"events": []}

    async def read_status(*, response_format: str, rationale: str) -> dict[str, Any]:
        return {"situation": {"vitals": {"health": 20, "food": 20}}}

    asyncio.run(PlayerLoop(role, agent, read_events, read_status, logger=logger).run_turn(1))
    logger.close()
    records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    return records, seen, ran, code_bites


def test_code_keeps_eating_to_a_full_bar(tmp_path):
    """Scenario "One bite is not enough" (player-agents requirement "Eating continues to a full bar")."""
    args = {"food_name": "cooked_mutton", "rationale": "Eat to heal"}
    records, seen, ran, bites = _run_call(
        tmp_path, "eat_food", args, _eaten("cooked_mutton", 14, 4),
        bites=[_eaten("cooked_mutton", 17, 3), _eaten("cooked_mutton", 20, 2)],
    )
    assert ran == ["cooked_mutton"] and bites == ["cooked_mutton", "cooked_mutton"]
    by_code = [r for r in records if r.get("by_code")]
    assert [r["type"] for r in by_code] == ["tool_call", "tool_result"] * 2
    assert all(r["args"]["rationale"] == "eat to a full food bar" for r in by_code if r["type"] == "tool_call")
    assert "food is now 20" in seen[0]["rules"]


@pytest.mark.parametrize(
    ("first", "bites", "expected"),
    [
        (_eaten("bread", 10, 0), [], 0),  # the model ate the last one
        (_eaten("bread", 10, 2), [_eaten("bread", 13, 1), _eaten("bread", 16, 0)], 2),  # runs out at 16
        (_eaten("bread", 10, 5), [_failed("ACTION_BUSY")], 1),  # a bite fails
        (_eaten("bread", 19, 5), [], 0),  # already full enough
        ({"state": "pending", "actionId": "a1"}, [], 0),  # the model's bite has not settled
        (_failed("EAT_FOOD_MISSING"), [], 0),
    ],
    ids=["last_item", "runs_out", "bite_fails", "already_18", "pending", "failed"],
)
def test_code_bites_stop(tmp_path, first: dict[str, Any], bites: list[dict[str, Any]], expected: int):
    """Scenario "Food runs out", plus a failed bite, a full bar and a pending result."""
    _, seen, _, eaten = _run_call(tmp_path, "eat_food", {"food_name": "bread", "rationale": "Eat"}, first, bites=bites)
    assert len(eaten) == expected
    # Only bites that went down are reported to the model.
    assert ("code ate" in str(seen[0].get("rules", ""))) == (expected == 2)


def test_code_bites_stop_at_ten(tmp_path):
    _, _, _, eaten = _run_call(
        tmp_path, "eat_food", {"food_name": "dried_kelp", "rationale": "Eat"}, _eaten("dried_kelp", 2, 40),
        bites=[_eaten("dried_kelp", 3, 39 - i) for i in range(20)],
    )
    assert len(eaten) == 10


def test_cooked_food_is_eaten_first(tmp_path):
    """Scenario "Raw mutton while carrying cooked mutton" (player-agents requirement "Cooked food is eaten first")."""
    args = {"food_name": "minecraft:mutton", "rationale": "Eat"}
    records, seen, ran, _ = _run_call(
        tmp_path, "eat_food", args, _eaten("cooked_mutton", 20, 1), carried={"mutton": 3, "cooked_mutton": 2},
    )
    assert ran == ["cooked_mutton"]
    call = next(r for r in records if r["type"] == "tool_call")
    assert call["args"]["food_name"] == "cooked_mutton" and call["requested_food"] == "mutton"
    assert "cooked_mutton instead of mutton" in seen[0]["rules"]


@pytest.mark.parametrize("carried", [{"mutton": 3}, None], ids=["only_raw", "unknown_inventory"])
def test_raw_food_is_eaten_when_nothing_cooked_is_known(tmp_path, carried: dict[str, int] | None):
    """Scenario "Only raw food carried" (player-agents requirement "Cooked food is eaten first")."""
    records, _, ran, _ = _run_call(
        tmp_path, "eat_food", {"food_name": "mutton", "rationale": "Eat"}, _eaten("mutton", 20, 2), carried=carried,
    )
    assert ran == ["mutton"]
    assert "requested_food" not in next(r for r in records if r["type"] == "tool_call")


def test_out_of_food_says_to_ask_the_pearls_navigator(tmp_path):
    """Scenario "Out of food" (player-agents requirement "Hints after failed eating and smelting")."""
    _, seen, _, _ = _run_call(tmp_path, "eat_food", {"food_name": "bread", "rationale": "Eat"}, _failed("EAT_FOOD_MISSING"))
    assert "ask Vihreakuula" in seen[0]["rules"] and "cooked food in chat" in seen[0]["rules"]


def test_out_of_fuel_says_to_mine_coal(tmp_path):
    """Scenario "Out of fuel" (player-agents requirement "Hints after failed eating and smelting")."""
    args = {"item_name": "raw_iron", "fuel_item_name": "oak_log", "count": 21, "rationale": "Smelt iron"}
    _, seen, _, _ = _run_call(tmp_path, "smelt_item", args, _failed("SMELT_FUEL_MISSING"))
    assert "mine coal_ore nearby" in seen[0]["rules"] and "any pickaxe" in seen[0]["rules"]
