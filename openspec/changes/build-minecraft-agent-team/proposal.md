# Proposal

## Why

The AI Engineering group project (deadline 18.12.2026) requires a fully agentic multi-agent system: at least three different agents, a multi-agent orchestration pattern, at least one tool call, built with an agent framework and runnable without errors. Following *A team of Gemini 4 Argon agents beats Minecraft* (arXiv 2610.22319), this is a **feasibility study**: can a team of LLM agents running an open model on Lehmus AI make verified progress in Minecraft toward defeating the Ender Dragon, and does Self-Improvement Memory (SIM, arXiv 2611.18856) change the team's behaviour from run to run?

The results are descriptive. With a single seed, one candidate edit per round, few runs and a small model, the study does not claim a statistically measured effect of SIM. The contribution is the system and its evidence-checked measurements.

**Metrics, fixed before the experiment runs:**
- **Primary:** highest ladder step reached, and time to each reached step.
- **Secondary:** deaths by cause, refused actions by type, admin whispers, and the agreement rate between the admin's drift labels and a human-labelled sample.

## What Changes

- New Python project built on **Google ADK**. All agents use **Qwen3.8-Flash-Next-NVFP4** on Lehmus AI.
- **Game runtime:**
  - A Minecraft Java 1.21.4 server on seed `97996358` (the world of the mine-ai-mcp `beat-the-game` run), difficulty Easy.
  - Each run starts from a fresh copy of the world.
  - There is one **mine-ai-mcp** host per player bot. mine-ai-mcp is an external dependency pinned to a commit. It is cloned outside the repository's tracked files and is never copied into the repo or patched.
- **Three player agents** with fixed roles (Portal-Nether, Miner-Smith, Pearls-Navigator), playing as the bots `Fireboy`, `WillSmith` and `Vihreakuula`. The Pearls-Navigator also gathers food, wood and supplies for the team, and the whole team goes into the Nether together for the fortress and blaze rods.
  - Every player has the tools needed to observe, move, survive and do basic work. Only specialised ladder actions are restricted to a role.
  - Players coordinate only through public in-game chat. Each chat line they read is labelled with the sender's role.
- **Admin agent:** a supervisor with no bot of its own.
  - It observes the players' intents, actions and cached status, plus public chat from the server log.
  - Its only action is a whisper, sent over RCON as `msg <player> <text>`, that tells a player to get back to its role.
  - If an early test shows RCON whispers don't reach the bots as whispers, a small Mineflayer bot sends them instead.
- **Intent trace:** every tool call carries a one-line intent in mine-ai-mcp's required `rationale` field. A call without a valid rationale is refused in code. Intents go to the run log and live view, not to game chat.
- **Two-layer memory:**
  - During a run, players share notes through our own run-scoped `team_note_save` and `team_note_read` tools. mine-ai-mcp's `note_save` and `note_read` are private to each bot and persistent, so they are not used.
  - Between runs, SIM is kept by a **Proposer** agent and a **Selector** agent.
    - They edit the players' harness: prompts, role instructions, and tool filters within a fixed pool of allowed tools.
    - They record each problem, edit, prediction, observed outcome and provenance.
    - They see a cleaned run summary with no positions, notes or location text, because every run uses the same seed.
- **Bounded context and resilience:**
  - Each player keeps a bounded conversation history and a cap on model calls per turn.
  - LLM errors are retried with backoff under a shared concurrency limit.
  - A disconnected bot or crashed host is handled without stopping the run.
  - Runs end on a 30-minute time-box (configurable), a dragon kill, an operator interrupt, or the LLM becoming unavailable.
