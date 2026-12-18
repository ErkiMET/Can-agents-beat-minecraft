"""Single-command team launcher, end-condition monitor, and offline dry run (tasks 7.1, 5.2, 5.5, 9.6)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import signal
import threading
import time
import urllib.request
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm, LlmRequest
from google.adk.models.lite_llm import LiteLlm
from google.adk.runners import InMemoryRunner
from google.genai import types

from mcteam.admin import (
    AdminSupervisor,
    IntentClassificationBatch,
    IntentLabel,
    build_admin_instructions,
    parse_admin_batch,
)
from mcteam.config import load_env
from mcteam.context import DeathTracker, carried_items, extract_status_snapshot
from mcteam.fakes import FakeLlm, make_scripted_responses
from mcteam.game_rules import GameRules, jar_path
from mcteam.guards import make_player_guards
from mcteam.ladder import LadderTracker
from mcteam.log import RunLogger
from mcteam.notes import TeamNotes, make_note_tools
from mcteam.optimizer import PROPOSER_INSTRUCTIONS, SELECTOR_INSTRUCTIONS, run_round
from mcteam.player import PlayerLoop, create_player_agent
from mcteam.resilience import LlmLimiter, LlmUnavailableError
from mcteam.roles import BOTS, HARNESS, load_roles
from mcteam.runtime import HostManager, ServerManager
from mcteam.sampler import PositionSampler, check_no_map_leak
from mcteam.server_log import (
    BOT_ROLES,
    AdvancementEvent,
    ChatEvent,
    DeathEvent,
    JoinEvent,
    ServerLogWatcher,
)
from mcteam.session import BotSession, create_bot_session, feed_status_to_ladder
from mcteam.sim import SimStore, build_digest
from mcteam.summary import build_summary, write_summary
from mcteam.supervisor import BotSupervisor
from mcteam.world import PINNED_COMMIT, SEED, offline_uuid, reset_world

DEFAULT_MINUTES = 30.0
DEFAULT_TEMPERATURE = 0.2


@dataclass
class RunResult:
    """Outcome of a single `run_team` execution."""

    run_dir: Path
    log_path: Path
    end_reason: str
    summary: dict[str, Any]


class _CyclingFakeLlm(FakeLlm):
    """FakeLlm subclass that cycles through scripted responses indefinitely."""

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ):
        if self.responses:
            resp = self.responses[self._index % len(self.responses)]
            self._index += 1
        else:
            resp = self.text_response("done")
        yield resp


def check_lehmus_reachable(base_url: str, api_key: str, timeout: float = 10.0) -> None:
    """Verify the Lehmus OpenAI-compatible endpoint responds before starting the world."""
    url = base_url.rstrip("/") + "/models"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if not (200 <= resp.status < 400):
                raise RuntimeError(f"Lehmus health check returned HTTP {resp.status}")
    except Exception as exc:
        raise RuntimeError(f"Lehmus unreachable at {base_url}: {exc}") from exc


def _make_dry_run_player_llm() -> BaseLlm:
    # Interleave text responses so each dry-run turn stays within max_llm_calls=6
    # while still exercising every scripted case from make_scripted_responses().
    scripted = make_scripted_responses()
    responses = [
        scripted[0],
        scripted[1],
        scripted[2],
        FakeLlm.text_response("Checked status and rationale guards."),
        scripted[3],
        scripted[4],
        scripted[5],
        scripted[6],
        FakeLlm.tool_call_response(
            "collect_block", {"block": "oak_log", "rationale": "Collect oak logs for crafting"}
        ),
        FakeLlm.tool_call_response(
            "navigate", {"rationale": "Check pending guard while action runs"}
        ),
        FakeLlm.text_response("Started gathering wood."),
        FakeLlm.tool_call_response(
            "wait_for_action", {"rationale": "Wait for pending block collection"}
        ),
        FakeLlm.tool_call_response(
            "send_message", {"message": "Gathering supplies", "rationale": "Update teammates"}
        ),
        FakeLlm.tool_call_response(
            "team_note_save", {"text": "Wood ready at camp", "rationale": "Record team progress"}
        ),
        FakeLlm.text_response("Turn finished."),
    ]
    return _CyclingFakeLlm(responses=responses)


async def _ask_single_turn(agent: LlmAgent, prompt: str, *, app_name: str = "mcteam") -> str:
    runner = InMemoryRunner(agent=agent, app_name=app_name)
    session = await runner.session_service.create_session(app_name=app_name, user_id=agent.name)
    msg = types.Content(role="user", parts=[types.Part(text=prompt)])
    chunks: list[str] = []
    async for event in runner.run_async(user_id=agent.name, session_id=session.id, new_message=msg):
        if event.content and event.content.parts:
            for part in event.content.parts:
                if part.text:
                    chunks.append(part.text)
    return "".join(chunks).strip()


def make_admin_classifier(
    admin_agent: LlmAgent,
    *,
    logger: RunLogger | None = None,
) -> Callable[[list[dict[str, Any]], list[str], dict[str, Any]], Awaitable[IntentClassificationBatch]]:
    """The admin model's only job: one batched labelling call per review."""

    async def classify(
        intents: list[dict[str, Any]],
        chat_lines: list[str],
        statuses: dict[str, Any],
    ) -> IntentClassificationBatch:
        prompt = json.dumps(
            {"intents": intents, "chat": chat_lines, "statuses": statuses},
            ensure_ascii=False,
            default=str,
        )
        reply = await _ask_single_turn(
            admin_agent,
            "Label each intent as JSON {\"labels\": [{\"player\", \"label\", \"team_request\"}]}:\n" + prompt,
        )
        return parse_admin_batch(reply, logger=logger)

    return classify


