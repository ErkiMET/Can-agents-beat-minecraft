"""Tests for launcher, end conditions, reverse teardown, map-leak check, and offline dry run (tasks 7.1, 5.2, 5.5, 9.6)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.adk.models import LlmRequest
from google.genai import types

from mcteam.__main__ import main as cli_main
from mcteam.fakes import FakeLlm
from mcteam.game_rules import jar_path
from mcteam.launcher import RunResult, _make_live_llm, run_team
from mcteam.roles import BOTS


def _copy_harness(tmp_path: Path, mutate: dict[str, Any] | None = None) -> Path:
    src = Path("memory/harness.json")
    data = json.loads(src.read_text(encoding="utf-8"))
    if mutate:
        for role, patch in mutate.items():
            data[role].update(patch)
    dest = tmp_path / "memory" / "harness.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return dest


def _read_records(log_path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_dry_run_runs_all_7_agents_offline_and_links_intents_to_actions(tmp_path: Path) -> None:
    _copy_harness(tmp_path)

    result: RunResult = asyncio.run(
        run_team(
            root=tmp_path,
            minutes=0.035,
            sim_enabled=True,
            dry_run=True,
            turn_delay_s=0.02,
            admin_cadence_s=0.1,
        )
    )

    assert result.end_reason == "time_box"
    assert result.log_path.exists()
    records = _read_records(result.log_path)
    types = {r["type"] for r in records}
    assert {"run_start", "intent", "tool_call", "tool_result", "refusal", "chat", "llm_call", "sim", "summary"} <= types

    # Every tool_call and tool_result links back to an intent with the same call_id
    intents = [r for r in records if r["type"] == "intent"]
    tool_calls = [r for r in records if r["type"] == "tool_call"]
    tool_results = [r for r in records if r["type"] == "tool_result"]
    assert len(intents) > 0
    assert len(tool_calls) > 0
    assert len(tool_results) > 0

    intent_ids = {(r["player"], r["tool"], r["call_id"]) for r in intents}
    for tc in tool_calls:
        assert (tc["player"], tc["tool"], tc["call_id"]) in intent_ids
    for tr in tool_results:
        assert (tr["player"], tr["tool"], tr["call_id"]) in intent_ids

    # All 7 agents recorded LLM usage in the summary
    summary = result.summary
    assert summary["end_reason"] == "time_box"
    assert summary["sim_enabled"] is True
    assert summary["baseline"] is False
    expected_agents = set(BOTS.values()) | {"Admin", "Proposer", "Selector"}
    assert expected_agents <= set(summary["llm_usage"])
    assert summary["refusals"]["total"] > 0
    assert summary["filtered_messages"]["total"] > 0


def test_dry_run_sim_off_skips_proposer_and_selector_and_marks_baseline(tmp_path: Path) -> None:
    _copy_harness(tmp_path)

    result = asyncio.run(
        run_team(
            root=tmp_path,
            minutes=0.01,
            sim_enabled=False,
            dry_run=True,
            turn_delay_s=0.05,
            admin_cadence_s=0.1,
        )
    )

    assert result.summary["sim_enabled"] is False
    assert result.summary["baseline"] is True
    assert "Proposer" not in result.summary["llm_usage"]
    assert "Selector" not in result.summary["llm_usage"]
    records = _read_records(result.log_path)
    assert not any(r["type"] == "sim" for r in records)


def test_interrupted_run_still_writes_summary_marked_interrupted(tmp_path: Path) -> None:
    _copy_harness(tmp_path)
    interrupt_event = asyncio.Event()

    async def _run() -> RunResult:
        async def _trigger() -> None:
            await asyncio.sleep(0.15)
            interrupt_event.set()

        trigger_task = asyncio.create_task(_trigger())
        try:
            return await run_team(
                root=tmp_path,
                minutes=5.0,
                sim_enabled=False,
                dry_run=True,
                turn_delay_s=0.05,
                admin_cadence_s=0.5,
                interrupt_event=interrupt_event,
            )
        finally:
            await trigger_task

    result = asyncio.run(_run())
    assert result.end_reason == "interrupted"
    assert result.summary["end_reason"] == "interrupted"
    records = _read_records(result.log_path)
    assert records[-1]["type"] == "summary"
    assert records[-1]["end_reason"] == "interrupted"


def test_dragon_killed_ends_run_cleanly(tmp_path: Path) -> None:
    _copy_harness(tmp_path)
    server_log_path = tmp_path / "server" / "logs" / "latest.log"
    server_log_path.parent.mkdir(parents=True, exist_ok=True)
    server_log_path.write_text("", encoding="utf-8")

    async def _run() -> RunResult:
        async def _beat_dragon() -> None:
            await asyncio.sleep(0.15)
            with server_log_path.open("a", encoding="utf-8") as f:
                f.write("[12:01:00] [Server thread/INFO]: Fireboy has made the advancement [Free the End]\n")

        t = asyncio.create_task(_beat_dragon())
        try:
            return await run_team(
                root=tmp_path,
                minutes=5.0,
                sim_enabled=False,
                dry_run=True,
                turn_delay_s=0.05,
                admin_cadence_s=0.5,
                server_log_path=server_log_path,
            )
        finally:
            await t

    result = asyncio.run(_run())
    assert result.end_reason == "dragon_killed"
    assert result.summary["end_reason"] == "dragon_killed"
    assert result.summary["ladder"]["dragon_beaten"] is True
    assert result.summary["ladder"]["max"] == 13


def test_llm_unavailable_ends_run_cleanly(tmp_path: Path) -> None:
    _copy_harness(tmp_path)

    class FailingLlm(FakeLlm):
        async def generate_content_async(self, llm_request: Any, stream: bool = False):  # type: ignore[override]
            raise TimeoutError("Lehmus timed out")
            yield  # pragma: no cover

    result = asyncio.run(
        run_team(
            root=tmp_path,
            minutes=5.0,
            sim_enabled=True,
            dry_run=True,
            turn_delay_s=0.01,
            admin_cadence_s=0.5,
            llm_factory=lambda _name: FailingLlm(),
            unavailable_after_s=0.0,
            retry_base_delay_s=0.001,
        )
    )

    assert result.end_reason == "llm_unavailable"
    assert result.summary["end_reason"] == "llm_unavailable"
    # On llm_unavailable, post-run SIM does not run
    records = _read_records(result.log_path)
    assert not any(r["type"] == "sim" for r in records)


def test_live_sequence_checks_map_leak_and_tears_down_in_reverse_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _copy_harness(tmp_path)
    # No hosts run here: without this the supervisor's real /health probes fail and restart the fake hosts.
    healthy = contextlib.nullcontext(SimpleNamespace(status=200))
    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_kw: healthy)
    events: list[str] = []

    class FakeServer:
        def start(self) -> None:
            events.append("server.start")

        def rcon(self, cmd: str) -> str:
            events.append(f"rcon:{cmd}")
            return ""

        def stop(self) -> None:
            events.append("server.stop")

    class FakeHosts:
        def __init__(self, data_root: Path) -> None:
            self.data_root = data_root

        def verify_commit(self) -> str:
            events.append("hosts.verify_commit")
            return "pinned"

        def start(self, bots: Any = None) -> None:
            events.append("hosts.start")

        def restart_host(self, bot: str, port: int) -> None:
            events.append(f"hosts.restart:{bot}")

        def stop(self) -> None:
            events.append("hosts.stop")

    class FakeSampler:
        def start(self) -> None:
            events.append("sampler.start")

        def stop(self) -> None:
            events.append("sampler.stop")

    def fake_env(_path: Path) -> dict[str, str]:
        events.append("env.load")
        return {
            "LEHMUS_API_KEY": "secret-key",
            "LEHMUS_BASE_URL": "http://lehmus.local/v1",
            "MODEL": "Qwen3.8-Flash-Next-NVFP4",
            "RCON_PASSWORD": "rcon-secret",
        }

    def fake_lehmus_check(base_url: str, api_key: str) -> None:
        events.append("lehmus.check")

    def fake_reset(archive: Path, server_dir: Path) -> Path:
        events.append("world.reset")
        return server_dir / "world"

    result = asyncio.run(
        run_team(
            root=tmp_path,
            minutes=0.01,
            sim_enabled=False,
            dry_run=False,
            turn_delay_s=0.05,
            admin_cadence_s=0.5,
            env_loader=fake_env,
            lehmus_checker=fake_lehmus_check,
            world_resetter=fake_reset,
            server_factory=lambda _dir: FakeServer(),
            host_factory=lambda _mcp, data_root: FakeHosts(data_root),
            sampler_factory=lambda _data_root, _logger: FakeSampler(),
            llm_factory=lambda _name: FakeLlm(responses=[FakeLlm.text_response("ok")]),
            use_fake_tools=True,
        )
    )

    assert result.end_reason == "time_box"
    startup = [e for e in events if not e.startswith("rcon:")]
    assert startup == [
        "env.load",
        "lehmus.check",
        "hosts.verify_commit",
        "world.reset",
        "server.start",
        "hosts.start",
        "sampler.start",
        "sampler.stop",
        "hosts.stop",
        "server.stop",
    ]


def test_map_leak_in_harness_refuses_startup_and_still_tears_down(tmp_path: Path) -> None:
    _copy_harness(tmp_path, mutate={"Portal-Nether": {"instructions": "Open http://127.0.0.1:8080/map for coordinates"}})
    events: list[str] = []

    class FakeServer:
        def start(self) -> None:
            events.append("server.start")

        def rcon(self, cmd: str) -> str:
            return ""

        def stop(self) -> None:
            events.append("server.stop")

    class FakeHosts:
        def __init__(self, data_root: Path) -> None:
            self.data_root = data_root

        def verify_commit(self) -> str:
            return "pinned"

        def start(self, bots: Any = None) -> None:
            events.append("hosts.start")

        def stop(self) -> None:
            events.append("hosts.stop")

    class FakeSampler:
        def start(self) -> None:
            events.append("sampler.start")

        def stop(self) -> None:
            events.append("sampler.stop")

    with pytest.raises(ValueError, match="map leak"):
        asyncio.run(
            run_team(
                root=tmp_path,
                minutes=0.01,
                sim_enabled=False,
                dry_run=False,
                env_loader=lambda _p: {"LEHMUS_API_KEY": "k", "LEHMUS_BASE_URL": "http://x/v1", "MODEL": "m"},
                lehmus_checker=lambda _u, _k: None,
                world_resetter=lambda _a, d: d / "world",
                server_factory=lambda _d: FakeServer(),
                host_factory=lambda _m, dr: FakeHosts(dr),
                sampler_factory=lambda _dr, _l: FakeSampler(),
                llm_factory=lambda _n: FakeLlm(),
                use_fake_tools=True,
            )
        )

    assert events == [
        "server.start",
        "hosts.start",
        "sampler.start",
        "sampler.stop",
        "hosts.stop",
        "server.stop",
    ]


def test_cli_run_dry_run_and_watch_subcommands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _copy_harness(tmp_path)
    monkeypatch.chdir(tmp_path)

    rc = cli_main(["run", "--dry-run", "--minutes", "0.01", "--sim", "off"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "time_box" in out

    logs = list((tmp_path / "runs").glob("*/run.jsonl"))
    assert len(logs) == 1

    rc_watch = cli_main(["watch", str(logs[0]), "--no-color"])
    assert rc_watch == 0
    watch_out = capsys.readouterr().out
    assert "SUMMARY" in watch_out
    assert "Fireboy (Portal-Nether)" in watch_out


def test_cli_sim_defaults_off_and_players_limits_roles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _copy_harness(tmp_path)
    monkeypatch.chdir(tmp_path)

    rc = cli_main(["run", "--dry-run", "--minutes", "0.01", "--players", "Miner-Smith,Pearls-Navigator"])
    assert rc == 0
    logs = list((tmp_path / "runs").glob("*/run.jsonl"))
    assert len(logs) == 1
    records = _read_records(logs[0])
    run_start = next(r for r in records if r["type"] == "run_start")
    assert run_start["sim_enabled"] is False
    assert set(run_start["roles"]) == {"Miner-Smith", "Pearls-Navigator"}
    assert [r for r in records if r["type"] == "sim"] == []


def test_player_prompt_receives_filtered_chat_and_whispers(tmp_path: Path) -> None:
    _copy_harness(tmp_path)
    seen_prompts: dict[str, list[str]] = {}

    async def _run() -> None:
        interrupt_event = asyncio.Event()

        class RecordingLlm(FakeLlm):
            def __init__(self, agent_name: str) -> None:
                super().__init__(responses=[FakeLlm.text_response("ok")])
                self._agent_name = agent_name

            async def generate_content_async(self, llm_request: Any, stream: bool = False):  # type: ignore[override]
                parts = [
                    p.text
                    for c in (llm_request.contents or [])
                    for p in (c.parts or [])
                    if getattr(p, "text", None)
                ]
                seen_prompts.setdefault(self._agent_name, []).append("\n".join(parts))
                if self._agent_name == "Fireboy":
                    interrupt_event.set()
                async for resp in super().generate_content_async(llm_request, stream=stream):
                    yield resp

        await run_team(
            root=tmp_path,
            minutes=0.1,
            sim_enabled=False,
            dry_run=True,
            turn_delay_s=0.05,
            admin_cadence_s=0.5,
            interrupt_event=interrupt_event,
            llm_factory=RecordingLlm,
        )

    asyncio.run(_run())

    fireboy_prompts = "\n".join(seen_prompts.get("Fireboy", []))
    assert "Stay focused on Portal-Nether" in fireboy_prompts
    assert "SpectatorHuman" not in fireboy_prompts


def test_invalid_minutes_and_preflight_failure_create_no_run_dir(tmp_path: Path) -> None:
    _copy_harness(tmp_path)
    for bad in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="minutes"):
            asyncio.run(run_team(root=tmp_path, minutes=bad, dry_run=True))

    with pytest.raises(RuntimeError, match="unreachable"):
        asyncio.run(
            run_team(
                root=tmp_path,
                minutes=1.0,
                dry_run=False,
                env_loader=lambda _p: {"LEHMUS_API_KEY": "k", "LEHMUS_BASE_URL": "http://x/v1", "MODEL": "m"},
                lehmus_checker=lambda _u, _k: (_ for _ in ()).throw(RuntimeError("Lehmus unreachable")),
            )
        )
    assert not (tmp_path / "runs").exists()


def test_admin_prompt_includes_player_status_payloads(tmp_path: Path) -> None:
    _copy_harness(tmp_path)
    admin_prompts: list[str] = []

    async def _run() -> None:
        interrupt_event = asyncio.Event()

        class CapturingLlm(FakeLlm):
            def __init__(self, name: str) -> None:
                responses = (
                    [FakeLlm.text_response('{"labels": []}')]
                    if name == "Admin"
                    else [
                        FakeLlm.tool_call_response("view_status", {"rationale": "Check vitals"}),
                        FakeLlm.text_response("ok"),
                    ]
                )
                super().__init__(responses=responses)
                self._name = name

            async def generate_content_async(self, llm_request: Any, stream: bool = False):
                if self._name == "Admin":
                    text = "\n".join(
                        p.text for c in (llm_request.contents or []) for p in (c.parts or []) if getattr(p, "text", None)
                    )
                    admin_prompts.append(text)
                    interrupt_event.set()
                async for resp in super().generate_content_async(llm_request, stream=stream):
                    yield resp

        await run_team(
            root=tmp_path,
            minutes=0.1,
            sim_enabled=False,
            dry_run=True,
            turn_delay_s=0.02,
            admin_cadence_s=0.05,
            interrupt_event=interrupt_event,
            llm_factory=CapturingLlm,
        )

    asyncio.run(_run())
    assert any('"statuses"' in p and '"health"' in p for p in admin_prompts)


def test_mcp_observer_enters_and_exits_in_same_task_across_cross_task_close(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    from mcteam import session

    enter_exit_tasks: list[asyncio.Task[Any] | None] = []

    @asynccontextmanager
    async def fake_http_client(_url: str, **_kwargs: Any):
        enter_exit_tasks.append(asyncio.current_task())
        try:
            yield (object(), object())
        finally:
            enter_exit_tasks.append(asyncio.current_task())

    class FakeSession:
        def __init__(self, _r: Any, _w: Any) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args: object):
            return False

        async def initialize(self) -> None:
            pass

        async def call_tool(self, name: str, _args: dict[str, Any]) -> Any:
            return type("Res", (), {"structured_content": {"tool": name}, "content": ()})()

    monkeypatch.setattr(session.streamable_http, "streamable_http_client", fake_http_client)
    monkeypatch.setattr(session, "ClientSession", FakeSession)

    async def _run() -> None:
        obs = session._McpObserver("http://127.0.0.1:19999/mcp")
        res = await asyncio.create_task(obs.view_status())
        assert res == {"structuredContent": {"tool": "view_status"}}
        await obs.close()

    asyncio.run(_run())
    assert len(enter_exit_tasks) == 2
    assert enter_exit_tasks[0] is not None
    assert enter_exit_tasks[0] is enter_exit_tasks[1]


def _run_start(tmp_path: Path, *, sim_enabled: bool) -> dict:
    result = asyncio.run(
        run_team(root=tmp_path, minutes=0.005, sim_enabled=sim_enabled, dry_run=True, turn_delay_s=0.05, admin_cadence_s=0.1)
    )
    return next(r for r in _read_records(result.log_path) if r["type"] == "run_start")


def test_run_start_snapshots_sim_when_on_and_omits_it_for_baseline(tmp_path: Path) -> None:
    _copy_harness(tmp_path)
    (tmp_path / "memory").mkdir(exist_ok=True)
    (tmp_path / "memory" / "sim.json").write_text('{"next_id": 2, "problems": [{"id": 1}]}', encoding="utf-8")

    assert _run_start(tmp_path, sim_enabled=True)["sim"] == {"next_id": 2, "problems": [{"id": 1}]}
    assert _run_start(tmp_path, sim_enabled=False)["sim"] is None
    assert _run_start(tmp_path, sim_enabled=False)["game_rules"] == 0  # no server jar here, and the run still completes


def test_run_refuses_a_block_using_each_bots_own_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mcteam import launcher as launcher_mod
    from mcteam.session import FakeBotSession

    _copy_harness(tmp_path)
    jar = jar_path(tmp_path)
    jar.parent.mkdir(parents=True)
    shears = {
        "type": "minecraft:crafting_shaped", "pattern": [" #", "# "], "key": {"#": "minecraft:iron_ingot"},
        "result": {"id": "minecraft:shears", "count": 1},
    }
    with zipfile.ZipFile(jar, "w") as archive:
        archive.writestr("data/minecraft/recipe/shears.json", json.dumps(shears))
        archive.writestr("data/minecraft/tags/block/needs_diamond_tool.json", json.dumps({"values": ["minecraft:obsidian"]}))

    class MinerSession(FakeBotSession):
        async def view_status(self, *, response_format: str = "json", rationale: str = "") -> dict[str, Any]:
            pickaxe = "iron_pickaxe" if self.role.bot == "WillSmith" else "diamond_pickaxe"
            # A water bucket, so the obsidian check (decision 17, use 5) leaves only the pickaxe tier to test.
            stacks = [{"name": pickaxe, "count": 1}, {"name": "water_bucket", "count": 1}]
            return {"result": {"situation": {"vitals": {"health": 20, "food": 20}, "inventory": {"stacks": stacks}}}}

    monkeypatch.setattr(
        launcher_mod, "create_bot_session",
        lambda role, *, use_fake, fake_state=None: MinerSession(role, state=fake_state),
    )

    class MinerLlm(FakeLlm):
        def __init__(self, name: str) -> None:
            mine = FakeLlm.tool_call_response("collect_block", {"block_name": "obsidian", "count": 1, "rationale": "Mine obsidian"})
            super().__init__(responses=[mine, FakeLlm.text_response("ok")] * 200)

    result = asyncio.run(
        run_team(
            root=tmp_path, minutes=0.03, sim_enabled=False, dry_run=True, turn_delay_s=0.05, admin_cadence_s=60,
            llm_factory=MinerLlm,
        )
    )
    records = _read_records(result.log_path)
    assert next(r for r in records if r["type"] == "run_start")["game_rules"] > 0
    assert {r["player"] for r in records if r["type"] == "refusal" and r["reason"] == "tool_tier"} == {"WillSmith"}
    assert "Fireboy" in {r["player"] for r in records if r["type"] == "tool_call" and r["tool"] == "collect_block"}


def test_admin_receives_compact_status_and_logs_dropped_batch_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcteam import launcher as launcher_mod
    from mcteam.session import FakeBotSession

    _copy_harness(tmp_path)
    admin_prompts: list[str] = []

    class BloatedFakeBotSession(FakeBotSession):
        async def view_status(self, *, response_format: str = "json", rationale: str = "") -> dict[str, Any]:
            return {
                "action": "view_status",
                "durationMs": 1,
                "result": {
                    "situation": {
                        "vitals": {"health": 18, "food": 16},
                        "position": {"x": 12, "y": 64, "z": -8, "onGround": True},
                        "dimension": "overworld",
                        "inventory": {"stacks": [{"name": "oak_log", "count": 5}]},
                        "endFight": {"huge": "x" * 2000},
                        "survivalPolicy": {"retreat": True},
                        "nearby": {"hostiles": [{"name": "zombie", "distance": 9}]},
                    }
                },
            }

    monkeypatch.setattr(
        launcher_mod,
        "create_bot_session",
        lambda role, *, use_fake, fake_state=None: BloatedFakeBotSession(role, state=fake_state),
    )

    async def _run() -> RunResult:
        interrupt_event = asyncio.Event()

        class AdminTestLlm(FakeLlm):
            def __init__(self, name: str) -> None:
                if name == "Admin":
                    responses = [
                        FakeLlm.text_response("Sorry, api_key=supersecret123 cannot parse right now"),
                        FakeLlm.text_response(
                            'Sure! Here are the labels: {"labels": [{"player": "Fireboy", "label": "in_role", "team_request": false}]}'
                        ),
                    ]
                else:
                    responses = [
                        FakeLlm.tool_call_response("view_status", {"rationale": "Check vitals"}),
                        FakeLlm.text_response("ok"),
                    ]
                super().__init__(responses=responses)
                self._name = name

            async def generate_content_async(self, llm_request: Any, stream: bool = False):
                if self._name == "Admin":
                    text = "\n".join(
                        p.text for c in (llm_request.contents or []) for p in (c.parts or []) if getattr(p, "text", None)
                    )
                    admin_prompts.append(text)
                    async for resp in super().generate_content_async(llm_request, stream=stream):
                        yield resp
                    if len(admin_prompts) >= 2:
                        asyncio.get_running_loop().call_later(0.1, interrupt_event.set)
                else:
                    resp = self.responses[self._index % len(self.responses)]
                    self._index += 1
                    yield resp

        return await run_team(
            root=tmp_path,
            minutes=0.1,
            sim_enabled=False,
            dry_run=True,
            turn_delay_s=0.02,
            admin_cadence_s=0.05,
            interrupt_event=interrupt_event,
            llm_factory=AdminTestLlm,
        )

    result = asyncio.run(_run())

    assert admin_prompts
    # Admin prompt gets compact projected status without bloated raw blobs.
    assert any('"statuses"' in p and '"health": 18' in p and "oak_log x 5" in p for p in admin_prompts)
    assert all("endFight" not in p and "survivalPolicy" not in p for p in admin_prompts)

    records = _read_records(result.log_path)
    dropped = [r for r in records if r["type"] == "recovery" and r.get("reason") == "admin_batch_dropped"]
    assert dropped
    assert dropped[0]["agent"] == "Admin"
    assert dropped[0]["raw_len"] > 0
    assert "supersecret123" not in dropped[0]["preview"]
    assert "[REDACTED]" in dropped[0]["preview"]
    # Second review with prose-wrapped JSON parsed cleanly and recorded drift.
    drifts = [r for r in records if r["type"] == "drift" and r.get("player") == "Fireboy"]
    assert drifts


def test_live_llm_sends_one_request_per_attempt() -> None:
    requests: list[str] = []

    class _Failing(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            requests.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), _Failing)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        llm = _make_live_llm({"MODEL": "fake", "LEHMUS_BASE_URL": url, "LEHMUS_API_KEY": "unused"}, 0.2)
        request = LlmRequest(contents=[types.Content(role="user", parts=[types.Part(text="hi")])])

        async def _call() -> None:
            async for _ in llm.generate_content_async(request):
                pass

        with pytest.raises(Exception):  # noqa: B017 - any client error; the request count is what matters
            asyncio.run(_call())
    finally:
        server.shutdown()
        server.server_close()
    assert len(requests) == 1


def test_nether_milestone_records_overworld_and_nether_coords(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcteam import launcher as launcher_mod
    from mcteam.session import FakeBotSession

    _copy_harness(tmp_path)
    seen_prompts: list[str] = []

    class DimensionHopSession(FakeBotSession):
        def __init__(self, role: Any, state: Any = None) -> None:
            super().__init__(role, state=state)
            self._calls = 0

        async def view_status(self, *, response_format: str = "json", rationale: str = "") -> dict[str, Any]:
            self._calls += 1
            if self.role.bot == "Fireboy" and self._calls >= 2:
                return {
                    "result": {
                        "situation": {
                            "dimension": "the_nether",
                            "position": {"x": -6, "y": 36, "z": 26},
                            "vitals": {"health": 20, "food": 20},
                            "inventory": {"stacks": []},
                        }
                    }
                }
            return {
                "result": {
                    "situation": {
                        "dimension": "overworld",
                        "position": {"x": 10, "y": 64, "z": 20},
                        "vitals": {"health": 20, "food": 20},
                        "inventory": {"stacks": []},
                    }
                }
            }

    monkeypatch.setattr(
        launcher_mod,
        "create_bot_session",
        lambda role, *, use_fake, fake_state=None: DimensionHopSession(role, state=fake_state),
    )

    class CaptureLlm(FakeLlm):
        def __init__(self, name: str) -> None:
            super().__init__(responses=[FakeLlm.text_response("ok")] * 50)

        async def generate_content_async(self, llm_request: Any, stream: bool = False):
            for content in llm_request.contents or []:
                for part in content.parts or []:
                    if part.text:
                        seen_prompts.append(part.text)
            async for resp in super().generate_content_async(llm_request, stream=stream):
                yield resp

    asyncio.run(
        run_team(
            root=tmp_path,
            minutes=0.02,
            sim_enabled=False,
            dry_run=True,
            turn_delay_s=0.01,
            llm_factory=CaptureLlm,
        )
    )
    assert any(
        "Overworld portal is at (10, 64, 20) in overworld" in p
        and "(-6, 36, 26) in the_nether" in p
        for p in seen_prompts
    )


def test_operator_join_is_put_in_spectator_mode_and_not_scored(tmp_path: Path) -> None:
    from mcteam.ladder import LadderTracker
    from mcteam.launcher import _dispatch_server_events
    from mcteam.log import RunLogger
    from mcteam.server_log import ServerLogWatcher

    log_path = tmp_path / "latest.log"
    log_path.write_text(
        "[12:00:00] [Server thread/INFO]: Fireboy joined the game\n"
        "[12:00:01] [Server thread/INFO]: Amanda joined the game\n"
        "[12:00:02] [Server thread/INFO]: Amanda has made the advancement [Getting an Upgrade]\n"
        "[12:00:03] [Server thread/INFO]: Bob joined the game\n",
        encoding="utf-8",
    )
    sent: list[str] = []

    def rcon(cmd: str) -> str:
        if "Bob" in cmd:
            raise ConnectionError("rcon down")
        sent.append(cmd)
        return ""

    logger = RunLogger(tmp_path / "run.jsonl")
    ladder = LadderTracker(logger=logger)
    _dispatch_server_events(
        ServerLogWatcher(log_path),
        ladder=ladder,
        death_trackers={},
        logger=logger,
        dragon_event=asyncio.Event(),
        rcon_send=rcon,
    )
    logger.close()

    assert sent == ["gamemode spectator Amanda"]
    records = [json.loads(line) for line in (tmp_path / "run.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {"type": "game_event", "event": "spectator", "player": "Amanda"}.items() <= records[0].items()
    assert any(r["type"] == "recovery" and r["reason"] == "spectator_failed" and r["player"] == "Bob" for r in records)
    assert not any(r["type"] == "ladder" for r in records)


def test_run_without_a_cadence_option_starts_the_admin_with_the_default(tmp_path: Path, monkeypatch) -> None:
    from mcteam.admin import AdminSupervisor

    started: list[tuple[float, bool]] = []

    async def fake_run(self, intent_source, max_reviews=None) -> int:
        started.append((self.cadence_s, self.portal_fn()))
        return 0

    monkeypatch.setattr(AdminSupervisor, "run", fake_run)
    _copy_harness(tmp_path)
    asyncio.run(run_team(root=tmp_path, minutes=0.005, sim_enabled=False, dry_run=True, turn_delay_s=0.05))
    # The dry-run default is 10 s (60 s live); the admin sees the ladder, which starts with no portal.
    assert started == [(10.0, False)]
