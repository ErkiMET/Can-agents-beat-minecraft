import asyncio
import json
import shutil
from pathlib import Path

from mcteam.optimizer import (
    PROPOSER_INSTRUCTIONS,
    apply_edit,
    parse_json_object,
    run_round,
)
from mcteam.sim import SimStore

SUMMARY = {"end_reason": "time_box", "ladder": {"max": 1}, "deaths": {"total": 2}}
EDIT = {
    "problem_id": None,
    "problem_name": "players die while idle",
    "rationale": "idle players get killed",
    "predicted": ["deaths.total <= 1"],
    "what": {"Portal-Nether": {"instructions": "Keep moving between actions.", "add_tools": [], "remove_tools": []}},
}


def _setup(tmp_path: Path) -> tuple[SimStore, Path]:
    harness = tmp_path / "harness.json"
    shutil.copy("memory/harness.json", harness)
    return SimStore(tmp_path / "sim.json"), harness


def _ask(text: str):
    async def ask(_prompt: str) -> str:
        return text

    return ask


def _round(sim, harness, propose, select, run="r2", summary=SUMMARY):
    return asyncio.run(
        run_round(sim=sim, harness_path=harness, run_id=run, summary=summary, digest={}, model="m", propose=propose, select=select)
    )


def test_parse_json_object_strips_fences():
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}


def test_apply_edit_replaces_instructions_and_merges_tools():
    h = {"Gatherer": {"instructions": "old", "add_tools": ["a"], "remove_tools": ["b"]}}
    edit = {"what": {"Gatherer": {"instructions": "new", "add_tools": ["b"], "remove_tools": ["a"]}}}
    assert apply_edit(h, edit)["Gatherer"] == {"instructions": "new", "add_tools": ["b"], "remove_tools": ["a"]}


def test_accepted_edit_updates_harness_and_sim(tmp_path):
    sim, harness = _setup(tmp_path)
    rec = _round(sim, harness, _ask(json.dumps(EDIT)), _ask('{"accepted": true, "reason": "ok"}'))
    assert rec["status"] == "accepted"
    assert json.loads(harness.read_text())["Portal-Nether"]["instructions"] == "Keep moving between actions."
    saved = json.loads((tmp_path / "sim.json").read_text())
    assert saved["problems"][0]["attempts"][0]["accepted"] is True
    assert not harness.with_suffix(".json.tmp").exists()


def test_rejected_edit_leaves_harness_and_sim_unchanged(tmp_path):
    sim, harness = _setup(tmp_path)
    before = harness.read_text()
    rec = _round(sim, harness, _ask(json.dumps(EDIT)), _ask('{"accepted": false, "reason": "weak"}'))
    assert (rec["status"], rec["reason"]) == ("rejected", "weak")
    assert harness.read_text() == before
    assert sim.data["problems"] == []
    assert not harness.with_suffix(".json.tmp").exists()


def test_invalid_edit_is_not_shown_to_selector(tmp_path):
    sim, harness = _setup(tmp_path)
    bad = {**EDIT, "what": {"Portal-Nether": {"add_tools": ["raw_action"]}}}
    called = []

    async def select(prompt: str) -> str:
        called.append(prompt)
        return '{"accepted": true}'

    assert _round(sim, harness, _ask(json.dumps(bad)), select)["status"] == "invalid"
    assert _round(sim, harness, _ask("not json"), select)["status"] == "invalid"
    assert called == []


def test_unknown_problem_id_is_invalid_and_harness_unchanged(tmp_path):
    sim, harness = _setup(tmp_path)
    before = harness.read_text()
    edit = {**EDIT, "problem_id": "P9"}
    rec = _round(sim, harness, _ask(json.dumps(edit)), _ask('{"accepted": true}'))
    assert rec["status"] == "invalid"
    assert harness.read_text() == before