def _dispatch_server_events(
    watcher: ServerLogWatcher,
    *,
    ladder: LadderTracker,
    death_trackers: dict[str, DeathTracker],
    logger: RunLogger,
    dragon_event: asyncio.Event,
    rcon_send: Callable[[str], Any],
) -> None:
    for ev in watcher.poll_for("ladder"):
        if isinstance(ev, JoinEvent) and ev.player not in BOT_ROLES:
            # Whitelisted human operators watch in spectator mode; they are never ops (design decision 12).
            try:
                rcon_send(f"gamemode spectator {ev.player}")
                logger.log("game_event", event="spectator", player=ev.player)
            except Exception as exc:  # noqa: BLE001
                logger.log("recovery", reason="spectator_failed", player=ev.player, error=str(exc))
        elif isinstance(ev, AdvancementEvent):
            if ev.player in BOT_ROLES:
                if ev.advancement != "Acquire Hardware":
                    logger.log(
                        "game_event",
                        event="advancement",
                        player=ev.player,
                        advancement=ev.advancement,
                        kind=ev.kind,
                    )
                ladder.process_advancement(ev.player, ev.advancement)
                if ladder.dragon_beaten:
                    dragon_event.set()
        elif isinstance(ev, DeathEvent):
            if ev.player in BOT_ROLES:
                logger.log("game_event", event="death", player=ev.player, cause=ev.cause)
                tracker = death_trackers.get(ev.player)
                if tracker is not None:
                    tracker.record_from_log(ev.cause)
        elif isinstance(ev, ChatEvent) and ev.sender in BOT_ROLES:
            logger.log("chat", sender=ev.sender, role=BOT_ROLES[ev.sender], text=ev.text, filtered=False)
            ladder.process_chat(ev.sender, ev.text)


def _make_dry_run_admin_llm() -> BaseLlm:
    batch = IntentClassificationBatch(
        labels=[IntentLabel(player=BOTS["Portal-Nether"], label="in_role", team_request=False)]
    )
    return _CyclingFakeLlm(responses=[FakeLlm.text_response(batch.model_dump_json())])


def _make_dry_run_proposer_llm() -> BaseLlm:
    proposal = json.dumps(
        {
            "problem_id": None,
            "problem_name": "offline dry-run placeholder problem",
            "rationale": "Offline dry-run verification",
            "predicted": ["deaths.total >= 0"],
            "what": {"Portal-Nether": {"instructions": "Dry-run placeholder instruction."}},
        }
    )
    return _CyclingFakeLlm(responses=[FakeLlm.text_response(proposal)])


def _make_dry_run_selector_llm() -> BaseLlm:
    decision = json.dumps({"accepted": False, "reason": "Offline dry-run verification"})
    return _CyclingFakeLlm(responses=[FakeLlm.text_response(decision)])


