"""Tests for the game-rule lookup, its hints, crafting errors and refusals (tasks 7.1c, 7.1d)."""

import asyncio
import json
import zipfile
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mcteam.context import carried_items
from mcteam.fakes import FakeLlm
from mcteam.game_rules import GameRules, RuleHints, jar_path
from mcteam.guards import make_player_guards
from mcteam.log import RunLogger
from mcteam.player import PlayerLoop, _requested_crafts, create_player_agent
from mcteam.roles import Role


def _shaped(result: str, pattern: list[str], key: dict[str, Any], count: int = 1) -> dict[str, Any]:
    return {
        "type": "minecraft:crafting_shaped", "pattern": pattern, "key": key,
        "result": {"id": f"minecraft:{result}", "count": count},
    }


def _loot(*items: str, nested: str | None = None) -> dict[str, Any]:
    entries: list[dict[str, Any]] = [{"type": "minecraft:item", "name": f"minecraft:{i}"} for i in items]
    if nested:
        entries.append({"type": "minecraft:alternatives", "children": [{"type": "minecraft:loot_table", "value": nested}]})
    return {"type": "minecraft:entity", "pools": [{"rolls": 1, "entries": entries}]}


# Small stand-ins in the jar's format, written for this test.
DATA: dict[str, Any] = {
    "tags/item/planks": {"values": ["minecraft:oak_planks", "minecraft:pale_oak_planks"]},
    "tags/item/wooden_tool_materials": {"values": ["#minecraft:planks"]},
    "tags/item/oak_logs": {"values": ["minecraft:oak_log", "minecraft:oak_wood"]},
    "tags/item/logs": {"values": ["#minecraft:oak_logs", "minecraft:pale_oak_log"]},
    "tags/item/stone_crafting_materials": {"values": ["minecraft:cobblestone", "minecraft:blackstone"]},
    "tags/block/needs_stone_tool": {"values": ["minecraft:iron_ore"]},
    "tags/block/needs_iron_tool": {"values": ["minecraft:diamond_ore"]},
    "tags/block/needs_diamond_tool": {"values": ["minecraft:obsidian"]},
    "tags/block/base_stone_overworld": {"values": ["minecraft:stone"]},
    "tags/block/coal_ores": {"values": ["minecraft:coal_ore"]},
    "tags/block/mineable/pickaxe": {
        "values": ["minecraft:iron_ore", "minecraft:diamond_ore", "minecraft:obsidian", "minecraft:coal_ore", "minecraft:stone",
                   "minecraft:rail"]
    },
    "recipe/furnace": _shaped("furnace", ["###", "# #", "###"], {"#": "#minecraft:stone_crafting_materials"}),
    "recipe/shield": _shaped(
        "shield", ["WoW", "WWW", " W "], {"W": "#minecraft:wooden_tool_materials", "o": "minecraft:iron_ingot"}
    ),
    "recipe/shears": _shaped("shears", [" #", "# "], {"#": "minecraft:iron_ingot"}),
    "recipe/stick": _shaped("stick", ["#", "#"], {"#": "#minecraft:planks"}, count=4),
    "recipe/bow": _shaped("bow", [" #X", "# X", " #X"], {"#": "minecraft:stick", "X": "minecraft:string"}),
    "recipe/oak_planks": {
        "type": "minecraft:crafting_shapeless", "ingredients": ["#minecraft:oak_logs"],
        "result": {"id": "minecraft:oak_planks", "count": 4},
    },
    "recipe/oak_door": _shaped("oak_door", ["##", "##", "##"], {"#": "minecraft:oak_planks"}, count=3),
    "recipe/campfire": _shaped("campfire", ["###"], {"#": "#minecraft:logs"}),
    "recipe/diamond": {
        "type": "minecraft:crafting_shapeless", "ingredients": ["minecraft:diamond_block"],
        "result": {"id": "minecraft:diamond", "count": 9},
    },
    "recipe/iron_ingot_from_smelting_iron_ore": {
        "type": "minecraft:smelting", "ingredient": "minecraft:iron_ore", "result": {"id": "minecraft:iron_ingot"},
    },
    "recipe/iron_ingot_from_smelting_raw_iron": {
        "type": "minecraft:smelting", "ingredient": "minecraft:raw_iron", "result": {"id": "minecraft:iron_ingot"},
    },
    "recipe/iron_ingot_from_nuggets": _shaped("iron_ingot", ["###", "###", "###"], {"#": "minecraft:iron_nugget"}),
    "recipe/iron_nugget": {
        "type": "minecraft:crafting_shapeless", "ingredients": ["minecraft:iron_ingot"],
        "result": {"id": "minecraft:iron_nugget", "count": 9},
    },
    "recipe/iron_nugget_from_smelting": {
        "type": "minecraft:smelting", "ingredient": ["minecraft:iron_pickaxe", "minecraft:iron_axe"],
        "result": {"id": "minecraft:iron_nugget"},
    },
    "recipe/dye_red_wool": {
        "type": "minecraft:crafting_shapeless",
        "ingredients": ["minecraft:red_dye", [f"minecraft:{c}_wool" for c in ("black", "blue", "brown", "cyan")]],
        "result": {"id": "minecraft:red_wool"},
    },
    "recipe/piston": _shaped("piston", ["TTT", "#X#", "#R#"], {
        "T": "#minecraft:planks", "#": "minecraft:cobblestone", "X": "minecraft:iron_ingot", "R": "minecraft:redstone",
    }),
    "loot_table/entities/spider": _loot("string", "spider_eye"),
    "loot_table/entities/sheep": _loot("mutton", nested="minecraft:entities/sheep/white"),
    "loot_table/entities/sheep/white": _loot("white_wool"),
    "loot_table/entities/skeleton": _loot("bone"),
    "loot_table/entities/guardian": _loot("prismarine_shard", nested="minecraft:gameplay/fishing/fish"),
    "loot_table/chests/simple_dungeon": _loot("never_read"),
}


