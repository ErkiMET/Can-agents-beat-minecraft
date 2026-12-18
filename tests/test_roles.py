import json
from pathlib import Path

import pytest

from mcteam.config import load_env
from mcteam.roles import (
    BASE_INSTRUCTIONS,
    BOTS,
    COMMON,
    END_GAME,
    EXCLUDED,
    GOAL,
    POOL,
    PORTAL_ENTRY,
    TIPS,
    check_bot_names,
    load_roles,
    team_list,
)

ROOT = Path(__file__).parent.parent
HOST_TOOLS = {l for l in (ROOT / "tests/host_tools.txt").read_text().splitlines() if l and not l.startswith("#")}
MC_DATA = ROOT / "server/mine-ai-mcp/node_modules/minecraft-data/minecraft-data/data"


def harness(tmp_path, role="Portal-Nether", **edit):
    data = json.loads((ROOT / "memory/harness.json").read_text())
    data[role] |= edit
    path = tmp_path / "harness.json"
    path.write_text(json.dumps(data))
    return path


def test_missing_key_names_the_variable(tmp_path, monkeypatch):
    monkeypatch.delenv("LEHMUS_API_KEY", raising=False)
    (tmp_path / ".env").write_text("LEHMUS_BASE_URL=http://x\nMODEL=m\n")
    with pytest.raises(SystemExit, match="LEHMUS_API_KEY"):
        load_env(tmp_path / ".env")


def test_env_file_is_read(tmp_path, monkeypatch):
    for k in ("LEHMUS_API_KEY", "LEHMUS_BASE_URL", "MODEL"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / ".env").write_text("LEHMUS_API_KEY=k\nLEHMUS_BASE_URL=http://x\nMODEL=m\n")
    assert load_env(tmp_path / ".env")["MODEL"] == "m"


def test_pool_is_on_host_and_excludes_forbidden():
    assert POOL <= HOST_TOOLS
    assert not POOL & EXCLUDED and not any(t.startswith("debug_") for t in POOL)


def test_base_roles():
    roles = load_roles(ROOT / "memory/harness.json")
    assert [(r.role, r.bot, r.port) for r in roles] == [(role, bot, 25575 + i) for i, (role, bot) in enumerate(BOTS.items())]
    assert len(roles) == 3
    for r in roles:
        assert r.tools <= POOL
        assert COMMON | PORTAL_ENTRY | END_GAME <= r.tools
        assert all(f"{bot} = {role}" in r.instructions for role, bot in BOTS.items())
        assert "shield" in r.instructions
        assert "allow_without_shield" in r.instructions
        assert "airborne" not in r.instructions.lower()
        assert "shelters" in r.instructions.lower()
    by_role = {r.role: r for r in roles}
    assert "food, wood and other supplies for the team" in by_role["Pearls-Navigator"].instructions
    assert by_role["Pearls-Navigator"].tools - COMMON - END_GAME == {"barter", "locate_stronghold"}


@pytest.mark.parametrize("tool", ["raw_action", "read_recent_events", "set_survival_policy", "debug_eval"])
def test_harness_adding_excluded_tool_is_refused(tmp_path, tool):
    with pytest.raises(ValueError, match=tool):
        load_roles(harness(tmp_path, add_tools=[tool]))


def test_harness_can_move_pool_tools(tmp_path):
    portal = load_roles(harness(tmp_path, add_tools=["barter"], instructions="Carry water."))[0]
    assert "barter" in portal.tools and portal.instructions.endswith("Carry water.")


@pytest.mark.parametrize("tool", ["enter_end_portal", "shoot_dragon"])
def test_harness_removing_shared_tool_is_refused(tmp_path, tool):
    with pytest.raises(ValueError, match=tool):
        load_roles(harness(tmp_path, remove_tools=[tool]))


@pytest.mark.parametrize("bots", [["ab"], ["a-b"], ["x" * 17], ["Server"], ["Rcon"], ["Herobrine"], ["Gunther", "gunther"]])
def test_bad_bot_names_are_refused(bots):
    with pytest.raises(ValueError):
        check_bot_names(bots)


def test_bot_names_are_not_minecraft_names():
    if not MC_DATA.exists():
        pytest.skip("mine-ai-mcp clone missing: run prepare-world")
    paths = json.loads((MC_DATA / "dataPaths.json").read_text())["pc"]["1.21.4"]
    names = {e["name"].lower() for kind in ("entities", "items", "blocks") for e in json.loads((MC_DATA / paths[kind] / f"{kind}.json").read_text())}
    assert len(names) > 1000
    assert not {b.lower() for b in BOTS.values()} & names


def test_team_list_shows_special_tools_while_keeping_bot_role_pairs():
    line = team_list()
    assert "WillSmith = Miner-Smith (use_bucket)" in line
    assert "Fireboy = Portal-Nether (activate_portal, build_structure, use_bucket)" in line
    assert "Vihreakuula = Pearls-Navigator (barter, locate_stronghold)" in line

    roles = load_roles(ROOT / "memory/harness.json")
    fireboy = next(r for r in roles if r.bot == "Fireboy")
    assert "WillSmith = Miner-Smith (use_bucket)" in fireboy.instructions


