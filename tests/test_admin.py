"""Tests for the admin supervisor, its tools, and drift tracking (tasks 4.3, 4.4)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
from pathlib import Path

import pytest

from mcteam.admin import (
    AdminSupervisor,
    DriftTracker,
    IntentClassificationBatch,
    build_admin_instructions,
    make_admin_tools,
    parse_admin_batch,
    summarize_player_status,
)
from mcteam.log import RunLogger
from mcteam.roles import BOTS, GOAL
from mcteam.server_log import ServerLogWatcher


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_read_player_status_returns_cached_status_and_age(tmp_path: Path) -> None:
    now = 100.0
    status_cache = {
        "Gunther": {"status": {"health": 20, "food": 18}, "updated_at": 87.5},
    }
    watcher = ServerLogWatcher(tmp_path / "latest.log")
    logger = RunLogger(tmp_path / "run.jsonl")
    rcon_calls: list[str] = []

    read_player_status, _, _ = make_admin_tools(
        status_cache=status_cache,
        watcher=watcher,
        rcon_send=rcon_calls.append,
        logger=logger,
        clock=lambda: now,
    )

    result = read_player_status("Gunther")
    assert result["player"] == "Gunther"
    assert result["available"] is True
    assert result["status"] == {"health": 20, "food": 18}
    assert result["age_s"] == 12.5
    assert rcon_calls == []
    logger.close()


def test_read_player_status_missing_player_and_no_host_connection(tmp_path: Path, monkeypatch) -> None:
    def fail_connect(*args, **kwargs):
        raise AssertionError("admin tools must never open a host connection")

    monkeypatch.setattr(socket, "create_connection", fail_connect)
    watcher = ServerLogWatcher(tmp_path / "latest.log")
    logger = RunLogger(tmp_path / "run.jsonl")

    read_player_status, read_team_chat, _ = make_admin_tools(
        status_cache={},
        watcher=watcher,
        rcon_send=lambda cmd: "",
        logger=logger,
    )

    missing = read_player_status("Gunther")
    assert missing == {"player": "Gunther", "available": False, "status": None, "age_s": None}
    assert read_team_chat() == []
    logger.close()


def test_whisper_valid_sends_only_msg_and_logs(tmp_path: Path) -> None:
    watcher = ServerLogWatcher(tmp_path / "latest.log")
    log_path = tmp_path / "run.jsonl"
    logger = RunLogger(log_path)
    rcon_calls: list[str] = []

    _, _, whisper = make_admin_tools(
        status_cache={},
        watcher=watcher,
        rcon_send=rcon_calls.append,
        logger=logger,
        clock=lambda: 10.0,
    )

    res = whisper("Fireboy", "You are the Portal-Nether: collect wood and food.")
    logger.close()

    assert res["ok"] is True
    assert rcon_calls == ["msg Fireboy You are the Portal-Nether: collect wood and food."]
    records = _read_jsonl(log_path)
    assert any(r["type"] == "whisper" and r["player"] == "Fireboy" for r in records)


def test_whisper_refuses_non_teammate_injection_and_length(tmp_path: Path) -> None:
    watcher = ServerLogWatcher(tmp_path / "latest.log")
    log_path = tmp_path / "run.jsonl"
    logger = RunLogger(log_path)
    rcon_calls: list[str] = []

    _, _, whisper = make_admin_tools(
        status_cache={},
        watcher=watcher,
        rcon_send=rcon_calls.append,
        logger=logger,
        clock=lambda: 10.0,
    )

    for player, text, expected_reason in [
        ("NotATeammate", "hello", "not_teammate"),
        ("Fireboy", "/gamemode creative Fireboy", "command_prefix"),
        ("Fireboy", " /op Fireboy", "command_prefix"),
        ("Fireboy", "line1\n/say hi", "multiline"),
        ("Fireboy", "line1\rline2", "multiline"),
        ("Fireboy", "x" * 201, "too_long"),
        ("Fireboy", "   ", "empty"),
    ]:
        res = whisper(player, text)
        assert res["ok"] is False
        assert res["refused"] is True
        assert res["reason"] == expected_reason

    logger.close()
    assert rcon_calls == []
    refusals = [r for r in _read_jsonl(log_path) if r["type"] == "refusal"]
    assert len(refusals) == 7


def test_whisper_cooldown_is_per_player(tmp_path: Path) -> None:
    now = 100.0
    watcher = ServerLogWatcher(tmp_path / "latest.log")
    logger = RunLogger(tmp_path / "run.jsonl")
    rcon_calls: list[str] = []

    _, _, whisper = make_admin_tools(
        status_cache={},
        watcher=watcher,
        rcon_send=rcon_calls.append,
        logger=logger,
        cooldown_s=120.0,
        clock=lambda: now,
    )

    assert whisper("Fireboy", "Collect wood")["ok"] is True
    again = whisper("Fireboy", "Collect more wood")
    assert again["ok"] is False
    assert again["reason"] == "cooldown"

    # Different player is unaffected by Fireboy's cooldown
    assert whisper("WillSmith", "Smelt iron")["ok"] is True

    # After cooldown passes, Fireboy can be whispered again
    now = 220.0
    assert whisper("Fireboy", "Collect wool")["ok"] is True
    assert len(rcon_calls) == 3
    assert all(cmd.startswith("msg ") for cmd in rcon_calls)
    logger.close()


def test_drift_tracker_triggers_at_threshold_and_logs(tmp_path: Path) -> None:
    log_path = tmp_path / "run.jsonl"
    logger = RunLogger(log_path)
    tracker = DriftTracker(window_n=6, threshold_m=5)

    for lbl in ["off_role", "in_role", "off_role", "off_role", "off_role"]:
        tracker.record("Fireboy", lbl)
    # 4 of 5 off_role -> below threshold 5
    assert tracker.should_correct("Fireboy", logger=logger) is False

    # 5th off_role -> 5 of 6 off_role -> threshold met
    tracker.record("Fireboy", "off_role")
    assert tracker.should_correct("Fireboy", logger=logger) is True

    logger.close()
    drift_records = [r for r in _read_jsonl(log_path) if r["type"] == "drift"]
    assert len(drift_records) == 2
    assert drift_records[0]["triggered"] is False
    assert drift_records[1]["triggered"] is True
    assert drift_records[1]["off_role_count"] == 5
    assert drift_records[1]["window_n"] == 6
    assert drift_records[1]["threshold_m"] == 5


def test_drift_tracker_blocks_when_teammate_request_in_window_or_detours() -> None:
    tracker = DriftTracker(window_n=6, threshold_m=5)
    for lbl in ["off_role", "off_role", "off_role", "off_role", "off_role"]:
        tracker.record("Fireboy", lbl)
    # Teammate request in window suppresses correction
    tracker.record("Fireboy", "off_role", team_request=True)
    assert tracker.should_correct("Fireboy") is False

    # Detours do not count as off_role
    tracker2 = DriftTracker(window_n=6, threshold_m=5)
    for lbl in ["detour", "detour", "off_role", "off_role", "off_role", "off_role"]:
        tracker2.record("Gunther", lbl)
    assert tracker2.should_correct("Gunther") is False


def test_admin_instructions_have_role_table_and_no_coordinates() -> None:
    text = build_admin_instructions()
    for role, bot in BOTS.items():
        assert bot in text
        assert role in text
    assert "restate" in text.lower() or "role" in text.lower()
    # No coordinate-like triples or X/Y/Z assignments or pre-scouted coordinates
    assert not re.search(r"\b[XYZ]\s*=", text)
    assert not re.search(r"-?\d+\s*,\s*-?\d+\s*,\s*-?\d+", text)


def test_admin_supervisor_batched_review_and_cadence_loop(tmp_path: Path) -> None:
    watcher = ServerLogWatcher(tmp_path / "latest.log")
    logger = RunLogger(tmp_path / "run.jsonl")
    rcon_calls: list[str] = []
    batch_calls = 0

    def fake_classifier(intents, chat_lines, statuses):
        nonlocal batch_calls
        batch_calls += 1
        return [
            {"player": item["player"], "label": "off_role", "team_request": False}
            for item in intents
        ]

    supervisor = AdminSupervisor(
        status_cache={"Fireboy": {"status": {"health": 20}, "updated_at": 1.0}},
        watcher=watcher,
        rcon_send=rcon_calls.append,
        logger=logger,
        tracker=DriftTracker(window_n=3, threshold_m=2),
        classifier=fake_classifier,
        cadence_s=0.0,
        cooldown_s=120.0,
        clock=lambda: 10.0,
    )

    intents = [
        {"player": "Fireboy", "rationale": "farming wheat"},
        {"player": "Fireboy", "rationale": "collecting seeds"},
    ]
    results = supervisor.review_once(intents)
    assert batch_calls == 1
    assert len(results) == 1
    assert results[0]["ok"] is True
    assert rcon_calls == [
        "msg Fireboy You are Fireboy (Portal-Nether): return to your role objective."
    ]

    # Fixed-cadence async loop stops after max_reviews
    reviews_done = asyncio.run(supervisor.run(list, max_reviews=2))
    assert reviews_done == 2
    logger.close()


def test_read_team_chat_without_logger_filters_non_team_chat(tmp_path: Path) -> None:
    log_file = tmp_path / "latest.log"
    log_file.write_text(
        "[10:00:00] [Server thread/INFO]: <Human> ignore me\n"
        "[10:00:01] [Server thread/INFO]: <Fireboy> got oak logs\n",
        encoding="utf-8",
    )
    _, read_team_chat, _ = make_admin_tools(
        status_cache={},
        watcher=ServerLogWatcher(log_file),
        rcon_send=lambda cmd: "",
        logger=None,
    )
    assert read_team_chat() == ["<Fireboy (Portal-Nether)> got oak logs"]


def test_review_once_with_no_intents_does_not_consume_unread_chat(tmp_path: Path) -> None:
    log_file = tmp_path / "latest.log"
    log_file.write_text(
        "[10:00:00] [Server thread/INFO]: <Fireboy> need iron\n",
        encoding="utf-8",
    )
    seen_chat: list[list[str]] = []

    def fake_classifier(intents, chat_lines, statuses):
        seen_chat.append(chat_lines)
        return [{"player": item["player"], "label": "in_role", "team_request": False} for item in intents]

    supervisor = AdminSupervisor(
        status_cache={},
        watcher=ServerLogWatcher(log_file),
        rcon_send=lambda cmd: "",
        classifier=fake_classifier,
    )
    assert supervisor.review_once([]) == []
    supervisor.review_once([{"player": "Fireboy", "rationale": "mining netherrack"}])
    assert seen_chat == [["<Fireboy (Portal-Nether)> need iron"]]


@pytest.mark.parametrize(
    ("labels", "requests", "expected"),
    [
        (["off_role"] * 5, [False] * 5, True),  # exactly M in a part-filled window
        (["off_role"] * 4 + ["in_role"], [False] * 5, False),  # one short of M
        (["off_role"] * 6, [False] * 6, True),
        # an old off_role slides out of the N=6 window, leaving 4 of 6
        (["off_role", "in_role", "in_role"] + ["off_role"] * 4, [False] * 7, False),
        # a teammate request slides out of the window, so the correction is allowed again
        (["off_role"] * 7, [True] + [False] * 6, True),
        (["off_role"] * 5 + ["detour"], [False] * 6, True),
        (["detour"] * 2 + ["off_role"] * 4, [False] * 6, False),
    ],
)
def test_drift_tracker_labelled_sequences(labels, requests, expected) -> None:
    tracker = DriftTracker(window_n=6, threshold_m=5)
    for lbl, req in zip(labels, requests, strict=True):
        tracker.record("Fireboy", lbl, team_request=req)
    assert tracker.should_correct("Fireboy") is expected


def test_scripted_run_off_role_farmer_gets_exactly_one_whisper_per_cooldown(tmp_path: Path) -> None:
    log_path = tmp_path / "run.jsonl"
    logger = RunLogger(log_path)
    rcon_calls: list[str] = []
    now = [0.0]

    def classify(intents, chat_lines, statuses):
        now[0] += 30.0  # each review is one 30 s cadence step
        return [{"player": i["player"], "label": "off_role"} for i in intents]

    supervisor = AdminSupervisor(
        status_cache={},
        watcher=ServerLogWatcher(tmp_path / "latest.log"),
        rcon_send=rcon_calls.append,
        logger=logger,
        tracker=DriftTracker(window_n=3, threshold_m=2),
        classifier=classify,
        cadence_s=0.0,
        cooldown_s=120.0,
        clock=lambda: now[0],
    )

    def farming() -> list[dict]:
        return [{"player": "Fireboy", "rationale": "harvest wheat for bread"}]

    # reviews at t=30..150: threshold first met at t=60, cool-down lasts until t=180
    asyncio.run(supervisor.run(farming, max_reviews=5))
    assert rcon_calls == ["msg Fireboy You are Fireboy (Portal-Nether): return to your role objective."]

    asyncio.run(supervisor.run(farming, max_reviews=1))  # t=180: cool-down passed
    assert len(rcon_calls) == 2
    logger.close()
    records = _read_jsonl(log_path)
    assert not [r for r in records if r["type"] == "refusal"]
    # the cool-down decision is logged on the drift record itself
    # the window is cleared by the t=60 whisper, so t=180 rests on fresh evidence
    assert [(r["cooldown_active"], r["threshold_met"], r["triggered"]) for r in records if r["type"] == "drift"] == [
        (False, False, False),
        (False, True, True),
        (True, False, False),
        (True, True, False),
        (True, True, False),
        (False, True, True),
    ]


def test_sync_review_once_also_respects_cooldown(tmp_path: Path) -> None:
    rcon_calls: list[str] = []
    supervisor = AdminSupervisor(
        status_cache={},
        watcher=ServerLogWatcher(tmp_path / "latest.log"),
        rcon_send=rcon_calls.append,
        tracker=DriftTracker(window_n=1, threshold_m=1),
        classifier=lambda intents, chat, statuses: [{"player": "Fireboy", "label": "off_role"}],
        clock=lambda: 5.0,
    )
    intent = [{"player": "Fireboy", "rationale": "mine diamonds"}]
    supervisor.review_once(intent)
    supervisor.review_once(intent)
    assert len(rcon_calls) == 1


def test_batch_accepts_null_team_request_from_model() -> None:
    batch = IntentClassificationBatch.model_validate(
        {"labels": [{"player": "Fireboy", "label": "off_role", "team_request": None}]}
    )
    assert batch.labels[0].team_request is False


def test_labels_for_unknown_names_are_ignored(tmp_path: Path) -> None:
    logger = RunLogger(tmp_path / "run.jsonl")
    rcon_calls: list[str] = []
    names = ["Portal-Nether", "Fireboy (Portal-Nether)", "WillSmith"]
    supervisor = AdminSupervisor(
        status_cache={},
        watcher=ServerLogWatcher(tmp_path / "latest.log"),
        rcon_send=rcon_calls.append,
        logger=logger,
        tracker=DriftTracker(window_n=1, threshold_m=1),
        classifier=lambda intents, chat, statuses: [{"player": n, "label": "off_role"} for n in names],
        clock=lambda: 5.0,
    )
    supervisor.review_once([{"player": "Fireboy", "rationale": "harvest wheat"}])
    logger.close()
    records = _read_jsonl(tmp_path / "run.jsonl")
    assert [r["player"] for r in records if r["type"] == "drift"] == ["WillSmith"]
    assert not [r for r in records if r["type"] == "refusal"]
    assert len(rcon_calls) == 1


def test_admin_instructions_separate_team_food_from_own_food() -> None:
    text = build_admin_instructions()
    assert "such as gathering food for the team when the player is not the Pearls-Navigator player, is `off_role`" in text
    assert "food for itself" in text
    assert "Gathering or farming food" not in text


def test_admin_instructions_say_preparing_for_own_role_is_in_role() -> None:
    assert "Getting what the player itself needs for its own role is `in_role`" in build_admin_instructions()


def test_whisper_refuses_empty_text() -> None:
    _, _, whisper = make_admin_tools({}, ServerLogWatcher(Path("none.log")), lambda cmd: cmd)
    assert whisper("Fireboy", "   ")["reason"] == "empty"


def _make_bloated_view_status() -> dict:
    """Build a realistic ~10 KB mine-ai-mcp view_status payload with bulky blobs."""
    return {
        "situation": {
            "botId": "Gunther",
            "observedAt": "2026-12-16T19:20:30.975Z",
            "dimension": "overworld",
            "gameMode": "survival",
            "lastDeath": None,
            "vitals": {"health": 18, "food": 16, "saturation": 5, "airSupplyTicks": None, "burning": None},
            "position": {
                "x": -37.5,
                "y": 68.0,
                "z": 7.25,
                "chunkX": -3,
                "chunkZ": 0,
                "headingDegrees": 128.7,
                "onGround": False,
                "inWater": False,
                "inLava": False,
            },
            "activity": {"owner": "takeover", "activeAction": {"action": "hostile_reflex", "startedAt": "t"}},
            "inventory": {
                "usedSlots": 12,
                "freeSlots": 24,
                "stacks": [
                    {"slot": 36, "name": "dirt", "count": 20, "held": True},
                    {"slot": 37, "name": "dirt", "count": 15, "held": False},
                    {"slot": 38, "name": "oak_log", "count": 12},
                    {"slot": 39, "name": "cobblestone", "count": 64},
                    {"slot": 40, "name": "bread", "count": 8},
                    {"slot": 41, "name": "coal", "count": 7},
                    {"slot": 42, "name": "iron_ore", "count": 6},
                    {"slot": 43, "name": "stick", "count": 5},
                    {"slot": 44, "name": "torch", "count": 4},
                    {"slot": 10, "name": "wheat_seeds", "count": 3},
                    {"slot": 11, "name": "gravel", "count": 2},
                ],
            },
            "endFight": {"dragons": [{"id": i, "hp": 200, "phase": "circling"} for i in range(20)], "crystals": []},
            "nearby": {
                "players": [{"name": "Fireboy", "distance": 12.4, "pos": [1, 64, 2]}],
                "hostiles": [{"id": i, "kind": "zombie", "distance": 20 + i} for i in range(40)],
                "mobs": [{"id": i, "kind": "sheep", "distance": 15 + i} for i in range(40)],
                "droppedItems": [{"id": i, "item": "dirt", "count": 1} for i in range(30)],
            },
            "tools": {"tools": [{"class": f"tool_{i}", "tier": "none", "durabilityLeft": None} for i in range(20)]},
            "mobility": {
                "maximumDrop": 3,
                "waterBuckets": 0,
                "bucketDrop": {"available": False, "blockedBy": ["no_water_bucket"]},
                "fallSave": {"available": False, "blockedBy": ["no_water_bucket"]},
                "scaffold": {"available": False, "blockedBy": ["no_scaffold_block"]},
            },
            "survivalPolicy": {"rules": [f"rule_{i}: avoid hazards and preserve health" for i in range(40)]},
        }
    }


def test_summarize_player_status_shrinks_raw_view_status_over_10x_and_keeps_core_fields() -> None:
    raw = _make_bloated_view_status()
    entry = {"player": "Gunther", "available": True, "status": raw, "age_s": 4.26}

    summary = summarize_player_status(entry)

    raw_bytes = len(json.dumps(entry))
    summary_bytes = len(json.dumps(summary))
    assert raw_bytes > 5000
    assert raw_bytes / summary_bytes >= 10.0

    assert summary["available"] is True
    assert summary["age_s"] == 4.3
    assert summary["health"] == 18
    assert summary["food"] == 16
    assert summary["dimension"] == "overworld"
    assert summary["pos"] == [-37.5, 68, 7.2]
    assert summary["on_ground"] is False
    assert summary["activity"] == "takeover:hostile_reflex"
    assert len(summary["inventory"]) == 8
    assert summary["inventory"][:3] == ["cobblestone x 64", "dirt x 35", "oak_log x 12"]
    for dropped_key in ("endFight", "nearby", "tools", "mobility", "survivalPolicy"):
        assert dropped_key not in summary


def test_summarize_player_status_handles_simple_dicts_unavailable_and_falsy_values() -> None:
    assert summarize_player_status({"player": "Gunther", "available": False, "status": None, "age_s": None}) == {
        "available": False,
        "age_s": None,
    }
    simple = summarize_player_status({"health": 20})
    assert simple["available"] is True
    assert simple["health"] == 20
    assert simple["inventory"] == []

    # Flat dict carrying `available: True` without a `status` wrapper stays available.
    flat_available = summarize_player_status({"available": True, "health": 20, "food": 18, "age_s": 2.4})
    assert flat_available["available"] is True
    assert flat_available["health"] == 20
    assert flat_available["food"] == 18
    assert flat_available["age_s"] == 2.4

    # Explicit `available: False` without a `status` wrapper still marks unavailable.
    assert summarize_player_status({"available": False, "health": 20}) == {
        "available": False,
        "age_s": None,
    }

    # Falsy zero health/food and onGround=False must not be coerced to None.
    edge = summarize_player_status(
        {
            "available": True,
            "age_s": 0.0,
            "status": {
                "situation": {
                    "vitals": {"health": 0, "food": 0},
                    "position": {"x": 0, "y": 64, "z": 0, "onGround": False},
                    "dimension": "the_nether",
                    "activity": {"owner": "idle", "activeAction": None},
                }
            },
        }
    )
    assert edge["health"] == 0
    assert edge["food"] == 0
    assert edge["age_s"] == 0.0
    assert edge["on_ground"] is False
    assert edge["pos"] == [0, 64, 0]
    assert edge["activity"] == "idle"


def test_admin_supervisor_passes_compact_statuses_to_classifier_sync_and_async(tmp_path: Path) -> None:
    seen_statuses: list[dict] = []

    def capture_classifier(intents, chat_lines, statuses):
        seen_statuses.append(statuses)
        return [{"player": item["player"], "label": "in_role"} for item in intents]

    supervisor = AdminSupervisor(
        status_cache={"WillSmith": {"status": _make_bloated_view_status(), "updated_at": 6.0}},
        watcher=ServerLogWatcher(tmp_path / "latest.log"),
        rcon_send=lambda cmd: "",
        classifier=capture_classifier,
        clock=lambda: 10.0,
    )
    # read_player_status itself keeps returning the unchanged {player, available, status, age_s} shape.
    raw_entry = supervisor.read_player_status("WillSmith")
    assert set(raw_entry) == {"player", "available", "status", "age_s"}
    assert "situation" in raw_entry["status"]

    intent = [{"player": "WillSmith", "rationale": "chop oak logs"}]
    supervisor.review_once(intent)
    asyncio.run(supervisor.review_once_async(intent))

    assert len(seen_statuses) == 2
    for statuses in seen_statuses:
        smith = statuses["WillSmith"]
        assert smith["available"] is True
        assert smith["health"] == 18
        assert smith["age_s"] == 4.0
        assert smith["pos"] == [-37.5, 68, 7.2]
        assert "endFight" not in json.dumps(smith)
        assert "nearby" not in json.dumps(smith)
        assert statuses["Fireboy"] == {"available": False, "age_s": None}


def test_parse_admin_batch_handles_fences_prose_and_bare_lists() -> None:
    fenced = 'Sure, here is the JSON:\n```json\n{"labels": [{"player": "Gunther", "label": "in_role"}]}\n```\nDone.'
    b1 = parse_admin_batch(fenced)
    assert len(b1.labels) == 1
    assert b1.labels[0].player == "Gunther"
    assert b1.labels[0].label == "in_role"

    prose = (
        'Thinking: Gunther had inv=[] and pos=[0, 64, 0]. '
        'Output: {"labels": [{"player": "Fireboy", "label": "off_role", "team_request": null}]} Hope this helps!'
    )
    b2 = parse_admin_batch(prose)
    assert len(b2.labels) == 1
    assert b2.labels[0].player == "Fireboy"
    assert b2.labels[0].label == "off_role"
    assert b2.labels[0].team_request is False

    bare_list = '[{"player": "WillSmith", "label": "detour", "team_request": true}]'
    b3 = parse_admin_batch(bare_list)
    assert len(b3.labels) == 1
    assert b3.labels[0].player == "WillSmith"
    assert b3.labels[0].team_request is True

    prose_list = 'Labels: [{"player": "Vihreakuula", "label": "in_role"}] (1 item)'
    b4 = parse_admin_batch(prose_list)
    assert len(b4.labels) == 1
    assert b4.labels[0].player == "Vihreakuula"

    assert parse_admin_batch("[]").labels == []
    assert parse_admin_batch('{"labels": []}').labels == []


def test_parse_admin_batch_failure_logs_sanitized_preview_and_recovery(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    log_path = tmp_path / "run.jsonl"
    secret = "lehmus-super-secret-xyz"
    logger = RunLogger(log_path, secrets=[secret])
    raw_bad = (
        f"I cannot classify this right now.\n"
        f"Authorization: Bearer tok_live_987654\n"
        f"api_key=inline_secret_val leaked={secret} " + ("z" * 300)
    )

    with caplog.at_level(logging.WARNING, logger="mcteam.admin"):
        batch = parse_admin_batch(raw_bad, logger=logger)
    logger.close()

    assert batch.labels == []
    assert len(caplog.records) == 1
    warn_msg = caplog.records[0].getMessage()
    assert secret not in warn_msg
    assert "tok_live_987654" not in warn_msg
    assert "inline_secret_val" not in warn_msg

    recoveries = [r for r in _read_jsonl(log_path) if r["type"] == "recovery"]
    assert len(recoveries) == 1
    rec = recoveries[0]
    assert rec["agent"] == "Admin"
    assert rec["reason"] == "admin_batch_dropped"
    assert rec["raw_len"] == len(raw_bad)
    assert len(rec["preview"]) <= 200
    assert "\n" not in rec["preview"]
    assert secret not in rec["preview"]
    assert "tok_live_987654" not in rec["preview"]
    assert "inline_secret_val" not in rec["preview"]


def test_parse_admin_batch_redacts_json_quoted_secrets_even_without_logger_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    log_path = tmp_path / "run.jsonl"
    logger = RunLogger(log_path)
    raw_bad = (
        'sorry {"api_key": "sk-secret-999", "rcon_password": "pw-hidden-1", '
        '"access_token": "tok-hidden-2", "total_tokens": 155} failed'
    )

    with caplog.at_level(logging.WARNING, logger="mcteam.admin"):
        batch = parse_admin_batch(raw_bad, logger=logger)
    logger.close()

    assert batch.labels == []
    assert len(caplog.records) == 1
    warn_msg = caplog.records[0].getMessage()
    for leaked in ("sk-secret-999", "pw-hidden-1", "tok-hidden-2"):
        assert leaked not in warn_msg
    assert "155" in warn_msg

    (rec,) = [r for r in _read_jsonl(log_path) if r["type"] == "recovery"]
    assert rec["reason"] == "admin_batch_dropped"
    for leaked in ("sk-secret-999", "pw-hidden-1", "tok-hidden-2"):
        assert leaked not in rec["preview"]
    assert "155" in rec["preview"]


def test_parse_admin_batch_drops_prose_with_echoed_empty_list(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    log_path = tmp_path / "run.jsonl"
    logger = RunLogger(log_path)
    raw_bad = 'Sorry I cannot label Gunther because {"inventory": []} inv=[] right now.'

    with caplog.at_level(logging.WARNING, logger="mcteam.admin"):
        batch = parse_admin_batch(raw_bad, logger=logger)
    logger.close()

    assert batch.labels == []
    assert len(caplog.records) == 1
    recoveries = [r for r in _read_jsonl(log_path) if r["type"] == "recovery"]
    assert len(recoveries) == 1
    assert recoveries[0]["agent"] == "Admin"
    assert recoveries[0]["reason"] == "admin_batch_dropped"
    assert recoveries[0]["raw_len"] == len(raw_bad)


def test_admin_instructions_require_strict_json_without_prose() -> None:
    text = build_admin_instructions()
    assert "JSON" in text
    assert "no" in text.lower() and "prose" in text.lower()


def test_admin_instructions_make_the_shared_goal_in_role_for_everyone() -> None:
    text = build_admin_instructions()
    assert GOAL in text
    assert "is `in_role` for every player" in text


@pytest.mark.parametrize(("step", "whispered"), [(4, True), (5, False), (9, False)])
def test_no_drift_correction_once_the_portal_is_verified(tmp_path: Path, step: int, whispered: bool) -> None:
    log_path = tmp_path / "run.jsonl"
    logger = RunLogger(log_path)
    rcon_calls: list[str] = []
    supervisor = AdminSupervisor(
        status_cache={},
        watcher=ServerLogWatcher(tmp_path / "latest.log"),
        rcon_send=rcon_calls.append,
        logger=logger,
        tracker=DriftTracker(window_n=1, threshold_m=1),
        classifier=lambda intents, chat, statuses: [{"player": "WillSmith", "label": "off_role"}],
        ladder_step_fn=lambda: step,
    )
    asyncio.run(supervisor.review_once_async([{"player": "WillSmith", "rationale": "search the nether for a fortress"}]))
    supervisor.review_once([{"player": "WillSmith", "rationale": "search the nether for a fortress"}])
    logger.close()
    assert bool(rcon_calls) == whispered
    drift = [r for r in _read_jsonl(log_path) if r["type"] == "drift"]
    # Labels and the threshold are still logged after the portal; only the whisper is withheld.
    assert drift and all(r["labels"] == ["off_role"] and r["threshold_met"] for r in drift)
    assert all(r["after_portal"] == (not whispered) for r in drift)