@pytest.fixture
def rules(tmp_path: Path) -> GameRules:
    jar = tmp_path / "server.jar"
    with zipfile.ZipFile(jar, "w") as archive:
        for name, content in DATA.items():
            archive.writestr(f"data/minecraft/{name}.json", json.dumps(content))
    return GameRules.load(jar)


def test_rule_lines_cover_crafting_smelting_drops_and_tools(rules: GameRules):
    assert rules.line("furnace") == "furnace: 8 cobblestone or blackstone"
    assert rules.line("shield") == "shield: 6 planks (any kind) + 1 iron_ingot"
    assert rules.line("iron_ingot") == "iron_ingot: smelt raw_iron"
    assert rules.line("string") == "string: dropped by spider"
    assert rules.line("obsidian") == "obsidian: needs a diamond or netherite pickaxe"
    # Not the useless "9 from a diamond block".
    assert rules.line("diamond") == "diamond: mine diamond_ore with an iron, diamond or netherite pickaxe"
    assert rules.line("coal") == "coal: mine coal_ore with any pickaxe"
    assert rules.line("dirt") is None
    # Not "smelt iron_pickaxe", and not one wool colour.
    assert rules.line("iron_nugget") == "iron_nugget: 1 iron_ingot (makes 9)"
    assert rules.line("red_wool") == "red_wool: 1 red_dye + 1 wool (any kind)"


def test_chest_loot_is_never_read(rules: GameRules):
    assert all("never_read" not in items for items in rules.drops.values())


def test_missing_or_broken_jar_gives_empty_rules(tmp_path: Path):
    broken = tmp_path / "broken.jar"
    broken.write_bytes(b"not a zip")
    for empty in (GameRules.load(tmp_path / "none.jar"), GameRules.load(broken)):
        assert not empty
        assert RuleHints(empty).for_call({"rationale": "craft a furnace"}) == []
        assert empty.refuse_drop("sheep", "string") is None
        assert empty.refuse_block("obsidian", {}) is None


def test_hint_from_rationale_is_limited_and_not_repeated_for_five_minutes(rules: GameRules):
    now = [0.0]
    hints = RuleHints(rules, clock=lambda: now[0])
    clay = {"block_name": "clay", "rationale": "Need clay to craft a furnace for smelting"}
    assert hints.for_call(clay) == ["furnace: 8 cobblestone or blackstone"]
    now[0] = 299.0
    assert hints.for_call(clay) == []
    now[0] = 300.0
    assert len(hints.for_call(clay)) == 1
    assert len(hints.for_call({"rationale": "shield, shears, bow, iron ingots and string"})) == 3


