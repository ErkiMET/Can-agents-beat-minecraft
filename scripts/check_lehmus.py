"""Task 1.3: check Qwen on Lehmus through ADK + LiteLLM (design decisions 1 and 5).

Runs one plain chat call, one tool call, and 10 tool calls that must fill a required
`rationale`. Exits non-zero if any check fails. Needs the University network or VPN.

    uv run python scripts/check_lehmus.py
"""

import asyncio
import os
import sys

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

    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
