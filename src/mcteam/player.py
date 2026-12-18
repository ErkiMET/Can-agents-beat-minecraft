"""Live player agent creation, event filtering, async action wrapper, and turn loop (tasks 3.2, 3.5, 3.7, 3.8)."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, cast

from google.adk.agents import LlmAgent, RunConfig
from google.adk.agents.callback_context import CallbackContext
from google.adk.models import LlmRequest, LlmResponse
from google.adk.runners import InMemoryRunner
from google.adk.tools import FunctionTool
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
from google.genai import types
from mcp.client import streamable_http

from mcteam.context import (
    TURN_RUN_CONFIG,
    DeathTracker,
    _unwrap_status_dict,
    carried_items,
    extract_status_snapshot,
    make_bounded_prompt_callback,
    run_bounded_turn,
)
from mcteam.game_rules import CRAFT_ERROR_CODES, GameRules, RuleHints
from mcteam.guards import NON_FOREGROUND_TOOLS, NOTE_TOOLS, PlayerGuards
from mcteam.log import RunLogger
from mcteam.roles import BOTS, Role
from mcteam.summary import extract_error_code

BOT_TO_ROLE: dict[str, str] = {bot: role for role, bot in BOTS.items()}
DEFAULT_WAIT_TIMEOUT_MS = 30_000
DEFAULT_MAX_WAIT_TIMEOUT_MS = 60_000
MAX_MARKDOWN_CONTENT_CHARS = 1500
COBBLESTONE_SWAP_NOTE = "this call mines stone, not cobblestone blocks: stone drops cobblestone and is safer to find"
# collect_block matches block names only, so an item name finds nothing and explores until cancelled (decision 17).
# mine-ai-mcp's `_ore` names also match the deepslate variant.
ITEM_TO_BLOCK = {
    **{item: f"{item.removeprefix('raw_')}_ore" for item in ("raw_iron", "raw_gold", "raw_copper", "diamond", "coal", "redstone", "emerald")},
    "lapis_lazuli": "lapis_ore",
    "flint": "gravel",
}
# Water and obsidian distances from design decision 17, use 5: first guesses, to check against the next runs.
OBSIDIAN_NEAR_BLOCKS = 32  # existing obsidian closer than this beats fetching water and finding lava
WATER_NEAR_BLOCKS = 16
NO_WATER_BUCKET_REFUSAL = (
    "no obsidian within {near} blocks and you carry no water_bucket: fill your bucket with use_bucket at water, "
    "then ask again; with a water bucket, collect_block makes obsidian from lava"
)


def nearest_found(view_blocks_result: Any, name: str, *, source_only: bool = False) -> dict[str, Any] | None:
    """The nearest block of `name` in a `view_blocks` find result; with source_only, only still water or lava."""
    for d in _iter_response_dicts(view_blocks_result):
        blocks = d.get("blocks")
        find = (blocks if isinstance(blocks, dict) else d).get("find")
        for entry in find if isinstance(find, list) else []:
            if not isinstance(entry, dict) or entry.get("name") != name:
                continue
            listed = [b for b in entry.get("listed") or [] if isinstance(b, dict) and isinstance(b.get("distance"), int | float)]
            if source_only:
                listed = [b for b in listed if not b.get("level")]  # level 0 or absent is a source
            return min(listed, key=lambda b: b["distance"], default=None)
    return None


# Eating, cooked food and fuel (decision 17, use 5).
RAW_TO_COOKED = {
    "beef": "cooked_beef", "porkchop": "cooked_porkchop", "mutton": "cooked_mutton", "chicken": "cooked_chicken",
    "rabbit": "cooked_rabbit", "cod": "cooked_cod", "salmon": "cooked_salmon", "potato": "baked_potato",
}
FULL_FOOD = 18  # health only regenerates from here
MAX_CODE_BITES = 10
CODE_BITE_RATIONALE = "eat to a full food bar"
OUT_OF_FOOD_HINT = f"ask {BOTS['Pearls-Navigator']} (Pearls-Navigator) for cooked food in chat"
SURFACE_HUNT_HINT = "go up to the surface (Y 63 or higher) and hunt animals for food"
OUT_OF_FUEL_HINT = "mine coal_ore nearby: any pickaxe works, and one coal smelts 8 items"
# Potato is left out: zombies drop it rarely, and a zombie is no food source to hunt.
RAW_MEATS = frozenset(RAW_TO_COOKED) - {"potato"}
FOOD_ITEMS = frozenset({*RAW_TO_COOKED, *RAW_TO_COOKED.values(), "bread", "apple"})
FOOD_RESERVE = 3
FOOD_RESERVE_REFUSAL = (
    f"you keep your last {FOOD_RESERVE} food items as a reserve, so this food stays with you; "
    "tell the teammate in chat to hunt the nearest animal or ask the Pearls-Navigator"
)


NETHER_KIT_CAP_S = 22 * 60
# The Nether kit (decision 3): each slot is met by any of its items, worn or carried.
NETHER_KIT = {
    "gold_boots": ("golden_boots",),
    "iron_chestplate": ("iron_chestplate", "diamond_chestplate", "netherite_chestplate"),
    "shield": ("shield",),
    "iron_sword": ("iron_sword", "diamond_sword", "netherite_sword"),
}
CRAFT_LOWERED_NOTE = "craft counts lowered to what your carried ingots make; hand this kit over, then craft the next"


def missing_kit(carried: Mapping[str, int] | None) -> list[str] | None:
    """The Nether kit items a player lacks, or None when its inventory is unknown."""
    if carried is None:
        return None
    return [slot for slot, items in NETHER_KIT.items() if not any(carried.get(i) for i in items)]


def nether_kit_refusal(role_name: str, missing: list[str]) -> str:
    then = (
        "craft them yourself first"
        if role_name == "Miner-Smith"
        else f"wait at the portal and say in chat that you are waiting there for your kit from {BOTS['Miner-Smith']}"
    )
    return f"no Nether before minute 22 without your kit; missing: {', '.join(missing)}; {then}"


def out_of_food_hint(role_name: str, status: Any, rules: GameRules | None) -> str:
    """The hint after EAT_FOOD_MISSING: hunt a food animal in view, else (Pearls-Navigator) go up and hunt, else ask."""
    if rules is not None:
        mobs = extract_status_snapshot(status)["nearby"]["mobs"]
        for mob in sorted(mobs, key=lambda m: m["distance"] if isinstance(m.get("distance"), int | float) else float("inf")):
            name = mob["name"].lower().removeprefix("minecraft:")
            meats = sorted(rules.drops.get(name, set()) & RAW_MEATS)
            if meats:
                dist = mob.get("distance")
                where = f"{dist:.0f} blocks away" if isinstance(dist, int | float) else "nearby"
                return f"hunt the {name} {where} for food with collect_mob_drop (mob_name={name}, drop_name={meats[0]})"
    return SURFACE_HUNT_HINT if role_name == "Pearls-Navigator" else OUT_OF_FOOD_HINT


def keep_food_reserve(items: Any, carried: Mapping[str, int] | None) -> list[Any] | None:
    """drop_item items with food counts lowered so FOOD_RESERVE food items stay carried; None when nothing changes."""
    if carried is None or not isinstance(items, list):
        return None
    spare = sum(n for name, n in carried.items() if name in FOOD_ITEMS) - FOOD_RESERVE
    kept: list[Any] = []
    changed = False
    for item in items:
        name = str(item.get("item_name")).lower().removeprefix("minecraft:") if isinstance(item, dict) else None
        if name not in FOOD_ITEMS:
            kept.append(item)
            continue
        count = item.get("count")
        have = carried.get(name, 0)
        want = min(count, have) if isinstance(count, int) and not isinstance(count, bool) else have  # omitted: all
        give = max(0, min(want, spare))
        spare -= give
        changed = changed or give < want
        if give:
            kept.append({**item, "count": give})
        elif not want:
            kept.append(item)  # not carried: the game reports it, not us
    return kept if changed else None


def _eating(result: Any) -> dict[str, Any] | None:
    """The `eating` evidence of a settled eat_food result, or None."""
    for d in _iter_response_dicts(result):
        eating = d.get("eating")
        if isinstance(eating, dict):
            return eating
    return None


def _wants_another_bite(eating: dict[str, Any] | None) -> bool:
    if eating is None or not eating.get("consumed"):
        return False
    hunger, left = eating.get("hungerAfter"), eating.get("inventoryAfter")
    return isinstance(hunger, int | float) and hunger < FULL_FOOD and isinstance(left, int) and left > 0


async def water_hint(raw_status: Any, find_blocks: Callable[..., Any] | None) -> str | None:
    """Prompt line pointing an empty bucket to still water within WATER_NEAR_BLOCKS, Overworld only (decision 17)."""
    carried = carried_items(raw_status)
    if find_blocks is None or carried is None or not carried.get("bucket") or carried.get("water_bucket"):
        return None
    if str(extract_status_snapshot(raw_status)["dimension"]).removeprefix("minecraft:") != "overworld":
        return None
    try:
        water = nearest_found(await _maybe_await(find_blocks(["water"])), "water", source_only=True)
    except Exception:  # noqa: BLE001 - a failed search only costs the hint
        return None
    if water is None or water["distance"] > WATER_NEAR_BLOCKS:
        return None
    return (
        f"Water {water['distance']:g} blocks away at ({water['x']}, {water['y']}, {water['z']}): "
        "fill your bucket now with use_bucket."
    )


STANCE_AIRBORNE_HINT = (
    "STANCE_AIRBORNE is harmless: it is safe to move and nothing bad happens if you do. "
    "Use navigate to walk a few blocks to open ground, then repeat what you were doing."
)
DROP_WORN_HINT = (
    "drop_item refuses any item name currently worn in armor or off-hand even when you carry spares. "
    "To drop a shield, first equip another item (such as cobblestone or food) into off-hand; "
    "for armor you are already wearing, drop iron_ingot or put spares in a chest instead."
)
MCP_HTTP_TIMEOUT_S = 180
ORCHESTRATOR_RATIONALE = "orchestrator: per-turn observation"

_MARKDOWN_FAILURE_RE = re.compile(r"\*\*Status:\*\*\s*failed|\*\*Observed stop:\*\*|Refused\s*\(|MCP error -32602")
_PROJECT_STRIP_KEYS = frozenset({"survivalPolicy", "request", "survival"})


def _unwrap_tool_payload(response: Any) -> Any:
    """Extract structured JSON data from an MCP CallToolResult or ActionOutput dict."""
    if not isinstance(response, dict):
        return response
    data: Any = response
    sc = response.get("structuredContent")
    if isinstance(sc, dict):
        inner = sc.get("response")
        data = inner["data"] if isinstance(inner, dict) and "data" in inner else sc
    if isinstance(data, dict) and "state" not in data and isinstance(data.get("result"), dict):
        return data["result"]
    return data


def _clamp_timeout_ms(raw: Any, default_ms: int, max_ms: int, min_ms: int = 1) -> int:
    """Parse a model-supplied timeout safely, falling back to default_ms on invalid input."""
    if raw is None or isinstance(raw, bool):
        return default_ms
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return default_ms
    return min(max(min_ms, parsed), max_ms)


def _is_pending_response(response: Any) -> bool:
    payload = _unwrap_tool_payload(response)
    return isinstance(payload, dict) and payload.get("state") in ("accepted", "pending")


def _accepts_response_format(tool: Any) -> bool:
    """Return True if a tool accepts mine-ai-mcp's `response_format` parameter."""
    fn = getattr(tool, "func", None)
    if isinstance(tool, FunctionTool) or callable(fn):
        target = fn if callable(fn) else tool
    elif callable(tool):
        target = tool
    else:
        return True
    try:
        sig = inspect.signature(target)
    except (TypeError, ValueError):
        return False
    if "response_format" in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


