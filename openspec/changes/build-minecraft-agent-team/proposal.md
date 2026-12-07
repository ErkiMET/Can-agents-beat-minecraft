# Proposal

## Why

The AI Engineering group project (deadline 18.12.2026) requires a fully agentic multi-agent system: at least three different agents, a multi-agent orchestration pattern, at least one tool call, built with an agent framework and runnable without errors. We want to test whether a team of LLM agents running an open model on Lehmus AI can play Minecraft toward defeating the Ender Dragon, following *A team of Gemini 4 Argon agents beats Minecraft* (arXiv 2610.22319), and whether Self-Improvement Memory (SIM, arXiv 2611.18856) helps the team improve from run to run.

## What Changes

- New Python project built on **Google ADK**. All agents use **Qwen3.8-Flash-Next-NVFP4** on Lehmus AI.
- **Game runtime:** a Minecraft Java 1.21.4 server on seed `97996358` (the world of the mine-ai-mcp `beat-the-game` run), difficulty Easy. Each run starts from a fresh copy of the world. There is one **mine-ai-mcp** host per player bot. mine-ai-mcp is an external, pinned dependency and is not copied into this repo.
- **Four player agents** with fixed roles (Gatherer, Miner-Smith, Portal-Nether, Pearls-Navigator). Each sees only the mine-ai-mcp tools its role needs. Players coordinate only through public in-game chat.
- **Admin agent:** a supervisor with its own Mineflayer bot in spectator mode. It reads public chat and the players' status. Its only way to act is a whisper tool that tells a player to get back to its role.
- **Intent trace:** before every action, a player states a short intent line. A tool call without one is rejected. Intents go to the run log and live view, not to game chat.
- **Two-layer memory:**
  - During a run, players share notes through our own run-scoped `team_note_save` and `team_note_read` tools. mine-ai-mcp's `note_save` and `note_read` are private to each bot and persistent, so they are not used.
  - Between runs, SIM is kept by a **Proposer** agent and a **Selector** agent. They edit the players' harness (prompts, role instructions, tool filters within a fixed pool of allowed tools) and record each problem, edit, prediction, observed outcome and provenance. They see a cleaned run summary with no positions, notes or location text, because every run uses the same seed.
- **Bounded context and resilience:** each player keeps a bounded conversation history and a cap on model calls per turn. LLM errors are retried with backoff under a shared concurrency limit, and a disconnected bot or crashed host is handled without stopping the run. Runs end on a time-box, a dragon kill or an interrupt.
- **Run logging and metrics:** every run writes a structured log. Progress is scored on the paper's 13-step ladder (stone tools to Ender Dragon), checked against server-side evidence (server log advancements, server stats files and RCON queries) rather than agent claims.
- **Offline check:** a test suite and a dry-run mode with a fake game host and a fake model run without Lehmus or a Minecraft server, so reviewers can confirm the code runs.
- **World view:** operators can watch the bots on a live 2D top-down map with trails and death and ladder markers. The map is fed by a read-only sampler of each host's SQLite status and can replay finished runs. Operators can also join the LAN server with their own Minecraft client in spectator mode. The server stays vanilla.
- **Sender filter:** players and the admin only receive chat from the four player bots and whispers from the admin bot. Anything else, such as a human spectator's chat, is filtered in code and logged.
- **No pre-scouted knowledge:** no prompt, note or memory may contain coordinates, routes or locations taken from the mine-ai-mcp dataset, any seed map or an earlier run. General game knowledge that holds in every world, such as "diamonds are most common near Y=-58", is allowed.
- **Repo hygiene:** the repo will be public, so the Lehmus API key lives only in `.env`. The course documents and the `mine-ai-mcp-main/` checkout are git-ignored.

**Priorities:** about 11 days remain before the deadline, so work is split into two tiers.
- **Must ship:** foundation, game runtime, player agents, a minimal admin, run logging with ladder verification, SIM, the launcher and the experiment runs. Together these cover every course requirement and the research question.
- **Stretch:** the web map with replay and the automated human-spectator setup. The terminal live view and plots made from `run.jsonl` cover the report if the stretch work is cut.

**To confirm:**
- run length, whether time-boxed (proposed: 45-60 min) or open-ended
- final tool subsets per role

## Capabilities

### New Capabilities
- `game-runtime`: the Minecraft server, the world seed and its reset between runs, and the mine-ai-mcp hosts (one per player). Also starting and stopping the whole stack, run end conditions, recovery from LLM, host and bot failures, and the offline dry-run mode.
- `player-agents`: the four role-bound player agents. Covers their prompts, per-role tool filters, chat coordination and its rate limit, the intent-before-action rule, one game action per model response, bounded context, handling of mine-ai-mcp's asynchronous actions, recovery after death, and in-run shared notes.
- `admin-supervisor`: the admin agent and its spectator bot. Covers what the admin may observe, the whisper-only action surface, and how role drift is detected and corrected.
- `sim-memory`: Self-Improvement Memory between runs. Covers the problem, attempt and outcome record, the Proposer and Selector agents, predictions checked against the next run, and how the evolved harness is applied to the players.
- `run-logging`: per-run structured logs and the live view of intents, actions, chat, whispers and events. Also the 13-step ladder metric verified from the server log, and the run summary used by SIM and the report.
- `world-view`: the operator-only visual view of the run. Covers position sampling without side effects, the live and replayable 2D map per dimension, the rule that the map shows only in-run knowledge, and the whitelisted human spectator.

### Modified Capabilities
_None. This is the first change in an empty project._

## Impact

- **New code:** Python package with the ADK agents, orchestration, SIM, logging and start scripts. A small Node.js script runs the admin's Mineflayer bot.
- **External dependencies:**
  - Google ADK, with LiteLLM to reach the OpenAI-compatible Lehmus endpoint
  - mine-ai-mcp, pinned to a commit and run with Bun 1.4+
  - Mineflayer, for the admin bot
  - a Minecraft Java 1.21.4 server, needing Java 21
- **Infrastructure:**
  - Lehmus AI is reachable only from the University network or VPN.
  - A full run needs one machine running the server, 4 mine-ai-mcp hosts, the admin bot and 7 ADK agents.
- **Deliverables this feeds:** the final report (`.docx`), the agents table (`.pptx`) and a public GitHub repository.
