"""Role definitions, the allowed-tool pool and the harness loader (task 3.1, design decision 3)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

COMMON = frozenset({
    "view_status", "view_blocks", "view_frontier", "view_crafting_requirements", "wait_for_action",
    "cancel_foreground_action", "navigate", "explore_frontier", "pick_up_items", "drop_item", "eat_food",
    "equip", "use_container", "send_message", "craft_item", "sleep", "collect_block", "place_block",
    "collect_mob_drop", "smelt_item", "enter_nether_portal", "enter_end_portal",
})
END_GAME = frozenset({"destroy_end_crystal", "shoot_dragon", "attack_dragon_perch", "prepare_dragon_perch"})
PORTAL_ENTRY = frozenset({"enter_nether_portal", "enter_end_portal"})
SPECIAL = {
    "Gatherer": frozenset(),
    "Miner-Smith": frozenset({"use_bucket"}),
    "Portal-Nether": frozenset({"use_bucket", "build_structure", "activate_portal"}),
    "Pearls-Navigator": frozenset({"barter", "locate_stronghold"}),
}
POOL = COMMON | END_GAME | frozenset().union(*SPECIAL.values())
# Never in the pool; `debug_*` is matched by prefix.
EXCLUDED = frozenset({"raw_action", "note_save", "note_read", "read_recent_events", "query_bot_data", "set_survival_policy"})

GOAL = (
    "The team's shared goal is to defeat the Ender Dragon. The ladder is: stone tools, iron tools, bucket, "
    "flint and steel, nether portal, nether fortress, blaze rods, ender pearls, eyes of ender, stronghold, "
    "the End, the end crystals, the Ender Dragon. Coordinate only through short public chat. "
    "Hand items to a nearby teammate with drop_item. Once the team is in the End, everyone fights: "
    "destroy the end crystals and attack the dragon whatever your role."
)
TIPS = (
    "Get food early, before mining or exploring, and carry some. Health only comes back when food is 18 or more, "
    "so eat before your health drops. Any type of log or planks works in recipes, even if an error names one, such "
    "as pale_oak_log. Craft one item per craft_item call. If a teammate asks in chat for help or an item, "
    "reply in chat and help if you can."
)
BASE_INSTRUCTIONS = {
    "Gatherer": "You gather food, wood, wool for beds and other supplies, food first, and share them with the team.",
    "Miner-Smith": (
        "You mine stone, iron and other ores, smelt them, and craft tools, armor and the bucket. "
        "Craft shields for the team: hostile mobs in the Nether and the End are much safer with one. "
        "Hand each shield to a teammate without one before you craft the next. "
        "Obsidian needs a diamond pickaxe: once you have an iron pickaxe, mine 3 diamonds (most common near Y level -58), "
        "craft a diamond pickaxe and give it to the Portal-Nether player if they have none."
    ),
    "Portal-Nether": (
        "You make flint and steel (smelt your own iron ingot with smelt_item), build and light the nether portal, "
        "find the nether fortress and collect blaze rods. "
        "Obsidian can only be mined with a diamond pickaxe, never with an iron one. Use an iron pickaxe to mine "
        "3 diamonds (most common near Y level -58) and craft a diamond pickaxe, unless a teammate gives you one. Then carry "
        "a water bucket and a stack of cobblestone, get 10 obsidian with collect_block, build the frame with "
        "build_structure and light it with activate_portal. If you have no shield, pass allow_without_shield to fight blazes."
    ),
    "Pearls-Navigator": (
        "You collect ender pearls by hunting endermen, which appear in the Overworld mostly at night. "
        "Hunt one whenever you see it, by day or night: you need no bow or shield first. Barter for pearls only "
        "once the team has a nether portal. You craft eyes of ender and locate the stronghold. If you have no shield, pass allow_without_shield to fight endermen."
    ),
}
BOTS = {"Gatherer": "Gunther", "Miner-Smith": "WillSmith", "Portal-Nether": "Fireboy", "Pearls-Navigator": "Vihreakuula"}
FIRST_PORT = 25575
SPECIAL_POWER_NAMES = {"server", "rcon", "admin", "administrator", "notch", "herobrine", "console", "op", "owner", "moderator", "god"}
HARNESS = Path("memory/harness.json")


@dataclass(frozen=True)
class Role:
    role: str
    bot: str
    port: int
    instructions: str
    tools: frozenset[str]


def check_bot_names(bots: list[str]) -> None:
    """Raise ValueError naming the bot and the rule it breaks."""
    for bot in bots:
        if not re.fullmatch(r"[A-Za-z0-9_]{3,16}", bot):
            raise ValueError(f"bot name {bot!r}: must be 3-16 characters of [A-Za-z0-9_]")
        if bot.lower() in SPECIAL_POWER_NAMES:
            raise ValueError(f"bot name {bot!r}: must not be Server or Rcon, or suggest special powers")
    if len({b.lower() for b in bots}) != len(bots):
        raise ValueError(f"bot names {bots}: must all be different")


def team_list(role_tools: Mapping[str, Iterable[str]] | None = None) -> str:
    """Format the team roster line with each role's active specialized tools."""
    entries: list[str] = []
    for role, bot in BOTS.items():
        if role_tools is not None and role in role_tools:
            special = sorted(set(role_tools[role]) - COMMON - END_GAME)
        else:
            special = sorted(SPECIAL.get(role, ()))
        if special:
            entries.append(f"{bot} = {role} ({', '.join(special)})")
        else:
            entries.append(f"{bot} = {role}")
    return "Team (bot = role): " + ", ".join(entries)


def load_roles(path: Path = HARNESS) -> list[Role]:
    """Apply the harness to the base roles; refuse tools outside the pool or a role missing the shared tools."""
    harness = json.loads(path.read_text())
    if set(harness) != set(BOTS):
        raise ValueError(f"harness roles {sorted(harness)} must be exactly {sorted(BOTS)}")
    check_bot_names(list(BOTS.values()))
    tools_by_role: dict[str, frozenset[str]] = {}
    for role in BOTS:
        edit = harness[role]
        bad = sorted(set(edit["add_tools"]) - POOL)
        if bad:
            raise ValueError(f"{role}: tools outside the allowed pool: {', '.join(bad)}")
        tools = (COMMON | END_GAME | SPECIAL[role] | set(edit["add_tools"])) - set(edit["remove_tools"])
        lost = sorted((PORTAL_ENTRY | END_GAME) - tools)
        if lost:
            raise ValueError(f"{role}: every role must keep {', '.join(lost)}")
        tools_by_role[role] = frozenset(tools)

    roster = team_list(tools_by_role)
    roles = []
    for i, (role, bot) in enumerate(BOTS.items()):
        edit = harness[role]
        text = "\n\n".join(
            t
            for t in (f"You are {bot}, the {role}.", BASE_INSTRUCTIONS[role], GOAL, TIPS, roster, edit["instructions"])
            if t
        )
        roles.append(Role(role, bot, FIRST_PORT + i, text, tools_by_role[role]))
    return roles
