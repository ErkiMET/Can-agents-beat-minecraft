"""Tests for host and bot supervisor (task 9.5)."""

from __future__ import annotations

import asyncio
import json

from mcteam.log import RunLogger
from mcteam.runtime import HostManager
from mcteam.server_log import ServerLogWatcher
from mcteam.supervisor import BotSupervisor, is_session_error
from mcteam.world import PINNED_COMMIT


class _FakeProc:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = 0
        return 0

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


def _make_host_manager(tmp_path, health_check=lambda url: True, popen_cmds=None):
    mcp_dir = tmp_path / "mine-ai-mcp"
    mcp_dir.mkdir(exist_ok=True)
    data_root = tmp_path / "data"

    def fake_runner(cmd, **kwargs):
        return type("Res", (), {"stdout": f"{PINNED_COMMIT}\n", "returncode": 0})()

    def fake_popen(cmd, **kwargs):
        if popen_cmds is not None:
            popen_cmds.append(cmd)
        return _FakeProc()

    return HostManager(
        mcp_dir,
        data_root=data_root,
        runner=fake_runner,
        popen=fake_popen,
        health_check=health_check,
        startup_timeout=1.0,
        poll_interval=0.0,
    )


def test_is_session_error_matches_direct_and_chained_errors():
    assert is_session_error(RuntimeError("HTTP 400: Missing or invalid session ID"))
    assert is_session_error(ValueError("missing or invalid session"))

    inner = RuntimeError("Missing or Invalid Session")
    outer = RuntimeError("tool call failed")
    outer.__cause__ = inner
    assert is_session_error(outer)

    group = ExceptionGroup("eg", [ValueError("other"), RuntimeError("missing or invalid session")])
    assert is_session_error(group)

    assert not is_session_error(RuntimeError("connection reset by peer"))
    assert not is_session_error(TimeoutError("timed out"))


def test_kick_pauses_only_affected_bot_and_reconnects_toolset_on_rejoin(tmp_path):
    async def scenario():
        latest_log = tmp_path / "latest.log"
        latest_log.write_text("", encoding="utf-8")
        watcher = ServerLogWatcher(latest_log)
        logger = RunLogger(tmp_path / "run.jsonl")
        host_mgr = _make_host_manager(tmp_path)
        reconnected: list[str] = []

        async def reconnect_toolset(bot: str) -> None:
            reconnected.append(bot)

        sup = BotSupervisor(
            bots=[("Gunther", 25575), ("WillSmith", 25576)],
            host_manager=host_mgr,
            log_watcher=watcher,
            reconnect_toolset=reconnect_toolset,
            health_check=lambda url: True,
            logger=logger,
            poll_interval=0.01,
            reconnect_grace=0.5,
        )

        assert sup.gates["Gunther"].is_set()
        assert sup.gates["WillSmith"].is_set()

        with latest_log.open("a", encoding="utf-8") as f:
            f.write("[12:00:01] [Server thread/INFO]: Gunther lost connection: Kicked by an operator\n")

        stop_event = asyncio.Event()
        task = asyncio.create_task(sup.run(stop_event))
        await asyncio.sleep(0.05)

        assert not sup.gates["Gunther"].is_set()
        assert sup.gates["WillSmith"].is_set()

        with latest_log.open("a", encoding="utf-8") as f:
            f.write("[12:00:02] [Server thread/INFO]: Gunther joined the game\n")

        await asyncio.sleep(0.05)
        stop_event.set()
        await task
        logger.close()

        assert sup.gates["Gunther"].is_set()
        assert sup.gates["WillSmith"].is_set()
        assert reconnected == ["Gunther"]

        records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
        recovery_records = [r for r in records if r["type"] == "recovery"]
        assert len(recovery_records) == 1
        assert recovery_records[0]["player"] == "Gunther"
        assert recovery_records[0]["action"] == "reconnected"

    asyncio.run(scenario())


