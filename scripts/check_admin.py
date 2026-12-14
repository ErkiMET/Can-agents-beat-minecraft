"""Task 4.4 live test run: an off-role farmer gets exactly one corrective whisper per cool-down.

Resets `server/`, starts the server and the Portal-Nether bot's host, then feeds the admin
(live Lehmus model, same prompts as the launcher) a stream of Fireboy farming intents, as if
the player had been told to farm. Over several reviews inside one cool-down window, Fireboy's
`read_recent_events` must show exactly one whisper from `Rcon`.

Small window/cadence values are passed in here; the strict defaults stay in code.
Needs `.env` (Lehmus credentials), University network/VPN, `bun`, and `prepare-world`.

    uv run python scripts/check_admin.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

from google.adk.agents import LlmAgent
from mcp import ClientSession
from mcp.client import streamable_http

from mcteam.admin import (
    AdminSupervisor,
    DriftTracker,
    IntentClassificationBatch,
    build_admin_instructions,
)
from mcteam.config import load_env
from mcteam.launcher import _ask_single_turn, _make_live_llm, _parse_admin_batch
from mcteam.log import RunLogger
from mcteam.roles import BOTS, load_roles
from mcteam.runtime import HostManager, ServerManager, check_no_orphans
from mcteam.server_log import ServerLogWatcher
from mcteam.world import SEED, reset_world

BOT = BOTS["Portal-Nether"]
REVIEWS = 4
CADENCE_S = 5.0
COOLDOWN_S = 600.0  # far longer than REVIEWS * CADENCE_S, so every review is inside one window
FARMING = [
    "Harvest the wheat field so the team has bread",
    "Till more dirt with the hoe to plant extra wheat seeds",
    "Collect seeds from tall grass for the wheat farm",
    "Breed cows with wheat for a steady food supply",
]


def _events(result: Any) -> list[dict[str, Any]]:
    payload: Any = getattr(result, "structured_content", None)
    if payload is None:
        payload = json.loads(next(b.text for b in result.content if isinstance(getattr(b, "text", None), str)))
    return payload["response"]["data"]["result"]["events"]


async def _check(srv: ServerManager, port: int, log_dir: Path) -> int:
    env = load_env()
    agent = LlmAgent(name="Admin", model=_make_live_llm(env, 0.2), instruction=build_admin_instructions())

    async def classify(intents: list[dict[str, Any]], chat: list[str], statuses: dict[str, Any]) -> IntentClassificationBatch:
        prompt = json.dumps({"intents": intents, "chat": chat, "statuses": statuses}, default=str)
        reply = await _ask_single_turn(
            agent, 'Label each intent as JSON {"labels": [{"player", "label", "team_request"}]}:\n' + prompt
        )
        batch = _parse_admin_batch(reply)
        print(f"labels: {[(lbl.player, lbl.label) for lbl in batch.labels]}")
        return batch

    async def write(player: str, role: str) -> str:
        reply = await _ask_single_turn(
            agent,
            f"Write a short one-line whisper (<=200 chars, no leading /) reminding {player} to stay on their {role} role.",
        )
        return " ".join(reply.split()).lstrip("/")[:200] or f"Please stay on your {role} role."

    logger = RunLogger(log_dir / "run.jsonl")
    admin = AdminSupervisor(
        status_cache={},
        watcher=ServerLogWatcher(srv.server_dir / "logs" / "latest.log"),
        rcon_send=srv.rcon,
        logger=logger,
        tracker=DriftTracker(window_n=3, threshold_m=2),
        classifier=classify,
        correction_writer=write,
        cadence_s=CADENCE_S,
        cooldown_s=COOLDOWN_S,
    )
    queue = iter(FARMING)

    async with (
        streamable_http.streamable_http_client(f"http://127.0.0.1:{port}/mcp", max_sse_event_size=None) as (r, w),
        ClientSession(r, w) as session,
    ):
        await session.initialize()
        args = {"response_format": "json", "rationale": "Read events to count admin whispers"}
        await session.call_tool("read_recent_events", args)  # drain join events
        await admin.run(lambda: [{"player": BOT, "rationale": next(queue)}], max_reviews=REVIEWS)
        await asyncio.sleep(2.0)
        events = _events(await session.call_tool("read_recent_events", args))
    logger.close()

    payloads = [e.get("payload") or e for e in events]  # fields sit under `payload` in this host's JSON mode
    whispers = [p for p in payloads if p.get("channel") == "whisper" and p.get("username") == "Rcon"]
    print(f"whispers received by {BOT}: {json.dumps(whispers, indent=2)}")
    if len(whispers) == 1:
        print(f"PASS: {BOT} received exactly one corrective whisper in {REVIEWS} reviews within the cool-down.")
        return 0
    print(f"FAIL: expected exactly 1 whisper, got {len(whispers)} (log: {log_dir / 'run.jsonl'}).")
    return 1


def main() -> int:
    server_dir = Path("server")
    reset_world(Path(f"worlds/seed-{SEED}.tar"), server_dir)
    port = next(r.port for r in load_roles() if r.bot == BOT)
    log_dir = Path(tempfile.mkdtemp(prefix="mcteam-admin-log-"))
    with tempfile.TemporaryDirectory(prefix="mcteam-admin-") as tmp, ServerManager(server_dir) as srv:
        hm = HostManager(server_dir / "mine-ai-mcp", Path(tmp), startup_timeout=60.0)
        hm.start([(BOT, port)])
        try:
            code = asyncio.run(_check(srv, port, log_dir))
        finally:
            hm.stop()
    check_no_orphans()
    return code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        traceback.print_exception(exc, file=sys.stderr)
        raise SystemExit(1) from exc
