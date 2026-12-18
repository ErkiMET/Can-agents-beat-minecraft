"""Tests for ladder tracking from server-side evidence (task 5.4, design decision 9)."""

import asyncio
import json

from mcteam.ladder import LADDER_STEPS, LadderTracker
from mcteam.log import RunLogger
from mcteam.world import offline_uuid


def test_all_13_steps_have_mapped_evidence_source() -> None:
    assert len(LADDER_STEPS) == 13
    expected_names = [
        "stone tools",
        "iron tools",
        "bucket",
        "flint and steel",
        "nether portal",
        "nether fortress",
        "blaze rods",
        "ender pearls",
        "eyes of ender",
        "stronghold",
        "the End",
        "ten crystals",
        "Ender Dragon",
    ]
    assert [step.number for step in LADDER_STEPS] == list(range(1, 14))
    assert [step.name for step in LADDER_STEPS] == expected_names
    for step in LADDER_STEPS:
        assert step.primary, f"step {step.number} ({step.name}) must have a primary evidence source"


def test_acquire_hardware_does_not_mark_iron_tools(tmp_path) -> None:
    logger = RunLogger(tmp_path / "run.jsonl")
    tracker = LadderTracker(logger=logger)

    tracker.process_advancement("WillSmith", "Acquire Hardware", elapsed_s=12.5)
    assert 2 not in tracker.reached
    assert tracker.highest_step == 0

    tracker.process_advancement("WillSmith", "Isn't It Iron Pick", elapsed_s=20.0)
    assert 2 in tracker.reached
    assert tracker.reached[2].player == "WillSmith"
    assert tracker.reached[2].elapsed_s == 20.0
    logger.close()


def test_free_the_end_marks_dragon_beaten() -> None:
    tracker = LadderTracker()
    assert not tracker.dragon_beaten

    tracker.process_advancement("Fireboy", "Free the End", elapsed_s=1200.0)
    assert tracker.dragon_beaten is True
    assert 13 in tracker.reached
    assert tracker.reached[13].player == "Fireboy"
    assert tracker.highest_step == 13


def test_has_portal_needs_step_5_itself_not_a_higher_step() -> None:
    """An Overworld pearl reaches step 8 before any portal; the admin's portal gate must not open."""
    tracker = LadderTracker()
    tracker.process_stats("Vihreakuula", {"stats": {"minecraft:picked_up": {"minecraft:ender_pearl": 1}}}, elapsed_s=60.0)
    assert tracker.highest_step == 8
    assert tracker.has_portal is False

    tracker.process_advancement("Fireboy", "We Need to Go Deeper", elapsed_s=900.0)
    assert tracker.has_portal is True


def test_non_bot_player_is_ignored_for_advancements() -> None:
    tracker = LadderTracker()
    tracker.process_advancement("HumanSpectator", "Free the End", elapsed_s=10.0)
    assert tracker.reached == {}
    assert tracker.dragon_beaten is False


def test_crafted_eyes_stat_marks_step_9_without_inventory(tmp_path) -> None:
    world_dir = tmp_path / "world"
    stats_dir = world_dir / "stats"
    stats_dir.mkdir(parents=True)
    bot_uuid = offline_uuid("Vihreakuula")
    (stats_dir / f"{bot_uuid}.json").write_text(
        json.dumps({"stats": {"minecraft:crafted": {"minecraft:ender_eye": 4}}}),
        encoding="utf-8",
    )

    save_calls = []
    tracker = LadderTracker()
    tracker.poll_stats(world_dir, rcon_save=lambda: save_calls.append("save-all"), elapsed_s=450.0)

    assert save_calls == ["save-all"]
    assert 9 in tracker.reached
    assert tracker.reached[9].player == "Vihreakuula"
    assert tracker.reached[9].name == "eyes of ender"
    assert tracker.reached[9].elapsed_s == 450.0


def test_zero_crystal_count_without_bot_near_origin_does_not_mark_step_12() -> None:
    tracker = LadderTracker()
    tracker.process_crystal_count(3, elapsed_s=800.0)
    tracker.process_position("Gunther", "the_end", x=100.0, z=0.0, elapsed_s=805.0)
    tracker.process_crystal_count(0, elapsed_s=810.0)

    assert 12 not in tracker.reached


def test_zero_crystal_count_without_prior_positive_count_does_not_mark_step_12() -> None:
    tracker = LadderTracker()
    tracker.process_position("Gunther", "the_end", x=10.0, z=10.0, elapsed_s=800.0)
    tracker.process_crystal_count(0, elapsed_s=805.0)

    assert 12 not in tracker.reached


def test_zero_crystal_count_after_positive_with_bot_within_64_blocks_marks_step_12() -> None:
    tracker = LadderTracker()
    tracker.process_crystal_count(3, elapsed_s=800.0)
    tracker.process_position("Fireboy", "minecraft:the_end", x=40.0, z=40.0, elapsed_s=805.0)
    tracker.process_crystal_count(0, elapsed_s=820.0)

    assert 12 in tracker.reached
    assert tracker.reached[12].name == "ten crystals"
    assert tracker.reached[12].player == "Fireboy"
    assert tracker.reached[12].elapsed_s == 820.0
    assert tracker.crystal_counts == [3, 0]


def test_inventory_snapshot_backup_marks_steps() -> None:
    tracker = LadderTracker()
    tracker.process_inventory("WillSmith", ["bucket", {"name": "minecraft:flint_and_steel", "count": 1}], elapsed_s=90.0)
    tracker.process_inventory("HumanSpectator", ["ender_eye"], elapsed_s=95.0)

    assert 3 in tracker.reached
    assert 4 in tracker.reached
    assert 9 not in tracker.reached


