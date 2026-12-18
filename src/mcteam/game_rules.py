"""Recipes, mob drops and tool tiers read from the vanilla server jar (design decision 17).

Only `recipe`, `loot_table/entities` and tags are read: never structure, chest-loot or world-generation data.
"""

from __future__ import annotations

import json
import math
import re
import time
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcteam.world import MC_VERSION

# Crafting materials worth lowering a craft for; one-member ingredients only, never "any planks".
SCARCE = frozenset({"iron_ingot", "gold_ingot", "copper_ingot", "diamond", "netherite_ingot"})
CRAFT_ERROR_CODES = frozenset({"CRAFT_PLAN_UNAVAILABLE", "CRAFT_MATERIALS_MISSING"})
MAX_RULES_PER_RESULT = 3
RULE_REPEAT_S = 300.0
MAX_MOBS_LISTED = 4
_DATA = "data/minecraft/"
_PICKAXES = ("stone", "iron", "diamond", "netherite")
# Too common in intents to be worth a rule line, or ordinary English words that are also item names.
_NOT_FROM_TEXT = frozenset({
    "stick", "stone", "clay", "granite", "diorite", "andesite", "target", "lead", "map", "book", "light",
    "ladder", "respawn_anchor", "clock", "chain",
})
# Mined items that no recipe, smelting result or mob drop lists. Bare "iron" and "gold" are left out as too common.
_ORE_DROPS = frozenset({"diamond", "raw_iron", "raw_gold", "raw_copper"})
_ALIASES = {"bed": "white_bed", "eye of ender": "ender_eye", "eyes of ender": "ender_eye"}


def jar_path(root: Path) -> Path:
    """The server jar that the vanilla launcher unpacks on its first start."""
    return root / "server" / "versions" / MC_VERSION / f"server-{MC_VERSION}.jar"


def _short(name: Any) -> str:
    """Registry name as mine-ai-mcp reads it: "Ender Pearl" is ender_pearl."""
    return re.sub(r"[ -]+", "_", str(name).strip().lower().removeprefix("minecraft:"))


@dataclass(frozen=True)
class Ingredient:
    label: str
    members: frozenset[str]


@dataclass(frozen=True)
class Recipe:
    makes: int
    needs: tuple[tuple[Ingredient, int], ...]

    def text(self) -> str:
        return " + ".join(f"{n} {i.label}" for i, n in self.needs)


