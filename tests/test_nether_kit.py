"""Nether kits: crafts lowered to the carried ingots, and the portal check (task 7.1r, design decision 17 use 5)."""

import asyncio
import json
from typing import Any

import pytest

from mcteam.fakes import FakeLlm
from mcteam.game_rules import GameRules, Ingredient, Recipe
from mcteam.guards import make_player_guards
from mcteam.log import RunLogger
from mcteam.player import NETHER_KIT_CAP_S, PlayerLoop, create_player_agent, missing_kit
from mcteam.roles import Role

IRON = Ingredient("iron_ingot", frozenset({"iron_ingot"}))
STICK = Ingredient("stick", frozenset({"stick"}))
PLANKS = Ingredient("planks (any kind)", frozenset({"oak_planks", "acacia_planks"}))
RULES = GameRules(
    recipes={
        "iron_chestplate": Recipe(1, ((IRON, 8),)),
        "iron_sword": Recipe(1, ((IRON, 2), (STICK, 1))),
        "shield": Recipe(1, ((PLANKS, 6), (IRON, 1))),
        "stone_pickaxe": Recipe(1, ((Ingredient("cobblestone", frozenset({"cobblestone"})), 3), (STICK, 2))),
    },
    planks=frozenset({"oak_planks", "acacia_planks"}),
)
FULL_KIT = {"golden_boots": 1, "iron_chestplate": 1, "shield": 1, "iron_sword": 1}


def _run_call(
    tmp_path, tool_name: str, args: dict[str, Any], carried: dict[str, int] | None, *,
    role_name: str = "Portal-Nether", elapsed: float | None = 15 * 60,
) -> tuple[list[dict[str, Any]], list[Any], list[dict[str, Any]]]:
    """Run one model turn that makes one tool call; return the log records, what the model saw and what ran."""
    ran: list[dict[str, Any]] = []
    seen: list[Any] = []

    def craft_item(items: list[Any], rationale: str = "") -> dict[str, Any]:
        ran.append({"items": items})
        return {"state": "settled", "output": {"result": {"status": "succeeded"}}}

    def enter_nether_portal(rationale: str = "") -> dict[str, Any]:
        ran.append({})
        return {"state": "settled", "output": {"result": {"status": "succeeded"}}}

    tool = {"craft_item": craft_item, "enter_nether_portal": enter_nether_portal}[tool_name]

    class _Llm(FakeLlm):
        async def generate_content_async(self, llm_request, stream: bool = False):
            for c in llm_request.contents or []:
                seen.extend(p.function_response.response for p in c.parts or [] if p.function_response is not None)
            async for r in super().generate_content_async(llm_request, stream=stream):
                yield r

    role = Role(role=role_name, bot="Fireboy", port=25575, instructions="You are Fireboy.", tools=frozenset({tool_name}))
    logger = RunLogger(tmp_path / "run.jsonl")
    agent = create_player_agent(
        role,
        model=_Llm(responses=[FakeLlm.tool_call_response(tool_name, {**args, "rationale": "test"}), FakeLlm.text_response("ok")]),
        tools=[tool], guards=make_player_guards(role, logger), logger=logger, rules=RULES,
        carried_fn=lambda: carried, elapsed_fn=lambda: elapsed,
    )

    async def read_events(*, response_format: str, rationale: str) -> dict[str, Any]:
        return {"events": []}

    async def read_status(*, response_format: str, rationale: str) -> dict[str, Any]:
        return {"situation": {"vitals": {"health": 20, "food": 20}}}

    asyncio.run(PlayerLoop(role, agent, read_events, read_status, logger=logger).run_turn(1))
    logger.close()
    return [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()], seen, ran


def _items(*pairs: tuple[str, int]) -> list[dict[str, Any]]:
    return [{"item_name": name, "count": n} for name, n in pairs]


@pytest.mark.parametrize(
    ("asked", "carried", "expected"),
    [
        # Scenario "Batch that fits": 3 shields and 3 chestplates take 27 of 40 ingots.
        ([("shield", 3), ("iron_chestplate", 3)], {"iron_ingot": 40}, [("shield", 3), ("iron_chestplate", 3)]),
        # Scenario "Batch beyond the carried ingots": in the order given.
        ([("iron_chestplate", 3), ("iron_sword", 3)], {"iron_ingot": 20}, [("iron_chestplate", 2), ("iron_sword", 2)]),
        ([("iron_chestplate", 1)], {}, [("iron_chestplate", 0)]),
        # Items without scarce ingredients, or unknown to the rules, are left alone.
        ([("stone_pickaxe", 1), ("bucket", 1)], {}, [("stone_pickaxe", 1), ("bucket", 1)]),
    ],
)
def test_affordable(asked, carried, expected):
    assert RULES.affordable(asked, carried) == expected


