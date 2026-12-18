"""Bounded player prompt, turn call cap, and death notices (tasks 9.1, 9.2)."""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from google.adk.agents import RunConfig
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.invocation_context import LlmCallsLimitExceededError
from google.adk.models import LlmRequest, LlmResponse
from google.adk.runners import Runner
from google.genai import types

from mcteam.log import RunLogger
from mcteam.roles import END_GAME, Role, team_list

TURN_RUN_CONFIG = RunConfig(max_llm_calls=6)
_IGNORED_MOB_KINDS = frozenset({"ambient", "water_creature"})


@dataclass(frozen=True)
class DeathNotice:
    """A player death waiting to be shown on the player's next turn."""

    cause: str


class DeathTracker:
    """Deduplicate death notices from bot events and server logs and bind them per turn."""

    def __init__(
        self,
        dedup_window_s: float = 10.0,
        clock_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._dedup_window_s = dedup_window_s
        self._clock_fn = clock_fn
        self._pending: DeathNotice | None = None
        self._active_invocation_id: str | None = None
        self._active_notice: DeathNotice | None = None
        self._last_recorded_at: float | None = None

    def _record(self, cause: str) -> bool:
        now = self._clock_fn()
        cleaned = " ".join(cause.split()) or "unknown cause"
        if self._pending is not None:
            if self._pending.cause == "unknown cause" and cleaned != "unknown cause":
                self._pending = DeathNotice(cause=cleaned)
                return True
            return False
        if self._last_recorded_at is not None and (now - self._last_recorded_at) < self._dedup_window_s:
            return False
        self._pending = DeathNotice(cause=cleaned)
        self._last_recorded_at = now
        return True

    def record_from_event(self, event: dict[str, Any]) -> bool:
        """Record a death from a mine-ai-mcp player_death event if not a duplicate."""
        if event.get("type") != "player_death":
            return False
        payload = event.get("payload")
        cause = payload.get("cause") if isinstance(payload, dict) else None
        return self._record(str(cause or ""))

    def record_from_log(self, cause: str) -> bool:
        """Record a death from the server log watcher if not already recorded."""
        return self._record(cause)

    def for_turn(self, invocation_id: str) -> DeathNotice | None:
        """Return the death notice for this turn, preserving it across all LLM calls in the turn."""
        if invocation_id != self._active_invocation_id:
            self._active_invocation_id = invocation_id
            self._active_notice = self._pending
            self._pending = None
        return self._active_notice


def _unwrap_status_dict(raw_status: Any) -> dict[str, Any] | None:
    if not isinstance(raw_status, dict):
        return None
    data: Any = raw_status
    sc = data.get("structuredContent")
    if isinstance(sc, dict):
        inner = sc.get("response")
        data = inner["data"] if isinstance(inner, dict) and "data" in inner else sc
    if (
        isinstance(data, dict)
        and "situation" not in data
        and "vitals" not in data
        and "health" not in data
        and isinstance(data.get("result"), dict)
    ):
        data = data["result"]
    if not isinstance(data, dict):
        return None
    return data["situation"] if isinstance(data.get("situation"), dict) else data


def carried_items(raw_status: Any) -> Counter[str] | None:
    """Count the items a status says the bot carries, or None when it holds no inventory."""
    situation = _unwrap_status_dict(raw_status)
    inventory = situation.get("inventory") if situation is not None else None
    stacks = inventory.get("stacks") if isinstance(inventory, dict) else inventory
    if not isinstance(stacks, list):
        return None
    carried: Counter[str] = Counter()
    for stack in extract_status_snapshot(raw_status)["inventory"]:
        carried[stack["name"].removeprefix("minecraft:")] += stack["count"]
    return carried


def _opt_bool(mapping: dict[str, Any], *keys: str) -> bool | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, bool):
            return val
    return None


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _opt_int(value: Any, default: int = 1) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _extract_activity(raw: Any) -> str | None:
    if isinstance(raw, dict):
        owner = raw.get("owner")
        active = raw.get("activeAction")
        active_name = active.get("action") if isinstance(active, dict) else active
        if active_name:
            return f"{owner}:{active_name}" if owner and str(owner) != str(active_name) else str(active_name)
        return str(owner) if owner else None
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def extract_status_snapshot(raw_status: Any) -> dict[str, Any]:
    """Parse mine-ai-mcp view_status JSON (or flat status dict) into a normalized snapshot."""
    situation = _unwrap_status_dict(raw_status)
    if situation is None:
        return {
            "available": False,
            "health": None,
            "food": None,
            "dimension": None,
            "position": None,
            "on_ground": None,
            "in_water": None,
            "in_lava": None,
            "phase": None,
            "activity": None,
            "inventory": [],
            "nearby": {
                "players": [],
                "hostiles": [],
                "mobs": [],
                "dropped_items": [],
            },
        }

    vitals = situation["vitals"] if isinstance(situation.get("vitals"), dict) else situation
    dim_raw = situation.get("dimension")
    dimension = str(dim_raw).strip() if isinstance(dim_raw, str) and dim_raw.strip() else None

    pos_raw = situation.get("position") if "position" in situation else situation.get("pos")
    position: dict[str, Any] | None = None
    if isinstance(pos_raw, dict) and any(k in pos_raw for k in ("x", "y", "z")):
        position = {"x": pos_raw.get("x"), "y": pos_raw.get("y"), "z": pos_raw.get("z")}

    on_ground = _opt_bool(pos_raw, "onGround", "on_ground") if isinstance(pos_raw, dict) else None
    if on_ground is None:
        on_ground = _opt_bool(situation, "onGround", "on_ground")
    in_water = _opt_bool(pos_raw, "inWater", "in_water") if isinstance(pos_raw, dict) else None
    if in_water is None:
        in_water = _opt_bool(situation, "inWater", "in_water")
    in_lava = _opt_bool(pos_raw, "inLava", "in_lava") if isinstance(pos_raw, dict) else None
    if in_lava is None:
        in_lava = _opt_bool(situation, "inLava", "in_lava")

    clock = situation.get("clock")
    phase_raw = clock.get("phase") if isinstance(clock, dict) else situation.get("phase")
    phase = str(phase_raw).strip() if isinstance(phase_raw, str) and phase_raw.strip() else None

    activity = _extract_activity(situation.get("activity"))

    inv_raw = situation.get("inventory")
    if isinstance(inv_raw, dict) and isinstance(inv_raw.get("stacks"), list):
        raw_stacks = inv_raw["stacks"]
    elif isinstance(inv_raw, list):
        raw_stacks = inv_raw
    else:
        raw_stacks = []
    inventory: list[dict[str, Any]] = []
    for item in raw_stacks:
        if isinstance(item, dict):
            inventory.append({"name": str(item.get("name", "?")), "count": _opt_int(item.get("count"), 1)})
        else:
            inventory.append({"name": str(item), "count": 1})

    nearby_val = situation.get("nearby")
    nearby_raw: dict[str, Any] = nearby_val if isinstance(nearby_val, dict) else {}
    players: list[dict[str, Any]] = []
    for entry in nearby_raw.get("players") or ():
        if not isinstance(entry, dict):
            continue
        username = str(entry.get("username") or entry.get("name") or "").strip()
        if not username:
            continue
        players.append({
            "username": username,
            "distance": _opt_float(entry.get("distance")),
            "position": entry.get("position") if isinstance(entry.get("position"), dict) else None,
        })

    hostiles: list[dict[str, Any]] = []
    for entry in nearby_raw.get("hostiles") or ():
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        hostiles.append({
            "name": name,
            "distance": _opt_float(entry.get("distance")),
            "position": entry.get("position") if isinstance(entry.get("position"), dict) else None,
        })

    mobs: list[dict[str, Any]] = []
    for entry in nearby_raw.get("mobs") or ():
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        nearest = entry.get("nearest")
        dist = _opt_float(nearest.get("distance") if isinstance(nearest, dict) else entry.get("distance"))
        kind_raw = entry.get("kind")
        mobs.append({
            "name": name,
            "kind": str(kind_raw) if kind_raw is not None else None,
            "count": _opt_int(entry.get("count"), 1),
            "distance": dist,
        })

    raw_drops = nearby_raw.get("droppedItems")
    if raw_drops is None:
        raw_drops = nearby_raw.get("dropped_items")
    dropped_items: list[dict[str, Any]] = []
    for entry in raw_drops or ():
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        dropped_items.append({
            "name": name,
            "count": _opt_int(entry.get("count"), 1),
            "distance": _opt_float(entry.get("distance")),
        })

    return {
        "available": True,
        "health": vitals.get("health"),
        "food": vitals.get("food"),
        "dimension": dimension,
        "position": position,
        "on_ground": on_ground,
        "in_water": in_water,
        "in_lava": in_lava,
        "phase": phase,
        "activity": activity,
        "inventory": inventory,
        "nearby": {
            "players": players,
            "hostiles": hostiles,
            "mobs": mobs,
            "dropped_items": dropped_items,
        },
    }