@dataclass
class GameRules:
    recipes: dict[str, Recipe] = field(default_factory=dict)
    smelting: dict[str, str] = field(default_factory=dict)
    drops: dict[str, set[str]] = field(default_factory=dict)  # mob -> items
    open_mobs: set[str] = field(default_factory=set)  # mobs whose table points outside the entity tables
    tiers: dict[str, str] = field(default_factory=dict)  # block -> weakest pickaxe that works
    pickaxe_blocks: frozenset[str] = frozenset()
    stone_blocks: frozenset[str] = frozenset()  # drop nothing without a pickaxe, and any pickaxe works
    planks: frozenset[str] = frozenset()
    logs: frozenset[str] = frozenset()

    @classmethod
    def load(cls, jar: Path) -> GameRules:
        """Read the jar; a missing or unreadable one gives empty rules, so the run goes on without them."""
        try:
            with zipfile.ZipFile(jar) as archive:
                return _read(archive)
        except (OSError, zipfile.BadZipFile, KeyError, ValueError):
            return cls()

    def __bool__(self) -> bool:
        return bool(self.recipes)

    def _mobs_dropping(self, item: str) -> list[str]:
        return sorted(mob for mob, items in self.drops.items() if item in items)

    def _pickaxes(self, block: str) -> str:
        names = _PICKAXES[_PICKAXES.index(self.tiers[block]):]
        return f"{'an' if names[0] == 'iron' else 'a'} {', '.join(names[:-1])} or {names[-1]} pickaxe"

    def line(self, item: str) -> str | None:
        """One-line rule for an item or block, or None when there is nothing useful to say."""
        ore = item if item in self.tiers else f"{item.removeprefix('raw_')}_ore"
        if ore in self.tiers:
            how = "needs" if ore == item else f"mine {ore} with"
            return f"{item}: {how} {self._pickaxes(ore)}"
        if ore in self.pickaxe_blocks:
            return f"{item}: mine {ore} with any pickaxe"
        if item in self.smelting:
            return f"{item}: smelt {self.smelting[item]}"
        ways = []
        if item in self.recipes:
            recipe = self.recipes[item]
            ways.append(recipe.text() + (f" (makes {recipe.makes})" if recipe.makes > 1 else ""))
        if mobs := self._mobs_dropping(item):
            ways.append(f"dropped by {', '.join(mobs[:MAX_MOBS_LISTED])}")
        return f"{item}: {', or '.join(ways)}" if ways else None

    def refuse_drop(self, mob: Any, item: Any) -> str | None:
        """Why this mob can't give this item. None when it can, or when the data doesn't settle it."""
        mob, item = _short(mob), _short(item)
        if mob not in self.drops or mob in self.open_mobs or item in self.drops[mob]:
            return None
        # Worn gear, such as a skeleton's bow, is in no loot table, so it must not be refused.
        others = self._mobs_dropping(item)
        return f"{mob} never drops {item}; it is dropped by {', '.join(others[:MAX_MOBS_LISTED])}" if others else None

    def refuse_block(self, block: Any, carried: Mapping[str, int] | None) -> str | None:
        """Why the carried pickaxes can't harvest this block, or None."""
        block = _short(block)
        if carried is None or block not in self.stone_blocks | self.tiers.keys():
            return None
        advice = ""
        if not any(n and name.endswith("_pickaxe") for name, n in carried.items()):
            advice = ". Craft a wooden_pickaxe first: 3 logs of any kind are enough for it and a crafting table"
        if block not in self.tiers:
            return f"you carry no pickaxe, so you can't mine {block}{advice}" if advice else None
        good = _PICKAXES[_PICKAXES.index(self.tiers[block]):]
        if any(carried.get(f"{tier}_pickaxe") for tier in good):
            return None
        return f"you carry no pickaxe that can mine {block}; it needs {self._pickaxes(block)}{advice}"

    def craft_error(
        self, items: Iterable[tuple[str, int]], carried: Mapping[str, int] | None, needs_table: bool = False
    ) -> str | None:
        """Say what a failed craft takes and what is short. None when the rules can't explain the failure."""
        wanted = [(_short(name), max(1, count)) for name, count in items]
        # Ingots have a crafting recipe too, but it takes nuggets, which a player with raw ore doesn't have.
        ingots = dict.fromkeys(name for name, _ in wanted if self.smelting.get(name, "").startswith("raw_"))
        if ingots:
            return f"Not crafted. {'; '.join(f'{name}: smelt {self.smelting[name]}' for name in ingots)}. Use smelt_item."
        if carried is None or not wanted or any(name not in self.recipes for name, _ in wanted):
            return None
        have = Counter(carried)
        need: Counter[Ingredient] = Counter()
        recipes = []
        for name, count in wanted:
            recipe = self.recipes[name]
            batches = math.ceil(count / recipe.makes)
            have[name] += batches * recipe.makes  # an earlier item in the batch can feed a later one
            recipes.append(f"{name} x{count} = " + " + ".join(f"{n * batches} {i.label}" for i, n in recipe.needs))
            for ingredient, n in recipe.needs:
                need[ingredient] += n * batches

        # Sticks and planks are made from logs along the way, so missing wood is counted in logs.
        sticks = planks = logs = 0
        short = []
        # Exact items first, so that "planks (any kind)" can't claim the oak planks a door needs.
        for ingredient, n in sorted(need.items(), key=lambda kv: len(kv[0].members)):
            if ingredient.members == {"stick"}:
                sticks += n
            elif ingredient.members == self.planks:
                planks += n
            elif ingredient.members == self.logs:
                logs += n
            else:
                for member in ingredient.members:
                    used = min(have[member], n)
                    have[member] -= used
                    n -= used
                if n and ingredient.members <= self.planks:
                    return None  # one wood's planks may come from carried logs, which the original error handles
                if n:
                    (only,) = ingredient.members if len(ingredient.members) == 1 else (None,)
                    short.append(f"{n} {ingredient.label}" + (f" (you carry {carried.get(only, 0)})" if only else ""))
        planks += 4 * needs_table + 2 * math.ceil(max(0, sticks - have["stick"]) / 4)
        logs += math.ceil(max(0, planks - sum(have[m] for m in self.planks)) / 4)
        if (gap := logs - sum(have[m] for m in self.logs)) > 0:
            short.append(f"{gap} {'log' if gap == 1 else 'logs'} of any kind" + (" (for planks, sticks and a crafting table)" if needs_table else ""))
        if not short:
            return None
        return f"Not crafted. {'; '.join(recipes)}. You are missing: {', '.join(short)}."


    def affordable(self, items: Iterable[tuple[str, int]], carried: Mapping[str, int] | None) -> list[tuple[str, int]] | None:
        """Craft counts lowered, in the order given, to what the carried ingots and diamonds make; None if unknown.

        Wood is not counted: planks and sticks come from logs along the way, and craft_error explains missing wood.
        """
        if carried is None:
            return None
        have = Counter({name: n for name, n in carried.items() if name in SCARCE})
        lowered = []
        for name, count in items:
            recipe = self.recipes.get(_short(name))
            scarce = [(next(iter(i.members)), n) for i, n in recipe.needs if len(i.members) == 1 and i.members <= SCARCE] if recipe else []
            if recipe is None or not scarce:
                lowered.append((name, count))
                continue
            batches = min(math.ceil(count / recipe.makes), *(have[m] // n for m, n in scarce))
            for member, n in scarce:
                have[member] -= batches * n
            lowered.append((name, min(count, batches * recipe.makes)))
        return lowered


def _read(archive: zipfile.ZipFile) -> GameRules:
    names = set(archive.namelist())

    def load(path: str) -> Any:
        return json.loads(archive.read(f"{_DATA}{path}.json"))

    def tag(kind: str, name: str) -> list[str]:
        """Members in the game's own order, which puts the common one first."""
        if f"{_DATA}tags/{kind}/{name}.json" not in names:
            return []
        members: list[str] = []
        for value in load(f"tags/{kind}/{name}")["values"]:
            entry = value["id"] if isinstance(value, dict) else value
            members += tag(kind, _short(entry[1:])) if entry.startswith("#") else [_short(entry)]
        return members

    rules = GameRules(planks=frozenset(tag("item", "planks")), logs=frozenset(tag("item", "logs")))
    for tier in ("stone", "iron", "diamond"):
        rules.tiers |= dict.fromkeys(tag("block", f"needs_{tier}_tool"), tier)
    rules.pickaxe_blocks = frozenset(tag("block", "mineable/pickaxe"))
    # Not all of mineable/pickaxe: rails, lanterns and others there also drop without one.
    stone_tags = ("base_stone_overworld", "base_stone_nether", "coal_ores")
    rules.stone_blocks = frozenset({"cobblestone", "cobbled_deepslate"}.union(*(tag("block", t) for t in stone_tags)))

    def ingredient(raw: Any) -> Ingredient:
        options = raw if isinstance(raw, list) else [raw]
        ordered: list[str] = []
        for option in options:
            ordered += tag("item", _short(option[1:])) if option.startswith("#") else [_short(option)]
        members = frozenset(ordered)
        if members and members == rules.planks:  # a subset, such as oak_logs, is one wood only
            label = "planks (any kind)"
        elif members and members == rules.logs:
            label = "logs (any kind)"
        elif len(members) <= 3:
            label = " or ".join(dict.fromkeys(ordered))
        elif isinstance(raw, list):  # listed wool colours share only their last word
            label = f"{ordered[0].rsplit('_', 1)[-1]} (any kind)"
        else:
            label = f"{_short(options[0]).lstrip('#').removeprefix('minecraft:')} (any kind)"
        return Ingredient(label, members)

    best: dict[str, int] = {}
    for path in sorted(n for n in names if n.startswith(f"{_DATA}recipe/") and n.endswith(".json")):
        key = path.removeprefix(_DATA).removesuffix(".json")
        raw = load(key)
        kind = _short(raw.get("type"))
        if kind == "smelting" and isinstance(raw["ingredient"], list):
            continue  # melting tools and armor down to a nugget
        if kind == "smelting":
            result, source = _short(raw["result"]["id"]), ingredient(raw["ingredient"]).label
            # Ores are better mined for their raw drop, and "smelt cobblestone" is no way to find stone.
            if not source.endswith("_ore") and result not in rules.pickaxe_blocks:
                rules.smelting.setdefault(result, source)
        elif kind in ("crafting_shaped", "crafting_shapeless"):
            result, makes = _short(raw["result"]["id"]), int(raw["result"].get("count", 1))
            needs: Counter[Ingredient] = Counter()
            if kind == "crafting_shaped":
                cells = Counter("".join(raw["pattern"]).replace(" ", ""))
                for symbol, n in cells.items():
                    needs[ingredient(raw["key"][symbol])] += n
            else:
                needs.update(ingredient(i) for i in raw["ingredients"])
            if makes == 9 and sum(needs.values()) == 1 and not result.endswith("_nugget"):
                continue  # unpacking a storage block
            # An item can have several recipes (dyeing a bed); the one named after it is the basic one.
            rank = 2 if key == f"recipe/{result}" else int(key.startswith(f"recipe/{result}"))
            if rank > best.get(result, -1):
                best[result] = rank
                rules.recipes[result] = Recipe(makes, tuple(needs.items()))

    for path in names:
        if not (path.startswith(f"{_DATA}loot_table/entities/") and path.endswith(".json")):
            continue
        key = path.removeprefix(f"{_DATA}loot_table/entities/").removesuffix(".json")
        mob = key.split("/")[0]  # sheep/white.json belongs to the sheep
        items = rules.drops.setdefault(mob, set())
        stack: list[Any] = [load(f"loot_table/entities/{key}").get("pools", [])]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                kind = _short(node.get("type"))
                if kind == "item" and "name" in node:
                    items.add(_short(node["name"]))
                elif kind == "tag" or (kind == "loot_table" and "entities/" not in str(node.get("value"))):
                    rules.open_mobs.add(mob)
                stack.extend(node.get(k, []) for k in ("entries", "children"))
    return rules


class RuleHints:
    """Picks the rule lines one player sees, without repeating the same line for five minutes."""

    def __init__(self, rules: GameRules, clock: Callable[[], float] = time.monotonic) -> None:
        self.rules = rules
        self._clock = clock
        self._shown: dict[str, float] = {}
        known = {*rules.recipes, *rules.smelting, *rules.tiers, *_ORE_DROPS}.union(*rules.drops.values())
        self._names = {n.replace("_", " "): n for n in known - rules.planks - _NOT_FROM_TEXT} | _ALIASES
        words = "|".join(sorted(map(re.escape, self._names), key=len, reverse=True))
        self._pattern = re.compile(rf"\b({words})(?:e?s)?\b")

    def for_call(self, args: Any, skip: Iterable[str] = ()) -> list[str]:
        """Rule lines for the items a call names in its arguments or rationale."""
        if not self.rules or not isinstance(args, dict):
            return []
        named = [args.get(k) for k in ("item_name", "block_name", "drop_name")]
        listed = args.get("items")
        named += [i.get("item_name") for i in (listed if isinstance(listed, list) else []) if isinstance(i, dict)]
        text = str(args.get("rationale") or "").lower().replace("_", " ")
        items = [_short(n) for n in named if n and _short(n) not in {"stick", *self.rules.planks}]
        items += [self._names[m] for m in self._pattern.findall(text)]
        now, skipped, lines = self._clock(), {_short(s) for s in skip}, []
        for item in dict.fromkeys(items):
            if len(lines) == MAX_RULES_PER_RESULT:
                break
            if item in skipped or now - self._shown.get(item, -math.inf) < RULE_REPEAT_S:
                continue
            if line := self.rules.line(item):
                self._shown[item] = now
                lines.append(line)
        return lines
