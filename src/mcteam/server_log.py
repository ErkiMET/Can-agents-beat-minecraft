"""Minecraft 1.21.4 server log watcher and team chat filter (tasks 4.2, 5.3)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from mcteam.log import RunLogger
from mcteam.roles import BOTS

BOT_ROLES: dict[str, str] = {bot: role for role, bot in BOTS.items()}

AdvancementKind = Literal["advancement", "challenge", "goal"]
# Readers of the watcher, each with its own read position; a Literal so a typo fails `ty check`.
Consumer = Literal["team_chat", "ladder", "supervisor"]

_LINE_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\] \[[^/\]]+/([A-Z]+)\]: (.*)$")
_ADV_RE = re.compile(
    r"^([A-Za-z0-9_]+) has (made the advancement|completed the challenge|reached the goal) \[(.+)\]$"
)
_ADV_KINDS: dict[str, AdvancementKind] = {
    "made the advancement": "advancement",
    "completed the challenge": "challenge",
    "reached the goal": "goal",
}
_DEATH_RE = re.compile(
    r"^([A-Za-z0-9_]+) ("
    r"was (?:slain|shot|blown up|killed|fireballed|pummeled|impaled|squashed|squished|struck|stung|frozen|pricked|poked|obliterated|roasted|withered|speared|blown away|burned|burnt|electrocuted|doomed to fall|skewered|smashed)(?:\b.*)?|"
    r"blew up(?:\b.*)?|"
    r"fell (?:\b.*)|"
    r"hit the ground too hard(?:\b.*)?|"
    r"drowned(?:\b.*)?|"
    r"tried to swim in lava(?:\b.*)?|"
    r"burned to death(?:\b.*)?|"
    r"went up in flames(?:\b.*)?|"
    r"went off with a bang(?:\b.*)?|"
    r"walked into (?:fire|the danger zone|danger zone|a cactus)(?:\b.*)?|"
    r"suffocated in a wall(?:\b.*)?|"
    r"starved to death(?:\b.*)?|"
    r"withered away(?:\b.*)?|"
    r"froze to death(?:\b.*)?|"
    r"didn't want to live in the same world as .*|"
    r"experienced kinetic energy(?:\b.*)?|"
    r"discovered the floor was lava(?:\b.*)?|"
    r"left the confines of this world(?:\b.*)?|"
    r"died(?:\b.*)?"
    r")$"
)

_CHAT_RE = re.compile(r"^(?:\[Not Secure\] )?<([A-Za-z0-9_]+)> (.*)$")
_JOIN_RE = re.compile(r"^([A-Za-z0-9_]+) joined the game$")
_LEAVE_RE = re.compile(r"^([A-Za-z0-9_]+) left the game$")
_KICK_RE = re.compile(r"^([A-Za-z0-9_]+) lost connection: (.+)$")


@dataclass(frozen=True)
class AdvancementEvent:
    """Advancement, challenge, or goal event parsed from latest.log."""

    timestamp: str
    raw: str
    player: str
    advancement: str
    kind: AdvancementKind
    type: Literal["advancement"] = "advancement"


@dataclass(frozen=True)
class DeathEvent:
    """Player death event with cause parsed from latest.log."""

    timestamp: str
    raw: str
    player: str
    cause: str
    type: Literal["death"] = "death"


@dataclass(frozen=True)
class ChatEvent:
    """Public chat event parsed from latest.log."""

    timestamp: str
    raw: str
    sender: str
    text: str
    type: Literal["chat"] = "chat"


@dataclass(frozen=True)
class JoinEvent:
    """Player join event parsed from latest.log."""

    timestamp: str
    raw: str
    player: str
    type: Literal["join"] = "join"


@dataclass(frozen=True)
class LeaveEvent:
    """Player leave event parsed from latest.log."""

    timestamp: str
    raw: str
    player: str
    type: Literal["leave"] = "leave"


@dataclass(frozen=True)
class KickEvent:
    """Player disconnect/kick event with reason parsed from latest.log."""

    timestamp: str
    raw: str
    player: str
    reason: str
    type: Literal["kick"] = "kick"


ServerEvent = AdvancementEvent | DeathEvent | ChatEvent | JoinEvent | LeaveEvent | KickEvent


def parse_log_line(line: str) -> ServerEvent | None:
    """Parse one latest.log line into a ServerEvent, or None if not a tracked event."""
    stripped = line.rstrip("\r\n")
    m = _LINE_RE.match(stripped)
    if not m:
        return None
    timestamp, level, body = m.groups()
    if level != "INFO":
        return None

    adv = _ADV_RE.match(body)
    if adv:
        player, phrase, title = adv.groups()
        return AdvancementEvent(
            timestamp=timestamp,
            raw=stripped,
            player=player,
            advancement=title,
            kind=_ADV_KINDS[phrase],
        )

    death = _DEATH_RE.match(body)
    if death:
        player, cause = death.groups()
        return DeathEvent(
            timestamp=timestamp,
            raw=stripped,
            player=player,
            cause=cause,
        )

    chat = _CHAT_RE.match(body)
    if chat:
        sender, text = chat.groups()
        return ChatEvent(timestamp=timestamp, raw=stripped, sender=sender, text=text)

    if m_join := _JOIN_RE.match(body):
        return JoinEvent(timestamp=timestamp, raw=stripped, player=m_join.group(1))

    if m_leave := _LEAVE_RE.match(body):
        return LeaveEvent(timestamp=timestamp, raw=stripped, player=m_leave.group(1))

    if m_kick := _KICK_RE.match(body):
        return KickEvent(
            timestamp=timestamp, raw=stripped, player=m_kick.group(1), reason=m_kick.group(2)
        )

    return None


class ServerLogWatcher:
    """Incremental tailer and parser for Minecraft latest.log."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._offset = 0
        # shortcut: keeps all parsed run events in memory for per-consumer cursors; compact when min cursor advances if runs exceed ~100k events
        self._events: list[ServerEvent] = []
        self._cursors: dict[Consumer, int] = {}

    def poll(self) -> list[ServerEvent]:
        """Read any new complete lines since last poll and return parsed events."""
        if not self.path.exists():
            return []
        size = self.path.stat().st_size
        if size < self._offset:
            self._offset = 0
        with self.path.open("rb") as f:
            f.seek(self._offset)
            chunk = f.read()
        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            return []
        complete = chunk[: last_nl + 1]
        self._offset += len(complete)

        events: list[ServerEvent] = []
        for line in complete.decode("utf-8", errors="replace").splitlines():
            event = parse_log_line(line)
            if event is not None:
                events.append(event)
                self._events.append(event)
        return events

    def poll_for(self, consumer: Consumer) -> list[ServerEvent]:
        """Poll for new lines and return only events unread by `consumer`."""
        self.poll()
        idx = self._cursors.get(consumer, 0)
        unread = self._events[idx:]
        self._cursors[consumer] = len(self._events)
        return unread


def read_team_chat(
    watcher: ServerLogWatcher,
    logger: RunLogger | None = None,
    limit: int = 50,
) -> list[str]:
    """Poll watcher and return the newest `limit` team chat lines as `<Bot (Role)> text`.

    Older unread lines are dropped (bounded admin prompt) and replaced by one
    `(skipped N older lines)` note so the admin knows it missed something.
    """
    kept: list[str] = []
    for event in watcher.poll_for("team_chat"):
        if not isinstance(event, ChatEvent):
            continue
        role = BOT_ROLES.get(event.sender)
        if role is None:
            if logger is not None:
                logger.log("chat", sender=event.sender, text=event.text, filtered=True)
            continue
        kept.append(f"<{event.sender} ({role})> {event.text}")
    skipped = max(len(kept) - max(limit, 0), 0)
    note = [f"(skipped {skipped} older line{'s' if skipped > 1 else ''})"] if skipped else []
    return note + kept[skipped:]
