"""Minecraft 1.21.4 server log watcher and team chat filter (tasks 4.2, 5.3)."""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from mcteam.log import RunLogger
from mcteam.roles import BOTS

BOT_ROLES: dict[str, str] = {bot: role for role, bot in BOTS.items()}

_LINE_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\] \[[^/\]]+/([A-Z]+)\]: (.*)$")
_ADV_RE = re.compile(
    r"^([A-Za-z0-9_]+) has (made the advancement|completed the challenge|reached the goal) \[(.+)\]$"
)
_ADV_KINDS: dict[str, Literal["advancement", "challenge", "goal"]] = {
    "made the advancement": "advancement",
    "completed the challenge": "challenge",
    "reached the goal": "goal",
}
_DEATH_RE = re.compile(
    r"^([A-Za-z0-9_]+) ("
    r"was (?:slain|shot|blown up|killed|fireballed|pummeled|impaled|squashed|squished|struck|stung|frozen|pricked|poked|obliterated|roasted|withered|speared|blown away|burned|burnt|electrocuted)(?:\b.*)?|"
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

EventType = Literal["advancement", "death", "chat", "join", "leave", "kick"]


@dataclass(frozen=True)
class ServerEvent:
    """Structured event parsed from a Minecraft latest.log line."""

    type: EventType
    timestamp: str
    raw: str
    player: str | None = None
    advancement: str | None = None
    kind: str | None = None
    cause: str | None = None
    sender: str | None = None
    text: str | None = None
    reason: str | None = None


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
        return ServerEvent(
            type="advancement",
            timestamp=timestamp,
            raw=stripped,
            player=player,
            advancement=title,
            kind=_ADV_KINDS[phrase],
        )

    death = _DEATH_RE.match(body)
    if death:
        player, cause = death.groups()
        return ServerEvent(
            type="death",
            timestamp=timestamp,
            raw=stripped,
            player=player,
            cause=cause,
        )

    chat = _CHAT_RE.match(body)
    if chat:
        sender, text = chat.groups()
        return ServerEvent(type="chat", timestamp=timestamp, raw=stripped, sender=sender, text=text)

    if m_join := _JOIN_RE.match(body):
        return ServerEvent(type="join", timestamp=timestamp, raw=stripped, player=m_join.group(1))

    if m_leave := _LEAVE_RE.match(body):
        return ServerEvent(type="leave", timestamp=timestamp, raw=stripped, player=m_leave.group(1))

    if m_kick := _KICK_RE.match(body):
        return ServerEvent(
            type="kick", timestamp=timestamp, raw=stripped, player=m_kick.group(1), reason=m_kick.group(2)
        )

    return None


class ServerLogWatcher:
    """Incremental tailer and parser for Minecraft latest.log."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._offset = 0
        # shortcut: keeps all parsed run events in memory for per-consumer cursors; compact when min cursor advances if runs exceed ~100k events
        self._events: list[ServerEvent] = []
        self._cursors: dict[str, int] = {}
        self._pending_chat: deque[ServerEvent] = deque()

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
                if event.type == "chat":
                    self._pending_chat.append(event)
        return events

    def poll_for(self, consumer: str) -> list[ServerEvent]:
        """Poll for new lines and return only events unread by `consumer`."""
        self.poll()
        idx = self._cursors.get(consumer, 0)
        unread = self._events[idx:]
        self._cursors[consumer] = len(self._events)
        return unread

    def drain_chat(self) -> list[ServerEvent]:
        """Return and clear unread chat events collected by poll()."""
        items = list(self._pending_chat)
        self._pending_chat.clear()
        return items


def read_team_chat(
    watcher: ServerLogWatcher,
    logger: RunLogger | None = None,
    limit: int = 50,
) -> list[str]:
    """Poll watcher and return up to `limit` team chat lines as `<Bot (Role)> text`."""
    watcher.poll()
    kept: list[str] = []
    for event in watcher.drain_chat():
        sender = event.sender or ""
        text = event.text or ""
        role = BOT_ROLES.get(sender)
        if role is None:
            if logger is not None:
                logger.log("chat", sender=sender, text=text, filtered=True)
            continue
        kept.append(f"<{sender} ({role})> {text}")
    if limit <= 0:
        return []
    return kept[-limit:]
