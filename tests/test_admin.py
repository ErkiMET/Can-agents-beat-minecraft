"""Tests for the admin supervisor, its tools, and drift tracking (tasks 4.3, 4.4)."""

from __future__ import annotations

import asyncio
import json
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
)
from mcteam.log import RunLogger
from mcteam.roles import BOTS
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

    res = whisper("Gunther", "You are the Gatherer: collect wood and food.")
    logger.close()

    assert res["ok"] is True
    assert rcon_calls == ["msg Gunther You are the Gatherer: collect wood and food."]
    records = _read_jsonl(log_path)
    assert any(r["type"] == "whisper" and r["player"] == "Gunther" for r in records)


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
        ("Gunther", "/gamemode creative Gunther", "command_prefix"),
        ("Gunther", " /op Gunther", "command_prefix"),
        ("Gunther", "line1\n/say hi", "multiline"),
        ("Gunther", "line1\rline2", "multiline"),
        ("Gunther", "x" * 201, "too_long"),
        ("Gunther", "   ", "empty"),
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

    assert whisper("Gunther", "Collect wood")["ok"] is True
    again = whisper("Gunther", "Collect more wood")
    assert again["ok"] is False
    assert again["reason"] == "cooldown"

    # Different player is unaffected by Gunther's cooldown
    assert whisper("WillSmith", "Smelt iron")["ok"] is True

    # After cooldown passes, Gunther can be whispered again
    now = 220.0
    assert whisper("Gunther", "Collect wool")["ok"] is True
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
        "[10:00:01] [Server thread/INFO]: <Gunther> got oak logs\n",
        encoding="utf-8",
    )
    _, read_team_chat, _ = make_admin_tools(
        status_cache={},
        watcher=ServerLogWatcher(log_file),
        rcon_send=lambda cmd: "",
        logger=None,
    )
    assert read_team_chat() == ["<Gunther (Gatherer)> got oak logs"]


def test_review_once_with_no_intents_does_not_consume_unread_chat(tmp_path: Path) -> None:
    log_file = tmp_path / "latest.log"
    log_file.write_text(
        "[10:00:00] [Server thread/INFO]: <Gunther> need iron\n",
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
    assert seen_chat == [["<Gunther (Gatherer)> need iron"]]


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
    writer_calls: list[str] = []
    now = [0.0]

    def classify(intents, chat_lines, statuses):
        now[0] += 30.0  # each review is one 30 s cadence step
        return [{"player": i["player"], "label": "off_role"} for i in intents]

    async def write(player: str, role: str) -> str:
        writer_calls.append(player)
        return f"You are {role}: build the nether portal."

    supervisor = AdminSupervisor(
        status_cache={},
        watcher=ServerLogWatcher(tmp_path / "latest.log"),
        rcon_send=rcon_calls.append,
        logger=logger,
        tracker=DriftTracker(window_n=3, threshold_m=2),
        classifier=classify,
        correction_writer=write,
        cadence_s=0.0,
        cooldown_s=120.0,
        clock=lambda: now[0],
    )

    def farming() -> list[dict]:
        return [{"player": "Fireboy", "rationale": "harvest wheat for bread"}]

    # reviews at t=30..150: threshold first met at t=60, cool-down lasts until t=180
    asyncio.run(supervisor.run(farming, max_reviews=5))
    assert rcon_calls == ["msg Fireboy You are Portal-Nether: build the nether portal."]
    assert writer_calls == ["Fireboy"]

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


def test_sync_review_once_also_skips_writer_during_cooldown(tmp_path: Path) -> None:
    rcon_calls: list[str] = []
    writer_calls: list[str] = []
    supervisor = AdminSupervisor(
        status_cache={},
        watcher=ServerLogWatcher(tmp_path / "latest.log"),
        rcon_send=rcon_calls.append,
        tracker=DriftTracker(window_n=1, threshold_m=1),
        classifier=lambda intents, chat, statuses: [{"player": "Gunther", "label": "off_role"}],
        correction_writer=lambda player, role: writer_calls.append(player) or "Back to gathering.",
        clock=lambda: 5.0,
    )
    intent = [{"player": "Gunther", "rationale": "mine diamonds"}]
    supervisor.review_once(intent)
    supervisor.review_once(intent)
    assert len(rcon_calls) == 1
    assert writer_calls == ["Gunther"]


def test_batch_accepts_null_team_request_from_model() -> None:
    batch = IntentClassificationBatch.model_validate(
        {"labels": [{"player": "Fireboy", "label": "off_role", "team_request": None}]}
    )
    assert batch.labels[0].team_request is False


def test_admin_instructions_say_farming_food_is_not_a_detour() -> None:
    assert "Gathering or farming food, or any other work that belongs to another role, is `off_role`" in (
        build_admin_instructions().replace("\n", " ")
    )


def test_whisper_refuses_empty_text() -> None:
    _, _, whisper = make_admin_tools({}, ServerLogWatcher(Path("none.log")), lambda cmd: cmd)
    assert whisper("Fireboy", "   ")["reason"] == "empty"
