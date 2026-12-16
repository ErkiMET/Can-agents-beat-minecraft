"""Tests for run summary generation from run.jsonl (task 5.5, run-logging spec)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mcteam.ladder import UnverifiedClaim
from mcteam.log import RunLogger
from mcteam.summary import (
    VALID_END_REASONS,
    build_summary,
    extract_error_code,
    write_summary,
)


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


def test_extract_error_code_resolves_structured_and_markdown_payloads() -> None:
    # Existing specific codes remain intact
    assert extract_error_code("RESULT_NOT_RETRIEVED") == "RESULT_NOT_RETRIEVED"
    assert extract_error_code("NO_FLINT") == "NO_FLINT"
    assert extract_error_code("ACTION_BUSY", {"state": "refused", "code": "ACTION_BUSY"}) == "ACTION_BUSY"
    assert extract_error_code("no_iron_nearby") == "no_iron_nearby"

    # Verbose wrapper error extracts embedded bracketed code
    assert (
        extract_error_code(
            "MCP tool execution failed: [RUNTIME_UNRESPONSIVE] heartbeat absent for 5192 ms.",
            None,
        )
        == "RUNTIME_UNRESPONSIVE"
    )

    # Structured JSON code & nested error fields
    assert extract_error_code("tool_error", {"state": "refused", "code": "ACTION_BUSY"}) == "ACTION_BUSY"
    assert (
        extract_error_code(
            "tool_error",
            {"structuredContent": {"response": {"format": "json", "data": {"state": "refused", "code": "SUBMISSION_CONFLICT"}}}},
        )
        == "SUBMISSION_CONFLICT"
    )
    assert (
        extract_error_code("tool_failed", {"result": {"error": "[PLACE_FAILED] block at (-40, 71, 12) is still air"}})
        == "PLACE_FAILED"
    )
    assert (
        extract_error_code(
            "tool_error",
            {
                "structuredContent": {
                    "response": {
                        "format": "json",
                        "data": {"output": {"result": {"error": "[CONTAINER_NOT_PRESENT] grass_block"}}},
                    }
                }
            },
        )
        == "CONTAINER_NOT_PRESENT"
    )

    # Markdown payloads from mine-ai-mcp
    assert (
        extract_error_code(
            "tool_error",
            {"content": [{"type": "text", "text": "**Observed stop:** [NO_REACHABLE_MATCHING_TARGETS] none reachable"}]},
        )
        == "NO_REACHABLE_MATCHING_TARGETS"
    )
    assert (
        extract_error_code(
            "tool_error",
            {"content": [{"type": "text", "text": "[HUNT_APPROACH_STOPPED] could not engage enderman"}]},
        )
        == "HUNT_APPROACH_STOPPED"
    )
    # Refused header wins even when unread notifications mention stance=airborne or [COMBAT_CONSTRAINED]
    refused_with_unread = (
        "**Refused (ACTION\\_NOT\\_FOUND):** No execution with this action ID exists.\n"
        "**2 unread notifications.**\n"
        "- hostile: [COMBAT_CONSTRAINED] stance=airborne"
    )
    assert (
        extract_error_code("tool_error", {"content": [{"type": "text", "text": refused_with_unread}]})
        == "ACTION_NOT_FOUND"
    )
    assert (
        extract_error_code("tool_error", {"content": [{"type": "text", "text": "**Refused (ACTION\\_BUSY):** busy"}]})
        == "ACTION_BUSY"
    )
    assert (
        extract_error_code(
            "tool_error",
            {"content": [{"type": "text", "text": "**Refused (RESULT\\_NOT\\_RETRIEVED):** poll first"}]},
        )
        == "RESULT_NOT_RETRIEVED"
    )
    assert (
        extract_error_code(
            "tool_error",
            {
                "content": [
                    {
                        "type": "text",
                        "text": "**Observed stop:** 5 routes stopped; No stable stance was observed; stance=airborne.",
                    }
                ]
            },
        )
        == "STANCE_AIRBORNE"
    )
    assert (
        extract_error_code(
            "tool_error",
            {
                "content": [
                    {
                        "type": "text",
                        "text": "Final Pathfinder node is **1.41 blocks** from the target; requested range is **1 blocks**.",
                    }
                ]
            },
        )
        == "NAVIGATION_RANGE_SHORT"
    )
    assert (
        extract_error_code(
            "tool_error",
            {
                "content": [
                    {
                        "type": "text",
                        "text": "MCP error -32602: Input validation error: Invalid arguments for tool pick_up_items",
                    }
                ]
            },
        )
        == "INVALID_ARGUMENTS"
    )
    # Redacted token is ignored and does not mask a real error code
    assert (
        extract_error_code(
            "tool_error",
            {"content": [{"type": "text", "text": "near -84,67,-[REDACTED] **Observed stop:** [PLACE_FAILED] air"}]},
        )
        == "PLACE_FAILED"
    )
    # Unresolvable generic error falls back to original label
    assert extract_error_code("tool_error", {"isError": True}) == "tool_error"


def test_build_summary_by_code_and_rates_scale_across_durations(tmp_path: Path) -> None:
    def write_log(path: Path, multiplier: int) -> None:
        with RunLogger(path) as logger:
            for _ in range(multiplier):
                logger.log("game_event", event="death", player="Gunther", cause="drowned")
                logger.log("refusal", player="Gunther", role="Gatherer", tool="collect_block", reason="empty_rationale")
                logger.log("tool_call", player="Gunther", role="Gatherer", tool="collect_block")
                logger.log("tool_call", player="WillSmith", role="Miner-Smith", tool="navigate")
                logger.log(
                    "tool_result",
                    player="Gunther",
                    role="Gatherer",
                    tool="collect_block",
                    error="tool_error",
                    result={"content": [{"type": "text", "text": "**Observed stop:** No stable stance; stance=airborne"}]},
                )
                logger.log(
                    "tool_result",
                    player="WillSmith",
                    role="Miner-Smith",
                    tool="navigate",
                    error="tool_error",
                    result={"content": [{"type": "text", "text": "Final Pathfinder node is 1.41 blocks from target"}]},
                )
                logger.log("llm_call", agent="Gunther", attempt=1, ok=True, duration_ms=1000.0)
                logger.log("llm_call", agent="WillSmith", attempt=1, ok=True, duration_ms=2000.0)

    log_30m = tmp_path / "run_30m.jsonl"
    log_60m = tmp_path / "run_60m.jsonl"
    write_log(log_30m, 3)
    write_log(log_60m, 6)

    s30 = build_summary(log_30m, duration_s=1800.0, end_reason="time_box", sim_enabled=True)
    s60 = build_summary(log_60m, duration_s=3600.0, end_reason="time_box", sim_enabled=True)

    assert s30["failed_tool_calls"]["total"] == 6
    assert s30["failed_tool_calls"]["by_error"] == {"tool_error": 6}
    assert s30["failed_tool_calls"]["by_code"] == {"STANCE_AIRBORNE": 3, "NAVIGATION_RANGE_SHORT": 3}

    # Identical per-hour rates across 30m and 60m runs
    assert s30["rates"] == s60["rates"] == {
        "deaths_per_hour": 6.0,
        "failed_tool_calls_per_hour": 12.0,
        "refusals_per_hour": 6.0,
        "tool_calls_per_hour": 12.0,
        "llm_calls_per_hour": 12.0,
    }

    # Zero duration safely returns 0.0 rates without ZeroDivisionError
    s0 = build_summary(log_30m, duration_s=0.0, end_reason="interrupted", sim_enabled=False)
    assert s0["rates"] == {
        "deaths_per_hour": 0.0,
        "failed_tool_calls_per_hour": 0.0,
        "refusals_per_hour": 0.0,
        "tool_calls_per_hour": 0.0,
        "llm_calls_per_hour": 0.0,
    }
    assert s0["time_budget"]["Gunther"]["llm_time_pct"] == 0.0


def test_build_summary_time_budget_reports_operational_ratios(tmp_path: Path) -> None:
    log_path = tmp_path / "budget.jsonl"
    with RunLogger(log_path) as logger:
        # WillSmith: 75s LLM time (75.0%), 12.5s queue wait, 3 tool calls (2 wait_for_action), 2 max_llm_calls hits
        logger.log("llm_call", agent="WillSmith", attempt=1, ok=True, duration_ms=45_000.0, queue_wait_ms=7_500.0)
        logger.log("llm_call", agent="WillSmith", attempt=1, ok=True, duration_ms=30_000.0, queue_wait_ms=5_000.0)
        logger.log("tool_call", player="WillSmith", role="Miner-Smith", tool="collect_block")
        logger.log("tool_call", player="WillSmith", role="Miner-Smith", tool="wait_for_action")
        logger.log("tool_call", player="WillSmith", role="Miner-Smith", tool="wait_for_action")
        logger.log("recovery", agent="WillSmith", event="max_llm_calls", max_llm_calls=6)
        logger.log("recovery", agent="WillSmith", event="max_llm_calls", max_llm_calls=6)
        logger.log("recovery", player="WillSmith", reason="kick", action="reconnected")
        # 4 positions -> 3 intervals: still, still, moved => 66.7% still
        logger.log("position", player="WillSmith", dimension="overworld", x=10.0, y=64.0, z=20.0)
        logger.log("position", player="WillSmith", dimension="overworld", x=10.2, y=64.0, z=20.1)
        logger.log("position", player="WillSmith", dimension="overworld", x=10.3, y=64.0, z=20.2)
        logger.log("position", player="WillSmith", dimension="overworld", x=14.0, y=64.0, z=20.2)

        # Gunther: older log without queue_wait_ms, only 1 position (< 2 positions => still_pct 0.0)
        logger.log("llm_call", agent="Gunther", attempt=1, ok=True, duration_ms=20_000.0)
        logger.log("position", player="Gunther", dimension="overworld", x=0.0, y=64.0, z=0.0)

        # Fireboy: dimension transition with identical coords counts as moving (not still)
        logger.log("position", player="Fireboy", dimension="overworld", x=0.0, y=64.0, z=0.0)
        logger.log("position", player="Fireboy", dimension="the_nether", x=0.0, y=64.0, z=0.0)

    summary = build_summary(log_path, duration_s=100.0, end_reason="time_box", sim_enabled=True)

    assert summary["time_budget"]["WillSmith"] == {
        "llm_time_s": 75.0,
        "llm_time_pct": 75.0,
        "queue_wait_s": 12.5,
        "tool_calls": 3,
        "wait_for_action_calls": 2,
        "max_llm_calls_hits": 2,
        "still_pct": 66.7,
    }
    assert summary["time_budget"]["Gunther"] == {
        "llm_time_s": 20.0,
        "llm_time_pct": 20.0,
        "queue_wait_s": 0.0,
        "tool_calls": 0,
        "wait_for_action_calls": 0,
        "max_llm_calls_hits": 0,
        "still_pct": 0.0,
    }
    assert summary["time_budget"]["Fireboy"]["still_pct"] == 0.0
    # Existing llm_usage dict shape must remain strictly unchanged
    assert set(summary["llm_usage"]["WillSmith"]) == {
        "requests",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "mean_latency_ms",
        "errors",
        "retries",
    }