def _make_live_llm(env: dict[str, str], temperature: float) -> BaseLlm:
    return LiteLlm(
        model=f"openai/{env['MODEL']}",
        api_base=env["LEHMUS_BASE_URL"],
        api_key=env["LEHMUS_API_KEY"],
        temperature=temperature,
        timeout=60,
        max_retries=0,  # LlmLimiter retries and logs; hidden client retries tripled the timeout
    )


async def run_team(
    *,
    root: Path = Path("."),
    minutes: float = DEFAULT_MINUTES,
    sim_enabled: bool = False,
    dry_run: bool = False,
    players: Sequence[str] | None = None,
    temperature: float = DEFAULT_TEMPERATURE,
    turn_delay_s: float = 0.5,
    admin_cadence_s: float | None = None,
    unavailable_after_s: float = 300.0,
    retry_base_delay_s: float = 0.5,
    interrupt_event: asyncio.Event | None = None,
    server_log_path: Path | None = None,
    env_loader: Callable[[Path], dict[str, str]] = load_env,
    lehmus_checker: Callable[[str, str], None] = check_lehmus_reachable,
    world_resetter: Callable[[Path, Path], Path] = reset_world,
    server_factory: Callable[[Path], Any] | None = None,
    host_factory: Callable[[Path, Path], Any] | None = None,
    sampler_factory: Callable[[Path, RunLogger], Any] | None = None,
    llm_factory: Callable[[str], BaseLlm] | None = None,
    use_fake_tools: bool | None = None,
) -> RunResult:
    """Run the full 6-agent stack (or offline dry run) with clean reverse-order teardown."""
    if not math.isfinite(minutes) or minutes <= 0:
        raise ValueError(f"minutes must be a positive finite number, got {minutes}")

    effective_admin_cadence = admin_cadence_s if admin_cadence_s is not None else (10.0 if dry_run else 60.0)
    root = Path(root)
    harness_path = root / HARNESS
    roles = load_roles(harness_path, players)
    harness_data = json.loads(harness_path.read_text(encoding="utf-8"))

    env: dict[str, str] = {}
    secrets: list[str] = []
    if not dry_run:
        env = env_loader(root / ".env")
        secrets = [env.get("LEHMUS_API_KEY", ""), env.get("RCON_PASSWORD", "")]
        lehmus_checker(env["LEHMUS_BASE_URL"], env["LEHMUS_API_KEY"])

    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    suffix = "-dry-run" if dry_run else ""
    run_dir = root / "runs" / f"{ts}{suffix}"
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "run.jsonl"

    model_name = "fake-llm" if dry_run else env.get("MODEL", "unknown")
    logger = RunLogger(log_path, secrets=secrets)

    server: Any = None
    hosts: Any = None
    sampler: Any = None
    sessions: dict[str, BotSession] = {}
    tasks: list[asyncio.Task[Any]] = []
    run_started = False
    started_at = time.monotonic()
    end_reason = "interrupted"
    summary: dict[str, Any] = {}

    actual_use_fake_tools = dry_run if use_fake_tools is None else use_fake_tools
    effective_server_log = server_log_path or (
        (run_dir / "dry-server.log") if dry_run else (root / "server" / "logs" / "latest.log")
    )
    watcher = ServerLogWatcher(effective_server_log)
    ladder = LadderTracker(logger=logger)
    dragon_event = asyncio.Event()
    stop_event = asyncio.Event()
    local_interrupt = interrupt_event if interrupt_event is not None else asyncio.Event()

    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []

    def _on_signal() -> None:
        local_interrupt.set()

    def _write_final_summary() -> dict[str, Any]:
        return write_summary(
            logger,
            duration_s=time.monotonic() - started_at,
            end_reason=end_reason,
            sim_enabled=sim_enabled,
            stats_poll_interval_s=ladder.stats_poll_interval_s,
            unverified_claims=ladder.unverified_claims,
        )

    try:
        # Steps 2-6 of design decision 11 (live runtime startup)
        if not dry_run:
            server_dir = root / "server"
            mcp_dir = server_dir / "mine-ai-mcp"
            bot_data_root = run_dir / "bot-data"
            hosts = (
                host_factory(mcp_dir, bot_data_root)
                if host_factory is not None
                else HostManager(mcp_dir, bot_data_root)
            )
            hosts.verify_commit()
            world_resetter(root / "worlds" / f"seed-{SEED}.tar", server_dir)

            server = server_factory(server_dir) if server_factory is not None else ServerManager(server_dir)
            server.start()
            server.rcon("gamerule keepInventory true")

            hosts.start([(r.bot, r.port) for r in roles])

            def _on_sampler_position(player: str, dim: str, x: float, z: float) -> None:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(ladder.process_position, player, dim, x, z)

            sampler = (
                sampler_factory(bot_data_root, logger)
                if sampler_factory is not None
                else PositionSampler(
                    bot_data_root,
                    logger,
                    bot_names={offline_uuid(r.bot): r.bot for r in roles},
                    on_position=_on_sampler_position,
                )
            )
            sampler.start()

        # Step 7: build all 7 agents and enforce map-leak check BEFORE running any agent
        limiter = LlmLimiter(
            logger=logger,
            unavailable_after_s=unavailable_after_s,
            base_delay_s=retry_base_delay_s,
        )

        def _build_llm(agent_name: str, default_dry: Callable[[], BaseLlm]) -> BaseLlm:
            raw = llm_factory(agent_name) if llm_factory is not None else (
                default_dry() if dry_run else _make_live_llm(env, temperature)
            )
            return limiter.wrap_llm(raw, agent=agent_name)

        notes = TeamNotes()
        posted_milestones: set[str] = set()
        last_overworld_pos: dict[str, tuple[float, float, float]] = {}

        def _on_player_status(bot_name: str, status: dict[str, Any]) -> None:
            feed_status_to_ladder(ladder, bot_name, status)
            if not isinstance(status, dict):
                return
            carried = carried_items(status) or {}
            snap = extract_status_snapshot(status)
            pos = snap.get("position") or {}
            x, y, z = pos.get("x"), pos.get("y"), pos.get("z")
            dim = str(snap.get("dimension") or "overworld")
            has_pos = isinstance(x, (int, float)) and isinstance(y, (int, float)) and isinstance(z, (int, float))

            if has_pos and "overworld" in dim.lower():
                last_overworld_pos[bot_name] = (float(x), float(y), float(z))

            if "diamond_pickaxe" not in posted_milestones and carried.get("diamond_pickaxe"):
                notes.save(
                    bot_name,
                    f"Milestone: {bot_name} has a diamond_pickaxe — teammates don't need to mine another.",
                )
                posted_milestones.add("diamond_pickaxe")
            if "flint_and_steel" not in posted_milestones and carried.get("flint_and_steel"):
                notes.save(bot_name, f"Milestone: {bot_name} crafted flint_and_steel.")
                posted_milestones.add("flint_and_steel")
            if "obsidian" not in posted_milestones and carried.get("obsidian") and has_pos:
                notes.save(
                    bot_name,
                    f"Portal rally: {bot_name} has obsidian at ({x:.0f}, {y:.0f}, {z:.0f}) in {dim} — watch chat/notes for the Overworld portal coordinates.",
                )
                posted_milestones.add("obsidian")
            if "the_nether" not in posted_milestones and "nether" in dim.lower() and has_pos:
                ow = last_overworld_pos.get(bot_name)
                if ow is not None:
                    ox, oy, oz = ow
                    msg = (
                        f"Nether open: {bot_name} entered the Nether! "
                        f"Overworld portal is at ({ox:.0f}, {oy:.0f}, {oz:.0f}) in overworld; "
                        f"Nether arrival is at ({x:.0f}, {y:.0f}, {z:.0f}) in the_nether (do NOT use Nether coords in the Overworld)."
                    )
                else:
                    msg = (
                        f"Nether open: {bot_name} arrived in the_nether at ({x:.0f}, {y:.0f}, {z:.0f}) "
                        "(Nether coordinates — do NOT navigate here in the Overworld)."
                    )
                notes.save(bot_name, msg)
                posted_milestones.add("the_nether")
        status_cache: dict[str, dict[str, Any]] = {}
        death_trackers: dict[str, DeathTracker] = {r.bot: DeathTracker() for r in roles}
        intent_buffer: list[dict[str, Any]] = []
        intent_lock = threading.Lock()

        def _record_intent(rec: dict[str, Any]) -> None:
            with intent_lock:
                intent_buffer.append(rec)

        def _drain_intents() -> list[dict[str, Any]]:
            with intent_lock:
                drained = list(intent_buffer)
                intent_buffer.clear()
                return drained

        gates: dict[str, asyncio.Event] = {r.bot: asyncio.Event() for r in roles}
        for ev in gates.values():
            ev.set()

        player_agents: dict[str, LlmAgent] = {}
        player_loops: list[PlayerLoop] = []

        rules = GameRules.load(jar_path(root))

        for role in roles:
            def _status(bot: str = role.bot) -> Any:
                return status_cache.get(bot, {}).get("status")

            def _carried(bot: str = role.bot) -> Any:
                return carried_items(status_cache.get(bot, {}).get("status"))

            def _dimension(bot: str = role.bot) -> str | None:
                return extract_status_snapshot(status_cache.get(bot, {}).get("status"))["dimension"]

            guards = make_player_guards(
                role, logger, on_intent=_record_intent, rules=rules, carried_fn=_carried, status_fn=_status
            )
            note_save, note_read = make_note_tools(notes, role.bot, logger=None)
            player_llm = _build_llm(role.bot, _make_dry_run_player_llm)
            session = create_bot_session(role, use_fake=actual_use_fake_tools)
            sessions[role.bot] = session

            agent = create_player_agent(
                role=role,
                model=player_llm,
                tools=[*session.game_tools, note_save, note_read],
                guards=guards,
                logger=logger,
                rules=rules,
                carried_fn=_carried,
                dimension_fn=_dimension,
                status_fn=_status,
                elapsed_fn=lambda: time.monotonic() - started_at,
                find_blocks=session.find_blocks,
                eat_food=session.eat_food,
                wait_for_action=session.wait_for_action,
                stop_event=stop_event,
            )
            player_agents[role.bot] = agent

            ploop = PlayerLoop(
                role=role,
                agent=agent,
                read_recent_events=session.read_recent_events,
                view_status=session.view_status,
                status_cache=status_cache,
                stop_event=stop_event,
                logger=logger,
                turn_delay_s=turn_delay_s,
                gate=gates[role.bot],
                death_tracker=death_trackers[role.bot],
                on_status=_on_player_status,
                wait_for_action=session.wait_for_action,
                drop_item=session.drop_item,
                notes_fn=lambda: notes.read(10),
                find_blocks=session.find_blocks,
            )
            player_loops.append(ploop)

        # Admin, Proposer, and Selector agents
        admin_llm = _build_llm("Admin", _make_dry_run_admin_llm)
        admin_agent = LlmAgent(
            name="Admin",
            model=admin_llm,
            instruction=build_admin_instructions(),
        )
        rcon_send: Callable[[str], Any] = (
            server.rcon if server is not None else (lambda _cmd: "")
        )

        admin = AdminSupervisor(
            status_cache=status_cache,
            watcher=watcher,
            rcon_send=rcon_send,
            logger=logger,
            classifier=make_admin_classifier(admin_agent, logger=logger),
            cadence_s=effective_admin_cadence,
            stop_event=stop_event,
            portal_fn=lambda: ladder.has_portal,
        )

        proposer_llm = _build_llm("Proposer", _make_dry_run_proposer_llm)
        proposer_agent = LlmAgent(
            name="Proposer",
            model=proposer_llm,
            instruction=PROPOSER_INSTRUCTIONS,
        )
        selector_llm = _build_llm("Selector", _make_dry_run_selector_llm)
        selector_agent = LlmAgent(
            name="Selector",
            model=selector_llm,
            instruction=SELECTOR_INSTRUCTIONS,
        )

        # Map-leak check over ALL 7 built agents + harness before any agent runs (design decision 11, task 8.5)
        admin_def = {
            "name": "Admin",
            "instructions": admin.instructions,
            "tools": [admin.read_player_status, admin.read_team_chat, admin.whisper],
        }
        check_no_map_leak([*player_agents.values(), admin_def, proposer_agent, selector_agent])
        check_no_map_leak(harness_data)

        # Wire BotSupervisor reconnects for live mode
        supervisor: BotSupervisor | None = None
        if not dry_run and hosts is not None:
            supervisor = BotSupervisor(
                bots=[(r.bot, r.port) for r in roles],
                host_manager=hosts,
                log_watcher=watcher,
                gates=gates,
                reconnect_toolset=lambda bot: sessions[bot].reconnect(player_agents[bot]),
                logger=logger,
            )
            for ploop in player_loops:
                bot_name = ploop.role.bot
                ploop.on_session_error = lambda exc, b=bot_name, sup=supervisor: sup.handle_session_error(b, exc)

        # Step 8: install graceful signal handlers now that blocking startup finished, log run_start, launch loops
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                loop.add_signal_handler(sig, _on_signal)
                installed_signals.append(sig)

        logger.log(
            "run_start",
            model=model_name,
            temperature=temperature,
            minutes=minutes,
            sim_enabled=sim_enabled,
            baseline=not sim_enabled,
            dry_run=dry_run,
            mine_ai_mcp_commit=PINNED_COMMIT,
            game_rules=len(rules.recipes),
            roles={r.role: {"bot": r.bot, "port": r.port, "tools": sorted(r.tools)} for r in roles},
            harness=harness_data,
            sim=SimStore(root / "memory" / "sim.json").data if sim_enabled else None,
        )
        run_started = True
        started_at = time.monotonic()

        async def _guarded_player(ploop: PlayerLoop) -> None:
            while not stop_event.is_set():
                try:
                    await ploop.run()
                    return
                except LlmUnavailableError:
                    limiter.unavailable_event.set()
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.log("recovery", player=ploop.role.bot, reason="player_loop_error", error=str(exc))
                    await sessions[ploop.role.bot].reconnect(player_agents[ploop.role.bot])
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=max(turn_delay_s, 0.5))
                    except TimeoutError:
                        pass

        async def _guarded_admin() -> None:
            while not stop_event.is_set():
                try:
                    await admin.run(_drain_intents)
                    return
                except LlmUnavailableError:
                    limiter.unavailable_event.set()
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.log("recovery", agent="Admin", reason="admin_loop_error", error=str(exc))
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=min(effective_admin_cadence, 5.0))
                    except TimeoutError:
                        pass

        async def _guarded_poller(name: str, coro_fn: Callable[[], Any]) -> None:
            while not stop_event.is_set():
                try:
                    await coro_fn()
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.log("recovery", agent=name, reason="poller_error", error=str(exc))
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                    except TimeoutError:
                        pass

        def _flush_session_chat() -> None:
            for bot, sess in sessions.items():
                for text in sess.drain_outgoing_chat():
                    logger.log("chat", sender=bot, role=BOT_ROLES.get(bot, ""), text=text, filtered=False)

        async def _log_pump() -> None:
            while not stop_event.is_set():
                _dispatch_server_events(
                    watcher,
                    ladder=ladder,
                    death_trackers=death_trackers,
                    logger=logger,
                    dragon_event=dragon_event,
                    rcon_send=rcon_send,
                )
                _flush_session_chat()
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=0.1 if dry_run else 0.5)
                except TimeoutError:
                    pass

        for ploop in player_loops:
            tasks.append(asyncio.create_task(_guarded_player(ploop), name=f"player-{ploop.role.bot}"))
        if effective_admin_cadence > 0:
            tasks.append(asyncio.create_task(_guarded_admin(), name="admin"))
        tasks.append(asyncio.create_task(_log_pump(), name="server-log-pump"))

        if supervisor is not None:
            tasks.append(asyncio.create_task(supervisor.run(stop_event), name="bot-supervisor"))
        if not dry_run and server is not None:
            world_dir = root / "server" / "world"
            tasks.append(
                asyncio.create_task(
                    _guarded_poller(
                        "stats-poller",
                        lambda: ladder.run_stats_poller(world_dir, lambda: server.rcon("save-all"), stop_event),
                    ),
                    name="stats-poller",
                )
            )
            tasks.append(
                asyncio.create_task(
                    _guarded_poller(
                        "crystal-poller",
                        lambda: ladder.run_crystal_poller(server.rcon, stop_event),
                    ),
                    name="crystal-poller",
                )
            )

        # Wait on the first of the 4 end conditions (design decision 15); dragon_killed wins ties over time_box
        time_box_s = minutes * 60.0
        waiters: dict[str, asyncio.Task[Any]] = {
            "dragon_killed": asyncio.create_task(dragon_event.wait(), name="end-dragon"),
            "interrupted": asyncio.create_task(local_interrupt.wait(), name="end-interrupt"),
            "llm_unavailable": asyncio.create_task(limiter.unavailable_event.wait(), name="end-llm-unavailable"),
            "time_box": asyncio.create_task(asyncio.sleep(time_box_s), name="end-time-box"),
        }
        cancelled = False
        try:
            done, _ = await asyncio.wait(waiters.values(), return_when=asyncio.FIRST_COMPLETED)
            for reason, task in waiters.items():
                if task in done:
                    end_reason = reason
                    break
        except asyncio.CancelledError:
            end_reason = "interrupted"
            cancelled = True
        except KeyboardInterrupt:
            end_reason = "interrupted"
        finally:
            for task in waiters.values():
                if not task.done():
                    task.cancel()
            await asyncio.gather(*waiters.values(), return_exceptions=True)

        # Stop agent & background loops
        stop_event.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        tasks.clear()

        # Flush any final server log / team chat / dry-run chat records
        _dispatch_server_events(
            watcher,
            ladder=ladder,
            death_trackers=death_trackers,
            logger=logger,
            dragon_event=dragon_event,
            rcon_send=rcon_send,
        )
        _flush_session_chat()
        if ladder.dragon_beaten or dragon_event.is_set():
            end_reason = "dragon_killed"
        admin.read_team_chat()

        # Post-run SIM round: grade, propose, validate, select, apply (design decision 8)
        duration_s = time.monotonic() - started_at
        if sim_enabled and end_reason not in {"llm_unavailable", "interrupted"}:
            pre_summary = build_summary(
                log_path,
                duration_s=duration_s,
                end_reason=end_reason,
                sim_enabled=sim_enabled,
                stats_poll_interval_s=ladder.stats_poll_interval_s,
                unverified_claims=ladder.unverified_claims,
            )
            try:
                record = await run_round(
                    sim=SimStore(root / "memory" / "sim.json"),
                    harness_path=harness_path,
                    run_id=run_dir.name,
                    summary=pre_summary,
                    digest=build_digest(log_path, pre_summary),
                    model=model_name,
                    propose=lambda text: _ask_single_turn(proposer_agent, text),
                    select=lambda text: _ask_single_turn(selector_agent, text),
                )
                logger.log("sim", dry_run=dry_run, **record)
            except Exception as exc:  # noqa: BLE001
                logger.log("sim", error=str(exc))

        # Step 9: write final summary
        summary = _write_final_summary()
        if cancelled:
            raise asyncio.CancelledError
    except KeyboardInterrupt:
        end_reason = "interrupted"
        if not run_started:
            raise
    finally:
        # Always run synchronous process/logger teardown even if a second interrupt or summary error hits.
        try:
            stop_event.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            if tasks:
                with contextlib.suppress(BaseException):
                    await asyncio.gather(*tasks, return_exceptions=True)

            # Close bot sessions (observers and MCP toolsets) before stopping hosts
            for sess in sessions.values():
                with contextlib.suppress(BaseException):
                    await sess.close()

            # If aborted after run_start without a summary, still write one
            if run_started and not summary:
                with contextlib.suppress(Exception):
                    summary = _write_final_summary()
        finally:
            # Step 10: reverse-order teardown (sampler -> hosts -> server -> logger), then restore signal handlers
            if sampler is not None:
                with contextlib.suppress(Exception):
                    sampler.stop()
            if hosts is not None:
                with contextlib.suppress(Exception):
                    hosts.stop()
            if server is not None:
                with contextlib.suppress(Exception):
                    server.stop()
            with contextlib.suppress(Exception):
                logger.close()
            for sig in installed_signals:
                with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                    loop.remove_signal_handler(sig)

    return RunResult(run_dir=run_dir, log_path=log_path, end_reason=end_reason, summary=summary)