def _fmt_coord(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "?"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else f"{value:.1f}"
    return str(value)


def _dist_sort_key(entry: dict[str, Any]) -> tuple[int, float]:
    dist = entry.get("distance")
    return (0, float(dist)) if isinstance(dist, (int, float)) else (1, 0.0)


def position_tag(snapshot: dict[str, Any]) -> str | None:
    """Return '(x,y,z dim)' from a status snapshot, or None when the position is unknown."""
    pos = snapshot.get("position")
    if not isinstance(pos, dict):
        return None
    values = [pos.get(axis) for axis in ("x", "y", "z")]
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
        return None
    coords = [str(round(v)) for v in values]
    dim = snapshot.get("dimension")
    return f"({','.join(coords)}{' ' + dim if dim else ''})"


def _fmt_dist_suffix(dist: Any) -> str:
    if isinstance(dist, (int, float)) and not isinstance(dist, bool):
        return f"@{round(dist)}m"
    return ""


def format_status_line(status: Any, death: DeathNotice | None = None) -> str:
    """Format a compact one-line status, appending footing, phase, nearby cues, and death notices."""
    if isinstance(status, dict):
        snap = extract_status_snapshot(status)
        situation = _unwrap_status_dict(status) or {}
        pos = snap["position"]
        if isinstance(pos, dict):
            pos_str = f"({_fmt_coord(pos.get('x'))},{_fmt_coord(pos.get('y'))},{_fmt_coord(pos.get('z'))})"
        else:
            raw_pos = situation.get("position") if "position" in situation else situation.get("pos")
            pos_str = str(raw_pos) if raw_pos is not None else "?"

        totals: dict[str, int] = {}
        for item in snap["inventory"]:
            totals[item["name"]] = totals.get(item["name"], 0) + item["count"]
        if totals:
            inv_str = ", ".join(f"{name}x{count}" for name, count in totals.items())
        else:
            raw_inv = situation.get("inventory")
            stacks = raw_inv.get("stacks") if isinstance(raw_inv, dict) else raw_inv
            # Only a known empty inventory is called empty; an unknown one is left out.
            inv_str = "empty" if stacks == [] else raw_inv if isinstance(raw_inv, str) else ""

        health = snap["health"] if snap["health"] is not None else "?"
        food = snap["food"] if snap["food"] is not None else "?"
        dim = snap["dimension"] if snap["dimension"] is not None else "?"
        parts = [
            f"health={health}",
            f"food={food}",
            f"dim={dim}",
            f"pos={pos_str}",
        ]
        if inv_str:
            parts.append(f"inv=[{inv_str}]")

        if snap["on_ground"] is False and not snap["in_water"]:
            parts.append("stance=airborne")
        if snap["in_lava"] is True:
            parts.append("in_lava=true")
        if snap["in_water"] is True:
            parts.append("in_water=true")
        if snap["phase"]:
            parts.append(f"phase={snap['phase']}")
        if snap["activity"] and snap["activity"] != "idle":
            parts.append(f"activity={snap['activity']}")

        nearby = snap["nearby"]
        mobs = [m for m in nearby["mobs"] if m.get("kind") not in _IGNORED_MOB_KINDS]
        for label, entries, limit, name_key, counted in (
            ("hostiles", nearby["hostiles"], 6, "name", False),
            ("mobs", mobs, 6, "name", True),
            ("players", nearby["players"], 4, "username", False),
            ("drops", nearby["dropped_items"], 6, "name", True),
        ):
            shown = sorted(entries, key=_dist_sort_key)[:limit]
            if shown:
                text = ", ".join(
                    e[name_key] + (f"x{e['count']}" if counted else "") + _fmt_dist_suffix(e["distance"])
                    for e in shown
                )
                parts.append(f"{label}=[{text}]")
        line = " ".join(parts)
    elif status is None:
        line = "(unavailable)"
    else:
        line = " ".join(str(status).split())

    if death is not None:
        line = f"{line} | you died ({death.cause}), items dropped at last position"
    return f"Status: {line}"


def _format_notes(notes: Any) -> str:
    if not notes:
        return "Team notes: (none)"
    if isinstance(notes, str):
        return f"Team notes: {notes}"
    lines: list[str] = []
    for entry in notes:
        if isinstance(entry, dict) and "text" in entry:
            player = str(entry.get("player") or "").strip()
            text = str(entry.get("text") or "").strip()
            if text:
                lines.append(f"{player}: {text}" if player else text)
        else:
            text = str(entry).strip()
            if text:
                lines.append(text)
    if not lines:
        return "Team notes: (none)"
    return "Team notes:\n" + "\n".join(lines)


def _format_chat(items: Any) -> str:
    if not items:
        return "New chat: (none)"
    if isinstance(items, str):
        return f"New chat: {items}"
    lines = [str(x) for x in items if str(x).strip()]
    if not lines:
        return "New chat: (none)"
    return "New chat:\n" + "\n".join(lines)


def _is_turn_boundary(content: types.Content) -> bool:
    if content.role != "user":
        return False
    parts = content.parts or []
    return not parts or not all(p.function_response is not None for p in parts)


def _turn_has_tool_use(turn: list[types.Content]) -> bool:
    return any(
        part.function_call is not None or part.function_response is not None
        for content in turn
        for part in (content.parts or [])
    )


def _shorten_one_line(value: Any, max_chars: int) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str) if isinstance(value, (dict, list)) else str(value)
    one_line = " ".join(text.split())
    if len(one_line) <= max_chars:
        return one_line
    return one_line[: max(0, max_chars - 3)] + "..."