- **Run logging and metrics:** every run writes a structured log. Progress is scored on the paper's 13-step ladder (stone tools to Ender Dragon). Each step is checked against server-side evidence (server log advancements, server stats files and RCON queries), never against agent claims.
- **Offline check:** a test suite and a dry-run mode run without Lehmus or a Minecraft server, so reviewers can confirm the code runs. They use a fake game toolset and a fake model.
- **World view:** a read-only sampler records each bot's position and explored area from its host's SQLite data, for plots and the step-12 check. The live 2D web map, replay and the automated human-spectator setup are **won't do unless time allows**. The server stays vanilla.
- **Sender filter:** players and the admin only receive chat from the three player bots and whispers from `Rcon` (the admin's RCON whispers). A bot's own outgoing chat is dropped. Anything else, such as a human spectator's chat, is filtered in code and logged.
- **No pre-scouted knowledge:** no prompt, note or memory may contain coordinates, routes or locations taken from the mine-ai-mcp dataset, any seed map or an earlier run. General game knowledge that holds in every world, such as "diamonds are most common near Y=-58", is allowed.
- **Repo hygiene:** the repo will be public, so the Lehmus API key lives only in `.env`. The course documents and the `mine-ai-mcp-main/` checkout are git-ignored.

**Priorities:** about 11 days remain before the deadline.
- **Must ship:**
  - foundation and game runtime
  - player agents and a minimal admin
  - run logging with ladder verification
  - SIM
  - the position sampler
  - resilience, the dry run and the launcher
  - the experiment runs

  Together these cover every course requirement and the research question.
- **Won't do unless time allows:** the web map with replay, the automated human-spectator setup and the map documentation. The terminal live view and plots made from `run.jsonl` cover the report.
- **Checkpoints:**
  - 12.12: first full 4-player run
  - 13.12: feature freeze
  - 14.12: smoke run and tuning
  - 15.–16.12: experiment chain
  - 17.–18.12: report and slides

**Settled:**
- Runs are time-boxed at 30 minutes by default.
- The series is 3 SIM-off baselines, then 6–7 consecutive SIM-on runs.
- The starting tool lists per role are set in design decision 3 and tuned after the smoke run.

## Capabilities

### New Capabilities
- `game-runtime`: the Minecraft server, the world seed and its reset between runs, and the mine-ai-mcp hosts (one per player). Also starting and stopping the whole stack, run end conditions, recovery from LLM, host and bot failures, and the offline dry-run mode.
- `player-agents`: the four role-bound player agents. Covers:
  - their prompts and per-role tool filters
  - chat coordination and its rate limit
  - the intent rule (mine-ai-mcp's `rationale`)
  - one game action per model response
  - bounded context
  - handling of mine-ai-mcp's asynchronous actions
  - recovery after death
  - in-run shared notes
- `admin-supervisor`: the admin agent. Covers what the admin may observe, the whisper-only action surface, and how role drift is detected and corrected.
- `sim-memory`: Self-Improvement Memory between runs. Covers the problem, attempt and outcome record, the Proposer and Selector agents, predictions checked against the next run, and how the evolved harness is applied to the players.
- `run-logging`: per-run structured logs and the live view of intents, actions, chat, whispers and events. Also the 13-step ladder metric verified from server-side evidence, and the run summary used by SIM and the report.
- `world-view`: the operator-only view of the run. Covers:
  - position sampling without side effects
  - the live and replayable 2D map per dimension (won't do unless time allows)
  - the rule that the map shows only in-run knowledge
  - the whitelisted human spectator

### Modified Capabilities
_None. This is the first change in an empty project._

## Impact

- **New code:** a Python package (`src/mcteam/`, managed with uv) with the ADK agents, orchestration, SIM, logging and start scripts.
- **External dependencies:**
  - Google ADK, with LiteLLM to reach the OpenAI-compatible Lehmus endpoint
  - mine-ai-mcp, cloned at a pinned commit into the git-ignored `server/` directory and run with Bun 1.4+
  - a Minecraft Java 1.21.4 server, needing Java 21
  - Mineflayer only if the RCON whisper test fails
- **Infrastructure:**
  - Lehmus AI is reachable only from the University network or VPN.
  - A full run needs one machine running the server, 4 mine-ai-mcp hosts and 7 ADK agents.
- **Deliverables this feeds:** the final report (`.docx`), the agents table (`.pptx`) and a public GitHub repository.
