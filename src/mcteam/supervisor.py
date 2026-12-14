"""Host and bot supervisor for health monitoring, restarts, and MCP session recovery (task 9.5)."""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Callable, Sequence
from typing import Any

from mcteam.log import RunLogger
from mcteam.runtime import HostManager, default_health_check, health_url
from mcteam.server_log import JoinEvent, KickEvent, LeaveEvent, ServerLogWatcher

_SESSION_ERROR_NEEDLE = "missing or invalid session"


def is_session_error(exc: BaseException) -> bool:
    """Return True if exc or any chained/grouped cause mentions a missing or invalid MCP session."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if _SESSION_ERROR_NEEDLE in str(cur).lower():
            return True
        if cur.__cause__ is not None:
            stack.append(cur.__cause__)
        if cur.__context__ is not None:
            stack.append(cur.__context__)
        if isinstance(cur, BaseExceptionGroup):
            stack.extend(cur.exceptions)
    return False


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class BotSupervisor:
    """Monitors host /health and server log events; pauses, restarts, and reconnects per player."""

    def __init__(
        self,
        bots: Sequence[tuple[str, int]],
        host_manager: HostManager,
        log_watcher: ServerLogWatcher | None = None,
        gates: dict[str, asyncio.Event] | None = None,
        reconnect_toolset: Callable[[str], Any] | None = None,
        health_check: Callable[[str], bool] = default_health_check,
        logger: RunLogger | None = None,
        poll_interval: float = 1.0,
        reconnect_grace: float = 10.0,
    ) -> None:
        self.bots = list(bots)
        self._bot_ports = dict(self.bots)
        self.host_manager = host_manager
        self.log_watcher = log_watcher
        self.gates: dict[str, asyncio.Event] = gates if gates is not None else {}
        for bot, _ in self.bots:
            ev = self.gates.setdefault(bot, asyncio.Event())
            ev.set()
        self.reconnect_toolset = reconnect_toolset
        self.health_check = health_check
        self.logger = logger
        self.poll_interval = poll_interval
        self.reconnect_grace = reconnect_grace

        self._recovering: dict[str, asyncio.Task[None]] = {}
        self._pending_disconnects: dict[str, str] = {}
        self._rejoined: set[str] = set()

    def _poll_log(self) -> None:
        if self.log_watcher is None:
            return
        for event in self.log_watcher.poll_for("supervisor"):
            if not isinstance(event, (KickEvent, LeaveEvent, JoinEvent)):
                continue
            player = event.player
            if player not in self._bot_ports:
                continue
            if event.type in ("kick", "leave"):
                self._rejoined.discard(player)
                self._pending_disconnects[player] = event.type
            elif event.type == "join":
                self._pending_disconnects.pop(player, None)
                self._rejoined.add(player)

    async def step(self) -> None:
        """Poll log watcher and host health once, launching per-bot recovery where needed."""
        self._poll_log()
        for bot, port in self.bots:
            if bot in self._recovering and not self._recovering[bot].done():
                continue
            reason = self._pending_disconnects.pop(bot, None)
            wait_for_join = reason is not None
            if reason is None and not self.health_check(health_url(port)):
                reason = "health_check_failed"
            if reason is not None:
                self.gates[bot].clear()
                self._recovering[bot] = asyncio.create_task(
                    self._recover_bot(bot, port, reason=reason, wait_for_join=wait_for_join)
                )

    def _is_recovered(self, bot: str, port: int, wait_for_join: bool) -> bool:
        self._poll_log()
        healthy = self.health_check(health_url(port))
        if not healthy:
            return False
        if wait_for_join:
            return bot in self._rejoined
        return True

    async def _recover_bot(self, bot: str, port: int, reason: str, wait_for_join: bool) -> None:
        try:
            deadline = time.monotonic() + self.reconnect_grace
            recovered = False
            sleep_s = self.poll_interval if self.poll_interval > 0 else 0.01
            while time.monotonic() < deadline:
                if self._is_recovered(bot, port, wait_for_join):
                    recovered = True
                    break
                await asyncio.sleep(sleep_s)

            action = "reconnected"
            if not recovered:
                await asyncio.to_thread(self.host_manager.restart_host, bot, port)
                action = "host_restarted"

            if self.reconnect_toolset is not None:
                await _maybe_await(self.reconnect_toolset(bot))

            self.gates[bot].set()
            if self.logger is not None:
                self.logger.log(
                    "recovery",
                    player=bot,
                    reason=reason,
                    action=action,
                    data_root=str(self.host_manager.data_root),
                )
        except Exception as exc:  # noqa: BLE001
            if self.logger is not None:
                self.logger.log(
                    "recovery",
                    player=bot,
                    reason=reason,
                    action="recovery_failed",
                    error=str(exc),
                )
        finally:
            self._rejoined.discard(bot)
            self._recovering.pop(bot, None)

    async def handle_session_error(self, bot: str, exc: BaseException) -> bool:
        """Reconnect `bot`'s MCP toolset if `exc` indicates a missing/invalid session."""
        if not is_session_error(exc):
            return False
        if bot in self._recovering and not self._recovering[bot].done():
            return True
        gate = self.gates.get(bot)
        if gate is not None:
            gate.clear()
        try:
            if self.reconnect_toolset is not None:
                await _maybe_await(self.reconnect_toolset(bot))
            if self.logger is not None:
                self.logger.log(
                    "recovery",
                    player=bot,
                    reason="session_error",
                    action="toolset_reconnected",
                    error=str(exc),
                )
        finally:
            if gate is not None:
                gate.set()
        return True

    async def run(self, stop_event: asyncio.Event) -> None:
        """Continuously supervise all bots until stop_event is set."""
        try:
            while not stop_event.is_set():
                await self.step()
                if self.poll_interval > 0:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=self.poll_interval)
                    except TimeoutError:
                        pass
                else:
                    await asyncio.sleep(0)
        finally:
            pending = [t for t in self._recovering.values() if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
