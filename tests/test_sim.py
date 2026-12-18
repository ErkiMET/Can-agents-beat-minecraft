"""Tests for SIM store, edit validator, grading, and optimizer digest (tasks 6.1-6.3a)."""

import json
from pathlib import Path

import pytest

from mcteam.log import RunLogger
from mcteam.sim import SimStore, build_digest, grade_attempt, validate_edit


def test_sim_store_opens_new_problem_and_persists_across_reload(tmp_path: Path):
    sim_path = tmp_path / "sim.json"
    store = SimStore(sim_path)

    pid = store.append_attempt(
        problem_id=None,
        problem_name="players drown when idle in water",
        run="run-001",
        accepted=True,
        what={"Gatherer": {"instructions": "Avoid standing in deep water."}},
        rationale="Add water-avoidance guidance",
        roles=["Gatherer"],
        predicted=["deaths.drowning <= 1"],
        model="Qwen3.8-Flash",
        date="2026-12-11",
    )
    assert pid == "P1"
    store.save()

    reloaded = SimStore(sim_path)
    assert reloaded.data["next_id"] == 2
    assert len(reloaded.data["problems"]) == 1
    prob = reloaded.data["problems"][0]
    assert prob["id"] == "P1"
    assert prob["name"] == "players drown when idle in water"
    assert prob["opened_run"] == "run-001"
    assert len(prob["attempts"]) == 1
    attempt = prob["attempts"][0]
    assert attempt["run"] == "run-001"
    assert attempt["accepted"] is True
    assert attempt["predicted"] == ["deaths.drowning <= 1"]
    assert attempt["fixed"] == []
    assert attempt["missed"] == []


def test_sim_store_cites_existing_problem_and_renders_markdown(tmp_path: Path):
    sim_path = tmp_path / "sim.json"
    md_path = tmp_path / "sim.md"
    store = SimStore(sim_path, md_path=md_path)

    pid1 = store.append_attempt(
        problem_id=None,
        problem_name="players drown when idle in water",
        run="run-001",
        accepted=True,
        what={"Gatherer": {"instructions": "Avoid deep water."}},
        rationale="First attempt",
        roles=["Gatherer"],
        predicted=["deaths.drowning <= 1"],
        model="Qwen3.8-Flash",
        date="2026-12-11",
    )
    pid2 = store.append_attempt(
        problem_id=pid1,
        run="run-002",
        accepted=True,
        what={"Gatherer": {"instructions": "Swim up immediately if submerged."}},
        rationale="Revise water guidance",
        roles=["Gatherer"],
        predicted=["deaths.drowning == 0"],
        model="Qwen3.8-Flash",
        date="2026-12-12",
    )
    assert pid2 == pid1
    store.save()

    reloaded = SimStore(sim_path, md_path=md_path)
    assert reloaded.data["next_id"] == 2
    assert len(reloaded.data["problems"]) == 1
    assert len(reloaded.data["problems"][0]["attempts"]) == 2

    md = md_path.read_text(encoding="utf-8")
    assert "## P1: players drown when idle in water" in md
    assert "Attempt 1" in md
    assert "Attempt 2" in md
    assert "deaths.drowning == 0" in md

    with pytest.raises(ValueError, match="unknown problem id"):
        store.append_attempt(
            problem_id="P99",
            run="run-003",
            accepted=True,
            what={"Gatherer": {"instructions": "x"}},
            rationale="x",
            roles=["Gatherer"],
            predicted=["deaths.drowning == 0"],
            model="Qwen3.8-Flash",
        )


SUMMARY_KEYS = {
    "deaths.drowning",
    "deaths.total",
    "ladder.max",
    "refusals.no_intent",
    "tool_errors.total",
}


def _valid_edit(**overrides):
    edit = {
        "problem_name": "Miner-Smith fails to find diamonds",
        "what": {
            "Miner-Smith": {
                "instructions": "Mine diamonds near Y=-58 and smelt iron first.",
                "add_tools": [],
                "remove_tools": [],
            }
        },
        "rationale": "Guide Miner-Smith to the optimal ore level.",
        "predicted": ["ladder.max >= 2", "deaths.drowning <= 1"],
    }
    edit.update(overrides)
    return edit


def test_validate_edit_accepts_valid_edit_with_lone_y_level():
    validate_edit(_valid_edit(), SUMMARY_KEYS)