def _shorten_turn_results(turn: list[types.Content], max_result_chars: int) -> list[types.Content]:
    shortened: list[types.Content] = []
    for content in turn:
        parts = content.parts or []
        if not any(p.function_response is not None for p in parts):
            shortened.append(content)
            continue
        new_parts: list[types.Part] = []
        for part in parts:
            if part.function_response is None:
                new_parts.append(part)
                continue
            fr = part.function_response
            summary = _shorten_one_line(fr.response, max_result_chars)
            new_parts.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        id=fr.id,
                        name=fr.name,
                        response={"summary": summary},
                    )
                )
            )
        shortened.append(types.Content(role=content.role, parts=new_parts))
    return shortened


def _cap_scalar(val: Any, max_len: int = 240) -> str | int | float | bool | None:
    if val is None or not isinstance(val, (str, int, float, bool)):
        return None
    if isinstance(val, str) and len(val) > max_len:
        return val[: max_len - 3] + "..."
    return val


def _hoist_bounded_fields(resp: dict[str, Any]) -> dict[str, Any]:
    """Preserve top-level and nested async/sync outcome fields before truncating oversized responses."""
    compact: dict[str, Any] = {}

    def _set_if_missing(dest_key: str, raw_val: Any) -> None:
        if dest_key in compact:
            return
        capped = _cap_scalar(raw_val)
        if capped is not None:
            compact[dest_key] = capped

    for key in ("state", "wakeReason", "actionId", "action", "status", "code", "error", "ok", "isError"):
        _set_if_missing(key, resp.get(key))
    if resp.get("rules"):
        compact["rules"] = resp["rules"]

    output = resp.get("output")
    if isinstance(output, dict):
        _set_if_missing("action", output.get("action"))
        out_result = output.get("result")
        if isinstance(out_result, dict):
            _set_if_missing("status", out_result.get("status"))
            _set_if_missing("code", out_result.get("code"))
            _set_if_missing("error", out_result.get("error"))
        _set_if_missing("status", output.get("status"))
        _set_if_missing("code", output.get("code"))
        _set_if_missing("error", output.get("error"))

    result = resp.get("result")
    if isinstance(result, dict):
        _set_if_missing("status", result.get("status"))
        _set_if_missing("code", result.get("code"))
        _set_if_missing("error", result.get("error"))

    return compact


