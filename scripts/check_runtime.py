"""Tasks 2.3 and 2.4: live integration check for ServerManager, RconClient, and HostManager.

Resets `server/` from `worlds/seed-97996358.tar`, starts the vanilla Minecraft server,
verifies RCON `seed`, starts all four `mine-ai-mcp` hosts with a fresh temporary
`--data-root`, verifies all four bots are online via RCON `list` and `/health`, and
confirms no orphan `server.jar` or `host.ts` processes remain after shutdown.

    uv run python scripts/check_runtime.py
"""

import json
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

from mcteam.roles import BOTS, FIRST_PORT
from mcteam.runtime import HostManager, ServerManager
from mcteam.world import SEED, reset_world


def _check_no_orphans() -> None:
    try:
        res = subprocess.run(
            ["pgrep", "-af", r"server\.jar|host\.ts"],
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        return
    if res.returncode == 0 and res.stdout.strip():
        raise RuntimeError(f"Orphan processes remain after shutdown:\n{res.stdout.strip()}")


def main() -> int:
    server_dir = Path("server")
    archive = Path(f"worlds/seed-{SEED}.tar")
    reset_world(archive, server_dir)

    with (
        tempfile.TemporaryDirectory(prefix="mcteam-live-") as tmp,
        ServerManager(server_dir) as srv,
    ):
        seed_out = srv.rcon("seed")
        print(f"RCON seed: {seed_out}")
        if SEED not in seed_out:
            raise RuntimeError(f"Expected seed {SEED} in RCON output: {seed_out!r}")

        with HostManager(server_dir / "mine-ai-mcp", Path(tmp), startup_timeout=60.0):
            list_out = srv.rcon("list")
            print(f"RCON list: {list_out}")
            missing = [bot for bot in BOTS.values() if bot not in list_out]
            if missing:
                raise RuntimeError(f"Missing bots in RCON list: {missing}")

            for i, bot in enumerate(BOTS.values()):
                port = FIRST_PORT + i
                url = f"http://127.0.0.1:{port}/health"
                with urllib.request.urlopen(url, timeout=5) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"{bot} ({url}) returned HTTP {resp.status}")
                    data = json.load(resp)
                    print(f"{bot} ({port}): HTTP {resp.status} status={data.get('status')}")

    _check_no_orphans()
    print("Live runtime integration check passed.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