def test_validate_edit_rejects_uncheckable_prediction():
    bad = _valid_edit(predicted=["the agent will be smarter"])
    with pytest.raises(ValueError, match="prediction"):
        validate_edit(bad, SUMMARY_KEYS)

    unknown_key = _valid_edit(predicted=["nonexistent.metric == 0"])
    with pytest.raises(ValueError, match="prediction"):
        validate_edit(unknown_key, SUMMARY_KEYS)


@pytest.mark.parametrize("bad_tool", ["raw_action", "debug_eval", "read_recent_events", "set_survival_policy"])
def test_validate_edit_rejects_excluded_and_debug_tools(bad_tool: str):
    edit = _valid_edit(what={"Portal-Nether": {"add_tools": [bad_tool]}})
    with pytest.raises(ValueError, match="allowed pool"):
        validate_edit(edit, SUMMARY_KEYS)


@pytest.mark.parametrize("protected_tool", ["enter_nether_portal", "enter_end_portal", "destroy_end_crystal", "shoot_dragon"])
def test_validate_edit_rejects_removing_protected_tools(protected_tool: str):
    edit = _valid_edit(what={"Portal-Nether": {"remove_tools": [protected_tool]}})
    with pytest.raises(ValueError, match="protected tool"):
        validate_edit(edit, SUMMARY_KEYS)


def test_validate_edit_allows_pool_tool_changes():
    edit = _valid_edit(
        what={"Portal-Nether": {"add_tools": ["barter"], "remove_tools": ["sleep"]}}
    )
    validate_edit(edit, SUMMARY_KEYS)


@pytest.mark.parametrize(
    "spatial_text",
    [
        "Go to 120 64 -340 for iron.",
        "Build base at 120, -340.",
        "Search near X=120 for the cave.",
        "Head toward Z=-340.",
        "The fortress is 300 blocks northeast of spawn.",
        "Build the portal 200 blocks west of spawn by the lava lake.",
        "Look west of spawn for a village.",
    ],
)
def test_validate_edit_rejects_coordinates_and_direction_distance_phrases(spatial_text: str):
    edit = _valid_edit(what={"Portal-Nether": {"instructions": spatial_text}})
    with pytest.raises(ValueError, match="location knowledge"):
        validate_edit(edit, SUMMARY_KEYS)


def test_validate_edit_rejects_malformed_shapes():
    with pytest.raises(ValueError):
        validate_edit(["not", "a", "dict"], SUMMARY_KEYS)
    with pytest.raises(ValueError, match="unknown role"):
        validate_edit(_valid_edit(what={"Admin": {"instructions": "x"}}), SUMMARY_KEYS)
    with pytest.raises(ValueError, match="disallowed edit keys"):
        validate_edit(_valid_edit(what={"Portal-Nether": {"disable_guards": True}}), SUMMARY_KEYS)


def test_grade_attempt_populates_fixed_and_missed():
    attempt = {
        "run": "run-001",
        "accepted": True,
        "predicted": [
            "deaths.drowning <= 1",
            "ladder.max >= 3",
            "refusals.no_intent == 0",
            "tool_errors.total < 2",
        ],
        "fixed": [],
        "missed": [],
    }
    summary = {
        "end_reason": "time_box",
        "deaths": {"drowning": 1},
        "ladder": {"max": 2},
        "refusals": {"no_intent": 0},
        "tool_errors.total": 3,
    }
    grade_attempt(attempt, summary)
    assert attempt["fixed"] == ["deaths.drowning <= 1", "refusals.no_intent == 0"]
    assert attempt["missed"] == ["ladder.max >= 3", "tool_errors.total < 2"]


def test_grade_attempt_skips_llm_unavailable_run():
    attempt = {
        "run": "run-001",
        "accepted": True,
        "predicted": ["deaths.drowning <= 1", "ladder.max >= 3"],
        "fixed": [],
        "missed": [],
    }
    summary = {
        "end_reason": "llm_unavailable",
        "deaths": {"drowning": 0},
        "ladder": {"max": 0},
    }
    grade_attempt(attempt, summary)
    assert attempt["fixed"] == []
    assert attempt["missed"] == []


