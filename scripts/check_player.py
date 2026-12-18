"""Issue #7 live verification script for tasks 3.2 and 3.7 (plus manual 3.5 / 3.8 checks).

Resets `server/` from `worlds/seed-97996358.tar`, starts the vanilla Minecraft server
and Portal-Nether's `mine-ai-mcp` host, then verifies:
  - 3.2: `make_mcp_toolset` lists only Portal-Nether's role tools
  - 3.7: one Portal-Nether `PlayerLoop` collects at least 3 logs in a short in-game run

During the run, inspect `run.jsonl` for `pending` -> `wait_for_action` -> `settled`
(task 3.5) and send a chat message as a human player/spectator to confirm `filtered: true`
and prompt exclusion (task 3.8).

Needs `.env` (Lehmus credentials), University network/VPN, `bun`, and `prepare-world`.

    uv run python scripts/check_player.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any, cast

from google.adk.models.lite_llm import LiteLlm
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams

from mcteam.config import load_env
from mcteam.guards import make_player_guards
from mcteam.log import RunLogger
from mcteam.notes import TeamNotes, make_note_tools
from mcteam.player import (
    MCP_HTTP_TIMEOUT_S,
    AsyncActionWrapper,
    PlayerLoop,
    _unwrap_tool_payload,
    create_player_agent,
    make_mcp_toolset,
)
from mcteam.roles import Role, load_roles
from mcteam.runtime import HostManager, ServerManager, check_no_orphans
from mcteam.world import SEED, offline_uuid, reset_world

LOG_SUFFIX = "_log"
TARGET_LOGS = 3
MAX_TURNS = 20


def _count_mined_logs(world_dir: Path, bot_name: str, srv: ServerManager) -> int:
    """Flush world stats via RCON save-all and sum mined `*_log` blocks."""
    srv.rcon("save-all")
    stat_path = world_dir / "stats" / f"{offline_uuid(bot_name)}.json"
    if not stat_path.exists():
        return 0
    data = json.loads(stat_path.read_text(encoding="utf-8"))
    mined = (data.get("stats") or {}).get("minecraft:mined") or {}
    return sum(int(count) for block, count in mined.items() if str(block).endswith(LOG_SUFFIX))


def _count_logs(status: Any) -> int:
    """Count total log items in an unwrapped `view_status` payload."""
    if not isinstance(status, dict):
        return 0
    inv = status.get("inventory")
    if isinstance(inv, dict):
        items = inv.get("items", [])
    elif isinstance(inv, list):
        items = inv
    else:
        items = []
    total = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", ""))
        if name.endswith(LOG_SUFFIX):
            total += int(item.get("count", 0))
    return total


async def _verify_live_player(
    role: Role,
    env: dict[str, str],
    log_path: Path,
    srv: ServerManager,
) -> int:
    url = f"http://127.0.0.1:{role.port}/mcp"
    player_toolset = make_mcp_toolset(role, url)
    observer_toolset = McpToolset(
        connection_params=StreamableHTTPConnectionParams(url=url, timeout=MCP_HTTP_TIMEOUT_S),
        tool_filter=["read_recent_events", "view_status"],
    )

    try:
        # Task 3.2: verify player toolset exposes only the role's allowed tools.
        player_tools = await player_toolset.get_tools()
        exposed_names = {t.name for t in player_tools}
        extra = exposed_names - role.tools
        if extra:
            raise RuntimeError(f"Task 3.2 FAIL: unexpected tools exposed to {role.role}: {sorted(extra)}")
        if not exposed_names:
            raise RuntimeError(f"Task 3.2 FAIL: no tools exposed to {role.role}")
        print(f"Task 3.2 PASS: {role.bot} exposes {len(exposed_names)} role tools (subset of role.tools).")

        observer_tools = {t.name: t for t in await observer_toolset.get_tools()}
        read_events_tool = observer_tools["read_recent_events"]
        view_status_tool = observer_tools["view_status"]

        async def call_read_events(**kwargs: Any) -> Any:
            return await read_events_tool.run_async(args=kwargs, tool_context=cast(Any, None))

        async def call_view_status(**kwargs: Any) -> Any:
            return await view_status_tool.run_async(args=kwargs, tool_context=cast(Any, None))

        model = LiteLlm(
            model=f"openai/{env['MODEL']}",
            api_base=env["LEHMUS_BASE_URL"],
            api_key=env["LEHMUS_API_KEY"],
            temperature=0.2,
            timeout=60,
        )

        with RunLogger(
            log_path,
            secrets=[env["LEHMUS_API_KEY"], env.get("RCON_PASSWORD", "")],
        ) as logger:
            guards = make_player_guards(role, logger)
            wrapper = AsyncActionWrapper()
            notes = TeamNotes()
            agent = create_player_agent(
                role=role,
                model=model,
                tools=[player_toolset, *make_note_tools(notes, role.bot, logger)],
                guards=guards,
                async_wrapper=wrapper,
            )
            stop_event = asyncio.Event()
            status_cache: dict[str, dict[str, Any]] = {}
            loop = PlayerLoop(
                role=role,
                agent=agent,
                read_recent_events=call_read_events,
                view_status=call_view_status,
                status_cache=status_cache,
                stop_event=stop_event,
                logger=logger,
            )

            log_count = 0
            saw_filtered_prompt_absent = False
            for turn in range(1, MAX_TURNS + 1):
                if turn == 2:
                    srv.rcon("say human_test_chat_line")
                await loop.run_turn(turn)
                if turn >= 2 and all("human_test_chat_line" not in line for line in loop.latest_chat):
                    saw_filtered_prompt_absent = True
                cached = status_cache.get(role.bot, {}).get("status")
                if cached is None:
                    raw_status = await call_view_status(response_format="json", rationale="check_player: count logs")
                    cached = _unwrap_tool_payload(raw_status)
                log_count = max(
                    _count_logs(cached),
                    _count_mined_logs(Path("server/world"), role.bot, srv),
                )
                print(f"Turn {turn}/{MAX_TURNS}: logs={log_count}")
                if log_count >= TARGET_LOGS:
                    stop_event.set()
                    break

            if log_count < TARGET_LOGS:
                raise RuntimeError(f"Task 3.7 FAIL: collected {log_count} logs in {MAX_TURNS} turns (need {TARGET_LOGS})")
            print(f"Task 3.7 PASS: {role.bot} collected {log_count} logs.")

            records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            tool_calls = [r for r in records if r.get("type") == "tool_call"]
            tool_results = [r for r in records if r.get("type") == "tool_result"]
            filtered_recs = [r for r in records if r.get("filtered") is True]
            saw_wait = any(r.get("tool") == "wait_for_action" for r in tool_calls)
            states = [str((r.get("result") or {}).get("state", "")) for r in tool_results if isinstance(r.get("result"), dict)]
            # 3.5 stays a manual check: a short run may never go pending, so a hard
            # assertion would fail for reasons unrelated to the wrapper.
            print(
                f"Task 3.5 MANUAL: tool_calls={len(tool_calls)}, wait_for_action={saw_wait}, states={states}"
            )
            # A line that never arrived is also absent from the prompt, so absence alone
            # proves nothing: require the filtered log record as well.
            if not filtered_recs:
                raise RuntimeError("Task 3.8 FAIL: no 'filtered: true' record in the run log")
            if not saw_filtered_prompt_absent:
                raise RuntimeError("Task 3.8 FAIL: the injected chat line reached the player's chat context")
            print(f"Task 3.8 PASS: {len(filtered_recs)} filtered record(s); injected line absent from chat context.")
            return log_count
    finally:
        await player_toolset.close()
        await observer_toolset.close()


def main() -> int:
    env = load_env(Path(".env"))
    roles = load_roles()
    gatherer = next(r for r in roles if r.role == "Portal-Nether")

    server_dir = Path("server")
    archive = Path(f"worlds/seed-{SEED}.tar")
    reset_world(archive, server_dir)

    with (
        tempfile.TemporaryDirectory(prefix="mcteam-player-live-") as tmp,
        ServerManager(server_dir) as _srv,
    ):
        hosts = HostManager(server_dir / "mine-ai-mcp", Path(tmp), startup_timeout=60.0)
        hosts.start(bots=[(gatherer.bot, gatherer.port)])
        try:
            log_path = Path(tmp) / "run.jsonl"
            asyncio.run(_verify_live_player(gatherer, env, log_path, _srv))
            print(f"Run log written to {log_path} (inside temporary dir).")
        finally:
            hosts.stop()

    check_no_orphans()
    print("Automated checks passed (3.2, 3.7, 3.8). Task 3.5 needs manual review of the output above.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        traceback.print_exc()
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