def test_unhealthy_host_restarts_with_same_data_root_and_logs_recovery(tmp_path):
    async def scenario():
        popen_cmds: list[list[str]] = []
        gunther_healthy = False

        def fake_health(url: str) -> bool:
            if "25575" in url:
                return gunther_healthy
            return True

        host_mgr = _make_host_manager(tmp_path, health_check=fake_health, popen_cmds=popen_cmds)
        # Pretend both hosts were initially started; Gunther becomes healthy after restart.
        gunther_healthy = True
        host_mgr.start([("Gunther", 25575), ("WillSmith", 25576)])
        popen_cmds.clear()

        # Now Gunther's host dies (/health returns False until restarted)
        gunther_healthy = False

        def health_for_restart(url: str) -> bool:
            if "25575" in url:
                return len(popen_cmds) >= 1
            return True

        host_mgr._health_check = health_for_restart
        logger = RunLogger(tmp_path / "run.jsonl")
        reconnected: list[str] = []

        sup = BotSupervisor(
            bots=[("Gunther", 25575), ("WillSmith", 25576)],
            host_manager=host_mgr,
            reconnect_toolset=lambda bot: reconnected.append(bot),
            health_check=health_for_restart,
            logger=logger,
            poll_interval=0.01,
            reconnect_grace=0.03,
        )

        stop_event = asyncio.Event()
        task = asyncio.create_task(sup.run(stop_event))
        await asyncio.sleep(0.1)
        stop_event.set()
        await task
        logger.close()

        assert len(popen_cmds) == 1
        cmd = popen_cmds[0]
        assert "--username" in cmd and cmd[cmd.index("--username") + 1] == "Gunther"
        assert "--data-root" in cmd and cmd[cmd.index("--data-root") + 1] == str(host_mgr.data_root)
        assert reconnected == ["Gunther"]
        assert sup.gates["Gunther"].is_set()
        assert sup.gates["WillSmith"].is_set()

        records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
        recovery_records = [r for r in records if r["type"] == "recovery"]
        assert len(recovery_records) == 1
        assert recovery_records[0]["player"] == "Gunther"
        assert recovery_records[0]["action"] == "host_restarted"
        assert recovery_records[0]["data_root"] == str(host_mgr.data_root)

    asyncio.run(scenario())


def test_session_error_triggers_toolset_reconnect_and_logs_recovery(tmp_path):
    async def scenario():
        host_mgr = _make_host_manager(tmp_path)
        logger = RunLogger(tmp_path / "run.jsonl")
        reconnected: list[str] = []
        gate_states_during_reconnect: list[bool] = []

        sup = BotSupervisor(
            bots=[("Gunther", 25575), ("WillSmith", 25576)],
            host_manager=host_mgr,
            reconnect_toolset=lambda bot: (
                gate_states_during_reconnect.append(sup.gates[bot].is_set()),
                reconnected.append(bot),
            ),
            logger=logger,
        )

        # Non-session error is ignored
        assert not await sup.handle_session_error("Gunther", RuntimeError("unrelated error"))
        assert reconnected == []

        # Session error pauses Gunther, reconnects toolset, resumes Gunther, logs recovery
        handled = await sup.handle_session_error("Gunther", RuntimeError("Missing or invalid session"))
        logger.close()

        assert handled is True
        assert gate_states_during_reconnect == [False]
        assert reconnected == ["Gunther"]
        assert sup.gates["Gunther"].is_set()
        assert sup.gates["WillSmith"].is_set()

        records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
        recovery_records = [r for r in records if r["type"] == "recovery"]
        assert len(recovery_records) == 1
        assert recovery_records[0]["player"] == "Gunther"
        assert recovery_records[0]["reason"] == "session_error"
        assert recovery_records[0]["action"] == "toolset_reconnected"

    asyncio.run(scenario())


def test_failed_recovery_keeps_gate_cleared_and_logs_failure(tmp_path):
    async def scenario():
        host_mgr = _make_host_manager(tmp_path, health_check=lambda url: False)
        host_mgr.startup_timeout = 0.01
        logger = RunLogger(tmp_path / "run.jsonl")
        sup = BotSupervisor(
            bots=[("Gunther", 25575)],
            host_manager=host_mgr,
            health_check=lambda url: False,
            logger=logger,
            poll_interval=0.01,
            reconnect_grace=0.02,
        )

        await sup.step()
        await sup._recovering["Gunther"]
        logger.close()

        assert not sup.gates["Gunther"].is_set()
        records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text().splitlines()]
        recovery_records = [r for r in records if r["type"] == "recovery"]
        assert len(recovery_records) == 1
        assert recovery_records[0]["player"] == "Gunther"
        assert recovery_records[0]["action"] == "recovery_failed"
        assert "failed health check" in recovery_records[0]["error"]

    asyncio.run(scenario())


def test_handle_session_error_does_not_unpause_during_active_recovery(tmp_path):
    async def scenario():
        host_mgr = _make_host_manager(tmp_path)
        reconnected: list[str] = []
        sup = BotSupervisor(
            bots=[("Gunther", 25575)],
            host_manager=host_mgr,
            reconnect_toolset=lambda bot: reconnected.append(bot),
            health_check=lambda url: False,
            poll_interval=0.01,
            reconnect_grace=0.2,
        )

        await sup.step()
        await asyncio.sleep(0.02)
        assert not sup.gates["Gunther"].is_set()

        handled = await sup.handle_session_error("Gunther", RuntimeError("Missing or invalid session"))
        assert handled is True
        assert not sup.gates["Gunther"].is_set()
        assert reconnected == []

        sup._recovering["Gunther"].cancel()
        await asyncio.gather(sup._recovering["Gunther"], return_exceptions=True)

    asyncio.run(scenario())