def test_hint_ignores_item_names_used_as_plain_words(rules: GameRules):
    rules.recipes["ladder"] = rules.recipes["respawn_anchor"] = rules.recipes["furnace"]
    text = {"rationale": "Mine for the team's tool ladder; beds are our respawn anchors; check the world clock"}
    assert RuleHints(rules).for_call(text) == []
    assert len(RuleHints(rules).for_call({"item_name": "ladder", "rationale": "climb out"})) == 1


def test_craft_error_names_what_is_missing(rules: GameRules):
    text = rules.craft_error([("shield", 1)], {"oak_planks": 4, "pale_oak_planks": 2})
    assert text is not None and text.endswith("You are missing: 1 iron_ingot (you carry 0).")
    text = rules.craft_error([("shears", 1)], {"stick": 3})
    assert text is not None and text.endswith("You are missing: 2 iron_ingot (you carry 0).")


def test_craft_error_counts_wood_in_logs_of_any_kind(rules: GameRules):
    # 3 sticks take 2 planks, which take 1 log: one carried log of another kind is enough.
    assert rules.craft_error([("bow", 1)], {"string": 3, "pale_oak_log": 1}) is None
    text = rules.craft_error([("bow", 1)], {"string": 3})
    assert text is not None and text.endswith("You are missing: 1 log of any kind.")
    text = rules.craft_error([("bow", 1)], {"string": 3, "stick": 3}, needs_table=True)
    assert text is not None and "crafting table" in text


def test_recipes_for_one_wood_do_not_accept_other_woods(rules: GameRules):
    # Live run 2026-12-17: 2 oak and 6 other logs can't make 32 oak planks.
    text = rules.craft_error([("oak_planks", 32)], {"oak_log": 2, "pale_oak_log": 6})
    assert text == "Not crafted. oak_planks x32 = 8 oak_log or oak_wood. You are missing: 6 oak_log or oak_wood."
    assert rules.line("oak_door") == "oak_door: 6 oak_planks (makes 3)"
    # Oak planks may come from carried oak logs, so the original error is kept.
    assert rules.craft_error([("oak_door", 1)], {"pale_oak_planks": 6}) is None
    assert rules.line("campfire") == "campfire: 3 logs (any kind)"
    text = rules.craft_error([("campfire", 1)], {"pale_oak_log": 2})
    assert text is not None and text.endswith("You are missing: 1 log of any kind.")


def test_craft_error_unknown_item_or_inventory_keeps_original(rules: GameRules):
    assert rules.craft_error([("bed", 1)], {}) is None
    assert rules.craft_error([("shield", 1)], None) is None


def test_craft_error_counts_each_carried_item_once(rules: GameRules):
    carried = {"cobblestone": 5, "iron_ingot": 1, "redstone": 1, "oak_planks": 3}
    for batch in ([("furnace", 1), ("piston", 1)], [("piston", 1), ("furnace", 1)]):
        text = rules.craft_error(batch, carried)
        assert text is not None and text.endswith("You are missing: 7 cobblestone or blackstone.")
    # The door takes all 6 oak planks, so none are left for the shield.
    text = rules.craft_error([("shield", 1), ("oak_door", 1)], {"oak_planks": 6, "iron_ingot": 1})
    assert text is not None and text.endswith("You are missing: 2 logs of any kind.")
    assert carried["cobblestone"] == 5


def test_explained_craft_is_not_repeated_for_a_prefixed_name(rules: GameRules):
    args = {"items": [{"item_name": "minecraft:shield"}]}
    assert RuleHints(rules).for_call(args, skip=["minecraft:shield"]) == []


def test_craft_error_sends_ingots_to_smelting_not_nuggets(rules: GameRules):
    text = rules.craft_error([("iron_ingot", 3)], {"raw_iron": 3})
    assert text == "Not crafted. iron_ingot: smelt raw_iron. Use smelt_item."


def test_hint_from_rationale_knows_diamonds_and_raw_ores(rules: GameRules):
    for text, item in (("Mine down for diamonds", "diamond"), ("Collect raw iron to smelt", "raw_iron")):
        assert RuleHints(rules).for_call({"rationale": text}) == [rules.line(item)]
    assert RuleHints(rules).for_call({"rationale": "Bring iron to WillSmith"}) == []


