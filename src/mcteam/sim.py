"""SIM store, edit validator, mechanical grading, and optimizer digest (tasks 6.1-6.3a, design decision 8)."""

from __future__ import annotations

import json
import operator
import re
from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcteam.roles import BOTS, END_GAME, EXCLUDED, POOL, PORTAL_ENTRY
from mcteam.summary import extract_error_code

_OPS = {
    "<=": operator.le,
    "<": operator.lt,
    ">=": operator.ge,
    ">": operator.gt,
    "==": operator.eq,
    "!=": operator.ne,
}
_PREDICTION_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*(<=|>=|==|!=|<|>)\s*(-?\d+(?:\.\d+)?)\s*$")
_ALLOWED_ROLE_EDIT_KEYS = frozenset({"instructions", "add_tools", "remove_tools"})

_LOCATION_PATTERNS = (
    re.compile(r"(?<![\w-])-?\d+(?:\.\d+)?(?:\s*,\s*|\s+)-?\d+(?:\.\d+)?(?:\s*,\s*|\s+)-?\d+(?:\.\d+)?(?!(?:\.\d|\w))"),
    re.compile(r"(?<![\w-])-?\d+(?:\.\d+)?\s*,\s*-?\d+(?:\.\d+)?(?!(?:\.\d|\w))"),
    re.compile(r"(?i)\b[xz]\s*[:=]\s*-?\d+(?:\.\d+)?"),
    re.compile(
        r"(?i)\b\d+(?:\.\d+)?\s*(?:blocks?|m|meters?)\s+(?:to\s+the\s+)?"
        r"(?:(?:north|south)(?:[\s-]?(?:east|west))?|east|west)\b"
    ),
    re.compile(r"(?i)\b(?:(?:north|south)(?:[\s-]?(?:east|west))?|east|west)\s+of\s+\w+"),
)


def mask_locations(text: str) -> str:
    """Replace coordinate patterns and direction-distance phrases with `[LOCATION]`."""
    for pat in _LOCATION_PATTERNS:
        text = pat.sub("[LOCATION]", text)
    return text


def _has_location(text: str) -> bool:
    return any(pat.search(text) for pat in _LOCATION_PATTERNS)


def validate_edit(edit: Any, summary_keys: Collection[str]) -> None:
    """Validate a proposed harness edit; raise ValueError if malformed, uncheckable, out-of-bounds, or spatial."""
    if not isinstance(edit, dict):
        raise ValueError("edit must be a JSON object")  # noqa: TRY004

    problem_id = edit.get("problem_id")
    problem_name = edit.get("problem_name")
    if not (isinstance(problem_id, str) and problem_id.strip()) and not (
        isinstance(problem_name, str) and problem_name.strip()
    ):
        raise ValueError("edit must specify a non-empty problem_id or problem_name")

    rationale = edit.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        raise ValueError("edit must include a non-empty rationale")

    predicted = edit.get("predicted")
    if not isinstance(predicted, list) or not predicted:
        raise ValueError("edit must include a non-empty predicted list")
    valid_keys = set(summary_keys)
    for pred in predicted:
        if not isinstance(pred, str):
            raise ValueError(f"uncheckable prediction: {pred!r}")  # noqa: TRY004
        m = _PREDICTION_RE.match(pred)
        if not m or m.group(1) not in valid_keys:
            raise ValueError(f"uncheckable prediction: {pred!r}")

    what = edit.get("what")
    if not isinstance(what, dict) or not what:
        raise ValueError("edit must include a non-empty 'what' mapping of roles")

    protected = PORTAL_ENTRY | END_GAME
    texts_to_check: list[str] = [rationale]
    if isinstance(problem_name, str):
        texts_to_check.append(problem_name)

    for role, change in what.items():
        if role not in BOTS:
            raise ValueError(f"unknown role in edit: {role!r}")
        if not isinstance(change, dict) or not change:
            raise ValueError(f"{role}: role edit must be a non-empty object")
        unknown_keys = set(change) - _ALLOWED_ROLE_EDIT_KEYS
        if unknown_keys:
            raise ValueError(f"{role}: disallowed edit keys: {', '.join(sorted(unknown_keys))}")

        if "instructions" in change:
            if not isinstance(change["instructions"], str):
                raise ValueError(f"{role}: instructions must be a string")
            texts_to_check.append(change["instructions"])

        for key in ("add_tools", "remove_tools"):
            if key in change and (
                not isinstance(change[key], list) or not all(isinstance(t, str) for t in change[key])
            ):
                raise ValueError(f"{role}: {key} must be a list of tool names")

        for tool in change.get("add_tools", []):
            if tool in EXCLUDED or tool.startswith("debug_") or tool not in POOL:
                raise ValueError(f"{role}: tool outside allowed pool: {tool!r}")

        for tool in change.get("remove_tools", []):
            if tool in protected:
                raise ValueError(f"{role}: cannot remove protected tool: {tool!r}")

    for text in texts_to_check:
        if _has_location(text):
            raise ValueError(f"location knowledge detected in edit: {text!r}")