def test_recurring_failure_cites_existing_problem_and_grades_previous_attempt(tmp_path):
    sim, harness = _setup(tmp_path)
    yes = _ask('{"accepted": true}')
    _round(sim, harness, _ask(json.dumps(EDIT)), yes, run="r1")
    revised = {**EDIT, "problem_id": "P1", "problem_name": None, "predicted": ["deaths.total <= 0"]}
    rec = _round(sim, harness, _ask(json.dumps(revised)), yes, run="r2")
    problem = sim.data["problems"][0]
    assert len(sim.data["problems"]) == 1 and len(problem["attempts"]) == 2
    assert rec["graded_run"] == "r1"
    assert problem["attempts"][0]["missed"] == ["deaths.total <= 1"]


def test_selector_prompt_has_full_sim_and_proposer_prompt_has_no_locations(tmp_path):
    sim, harness = _setup(tmp_path)
    seen = []

    async def propose(prompt: str) -> str:
        seen.append(prompt)
        return json.dumps(EDIT)

    _round(sim, harness, propose, _ask('{"accepted": false}'))
    assert '"problems"' in seen[0] and '"Portal-Nether"' in seen[0]


def test_next_run_players_get_accepted_edit_but_no_sim_history(tmp_path):
    from mcteam.roles import load_roles

    sim, harness = _setup(tmp_path)
    _round(sim, harness, _ask(json.dumps(EDIT)), _ask('{"accepted": true}'))
    portal = next(r for r in load_roles(harness) if r.role == "Portal-Nether")
    assert "Keep moving between actions." in portal.instructions
    assert "players die while idle" not in portal.instructions


def test_proposer_instructions_guide_rate_and_time_budget_metrics():
    assert "rates.deaths_per_hour" in PROPOSER_INSTRUCTIONS
    assert "rates.failed_tool_calls_per_hour" in PROPOSER_INSTRUCTIONS
    assert "time_budget.<bot>.llm_time_pct" in PROPOSER_INSTRUCTIONS
    assert "ladder.max" in PROPOSER_INSTRUCTIONS


def test_run_round_grades_rate_predictions_across_30m_and_60m_runs(tmp_path):
    from mcteam.log import RunLogger
    from mcteam.summary import build_summary

    sim, harness = _setup(tmp_path)
    yes = _ask('{"accepted": true, "reason": "good"}')

    log_30m = tmp_path / "r1.jsonl"
    with RunLogger(log_30m) as logger:
        for _ in range(5):
            logger.log("game_event", event="death", player="Gunther", cause="drowned")
        logger.log(
            "tool_result",
            player="WillSmith",
            role="Miner-Smith",
            tool="collect_block",
            error="tool_error",
            result={"content": [{"type": "text", "text": "**Observed stop:** No stable stance; stance=airborne"}]},
        )
        logger.log("llm_call", agent="WillSmith", attempt=1, ok=True, duration_ms=1_400_000.0)
    s30 = build_summary(log_30m, duration_s=1800.0, end_reason="time_box", sim_enabled=True)

    rate_edit = {
        **EDIT,
        "predicted": [
            "rates.deaths_per_hour <= 6.0",
            "time_budget.WillSmith.llm_time_pct < 50.0",
            "failed_tool_calls.by_code.STANCE_AIRBORNE == 0",
        ],
    }
    rec1 = _round(sim, harness, _ask(json.dumps(rate_edit)), yes, run="r1", summary=s30)
    assert rec1["status"] == "accepted"

    # 60-minute run has 6 deaths (MORE raw deaths than 5, but LOWER rate: 6.0/hr vs 10.0/hr) and 0 STANCE_AIRBORNE
    log_60m = tmp_path / "r2.jsonl"
    with RunLogger(log_60m) as logger:
        for _ in range(6):
            logger.log("game_event", event="death", player="Gunther", cause="drowned")
        logger.log("llm_call", agent="WillSmith", attempt=1, ok=True, duration_ms=1_200_000.0)
    s60 = build_summary(log_60m, duration_s=3600.0, end_reason="time_box", sim_enabled=True)

    rec2 = _round(sim, harness, _ask(json.dumps({**rate_edit, "problem_id": "P1", "problem_name": None})), yes, run="r2", summary=s60)
    assert rec2["graded_run"] == "r1"
    first_attempt = sim.data["problems"][0]["attempts"][0]
    assert first_attempt["fixed"] == rate_edit["predicted"]
    assert first_attempt["missed"] == []