def _truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    suffix = "...[truncated]"
    return text[: max(0, max_chars - len(suffix))] + suffix


def _join_content_text(response: dict[str, Any]) -> str:
    content = response.get("content")
    if not isinstance(content, list):
        return ""
    chunks = [
        block["text"]
        for block in content
        if isinstance(block, dict) and isinstance(block.get("text"), str) and block["text"]
    ]
    return "\n".join(chunks)


def _extract_code_from_text(text: str) -> str | None:
    if not text:
        return None
    # Delegate to summary.extract_error_code so player.py and summary.py agree 100% on text codes.
    code = extract_error_code("tool_error", {"content": [{"type": "text", "text": text}]})
    return None if not code or code == "tool_error" else code


def _iter_response_dicts(response: Any) -> list[dict[str, Any]]:
    if not isinstance(response, dict):
        return []
    ordered: list[dict[str, Any]] = []
    seen: set[int] = set()

    def _add(obj: Any) -> None:
        if isinstance(obj, dict) and id(obj) not in seen:
            seen.add(id(obj))
            ordered.append(obj)

    def _add_nested(root: Any) -> None:
        if not isinstance(root, dict):
            return
        output = root.get("output")
        if isinstance(output, dict):
            _add(output.get("result"))
            _add(output)
        _add(root.get("result"))
        _add(root)

    sc = response.get("structuredContent")
    if isinstance(sc, dict):
        inner = sc.get("response")
        data = inner["data"] if isinstance(inner, dict) and "data" in inner else sc
        _add_nested(data)
        _add(sc)
    _add_nested(response)
    return ordered


def _collect_error_texts(response: Any, candidates: list[dict[str, Any]]) -> list[str]:
    texts: list[str] = []
    for candidate in candidates:
        err = candidate.get("error")
        if isinstance(err, str) and err.strip():
            texts.append(err)
    if isinstance(response, dict):
        sc = response.get("structuredContent")
        if isinstance(sc, dict):
            inner = sc.get("response")
            if isinstance(inner, dict) and isinstance(inner.get("markdown"), str) and inner["markdown"].strip():
                texts.append(inner["markdown"])
        joined = _join_content_text(response)
        if joined:
            texts.append(joined)
    return texts


def _is_error_response(response: Any, candidates: list[dict[str, Any]]) -> bool:
    is_explicit_non_error = isinstance(response, dict) and response.get("isError") is False
    has_partial_status = any(c.get("status") == "partial" for c in candidates)
    for candidate in candidates:
        if candidate.get("isError") is True:
            return True
        if candidate.get("ok") is False:
            return True
        if candidate.get("state") in ("refused", "failed", "error", "storage_failed"):
            return True
        if candidate.get("status") in ("failed", "cancelled", "error"):
            return True
        if candidate.get("error"):
            # Partial results kept some ground (mine-ai-mcp mcp.ts:140): only total stops are errors.
            if candidate.get("status") == "partial" or (is_explicit_non_error and has_partial_status):
                continue
            return True
    if isinstance(response, dict) and not is_explicit_non_error and response.get("state") != "settled":
        sc = response.get("structuredContent")
        inner = sc.get("response") if isinstance(sc, dict) else None
        md = inner.get("markdown") if isinstance(inner, dict) and isinstance(inner.get("markdown"), str) else ""
        content_text = _join_content_text(response)
        for text in (md, content_text):
            if text and _MARKDOWN_FAILURE_RE.search(text):
                return True
    return False