def test_affordable_unknown_inventory():
    assert RULES.affordable([("iron_chestplate", 3)], None) is None


def test_batch_beyond_the_carried_ingots_is_lowered(tmp_path):
    """Scenario "Batch beyond the carried ingots" (requirement "Crafts are lowered to what the player can make")."""
    asked = _items(("iron_chestplate", 3), ("iron_sword", 3))
    records, seen, ran = _run_call(tmp_path, "craft_item", {"items": asked}, {"iron_ingot": 20})
    assert ran[0]["items"] == _items(("iron_chestplate", 2), ("iron_sword", 2))
    call = next(r for r in records if r["type"] == "tool_call")
    assert call["requested_items"] == asked
    assert "lowered" in json.dumps(seen)


@pytest.mark.parametrize(
    ("asked", "carried"),
    [
        (_items(("shield", 3), ("iron_chestplate", 3)), {"iron_ingot": 40}),  # Scenario "Batch that fits"
        (_items(("iron_chestplate", 1)), {}),  # Scenario "Nothing affordable": the craft error explains it
        (_items(("iron_chestplate", 3)), None),  # unknown inventory
    ],
)
def test_craft_goes_through_unchanged(tmp_path, asked, carried):
    records, _, ran = _run_call(tmp_path, "craft_item", {"items": asked}, carried)
    assert ran[0]["items"] == asked
    assert "requested_items" not in next(r for r in records if r["type"] == "tool_call")


def test_craft_error_names_the_shortfall():
    """Scenario "Craft error names the shortfall"."""
    text = RULES.craft_error([("iron_chestplate", 3)], {"iron_ingot": 20})
    assert text is not None and text.endswith("You are missing: 4 iron_ingot (you carry 20).")


def test_missing_kit():
    assert missing_kit(None) is None
    assert missing_kit(FULL_KIT) == []
    assert missing_kit({"diamond_chestplate": 1, "netherite_sword": 1}) == ["gold_boots", "shield"]


def test_portal_nether_without_a_kit_is_refused(tmp_path):
    """Scenario "Portal-Nether without a kit" (requirement "No Nether without a kit before minute 22")."""
    records, seen, ran = _run_call(tmp_path, "enter_nether_portal", {}, {"iron_pickaxe": 1, "flint_and_steel": 1})
    assert ran == []
    refusal = next(r for r in records if r["type"] == "refusal")
    assert refusal["reason"] == "nether_kit"
    for item in ("gold_boots", "iron_chestplate", "shield", "iron_sword", "wait at the portal"):
        assert item in refusal["detail"]
    assert "nether_kit" not in json.dumps(seen) and "wait at the portal" in json.dumps(seen)


def test_miner_smith_is_told_to_craft_its_own():
    from mcteam.player import nether_kit_refusal

    assert "craft them yourself" in nether_kit_refusal("Miner-Smith", ["shield"]).lower()


@pytest.mark.parametrize(
    ("carried", "elapsed"),
    [
        (FULL_KIT, 15 * 60),  # Scenario "Kit complete": worn items are in the inventory, like carried ones
        ({}, NETHER_KIT_CAP_S),  # Scenario "Time cap"
        (None, 15 * 60),  # Scenario "Unknown inventory"
        ({}, None),  # no run clock, as in unit tests of other features
    ],
)
def test_portal_goes_through(tmp_path, carried, elapsed):
    records, _, ran = _run_call(tmp_path, "enter_nether_portal", {}, carried, elapsed=elapsed)
    assert len(ran) == 1
    assert not any(r["type"] == "refusal" for r in records)


def test_worn_kit_counts_as_carried():
    """mine-ai-mcp lists worn armor and the off-hand as inventory stacks, and carried_items keeps every slot."""
    from mcteam.context import carried_items

    stacks = [
        {"slot": 6, "location": "torso", "name": "iron_chestplate", "count": 1},
        {"slot": 8, "location": "feet", "name": "golden_boots", "count": 1},
        {"slot": 45, "location": "off-hand", "name": "shield", "count": 1},
        {"slot": 36, "location": "hotbar", "name": "iron_sword", "count": 1},
    ]
    assert missing_kit(carried_items({"situation": {"inventory": {"stacks": stacks}}})) == []
