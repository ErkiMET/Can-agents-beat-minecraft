"""World preparation, server configuration, and pristine world reset (tasks 2.1, 2.2)."""

import hashlib
import json
import shutil
import subprocess
import tarfile
import urllib.request
import uuid
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from mcteam.roles import BOTS

MC_VERSION = "1.21.4"
SEED = "97996358"
PINNED_COMMIT = "95fe7572f8931f8afb4e002d9fac165ad2858f72"
DEFAULT_RCON_PORT = 25585
MINE_AI_MCP_REPO = "https://github.com/aibengineering/mine-ai-mcp.git"
MOJANG_MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
EULA_URL = "https://aka.ms/MinecraftEULA"


def offline_uuid(username: str) -> str:
    """Return Minecraft's offline-mode UUIDv3 string for `username`."""
    digest = hashlib.md5(f"OfflinePlayer:{username}".encode("utf-8")).digest()
    return str(uuid.UUID(bytes=digest, version=3))


def write_eula(server_dir: Path, env: Mapping[str, str]) -> Path:
    """Write `eula.txt` only if `ACCEPT_MINECRAFT_EULA=true`; otherwise stop with EULA link."""
    if env.get("ACCEPT_MINECRAFT_EULA", "").lower() != "true":
        raise SystemExit(
            f"Minecraft EULA not accepted. Read {EULA_URL} and set ACCEPT_MINECRAFT_EULA=true in .env."
        )
    server_dir.mkdir(parents=True, exist_ok=True)
    path = server_dir / "eula.txt"
    path.write_text("eula=true\n", encoding="utf-8")
    return path


def write_server_properties(
    server_dir: Path,
    rcon_password: str,
    rcon_port: int = DEFAULT_RCON_PORT,
) -> Path:
    """Write vanilla `server.properties` for seed 97996358, Easy, offline-mode, whitelist and RCON."""
    if not rcon_password:
        raise ValueError("rcon_password must not be empty")
    server_dir.mkdir(parents=True, exist_ok=True)
    props = {
        "level-seed": SEED,
        "difficulty": "easy",
        "gamemode": "survival",
        "online-mode": "false",
        "white-list": "true",
        "enforce-whitelist": "true",
        "enable-rcon": "true",
        "rcon.password": rcon_password,
        "rcon.port": str(rcon_port),
    }
    path = server_dir / "server.properties"
    path.write_text("".join(f"{k}={v}\n" for k, v in props.items()), encoding="utf-8")
    return path


def write_whitelist(
    server_dir: Path,
    bots: Iterable[str],
    operators: Iterable[str] = (),
) -> Path:
    """Write `whitelist.json` with offline-mode UUIDs for bots and operator accounts."""
    server_dir.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    entries = []
    for name in (*bots, *operators):
        key = name.lower()
        if name and key not in seen:
            seen.add(key)
            entries.append({"uuid": offline_uuid(name), "name": name})
    path = server_dir / "whitelist.json"
    path.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    return path


def _default_fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as resp:
        return resp.read()


def download_server_jar(
    server_dir: Path,
    version: str = MC_VERSION,
    fetcher: Callable[[str], bytes] = _default_fetch,
) -> Path:
    """Download the vanilla Minecraft `server.jar` for `version` from Mojang's manifest."""
    server_dir.mkdir(parents=True, exist_ok=True)
    jar_path = server_dir / "server.jar"
    if jar_path.exists():
        return jar_path

    manifest = json.loads(fetcher(MOJANG_MANIFEST_URL))
    entry = next((v for v in manifest["versions"] if v["id"] == version), None)
    if entry is None:
        raise ValueError(f"Minecraft version {version!r} not found in Mojang manifest")

    meta = json.loads(fetcher(entry["url"]))
    server_info = meta["downloads"]["server"]
    data = fetcher(server_info["url"])
    expected_sha1 = server_info.get("sha1")
    if expected_sha1 and hashlib.sha1(data).hexdigest() != expected_sha1:
        raise ValueError("Downloaded server.jar failed SHA1 verification")
    jar_path.write_bytes(data)
    return jar_path


