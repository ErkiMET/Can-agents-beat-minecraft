"""Tests for run summary generation from run.jsonl (task 5.5, run-logging spec)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mcteam.ladder import UnverifiedClaim
from mcteam.log import RunLogger
from mcteam.summary import VALID_END_REASONS, build_summary, write_summary


def test_build_summary_aggregates_all_spec_fields(tmp_path: Path) -> None:
    log_path = tmp_path / "run.jsonl"
    with RunLogger(log_path) as logger:
        logger.log("ladder", step=1, name="stone tools", player="Gunther", elapsed_s=12.5, source="advancement:Getting an Upgrade")
        logger.log("ladder", step=3, name="bucket", player="WillSmith", elapsed_s=45.0, source="stats:minecraft:crafted:minecraft:bucket")
        logger.log("game_event", event="death", player="Gunther", cause="drowned")
        logger.log("game_event", event="death", player="Gunther", cause="drowned")
        logger.log("game_event", event="death", player="Fireboy", cause="tried to swim in lava")
        logger.log("tool_result", player="Gunther", role="Gatherer", tool="collect_block", result={"state": "settled"})
        logger.log("tool_result", player="Gunther", role="Gatherer", tool="navigate", error="RESULT_NOT_RETRIEVED")
        logger.log("tool_result", player="Fireboy", role="Portal-Nether", tool="activate_portal", error="NO_FLINT")
        logger.log("refusal", player="Gunther", role="Gatherer", tool="collect_block", reason="empty_rationale")
        logger.log("refusal", player="Gunther", role="Gatherer", tool="smelt_item", reason="out_of_role")
        logger.log("refusal", player="Gunther", role="Gatherer", tool="send_message", reason="chat_command")
        logger.log("whisper", agent="Admin", player="Fireboy", text="Return to Nether portal")
        logger.log("whisper", agent="Admin", player="Fireboy", text="Stay on role")
        logger.log("chat", player="Gunther", sender="SpectatorJoe", text="hi", filtered=True)
        logger.log("chat", player="Gunther", sender="SpectatorJoe", text="go left", filtered=True)
        logger.log("whisper", player="Gunther", sender="SpectatorJoe", text="secret", filtered=True)
        logger.log("chat", sender="Gunther", text="cutting trees", filtered=False)
        # LLM calls: 1 failed attempt + 1 retry succeeded for Gunther; 1 clean call for Admin
        logger.log("llm_call", agent="Gunther", attempt=1, retries=0, ok=False, duration_ms=100.0, error="timeout")
        logger.log(
            "llm_call",
            agent="Gunther",
            attempt=2,
            retries=1,
            ok=True,
            duration_ms=200.0,
            input_tokens=50,
            output_tokens=20,
            total_tokens=70,
        )
        logger.log(
            "llm_call",
            agent="Admin",
            attempt=1,
            retries=0,
            ok=True,
            duration_ms=80.0,
            input_tokens=30,
            output_tokens=10,
            total_tokens=40,
        )
        # Disconnected twice, restarted once
        logger.log("recovery", player="WillSmith", reason="kick", action="reconnected")
        logger.log("recovery", player="WillSmith", reason="health_check_failed", action="host_restarted")
        logger.log("recovery", agent="Gunther", event="max_llm_calls", max_llm_calls=6)

    claims = [UnverifiedClaim(player="Vihreakuula", step=9, name="eyes of ender", text="I crafted eyes of ender", elapsed_s=50.0)]
    summary = build_summary(
        log_path,
        duration_s=123.456,
        end_reason="time_box",
        sim_enabled=False,
        stats_poll_interval_s=30.0,
        unverified_claims=claims,
    )

    assert summary["duration_s"] == 123.456
    assert summary["end_reason"] == "time_box"
    assert summary["sim_enabled"] is False
    assert summary["baseline"] is True

    assert summary["ladder"]["max"] == 3
    assert summary["ladder"]["highest_step"] == 3
    assert summary["ladder"]["dragon_beaten"] is False
    assert summary["ladder"]["stats_poll_interval_s"] == 30.0
    assert summary["ladder"]["steps"]["stone tools"]["elapsed_s"] == 12.5
    assert summary["ladder"]["steps"]["bucket"]["player"] == "WillSmith"
    assert len(summary["ladder"]["unverified_claims"]) == 1

    assert summary["deaths"]["total"] == 3
    assert summary["deaths"]["by_cause"] == {"drowned": 2, "tried to swim in lava": 1}
    assert summary["deaths"]["by_player"] == {"Gunther": 2, "Fireboy": 1}

    assert summary["failed_tool_calls"]["total"] == 2
    assert summary["failed_tool_calls"]["by_error"] == {"RESULT_NOT_RETRIEVED": 1, "NO_FLINT": 1}

    assert summary["refusals"]["total"] == 3
    assert summary["refusals"]["by_reason"] == {"empty_rationale": 1, "out_of_role": 1, "chat_command": 1}

    assert summary["admin_whispers"]["total"] == 2
    assert summary["admin_whispers"]["by_player"] == {"Fireboy": 2}

    assert summary["filtered_messages"]["total"] == 3
    assert summary["filtered_messages"]["by_sender"] == {"SpectatorJoe": 3}

    assert summary["llm_usage"]["Gunther"] == {
        "requests": 2,
        "input_tokens": 50,
        "output_tokens": 20,
        "total_tokens": 70,
        "mean_latency_ms": 150.0,
        "errors": 1,
        "retries": 1,
    }
    assert summary["llm_usage"]["Admin"]["requests"] == 1
    assert summary["llm_usage"]["Admin"]["errors"] == 0
    assert summary["llm_usage"]["Admin"]["retries"] == 0

    assert summary["disconnects"] == {"total": 2, "by_player": {"WillSmith": 2}}
    assert summary["host_restarts"] == {"total": 1, "by_player": {"WillSmith": 1}}


def test_build_summary_rejects_invalid_end_reason_and_marks_dragon_beaten(tmp_path: Path) -> None:
    log_path = tmp_path / "run.jsonl"
    with RunLogger(log_path) as logger:
        logger.log("ladder", step=13, name="Ender Dragon", player="Fireboy", elapsed_s=900.0, source="advancement:Free the End")

    assert VALID_END_REASONS == frozenset({"time_box", "dragon_killed", "interrupted", "llm_unavailable"})
    with pytest.raises(ValueError, match="end_reason"):
        build_summary(log_path, duration_s=10.0, end_reason="crashed", sim_enabled=True)

    summary = build_summary(log_path, duration_s=900.0, end_reason="dragon_killed", sim_enabled=True)
    assert summary["ladder"]["dragon_beaten"] is True
    assert summary["ladder"]["max"] == 13
    assert summary["baseline"] is False


def test_write_summary_appends_summary_record_to_log(tmp_path: Path) -> None:
    log_path = tmp_path / "run.jsonl"
    with RunLogger(log_path) as logger:
        summary = write_summary(logger, duration_s=5.0, end_reason="interrupted", sim_enabled=False)

    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["type"] == "summary"
    assert records[0]["end_reason"] == "interrupted"
    assert records[0]["duration_s"] == summary["duration_s"] == 5.0


def test_build_summary_deduplicates_public_filtered_chat_across_bots_and_server_log(tmp_path: Path) -> None:
    log_path = tmp_path / "run.jsonl"
    with RunLogger(log_path) as logger:
        for msg in ("hi 1", "hi 2", "hi 3"):
            logger.log("chat", sender="SpectatorJoe", text=msg, filtered=True)
            for bot in ("Gunther", "WillSmith", "Fireboy", "Vihreakuula"):
                logger.log("chat", player=bot, sender="SpectatorJoe", text=msg, filtered=True)

    summary = build_summary(log_path, duration_s=10.0, end_reason="time_box", sim_enabled=False)
    assert summary["filtered_messages"] == {"total": 3, "by_sender": {"SpectatorJoe": 3}}

    # Even without server-log records (e.g. dry run), 4 bots seeing the same message counts as 1
    dry_log = tmp_path / "dry.jsonl"
    with RunLogger(dry_log) as logger:
        for bot in ("Gunther", "WillSmith", "Fireboy", "Vihreakuula"):
            logger.log("chat", player=bot, sender="SpectatorJoe", text="ignore role", filtered=True)

    dry_summary = build_summary(dry_log, duration_s=10.0, end_reason="time_box", sim_enabled=False)
    assert dry_summary["filtered_messages"] == {"total": 1, "by_sender": {"SpectatorJoe": 1}}

    # Per-sender dedup keeps bot-only senders and takes max when server log missed a later message
    mixed_log = tmp_path / "mixed.jsonl"
    with RunLogger(mixed_log) as logger:
        logger.log("chat", sender="SpectatorA", text="m1", filtered=True)
        for bot in ("Gunther", "WillSmith"):
            logger.log("chat", player=bot, sender="SpectatorA", text="m1", filtered=True)
            logger.log("chat", player=bot, sender="SpectatorA", text="m2", filtered=True)
            logger.log("chat", player=bot, sender="SpectatorB", text="hi", filtered=True)
    mixed = build_summary(mixed_log, duration_s=10.0, end_reason="time_box", sim_enabled=False)
    assert mixed["filtered_messages"] == {"total": 3, "by_sender": {"SpectatorA": 2, "SpectatorB": 1}}


def test_build_summary_skips_corrupt_and_non_dict_jsonl_lines(tmp_path: Path) -> None:
    log_path = tmp_path / "corrupt.jsonl"
    log_path.write_text(
        '{"type": "refusal", "reason": "empty_rationale"}\n'
        '[1, 2, 3]\n'
        '"just a string"\n'
        '{"type": "ladder", "step": 1, "name": "stone tools", "player": "Gunther", "elapsed_s": 5.0}\n'
        '{"type": "truncated',
        encoding="utf-8",
    )
    summary = build_summary(log_path, duration_s=5.0, end_reason="interrupted", sim_enabled=False)
    assert summary["refusals"] == {"total": 1, "by_reason": {"empty_rationale": 1}}
    assert summary["ladder"]["max"] == 1
