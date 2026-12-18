"""Ladder tracking from server-side evidence (task 5.4, design decision 9)."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcteam.log import RunLogger
from mcteam.roles import BOTS
from mcteam.world import offline_uuid


@dataclass(frozen=True)
class LadderStep:
    """Definition of one progress ladder step and its evidence sources."""

    number: int
    name: str
    primary: str
    backup: str | None = None


LADDER_STEPS: tuple[LadderStep, ...] = (
    LadderStep(1, "stone tools", "advancement:Getting an Upgrade", "stats:crafted:stone_tool"),
    LadderStep(2, "iron tools", "advancement:Isn't It Iron Pick", "stats:crafted:iron_tool"),
    LadderStep(3, "bucket", "stats:crafted:minecraft:bucket", "inventory:minecraft:bucket"),
    LadderStep(4, "flint and steel", "stats:crafted:minecraft:flint_and_steel", "inventory:minecraft:flint_and_steel"),
    LadderStep(5, "nether portal", "advancement:We Need to Go Deeper", "position:the_nether"),
    LadderStep(6, "nether fortress", "advancement:A Terrible Fortress", None),
    LadderStep(7, "blaze rods", "advancement:Into Fire", "stats:picked_up:minecraft:blaze_rod"),
    LadderStep(8, "ender pearls", "stats:picked_up:minecraft:ender_pearl", "inventory:minecraft:ender_pearl"),
    LadderStep(9, "eyes of ender", "stats:crafted:minecraft:ender_eye", "inventory:minecraft:ender_eye"),
    LadderStep(10, "stronghold", "advancement:Eye Spy", None),
    LadderStep(11, "the End", "advancement:The End?", "position:the_end"),
    LadderStep(12, "ten crystals", "rcon:end_crystals==0", None),
    LadderStep(13, "Ender Dragon", "advancement:Free the End", None),
)

_STEP_BY_NUMBER: dict[int, LadderStep] = {step.number: step for step in LADDER_STEPS}

_ADVANCEMENT_STEPS: dict[str, int] = {
    "Getting an Upgrade": 1,
    "Isn't It Iron Pick": 2,
    "We Need to Go Deeper": 5,
    "A Terrible Fortress": 6,
    "Into Fire": 7,
    "Eye Spy": 10,
    "The End?": 11,
    "Free the End": 13,
}

_CRAFTED_STEPS: dict[str, int] = {
    "minecraft:stone_pickaxe": 1,
    "minecraft:stone_axe": 1,
    "minecraft:stone_shovel": 1,
    "minecraft:stone_hoe": 1,
    "minecraft:stone_sword": 1,
    "minecraft:iron_pickaxe": 2,
    "minecraft:iron_axe": 2,
    "minecraft:iron_shovel": 2,
    "minecraft:iron_hoe": 2,
    "minecraft:iron_sword": 2,
    "minecraft:bucket": 3,
    "minecraft:flint_and_steel": 4,
    "minecraft:ender_eye": 9,
}

_PICKED_UP_STEPS: dict[str, int] = {
    "minecraft:blaze_rod": 7,
    "minecraft:ender_pearl": 8,
}

_INVENTORY_STEPS: dict[str, int] = {
    "bucket": 3,
    "flint_and_steel": 4,
    "ender_pearl": 8,
    "ender_eye": 9,
}

_CLAIM_KEYWORDS: tuple[tuple[str, int], ...] = (
    ("stone tool", 1),
    ("stone pick", 1),
    ("iron tool", 2),
    ("iron pick", 2),
    ("bucket", 3),
    ("flint and steel", 4),
    ("nether portal", 5),
    ("fortress", 6),
    ("blaze rod", 7),
    ("ender pearl", 8),
    ("eyes of ender", 9),
    ("eye of ender", 9),
    ("ender eye", 9),
    ("stronghold", 10),
    ("the end", 11),
    ("crystal", 12),
    ("ender dragon", 13),
)

STATS_POLL_INTERVAL_S = 30.0
CRYSTAL_POLL_INTERVAL_S = 10.0

_CLAIM_CUE_RE = re.compile(
    r"\b(?:crafted|made|got|found|entered|reached|killed|defeated|destroyed|broke|built|lit|opened|mined|smelted|collected|picked up|beat|slain)\b"
    r"|\b(?:i|we)\s+have\b|\b(?:i've|we've)\b"
)

CRYSTAL_RCON_COMMAND = "execute in minecraft:the_end if entity @e[type=minecraft:end_crystal]"
_CRYSTAL_COUNT_RE = re.compile(r"count:\s*(\d+)")


def _normalize_dimension(dimension: str) -> str:
    dim = dimension.strip().lower().removeprefix("minecraft:")
    if dim == "nether":
        return "the_nether"
    if dim == "end":
        return "the_end"
    return dim


def parse_crystal_count(output: str) -> int | None:
    """Parse RCON `execute if entity` output into an integer crystal count."""
    text = output.strip()
    if m := _CRYSTAL_COUNT_RE.search(text):
        return int(m.group(1))
    if "Test failed" in text:
        return 0
    if text.isdigit():
        return int(text)
    return None


@dataclass(frozen=True)
class StepRecord:
    """First verified completion of a ladder step."""

    step: int
    name: str
    player: str | None
    elapsed_s: float
    source: str


@dataclass(frozen=True)
class UnverifiedClaim:
    """Chat claim of ladder progress lacking server-side evidence."""

    player: str
    step: int
    name: str
    text: str
    elapsed_s: float


@dataclass(frozen=True)
class _BotPosition:
    dimension: str
    x: float
    z: float


async def _poll_loop(fn: Callable[[], Any], interval_s: float, stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        fn()
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
        except TimeoutError:
            pass


class LadderTracker:
    """Tracks the 13-step progress ladder from verifiable server-side evidence."""

    def __init__(
        self,
        bots: Iterable[str] | None = None,
        logger: RunLogger | None = None,
        elapsed_fn: Callable[[], float] | None = None,
        stats_poll_interval_s: float = STATS_POLL_INTERVAL_S,
        crystal_poll_interval_s: float = CRYSTAL_POLL_INTERVAL_S,
    ) -> None:
        self.bots: frozenset[str] = frozenset(BOTS.values() if bots is None else bots)
        self.logger = logger
        self._start = time.monotonic()
        self._elapsed_fn = elapsed_fn or (lambda: round(time.monotonic() - self._start, 3))
        self.stats_poll_interval_s = stats_poll_interval_s
        self.crystal_poll_interval_s = crystal_poll_interval_s
        self.reached: dict[int, StepRecord] = {}
        self.dragon_beaten: bool = False
        self.crystal_counts: list[int] = []
        self.unverified_claims: list[UnverifiedClaim] = []
        self._saw_crystals: bool = False
        self._positions: dict[str, _BotPosition] = {}

    @property
    def highest_step(self) -> int:
        return max(self.reached, default=0)

    @property
    def has_portal(self) -> bool:
        # Steps are not reached in order (an Overworld pearl marks step 8), so check step 5 itself.
        return 5 in self.reached

    @property
    def has_bot_in_end(self) -> bool:
        return any(pos.dimension == "the_end" for pos in self._positions.values())

    def _mark(self, step_num: int, player: str | None, source: str, elapsed_s: float | None = None) -> bool:
        if step_num in self.reached:
            return False
        step = _STEP_BY_NUMBER[step_num]
        elapsed = self._elapsed_fn() if elapsed_s is None else elapsed_s
        self.reached[step_num] = StepRecord(
            step=step_num,
            name=step.name,
            player=player,
            elapsed_s=elapsed,
            source=source,
        )
        if step_num == 13:
            self.dragon_beaten = True
        if self.logger is not None:
            self.logger.log("ladder", step=step_num, name=step.name, player=player, elapsed_s=elapsed, source=source)
        return True

    def process_advancement(self, player: str, advancement: str, elapsed_s: float | None = None) -> None:
        """Process a server advancement for a bot player (ignoring Acquire Hardware for step 2)."""
        if player not in self.bots:
            return
        if advancement == "Acquire Hardware":
            if self.logger is not None:
                self.logger.log("game_event", event="advancement", player=player, advancement=advancement)
            return
        step_num = _ADVANCEMENT_STEPS.get(advancement)
        if step_num is not None:
            self._mark(step_num, player, f"advancement:{advancement}", elapsed_s)

    def process_stats(self, player: str, stats_data: Mapping[str, Any], elapsed_s: float | None = None) -> None:
        """Process a parsed `world/stats/<uuid>.json` payload for a bot player."""
        if player not in self.bots:
            return
        stats = stats_data.get("stats") or {}
        for category, mapping in (("minecraft:crafted", _CRAFTED_STEPS), ("minecraft:picked_up", _PICKED_UP_STEPS)):
            bucket = stats.get(category) or {}
            for item, step_num in mapping.items():
                if bucket.get(item, 0) > 0:
                    self._mark(step_num, player, f"stats:{category}:{item}", elapsed_s)

    def poll_stats(
        self,
        world_dir: Path | str,
        rcon_save: Callable[[], Any] | None = None,
        elapsed_s: float | None = None,
    ) -> None:
        """Optionally run `save-all` via RCON, then read each bot's `world/stats/<uuid>.json`."""
        if rcon_save is not None:
            rcon_save()
        stats_dir = Path(world_dir) / "stats"
        for bot in sorted(self.bots):
            stat_path = stats_dir / f"{offline_uuid(bot)}.json"
            if not stat_path.exists():
                continue
            try:
                data = json.loads(stat_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, Mapping):
                self.process_stats(bot, data, elapsed_s=elapsed_s)

    def process_position(
        self,
        player: str,
        dimension: str,
        x: float = 0.0,
        z: float = 0.0,
        elapsed_s: float | None = None,
    ) -> None:
        """Record a bot's latest position and check dimension-based backup steps (5 and 11)."""
        if player not in self.bots:
            return
        dim = _normalize_dimension(dimension)
        self._positions[player] = _BotPosition(dim, x, z)
        if dim == "the_nether":
            self._mark(5, player, "position:the_nether", elapsed_s)
        elif dim == "the_end":
            self._mark(11, player, "position:the_end", elapsed_s)

    def process_crystal_count(self, count: int, elapsed_s: float | None = None) -> None:
        """Record an RCON End crystal count and mark step 12 only when all guards pass."""
        self.crystal_counts.append(count)
        if self.logger is not None:
            self.logger.log("game_event", event="end_crystals", count=count)
        if count >= 1:
            self._saw_crystals = True
            return
        if count == 0 and self._saw_crystals:
            for bot, pos in self._positions.items():
                if pos.dimension == "the_end" and math.hypot(pos.x, pos.z) <= 64.0:
                    self._mark(12, bot, "rcon:end_crystals==0", elapsed_s)
                    return

    def poll_crystals(self, rcon_fn: Callable[[str], str], elapsed_s: float | None = None) -> int | None:
        """Query RCON for remaining End crystals while a bot is in the End."""
        if not self.has_bot_in_end:
            return None
        count = parse_crystal_count(rcon_fn(CRYSTAL_RCON_COMMAND))
        if count is not None:
            self.process_crystal_count(count, elapsed_s=elapsed_s)
        return count

    async def run_stats_poller(
        self,
        world_dir: Path | str,
        rcon_save: Callable[[], Any] | None,
        stop_event: asyncio.Event,
    ) -> None:
        """Poll `world/stats/<uuid>.json` every `stats_poll_interval_s` until stopped."""
        await _poll_loop(
            lambda: self.poll_stats(world_dir, rcon_save=rcon_save),
            self.stats_poll_interval_s,
            stop_event,
        )

    async def run_crystal_poller(
        self,
        rcon_fn: Callable[[str], str],
        stop_event: asyncio.Event,
    ) -> None:
        """Poll End crystal count every `crystal_poll_interval_s` until stopped."""
        await _poll_loop(
            lambda: self.poll_crystals(rcon_fn),
            self.crystal_poll_interval_s,
            stop_event,
        )

    def process_inventory(
        self,
        player: str,
        items: Iterable[str | Mapping[str, Any]],
        elapsed_s: float | None = None,
    ) -> None:
        """Process a bot's inventory snapshot as backup evidence for steps 3, 4, 8, and 9."""
        if player not in self.bots:
            return
        for entry in items:
            if isinstance(entry, Mapping):
                raw_name = str(entry.get("name", ""))
                if entry.get("count", 1) <= 0:
                    continue
            else:
                raw_name = str(entry)
            item_name = raw_name.strip().lower().removeprefix("minecraft:")
            step_num = _INVENTORY_STEPS.get(item_name)
            if step_num is not None:
                self._mark(step_num, player, f"inventory:minecraft:{item_name}", elapsed_s)

    def process_chat(self, player: str, text: str, elapsed_s: float | None = None) -> None:
        """Never mark steps from agent chat; record unverified claims for the summary."""
        if player not in self.bots:
            return
        seen_steps: set[int] = set()
        for sentence in re.findall(r"[^.!?]+[.!?]?", text):
            stripped = sentence.strip()
            if not stripped or stripped.endswith("?"):
                continue
            lowered = stripped.lower()
            if _CLAIM_CUE_RE.search(lowered) is None:
                continue
            for phrase, step_num in _CLAIM_KEYWORDS:
                if phrase in lowered and step_num not in self.reached and step_num not in seen_steps:
                    seen_steps.add(step_num)
                    elapsed = self._elapsed_fn() if elapsed_s is None else elapsed_s
                    self.unverified_claims.append(
                        UnverifiedClaim(
                            player=player,
                            step=step_num,
                            name=_STEP_BY_NUMBER[step_num].name,
                            text=text,
                            elapsed_s=elapsed,
                        )
                    )