@pytest.mark.parametrize("items", [1, True, "shield", {"item_name": "shield"}, [1], [{"item_name": "shield", "count": "two"}]])
def test_mistyped_items_do_not_crash(rules: GameRules, items: Any):
    args = {"items": items, "rationale": "craft a furnace"}
    assert rules.line("furnace") in RuleHints(rules).for_call(args)
    assert all(count == 1 for _, count in _requested_crafts({"error": "x"}, args))


@pytest.mark.skipif(not jar_path(Path(".")).exists(), reason="needs the server jar from prepare-world")
def test_ingot_and_ore_rules_on_the_real_jar():
    real = GameRules.load(jar_path(Path(".")))
    assert real.refuse_block("deepslate_coal_ore", {}) and real.refuse_block("netherrack", {})
    assert len(real.stone_blocks) == 13 and real.stone_blocks <= real.pickaxe_blocks
    assert real.refuse_block("rail", {}) is None and real.refuse_block("lantern", {}) is None
    for metal in ("iron", "gold"):
        text = real.craft_error([(f"{metal}_ingot", 1)], {})
        assert text == f"Not crafted. {metal}_ingot: smelt raw_{metal}. Use smelt_item."
    dye = real.craft_error([("lime_dye", 1)], {})
    assert dye is not None and "green_dye" in dye  # also smeltable, but not from an ore
    for item in ("diamond", "raw_iron", "raw_gold", "raw_copper"):
        assert RuleHints(real).for_call({"rationale": f"Mine {item}"}) == [real.line(item)]
    assert real.refuse_drop("sheep", "ender pearl") is not None
    assert real.line("iron_nugget") == "iron_nugget: 1 iron_ingot (makes 9)"
    assert "wool (any kind)" in (real.line("red_wool") or "") and "black_wool" not in (real.line("red_wool") or "")
    text = real.craft_error([("furnace", 1), ("piston", 1)], {"cobblestone": 5, "iron_ingot": 1, "redstone": 1, "oak_log": 1})
    assert text is not None and text.endswith("You are missing: 7 cobblestone or blackstone or cobbled_deepslate.")


def test_refuse_drop_reads_names_like_the_game_host(rules: GameRules):
    assert rules.refuse_drop("sheep", "Spider Eye") == rules.refuse_drop("sheep", "spider_eye") is not None
    assert rules.refuse_drop("spider", "spider-eye") is None


def test_refuse_drop_only_when_another_mob_is_the_source(rules: GameRules):
    assert rules.refuse_drop("sheep", "string") == "sheep never drops string; it is dropped by spider"
    assert rules.refuse_drop("sheep", "white_wool") is None  # from its colour table
    assert rules.refuse_drop("skeleton", "bow") is None  # worn gear is in no table
    assert rules.refuse_drop("dragonfly", "string") is None
    assert rules.refuse_drop("guardian", "string") is None  # its table points elsewhere


def test_refuse_block_needs_a_good_enough_pickaxe(rules: GameRules):
    refusal = rules.refuse_block("obsidian", {"iron_pickaxe": 1})
    assert refusal is not None and "needs a diamond or netherite pickaxe" in refusal
    assert rules.refuse_block("obsidian", {"diamond_pickaxe": 1}) is None
    assert rules.refuse_block("obsidian", None) is None


def test_refuse_block_sends_a_player_without_a_pickaxe_to_craft_one(rules: GameRules):
    for block in ("stone", "minecraft:coal_ore", "cobblestone"):
        refusal = rules.refuse_block(block, {"oak_log": 8})
        assert refusal is not None and "Craft a wooden_pickaxe first" in refusal
    ore = rules.refuse_block("obsidian", {})
    assert ore is not None and "needs a diamond or netherite pickaxe" in ore and "Craft a wooden_pickaxe first" in ore
    assert "wooden_pickaxe" not in (rules.refuse_block("obsidian", {"iron_pickaxe": 1}) or "")
    for pickaxe in ("wooden_pickaxe", "golden_pickaxe"):
        assert rules.refuse_block("stone", {pickaxe: 1}) is None
    assert rules.refuse_block("stone", None) is None
    assert rules.refuse_block("rail", {}) is None  # drops without a pickaxe
    assert rules.refuse_block("dirt", {}) is None


