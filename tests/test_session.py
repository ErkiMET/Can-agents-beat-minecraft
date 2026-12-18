"""Tests for the deep BotSession module (McpBotSession, FakeBotSession, and status forwarding)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Self

import pytest

from mcteam import session as session_mod
from mcteam.ladder import LadderTracker
from mcteam.roles import COMMON, Role
from mcteam.session import (
    FakeBotSession,
    McpBotSession,
    _extract_mcp_payload,
    create_bot_session,
    feed_status_to_ladder,
)


def _sample_role(tools: frozenset[str] = COMMON) -> Role:
    return Role(
        role="Gatherer",
        bot="Gunther",
        port=25575,
        tools=tools,
        instructions="Gather wood and food.",
    )


def test_extract_mcp_payload_variants() -> None:
    assert _extract_mcp_payload(SimpleNamespace(structured_content={"ok": True}, content=())) == {
        "structuredContent": {"ok": True}
    }
    assert _extract_mcp_payload(
        SimpleNamespace(structured_content=None, content=[SimpleNamespace(text='{"a": 1}')])
    ) == {"a": 1}
    assert _extract_mcp_payload(
        SimpleNamespace(structured_content=None, content=[SimpleNamespace(text="[1, 2]")])
    ) == {"result": [1, 2]}
    assert _extract_mcp_payload(
        SimpleNamespace(structured_content=None, content=[SimpleNamespace(text="plain text")])
    ) == {"result": "plain text"}
    assert _extract_mcp_payload(SimpleNamespace(structured_content=None, content=[])) == {}


def test_mcp_bot_session_same_task_close_and_idempotent_teardown(monkeypatch: pytest.MonkeyPatch) -> None:
    enter_exit_tasks: list[asyncio.Task[Any] | None] = []
    calls: list[tuple[str, dict[str, Any]]] = []

    @asynccontextmanager
    async def fake_http_client(_url: str, **_kwargs: Any):
        enter_exit_tasks.append(asyncio.current_task())
        try:
            yield (object(), object())
        finally:
            enter_exit_tasks.append(asyncio.current_task())

    class FakeClientSession:
        def __init__(self, _r: Any, _w: Any) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

        async def initialize(self) -> None:
            pass

        async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
            calls.append((name, args))
            return SimpleNamespace(structured_content={"tool": name}, content=())

    class FakeToolset:
        def __init__(self) -> None:
            self.tool_filter = ["view_status"]
            self.close_calls = 0

        async def close(self) -> None:
            self.close_calls += 1

    monkeypatch.setattr(session_mod.streamable_http, "streamable_http_client", fake_http_client)
    monkeypatch.setattr(session_mod, "ClientSession", FakeClientSession)

    toolset = FakeToolset()
    bot_session = McpBotSession(
        _sample_role(),
        "http://127.0.0.1:25575/mcp",
        toolset_factory=lambda _r, _u: toolset,
    )

    async def _run() -> None:
        ev = await asyncio.create_task(bot_session.read_recent_events())
        st = await asyncio.create_task(bot_session.view_status())
        assert ev == {"structuredContent": {"tool": "read_recent_events"}}
        assert st == {"structuredContent": {"tool": "view_status"}}
        assert bot_session.drain_outgoing_chat() == []
        await bot_session.close()
        await bot_session.close()

    asyncio.run(_run())

    assert len(enter_exit_tasks) == 2
    assert enter_exit_tasks[0] is not None
    assert enter_exit_tasks[0] is enter_exit_tasks[1]
    assert toolset.close_calls == 1
    assert [name for name, _ in calls] == ["read_recent_events", "view_status"]


def test_mcp_bot_session_reconnect_swaps_toolset_and_preserves_note_tools() -> None:
    created: list[Any] = []
    closed_ids: list[int] = []
    observer_reconnects = 0

    class StubObserver:
        async def find_blocks(self, block_names: list[str], *, rationale: str = "") -> dict[str, Any]:
            return {}

        async def eat_food(self, food_name: str, *, rationale: str = "") -> dict[str, Any]:
            return {}

        async def read_recent_events(self, *, response_format: str = "json", rationale: str = "") -> dict[str, Any]:
            return {}

        async def view_status(self, *, response_format: str = "json", rationale: str = "") -> dict[str, Any]:
            return {}

        async def wait_for_action(
            self, action_id: str, *, timeout_ms: int = 5_000, response_format: str = "json", rationale: str = ""
        ) -> dict[str, Any]:
            return {"state": "settled", "actionId": action_id}

        async def drop_item(
            self, items: list[dict[str, Any]], *, wait_timeout_ms: int = 15_000, response_format: str = "json", rationale: str = ""
        ) -> dict[str, Any]:
            return {"state": "settled", "dropped": items}

        async def reconnect(self) -> None:
            nonlocal observer_reconnects
            observer_reconnects += 1

        async def close(self) -> None:
            pass

    class StubToolset:
        def __init__(self, idx: int, *, fail_close: bool = False) -> None:
            self.idx = idx
            self.tool_filter = ["view_status"]
            self.fail_close = fail_close

        async def close(self) -> None:
            closed_ids.append(self.idx)
            if self.fail_close:
                raise RuntimeError("stale session")

    def factory(_role: Role, _url: str) -> StubToolset:
        ts = StubToolset(len(created) + 1, fail_close=(len(created) == 0))
        created.append(ts)
        return ts

    def note_save() -> None:
        pass

    def note_read() -> None:
        pass

    bot_session = McpBotSession(
        _sample_role(),
        toolset_factory=factory,
        observer_factory=lambda _u: StubObserver(),
    )
    fake_agent: Any = SimpleNamespace(tools=[*bot_session.game_tools, note_save, note_read])

    assert bot_session.game_tools == [created[0]]

    asyncio.run(bot_session.reconnect(fake_agent))
    assert observer_reconnects == 1
    assert closed_ids == [1]
    assert bot_session.game_tools == [created[1]]
    assert fake_agent.tools == [created[1], note_save, note_read]

    # Reconnect without an agent still refreshes game_tools cleanly.
    asyncio.run(bot_session.reconnect())
    assert observer_reconnects == 2
    assert closed_ids == [1, 2]
    assert bot_session.game_tools == [created[2]]


def test_mcp_bot_session_concurrent_reconnect_and_close_never_leaks_toolsets() -> None:
    async def _run_reconnect_then_close() -> None:
        closing_started = asyncio.Event()
        release_close = asyncio.Event()
        created: list[Any] = []
        closed_ids: list[int] = []

        class SlowStubToolset:
            def __init__(self, idx: int) -> None:
                self.idx = idx
                self.tool_filter = ["view_status"]

            async def close(self) -> None:
                if self.idx == 1:
                    closing_started.set()
                    await release_close.wait()
                closed_ids.append(self.idx)

        class StubObserver:
            async def find_blocks(self, block_names: list[str], *, rationale: str = "") -> dict[str, Any]:
                return {}

            async def eat_food(self, food_name: str, *, rationale: str = "") -> dict[str, Any]:
                return {}

            async def read_recent_events(self, *, response_format: str = "json", rationale: str = "") -> dict[str, Any]:
                return {}

            async def view_status(self, *, response_format: str = "json", rationale: str = "") -> dict[str, Any]:
                return {}

            async def wait_for_action(
                self, action_id: str, *, timeout_ms: int = 5_000, response_format: str = "json", rationale: str = ""
            ) -> dict[str, Any]:
                return {"state": "settled", "actionId": action_id}

            async def drop_item(
                self, items: list[dict[str, Any]], *, wait_timeout_ms: int = 15_000, response_format: str = "json", rationale: str = ""
            ) -> dict[str, Any]:
                return {"state": "settled", "dropped": items}

            async def reconnect(self) -> None:
                pass

            async def close(self) -> None:
                pass

        def factory(_role: Role, _url: str) -> SlowStubToolset:
            ts = SlowStubToolset(len(created) + 1)
            created.append(ts)
            return ts

        sess = McpBotSession(_sample_role(), toolset_factory=factory, observer_factory=lambda _u: StubObserver())
        reconnect_task = asyncio.create_task(sess.reconnect())
        await closing_started.wait()
        close_task = asyncio.create_task(sess.close())
        await asyncio.sleep(0)
        release_close.set()
        await asyncio.gather(reconnect_task, close_task)

        # Toolset 1 closed by reconnect, toolset 2 closed by the serialized close() — zero leaks.
        assert len(created) == 2
        assert closed_ids == [1, 2]

    async def _run_close_then_reconnect() -> None:
        closing_started = asyncio.Event()
        release_close = asyncio.Event()
        created: list[Any] = []
        closed_ids: list[int] = []

        class SlowStubToolset:
            def __init__(self, idx: int) -> None:
                self.idx = idx
                self.tool_filter = ["view_status"]

            async def close(self) -> None:
                closing_started.set()
                await release_close.wait()
                closed_ids.append(self.idx)

        class StubObserver:
            async def find_blocks(self, block_names: list[str], *, rationale: str = "") -> dict[str, Any]:
                return {}

            async def eat_food(self, food_name: str, *, rationale: str = "") -> dict[str, Any]:
                return {}

            async def read_recent_events(self, *, response_format: str = "json", rationale: str = "") -> dict[str, Any]:
                return {}

            async def view_status(self, *, response_format: str = "json", rationale: str = "") -> dict[str, Any]:
                return {}

            async def wait_for_action(
                self, action_id: str, *, timeout_ms: int = 5_000, response_format: str = "json", rationale: str = ""
            ) -> dict[str, Any]:
                return {"state": "settled", "actionId": action_id}

            async def drop_item(
                self, items: list[dict[str, Any]], *, wait_timeout_ms: int = 15_000, response_format: str = "json", rationale: str = ""
            ) -> dict[str, Any]:
                return {"state": "settled", "dropped": items}

            async def reconnect(self) -> None:
                pass

            async def close(self) -> None:
                pass

        def factory(_role: Role, _url: str) -> SlowStubToolset:
            ts = SlowStubToolset(len(created) + 1)
            created.append(ts)
            return ts

        sess = McpBotSession(_sample_role(), toolset_factory=factory, observer_factory=lambda _u: StubObserver())
        close_task = asyncio.create_task(sess.close())
        await closing_started.wait()
        reconnect_task = asyncio.create_task(sess.reconnect())
        await asyncio.sleep(0)
        release_close.set()
        await asyncio.gather(close_task, reconnect_task)

        # Once closed, queued reconnect must not allocate a fresh leaked toolset.
        assert len(created) == 1
        assert closed_ids == [1]

    asyncio.run(_run_reconnect_then_close())
    asyncio.run(_run_close_then_reconnect())


def test_fake_bot_session_cursor_status_chat_and_lifecycle() -> None:
    role = _sample_role()
    bot_session = FakeBotSession(role)

    async def _run() -> None:
        first = await bot_session.read_recent_events()
        first_events = first["result"]["events"]
        assert len(first_events) == 2
        assert {e["payload"]["username"] for e in first_events} == {"SpectatorHuman", "Rcon"}

        second = await bot_session.read_recent_events()
        assert second["result"]["events"] == []

        bot_session.state["events"].append(
            {
                "type": "player_message",
                "payload": {
                    "channel": "chat",
                    "username": "WillSmith",
                    "message": "Iron ready",
                    "direction": "incoming",
                },
            }
        )
        third = await bot_session.read_recent_events()
        assert len(third["result"]["events"]) == 1
        assert third["result"]["events"][0]["payload"]["message"] == "Iron ready"

        status = await bot_session.view_status()
        sit = status["result"]["situation"]
        assert sit["vitals"]["health"] == 20
        assert sit["dimension"] == "overworld"

        send_msg = next(t for t in bot_session.game_tools if t.__name__ == "send_message")
        send_msg(message="Wood gathered", rationale="Update teammates")
        assert bot_session.drain_outgoing_chat() == ["Wood gathered"]
        assert bot_session.drain_outgoing_chat() == []

        await bot_session.reconnect()
        assert bot_session.reconnect_count == 1
        await bot_session.close()
        assert bot_session.closed is True

    asyncio.run(_run())


def test_fake_bot_session_works_without_view_status_tool_and_factory_selects_adapter() -> None:
    minimal_role = _sample_role(tools=frozenset({"collect_block"}))
    fake_sess = create_bot_session(minimal_role, use_fake=True, fake_state={"health": 14, "food": 12})
    assert isinstance(fake_sess, FakeBotSession)

    async def _check() -> None:
        st = await fake_sess.view_status()
        assert st["result"]["situation"]["vitals"] == {"health": 14, "food": 12}

    asyncio.run(_check())


def test_feed_status_to_ladder_records_position_and_inventory() -> None:
    ladder = LadderTracker()
    feed_status_to_ladder(ladder, "Fireboy", "not-a-dict")
    assert ladder.highest_step == 0

    feed_status_to_ladder(
        ladder,
        "Fireboy",
        {
            "situation": {
                "dimension": "the_nether",
                "position": {"x": 10.5, "y": 64.0, "z": -4.2},
                "inventory": {
                    "stacks": [
                        {"name": "minecraft:bucket", "count": 1},
                        {"name": "minecraft:ender_pearl", "count": 2},
                    ]
                },
            }
        },
    )
    assert 3 in ladder.reached  # bucket
    assert 5 in ladder.reached  # nether portal (via dimension)
    assert 8 in ladder.reached  # ender pearls

    # Also supports full MCP structuredContent envelopes via context.extract_status_snapshot.
    feed_status_to_ladder(
        ladder,
        "Fireboy",
        {
            "structuredContent": {
                "response": {
                    "format": "json",
                    "data": {
                        "result": {
                            "situation": {
                                "dimension": "the_end",
                                "position": {"x": 0.0, "y": 64.0, "z": 0.0},
                                "inventory": {"stacks": [{"name": "minecraft:ender_eye", "count": 4}]},
                            }
                        }
                    },
                }
            }
        },
    )
    assert 9 in ladder.reached  # eyes of ender
    assert 11 in ladder.reached  # the End
