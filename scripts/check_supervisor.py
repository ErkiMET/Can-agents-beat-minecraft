"""Task 9.5: live check that kicking one bot over RCON pauses only that player and it resumes.

Starts the server and four hosts (no LLM, no VPN), runs `BotSupervisor`, kicks one bot
over RCON, and checks that only that bot's gate clears, it rejoins, its toolset is
reconnected and a `recovery` record is written.

    uv run python scripts/check_supervisor.py
"""

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

from mcteam.log import RunLogger
from mcteam.roles import BOTS, FIRST_PORT
from mcteam.runtime import HostManager, ServerManager, check_no_orphans
from mcteam.server_log import ServerLogWatcher
from mcteam.supervisor import BotSupervisor
from mcteam.world import SEED, reset_world

KICKED = BOTS["Portal-Nether"]


async def check(srv: ServerManager, hosts: HostManager, log_path: Path, run_dir: Path) -> None:
    bots = [(bot, FIRST_PORT + i) for i, bot in enumerate(BOTS.values())]
    reconnected: list[str] = []
    logger = RunLogger(run_dir / "run.jsonl")
    sup = BotSupervisor(
        bots,
        hosts,
        log_watcher=ServerLogWatcher(log_path),
        reconnect_toolset=reconnected.append,
        logger=logger,
        poll_interval=0.5,
        reconnect_grace=30.0,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(sup.run(stop))
    await asyncio.sleep(2)
    print("RCON kick:", srv.rcon(f"kick {KICKED} supervisor check"))

    paused_only_kicked = False
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        cleared = [b for b, ev in sup.gates.items() if not ev.is_set()]
        if cleared:
            paused_only_kicked = cleared == [KICKED]
            print("paused:", cleared)
            break
        await asyncio.sleep(0.2)
    while time.monotonic() < deadline and not sup.gates[KICKED].is_set():
        await asyncio.sleep(0.5)
    resumed = sup.gates[KICKED].is_set()
    stop.set()
    await task
    logger.close()

    recs = [
        r
        for r in map(json.loads, (run_dir / "run.jsonl").read_text().splitlines())
        if r.get("type") == "recovery"
    ]
    print("recovery records:", recs)
    assert paused_only_kicked, "expected exactly the kicked bot to pause"
    assert resumed, "kicked bot did not resume"
    assert reconnected == [KICKED], f"toolset reconnects: {reconnected}"
    assert recs and recs[0]["player"] == KICKED, "no recovery record for kicked bot"


def main() -> int:
    server_dir = Path("server")
    reset_world(Path(f"worlds/seed-{SEED}.tar"), server_dir)
    with (
        tempfile.TemporaryDirectory(prefix="mcteam-live-") as tmp,
        ServerManager(server_dir) as srv,
        HostManager(server_dir / "mine-ai-mcp", Path(tmp), startup_timeout=60.0) as hosts,
    ):
        asyncio.run(check(srv, hosts, server_dir / "logs" / "latest.log", Path(tmp) / "run"))
    check_no_orphans()
    print("Supervisor kick check passed.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"FAIL: {exc!r}", file=sys.stderr)
        raise SystemExit(1) from exc
