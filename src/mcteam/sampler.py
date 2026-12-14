"""Read-only SQLite position sampler and map-leak check (tasks 8.1, 8.5, design decision 12)."""

from __future__ import annotations

import re
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from mcteam.log import RunLogger

BOT_STATUS_COLUMNS = ("dimension", "x", "y", "z", "yaw", "health", "food")
FRONTIER_CHUNKS_COLUMNS = ("chunk_key", "dimension", "chunk_x", "chunk_z")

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
        bot_names: Mapping[str, str] | None = None,
        on_position: Callable[[str, str, float, float], None] | None = None,
    ) -> None:
        self.data_root = Path(data_root)
        self.logger = logger
        self.interval_s = interval_s
        self.busy_timeout_ms = busy_timeout_ms
        self.bot_names: dict[str, str] = dict(bot_names or {})
        self.on_position = on_position
        self._db_paths: dict[str, Path] = {}
        self._checked_bots: set[str] = set()
        self._seen_chunks: dict[str, set[str]] = defaultdict(set)
        self.sample_count = 0
        self.skipped_count = 0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_error: Exception | None = None

    def discover(self) -> dict[str, Path]:
        """Find `<data-root>/**/bot-data.sqlite` once and cache by bot directory name."""
        for db_path in sorted(self.data_root.glob("**/bot-data.sqlite")):
            self._db_paths.setdefault(db_path.parent.name, db_path)
        return dict(self._db_paths)

    def check_schema(self) -> None:
        """Verify expected tables and columns exist in every discovered bot database."""
        if not self._db_paths:
            self.discover()
        if not self._db_paths:
            raise FileNotFoundError(f"no bot-data.sqlite found under {self.data_root}")
        for bot_id, db_path in self._db_paths.items():
            conn = self._connect_ro(db_path)
            try:
                self._check_conn_schema(conn, bot_id)
                self._checked_bots.add(bot_id)
            finally:
                conn.close()

    def _check_conn_schema(self, conn: sqlite3.Connection, bot_id: str) -> None:
        for table, required in (
            ("bot_status", BOT_STATUS_COLUMNS),
            ("frontier_chunks", FRONTIER_CHUNKS_COLUMNS),
        ):
            cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            missing = [c for c in required if c not in cols]
            if missing:
                raise ValueError(f"{bot_id}: {table} missing columns: {', '.join(missing)}")

    def _connect_ro(self, db_path: Path) -> sqlite3.Connection:
        uri = f"file:{db_path.resolve()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=self.busy_timeout_ms / 1000.0)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
        return conn

    def _resolve_player(self, bot_id: str) -> str:
        if bot_id in self.bot_names:
            return self.bot_names[bot_id]
        for key, name in self.bot_names.items():
            if bot_id.startswith(f"{key}-"):
                return name
        return bot_id

    def _needs_discovery(self) -> bool:
        if not self._db_paths:
            return True
        if not self.bot_names:
            return False
        return any(
            key not in self._db_paths and not any(k.startswith(f"{key}-") for k in self._db_paths)
            for key in self.bot_names
        )

    def sample_once(self) -> None:
        """Read each discovered bot database once and log position records."""
        if self._needs_discovery():
            self.discover()
        for bot_id, db_path in self._db_paths.items():
            player = self._resolve_player(bot_id)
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
                        player=player,
                        dimension=row["dimension"],
                        x=row["x"],
                        y=row["y"],
                        z=row["z"],
                        yaw=row["yaw"],
                        health=row["health"],
                        food=row["food"],
                    )
                    if self.on_position is not None and row["dimension"] is not None:
                        try:
                            x, z = float(row["x"]), float(row["z"])
                        except (TypeError, ValueError):
                            pass
                        else:
                            self.on_position(player, str(row["dimension"]), x, z)
                self._sample_frontier_chunks(conn, bot_id, player)
            except sqlite3.OperationalError as exc:
                self.skipped_count += 1
                self.logger.log("position", player=player, skipped=True, reason=str(exc))
            finally:
                if conn is not None:
                    conn.close()

    def _sample_frontier_chunks(self, conn: sqlite3.Connection, bot_id: str, player: str) -> None:
        rows = conn.execute("SELECT chunk_key, dimension FROM frontier_chunks").fetchall()
        if not rows:
            return
        seen = self._seen_chunks[bot_id]
        new_by_dim: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            chunk_key = row["chunk_key"]
            if chunk_key in seen:
                continue
            seen.add(chunk_key)
            new_by_dim[row["dimension"]].append(chunk_key)
        for dim, chunks in new_by_dim.items():
            self.logger.log("explored", player=player, dimension=dim, chunks=chunks)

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
            try:
                self.sample_once()
            except ValueError as exc:
                self.last_error = exc
                self.logger.log("position", player="sampler", skipped=True, reason=str(exc))
                return
            except (sqlite3.Error, OSError) as exc:
                self.last_error = exc
                self.logger.log("position", player="sampler", skipped=True, reason=str(exc))
            self._stop_event.wait(self.interval_s)


def _tool_names(raw_tools: Iterable[Any]) -> tuple[list[str], list[str]]:
    names: list[str] = []
    errors: list[str] = []
    for t in raw_tools:
        if isinstance(t, str):
            names.append(t)
        elif hasattr(t, "tool_filter"):
            if isinstance(t.tool_filter, (list, tuple, set, frozenset)):
                names.extend(str(name) for name in t.tool_filter)
            else:
                errors.append(f"unfiltered toolset {type(t).__name__!r}")
        else:
            names.append(str(getattr(t, "name", None) or getattr(t, "__name__", t)))
    return names, errors


def _extract_agent_fields(agent: Any, index: int) -> tuple[str, str, list[str], list[str]]:
    get = agent.get if isinstance(agent, Mapping) else lambda key: getattr(agent, key, None)
    name = str(get("name") or get("role") or get("bot") or f"agent-{index}")
    text = str(get("instructions") or get("instruction") or "")
    raw_tools = get("tools") or get("add_tools") or ()
    tools, tool_errors = _tool_names(raw_tools)
    return name, text, tools, tool_errors


def check_no_map_leak(agent_defs: Iterable[Any] | Mapping[str, Any]) -> None:
    """Verify no agent tool list, prompt/instruction, or harness contains map data, sampler tools, or map URLs."""
    items = [{"name": k, **v} if isinstance(v, Mapping) else v for k, v in agent_defs.items()] if isinstance(agent_defs, Mapping) else agent_defs
    violations: list[str] = []

    for i, agent in enumerate(items):
        name, text, tools, tool_errors = _extract_agent_fields(agent, i)
        for err in tool_errors:
            violations.append(f"{name}: {err}")
        for tool in tools:
            if _FORBIDDEN_TOOL_RE.search(tool):
                violations.append(f"{name}: forbidden map/sampler tool {tool!r}")
        for pattern, label in ((_MAP_URL_RE, "map URL"), (_MAP_DATA_RE, "map/sampler data")):
            match = pattern.search(text)
            if match:
                violations.append(f"{name}: {label} in instructions ({match.group(0)!r})")

    if violations:
        raise ValueError("map leak detected:\n- " + "\n- ".join(violations))
