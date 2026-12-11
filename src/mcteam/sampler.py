"""Read-only SQLite position sampler and map-leak check (tasks 8.1, 8.5, design decision 12)."""

from __future__ import annotations

import re
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from mcteam.log import RunLogger

BOT_STATUS_COLUMNS = ("dimension", "x", "y", "z", "yaw", "health", "food")

_FORBIDDEN_TOOL_RE = re.compile(r"(?i)(?:query_bot_data|sampler|bot_data|bot_status|frontier_chunks|world_view|(?:^|_)map(?:_|$))")
_MAP_URL_RE = re.compile(r"(?i)\b(?:https?|file)://[^\s\"']+")
_MAP_DATA_RE = re.compile(
    r"(?i)(?:bot-data\.sqlite|bot_status|frontier_chunks|PositionSampler|position_sampler|map_server|world_view|run\.jsonl|[\"']type[\"']\s*:\s*[\"'](?:position|explored)[\"'])"
)


class PositionSampler:
    """Samples bot_status and frontier_chunks read-only from mine-ai-mcp SQLite databases."""

    def __init__(
        self,
        data_root: Path | str,
        logger: RunLogger,
        interval_s: float = 2.0,
        busy_timeout_ms: int = 200,
    ) -> None:
        self.data_root = Path(data_root)
        self.logger = logger
        self.interval_s = interval_s
        self.busy_timeout_ms = busy_timeout_ms
        self._db_paths: dict[str, Path] = {}
        self._checked_bots: set[str] = set()
        self._seen_chunks: dict[str, set[tuple[Any, ...]]] = defaultdict(set)
        self.sample_count = 0
        self.skipped_count = 0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def discover(self) -> dict[str, Path]:
        """Find `<data-root>/**/bot-data.sqlite` once and cache by bot directory name."""
        for db_path in sorted(self.data_root.glob("**/bot-data.sqlite")):
            self._db_paths.setdefault(db_path.parent.name, db_path)
        return dict(self._db_paths)

    def check_schema(self) -> None:
        """Verify expected tables and columns exist in every discovered bot database."""
        if not self._db_paths:
            self.discover()
        for bot_id, db_path in self._db_paths.items():
            conn = self._connect_ro(db_path)
            try:
                self._check_conn_schema(conn, bot_id)
                self._checked_bots.add(bot_id)
            finally:
                conn.close()

    def _check_conn_schema(self, conn: sqlite3.Connection, bot_id: str) -> None:
        status_cols = {row["name"] for row in conn.execute("PRAGMA table_info(bot_status)").fetchall()}
        missing_status = [c for c in BOT_STATUS_COLUMNS if c not in status_cols]
        if missing_status:
            raise ValueError(f"{bot_id}: bot_status missing columns: {', '.join(missing_status)}")
        frontier_cols = {row["name"] for row in conn.execute("PRAGMA table_info(frontier_chunks)").fetchall()}
        if "dimension" not in frontier_cols or len(frontier_cols) < 2:
            raise ValueError(f"{bot_id}: frontier_chunks missing expected columns (got {sorted(frontier_cols)})")

    def _connect_ro(self, db_path: Path) -> sqlite3.Connection:
        uri = f"file:{db_path.resolve()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=self.busy_timeout_ms / 1000.0)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
        return conn

    def sample_once(self) -> None:
        """Read each discovered bot database once and log position records."""
        if not self._db_paths:
            self.discover()
        for bot_id, db_path in self._db_paths.items():
            self.sample_count += 1
            conn: sqlite3.Connection | None = None
            try:
                conn = self._connect_ro(db_path)
                if bot_id not in self._checked_bots:
                    self._check_conn_schema(conn, bot_id)
                    self._checked_bots.add(bot_id)
                cols = ", ".join(BOT_STATUS_COLUMNS)
                row = conn.execute(f"SELECT {cols} FROM bot_status ORDER BY rowid DESC LIMIT 1").fetchone()
                if row is not None:
                    self.logger.log(
                        "position",
                        bot=bot_id,
                        dimension=row["dimension"],
                        x=row["x"],
                        y=row["y"],
                        z=row["z"],
                        yaw=row["yaw"],
                        health=row["health"],
                        food=row["food"],
                    )
                self._sample_frontier_chunks(conn, bot_id)
            except sqlite3.OperationalError as exc:
                self.skipped_count += 1
                self.logger.log("position", bot=bot_id, skipped=True, reason=str(exc))
            finally:
                if conn is not None:
                    conn.close()

    def _sample_frontier_chunks(self, conn: sqlite3.Connection, bot_id: str) -> None:
        rows = conn.execute("SELECT * FROM frontier_chunks").fetchall()
        if not rows:
            return
        chunk_cols = [c for c in rows[0].keys() if c != "dimension"]
        seen = self._seen_chunks[bot_id]
        new_by_dim: dict[str, list[Any]] = defaultdict(list)
        for row in rows:
            dim = row["dimension"]
            key = (dim, *(row[c] for c in chunk_cols))
            if key in seen:
                continue
            seen.add(key)
            val = row[chunk_cols[0]] if len(chunk_cols) == 1 else [row[c] for c in chunk_cols]
            new_by_dim[dim].append(val)
        for dim, chunks in new_by_dim.items():
            self.logger.log("explored", bot=bot_id, dimension=dim, chunks=chunks)

    def start(self) -> None:
        """Start background sampling every `interval_s` seconds."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="position-sampler", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 2.0) -> None:
        """Stop background sampling and wait for the thread to exit."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self.sample_once()
            self._stop_event.wait(self.interval_s)


