import hashlib
import io
import json
import subprocess
import tarfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcteam.roles import BOTS
from mcteam.world import (
    DEFAULT_RCON_PORT,
    MC_VERSION,
    MOJANG_MANIFEST_URL,
    PINNED_COMMIT,
    SEED,
    _default_generate_world,
    clone_mine_ai_mcp,
    download_server_jar,
    offline_uuid,
    prepare_world,
    reset_world,
    write_eula,
    write_server_properties,
    write_whitelist,
)


def _make_fake_runner(head: str = PINNED_COMMIT):
    commands = []

    def fake_runner(cmd, **kwargs):
        commands.append((cmd, kwargs))
        if cmd[:2] == ["git", "clone"]:
            Path(cmd[3]).mkdir(parents=True, exist_ok=True)
        if "rev-parse" in cmd:
            return SimpleNamespace(stdout=f"{head}\n", returncode=0)
        return SimpleNamespace(stdout="", returncode=0)

    return commands, fake_runner


def test_offline_uuid_matches_minecraft_v3():
    expected = str(uuid.UUID(bytes=hashlib.md5(b"OfflinePlayer:Gunther").digest(), version=3))
    assert offline_uuid("Gunther") == expected
    assert offline_uuid("Gunther") != offline_uuid("WillSmith")


def test_write_eula_refuses_when_not_accepted(tmp_path):
    with pytest.raises(SystemExit, match=r"https://aka\.ms/MinecraftEULA"):
        write_eula(tmp_path, {})
    assert not (tmp_path / "eula.txt").exists()


def test_write_eula_accepts_true_case_insensitive(tmp_path):
    path = write_eula(tmp_path, {"ACCEPT_MINECRAFT_EULA": "True"})
    assert path == tmp_path / "eula.txt"
    assert "eula=true" in path.read_text()


def test_write_server_properties_sets_required_keys(tmp_path):
    path = write_server_properties(tmp_path, rcon_password="secret-pw")
    assert path == tmp_path / "server.properties"
    props = dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)
    assert props["level-seed"] == SEED
    assert props["difficulty"] == "easy"
    assert props["gamemode"] == "survival"
    assert props["online-mode"] == "false"
    assert props["white-list"] == "true"
    assert props["enforce-whitelist"] == "true"
    assert props["enable-rcon"] == "true"
    assert props["rcon.password"] == "secret-pw"
    assert props["rcon.port"] == str(DEFAULT_RCON_PORT)
    assert DEFAULT_RCON_PORT == 25585


def test_write_server_properties_refuses_empty_rcon_password(tmp_path):
    with pytest.raises(ValueError, match="rcon_password"):
        write_server_properties(tmp_path, rcon_password="")


def test_write_whitelist_includes_bots_and_operators_with_offline_uuids(tmp_path):
    path = write_whitelist(tmp_path, bots=["Gunther", "WillSmith"], operators=["Alice", "gunther"])
    assert path == tmp_path / "whitelist.json"
    entries = json.loads(path.read_text())
    assert entries == [
        {"uuid": offline_uuid("Gunther"), "name": "Gunther"},
        {"uuid": offline_uuid("WillSmith"), "name": "WillSmith"},
        {"uuid": offline_uuid("Alice"), "name": "Alice"},
    ]


def test_download_server_jar_fetches_version_and_writes_jar(tmp_path):
    jar_bytes = b"fake-minecraft-server-jar"
    manifest = {
        "versions": [
            {"id": "1.21.3", "url": "https://example.test/1.21.3.json"},
            {"id": MC_VERSION, "url": "https://example.test/1.21.4.json"},
        ]
    }
    version_meta = {"downloads": {"server": {"url": "https://example.test/server.jar"}}}
    responses = {
        MOJANG_MANIFEST_URL: json.dumps(manifest).encode(),
        "https://example.test/1.21.4.json": json.dumps(version_meta).encode(),
        "https://example.test/server.jar": jar_bytes,
    }
    calls = []

    def fake_fetcher(url: str) -> bytes:
        calls.append(url)
        return responses[url]

    jar_path = download_server_jar(tmp_path, fetcher=fake_fetcher)
    assert jar_path == tmp_path / "server.jar"
    assert jar_path.read_bytes() == jar_bytes
    assert calls == [MOJANG_MANIFEST_URL, "https://example.test/1.21.4.json", "https://example.test/server.jar"]

    # Second call is a no-op when server.jar already exists
    download_server_jar(tmp_path, fetcher=lambda url: pytest.fail(f"unexpected fetch: {url}"))


def test_clone_mine_ai_mcp_checks_out_pinned_commit_and_installs(tmp_path):
    dest = tmp_path / "mine-ai-mcp"
    commands, fake_runner = _make_fake_runner()

    result = clone_mine_ai_mcp(dest, runner=fake_runner)
    assert result == dest
    assert commands[0][0][:2] == ["git", "clone"]
    assert ["git", "-C", str(dest), "checkout", PINNED_COMMIT] in [c[0] for c in commands]
    assert ["git", "-C", str(dest), "rev-parse", "HEAD"] in [c[0] for c in commands]
    assert any(c[0] == ["bun", "install", "--frozen-lockfile"] and c[1].get("cwd") == dest for c in commands)


def test_clone_mine_ai_mcp_refuses_commit_mismatch(tmp_path):
    dest = tmp_path / "mine-ai-mcp"
    dest.mkdir()
    _, fake_runner = _make_fake_runner(head="deadbeef")

    with pytest.raises(RuntimeError, match=PINNED_COMMIT):
        clone_mine_ai_mcp(dest, runner=fake_runner)