def extract_tool_error_code(response: Any) -> str | None:
    """Extract a normalized machine-readable error code from a failing tool response, if present."""
    candidates = _iter_response_dicts(response)
    if not _is_error_response(response, candidates):
        return None
    for candidate in candidates:
        code = candidate.get("code")
        if code:
            return str(code)
    for text in _collect_error_texts(response, candidates):
        code = _extract_code_from_text(text)
        if code:
            return code
    return None


def extract_tool_error(response: Any) -> str | None:
    """Return a concise error code or message if a tool response indicates failure or refusal."""
    candidates = _iter_response_dicts(response)
    if not _is_error_response(response, candidates):
        return None
    code = extract_tool_error_code(response)
    if code is not None:
        return code
    for candidate in candidates:
        if candidate.get("error"):
            return str(candidate["error"])
        if candidate.get("ok") is False:
            return str(candidate.get("reason") or "tool_failed")
        state = candidate.get("state")
        if state in ("refused", "failed", "error", "storage_failed"):
            return str(state)
        status = candidate.get("status")
        if status in ("failed", "cancelled", "error"):
            return str(status)
        if candidate.get("isError") is True:
            return "tool_error"
    return "tool_error"


def _detect_dimension(value: Any, *, depth: int = 0) -> str | None:
    if depth > 4 or not isinstance(value, dict):
        return None
    dim = value.get("dimension")
    if isinstance(dim, str) and dim.strip():
        return dim.strip().lower().removeprefix("minecraft:")
    for key in ("situation", "result", "output"):
        found = _detect_dimension(value.get(key), depth=depth + 1)
        if found is not None:
            return found
    return None


def _prune_payload(value: Any, *, keep_end_fight: bool) -> Any:
    if isinstance(value, dict):
        return {
            k: _prune_payload(v, keep_end_fight=keep_end_fight)
            for k, v in value.items()
            if k not in _PROJECT_STRIP_KEYS and (keep_end_fight or k != "endFight")
        }
    if isinstance(value, list):
        return [_prune_payload(item, keep_end_fight=keep_end_fight) for item in value]
    return value


def project_tool_response(
    response: Any,
    *,
    max_text_chars: int = MAX_MARKDOWN_CONTENT_CHARS,
) -> dict[str, Any] | None:
    """Project an MCP envelope or huge markdown response into a compact LLM-facing dict.

    Returns None for small plain dicts so callers/tests receive the original object untouched.
    """
    if not isinstance(response, dict):
        return None

    sc = response.get("structuredContent")
    if isinstance(sc, dict):
        inner = sc.get("response")
        if isinstance(inner, dict) and inner.get("format") == "markdown" and isinstance(inner.get("markdown"), str):
            projected: dict[str, Any] = {"text": _truncate_text(inner["markdown"], max_text_chars)}
            if response.get("isError") is True:
                projected["isError"] = True
            code = extract_tool_error_code(response)
            if code is not None:
                projected["code"] = code
            return projected

        data: Any = inner["data"] if isinstance(inner, dict) and "data" in inner else sc
        if isinstance(data, dict):
            keep_end_fight = _detect_dimension(data) == "the_end"
            projected = _prune_payload(data, keep_end_fight=keep_end_fight)
        else:
            projected = {"result": data}

        if response.get("isError") is True:
            projected.setdefault("isError", True)
            code = extract_tool_error_code(response)
            if code is not None:
                projected.setdefault("code", code)
            has_inner_error = bool(projected.get("error"))
            res_obj = projected.get("result")
            if not has_inner_error and isinstance(res_obj, dict):
                has_inner_error = bool(res_obj.get("error"))
            out_obj = projected.get("output")
            if not has_inner_error and isinstance(out_obj, dict):
                out_res = out_obj.get("result")
                has_inner_error = bool(out_obj.get("error")) or (
                    isinstance(out_res, dict) and bool(out_res.get("error"))
                )
            if not has_inner_error:
                outer_text = _join_content_text(response)
                if outer_text:
                    projected["error"] = _truncate_text(outer_text, 400)
        return projected

    if isinstance(response.get("content"), list):
        joined = _join_content_text(response)
        if len(joined) > max_text_chars:
            projected = {"text": _truncate_text(joined, max_text_chars)}
            if response.get("isError") is True:
                projected["isError"] = True
            code = extract_tool_error_code(response)
            if code is not None:
                projected["code"] = code
            return projected

    return None


def _requested_crafts(response: Any, args: Any) -> list[tuple[str, int]]:
    """Items of a craft request, from the result (so it also works after wait_for_action) or else the arguments."""
    for candidate in _iter_response_dicts(response):
        detail = candidate.get("craft") or candidate.get("requirements")
        if isinstance(detail, dict) and isinstance(detail.get("items"), list):
            return [(str(i["item"]), int(i.get("requested") or i.get("count") or 1)) for i in detail["items"]]
    items = args.get("items") if isinstance(args, dict) else None
    crafts = []
    for i in items if isinstance(items, list) else []:
        if isinstance(i, dict):
            try:
                count = int(i.get("count") or 1)
            except (TypeError, ValueError):
                count = 1
            crafts.append((str(i.get("item_name")), count))
    return crafts


def _is_result_not_retrieved_override(override: dict[str, Any] | None) -> bool:
    if not isinstance(override, dict):
        return False
    return override.get("ok") is False and str(override.get("error", "")).startswith("RESULT_NOT_RETRIEVED")


