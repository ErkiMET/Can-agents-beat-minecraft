"""Between-run SIM round: grade, propose, validate, select, apply (design decision 8, tasks 6.4-6.5)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from mcteam.roles import load_roles
from mcteam.sim import SimStore, _lookup_metric, validate_edit

Ask = Callable[[str], Awaitable[str]]

PROPOSER_INSTRUCTIONS = (
    "You are the SIM Proposer. You see the full SIM (every problem and attempt so far), the last run's "
    "summary, a location-free digest of its log and the current harness. Propose ONE harness edit as a JSON "
    "object and nothing else: "
    '{"problem_id": "P3" or null, "problem_name": "<root cause, only when problem_id is null>", '
    '"rationale": "...", "predicted": ["<summary metric key> <op> <number>", ...], '
    '"what": {"<Role>": {"instructions": "...", "add_tools": [], "remove_tools": []}}}. '
    "Rules: reuse an existing diagnosis when it explains the failure and cite its id; revise or replace an "
    "earlier edit when its attempt missed its predictions; revisit a direction already tried only on new "
    "evidence; open a new problem only when no existing diagnosis fits. Every prediction must be a checkable "
    "inequality over a summary metric key, for example `ladder.max >= 3`. Because run durations may vary, "
    "prefer duration-normalized rate metrics (such as `rates.deaths_per_hour`, "
    "`rates.failed_tool_calls_per_hour`, `rates.refusals_per_hour`) and time-budget percentages (such as "
    "`time_budget.<bot>.llm_time_pct` or `time_budget.<bot>.still_pct`) over raw counts when comparing "
    "across runs; `ladder.max`, `failed_tool_calls.by_code.<CODE>`, and raw counts are still allowed when "
    "appropriate. Never write coordinates, routes, or direction-and-distance phrases; edits may only change "
    "role instructions and tools."
)
SELECTOR_INSTRUCTIONS = (
    "You are the SIM Selector. You see the same inputs as the Proposer plus its proposed edit. Reply with "
    'JSON only: {"accepted": true|false, "reason": "..."}. Accept only an edit that targets a failure '
    "visible in the digest, is not a repeat of a direction that already missed its predictions without new "
    "evidence, and has checkable predictions. Reject otherwise and say why."
)


def parse_json_object(text: str) -> dict[str, Any]:
    """Parse a model reply that should be one JSON object, tolerating Markdown fences."""
    lines = [ln for ln in text.strip().splitlines() if not ln.strip().startswith("```")]
    data = json.loads("\n".join(lines))
    if not isinstance(data, dict):
        raise ValueError("reply must be a JSON object")  # noqa: TRY004
    return data


def apply_edit(harness: dict[str, Any], edit: dict[str, Any]) -> dict[str, Any]:
    """Return a new harness with a validated edit applied; a later edit replaces earlier instructions."""
    new = json.loads(json.dumps(harness))
    for role, change in edit["what"].items():
        cur = new[role]
        if "instructions" in change:
            cur["instructions"] = change["instructions"]
        added, removed = set(change.get("add_tools", [])), set(change.get("remove_tools", []))
        cur["add_tools"] = sorted((set(cur["add_tools"]) | added) - removed)
        cur["remove_tools"] = sorted((set(cur["remove_tools"]) | removed) - added)
    return new


def _metric_keys(summary: dict[str, Any]) -> list[str]:
    """Dotted numeric leaf keys of the summary: the vocabulary predictions may use."""
    keys: list[str] = []

    def walk(prefix: str, value: Any) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                walk(f"{prefix}.{k}" if prefix else str(k), v)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            keys.append(prefix)

    walk("", summary)
    return [k for k in keys if _lookup_metric(summary, k) is not None]


async def run_round(
    *,
    sim: SimStore,
    harness_path: Path,
    run_id: str,
    summary: dict[str, Any],
    digest: dict[str, Any],
    model: str,
    propose: Ask,
    select: Ask,
) -> dict[str, Any]:
    """Run one SIM round; the returned record's status is accepted, rejected, invalid or error."""
    graded = sim.grade_last_accepted(summary)
    harness = json.loads(harness_path.read_text(encoding="utf-8"))
    context = (
        f"SIM:\n{json.dumps(sim.data, indent=1)}\nSummary:\n{json.dumps(summary, default=str)}\n"
        f"Digest:\n{json.dumps(digest, default=str)}\nHarness:\n{json.dumps(harness)}"
    )
    out: dict[str, Any] = {"graded_run": graded["run"] if graded else None}
    tmp = harness_path.with_suffix(".json.tmp")
    raw = ""
    try:
        raw = await propose(context)
        edit = parse_json_object(raw)
        validate_edit(edit, _metric_keys(summary))
        tmp.write_text(json.dumps(apply_edit(harness, edit), indent=2) + "\n", encoding="utf-8")
        load_roles(tmp)  # refuses a harness that drops protected tools
    except (ValueError, KeyError, TypeError) as exc:  # JSONDecodeError is a ValueError
        tmp.unlink(missing_ok=True)
        return {**out, "status": "invalid", "reason": str(exc), "proposal": raw}
    except Exception as exc:  # noqa: BLE001
        return {**out, "status": "error", "reason": str(exc)}

    out["edit"] = edit
    try:
        verdict = parse_json_object(await select(f"{context}\nProposed edit:\n{json.dumps(edit)}"))
        if verdict.get("accepted") is not True:
            raise _Rejected(str(verdict.get("reason", "")))
        sim.append_attempt(
            problem_id=edit.get("problem_id"),
            problem_name=edit.get("problem_name"),
            run=run_id,
            accepted=True,
            what=edit["what"],
            rationale=edit["rationale"],
            roles=list(edit["what"]),
            predicted=edit["predicted"],
            model=model,
        )
    except _Rejected as exc:
        tmp.unlink(missing_ok=True)
        return {**out, "status": "rejected", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001  selector failure or unknown problem id: harness unchanged
        tmp.unlink(missing_ok=True)
        return {**out, "status": "invalid" if isinstance(exc, ValueError) else "error", "reason": str(exc)}
    tmp.replace(harness_path)
    sim.save()
    return {**out, "status": "accepted", "reason": str(verdict.get("reason", ""))}


class _Rejected(Exception):
    pass
