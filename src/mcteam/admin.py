"""Admin supervisor, read/whisper tools, and code-side drift tracking (tasks 4.3, 4.4)."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections import defaultdict, deque
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, field_validator

from mcteam import server_log
from mcteam.log import RunLogger
from mcteam.roles import BASE_INSTRUCTIONS, BOTS
from mcteam.server_log import ServerLogWatcher

TEAM_BOTS = frozenset(BOTS.values())
BOT_ROLES = {bot: role for role, bot in BOTS.items()}
DriftLabel = Literal["in_role", "off_role", "detour"]
VALID_LABELS = frozenset({"in_role", "off_role", "detour"})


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


def build_admin_instructions() -> str:
    """Build admin supervisor instructions: role table, restate-role-only rule, no coordinates."""
    role_rows = "\n".join(
        f"- {bot} ({role}): {BASE_INSTRUCTIONS[role]}" for role, bot in BOTS.items()
    )
    return (
        "You are the Admin supervisor. You never play, move, or issue game commands.\n"
        "Your only job is to label each new player intent as `in_role`, `off_role`, or `detour` "
        "(a short break: fleeing danger, eating food already carried, or answering a teammate's "
        "chat request). Gathering or farming food, or any other work that belongs to another "
        "role, is `off_role` unless a teammate asked for it.\n"
        "When code triggers a drift correction, whisper only a short one-line reminder that "
        "restates the player's role and immediate role objective. Never give coordinates, routes, "
        "structure locations, or step-by-step micromanagement.\n\n"
        f"Team roles:\n{role_rows}"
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
        logger: RunLogger | None = None,
    ) -> bool:
        window = self._windows.get(player, deque())
        off_role_count = sum(1 for lbl, _ in window if lbl == "off_role")
        any_request = has_team_request or any(req for _, req in window)
        threshold_met = off_role_count >= self.threshold_m and not any_request
        triggered = threshold_met and not in_cooldown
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
    cool-down before asking the model for whisper text.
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
        correction_writer: Callable[[str, str], Any] | None = None,
        cadence_s: float = 60.0,
        cooldown_s: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        self.logger = logger
        self.tracker = tracker if tracker is not None else DriftTracker()
        self.classifier = classifier
        self.correction_writer = correction_writer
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
        return self.tracker.should_correct(player, in_cooldown=waiting, logger=self.logger)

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
        statuses = {bot: self.read_player_status(bot) for bot in BOTS.values()}

        raw_batch = self.classifier(intents, chat_lines, statuses)
        reviewed_players = self._apply_review_batch(raw_batch)

        whispers: list[dict[str, Any]] = []
        for player in reviewed_players:
            if self._due(player):
                role = BOT_ROLES.get(player, "")
                text = (
                    self.correction_writer(player, role)
                    if self.correction_writer is not None
                    else self._default_correction(player, role)
                )
                whispers.append(self._send(player, text))
        return whispers

    async def review_once_async(self, intents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Async variant of `review_once` supporting awaitable classifier and correction_writer."""
        if not intents or self.classifier is None:
            return []
        chat_lines = self.read_team_chat()
        statuses = {bot: self.read_player_status(bot) for bot in BOTS.values()}

        raw_batch = self.classifier(intents, chat_lines, statuses)
        if inspect.isawaitable(raw_batch):
            raw_batch = await raw_batch
        reviewed_players = self._apply_review_batch(raw_batch)

        whispers: list[dict[str, Any]] = []
        for player in reviewed_players:
            if self._due(player):
                role = BOT_ROLES.get(player, "")
                if self.correction_writer is not None:
                    maybe_text = self.correction_writer(player, role)
                    text = await maybe_text if inspect.isawaitable(maybe_text) else maybe_text
                else:
                    text = self._default_correction(player, role)
                whispers.append(self._send(player, text))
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