def test_carried_items_tells_empty_from_unknown():
    stacks = [{"name": "oak_log", "count": 3}, {"name": "oak_log", "count": 2}]
    assert carried_items({"situation": {"inventory": {"stacks": stacks}}}) == Counter(oak_log=5)
    assert carried_items({"situation": {"inventory": {"stacks": []}}}) == Counter()
    assert carried_items({"situation": {"vitals": {"health": 20}}}) is None
    assert carried_items(None) is None
    for unreadable in ("diamond_pickaxe x1", {}, {"stacks": "diamond_pickaxe"}):
        assert carried_items({"situation": {"inventory": unreadable}}) is None


def _smith() -> Role:
    tools = frozenset({"collect_block", "collect_mob_drop", "craft_item", "wait_for_action"})
    return Role("Miner-Smith", "WillSmith", 25576, "Craft.", tools)


def test_guards_refuse_impossible_collection_and_log_the_reason(tmp_path: Path, rules: GameRules):
    logger = RunLogger(tmp_path / "run.jsonl")
    guards = make_player_guards(_smith(), logger, rules=rules, carried_fn=lambda: {"iron_pickaxe": 1})

    def call(name: str, **args: Any) -> Any:
        guards.reset_response()
        return guards.before_tool_callback(
            SimpleNamespace(name=name), {"rationale": "why", **args}, SimpleNamespace(function_call_id="c")
        )

    assert "spider" in call("collect_mob_drop", mob_name="sheep", drop_name="string")["error"]
    assert "diamond" in call("collect_block", block_name="obsidian")["error"]
    assert call("collect_mob_drop", mob_name="sheep", drop_name="white_wool") is None
    assert call("collect_block", block_name="iron_ore") is None
    logger.close()
    recs = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    assert [r["reason"] for r in recs if r["type"] == "refusal"] == ["impossible_source", "tool_tier"]


@pytest.mark.parametrize(
    ("tool", "tool_args"),
    [("craft_item", {"items": [{"item_name": "shield", "count": 1}]}), ("wait_for_action", {"action_id": "act-1"})],
)
def test_model_sees_clear_error_while_log_keeps_the_original(
    tmp_path: Path, rules: GameRules, tool: str, tool_args: dict[str, Any]
):
    original = "[CRAFT_PLAN_UNAVAILABLE] could not produce concrete plans for: shield."
    raw = {
        "isError": True,
        "content": [{"type": "text", "text": original}],
        "structuredContent": {"response": {"format": "json", "data": {"state": "settled", "output": {
            "action": "craft_item",
            "result": {"craft": {"items": [{"item": "shield", "requested": 1}]}, "status": "failed", "error": original},
        }}}},
    }

    def craft_item(items: list[dict[str, Any]], rationale: str = "", **kwargs: Any) -> dict[str, Any]:
        return raw

    def wait_for_action(action_id: str, rationale: str = "", **kwargs: Any) -> dict[str, Any]:
        return raw

    seen: list[Any] = []

    class _Llm(FakeLlm):
        async def generate_content_async(self, llm_request, stream: bool = False):
            for c in llm_request.contents or []:
                seen.extend(p.function_response.response for p in c.parts or [] if p.function_response is not None)
            async for r in super().generate_content_async(llm_request, stream=stream):
                yield r

    role, logger = _smith(), RunLogger(tmp_path / "run.jsonl")
    args = {**tool_args, "rationale": "Shield first, then a furnace"}
    agent = create_player_agent(
        role,
        model=_Llm(responses=[FakeLlm.tool_call_response(tool, args), FakeLlm.text_response("ok")]),
        tools=[craft_item, wait_for_action],
        guards=make_player_guards(role, logger),
        logger=logger,
        rules=rules,
        carried_fn=lambda: {"oak_planks": 6},
    )

    async def read_events(*, response_format: str, rationale: str) -> dict[str, Any]:
        return {"events": []}

    async def read_status(*, response_format: str, rationale: str) -> dict[str, Any]:
        return {"situation": {"vitals": {"health": 20, "food": 20}}}

    asyncio.run(PlayerLoop(role, agent, read_events, read_status, logger=logger).run_turn(1))
    logger.close()

    assert seen[0]["error"].endswith("You are missing: 1 iron_ingot (you carry 0).")
    assert seen[0]["rules"] == "furnace: 8 cobblestone or blackstone"
    recs = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    result = next(r for r in recs if r["type"] == "tool_result")
    assert result["error"] == "CRAFT_PLAN_UNAVAILABLE"
    assert result["result"]["content"][0]["text"] == original
    assert result["rules_shown"] == ["furnace: 8 cobblestone or blackstone"]


