"""Task 4.1: live RCON whisper gate test (design decision 7).

Resets `server/` from `worlds/seed-97996358.tar`, starts the vanilla Minecraft server
and one `mine-ai-mcp` host (the Portal-Nether bot on the first port), drains initial events via
`read_recent_events`, sends `msg <bot> test` over RCON, and verifies that
`read_recent_events` in JSON mode reports `channel: "whisper"` from `username: "Rcon"`.

    uv run python scripts/check_whisper.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client import streamable_http

from mcteam.roles import BOTS, FIRST_PORT
from mcteam.runtime import HostManager, ServerManager, check_no_orphans
from mcteam.world import SEED, reset_world

BOT_NAME = BOTS["Portal-Nether"]


def _extract_events(result: Any) -> list[dict[str, Any]]:
    """Events from a JSON-mode `read_recent_events` result (shape recorded in design decision 7)."""
    payload: Any = getattr(result, "structured_content", None)
    if payload is None:
        payload = json.loads(next(b.text for b in result.content if isinstance(getattr(b, "text", None), str)))
    return payload["response"]["data"]["result"]["events"]


def _is_rcon_whisper(event: dict[str, Any]) -> bool:
    return (
        event.get("channel") == "whisper"
        and event.get("username") == "Rcon"
        and event.get("direction") == "incoming"
        and event.get("message") == "test"
    )


async def _run_mcp_check(srv: ServerManager) -> tuple[bool, list[dict[str, Any]]]:
    url = f"http://127.0.0.1:{FIRST_PORT}/mcp"
    async with (
        streamable_http.streamable_http_client(url, max_sse_event_size=None) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        await session.call_tool(
            "read_recent_events",
            {
                "response_format": "json",
                "rationale": "Drain initial events before RCON whisper gate test",
            },
        )
        rcon_out = srv.rcon(f"msg {BOT_NAME} test")
        print(f"RCON msg output: {rcon_out!r}")

        collected: list[dict[str, Any]] = []
        raw_payloads: list[Any] = []
        for _ in range(5):
            await asyncio.sleep(1.0)
            res = await session.call_tool(
                "read_recent_events",
                {
                    "response_format": "json",
                    "rationale": "Check whether RCON whisper arrived as whisper from Rcon",
                },
            )
            raw_payloads.append({
                "is_error": getattr(res, "is_error", None),
                "structured_content": getattr(res, "structured_content", None),
                "content": [getattr(b, "text", str(b)) for b in getattr(res, "content", [])],
            })
            events = _extract_events(res)
            collected.extend(events)
            for event in events:
                if _is_rcon_whisper(event):
                    return True, collected
        print(f"Raw structured_content responses (truncated): {json.dumps(raw_payloads)[:1000]}")
        return False, collected


def main() -> int:
    server_dir = Path("server")
    archive = Path(f"worlds/seed-{SEED}.tar")
    reset_world(archive, server_dir)

    with (
        tempfile.TemporaryDirectory(prefix="mcteam-whisper-") as tmp,
        ServerManager(server_dir) as srv,
    ):
        hm = HostManager(server_dir / "mine-ai-mcp", Path(tmp), startup_timeout=60.0)
        hm.start([(BOT_NAME, FIRST_PORT)])
        try:
            passed, events = asyncio.run(_run_mcp_check(srv))
        finally:
            hm.stop()

    print(f"Observed events after RCON msg: {json.dumps(events, indent=2)}")
    check_no_orphans()
    if passed:
        print("PASS: RCON msg arrived as channel='whisper' from username='Rcon'.")
        return 0
    print("FAIL: Expected whisper from Rcon not found in read_recent_events.")
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        traceback.print_exception(exc, file=sys.stderr)
        raise SystemExit(1) from exc