_SPARSE_COUNTER_DICTS = frozenset({"by_code", "by_error", "by_cause", "by_player", "by_reason", "by_sender"})


def _lookup_metric(summary: dict[str, Any], key: str) -> float | int | None:
    if key in summary:
        val = summary[key]
        return val if isinstance(val, (int, float)) and not isinstance(val, bool) else None
    parts = key.split(".")
    cur: Any = summary
    for part in parts[:-1]:
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    if not isinstance(cur, dict):
        return None
    leaf = parts[-1]
    if leaf not in cur:
        # Missing keys in sparse Counter maps (e.g. by_code, by_cause) mean zero occurrences.
        return 0 if len(parts) >= 2 and parts[-2] in _SPARSE_COUNTER_DICTS else None
    val = cur[leaf]
    return val if isinstance(val, (int, float)) and not isinstance(val, bool) else None


def grade_attempt(attempt: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    """Evaluate `attempt['predicted']` against `summary`; leave ungraded on `llm_unavailable`."""
    if summary.get("end_reason") == "llm_unavailable":
        return attempt

    fixed: list[str] = []
    missed: list[str] = []
    for pred in attempt.get("predicted", []):
        m = _PREDICTION_RE.match(pred)
        if not m:
            missed.append(pred)
            continue
        key, op_str, target_str = m.groups()
        actual = _lookup_metric(summary, key)
        if actual is not None and _OPS[op_str](float(actual), float(target_str)):
            fixed.append(pred)
        else:
            missed.append(pred)

    attempt["fixed"] = fixed
    attempt["missed"] = missed
    return attempt


_NOTE_AND_CHAT_TOOLS = frozenset({"team_note_save", "team_note_read", "note_save", "note_read", "send_message"})


def build_digest(log_path: Path | str, summary: dict[str, Any]) -> dict[str, Any]:
    """Build a location-free optimizer digest from `run.jsonl` and `summary`."""
    refusals: list[dict[str, Any]] = []
    tool_errors: list[dict[str, Any]] = []
    deaths_by_cause: dict[str, int] = {}
    drift: list[dict[str, Any]] = []
    llm_errors: list[dict[str, Any]] = []
    intents: list[dict[str, Any]] = []

    path = Path(log_path)
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:  # a crashed run can leave a truncated last line
                continue
            rtype = rec.get("type")

            if rtype == "refusal":
                refusals.append({
                    "player": rec.get("player"),
                    "role": rec.get("role"),
                    "tool": rec.get("tool"),
                    "reason": rec.get("reason"),
                    "detail": mask_locations(str(rec.get("detail", ""))),
                })
            elif rtype == "tool_result":
                tool = rec.get("tool")
                err = rec.get("error")
                if err and tool not in _NOTE_AND_CHAT_TOOLS:
                    code = extract_error_code(err, rec.get("result"))
                    tool_errors.append({
                        "player": rec.get("player"),
                        "role": rec.get("role"),
                        "tool": tool,
                        "error": mask_locations(str(err)),
                        "code": mask_locations(code),
                    })
            elif rtype == "game_event" and rec.get("event") == "death":
                cause = str(rec.get("cause") or "unknown")
                deaths_by_cause[cause] = deaths_by_cause.get(cause, 0) + 1
            elif rtype == "drift":
                drift.append({
                    k: (mask_locations(v) if isinstance(v, str) else v)
                    for k, v in rec.items()
                    if k not in {"ts", "type", "text", "chat", "notes"}
                })
            elif rtype == "llm_call" and (rec.get("error") or rec.get("ok") is False):
                llm_errors.append({
                    "agent": rec.get("agent"),
                    "error": mask_locations(str(rec.get("error") or "failed")),
                    "retries": max(int(rec.get("attempt") or 1) - 1, 0),
                })
            elif rtype == "intent":
                intents.append({
                    "player": rec.get("player"),
                    "kind": rec.get("kind"),
                    "rationale": mask_locations(str(rec.get("rationale", ""))),
                })

    return {
        "summary": summary,
        "refusals": refusals,
        "tool_errors": tool_errors,
        "deaths_by_cause": deaths_by_cause,
        "drift": drift,
        "llm_errors": llm_errors,
        "intents": intents,
    }


class SimStore:
    """Persistent Self-Improvement Memory stored in `memory/sim.json` and `memory/sim.md`."""

    def __init__(self, path: Path | str = Path("memory/sim.json"), md_path: Path | str | None = None) -> None:
        self.path = Path(path)
        self.md_path = Path(md_path) if md_path is not None else self.path.with_suffix(".md")
        self.data = self.load()

    def load(self) -> dict[str, Any]:
        """Load SIM JSON from disk, or return an empty store if missing."""
        if self.path.exists():
            return json.loads(self.path.read_text(encoding="utf-8"))
        return {"next_id": 1, "problems": []}

    def save(self) -> None:
        """Persist SIM JSON and generated Markdown journal."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.path)  # atomic, so a crash mid-save keeps the old SIM
        self.md_path.parent.mkdir(parents=True, exist_ok=True)
        self.md_path.write_text(self.render_markdown(), encoding="utf-8")

    def append_attempt(
        self,
        *,
        problem_id: str | None,
        problem_name: str | None = None,
        run: str,
        accepted: bool,
        what: dict[str, Any],
        rationale: str,
        roles: list[str],
        predicted: list[str],
        model: str,
        date: str | None = None,
        fixed: list[str] | None = None,
        missed: list[str] | None = None,
    ) -> str:
        """Append an attempt under an existing problem_id or open a new problem."""
        problem: dict[str, Any]
        if problem_id is not None:
            found = next((p for p in self.data["problems"] if p["id"] == problem_id), None)
            if found is None:
                raise ValueError(f"unknown problem id: {problem_id!r}")
            problem = found
        else:
            if not problem_name or not problem_name.strip():
                raise ValueError("problem_name is required when opening a new problem")
            pid = f"P{self.data['next_id']}"
            self.data["next_id"] += 1
            problem = {"id": pid, "name": problem_name.strip(), "opened_run": run, "attempts": []}
            self.data["problems"].append(problem)

        attempt = {
            "run": run,
            "accepted": accepted,
            "what": what,
            "rationale": rationale,
            "roles": list(roles),
            "predicted": list(predicted),
            "fixed": list(fixed or []),
            "missed": list(missed or []),
            "model": model,
            "date": date or datetime.now(UTC).date().isoformat(),
        }
        problem["attempts"].append(attempt)
        return problem["id"]

    def grade_last_accepted(self, summary: dict[str, Any]) -> dict[str, Any] | None:
        """Grade the most recent accepted attempt against `summary` and save; None if there is none."""
        accepted = [a for p in self.data["problems"] for a in p["attempts"] if a["accepted"]]
        if not accepted:
            return None
        attempt = max(accepted, key=lambda a: a["run"])
        grade_attempt(attempt, summary)
        self.save()
        return attempt

    def render_markdown(self) -> str:
        """Render a human-readable Markdown journal of all problems and attempts."""
        lines = ["# Self-Improvement Memory (SIM)", ""]
        for prob in self.data["problems"]:
            lines.append(f"## {prob['id']}: {prob['name']} (opened {prob['opened_run']})")
            lines.append("")
            for i, att in enumerate(prob["attempts"], start=1):
                status = "accepted" if att["accepted"] else "rejected"
                lines.append(f"### Attempt {i} — {att['run']} ({status}, {att['date']}, {att['model']})")
                lines.append(f"- **Roles:** {', '.join(att['roles'])}")
                lines.append(f"- **Edit:** {json.dumps(att['what'], ensure_ascii=False)}")
                lines.append(f"- **Rationale:** {att['rationale']}")
                lines.append(f"- **Predicted:** {', '.join(att['predicted']) or 'none'}")
                lines.append(f"- **Fixed:** {', '.join(att['fixed']) or 'none'}")
                lines.append(f"- **Missed:** {', '.join(att['missed']) or 'none'}")
                lines.append("")
        return "\n".join(lines)