def _bound_current_turn_results(turn: list[types.Content], max_chars: int) -> list[types.Content]:
    if max_chars <= 0:
        return turn
    bounded: list[types.Content] = []
    for content in turn:
        parts = content.parts or []
        if not any(p.function_response is not None for p in parts):
            bounded.append(content)
            continue
        changed = False
        new_parts: list[types.Part] = []
        for part in parts:
            if part.function_response is None:
                new_parts.append(part)
                continue
            fr = part.function_response
            serialized = json.dumps(fr.response, ensure_ascii=False, default=str)
            if len(serialized) <= max_chars:
                new_parts.append(part)
                continue
            changed = True
            compact = _hoist_bounded_fields(fr.response) if isinstance(fr.response, dict) else {}
            compact["truncated"] = True
            overhead = len(json.dumps({**compact, "summary": ""}, ensure_ascii=False, default=str))
            summary_budget = max(0, max_chars - overhead)
            compact["summary"] = _shorten_one_line(fr.response, summary_budget) if summary_budget >= 4 else ""
            # Re-measure after JSON escaping (quotes in summary add backslashes) so serialized size <= max_chars.
            while summary_budget > 0:
                encoded_len = len(json.dumps(compact, ensure_ascii=False, default=str))
                if encoded_len <= max_chars:
                    break
                summary_budget = max(0, summary_budget - (encoded_len - max_chars))
                compact["summary"] = _shorten_one_line(fr.response, summary_budget) if summary_budget >= 4 else ""
            new_parts.append(
                types.Part(
                    function_response=types.FunctionResponse(
                        id=fr.id,
                        name=fr.name,
                        response=compact,
                    )
                )
            )
        bounded.append(types.Content(role=content.role, parts=new_parts) if changed else content)
    return bounded