@pytest.mark.parametrize(
    ("dimension", "extra", "mined"),
    [
        ("overworld", {}, "stone"),
        ("minecraft:overworld", {}, "stone"),
        ("the_nether", {}, "cobblestone"),
        (None, {}, "cobblestone"),
        ("overworld", {"x": 1, "y": 64, "z": 2}, "cobblestone"),
    ],
)
def test_cobblestone_request_mines_stone_in_the_overworld(
    tmp_path: Path, dimension: str | None, extra: dict[str, int], mined: str
):
    args = {"block_name": "minecraft:cobblestone" if not extra else "cobblestone", "rationale": "For tools", **extra}
    ran, call, seen = _run_collect(tmp_path, args, dimension)
    assert [name.removeprefix("minecraft:") for name in ran] == [mined]
    assert call["args"]["block_name"] == ran[0]
    if mined == "stone":
        assert call["requested_block"] == "cobblestone"
        assert "drops cobblestone" in seen[0]["rules"]
    else:
        assert "requested_block" not in call
        assert "rules" not in seen[0]


@pytest.mark.parametrize(
    ("asked", "mined"),
    [
        ("raw_iron", "iron_ore"), ("minecraft:raw_gold", "gold_ore"), ("raw_copper", "copper_ore"),
        ("diamond", "diamond_ore"), ("coal", "coal_ore"), ("lapis_lazuli", "lapis_ore"),
        ("redstone", "redstone_ore"), ("emerald", "emerald_ore"), ("flint", "gravel"),
    ],
)
def test_item_name_mines_the_block_that_drops_it(tmp_path: Path, asked: str, mined: str):
    ran, call, seen = _run_collect(tmp_path, {"block_name": asked, "rationale": "For tools"}, "the_nether")
    assert ran == [mined]
    assert call["args"]["block_name"] == mined
    item = asked.removeprefix("minecraft:")
    assert call["requested_block"] == item
    assert f"mines {mined}" in seen[0]["rules"] and f"drops {item}" in seen[0]["rules"]


@pytest.mark.parametrize(
    "args",
    [{"block_name": "iron_ore"}, {"block_name": "gravel"}, {"block_name": "diamond_ore"},
     {"block_name": "raw_iron", "x": 1, "y": 12, "z": 2}],
)
def test_block_names_and_exact_cells_are_not_swapped(tmp_path: Path, args: dict[str, Any]):
    ran, call, seen = _run_collect(tmp_path, {**args, "rationale": "For tools"}, "overworld")
    assert ran == [args["block_name"]]
    assert "requested_block" not in call
    assert "rules" not in seen[0]


def _found(name: str, distance: float | None, *, level: int | None = None) -> dict[str, Any]:
    """A view_blocks find result with at most one block of `name` at `distance`."""
    listed = [] if distance is None else [{
        "x": 3, "y": 62, "z": int(distance), "name": name, "shape": "liquid" if name == "water" else "solid",
        **({} if level is None else {"level": level}), "distance": distance, "above": "air", "below": "stone",
    }]
    return {"blocks": {"find": [{"name": name, "found": len(listed), "listed": listed}]}}


