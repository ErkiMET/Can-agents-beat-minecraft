"""Run-scoped shared team notes tools (task 3.6, design decision 6)."""

from __future__ import annotations

import threading
from collections.abc import Callable

from mcteam.log import RunLogger


class TeamNotes:
    """In-memory, run-scoped note store shared across all players in one run."""

    def __init__(self) -> None:
        self._notes: list[dict[str, str]] = []
        self._lock = threading.Lock()

    def save(self, player: str, text: str) -> dict[str, str]:
        entry = {"player": player, "text": text.strip()}
        with self._lock:
            self._notes.append(entry)
        return entry

    def read(self, n: int = 20) -> list[dict[str, str]]:
        if n <= 0:
            return []
        with self._lock:
            return list(self._notes[-n:])


def make_note_tools(
    notes: TeamNotes,
    player: str,
    logger: RunLogger | None = None,
) -> tuple[Callable[..., dict], Callable[..., dict]]:
    """Return ADK-compatible (team_note_save, team_note_read) bound to a run's TeamNotes."""

    def team_note_save(text: str, rationale: str) -> dict:
        """Save a short shared note for teammates during this run.

        Args:
            text: Note content (e.g. chest coordinates, hazards, crafting plans).
            rationale: One-line intent (1-200 chars) explaining why this note helps the goal.
        """
        cleaned = text.strip() if isinstance(text, str) else ""
        if not cleaned:
            return {"ok": False, "error": "note text must not be empty"}
        entry = notes.save(player, cleaned)
        if logger is not None:
            logger.log("tool_result", player=player, tool="team_note_save", text=entry["text"])
        return {"ok": True, "note": entry}

    def team_note_read(rationale: str, n: int = 20) -> dict:
        """Read the most recent shared team notes from this run.

        Args:
            rationale: One-line intent (1-200 chars) explaining why reading notes helps the goal.
            n: Maximum number of recent notes to return.
        """
        return {"notes": notes.read(n)}

    return team_note_save, team_note_read