def _filter_end_game_tools(llm_request: LlmRequest, dimension: str | None) -> None:
    """Gate END_GAME tool schemas out of prompts when observed dimension is known and not the_end."""
    if dimension is None:
        return
    norm_dim = dimension.strip().lower().removeprefix("minecraft:")
    if not norm_dim or norm_dim == "the_end":
        return
    if llm_request.config is None or not llm_request.config.tools:
        return

    filtered_tools: list[Any] = []
    for tool in llm_request.config.tools:
        if isinstance(tool, types.Tool) and tool.function_declarations:
            kept = [fd for fd in tool.function_declarations if fd.name not in END_GAME]
            if kept:
                filtered_tools.append(tool.model_copy(update={"function_declarations": kept}))
        else:
            filtered_tools.append(tool)
    llm_request.config.tools = filtered_tools


def make_bounded_prompt_callback(
    role: Role,
    status_fn: Callable[[], Any],
    notes_fn: Callable[[], Any],
    chat_fn: Callable[[], Any],
    death_tracker: DeathTracker | None = None,
    max_turns: int = 8,
    max_result_chars: int = 160,
    max_current_result_chars: int = 2400,
    hint_fn: Callable[[], str | None] = lambda: None,
) -> Callable[[CallbackContext, LlmRequest], LlmResponse | None]:
    """Create an ADK before_model_callback that keeps prompt context bounded and prefix-cache friendly."""
    # load_roles already adds the roster, with any tools SIM moved; the default one is only for a role built without it.
    has_roster = "Team (bot = role):" in role.instructions
    sys_text = role.instructions if has_roster else f"{role.instructions}\n{team_list()}"

    def _before_model(callback_context: CallbackContext, llm_request: LlmRequest) -> LlmResponse | None:
        if llm_request.config is None:
            llm_request.config = types.GenerateContentConfig()
        llm_request.config.system_instruction = sys_text

        raw_status = status_fn()
        snap = extract_status_snapshot(raw_status)
        _filter_end_game_tools(llm_request, snap["dimension"])

        death = death_tracker.for_turn(callback_context.invocation_id) if death_tracker is not None else None
        hint = hint_fn()
        header = "\n".join([
            format_status_line(raw_status, death),
            *([hint] if hint else []),
            _format_notes(notes_fn()),
            _format_chat(chat_fn()),
        ])

        turns: list[list[types.Content]] = []
        for content in llm_request.contents or []:
            if _is_turn_boundary(content) or not turns:
                turns.append([content])
            else:
                turns[-1].append(content)

        # Require a tool call on the first LLM call of a turn (and drop prior text-only turns)
        # so weak models cannot lock the sliding window into a short-text degeneration loop.
        current_needs_tool = bool(turns) and not _turn_has_tool_use(turns[-1])
        llm_request.config.tool_config = types.ToolConfig(
            function_calling_config=types.FunctionCallingConfig(
                mode=(
                    types.FunctionCallingConfigMode.ANY
                    if current_needs_tool
                    else types.FunctionCallingConfigMode.AUTO
                )
            )
        )

        useful_turns = [t for t in turns[:-1] if _turn_has_tool_use(t)] + turns[-1:] if turns else []
        kept_turns = useful_turns[-max_turns:] if max_turns > 0 else []

        # Place shortened older turns BEFORE the live mutating status/notes/chat header so
        # the prompt prefix stays KV-cacheable across turns while the current turn stays fresh.
        header_content = types.Content(role="user", parts=[types.Part(text=header)])
        if kept_turns:
            trimmed_contents: list[types.Content] = []
            for turn in kept_turns[:-2]:
                trimmed_contents.extend(_shorten_turn_results(turn, max_result_chars))
            for turn in kept_turns[-2:-1]:
                # A turn stopped at the call cap ends on a tool result the model has not read yet.
                unread = turn[-1:] if any(p.function_response is not None for p in turn[-1].parts or []) else []
                trimmed_contents.extend(_shorten_turn_results(turn[: len(turn) - len(unread)], max_result_chars))
                trimmed_contents.extend(_bound_current_turn_results(unread, max_current_result_chars))
            trimmed_contents.append(header_content)
            trimmed_contents.extend(_bound_current_turn_results(kept_turns[-1], max_current_result_chars))
        else:
            trimmed_contents = [header_content]

        llm_request.contents = trimmed_contents
        return None

    return _before_model


async def run_bounded_turn(
    runner: Runner,
    *,
    user_id: str,
    session_id: str,
    new_message: types.Content,
    run_config: RunConfig = TURN_RUN_CONFIG,
    logger: RunLogger | None = None,
    agent: str = "",
) -> bool:
    """Run one turn capped by run_config.max_llm_calls; log recovery and return False if capped."""
    try:
        async for _ in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=new_message,
            run_config=run_config,
        ):
            pass
    except LlmCallsLimitExceededError:
        if logger is not None:
            logger.log(
                "recovery",
                agent=agent,
                event="max_llm_calls",
                max_llm_calls=run_config.max_llm_calls,
            )
        return False
    return True