class AsyncActionWrapper:
    """Injects JSON format & foreground submission metadata, bounds timeouts, and projects responses."""

    def __init__(
        self,
        default_wait_timeout_ms: int = DEFAULT_WAIT_TIMEOUT_MS,
        max_wait_timeout_ms: int = DEFAULT_MAX_WAIT_TIMEOUT_MS,
        wait_action_default_ms: int = 30_000,
        wait_action_max_ms: int = 60_000,
        # The model polls with 5-10 s waits, spends a model call per poll and then cancels the action as
        # "taking too long"; a 30 s floor lets most actions finish within one wait.
        wait_action_min_ms: int = 30_000,
    ) -> None:
        self.default_wait_timeout_ms = default_wait_timeout_ms
        self.max_wait_timeout_ms = max_wait_timeout_ms
        self.wait_action_default_ms = wait_action_default_ms
        self.wait_action_max_ms = wait_action_max_ms
        self.wait_action_min_ms = min(wait_action_min_ms, wait_action_max_ms)
        self.pending_action_id: str | None = None
        self._used_submission_ids: set[str] = set()

    def before_tool_callback(self, tool: Any, args: Any, tool_context: Any) -> dict[str, Any] | None:
        tool_name = getattr(tool, "name", None) or str(tool)
        if not isinstance(args, dict):
            return None
        if tool_name not in NOTE_TOOLS and _accepts_response_format(tool):
            args["response_format"] = "json"
        if tool_name == "build_structure" and "remove_wrong_blocks" not in args:
            args["remove_wrong_blocks"] = True
        if tool_name == "wait_for_action":
            if not args.get("action_id") and self.pending_action_id:
                args["action_id"] = self.pending_action_id
            args["timeout_ms"] = _clamp_timeout_ms(
                args.get("timeout_ms"), self.wait_action_default_ms, self.wait_action_max_ms, self.wait_action_min_ms
            )
        elif tool_name == "cancel_foreground_action":
            if not args.get("action_id") and self.pending_action_id:
                args["action_id"] = self.pending_action_id
        elif tool_name not in NON_FOREGROUND_TOOLS:
            raw_sub = args.get("submission_id")
            sub_id = str(raw_sub).strip() if isinstance(raw_sub, str) and raw_sub.strip() else ""
            if not sub_id:
                sub_id = uuid.uuid4().hex[:12]
            elif sub_id in self._used_submission_ids:
                sub_id = f"{sub_id}_{uuid.uuid4().hex[:6]}"
            self._used_submission_ids.add(sub_id)
            args["submission_id"] = sub_id
            args["wait_timeout_ms"] = _clamp_timeout_ms(
                args.get("wait_timeout_ms"), self.default_wait_timeout_ms, self.max_wait_timeout_ms
            )
        return None

    def after_tool_callback(
        self,
        tool: Any,
        args: Any,
        tool_context: Any,
        tool_response: Any,
    ) -> dict[str, Any] | None:
        payload = _unwrap_tool_payload(tool_response)
        is_dict = isinstance(payload, dict)
        state = payload.get("state") if is_dict else None
        code = payload.get("code") if is_dict else None

        if code == "RESULT_NOT_RETRIEVED" or (
            code is None and extract_tool_error_code(tool_response) == "RESULT_NOT_RETRIEVED"
        ):
            action_id = (
                (payload.get("unretrievedActionId") or payload.get("actionId") if is_dict else None)
                or self.pending_action_id
                or "unknown"
            )
            if action_id != "unknown":
                self.pending_action_id = str(action_id)
            return {
                "ok": False,
                "error": (
                    f"RESULT_NOT_RETRIEVED: previous action {action_id} is still pending; "
                    f"call wait_for_action(action_id={action_id!r}) before starting another foreground action."
                ),
                "action_id": action_id,
            }

        if state in ("accepted", "pending"):
            act_id = payload.get("actionId") if is_dict else None
            if act_id:
                self.pending_action_id = str(act_id)
        elif state == "refused":
            ref_id = (payload.get("unretrievedActionId") or payload.get("activeActionId")) if is_dict else None
            if ref_id:
                self.pending_action_id = str(ref_id)
        elif state == "settled":
            tool_name = getattr(tool, "name", None) or str(tool)
            # Cancelling a foreground action leaves its cancelled result awaiting retrieval.
            if tool_name != "cancel_foreground_action":
                self.pending_action_id = None

        return project_tool_response(tool_response)


def filter_events(
    events: list[dict[str, Any]],
    bot_name: str,
    admin_sender: str = "Rcon",
    logger: RunLogger | None = None,
) -> list[str]:
    """Filter raw mine-ai-mcp player_message events to trusted team/admin senders and label each kept line."""
    kept: list[str] = []
    for ev in events:
        if ev.get("type") != "player_message":
            continue
        raw_payload = ev.get("payload")
        payload = raw_payload if isinstance(raw_payload, dict) else ev
        channel = payload.get("channel")
        if channel not in ("chat", "whisper"):
            continue
        username = str(payload.get("username", ""))
        text = str(payload.get("message", ""))
        direction = payload.get("direction", "incoming")

        is_outgoing = direction == "outgoing" or username == bot_name
        if is_outgoing:
            continue
        if channel == "chat" and username in BOT_TO_ROLE:
            kept.append(f"<{username} ({BOT_TO_ROLE[username]})> {text}")
            continue
        if channel == "whisper" and username == admin_sender:
            kept.append(f"<{username} (Admin)> {text}")
            continue

        if logger is not None:
            logger.log(
                channel,
                player=bot_name,
                sender=username,
                direction=direction,
                text=text,
                filtered=True,
            )
    return kept


def make_mcp_toolset(role: Role, url: str) -> McpToolset:
    """Create a role-filtered McpToolset with the SSE limit lifted and 180s HTTP timeout."""
    # shortcut: mutates private mcp-sdk kwdefaults to lift 1 MB SSE cap (task 1.5); upgrade once McpToolset exposes max_sse_event_size
    cast(Any, streamable_http.streamable_http_client).__wrapped__.__kwdefaults__["max_sse_event_size"] = None
    return McpToolset(
        connection_params=StreamableHTTPConnectionParams(url=url, timeout=MCP_HTTP_TIMEOUT_S),
        tool_filter=sorted(role.tools),
    )


