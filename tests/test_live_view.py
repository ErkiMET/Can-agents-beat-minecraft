"""Tests for colourised terminal live view of run.jsonl (task 5.6)."""

from __future__ import annotations

import io
import threading
import time
from pathlib import Path

from mcteam.live_view import format_record, tail_run_log
from mcteam.log import RunLogger


def test_format_record_labels_bot_and_role_with_ansi_color() -> None:
    intent = {
        "ts": "2026-12-14T12:00:01.000+00:00",
        "type": "intent",
        "player": "Gunther",
        "role": "Gatherer",
        "kind": "action",
        "tool": "collect_block",
        "rationale": "Chop oak logs for planks",
    }
    line = format_record(intent, color=True)
    assert line is not None
    assert "\x1b[" in line
    assert "Gunther (Gatherer)" in line
    assert "collect_block" in line
    assert "Chop oak logs for planks" in line

    plain = format_record(intent, color=False)
    assert plain is not None
    assert "\x1b[" not in plain
    assert "Gunther (Gatherer)" in plain

    # Whisper from Admin shows Admin label and target bot + role
    whisper = {
        "ts": "2026-12-14T12:00:05.000+00:00",
        "type": "whisper",
        "agent": "Admin",
        "player": "Fireboy",
        "text": "Focus on the nether portal",
    }
    wline = format_record(whisper, color=False)
    assert wline is not None
    assert "Admin" in wline
    assert "Fireboy (Portal-Nether)" in wline
    assert "Focus on the nether portal" in wline

    # High-frequency position/explored records are omitted from terminal live view
    assert format_record({"type": "position", "player": "Gunther", "x": 1, "y": 64, "z": 2}) is None
    assert format_record({"type": "explored", "player": "Gunther", "chunks": ["0,0"]}) is None


def test_format_record_covers_tool_call_result_refusal_chat_ladder_and_summary() -> None:
    samples = [
        {"type": "tool_call", "player": "WillSmith", "tool": "smelt_item", "args": {"item": "raw_iron"}},
        {"type": "tool_result", "player": "WillSmith", "tool": "smelt_item", "result": {"state": "settled"}},
        {"type": "tool_result", "player": "WillSmith", "tool": "navigate", "error": "RESULT_NOT_RETRIEVED"},
        {"type": "refusal", "player": "Gunther", "tool": "smelt_item", "reason": "out_of_role"},
        {"type": "chat", "sender": "Gunther", "text": "Bringing wood"},
        {"type": "chat", "sender": "SpectatorJoe", "text": "hello", "filtered": True},
        {"type": "ladder", "step": 2, "name": "iron tools", "player": "WillSmith", "elapsed_s": 88.2},
        {"type": "game_event", "event": "death", "player": "Fireboy", "cause": "drowned"},
        {"type": "summary", "end_reason": "time_box", "duration_s": 60.0, "ladder": {"max": 2}},
    ]
    rendered = [format_record(rec, color=False) for rec in samples]
    assert all(line is not None for line in rendered)
    assert any("WillSmith (Miner-Smith)" in (r or "") and "RESULT_NOT_RETRIEVED" in (r or "") for r in rendered)
    assert any("FILTERED" in (r or "") and "SpectatorJoe" in (r or "") for r in rendered)
    assert any("iron tools" in (r or "") for r in rendered)
    assert any("time_box" in (r or "") for r in rendered)


def test_tail_run_log_streams_new_events_promptly_and_stops_on_summary(tmp_path: Path) -> None:
    log_path = tmp_path / "run.jsonl"
    out = io.StringIO()
    stop_event = threading.Event()
    result: dict[str, int] = {}

    def _tail() -> None:
        result["count"] = tail_run_log(
            log_path,
            out=out,
            stop_event=stop_event,
            poll_interval_s=0.05,
            color=False,
            stop_on_summary=True,
        )

    thread = threading.Thread(target=_tail, daemon=True)
    thread.start()

    time.sleep(0.1)
    with RunLogger(log_path) as logger:
        logger.log("intent", player="Gunther", role="Gatherer", kind="action", tool="collect_block", rationale="Get oak")
        logger.log("tool_call", player="Gunther", role="Gatherer", tool="collect_block", args={"block": "oak_log"})
        logger.log("tool_result", player="Gunther", role="Gatherer", tool="collect_block", result={"state": "settled"})
        logger.log("summary", end_reason="time_box", duration_s=1.0, ladder={"max": 0})

    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert result["count"] == 4
    text = out.getvalue()
    assert "Gunther (Gatherer)" in text
    assert "Get oak" in text
    assert "time_box" in text


def test_tail_run_log_skips_non_dict_and_corrupt_json_lines(tmp_path: Path) -> None:
    log_path = tmp_path / "run.jsonl"
    log_path.write_text(
        '[1, 2, 3]\n'
        '"bare-string"\n'
        '{broken json\n'
        '{"type": "summary", "end_reason": "time_box", "duration_s": 2.0, "ladder": {"max": 0}}\n',
        encoding="utf-8",
    )
    out = io.StringIO()
    count = tail_run_log(log_path, out=out, poll_interval_s=0.05, color=False, stop_on_summary=True)
    assert count == 1
    assert "time_box" in out.getvalue()
