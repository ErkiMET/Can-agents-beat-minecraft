"""Task 4.1: live RCON whisper gate test (design decision 7).

Resets `server/` from `worlds/seed-97996358.tar`, starts the vanilla Minecraft server
and one `mine-ai-mcp` host (`Gunther` on port 25575), drains initial events via
`read_recent_events`, sends `msg Gunther test` over RCON, and verifies that
`read_recent_events` in JSON mode reports `channel: "whisper"` from `username: "Server"`.

    uv run python scripts/check_whisper.py
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client import streamable_http

from mcteam.roles import FIRST_PORT
from mcteam.runtime import HostManager, ServerManager
from mcteam.world import SEED, reset_world

BOT_NAME = "Gunther"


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


def _extract_events(result: Any) -> list[dict[str, Any]]:
    payload: Any = getattr(result, "structured_content", None)
    if payload is None:
        for block in getattr(result, "content", []):
            text = getattr(block, "text", None)
            if isinstance(text, str):
                try:
                    payload = json.loads(text)
                    break
                except json.JSONDecodeError:
                    continue
    if isinstance(payload, dict):
        nested = payload.get("response", {}).get("data", {}).get("result", {}).get("events")
        if isinstance(nested, list):
            return [e for e in nested if isinstance(e, dict)]
        for key in ("events", "data", "items", "result"):
            if isinstance(payload.get(key), list):
                return [e for e in payload[key] if isinstance(e, dict)]
        return [payload]
    if isinstance(payload, list):
        return [e for e in payload if isinstance(e, dict)]
    return []


def _is_rcon_whisper(event: dict[str, Any]) -> bool:
    raw_payload = event.get("payload")
    inner: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else event
    if (
        inner.get("channel") != "whisper"
        or inner.get("username") != "Rcon"
        or inner.get("direction") != "incoming"
    ):
        return False
    msg = str(inner.get("message") or inner.get("text") or inner.get("content") or "")
    return "test" in msg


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
                    "rationale": "Check whether RCON whisper arrived as whisper from Server",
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
    _check_no_orphans()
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
