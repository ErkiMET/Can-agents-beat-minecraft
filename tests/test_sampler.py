import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path

import pytest

from mcteam.admin import AdminSupervisor
from mcteam.fakes import FakeLlm
from mcteam.guards import make_player_guards
from mcteam.log import RunLogger
from mcteam.player import create_player_agent, make_mcp_toolset
from mcteam.roles import HARNESS, load_roles
from mcteam.sampler import PositionSampler, check_no_map_leak
from mcteam.server_log import ServerLogWatcher


def _make_bot_db(
    db_path: Path,
    *,
    wal: bool = True,
    status_row: tuple | None = ("overworld", 12.5, 64.0, -30.25, 90.0, 20.0, 18),
    chunks: Sequence[tuple[str, int, int]] = (),
) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE bot_status (
            dimension TEXT,
            x REAL,
            y REAL,
            z REAL,
            yaw REAL,
            health REAL,
            food INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE frontier_chunks (
            chunk_key TEXT PRIMARY KEY,
            dimension TEXT NOT NULL,
            chunk_x INTEGER NOT NULL,
            chunk_z INTEGER NOT NULL,
            scanned_at TEXT,
            surface_water_fraction REAL,
            is_frontier INTEGER
        )
        """
    )
    if status_row is not None:
        conn.execute("INSERT INTO bot_status VALUES (?, ?, ?, ?, ?, ?, ?)", status_row)
    if chunks:
        rows = [(f"{dim}|{cx}|{cz}", dim, cx, cz, "2026-12-13T00:00:00Z", 0.0, 1) for dim, cx, cz in chunks]
        conn.executemany("INSERT INTO frontier_chunks VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return db_path


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_sampler_discovers_and_logs_position(tmp_path: Path):
    data_root = tmp_path / "data"
    _make_bot_db(data_root / "world-1" / "bots" / "Gunther" / "bot-data.sqlite")
    log_path = tmp_path / "run.jsonl"

    with RunLogger(log_path) as logger:
        sampler = PositionSampler(data_root, logger)
        sampler.sample_once()

    records = _read_jsonl(log_path)
    pos = [r for r in records if r["type"] == "position"]
    assert len(pos) == 1
    assert pos[0]["player"] == "Gunther"
    assert pos[0]["dimension"] == "overworld"
    assert pos[0]["x"] == 12.5
    assert pos[0]["y"] == 64.0
    assert pos[0]["z"] == -30.25
    assert pos[0]["yaw"] == 90.0
    assert pos[0]["health"] == 20.0
    assert pos[0]["food"] == 18


def test_sampler_logs_only_new_frontier_chunks(tmp_path: Path):
    data_root = tmp_path / "data"
    db_path = _make_bot_db(
        data_root / "world-1" / "bots" / "WillSmith" / "bot-data.sqlite",
        chunks=[("overworld", 0, 0), ("overworld", 1, -2)],
    )
    log_path = tmp_path / "run.jsonl"

    with RunLogger(log_path) as logger:
        sampler = PositionSampler(data_root, logger)
        sampler.sample_once()
        # Second sample with no new chunks should not emit another explored record
        sampler.sample_once()
        # Add a new chunk, a Nether chunk, and update an existing row's metadata
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO frontier_chunks VALUES ('overworld|2|3', 'overworld', 2, 3, '2026-12-13T00:01:00Z', 0.2, 1)"
        )
        conn.execute(
            "INSERT INTO frontier_chunks VALUES ('the_nether|0|1', 'the_nether', 0, 1, '2026-12-13T00:01:00Z', 0.0, 1)"
        )
        conn.execute(
            "UPDATE frontier_chunks SET scanned_at = '2026-12-13T00:01:00Z', is_frontier = 0 WHERE chunk_key = 'overworld|0|0'"
        )
        conn.commit()
        conn.close()
        sampler.sample_once()

    explored = [r for r in _read_jsonl(log_path) if r["type"] == "explored"]
    assert len(explored) == 3
    assert explored[0]["player"] == "WillSmith"
    assert explored[0]["dimension"] == "overworld"
    assert sorted(explored[0]["chunks"]) == ["overworld|0|0", "overworld|1|-2"]
    assert explored[1]["dimension"] == "overworld"
    assert explored[1]["chunks"] == ["overworld|2|3"]
    assert explored[2]["dimension"] == "the_nether"
    assert explored[2]["chunks"] == ["the_nether|0|1"]


@pytest.mark.parametrize(
    ("statements", "match"),
    [
        (
            [
                "CREATE TABLE bot_status (dimension TEXT, x REAL, y REAL, z REAL)",
                "CREATE TABLE frontier_chunks (chunk_key TEXT, dimension TEXT, chunk_x INTEGER, chunk_z INTEGER)",
            ],
            "bot_status",
        ),
        (
            [
                "CREATE TABLE bot_status (dimension TEXT, x REAL, y REAL, z REAL, yaw REAL, health REAL, food INTEGER)",
                "CREATE TABLE frontier_chunks (dimension TEXT, chunk_x INTEGER, chunk_z INTEGER)",
            ],
            "frontier_chunks",
        ),
        (
            [
                "CREATE TABLE bot_status (dimension TEXT, x REAL, y REAL, z REAL, yaw REAL, health REAL, food INTEGER)",
            ],
            "frontier_chunks",
        ),
    ],
)
def test_sampler_schema_check_fails(tmp_path: Path, statements: list[str], match: str):
    data_root = tmp_path / "data"
    db_path = data_root / "world-1" / "bots" / "Fireboy" / "bot-data.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    for stmt in statements:
        conn.execute(stmt)
    conn.commit()
    conn.close()

    with RunLogger(tmp_path / "run.jsonl") as logger:
        sampler = PositionSampler(data_root, logger)
        with pytest.raises(ValueError, match=match):
            sampler.check_schema()


def test_sampler_check_schema_fails_when_no_databases(tmp_path: Path):
    with RunLogger(tmp_path / "run.jsonl") as logger:
        sampler = PositionSampler(tmp_path / "empty", logger)
        with pytest.raises(FileNotFoundError, match="no bot-data.sqlite"):
            sampler.check_schema()


def test_sampler_run_loop_logs_and_stops_on_schema_error(tmp_path: Path):
    data_root = tmp_path / "data"
    db_path = data_root / "world-1" / "bots" / "Fireboy" / "bot-data.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE bot_status (dimension TEXT, x REAL, y REAL, z REAL)")
    conn.commit()
    conn.close()

    log_path = tmp_path / "run.jsonl"
    with RunLogger(log_path) as logger:
        sampler = PositionSampler(data_root, logger, interval_s=0.01)
        sampler._run_loop()

    assert isinstance(sampler.last_error, ValueError)
    records = _read_jsonl(log_path)
    assert any(r["type"] == "position" and r["player"] == "sampler" and r["skipped"] is True for r in records)


def test_sampler_logs_skipped_sample_when_db_locked(tmp_path: Path):
    data_root = tmp_path / "data"
    locked_db = _make_bot_db(data_root / "world-1" / "bots" / "Gunther" / "bot-data.sqlite")
    _make_bot_db(data_root / "world-1" / "bots" / "WillSmith" / "bot-data.sqlite")
    log_path = tmp_path / "run.jsonl"

    # Hold an exclusive lock on Gunther's DB
    locker = sqlite3.connect(locked_db)
    locker.execute("PRAGMA locking_mode=EXCLUSIVE")
    locker.execute("BEGIN EXCLUSIVE")
    locker.execute("UPDATE bot_status SET x = 99.0")
    try:
        with RunLogger(log_path) as logger:
            sampler = PositionSampler(data_root, logger, busy_timeout_ms=20)
            sampler.sample_once()
    finally:
        locker.rollback()
        locker.close()

    pos = _read_jsonl(log_path)
    by_bot = {r["player"]: r for r in pos if r["type"] == "position"}
    assert by_bot["Gunther"]["skipped"] is True
    assert "reason" in by_bot["Gunther"]
    assert by_bot["WillSmith"].get("skipped") is not True
    assert by_bot["WillSmith"]["x"] == 12.5
    assert sampler.skipped_count == 1
    assert sampler.sample_count == 2


def test_check_no_map_leak_passes_for_built_player_and_admin_agents(tmp_path: Path):
    roles = load_roles(Path(__file__).resolve().parent.parent / HARNESS)
    with RunLogger(tmp_path / "run.jsonl") as logger:
        player_agents = [
            create_player_agent(
                role,
                model=FakeLlm(),
                tools=[make_mcp_toolset(role, f"http://127.0.0.1:{role.port}/mcp")],
                guards=make_player_guards(role, logger),
            )
            for role in roles
        ]
    admin = AdminSupervisor(
        status_cache={},
        watcher=ServerLogWatcher(tmp_path / "latest.log"),
        rcon_send=lambda _: "",
    )
    admin_def = {
        "name": "Admin",
        "instructions": admin.instructions,
        "tools": [admin.read_player_status, admin.read_team_chat, admin.whisper],
    }
    # Proposer and Selector definitions will be added here once #16 lands.
    check_no_map_leak([*player_agents, admin_def])


def test_check_no_map_leak_rejects_forbidden_tool_in_mcp_toolset(tmp_path: Path):
    roles = load_roles(Path(__file__).resolve().parent.parent / HARNESS)
    role = roles[0]
    toolset = make_mcp_toolset(role, f"http://127.0.0.1:{role.port}/mcp")
    toolset.tool_filter = [*sorted(role.tools), "query_bot_data"]
    with RunLogger(tmp_path / "run.jsonl") as logger:
        agent = create_player_agent(role, model=FakeLlm(), tools=[toolset], guards=make_player_guards(role, logger))
    with pytest.raises(ValueError, match=role.bot):
        check_no_map_leak([agent])


def test_check_no_map_leak_rejects_unfiltered_mcp_toolset(tmp_path: Path):
    roles = load_roles(Path(__file__).resolve().parent.parent / HARNESS)
    role = roles[0]
    toolset = make_mcp_toolset(role, f"http://127.0.0.1:{role.port}/mcp")
    toolset.tool_filter = None
    with RunLogger(tmp_path / "run.jsonl") as logger:
        agent = create_player_agent(role, model=FakeLlm(), tools=[toolset], guards=make_player_guards(role, logger))
    with pytest.raises(ValueError, match="unfiltered toolset"):
        check_no_map_leak([agent])


@pytest.mark.parametrize("bad_tool", ["query_bot_data", "get_map", "position_sampler"])
def test_check_no_map_leak_rejects_map_or_sampler_tools(bad_tool: str):
    agent = {"name": "Gunther", "instructions": "Gather wood.", "tools": ["view_status", bad_tool]}
    with pytest.raises(ValueError, match="Gunther"):
        check_no_map_leak([agent])


@pytest.mark.parametrize(
    "bad_text",
    [
        "Open http://127.0.0.1:8080/map to see positions.",
        "Check http://localhost:5000/events for trails.",
        "Read bot-data.sqlite for coordinates.",
        "Query frontier_chunks to see explored areas.",
        'Latest {"type": "position", "x": 10} from sampler.',
    ],
)
def test_check_no_map_leak_rejects_map_urls_and_data_in_instructions(bad_text: str):
    agent = {"name": "Admin", "instructions": bad_text, "tools": []}
    with pytest.raises(ValueError, match="Admin"):
        check_no_map_leak([agent])


def test_sampler_discovers_late_databases_and_maps_bot_names(tmp_path: Path):
    data_root = tmp_path / "data"
    _make_bot_db(data_root / "world-1" / "bots" / "bot-1" / "bot-data.sqlite")
    log_path = tmp_path / "run.jsonl"

    with RunLogger(log_path) as logger:
        sampler = PositionSampler(data_root, logger, bot_names={"bot-1": "Gunther", "bot-2": "Fireboy"})
        sampler.sample_once()
        _make_bot_db(data_root / "world-1" / "bots" / "bot-2" / "bot-data.sqlite")
        sampler.sample_once()

    pos = [r for r in _read_jsonl(log_path) if r["type"] == "position"]
    assert [r["player"] for r in pos] == ["Gunther", "Gunther", "Fireboy"]


def test_sampler_reuses_discovered_paths_without_reglobbing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_root = tmp_path / "data"
    _make_bot_db(data_root / "world-1" / "bots" / "Gunther" / "bot-data.sqlite")

    with RunLogger(tmp_path / "run.jsonl") as logger:
        sampler = PositionSampler(data_root, logger)
        calls = 0
        orig_discover = sampler.discover

        def counted_discover() -> dict[str, Path]:
            nonlocal calls
            calls += 1
            return orig_discover()

        monkeypatch.setattr(sampler, "discover", counted_discover)
        sampler.sample_once()
        sampler.sample_once()
        sampler.sample_once()

    assert calls == 1


def test_sampler_resolves_uuid_prefixed_bot_directories(tmp_path: Path):
    data_root = tmp_path / "data"
    uid = "2dec19a8-ce68-38e3-8e98-4a284f09b849"
    _make_bot_db(data_root / "world-1" / "bots" / f"{uid}-208241c41930" / "bot-data.sqlite")
    log_path = tmp_path / "run.jsonl"

    with RunLogger(log_path) as logger:
        sampler = PositionSampler(data_root, logger, bot_names={uid: "Gunther"})
        sampler.sample_once()
        assert not sampler._needs_discovery()

    pos = [r for r in _read_jsonl(log_path) if r["type"] == "position"]
    assert [r["player"] for r in pos] == ["Gunther"]


def test_check_no_map_leak_passes_for_harness_json():
    harness = json.loads((Path(__file__).resolve().parent.parent / HARNESS).read_text())
    check_no_map_leak(harness)