def test_reset_world_replaces_modified_world_from_tar(tmp_path):
    pristine = tmp_path / "pristine"
    (pristine / "world" / "region").mkdir(parents=True)
    (pristine / "world" / "level.dat").write_bytes(b"pristine-level")
    (pristine / "world" / "region" / "r.0.0.mca").write_bytes(b"pristine-region")
    archive_path = tmp_path / "seed-97996358.tar"
    with tarfile.open(archive_path, "w") as tar:
        tar.add(pristine / "world", arcname="world")

    server_dir = tmp_path / "server"
    (server_dir / "world").mkdir(parents=True)
    (server_dir / "world" / "level.dat").write_bytes(b"modified-level")
    (server_dir / "world" / "stale.txt").write_text("from previous run")

    restored = reset_world(archive_path, server_dir)
    assert restored == server_dir / "world"
    assert not (server_dir / "world" / "stale.txt").exists()
    assert (server_dir / "world" / "level.dat").read_bytes() == b"pristine-level"
    assert (server_dir / "world" / "region" / "r.0.0.mca").read_bytes() == b"pristine-region"


def test_reset_world_raises_when_archive_missing(tmp_path):
    with pytest.raises(FileNotFoundError):
        reset_world(tmp_path / "missing.tar", tmp_path / "server")


def test_prepare_world_orchestrates_setup_and_archive(tmp_path):
    responses = {
        MOJANG_MANIFEST_URL: json.dumps(
            {"versions": [{"id": MC_VERSION, "url": "https://example.test/v.json"}]}
        ).encode(),
        "https://example.test/v.json": json.dumps(
            {"downloads": {"server": {"url": "https://example.test/server.jar"}}}
        ).encode(),
        "https://example.test/server.jar": b"jar-bytes",
    }
    commands, fake_runner = _make_fake_runner()

    def fake_generator(server_dir: Path):
        (server_dir / "world").mkdir(exist_ok=True)
        (server_dir / "world" / "level.dat").write_bytes(b"generated-world")

    archive = prepare_world(
        root=tmp_path,
        env={
            "ACCEPT_MINECRAFT_EULA": "true",
            "RCON_PASSWORD": "pw",
            "OPERATORS": "Kalle, Matti",
        },
        fetcher=lambda url: responses[url],
        runner=fake_runner,
        world_generator=fake_generator,
    )

    assert archive == tmp_path / "worlds" / f"seed-{SEED}.tar"
    assert archive.exists()
    with tarfile.open(archive, "r") as tar:
        assert "world/level.dat" in tar.getnames()

    assert (tmp_path / "server" / "eula.txt").read_text().strip() == "eula=true"
    assert (tmp_path / "server" / "server.jar").read_bytes() == b"jar-bytes"
    whitelist_names = [e["name"] for e in json.loads((tmp_path / "server" / "whitelist.json").read_text())]
    assert whitelist_names == [*BOTS.values(), "Kalle", "Matti"]
    assert ["bun", "install", "--frozen-lockfile"] in [c[0] for c in commands]


def test_prepare_world_replaces_existing_dirty_world_before_archiving(tmp_path):
    (tmp_path / "server" / "world").mkdir(parents=True)
    (tmp_path / "server" / "world" / "dirty.txt").write_text("stale")
    (tmp_path / "server" / "server.jar").write_bytes(b"jar-bytes")
    _, fake_runner = _make_fake_runner()

    def fake_generator(server_dir: Path):
        (server_dir / "world").mkdir(exist_ok=True)
        (server_dir / "world" / "level.dat").write_bytes(b"pristine")

    archive = prepare_world(
        root=tmp_path,
        env={"ACCEPT_MINECRAFT_EULA": "true", "RCON_PASSWORD": "pw"},
        runner=fake_runner,
        world_generator=fake_generator,
    )

    with tarfile.open(archive, "r") as tar:
        names = tar.getnames()
    assert "world/level.dat" in names
    assert "world/dirty.txt" not in names


def test_default_generate_world_raises_if_server_exits_before_done(tmp_path, monkeypatch):
    class FakeProc:
        stdout = io.StringIO("Starting minecraft server\nStopping server\n")
        stdin = io.StringIO()

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: FakeProc())
    with pytest.raises(RuntimeError, match="Done"):
        _default_generate_world(tmp_path)


def test_prepare_world_requires_rcon_password(tmp_path):
    with pytest.raises(SystemExit, match="RCON_PASSWORD"):
        prepare_world(root=tmp_path, env={"ACCEPT_MINECRAFT_EULA": "true"})


def test_cli_prepare_world_subcommand_invokes_prepare_world(tmp_path, monkeypatch):
    import mcteam.__main__ as cli

    called = {}

    def fake_prepare_world(*, root, env):
        called["root"] = root
        called["env"] = env
        return root / "worlds" / f"seed-{SEED}.tar"

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("ACCEPT_MINECRAFT_EULA=true\nRCON_PASSWORD=pw\n")
    monkeypatch.setattr(cli, "prepare_world", fake_prepare_world)

    rc = cli.main(["prepare-world"])
    assert rc == 0
    assert called["root"] == Path(".")
    assert called["env"]["ACCEPT_MINECRAFT_EULA"] == "true"
    assert called["env"]["RCON_PASSWORD"] == "pw"