def _extract_agent_fields(agent: Any, index: int) -> tuple[str, str, list[str]]:
    if isinstance(agent, Mapping):
        name = str(agent.get("name") or agent.get("role") or agent.get("bot") or f"agent-{index}")
        text = str(agent.get("instructions") or agent.get("instruction") or agent.get("prompt") or "")
        raw_tools = agent.get("tools") or agent.get("add_tools") or ()
    else:
        name = str(getattr(agent, "name", None) or getattr(agent, "role", None) or getattr(agent, "bot", None) or f"agent-{index}")
        text = str(getattr(agent, "instructions", None) or getattr(agent, "instruction", None) or getattr(agent, "prompt", None) or "")
        raw_tools = getattr(agent, "tools", ()) or ()
    tools = [t if isinstance(t, str) else str(getattr(t, "name", t)) for t in raw_tools]
    return name, text, tools


def check_no_map_leak(agent_defs: Iterable[Any] | Mapping[str, Any], *, map_urls: Iterable[str] = ()) -> None:
    """Verify no agent tool list, prompt/instruction, or harness contains map data, sampler tools, or map URLs."""
    items = [{"name": k, **v} if isinstance(v, Mapping) else v for k, v in agent_defs.items()] if isinstance(agent_defs, Mapping) else agent_defs
    extra_urls = tuple(u for u in map_urls if u)
    violations: list[str] = []

    for i, agent in enumerate(items):
        name, text, tools = _extract_agent_fields(agent, i)
        for tool in tools:
            if _FORBIDDEN_TOOL_RE.search(tool):
                violations.append(f"{name}: forbidden map/sampler tool {tool!r}")
        for pattern, label in ((_MAP_URL_RE, "map URL"), (_MAP_DATA_RE, "map/sampler data")):
            match = pattern.search(text)
            if match:
                violations.append(f"{name}: {label} in instructions ({match.group(0)!r})")
        for url in extra_urls:
            if url in text:
                violations.append(f"{name}: map URL in instructions ({url!r})")

    if violations:
        raise ValueError("map leak detected:\n- " + "\n- ".join(violations))

    def _sample_frontier_chunks(self, conn: sqlite3.Connection, bot_id: str) -> None:
        rows = conn.execute("SELECT * FROM frontier_chunks").fetchall()
        if not rows:
            return
        chunk_cols = [c for c in rows[0].keys() if c != "dimension"]
        seen = self._seen_chunks[bot_id]
        new_by_dim: dict[str, list[Any]] = defaultdict(list)
        for row in rows:
            dim = row["dimension"]
            key = (dim, *(row[c] for c in chunk_cols))
            if key in seen:
                continue
            seen.add(key)
            val = row[chunk_cols[0]] if len(chunk_cols) == 1 else [row[c] for c in chunk_cols]
            new_by_dim[dim].append(val)
        for dim, chunks in new_by_dim.items():
            self.logger.log("explored", bot=bot_id, dimension=dim, chunks=chunks)
