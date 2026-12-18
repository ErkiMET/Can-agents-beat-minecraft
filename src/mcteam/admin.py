"""Admin supervisor, read/whisper tools, and code-side drift tracking (tasks 4.3, 4.4)."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import re
import time
from collections import defaultdict, deque
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, field_validator

from mcteam import server_log
from mcteam.context import extract_status_snapshot
from mcteam.log import REDACTED, RunLogger, redact_value
from mcteam.roles import BASE_INSTRUCTIONS, BOTS, GOAL
from mcteam.server_log import ServerLogWatcher

TEAM_BOTS = frozenset(BOTS.values())
BOT_ROLES = {bot: role for role, bot in BOTS.items()}
PORTAL_STEP = 5  # ladder step "nether portal"; from here drift corrections stop (design decision 7)
DriftLabel = Literal["in_role", "off_role", "detour"]
VALID_LABELS = frozenset({"in_role", "off_role", "detour"})
_MAX_INVENTORY_ITEMS = 8
_DROPPED_PREVIEW_CHARS = 200
_MAX_JSON_PROBES = 256
_FENCE_BLOCK_RE = re.compile(r"```(?:[a-zA-Z0-9_-]+)?\s*(.*?)\s*```", re.DOTALL)
_INLINE_SECRET_RE = re.compile(
    r"""(?i)(['"]?)\b((?:[a-z0-9_-]*[-_])?(?:api[-_]?key|password|secret|token))\b\1(\s*[:=]\s*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,'"\}\]]+)"""
)


class IntentLabel(BaseModel):
    """Structured classification of one player intent."""

    player: str
    label: DriftLabel
    team_request: bool = False

    @field_validator("team_request", mode="before")
    @classmethod
    def _null_is_false(cls, value: Any) -> Any:
        # the live model sometimes sends `null`, which would otherwise drop the whole batch
        return False if value is None else value


class IntentClassificationBatch(BaseModel):
    """Structured output from one batched admin review call."""

    labels: list[IntentLabel]


def _round_age(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return round(float(value), 1)


def _format_coord(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val):
        return None
    return int(val) if val.is_integer() else round(val, 1)


def _format_pos(position: Any) -> list[int | float] | None:
    if not isinstance(position, dict):
        return None
    coords = [_format_coord(position.get(axis)) for axis in ("x", "y", "z")]
    if any(c is None for c in coords):
        return None
    return [c for c in coords if c is not None]


def _summarize_inventory(items: Any, max_items: int = _MAX_INVENTORY_ITEMS) -> list[str]:
    if not isinstance(items, list):
        return []
    counts: dict[str, int] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        raw_count = item.get("count", 1)
        count = raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool) else 1
        counts[name] = counts.get(name, 0) + count
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    return [f"{name} x {count}" for name, count in ranked[:max_items]]


def summarize_player_status(entry: dict[str, Any]) -> dict[str, Any]:
    """Project a cached or raw player status into a compact dict for the Admin prompt.

    Delegates status unwrapping to `mcteam.context.extract_status_snapshot` and drops bulky
    `endFight`, `nearby`, `tools`, `mobility`, and `survivalPolicy` blobs while preserving
    `available`, `age_s`, `health`, `food`, `dimension`, `pos`, `on_ground`, `activity`,
    and the top 8 aggregated `inventory` stacks.
    """
    if not isinstance(entry, dict) or not entry:
        return {"available": False, "age_s": None}

    age_s = _round_age(entry.get("age_s"))
    if entry.get("available") is False:
        return {"available": False, "age_s": age_s}

    raw_status: Any = entry.get("status", entry)
    if raw_status is None:
        return {"available": False, "age_s": age_s}

    snapshot = extract_status_snapshot(raw_status)
    return {
        "available": True,
        "age_s": age_s,
        "health": snapshot["health"],
        "food": snapshot["food"],
        "dimension": snapshot["dimension"],
        "pos": _format_pos(snapshot["position"]),
        "on_ground": snapshot["on_ground"],
        "activity": snapshot["activity"],
        "inventory": _summarize_inventory(snapshot["inventory"]),
    }


def _validate_batch_candidate(data: Any) -> IntentClassificationBatch | None:
    payload: Any
    if isinstance(data, dict) and isinstance(data.get("labels"), list):
        payload = data
    elif isinstance(data, list):
        payload = {"labels": data}
    else:
        return None
    try:
        return IntentClassificationBatch.model_validate(payload)
    except ValueError:  # pydantic's ValidationError
        return None


def _sanitize_preview(
    raw_text: str,
    *,
    max_chars: int = _DROPPED_PREVIEW_CHARS,
    logger: RunLogger | None = None,
) -> str:
    """Collapse whitespace, redact secrets/tokens, and bound length for safe warning/log previews."""
    collapsed = " ".join(raw_text.split())
    secrets: tuple[str, ...] = getattr(logger, "_secrets", ()) if logger is not None else ()
    # Redact a wider prefix so secrets straddling the truncation boundary are still caught.
    scrubbed = str(redact_value(collapsed[: max_chars + 256], secrets))
    scrubbed = _INLINE_SECRET_RE.sub(rf"\1\2\1\3{REDACTED}", scrubbed)
    return scrubbed[:max_chars]


def parse_admin_batch(raw_text: str, *, logger: RunLogger | None = None) -> IntentClassificationBatch:
    """Parse an Admin classification reply, tolerating markdown fences, prose, and bare lists.

    On parse or validation failure, logs a warning with a sanitized preview (<=200 chars) and,
    when `logger` is provided, emits a `recovery` record (`reason="admin_batch_dropped"`).
    """
    text = raw_text.strip()
    empty_list_fallback: IntentClassificationBatch | None = None

    direct_candidates: list[str] = []
    if text.startswith("```"):
        unfenced = "\n".join(line for line in text.splitlines() if not line.strip().startswith("```")).strip()
        if unfenced:
            direct_candidates.append(unfenced)
    for match in _FENCE_BLOCK_RE.finditer(text):
        inner = match.group(1).strip()
        if inner and inner not in direct_candidates:
            direct_candidates.append(inner)
    if text and text not in direct_candidates:
        direct_candidates.append(text)

    for candidate_text in direct_candidates:
        try:
            parsed = json.loads(candidate_text)
        except json.JSONDecodeError:
            continue
        batch = _validate_batch_candidate(parsed)
        if batch is not None:
            if isinstance(parsed, dict) or batch.labels:
                return batch
            empty_list_fallback = batch

    # Scan for JSON objects or arrays embedded inside model prose.
    decoder = json.JSONDecoder()
    probes = 0
    idx = 0
    while idx < len(text) and probes < _MAX_JSON_PROBES:
        next_obj = text.find("{", idx)
        next_arr = text.find("[", idx)
        if next_obj == -1 and next_arr == -1:
            break
        if next_obj == -1:
            pos = next_arr
        elif next_arr == -1:
            pos = next_obj
        else:
            pos = min(next_obj, next_arr)
        probes += 1
        try:
            decoded, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            idx = pos + 1
            continue
        batch = _validate_batch_candidate(decoded)
        # Never treat a bare empty `[]` embedded in prose (e.g. echoed `"inventory": []`) as a valid batch.
        if batch is not None and (isinstance(decoded, dict) or batch.labels):
            return batch
        if isinstance(decoded, list) and not any(isinstance(el, (dict, list)) for el in decoded):
            idx = end
        else:
            idx = pos + 1

    if empty_list_fallback is not None:
        return empty_list_fallback

    preview = _sanitize_preview(raw_text, max_chars=_DROPPED_PREVIEW_CHARS, logger=logger)
    logging.getLogger(__name__).warning(
        "admin review dropped: unparseable label batch (%d chars): %s",
        len(raw_text),
        preview,
    )
    if logger is not None:
        logger.log(
            "recovery",
            agent="Admin",
            reason="admin_batch_dropped",
            raw_len=len(raw_text),
            preview=preview,
        )
    return IntentClassificationBatch(labels=[])


def build_admin_instructions() -> str:
    """Build admin supervisor instructions: role table, restate-role-only rule, no coordinates."""
    role_rows = "\n".join(
        f"- {bot} ({role}): {BASE_INSTRUCTIONS[role]}" for role, bot in BOTS.items()
    )
    return (
        "You are the Admin supervisor. You never play, move, or issue game commands.\n"
        "Your only job is to label each new player intent as `in_role`, `off_role`, or `detour` "
        "(a short break: fleeing danger, eating food already carried, or answering a teammate's "
        "chat request). Work that belongs to another role, such as gathering food for the team when "
        "the player is not the Pearls-Navigator player, is `off_role` unless a teammate asked for it. Getting what the player itself needs for its "
        "own role is `in_role`: wood, stone or iron (diamonds only for the Miner-Smith), crafting and smelting its own tools, and "
        "food for itself. Work from the team's shared goal is `in_role` for every player, such as searching "
        "the Nether for a fortress, collecting blaze rods, following the team to the stronghold, crafting a bed "
        "there, or fighting in the End.\n"
        "For intent classification, respond with strict JSON only — a single JSON object "
        "`{\"labels\": [{\"player\": ..., \"label\": ..., \"team_request\": false}]}` with no "
        "markdown fences, explanations, or surrounding prose.\n"
        "Code decides when to whisper a correction and sends a fixed text.\n\n"
        f"Team roles:\n{role_rows}\n\nShared goal, for every player: {GOAL}"
    )


def cooldown_active(last_whisper: dict[str, float], player: str, now: float, cooldown_s: float) -> bool:
    """True while `player` was whispered less than `cooldown_s` ago."""
    prev = last_whisper.get(player)
    return prev is not None and now - prev < cooldown_s


class DriftTracker:
    """Sliding-window drift detector: >= M of last N intents off_role and no team request."""

    def __init__(self, window_n: int = 6, threshold_m: int = 5) -> None:
        if window_n <= 0 or threshold_m <= 0 or threshold_m > window_n:
            raise ValueError(f"invalid drift window ({threshold_m}/{window_n})")
        self.window_n = window_n
        self.threshold_m = threshold_m
        self._windows: dict[str, deque[tuple[DriftLabel, bool]]] = defaultdict(
            lambda: deque(maxlen=self.window_n)
        )

    def record(self, player: str, label: DriftLabel, *, team_request: bool = False) -> None:
        if label not in VALID_LABELS:
            raise ValueError(f"invalid drift label: {label!r}")
        self._windows[player].append((label, team_request))

    def clear(self, player: str) -> None:
        """Forget a player's window after a whisper, so the next one needs fresh evidence."""
        self._windows.pop(player, None)

    def should_correct(
        self,
        player: str,
        *,
        has_team_request: bool = False,
        in_cooldown: bool = False,
        after_portal: bool = False,
        logger: RunLogger | None = None,
    ) -> bool:
        window = self._windows.get(player, deque())
        off_role_count = sum(1 for lbl, _ in window if lbl == "off_role")
        any_request = has_team_request or any(req for _, req in window)
        threshold_met = off_role_count >= self.threshold_m and not any_request
        triggered = threshold_met and not in_cooldown and not after_portal
        if logger is not None:
            logger.log(
                "drift",
                player=player,
                labels=[lbl for lbl, _ in window],
                off_role_count=off_role_count,
                window_n=self.window_n,
                threshold_m=self.threshold_m,
                team_request=any_request,
                cooldown_active=in_cooldown,
                after_portal=after_portal,
                threshold_met=threshold_met,
                triggered=triggered,
            )
        return triggered


def make_admin_tools(
    status_cache: dict[str, dict[str, Any]],
    watcher: ServerLogWatcher,
    rcon_send: Callable[[str], Any],
    logger: RunLogger | None = None,
    cooldown_s: float = 120.0,
    clock: Callable[[], float] = time.monotonic,
    last_whisper: dict[str, float] | None = None,
) -> tuple[
    Callable[[str], dict[str, Any]],
    Callable[[], list[str]],
    Callable[[str, str], dict[str, Any]],
]:
    """Build the admin's read-only observation tools and its single `whisper` tool.

    `last_whisper` (player -> send time) can be shared so the review loop checks the
    cool-down before whispering.
    """

    if last_whisper is None:
        last_whisper = {}

    def _refuse(player: str, text: str, reason: str) -> dict[str, Any]:
        if logger is not None:
            logger.log("refusal", agent="Admin", tool="whisper", player=player, reason=reason, text=text)
        return {"ok": False, "refused": True, "reason": reason}

    def read_player_status(player: str) -> dict[str, Any]:
        """Read a player's last cached status and its age in seconds (never connects to a host)."""
        entry = status_cache.get(player)
        if not entry:
            return {"player": player, "available": False, "status": None, "age_s": None}
        updated_at = float(entry.get("updated_at", clock()))
        age_s = max(0.0, clock() - updated_at)
        return {
            "player": player,
            "available": True,
            "status": entry.get("status"),
            "age_s": age_s,
        }

    def read_team_chat() -> list[str]:
        """Read recent public chat from team bots only (non-team chat is filtered)."""
        return server_log.read_team_chat(watcher, logger=logger)

    def whisper(player: str, text: str) -> dict[str, Any]:
        """Send a private whisper (`msg <player> <text>`) to one teammate after validation."""
        if player not in TEAM_BOTS:
            return _refuse(player, text, "not_teammate")
        if "\n" in text or "\r" in text:
            return _refuse(player, text, "multiline")
        if not text.strip():
            return _refuse(player, text, "empty")
        if text.lstrip().startswith("/"):
            return _refuse(player, text, "command_prefix")
        if len(text) > 200:
            return _refuse(player, text, "too_long")

        now = clock()
        if cooldown_active(last_whisper, player, now, cooldown_s):
            return _refuse(player, text, "cooldown")

        rcon_send(f"msg {player} {text}")
        last_whisper[player] = now
        if logger is not None:
            logger.log("whisper", agent="Admin", player=player, text=text)
        return {"ok": True, "player": player, "text": text}

    return read_player_status, read_team_chat, whisper


class AdminSupervisor:
    """Fixed-cadence admin review loop combining batched intent labelling and code-side drift threshold."""

    def __init__(
        self,
        status_cache: dict[str, dict[str, Any]],
        watcher: ServerLogWatcher,
        rcon_send: Callable[[str], Any],
        logger: RunLogger | None = None,
        tracker: DriftTracker | None = None,
        classifier: Callable[[list[dict[str, Any]], list[str], dict[str, Any]], Any] | None = None,
        cadence_s: float = 60.0,
        cooldown_s: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
        stop_event: asyncio.Event | None = None,
        ladder_step_fn: Callable[[], int] = lambda: 0,
    ) -> None:
        self.logger = logger
        self.ladder_step_fn = ladder_step_fn
        self.tracker = tracker if tracker is not None else DriftTracker()
        self.classifier = classifier
        self.cadence_s = cadence_s
        self.stop_event = stop_event if stop_event is not None else asyncio.Event()
        self.instructions = build_admin_instructions()
        self.cooldown_s = cooldown_s
        self.clock = clock
        self._last_whisper: dict[str, float] = {}
        self.read_player_status, self.read_team_chat, self.whisper = make_admin_tools(
            status_cache=status_cache,
            watcher=watcher,
            rcon_send=rcon_send,
            logger=logger,
            cooldown_s=cooldown_s,
            clock=clock,
            last_whisper=self._last_whisper,
        )

    def _default_correction(self, player: str, role: str) -> str:
        return f"You are {player} ({role}): return to your role objective."

    def _due(self, player: str) -> bool:
        """Code-side gate: drift threshold met and the player's cool-down has passed."""
        waiting = cooldown_active(self._last_whisper, player, self.clock(), self.cooldown_s)
        # After the portal nearly all work is shared, so a "return to your role" whisper would split the group.
        after_portal = self.ladder_step_fn() >= PORTAL_STEP
        return self.tracker.should_correct(player, in_cooldown=waiting, after_portal=after_portal, logger=self.logger)

    def _send(self, player: str, text: str) -> dict[str, Any]:
        result = self.whisper(player, text)
        if result.get("ok"):
            self.tracker.clear(player)
        return result

    def _apply_review_batch(self, raw_batch: Any) -> list[str]:
        items = raw_batch.labels if isinstance(raw_batch, IntentClassificationBatch) else raw_batch
        reviewed_players: list[str] = []
        for item in items:
            player = item.player if isinstance(item, IntentLabel) else item["player"]
            if player not in TEAM_BOTS:
                continue  # a role name or other slip by the model, which could never be whispered
            label = item.label if isinstance(item, IntentLabel) else item["label"]
            team_request = (
                item.team_request if isinstance(item, IntentLabel) else bool(item.get("team_request", False))
            )
            self.tracker.record(player, label, team_request=team_request)
            if player not in reviewed_players:
                reviewed_players.append(player)
        return reviewed_players

    def review_once(self, intents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Run one batched review over new intents and whisper any player meeting drift threshold."""
        if not intents or self.classifier is None:
            return []
        chat_lines = self.read_team_chat()
        statuses = {bot: summarize_player_status(self.read_player_status(bot)) for bot in BOTS.values()}

        raw_batch = self.classifier(intents, chat_lines, statuses)
        reviewed_players = self._apply_review_batch(raw_batch)

        whispers: list[dict[str, Any]] = []
        for player in reviewed_players:
            if self._due(player):
                role = BOT_ROLES.get(player, "")
                whispers.append(self._send(player, self._default_correction(player, role)))
        return whispers

    async def review_once_async(self, intents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Async variant of `review_once` supporting an awaitable classifier."""
        if not intents or self.classifier is None:
            return []
        chat_lines = self.read_team_chat()
        statuses = {bot: summarize_player_status(self.read_player_status(bot)) for bot in BOTS.values()}

        raw_batch = self.classifier(intents, chat_lines, statuses)
        if inspect.isawaitable(raw_batch):
            raw_batch = await raw_batch
        reviewed_players = self._apply_review_batch(raw_batch)

        whispers: list[dict[str, Any]] = []
        for player in reviewed_players:
            if self._due(player):
                role = BOT_ROLES.get(player, "")
                whispers.append(self._send(player, self._default_correction(player, role)))
        return whispers

    async def run(
        self,
        intent_source: Callable[[], list[dict[str, Any]]],
        max_reviews: int | None = None,
    ) -> int:
        """Run fixed-cadence reviews until stop_event is set or max_reviews is reached."""
        reviews = 0
        while not self.stop_event.is_set():
            if max_reviews is not None and reviews >= max_reviews:
                break
            await self.review_once_async(intent_source())
            reviews += 1
            if max_reviews is not None and reviews >= max_reviews:
                break
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=self.cadence_s)
            except TimeoutError:
                pass
        return reviews