def test_build_digest_is_location_free_and_keeps_diagnostic_signals(tmp_path: Path):
    log_path = tmp_path / "run.jsonl"
    with RunLogger(log_path) as logger:
        logger.log("position", player="Gunther", dimension="overworld", x=123, y=64, z=-456)
        logger.log("explored", player="Gunther", dimension="overworld", chunk="7,-29")
        logger.log("chat", sender="WillSmith", text="meet at 120 64 -340 by the fortress")
        logger.log("whisper", sender="Server", text="go to -50, 80")
        logger.log("tool_call", player="Gunther", tool="team_note_save", args={"text": "chest at X=99 Z=-77"})
        logger.log("tool_result", player="Gunther", tool="team_note_read", result="chest at X=99 Z=-77")
        logger.log("refusal", player="Gunther", role="Gatherer", tool="raw_action", reason="out_of_role", detail="denied")
        logger.log("tool_result", player="WillSmith", role="Miner-Smith", tool="collect_block", error="no_iron_nearby")
        logger.log("game_event", event="death", player="Gunther", cause="drowning")
        logger.log("drift", player="Gunther", role="Gatherer", label="off_role")
        logger.log("llm_call", agent="WillSmith", latency_ms=500, error="HTTP 429", retries=2)
        logger.log("llm_call", agent="Gunther", latency_ms=200)
        logger.log("intent", player="Portal-Nether", kind="action", rationale="Head to 120 64 -340 or 300 blocks northeast of spawn")
        logger.log("intent", player="Miner-Smith", kind="action", rationale="Mine diamonds near Y=-58")

    summary = {"end_reason": "time_box", "ladder": {"max": 2}, "deaths": {"drowning": 1}}
    digest = build_digest(log_path, summary)
    serialized = json.dumps(digest)

    for forbidden in [
        "123",
        "-456",
        "7,-29",
        "120 64 -340",
        "meet at",
        "-50, 80",
        "chest at",
        "X=99",
        "Z=-77",
        "300 blocks northeast of spawn",
    ]:
        assert forbidden not in serialized

    assert digest["summary"] == summary
    assert len(digest["refusals"]) == 1
    assert digest["refusals"][0]["tool"] == "raw_action"
    assert len(digest["tool_errors"]) == 1
    assert digest["tool_errors"][0]["error"] == "no_iron_nearby"
    assert digest["deaths_by_cause"] == {"drowning": 1}
    assert len(digest["drift"]) == 1
    assert digest["drift"][0]["label"] == "off_role"
    assert len(digest["llm_errors"]) == 1
    assert digest["llm_errors"][0]["error"] == "HTTP 429"
    assert len(digest["intents"]) == 2
    assert "[LOCATION]" in digest["intents"][0]["rationale"]
    assert "Y=-58" in digest["intents"][1]["rationale"]







def test_build_digest_skips_truncated_line_and_reads_real_llm_call_fields(tmp_path: Path):
    log_path = tmp_path / "run.jsonl"
    with RunLogger(log_path) as logger:
        logger.log("llm_call", agent="Gunther", ok=False, attempt=3)
        logger.log("game_event", event="death", player="Gunther", cause="drowning")
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write('{"type": "game_event", "event": "dea')

    digest = build_digest(log_path, {})
    assert digest["deaths_by_cause"] == {"drowning": 1}
    assert digest["llm_errors"] == [{"agent": "Gunther", "error": "failed", "retries": 2}]


def test_grade_last_accepted_grades_and_persists(tmp_path: Path):
    store = SimStore(tmp_path / "sim.json")
    what = {"Gatherer": {"instructions": "x"}}
    store.append_attempt(
        problem_id=None, problem_name="p", run="r1", accepted=True, what=what, rationale="r",
        roles=["Gatherer"], predicted=["deaths.drowning <= 0"], model="m",
    )
    store.append_attempt(
        problem_id="P1", run="r2", accepted=False, what=what, rationale="r",
        roles=["Gatherer"], predicted=["a <= 1"], model="m",
    )

    attempt = store.grade_last_accepted({"deaths": {"drowning": 0}})
    assert attempt is not None
    assert attempt["run"] == "r1"
    assert SimStore(tmp_path / "sim.json").data["problems"][0]["attempts"][0]["fixed"] == ["deaths.drowning <= 0"]
    assert "Gatherer" in (tmp_path / "sim.md").read_text(encoding="utf-8")
    assert "instructions" in (tmp_path / "sim.md").read_text(encoding="utf-8")