def _default_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=True, text=True, **kwargs)


def clone_mine_ai_mcp(
    dest_dir: Path,
    commit: str = PINNED_COMMIT,
    repo_url: str = MINE_AI_MCP_REPO,
    runner: Callable[..., Any] = _default_run,
) -> Path:
    """Clone mine-ai-mcp, checkout `commit`, verify `HEAD`, and run `bun install --frozen-lockfile`."""
    if not dest_dir.exists():
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        runner(["git", "clone", repo_url, str(dest_dir)])
    runner(["git", "-C", str(dest_dir), "checkout", commit])
    head = runner(["git", "-C", str(dest_dir), "rev-parse", "HEAD"], capture_output=True).stdout.strip()
    if head != commit:
        raise RuntimeError(f"mine-ai-mcp HEAD {head!r} does not match pinned commit {commit!r}")
    runner(["bun", "install", "--frozen-lockfile"], cwd=dest_dir)
    return dest_dir


def _default_generate_world(server_dir: Path) -> None:
    """Run the vanilla server once until `Done` to generate the initial world, then stop it."""
    proc = subprocess.Popen(
        ["java", "-Xmx2G", "-jar", "server.jar", "--nogui"],
        cwd=server_dir,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert proc.stdout is not None and proc.stdin is not None
    done = False
    try:
        for line in proc.stdout:
            if not done and "Done (" in line:
                done = True
                proc.stdin.write("stop\n")
                proc.stdin.flush()
        rc = proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if rc != 0:
        raise RuntimeError(f"Minecraft server exited with code {rc} during world generation")
    if not done:
        raise RuntimeError("Minecraft server exited before reporting Done during world generation")


def reset_world(archive_path: Path, server_dir: Path) -> Path:
    """Remove modified `server_dir / 'world'` and extract pristine `archive_path`."""
    if not archive_path.exists():
        raise FileNotFoundError(f"World archive not found: {archive_path}")
    world_dir = server_dir / "world"
    if world_dir.exists():
        shutil.rmtree(world_dir)
    server_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r") as tar:
        tar.extractall(server_dir, filter="data")
    return world_dir


def prepare_world(
    root: Path = Path("."),
    env: Mapping[str, str] | None = None,
    fetcher: Callable[[str], bytes] = _default_fetch,
    runner: Callable[..., Any] = _default_run,
    world_generator: Callable[[Path], None] = _default_generate_world,
) -> Path:
    """Prepare server jar, EULA, properties, whitelist, pristine world archive, and mine-ai-mcp clone."""
    env = {} if env is None else env
    server_dir = root / "server"
    worlds_dir = root / "worlds"
    archive_path = worlds_dir / f"seed-{SEED}.tar"

    write_eula(server_dir, env)
    rcon_password = env.get("RCON_PASSWORD", "")
    if not rcon_password:
        raise SystemExit("missing RCON_PASSWORD in .env or environment")

    download_server_jar(server_dir, fetcher=fetcher)
    rcon_port = int(env.get("RCON_PORT", DEFAULT_RCON_PORT))
    write_server_properties(server_dir, rcon_password=rcon_password, rcon_port=rcon_port)
    operators = [op.strip() for op in env.get("OPERATORS", "").split(",") if op.strip()]
    write_whitelist(server_dir, BOTS.values(), operators)

    if not archive_path.exists():
        world_dir = server_dir / "world"
        if world_dir.exists():
            shutil.rmtree(world_dir)
        world_generator(server_dir)
        worlds_dir.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive_path, "w") as tar:
            tar.add(world_dir, arcname="world")

    clone_mine_ai_mcp(server_dir / "mine-ai-mcp", runner=runner)
    return archive_path