def test_chat_claim_without_evidence_does_not_mark_step() -> None:
    tracker = LadderTracker()
    tracker.process_chat("Vihreakuula", "I just crafted 4 eyes of ender!", elapsed_s=300.0)

    assert 9 not in tracker.reached
    assert tracker.highest_step == 0
    assert len(tracker.unverified_claims) == 1
    assert tracker.unverified_claims[0].player == "Vihreakuula"
    assert tracker.unverified_claims[0].step == 9


def test_poll_crystals_runs_rcon_command_and_updates_step_12() -> None:
    from mcteam.ladder import CRYSTAL_RCON_COMMAND

    tracker = LadderTracker()
    tracker.process_position("Fireboy", "the_end", x=0.0, z=0.0, elapsed_s=700.0)
    commands: list[str] = []
    responses = iter(["Test passed, count: 4", "Test failed"])

    def fake_rcon(cmd: str) -> str:
        commands.append(cmd)
        return next(responses)

    assert tracker.poll_crystals(fake_rcon, elapsed_s=710.0) == 4
    assert 12 not in tracker.reached
    assert tracker.poll_crystals(fake_rcon, elapsed_s=720.0) == 0
    assert 12 in tracker.reached
    assert commands == [CRYSTAL_RCON_COMMAND, CRYSTAL_RCON_COMMAND]


def test_polling_interval_defaults_and_overrides() -> None:
    default_tracker = LadderTracker()
    assert default_tracker.stats_poll_interval_s == 30.0
    assert default_tracker.crystal_poll_interval_s == 10.0

    custom_tracker = LadderTracker(stats_poll_interval_s=15.0, crystal_poll_interval_s=5.0)
    assert custom_tracker.stats_poll_interval_s == 15.0
    assert custom_tracker.crystal_poll_interval_s == 5.0


def test_poll_crystals_skips_rcon_when_no_bot_in_end() -> None:
    tracker = LadderTracker()
    tracker.process_position("Gunther", "the_nether", x=0.0, z=0.0, elapsed_s=100.0)
    commands: list[str] = []

    result = tracker.poll_crystals(lambda cmd: commands.append(cmd) or "Test passed, count: 10", elapsed_s=110.0)
    assert result is None
    assert commands == []


def test_async_pollers_run_and_stop_cleanly(tmp_path) -> None:
    world_dir = tmp_path / "world"
    (world_dir / "stats").mkdir(parents=True)
    tracker = LadderTracker(stats_poll_interval_s=0.01, crystal_poll_interval_s=0.01)
    tracker.process_position("Fireboy", "the_end", x=0.0, z=0.0, elapsed_s=1.0)

    save_calls = 0
    crystal_calls = 0

    def fake_save() -> None:
        nonlocal save_calls
        save_calls += 1

    def fake_rcon(_cmd: str) -> str:
        nonlocal crystal_calls
        crystal_calls += 1
        return "Test passed, count: 2"

    async def run_both() -> None:
        stop_event = asyncio.Event()
        stats_task = asyncio.create_task(tracker.run_stats_poller(world_dir, fake_save, stop_event))
        crystal_task = asyncio.create_task(tracker.run_crystal_poller(fake_rcon, stop_event))
        await asyncio.sleep(0.035)
        stop_event.set()
        await asyncio.gather(stats_task, crystal_task)

    asyncio.run(run_both())
    assert save_calls >= 2
    assert crystal_calls >= 2


def test_process_chat_ignores_non_claim_coordination_chat() -> None:
    tracker = LadderTracker()
    for msg in (
        "Can you craft a bucket?",
        "Looking for a fortress",
        "Need ender pearls",
        "I'm going to craft eyes of ender",
    ):
        tracker.process_chat("Gunther", msg, elapsed_s=10.0)
    assert tracker.unverified_claims == []


def test_process_chat_records_multiple_claims_in_one_message() -> None:
    tracker = LadderTracker()
    tracker.process_chat("Vihreakuula", "We found the stronghold and entered the End!", elapsed_s=250.0)
    assert tracker.reached == {}
    assert [claim.step for claim in tracker.unverified_claims] == [10, 11]


def test_process_chat_records_claim_followed_by_question() -> None:
    tracker = LadderTracker()
    tracker.process_chat("Vihreakuula", "I crafted eyes of ender! Ready?", elapsed_s=260.0)
    assert 9 not in tracker.reached
    assert [claim.step for claim in tracker.unverified_claims] == [9]


def test_poll_stats_skips_malformed_json_file(tmp_path) -> None:
    world_dir = tmp_path / "world"
    stats_dir = world_dir / "stats"
    stats_dir.mkdir(parents=True)
    (stats_dir / f"{offline_uuid('Gunther')}.json").write_text("{truncated", encoding="utf-8")
    (stats_dir / f"{offline_uuid('Fireboy')}.json").write_text(
        json.dumps({"stats": None}),
        encoding="utf-8",
    )
    (stats_dir / f"{offline_uuid('WillSmith')}.json").write_text(
        json.dumps({"stats": {"minecraft:crafted": {"minecraft:bucket": 1}}}),
        encoding="utf-8",
    )

    tracker = LadderTracker()
    tracker.poll_stats(world_dir, elapsed_s=120.0)
    assert 3 in tracker.reached
    assert tracker.reached[3].player == "WillSmith"