def test_build_digest_enriches_tool_errors_with_masked_code(tmp_path: Path):
    log_path = tmp_path / "run.jsonl"
    with RunLogger(log_path) as logger:
        logger.log(
            "tool_result",
            player="WillSmith",
            role="Miner-Smith",
            tool="collect_block",
            error="tool_error",
            result={
                "content": [
                    {
                        "type": "text",
                        "text": "**Observed stop:** [NO_REACHABLE_MATCHING_TARGETS] oak_log at -62, 69, -1 unreachable",
                    }
                ]
            },
        )
        logger.log(
            "tool_result",
            player="Fireboy",
            role="Portal-Nether",
            tool="wait_for_action",
            error="tool_error",
            result={
                "content": [
                    {
                        "type": "text",
                        "text": "**Observed stop:** 5 routes stopped; last position -53,71,-14, stance=airborne.",
                    }
                ]
            },
        )
        logger.log(
            "tool_result",
            player="Gunther",
            role="Gatherer",
            tool="pick_up_items",
            error="tool_error",
            result={"content": [{"type": "text", "text": "MCP error -32602: Invalid arguments for tool pick_up_items"}]},
        )
        logger.log(
            "tool_result",
            player="Gunther",
            role="Gatherer",
            tool="navigate",
            error="failed near 120 64 -340",
        )

    digest = build_digest(log_path, {})
    serialized = json.dumps(digest)
    assert "-62, 69, -1" not in serialized
    assert "120 64 -340" not in serialized

    assert [e["code"] for e in digest["tool_errors"]] == [
        "NO_REACHABLE_MATCHING_TARGETS",
        "STANCE_AIRBORNE",
        "INVALID_ARGUMENTS",
        "failed near [LOCATION]",
    ]
    # Existing fields preserved
    assert digest["tool_errors"][0]["player"] == "WillSmith"
    assert digest["tool_errors"][0]["role"] == "Miner-Smith"
    assert digest["tool_errors"][0]["tool"] == "collect_block"
    assert digest["tool_errors"][0]["error"] == "tool_error"


def test_validate_and_grade_rates_time_budget_and_by_code(tmp_path: Path):
    from mcteam.optimizer import _metric_keys
    from mcteam.summary import build_summary

    run1_log = tmp_path / "run1.jsonl"
    with RunLogger(run1_log) as logger:
        for _ in range(4):
            logger.log("game_event", event="death", player="WillSmith", cause="zombie")
        logger.log(
            "tool_result",
            player="WillSmith",
            role="Miner-Smith",
            tool="collect_block",
            error="tool_error",
            result={"content": [{"type": "text", "text": "**Observed stop:** No stable stance; stance=airborne"}]},
        )
        logger.log("llm_call", agent="WillSmith", attempt=1, ok=True, duration_ms=1_440_000.0)
    run1_summary = build_summary(run1_log, duration_s=1800.0, end_reason="time_box", sim_enabled=True)

    edit = _valid_edit(
        predicted=[
            "rates.deaths_per_hour <= 5.0",
            "rates.failed_tool_calls_per_hour <= 1.0",
            "time_budget.WillSmith.llm_time_pct < 50.0",
            "failed_tool_calls.by_code.STANCE_AIRBORNE == 0",
        ]
    )
    validate_edit(edit, _metric_keys(run1_summary))

    # Next run is 60 min (2x duration) with 4 deaths (same raw count, HALF the hourly rate) and 0 STANCE_AIRBORNE
    run2_log = tmp_path / "run2.jsonl"
    with RunLogger(run2_log) as logger:
        for _ in range(4):
            logger.log("game_event", event="death", player="WillSmith", cause="zombie")
        logger.log(
            "tool_result",
            player="WillSmith",
            role="Miner-Smith",
            tool="place_block",
            error="tool_error",
            result={"content": [{"type": "text", "text": "**Observed stop:** [PLACE_FAILED] air"}]},
        )
        logger.log("llm_call", agent="WillSmith", attempt=1, ok=True, duration_ms=1_080_000.0)
    run2_summary = build_summary(run2_log, duration_s=3600.0, end_reason="time_box", sim_enabled=True)

    attempt = {"run": "run-001", "accepted": True, "predicted": edit["predicted"], "fixed": [], "missed": []}
    grade_attempt(attempt, run2_summary)
    assert attempt["fixed"] == edit["predicted"]
    assert attempt["missed"] == []
