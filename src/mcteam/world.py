"""World preparation, server configuration, and pristine world reset (tasks 2.1, 2.2)."""

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import threading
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
WORLD_GEN_TIMEOUT_S = 600.0


def offline_uuid(username: str) -> str:
    """Return Minecraft's offline-mode UUIDv3 string for `username`."""
    digest = hashlib.md5(f"OfflinePlayer:{username}".encode()).digest()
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
        # Vanilla enables spawn protection once ops.json has an operator; the bots are not ops and spawn
        # inside it, so with the default of 16 every block they place near spawn silently stays air.
        "spawn-protection": "0",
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
    """Write `whitelist.json` with offline-mode UUIDs for bots and operator accounts.

    An operator spelled like a bot (ignoring case) is dropped; operators that differ only in case from each
    other are all kept, because each spelling has its own offline UUID.
    """
    server_dir.mkdir(parents=True, exist_ok=True)
    bot_names = [name for name in bots if name]
    bot_keys = {name.lower() for name in bot_names}
    names = list(dict.fromkeys(bot_names))
    names += [op for op in dict.fromkeys(operators) if op and op.lower() not in bot_keys]
    entries = [{"uuid": offline_uuid(name), "name": name} for name in names]
    path = server_dir / "whitelist.json"
    path.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    return path


def write_ops(server_dir: Path, operators: Iterable[str]) -> Path:
    """Write `ops.json` giving each operator level 4, so they can use every command."""
    server_dir.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    entries = []
    for name in operators:
        if name and name not in seen:
            seen.add(name)
            entries.append({"uuid": offline_uuid(name), "name": name, "level": 4, "bypassesPlayerLimit": False})
    path = server_dir / "ops.json"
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
    elif not (dest_dir / ".git").exists():
        raise RuntimeError(
            f"{dest_dir} exists but is not a git clone (an interrupted clone?). Delete it and run prepare-world again."
        )
    try:
        runner(["git", "-C", str(dest_dir), "cat-file", "-e", f"{commit}^{{commit}}"], capture_output=True)
    except subprocess.CalledProcessError:
        # An older clone may predate the pinned commit; fetch only then, so offline re-runs still work.
        runner(["git", "-C", str(dest_dir), "fetch", "origin", commit])
    runner(["git", "-C", str(dest_dir), "checkout", commit])
    head = runner(["git", "-C", str(dest_dir), "rev-parse", "HEAD"], capture_output=True).stdout.strip()
    if head != commit:
        raise RuntimeError(f"mine-ai-mcp HEAD {head!r} does not match pinned commit {commit!r}")
    runner(["bun", "install", "--frozen-lockfile"], cwd=dest_dir)
    return dest_dir


def _default_generate_world(server_dir: Path, timeout_s: float = WORLD_GEN_TIMEOUT_S) -> None:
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
    # A server that stalls but keeps stdout open would block the read loop forever; kill it at the deadline.
    timed_out = threading.Event()

    def _kill_at_deadline() -> None:
        timed_out.set()
        proc.kill()

    deadline = threading.Timer(timeout_s, _kill_at_deadline)
    deadline.start()
    try:
        for line in proc.stdout:
            if not done and "Done (" in line:
                done = True
                proc.stdin.write("stop\n")
                proc.stdin.flush()
        rc = proc.wait(timeout=60)
    finally:
        deadline.cancel()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if timed_out.is_set():
        raise RuntimeError(f"Minecraft server did not finish world generation within {timeout_s:g} s and was killed")
    if rc != 0:
        raise RuntimeError(f"Minecraft server exited with code {rc} during world generation")
    if not done:
        raise RuntimeError("Minecraft server exited before reporting Done during world generation")


def reset_world(archive_path: Path, server_dir: Path) -> Path:
    """Remove modified `server_dir / 'world'` and extract pristine `archive_path`."""
    if not archive_path.exists():
        raise FileNotFoundError(f"World archive not found: {archive_path}")
    world_dir = server_dir / "world"
    staging = server_dir / ".world-reset"  # extract beside `world` so the final swap is a same-disk rename
    old = server_dir / ".world-old"
    for leftover in (staging, old):
        if leftover.exists():
            shutil.rmtree(leftover)
    staging.mkdir(parents=True)
    with tarfile.open(archive_path, "r") as tar:
        tar.extractall(staging, filter="data")
    if not (staging / "world" / "level.dat").is_file():
        shutil.rmtree(staging)
        raise RuntimeError(f"World archive {archive_path} has no world/level.dat; run prepare-world again")
    # `world` is only touched once the new copy is complete; if this rename fails (e.g. a locked file), it is intact.
    if world_dir.exists():
        world_dir.rename(old)
    (staging / "world").rename(world_dir)
    shutil.rmtree(staging)
    if old.exists():
        shutil.rmtree(old)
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
    write_ops(server_dir, operators)

    if not archive_path.exists():
        world_dir = server_dir / "world"
        if world_dir.exists():
            shutil.rmtree(world_dir)
        world_generator(server_dir)
        worlds_dir.mkdir(parents=True, exist_ok=True)
        # Write beside the archive and rename at the end: an interrupted write must never look like a finished one.
        partial = archive_path.with_name(archive_path.name + ".part")
        with tarfile.open(partial, "w") as tar:
            tar.add(world_dir, arcname="world")
        os.replace(partial, archive_path)

    clone_mine_ai_mcp(server_dir / "mine-ai-mcp", runner=runner)
    return archive_path