def test_load_roles_builds_team_roster_from_active_harness_tools(tmp_path):
    data = json.loads((ROOT / "memory/harness.json").read_text())
    data["Portal-Nether"]["add_tools"] = ["barter"]
    data["Miner-Smith"]["remove_tools"] = ["use_bucket"]
    path = tmp_path / "harness.json"
    path.write_text(json.dumps(data))

    roles = load_roles(path)
    for role_obj in roles:
        assert all(f"{bot} = {role}" in role_obj.instructions for role, bot in BOTS.items())
        assert "Fireboy = Portal-Nether (activate_portal, barter, build_structure, use_bucket)" in role_obj.instructions
        assert "WillSmith = Miner-Smith" in role_obj.instructions
        assert "WillSmith = Miner-Smith (" not in role_obj.instructions


def test_load_roles_subset_keeps_ports_and_filters_roster():
    subset = load_roles(ROOT / "memory/harness.json", only=["Miner-Smith", "Pearls-Navigator"])
    assert [(r.role, r.bot, r.port) for r in subset] == [
        ("Miner-Smith", "WillSmith", 25576),
        ("Pearls-Navigator", "Vihreakuula", 25577),
    ]
    for r in subset:
        assert "WillSmith = Miner-Smith" in r.instructions
        assert "Vihreakuula = Pearls-Navigator" in r.instructions
        assert "Fireboy = Portal-Nether" not in r.instructions

    for bad in ([], ["Unknown"], ["Miner-Smith", "Miner-Smith"]):
        with pytest.raises(ValueError, match="--players"):
            load_roles(ROOT / "memory/harness.json", only=bad)


def test_every_role_can_smelt_and_portal_knows_the_diamond_step():
    roles = {r.role: r for r in load_roles(ROOT / "memory/harness.json")}
    assert all("smelt_item" in r.tools for r in roles.values())
    assert "diamond pickaxe" in roles["Portal-Nether"].instructions


def test_ladder_duties_have_one_owner_each():
    """Scenario "Ladder duties have one owner each" (player-agents spec, design decision 3 role split)."""
    texts = {role: text.lower() for role, text in BASE_INSTRUCTIONS.items()}
    assert [r for r, t in texts.items() if "mine 3 diamonds" in t] == ["Portal-Nether"]
    # Nobody waits on the way to diamonds; the Portal-Nether waits only for its Nether kit, after the portal.
    assert "wait" not in texts["Portal-Nether"].split("obsidian with collect_block")[0]
    goal = GOAL.lower()
    assert "fortress" in goal and "blaze rods" in goal and "whole team" in goal and "one group" in goal
    assert all("wool" not in t for t in texts.values())
    # The only wool is the stronghold bed in the shared goal.
    assert goal.count("wool") == 1 and goal.index("stronghold") < goal.index("wool")
    smith = texts["Miner-Smith"].split("work in this order")[1]
    assert smith.index("iron tools") < smith.index("gold_ore") < smith.index("nether kit")
    navigator = texts["Pearls-Navigator"]
    assert "endermen" in navigator and "pearls before the team enters the nether" in navigator
    assert "never mine diamonds" in texts["Miner-Smith"]
    portal = texts["Portal-Nether"]
    assert portal.index("iron pickaxe") < portal.index("mine 3 diamonds") < portal.index("obsidian with collect_block")


def test_food_duties_have_one_owner():
    """Scenario "Food duties have one owner" (player-agents requirement "Food and fuel duties")."""
    texts = {role: text.lower() for role, text in BASE_INSTRUCTIONS.items()}
    team_food = [r for r, t in texts.items() if "for the team, food first" in t]
    assert team_food == ["Pearls-Navigator"]
    navigator = texts["Pearls-Navigator"]
    assert "cook" in navigator and "portal meetup" in navigator and "drop_item" in navigator
    assert [r for r, t in texts.items() if "at least 3 food items on the surface" in t] == ["Portal-Nether", "Miner-Smith"]
    assert [r for r, t in texts.items() if "feed yourself when an animal is near" in t] == ["Portal-Nether", "Miner-Smith"]
    assert "before mining" not in TIPS.lower() and "food early" not in TIPS.lower()


def test_meeting_rule_in_every_role():
    """Scenario "Meeting rule in every role" (player-agents requirement "The player who asks for help waits")."""
    roles = load_roles(ROOT / "memory/harness.json")
    assert len(roles) == 3
    for r in roles:
        assert "stay where you are" in r.instructions and "waiting there" in r.instructions
        assert "drop_item and to_player" in r.instructions


def test_every_role_is_told_to_smelt_with_coal():
    """Scenario "Coal for smelting" (player-agents requirement "Food and fuel duties")."""
    roles = load_roles(ROOT / "memory/harness.json")
    assert all("coal_ore" in r.instructions and "any pickaxe" in r.instructions for r in roles)


def test_nether_kit_order_and_contents():
    """Scenario "Kit order and contents" (player-agents requirement "Nether kits")."""
    smith = BASE_INSTRUCTIONS["Miner-Smith"].lower()
    for item in ("iron_sword", "shield", "iron_chestplate", "golden_boots", "12 gold_ore"):
        assert item in smith
    assert smith.index("pearls-navigator's kit first") < smith.index("then the portal-nether's") < smith.index("then your own")
    assert "hand each whole kit over in one trip" in smith


def test_waiting_for_the_kit():
    """Scenario "Waiting for the kit" (player-agents requirement "Nether kits")."""
    assert "before minute 22 nobody enters without a nether kit" in GOAL.lower()
    portal = BASE_INSTRUCTIONS["Portal-Nether"].lower()
    assert "wait at the portal for your nether kit" in portal and "gather cobblestone" in portal
