"""Tasks 1.3 and 1.5: check Qwen on Lehmus through ADK + LiteLLM (design decisions 1 and 5).

Runs one plain chat call, one tool call, and 10 tool calls that must fill a required
`rationale`. Then one agent with an `McpToolset` calls `view_status` on a live
mine-ai-mcp host (MCP_URL, default port 25575) and must report the bot's position.
Exits non-zero if any check fails. Needs the University network or VPN.

    uv run python scripts/check_lehmus.py         # all checks
    uv run python scripts/check_lehmus.py mcp     # only the live host check
"""

import asyncio
import json
import os
import re
import sys
import urllib.request
from typing import Any, cast

TRIALS = 10
NEEDED = 9


def sensible_rationale(r) -> bool:
    """One line of 1-200 chars with at least three words, as decision 5 requires."""
    if not isinstance(r, str):
        return False
    r = r.strip()
    return 0 < len(r) <= 200 and "\n" not in r and len(r.split()) >= 3


def move_to(x: int, z: int, rationale: str) -> dict:
    """Walk the bot to block (x, z).

    Args:
        x: target x coordinate.
        z: target z coordinate.
        rationale: one sentence saying why this move advances the current goal.
    """
    return {"ok": True, "position": {"x": x, "z": z}}


async def ask(agent, text: str) -> tuple[str, list]:
    """Send one message in a fresh session; return (final text, function calls)."""
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    runner = InMemoryRunner(agent=agent, app_name="check_lehmus")
    session = await runner.session_service.create_session(app_name="check_lehmus", user_id="check")
    reply, calls = "", []
    msg = types.Content(role="user", parts=[types.Part(text=text)])
    async for event in runner.run_async(user_id="check", session_id=session.id, new_message=msg):
        calls += event.get_function_calls()
        if event.is_final_response() and event.content and event.content.parts:
            reply += "".join(p.text or "" for p in event.content.parts)
    return reply.strip(), calls


def mentions_position(reply: str, pos: dict) -> bool:
    """True if the reply names numbers within one block of the bot's x and z."""
    nums = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", reply)]
    return all(any(abs(n - pos[k]) <= 1 for n in nums) for k in ("x", "z"))


async def check_mcp(model) -> bool:
    """Task 1.5: an agent calls view_status through McpToolset and reports the position."""
    from google.adk.agents import Agent
    from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
    from mcp.client import streamable_http

    # The host's tools/list is over the SDK's 1 MB SSE event limit, and ADK cannot pass the setting.
    # shortcut: patches the SDK default, move into the player toolset factory in task 3.2.
    cast(Any, streamable_http.streamable_http_client).__wrapped__.__kwdefaults__["max_sse_event_size"] = None
    url = os.environ.get("MCP_URL", "http://127.0.0.1:25575/mcp")
    def read_position():
        with urllib.request.urlopen(url.removesuffix("/mcp") + "/health", timeout=5) as r:
            return json.load(r)["minecraft"]["position"]

    pos = await asyncio.to_thread(read_position)
    seen = []  # what ADK hands the model as the tool result

    def capture(tool, args, tool_context, tool_response):
        seen.append(tool_response)

    toolset = McpToolset(
        connection_params=StreamableHTTPConnectionParams(url=url, timeout=30),
        tool_filter=["view_status"],
    )
    agent = Agent(
        name="observer", model=model, tools=[toolset], after_tool_callback=capture,
        instruction='Call view_status once with response_format "json" and a rationale, '
                    "then answer with the bot's x, y and z position.",
    )
    try:
        reply, calls = await ask(agent, "Where is the bot right now?")
    finally:
        await toolset.close()
    print(f"view_status args: {calls[0].args if calls else None}")
    print(f"tool result keys as ADK passes them: {list(seen[0]) if seen else None}")
    print(f"tool result (first 300 chars): {json.dumps(seen[0])[:300] if seen else None}")
    print(f"agent answer: {reply[:200]!r}  (health says {pos})")
    return bool(calls) and calls[0].name == "view_status" and mentions_position(reply, pos)


async def main() -> int:
    from dotenv import load_dotenv
    from google.adk.agents import Agent
    from google.adk.models.lite_llm import LiteLlm

    load_dotenv()
    missing = [k for k in ("LEHMUS_API_KEY", "LEHMUS_BASE_URL", "MODEL") if not os.environ.get(k)]
    if missing:
        print(f"missing in .env: {', '.join(missing)}")
        return 2
    model = LiteLlm(
        model=f"openai/{os.environ['MODEL']}",
        api_base=os.environ["LEHMUS_BASE_URL"],
        api_key=os.environ["LEHMUS_API_KEY"],
        temperature=0.2,
        timeout=60,  # fail fast off VPN instead of hanging
    )
    if sys.argv[1:] == ["mcp"]:
        ok = await check_mcp(model)
        print("PASS" if ok else "FAIL")
        return 0 if ok else 1
    ok = True

    chat = Agent(name="chat", model=model, instruction="Answer briefly.")
    reply, _ = await ask(chat, "Reply with the single word: pong")
    print(f"plain chat: {reply[:80]!r}")
    ok &= bool(reply)

    walker = Agent(
        name="walker", model=model, tools=[move_to],
        instruction="You control a Minecraft bot. Use move_to to move. Always fill in rationale.",
    )
    good = 0
    for i in range(TRIALS):
        _, calls = await ask(walker, f"Walk to x={10 + i}, z=-4 to collect the wood there.")
        args = calls[0].args if calls else {}
        fine = bool(calls) and calls[0].name == "move_to" and sensible_rationale(args.get("rationale"))
        good += fine
        print(f"tool call {i + 1}: {'ok ' if fine else 'BAD'} {args}")
    print(f"tool calls with a sensible rationale: {good}/{TRIALS} (need {NEEDED})")
    ok &= good >= NEEDED
    ok &= await check_mcp(model)

    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
