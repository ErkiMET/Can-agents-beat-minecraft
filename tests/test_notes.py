"""Tests for shared in-run TeamNotes tools (task 3.6, design decision 6)."""

import json
from pathlib import Path

from mcteam.log import RunLogger
from mcteam.notes import TeamNotes, make_note_tools


def test_notes_shared_between_two_players_and_empty_in_new_run(tmp_path: Path):
    logger = RunLogger(tmp_path / "run.jsonl")
    notes = TeamNotes()
    save_gunther, _ = make_note_tools(notes, "Gunther", logger=logger)
    _, read_smith = make_note_tools(notes, "WillSmith", logger=logger)

    assert read_smith(rationale="Check shared notes")["notes"] == []
    res = save_gunther("Base chest is at x=12, z=-4", rationale="Share chest location")
    assert res["ok"] is True

    seen = read_smith(rationale="Read team chest location")
    assert len(seen["notes"]) == 1
    assert seen["notes"][0]["player"] == "Gunther"
    assert "x=12, z=-4" in seen["notes"][0]["text"]
    logger.close()

    # Fresh TeamNotes per run starts empty.
    fresh_notes = TeamNotes()
    _, read_fresh = make_note_tools(fresh_notes, "WillSmith")
    assert read_fresh(rationale="Verify fresh run starts empty")["notes"] == []

    # Logger recorded the saved note.
    records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
    assert any(r["tool"] == "team_note_save" and r["player"] == "Gunther" for r in records)


def test_note_read_returns_last_n_notes_and_rejects_empty_save():
    notes = TeamNotes()
    save_fn, read_fn = make_note_tools(notes, "Fireboy")

    empty_res = save_fn("   ", rationale="Attempt empty note")
    assert empty_res["ok"] is False

    for i in range(5):
        save_fn(f"note {i}", rationale=f"Record step {i}")

    last_two = read_fn(rationale="Check recent notes", n=2)
    assert [entry["text"] for entry in last_two["notes"]] == ["note 3", "note 4"]
    assert read_fn(rationale="Check zero limit", n=0)["notes"] == []