def _run_collect(
    tmp_path: Path,
    args: dict[str, Any],
    dimension: str | None,
    *,
    carried: dict[str, int] | None = None,
    nearest: float | None = None,
    searches: list[list[str]] | None = None,
) -> tuple[list[str], dict[str, Any], list[Any]]:
    """Run one player turn that calls collect_block with `args`; return blocks mined, the logged call, results seen."""
    ran: list[str] = []
    seen: list[Any] = []

    async def find_blocks(block_names: list[str], *, rationale: str = "") -> dict[str, Any]:
        if searches is not None:
            searches.append(list(block_names))
        return _found(block_names[0], nearest)

    def collect_block(block_name: str, rationale: str = "", **kwargs: Any) -> dict[str, Any]:
        ran.append(block_name)
        return {"state": "settled", "status": "succeeded"}

    class _Llm(FakeLlm):
        async def generate_content_async(self, llm_request, stream: bool = False):
            for c in llm_request.contents or []:
                seen.extend(p.function_response.response for p in c.parts or [] if p.function_response is not None)
            async for r in super().generate_content_async(llm_request, stream=stream):
                yield r

    role, logger = _smith(), RunLogger(tmp_path / "run.jsonl")
    agent = create_player_agent(
        role,
        model=_Llm(responses=[FakeLlm.tool_call_response("collect_block", args), FakeLlm.text_response("ok")]),
        tools=[collect_block],
        guards=make_player_guards(role, logger),
        logger=logger,
        carried_fn=lambda: carried,
        dimension_fn=lambda: dimension,
        find_blocks=find_blocks,
    )

    async def read_events(*, response_format: str, rationale: str) -> dict[str, Any]:
        return {"events": []}

    async def read_status(*, response_format: str, rationale: str) -> dict[str, Any]:
        return {"situation": {"vitals": {"health": 20, "food": 20}}}

    asyncio.run(PlayerLoop(role, agent, read_events, read_status, logger=logger).run_turn(1))
    logger.close()

    call = next((r for r in map(json.loads, (tmp_path / "run.jsonl").read_text().splitlines()) if r["type"] == "tool_call"), {})
    return ran, call, seen


def _refusals(tmp_path: Path) -> list[dict[str, Any]]:
    return [r for r in map(json.loads, (tmp_path / "run.jsonl").read_text().splitlines()) if r["type"] == "refusal"]


def test_obsidian_far_away_without_water_bucket_is_refused(tmp_path: Path):
    """Scenario "Obsidian far away and no water bucket" (player-agents spec)."""
    searches: list[list[str]] = []
    args = {"block_name": "obsidian", "count": 10, "rationale": "For the portal"}
    ran, _, seen = _run_collect(tmp_path, args, "overworld", carried={"bucket": 1}, nearest=136.0, searches=searches)
    assert ran == [] and searches == [["obsidian"]]
    assert [r["reason"] for r in _refusals(tmp_path)] == ["no_water_bucket"]
    assert "use_bucket" in seen[0]["error"] and "water" in seen[0]["error"]


@pytest.mark.parametrize("nearest", [None, 32.5])
def test_obsidian_refused_when_none_is_found_or_just_out_of_range(tmp_path: Path, nearest: float | None):
    ran, _, _ = _run_collect(tmp_path, {"block_name": "obsidian", "rationale": "Portal"}, "overworld", carried={}, nearest=nearest)
    assert ran == [] and [r["reason"] for r in _refusals(tmp_path)] == ["no_water_bucket"]


def test_obsidian_near_goes_through_without_water_bucket(tmp_path: Path):
    """Scenario "Obsidian near" (player-agents spec)."""
    ran, _, _ = _run_collect(tmp_path, {"block_name": "obsidian", "rationale": "Portal"}, "overworld", carried={"bucket": 1}, nearest=20.0)
    assert ran == ["obsidian"] and _refusals(tmp_path) == []


@pytest.mark.parametrize(
    ("carried", "extra"),
    [({"water_bucket": 1}, {}), (None, {}), ({"bucket": 1}, {"x": 1, "y": 12, "z": 2})],
    ids=["water_bucket", "unknown_inventory", "exact_cell"],
)
def test_obsidian_goes_through_without_a_search(tmp_path: Path, carried: dict[str, int] | None, extra: dict[str, int]):
    """Scenario "Water bucket carried", plus an unknown inventory and exact coordinates (player-agents spec)."""
    searches: list[list[str]] = []
    args = {"block_name": "minecraft:obsidian", "rationale": "Portal", **extra}
    ran, _, _ = _run_collect(tmp_path, args, "overworld", carried=carried, nearest=136.0, searches=searches)
    assert ran == ["minecraft:obsidian"] and searches == [] and _refusals(tmp_path) == []