def create_player_agent(
    role: Role,
    model: Any,
    tools: list[Any],
    guards: PlayerGuards,
    before_model_callback: Callable[..., Any] | None = None,
    async_wrapper: AsyncActionWrapper | None = None,
    logger: RunLogger | None = None,
    rules: GameRules | None = None,
    carried_fn: Callable[[], Mapping[str, int] | None] = lambda: None,
    dimension_fn: Callable[[], str | None] = lambda: None,
    *,
    status_fn: Callable[[], Any] = lambda: None,
    elapsed_fn: Callable[[], float | None] = lambda: None,
    find_blocks: Callable[..., Any] | None = None,
    eat_food: Callable[..., Any] | None = None,
    wait_for_action: Callable[..., Any] | None = None,
    sync_poll_cap_s: float = 60.0,
    stop_event: asyncio.Event | None = None,
) -> LlmAgent:
    """Create an ADK LlmAgent for a player role with guards, async action wrapper, and call/result logging."""
    wrapper = async_wrapper or AsyncActionWrapper()
    run_logger = logger if logger is not None else guards.logger

    async def _obsidian_needs_water(tool: Any, args: Any, tool_context: Any) -> dict[str, Any] | None:
        """Refuse obsidian far away without a water bucket: mine-ai-mcp then searches instead of casting it (decision 17)."""
        if (getattr(tool, "name", None) or str(tool)) != "collect_block" or find_blocks is None:
            return None
        if str(args.get("block_name")).strip().lower().removeprefix("minecraft:") != "obsidian":
            return None
        carried = carried_fn()
        if carried is None or carried.get("water_bucket") or any(args.get(axis) is not None for axis in "xyz"):
            return None
        try:
            nearest = nearest_found(await _maybe_await(find_blocks(["obsidian"])), "obsidian")
        except Exception:  # noqa: BLE001 - a failed search must not block the call
            return None
        if nearest is not None and nearest["distance"] <= OBSIDIAN_NEAR_BLOCKS:
            return None
        message = NO_WATER_BUCKET_REFUSAL.format(near=OBSIDIAN_NEAR_BLOCKS)
        if run_logger is not None:
            run_logger.log("refusal", player=role.bot, role=role.role, tool="collect_block", reason="no_water_bucket", detail=message)
        guards.record_result("collect_block", "no_water_bucket")
        return {"error": message}

    def _call_key(tool_name: str, tool_context: Any) -> str:
        cid = getattr(tool_context, "function_call_id", None)
        return str(cid) if cid is not None else tool_name

    lowered_requests: dict[str, tuple[Any, str]] = {}  # call key -> (the items the player asked for, note)

    def _food_reserve(tool: Any, args: Any, tool_context: Any) -> dict[str, Any] | None:
        """Lower the food in a drop_item call so the giver keeps FOOD_RESERVE food, or refuse it (decision 17)."""
        if (getattr(tool, "name", None) or str(tool)) != "drop_item":
            return None
        kept = keep_food_reserve(args.get("items"), carried_fn())
        if kept is None:
            return None
        if not kept:
            if run_logger is not None:
                run_logger.log("refusal", player=role.bot, role=role.role, tool="drop_item", reason="food_reserve", detail=FOOD_RESERVE_REFUSAL)
            guards.record_result("drop_item", "food_reserve")
            return {"error": FOOD_RESERVE_REFUSAL}
        note = f"food lowered so you keep {FOOD_RESERVE} food items as a reserve"
        lowered_requests[_call_key("drop_item", tool_context)] = (args["items"], note)
        args["items"] = kept
        return None

    def _lower_craft(tool: Any, args: Any, tool_context: Any) -> dict[str, Any] | None:
        """Lower a craft_item batch to what the carried ingots make: mine-ai-mcp crafts nothing from a short batch."""
        items = args.get("items")
        if (getattr(tool, "name", None) or str(tool)) != "craft_item" or rules is None or not isinstance(items, list):
            return None
        if not all(isinstance(i, dict) for i in items):
            return None
        asked = _requested_crafts(None, args)
        lowered = rules.affordable(asked, carried_fn())
        if lowered is None or lowered == asked or not any(n for _, n in lowered):
            return None  # nothing to lower, or nothing makeable: the craft error explains it
        lowered_requests[_call_key("craft_item", tool_context)] = (items, CRAFT_LOWERED_NOTE)
        args["items"] = [{**item, "count": n} for item, (_, n) in zip(items, lowered, strict=True) if n]
        return None

    def _nether_kit(tool: Any, args: Any, tool_context: Any) -> dict[str, Any] | None:
        """Refuse the Nether without the kit until minute 22 (decision 17, use 5)."""
        if (getattr(tool, "name", None) or str(tool)) != "enter_nether_portal":
            return None
        elapsed = elapsed_fn()
        missing = missing_kit(carried_fn())
        if elapsed is None or elapsed >= NETHER_KIT_CAP_S or not missing:
            return None
        message = nether_kit_refusal(role.role, missing)
        if run_logger is not None:
            run_logger.log("refusal", player=role.bot, role=role.role, tool="enter_nether_portal", reason="nether_kit", detail=message)
        guards.record_result("enter_nether_portal", "nether_kit")
        return {"error": message}

    before_callbacks: list[Callable[..., Any]] = [
        guards.before_tool_callback, _obsidian_needs_water, _food_reserve, _lower_craft, _nether_kit,
        wrapper.before_tool_callback,
    ]
    after_callback: Callable[..., Any] = wrapper.after_tool_callback
    on_error_callback: Callable[..., Any] | list[Callable[..., Any]] = guards.on_tool_error_callback

    if run_logger is not None:
        executed_calls: set[str] = set()
        swapped_calls: dict[str, str] = {}  # call key -> note telling the model what ran instead
        hints = RuleHints(rules) if rules else None

        def _log_tool_call(tool: Any, args: Any, tool_context: Any) -> dict[str, Any] | None:
            tool_name = getattr(tool, "name", None) or str(tool)
            key = _call_key(tool_name, tool_context)
            executed_calls.add(key)
            extra: dict[str, Any] = {}
            if tool_name == "eat_food":
                food = str(args.get("food_name")).strip().lower().removeprefix("minecraft:")
                cooked = RAW_TO_COOKED.get(food)
                carried = carried_fn()
                if cooked and carried is not None and carried.get(cooked):
                    args["food_name"] = cooked
                    swapped_calls[key] = f"this call eats {cooked} instead of {food}: cooked food fills more"
                    extra["requested_food"] = food
            if key in lowered_requests:
                extra["requested_items"], swapped_calls[key] = lowered_requests.pop(key)
            asked = str(args.get("block_name")).strip().lower().removeprefix("minecraft:")
            anywhere = tool_name == "collect_block" and all(args.get(axis) is None for axis in "xyz")
            # Natural cobblestone is mostly spawner-room walls; stone is everywhere and drops the same item.
            if (
                anywhere
                and asked == "cobblestone"
                and str(dimension_fn()).lower().removeprefix("minecraft:") == "overworld"
            ):
                args["block_name"] = "stone"
                swapped_calls[key] = COBBLESTONE_SWAP_NOTE
                extra["requested_block"] = "cobblestone"
            elif anywhere and asked in ITEM_TO_BLOCK:
                block = ITEM_TO_BLOCK[asked]
                args["block_name"] = block
                swapped_calls[key] = f"this call mines {block}, because {asked} is not a block: {block} drops {asked}"
                extra["requested_block"] = asked
            run_logger.log(
                "tool_call",
                player=role.bot,
                role=role.role,
                tool=tool_name,
                args=dict(args) if isinstance(args, dict) else args,
                call_id=getattr(tool_context, "function_call_id", None),
                **extra,
            )
            return None

        async def _after_tool(tool: Any, args: Any, tool_context: Any, tool_response: Any) -> dict[str, Any] | None:
            tool_name = getattr(tool, "name", None) or str(tool)
            key = _call_key(tool_name, tool_context)
            if key not in executed_calls:
                return None
            executed_calls.discard(key)

            auto_waited = False
            # Sync action barrier: poll pending foreground actions in Python up to sync_poll_cap_s
            # so the LLM receives settled outcomes instead of burning turns on wait_for_action / ACTION_BUSY.
            if (
                wait_for_action is not None
                and sync_poll_cap_s > 0
                and tool_name not in NON_FOREGROUND_TOOLS
                and _is_pending_response(tool_response)
            ):
                payload = _unwrap_tool_payload(tool_response)
                act_id = (payload.get("actionId") if isinstance(payload, dict) else None) or wrapper.pending_action_id
                if act_id:
                    wrapper.pending_action_id = str(act_id)
                    deadline = time.monotonic() + sync_poll_cap_s
                    while (
                        _is_pending_response(tool_response)
                        and time.monotonic() < deadline
                        and (stop_event is None or not stop_event.is_set())
                    ):
                        rem_ms = max(1_000, min(30_000, int((deadline - time.monotonic()) * 1000)))
                        try:
                            tool_response = await _maybe_await(
                                wait_for_action(
                                    action_id=str(act_id),
                                    timeout_ms=rem_ms,
                                    response_format="json",
                                    rationale=ORCHESTRATOR_RATIONALE,
                                )
                            )
                            auto_waited = True
                        except Exception as exc:  # noqa: BLE001
                            run_logger.log(
                                "recovery",
                                player=role.bot,
                                reason="sync_wait_failed",
                                error=str(exc),
                            )
                            break

            override = wrapper.after_tool_callback(tool, args, tool_context, tool_response)

            # Immediately drain the cancelled action's result so the next tool call in the same turn
            # never fails with RESULT_NOT_RETRIEVED.
            if (
                wait_for_action is not None
                and tool_name == "cancel_foreground_action"
                and wrapper.pending_action_id
            ):
                cancel_id = wrapper.pending_action_id
                try:
                    drained = await _maybe_await(
                        wait_for_action(
                            action_id=cancel_id,
                            timeout_ms=5_000,
                            response_format="json",
                            rationale=ORCHESTRATOR_RATIONALE,
                        )
                    )
                    if not _is_pending_response(drained):
                        wrapper.pending_action_id = None
                    run_logger.log(
                        "tool_result",
                        player=role.bot,
                        role=role.role,
                        tool="wait_for_action",
                        result=drained,
                        error=extract_tool_error(drained),
                        auto_drained=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    run_logger.log(
                        "recovery",
                        player=role.bot,
                        reason="cancel_drain_failed",
                        error=str(exc),
                    )

            # Log full raw MCP result (or RESULT_NOT_RETRIEVED rewrite) in run.jsonl while returning
            # the compact projected dict to the LLM.
            logged_result = override if _is_result_not_retrieved_override(override) else tool_response
            fields: dict[str, Any] = {
                "player": role.bot,
                "role": role.role,
                "tool": tool_name,
                "call_id": getattr(tool_context, "function_call_id", None),
                "result": logged_result,
                **({"auto_waited": True} if auto_waited else {}),
            }
            err = extract_tool_error(logged_result) or (extract_tool_error(override) if override is not None else None)
            if err is not None:
                fields["error"] = err
            note = swapped_calls.pop(key, None)
            lines = [note] if note else []
            bite_records: list[tuple[str, dict[str, Any]]] = []
            if tool_name == "eat_food" and eat_food is not None and err is None and not _is_pending_response(logged_result):
                bite_records, bite_note = await _eat_to_full(_eating(logged_result))
                if bite_note:
                    lines.append(bite_note)
            if err == "EAT_FOOD_MISSING":
                lines.append(out_of_food_hint(role.role, status_fn(), rules))
            if err == "SMELT_FUEL_MISSING":
                lines.append(OUT_OF_FUEL_HINT)
            if err == "STANCE_AIRBORNE":
                lines.append(STANCE_AIRBORNE_HINT)
            if (
                tool_name == "drop_item"
                and err in ("DROP_INCOMPLETE", "DROP_WORN")
                and (err == "DROP_WORN" or "DROP_WORN" in str(tool_response))
            ):
                lines.append(DROP_WORN_HINT)
            if _is_pending_response(logged_result) and wrapper.pending_action_id:
                lines.append(
                    f"Action {wrapper.pending_action_id} is still running; "
                    f"call wait_for_action(action_id={wrapper.pending_action_id!r}) or cancel_foreground_action "
                    "before starting another foreground action."
                )
            if hints is not None and rules is not None and tool_name not in NOTE_TOOLS:
                explained: list[str] = []
                if extract_tool_error_code(tool_response) in CRAFT_ERROR_CODES:
                    crafts = _requested_crafts(tool_response, args)
                    texts = _collect_error_texts(tool_response, _iter_response_dicts(tool_response))
                    needs_table = any("No crafting table is in reach" in t for t in texts)
                    why = rules.craft_error(crafts, carried_fn(), needs_table)
                    if why is not None:
                        override = {"state": "settled", "code": "CRAFT_MATERIALS_MISSING", "error": why}
                        fields["craft_explained"] = why
                        explained = [name for name, _ in crafts]
                lines += hints.for_call(args, skip=explained)
            if lines:
                fields["rules_shown"] = lines
                shown = override if override is not None else tool_response
                override = {"rules": "; ".join(lines), **(shown if isinstance(shown, dict) else {"result": shown})}
            if auto_waited and override is None and isinstance(tool_response, dict):
                override = tool_response
            run_logger.log("tool_result", **fields)
            for record_type, record in bite_records:
                run_logger.log(record_type, **record)
            guards.record_result(tool_name, err, pending=_is_pending_response(logged_result))
            return override

        async def _eat_to_full(eating: dict[str, Any] | None) -> tuple[list[tuple[str, dict[str, Any]]], str | None]:
            """Eat the same food again in code until food is FULL_FOOD, it runs out, a bite fails or MAX_CODE_BITES."""
            assert eat_food is not None
            records: list[tuple[str, dict[str, Any]]] = []
            bites = eaten = 0
            while _wants_another_bite(eating) and bites < MAX_CODE_BITES:
                assert eating is not None
                food = str(eating.get("food"))
                base = {"player": role.bot, "role": role.role, "tool": "eat_food", "by_code": True}
                records.append(("tool_call", {**base, "args": {"food_name": food, "rationale": CODE_BITE_RATIONALE}}))
                bites += 1
                try:
                    result = await _maybe_await(eat_food(food, rationale=CODE_BITE_RATIONALE))
                    payload = _unwrap_tool_payload(result)
                    act_id = payload.get("actionId") if isinstance(payload, dict) else None
                    if _is_pending_response(result) and wait_for_action is not None and act_id:
                        result = await _maybe_await(
                            wait_for_action(action_id=str(act_id), timeout_ms=15_000, response_format="json",
                                            rationale=ORCHESTRATOR_RATIONALE)
                        )
                except Exception as exc:  # noqa: BLE001 - a failed bite only ends the meal
                    records.append(("tool_result", {**base, "result": {"ok": False, "error": str(exc)}, "error": str(exc)}))
                    break
                bite_err = extract_tool_error(result)
                records.append(("tool_result", {**base, "result": result, **({"error": bite_err} if bite_err else {})}))
                if bite_err is not None or _is_pending_response(result):
                    break
                eating = _eating(result)
                eaten += 1
            hunger = eating.get("hungerAfter") if eating is not None else None
            if not eaten or not isinstance(hunger, int | float):
                return records, None
            return records, f"code ate {eaten} more {eating.get('food') if eating else ''}: food is now {hunger:g}"

        def _log_tool_error(tool: Any, args: Any, tool_context: Any, error: Exception) -> dict[str, Any] | None:
            tool_name = getattr(tool, "name", None) or str(tool)
            key = _call_key(tool_name, tool_context)
            if key in executed_calls:
                executed_calls.discard(key)
                run_logger.log(
                    "tool_result",
                    player=role.bot,
                    role=role.role,
                    tool=tool_name,
                    call_id=getattr(tool_context, "function_call_id", None),
                    result={"ok": False, "error": str(error)},
                    error=str(error),
                )
                guards.record_result(tool_name, str(error))
                return {"error": str(error)}
            return None

        before_callbacks.append(_log_tool_call)
        after_callback = _after_tool
        on_error_callback = [_log_tool_error, guards.on_tool_error_callback]

    return LlmAgent(
        name=role.bot,
        model=model,
        instruction=role.instructions,
        tools=tools,
        before_model_callback=before_model_callback,
        before_tool_callback=before_callbacks,
        after_model_callback=guards.after_model_callback,
        after_tool_callback=after_callback,
        on_tool_error_callback=on_error_callback,
    )


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def build_turn_prompt(turn: int, status: Any, chat_lines: list[str]) -> str:
    """Build a compact per-turn user prompt from current status and filtered chat/whispers."""
    status_str = json.dumps(status, ensure_ascii=False, default=str) if isinstance(status, dict) else str(status)
    lines = [f"Turn {turn}.", f"Status: {status_str}"]
    if chat_lines:
        lines.append("Recent team chat & admin whispers:")
        lines.extend(chat_lines)
    else:
        lines.append("Recent team chat & admin whispers: (none)")
    lines.append("Choose your next step and state your intent in the tool's rationale.")
    return "\n".join(lines)


_TAKEOVER_OWNERS = frozenset({"hostile_reflex", "hunger_reflex", "recover_footing"})
# Low-value blocks/items that accumulate underground and trigger INVENTORY_FULL loops.
_ALWAYS_JUNK = frozenset({
    "cobbled_deepslate", "deepslate", "tuff", "andesite", "diorite", "granite",
    "calcite", "smooth_basalt", "basalt", "blackstone", "dirt", "coarse_dirt",
    "podzol", "rotten_flesh", "spider_eye", "redstone", "lapis_lazuli",
    "raw_copper", "copper_ore", "deepslate_copper_ore", "poisonous_potato",
    "wheat_seeds", "poppy", "dandelion", "kelp", "seagrass", "snowball",
    "feather", "egg", "saddle",
})
_CAP_ONE_STACK = frozenset({"cobblestone", "netherrack", "sand", "sandstone"})


def _select_junk_to_drop(raw_status: Any, *, free_slot_threshold: int = 2) -> list[dict[str, Any]]:
    """When inventory has <= `free_slot_threshold` free slots, return whole-stack junk drops."""
    sit = _unwrap_status_dict(raw_status)
    if not isinstance(sit, dict):
        return []
    inv = sit.get("inventory")
    if not isinstance(inv, dict):
        return []
    free_slots = inv.get("freeSlots")
    if not isinstance(free_slots, int) or free_slots > free_slot_threshold:
        return []
    stacks = inv.get("stacks")
    if not isinstance(stacks, list):
        return []
    totals: dict[str, int] = {}
    for stack in stacks:
        if not isinstance(stack, dict):
            continue
        raw_name = stack.get("name")
        cnt = stack.get("count")
        if isinstance(raw_name, str) and isinstance(cnt, int) and cnt > 0:
            name = raw_name.strip().lower().removeprefix("minecraft:")
            totals[name] = totals.get(name, 0) + cnt
    drops: list[tuple[int, str]] = []
    for name, total in totals.items():
        if name in _ALWAYS_JUNK and total > 0:
            drops.append((total, name))
        elif name in _CAP_ONE_STACK and total > 64:
            drops.append((total - 64, name))
    drops.sort(reverse=True)
    return [{"item_name": name, "count": cnt} for cnt, name in drops[:4]]


def _extract_awaiting_result(raw_status: Any) -> tuple[str, str] | None:
    """Return (action_id, action_name) when mine-ai-mcp holds an unretrieved foreground result."""
    if not isinstance(raw_status, dict):
        return None
    sc = raw_status.get("structuredContent")
    fg = sc.get("foreground") if isinstance(sc, dict) else raw_status.get("foreground")
    if not isinstance(fg, dict):
        return None
    awaiting = fg.get("awaitingResult")
    if not isinstance(awaiting, dict):
        return None
    action_id = awaiting.get("actionId")
    if not action_id:
        return None
    return str(action_id), str(awaiting.get("action") or "previous_action")


def _extract_takeover_owner(raw_status: Any) -> str | None:
    """Return the reflex owner name when mine-ai-mcp's survival reflex holds body ownership."""
    sit = _unwrap_status_dict(raw_status)
    if not isinstance(sit, dict):
        return None
    activity = sit.get("activity")
    if isinstance(activity, dict) and activity.get("owner") == "takeover":
        active = activity.get("activeAction")
        if isinstance(active, dict) and active.get("action"):
            return str(active["action"])
        return "takeover"
    survival = sit.get("survival")
    if isinstance(survival, dict):
        owner = survival.get("owner")
        if isinstance(owner, dict):
            current = owner.get("current")
            if isinstance(current, str) and current in _TAKEOVER_OWNERS:
                return current
    return None


class PlayerLoop:
    """Per-player turn loop: observe events/status -> filter -> update cache -> run ADK turn."""

    def __init__(
        self,
        role: Role,
        agent: LlmAgent,
        read_recent_events: Callable[..., Any],
        view_status: Callable[..., Any],
        status_cache: dict[str, dict[str, Any]] | None = None,
        stop_event: asyncio.Event | None = None,
        logger: RunLogger | None = None,
        admin_sender: str = "Rcon",
        max_llm_calls: int = TURN_RUN_CONFIG.max_llm_calls,
        app_name: str = "mcteam",
        turn_delay_s: float = 0.0,
        gate: asyncio.Event | None = None,
        on_session_error: Callable[[BaseException], Any] | None = None,
        death_tracker: DeathTracker | None = None,
        on_status: Callable[[str, Any], None] | None = None,
        *,
        wait_for_action: Callable[..., Any] | None = None,
        drop_item: Callable[..., Any] | None = None,
        takeover_poll_s: float = 2.0,
        takeover_wait_cap_s: float = 30.0,
        notes_fn: Callable[[], Any] | None = None,
        bind_bounded_prompt: bool = False,
        max_turns: int = 8,
        max_result_chars: int = 160,
        max_current_result_chars: int = 2400,
        find_blocks: Callable[..., Any] | None = None,
    ) -> None:
        self.role = role
        self.find_blocks = find_blocks
        self.water_line: str | None = None
        self.agent = agent
        self.read_recent_events = read_recent_events
        self.view_status = view_status
        self.status_cache = status_cache if status_cache is not None else {}
        self.stop_event = stop_event if stop_event is not None else asyncio.Event()
        self.logger = logger
        self.admin_sender = admin_sender
        self.max_llm_calls = max_llm_calls
        self.app_name = app_name
        self.turn_delay_s = turn_delay_s
        self.gate = gate
        self.on_session_error = on_session_error
        self.death_tracker = death_tracker if death_tracker is not None else DeathTracker()
        self.on_status = on_status
        self.latest_chat: list[str] = []
        self.latest_status: Any = None
        self._last_raw_status: Any = None
        self.latest_status_snapshot: dict[str, Any] = extract_status_snapshot(None)
        self.wait_for_action = wait_for_action
        self.drop_item = drop_item
        self.takeover_poll_s = takeover_poll_s
        self.takeover_wait_cap_s = takeover_wait_cap_s
        if (notes_fn is not None or bind_bounded_prompt) and self.agent.before_model_callback is None:
            self.agent.before_model_callback = self.make_prompt_callback(
                notes_fn=notes_fn,
                max_turns=max_turns,
                max_result_chars=max_result_chars,
                max_current_result_chars=max_current_result_chars,
            )
        self.runner = InMemoryRunner(agent=agent, app_name=app_name)
        self._session_id: str | None = None
        self._status_is_fresh = False

    def current_status(self) -> Any:
        """Return the latest observed raw status payload for this bot."""
        entry = self.status_cache.get(self.role.bot)
        if isinstance(entry, dict) and "status" in entry:
            return entry["status"]
        return self.latest_status

    def make_prompt_callback(
        self,
        notes_fn: Callable[[], Any] | None = None,
        *,
        max_turns: int = 8,
        max_result_chars: int = 160,
        max_current_result_chars: int = 2400,
    ) -> Callable[[CallbackContext, LlmRequest], Awaitable[LlmResponse | None]]:
        """Build a bounded before_model_callback that refreshes this loop's status before every model call."""
        build_prompt = make_bounded_prompt_callback(
            role=self.role,
            status_fn=self.current_status,
            notes_fn=notes_fn if notes_fn is not None else list,
            chat_fn=lambda: self.latest_chat,
            hint_fn=lambda: self.water_line,
            death_tracker=self.death_tracker,
            max_turns=max_turns,
            max_result_chars=max_result_chars,
            max_current_result_chars=max_current_result_chars,
        )

        async def _before_model(callback_context: CallbackContext, llm_request: LlmRequest) -> LlmResponse | None:
            if not self._status_is_fresh:
                await self._refresh_status()
            self._status_is_fresh = False  # run_turn's own fetch covers only the first call
            return build_prompt(callback_context, llm_request)

        return _before_model

    async def _refresh_status(self) -> Any:
        """Fetch this bot's status and update the loop, the shared cache and the ladder feed."""
        raw_status = await _maybe_await(self.view_status(response_format="json", rationale=ORCHESTRATOR_RATIONALE))
        self._last_raw_status = raw_status
        status = _unwrap_tool_payload(raw_status)
        self.latest_status = status
        self.latest_status_snapshot = extract_status_snapshot(status)
        self.status_cache[self.role.bot] = {"status": status, "updated_at": time.monotonic()}
        if self.on_status is not None:
            self.on_status(self.role.bot, status)
        return status

    async def _ensure_session(self) -> str:
        if self._session_id is None:
            session = await self.runner.session_service.create_session(
                app_name=self.app_name,
                user_id=self.role.bot,
            )
            self._session_id = session.id
        return self._session_id

    async def run_turn(self, turn: int) -> bool:
        """Execute one observe -> filter -> prompt -> bounded model turn."""
        try:
            raw_events = await _maybe_await(
                self.read_recent_events(response_format="json", rationale=ORCHESTRATOR_RATIONALE)
            )
            events_payload = _unwrap_tool_payload(raw_events)
            if isinstance(events_payload, dict):
                events = events_payload.get("events", [])
            elif isinstance(events_payload, list):
                events = events_payload
            else:
                events = []
            chat_lines = filter_events(
                events,
                bot_name=self.role.bot,
                admin_sender=self.admin_sender,
                logger=self.logger,
            )
            self.latest_chat = chat_lines
            for ev in events:
                if isinstance(ev, dict):
                    self.death_tracker.record_from_event(ev)

            status = await self._refresh_status()

            takeover_owner = _extract_takeover_owner(self._last_raw_status)
            if takeover_owner is not None:
                deadline = time.monotonic() + self.takeover_wait_cap_s
                while takeover_owner is not None and not self.stop_event.is_set() and time.monotonic() < deadline:
                    wait_s = min(self.takeover_poll_s, max(0.0, deadline - time.monotonic()))
                    if wait_s <= 0:
                        break
                    try:
                        await asyncio.wait_for(self.stop_event.wait(), timeout=wait_s)
                    except TimeoutError:
                        pass
                    if self.stop_event.is_set():
                        return False
                    status = await self._refresh_status()
                    takeover_owner = _extract_takeover_owner(self._last_raw_status)
                if takeover_owner is not None:
                    if self.logger is not None:
                        self.logger.log(
                            "recovery",
                            player=self.role.bot,
                            reason="takeover_stall",
                            owner=takeover_owner,
                        )
                    return False

            drained_prefix = ""
            if self.wait_for_action is not None:
                awaiting = _extract_awaiting_result(self._last_raw_status)
                if awaiting is not None:
                    action_id, action_name = awaiting
                    drained = await _maybe_await(
                        self.wait_for_action(
                            action_id=action_id,
                            timeout_ms=5_000,
                            response_format="json",
                            rationale=ORCHESTRATOR_RATIONALE,
                        )
                    )
                    projected = project_tool_response(drained)
                    summary_dict = projected if isinstance(projected, dict) else (drained if isinstance(drained, dict) else {})
                    err = extract_tool_error(drained)
                    summary = err or summary_dict.get("status") or summary_dict.get("state") or "settled"
                    drained_prefix = f"Previous {action_name} finished ({summary}). "
                    if self.logger is not None:
                        self.logger.log(
                            "tool_result",
                            player=self.role.bot,
                            role=self.role.role,
                            tool="wait_for_action",
                            result=drained,
                            error=err,
                            auto_drained=True,
                        )
                    status = await self._refresh_status()

            if self.drop_item is not None and _extract_awaiting_result(self._last_raw_status) is None:
                junk = _select_junk_to_drop(self._last_raw_status)
                if junk:
                    try:
                        drop_res = await _maybe_await(self.drop_item(junk, rationale=ORCHESTRATOR_RATIONALE))
                        if self.wait_for_action is not None and _is_pending_response(drop_res):
                            dp = _unwrap_tool_payload(drop_res)
                            drop_id = dp.get("actionId") if isinstance(dp, dict) else None
                            if drop_id:
                                drop_res = await _maybe_await(
                                    self.wait_for_action(
                                        action_id=str(drop_id),
                                        timeout_ms=10_000,
                                        response_format="json",
                                        rationale=ORCHESTRATOR_RATIONALE,
                                    )
                                )
                        drop_err = extract_tool_error(drop_res)
                        if self.logger is not None:
                            if drop_err is not None:
                                self.logger.log(
                                    "recovery",
                                    player=self.role.bot,
                                    reason="inventory_cleanup_failed",
                                    error=drop_err,
                                )
                            else:
                                self.logger.log(
                                    "recovery",
                                    player=self.role.bot,
                                    reason="inventory_full_cleanup",
                                    dropped=junk,
                                )
                        status = await self._refresh_status()
                    except Exception as exc:  # noqa: BLE001
                        if self.logger is not None:
                            self.logger.log(
                                "recovery",
                                player=self.role.bot,
                                reason="inventory_cleanup_failed",
                                error=str(exc),
                            )

            self._status_is_fresh = True
            self.water_line = await water_hint(self._last_raw_status, self.find_blocks)

            if self.agent.before_model_callback is not None:
                prompt = f"{drained_prefix}Turn {turn}. Choose your next step and state your intent in the tool's rationale."
            else:
                prompt = f"{drained_prefix}{build_turn_prompt(turn, status, chat_lines)}"
                if self.water_line:
                    prompt += f"\n{self.water_line}"
            session_id = await self._ensure_session()
            msg = types.Content(role="user", parts=[types.Part(text=prompt)])
            return await run_bounded_turn(
                self.runner,
                user_id=self.role.bot,
                session_id=session_id,
                new_message=msg,
                run_config=RunConfig(max_llm_calls=self.max_llm_calls),
                logger=self.logger,
                agent=self.role.bot,
            )
        except Exception as exc:
            if self.on_session_error is not None and await _maybe_await(self.on_session_error(exc)):
                return False
            raise

    async def run(self, max_turns: int | None = None) -> int:
        """Run turns until stop_event is set or max_turns is reached; return completed turns."""
        turns = 0
        while not self.stop_event.is_set() and (max_turns is None or turns < max_turns):
            if self.gate is not None and not self.gate.is_set():
                gate_task = asyncio.create_task(self.gate.wait())
                stop_task = asyncio.create_task(self.stop_event.wait())
                _, pending = await asyncio.wait(
                    {gate_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if self.stop_event.is_set():
                    break
            turns += 1
            await self.run_turn(turns)
            if self.turn_delay_s > 0 and not self.stop_event.is_set():
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=self.turn_delay_s)
                except TimeoutError:
                    pass
        return turns
