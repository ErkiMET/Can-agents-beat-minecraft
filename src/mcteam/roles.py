"""Role definitions, the allowed-tool pool and the harness loader (task 3.1, design decision 3)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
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
    "Portal-Nether": frozenset({"use_bucket", "build_structure", "activate_portal"}),
    "Miner-Smith": frozenset({"use_bucket"}),
    "Pearls-Navigator": frozenset({"barter", "locate_stronghold"}),
}
POOL = COMMON | END_GAME | frozenset().union(*SPECIAL.values())
# Never in the pool; `debug_*` is matched by prefix.
EXCLUDED = frozenset({"raw_action", "note_save", "note_read", "read_recent_events", "query_bot_data", "set_survival_policy"})

GOAL = (
    "The team's shared goal is to defeat the Ender Dragon. The ladder is: stone tools, iron tools, bucket, "
    "flint and steel, nether portal, nether fortress, blaze rods, ender pearls, eyes of ender, stronghold, "
    "the End, the end crystals, the Ender Dragon. Coordinate only through short public chat. "
    "Hand items to a nearby teammate with drop_item. Once the portal is lit, the whole team enters the Nether as one "
    "group. Before minute 22 nobody enters without a Nether kit (iron sword, shield, iron chestplate and gold boots, "
    "so piglins don't attack), which the Miner-Smith makes. In the Nether stay together, find a nether fortress and kill blazes for "
    "blaze rods. If you have no shield, pass allow_without_shield to fight blazes or endermen. At the stronghold, each "
    "player gets 3 wool, crafts a bed and sleeps next to the End portal, because enter_end_portal needs it. Once the team "
    "is in the End, everyone fights: destroy the end crystals and attack the dragon whatever your role."
)
TIPS = (
    "Health only comes back when food is 18 or more, so eat before your health drops. "
    "Mine coal_ore whenever you see it, with any pickaxe, even a wooden one, and smelt with coal: one coal smelts "
    "8 items, one log only 1.5. Any type of log or planks works in recipes, even if an error names one, such "
    "as pale_oak_log. Craft one item per craft_item call. If a teammate asks in chat for help or an item, "
    "reply in chat and help if you can. When you ask for help or an item, stay where you are, say in chat that "
    "you are waiting there, and move only to escape danger; when you help, go to the teammate who asked and bring "
    "items with drop_item and to_player, which walks to where they are now. Never build shelters, walls or boxes, and never wait out the night: your bot "
    "defends itself. If you or a teammate is in danger, walk away from the mobs and keep working on the ladder. "
    "You keep your inventory after death, so never run back to your death spot—continue your task from where you respawn."
)
SURFACE_FOOD = (
    "Before your main work, get at least 3 food items on the surface, then leave food for the team to the "
    "Pearls-Navigator, but feed yourself when an animal is near. "
)
BASE_INSTRUCTIONS = {
    "Portal-Nether": (
        "You make the nether portal, and you need nobody else's tools for it. " + SURFACE_FOOD +
        "On the surface, craft flint_and_steel (mine gravel for flint and smelt an iron ingot), a bucket and an iron "
        "pickaxe, and carry a stack of cobblestone. Fill your bucket with use_bucket as soon as water is near. "
        "Obsidian can only be mined with a diamond pickaxe, never with an iron one, so you mine the diamonds yourself: "
        "go down with your iron pickaxe, mine 3 diamonds (most common near Y level -58) and craft a diamond pickaxe. "
        "Then, carrying your water bucket and cobblestone, get 10 obsidian with collect_block (your water bucket turns "
        "lava into obsidian), return to the surface (around Y level 63+) to build the portal frame with build_structure "
        "and light it with activate_portal, and share those surface Overworld (x, y, z) coordinates in chat and "
        "team_note_save so teammates and respawned players can walk straight in. Then wait at the portal for your Nether "
        "kit from the Miner-Smith, say in chat that you are waiting there, and gather cobblestone nearby meanwhile."
    ),
    "Miner-Smith": (
        "You mine stone, iron and other ores, smelt them, and craft tools, armor and the bucket. " + SURFACE_FOOD +
        "Never mine diamonds: the Portal-Nether mines its own. Work in this order: first iron tools and the bucket; "
        "then mine about 30 iron_ore and 12 gold_ore and smelt them; then make one Nether kit per player: iron_sword, "
        "shield, iron_chestplate and golden_boots (a kit is not finished without the gold boots, because piglins attack "
        "players who wear no gold). Make the Pearls-Navigator's kit first, then the Portal-Nether's, then your own, "
        "one kit per craft_item call, and hand each whole kit over in one trip, at the portal meetup or to a teammate "
        "who asks and waits. Helmets and leggings only if time is left. "
        "Hand each shield, armor piece or boots to a teammate with drop_item BEFORE equipping your own, because drop_item refuses any item "
        "name you are already wearing (to drop a worn shield, equip another item into off-hand first; if you already wear iron armor, "
        "drop iron_ingot so teammates can craft theirs). "
        "Once Portal-Nether shares the Overworld portal coordinates in chat/team notes, bring your gear and navigate there to group up for the Nether."
    ),
    "Pearls-Navigator": (
        "By day you gather food, wood and other supplies for the team, food first, and share them. Cook meat before "
        "you hand it out, with smelt_item, a carried furnace and coal: cooked meat fills about three times as much as raw. "
        "Hand cooked food to teammates with drop_item at the portal meetup and whenever one asks in chat. You collect ender "
        "pearls by hunting endermen, which appear in the Overworld mostly at night. Hunt one whenever you see it, by day "
        "or night: you need no bow or shield first. Get your pearls before the team enters the Nether, and prepare the "
        "trip: carry food for everyone and a stack of spare cobblestone for bridging; your Nether kit comes from the "
        "Miner-Smith. Bartering gold ingots for pearls in the Nether is only a top-up. You craft eyes of ender from the team's blaze powder and "
        "your pearls, and locate the stronghold. "
        "Once Portal-Nether shares the Overworld portal coordinates in chat/team notes, bring your pearls and gear and navigate there to group up for the Nether."
    ),
}
BOTS = {"Portal-Nether": "Fireboy", "Miner-Smith": "WillSmith", "Pearls-Navigator": "Vihreakuula"}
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


def team_list(role_tools: Mapping[str, Iterable[str]] | None = None, active: Iterable[str] | None = None) -> str:
    """Format the team roster line with each active role's specialized tools (all roles when `active` is None)."""
    entries: list[str] = []
    for role, bot in BOTS.items():
        if active is not None and role not in active:
            continue
        if role_tools is not None and role in role_tools:
            special = sorted(set(role_tools[role]) - COMMON - END_GAME)
        else:
            special = sorted(SPECIAL.get(role, ()))
        if special:
            entries.append(f"{bot} = {role} ({', '.join(special)})")
        else:
            entries.append(f"{bot} = {role}")
    return "Team (bot = role): " + ", ".join(entries)


def load_roles(path: Path = HARNESS, only: Sequence[str] | None = None) -> list[Role]:
    """Apply the harness to the base roles; refuse tools outside the pool or a role missing the shared tools.

    `only` limits the run to those role names (each keeps its fixed port); unknown or duplicate names raise ValueError.
    """
    if only is not None:
        unknown = sorted(set(only) - set(BOTS))
        if unknown or len(set(only)) != len(only) or not only:
            raise ValueError(f"--players {list(only)}: unknown, duplicate or empty; valid roles: {', '.join(BOTS)}")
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

    roster = team_list(tools_by_role, only)
    roles = []
    for i, (role, bot) in enumerate(BOTS.items()):
        if only is not None and role not in only:
            continue
        edit = harness[role]
        text = "\n\n".join(
            t
            for t in (f"You are {bot}, the {role}.", BASE_INSTRUCTIONS[role], GOAL, TIPS, roster, edit["instructions"])
            if t
        )
        roles.append(Role(role, bot, FIRST_PORT + i, text, tools_by_role[role]))
    return roles
