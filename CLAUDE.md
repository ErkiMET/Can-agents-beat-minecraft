# CLAUDE.md

This file guides Claude Code (claude.ai/code) when working in this repository.

## Project

**Can agents beat Minecraft?** This is a University of Oulu AI Engineering group project (3 students), due **18.12.2026**. A team of LLM agents built with **Google ADK** (Python) plays Minecraft through **mine-ai-mcp** tools and tries to defeat the Ender Dragon. Course requirements: at least 3 agents, a multi-agent orchestration pattern, at least 1 tool call, an agent framework, code that runs without errors, and a **public** GitHub repo. Code from course assignments 2 and 3 must not be reused.

**Status:** implementation is in progress (spec-driven with OpenSpec).

## Where the plan lives

- `openspec/changes/build-minecraft-agent-team/`: the active change. It is the source of truth until it is archived.
  - `proposal.md`: why and what
  - `specs/<capability>/spec.md`: required behavior for `game-runtime`, `player-agents`, `admin-supervisor`, `sim-memory`, `run-logging` and `world-view`
  - `design.md`: technical decisions with alternatives, risks and open questions
  - `tasks.md`: the implementation checklist. Tick a box (`- [x]`) only after its stated verification passes.
- Read the relevant spec and design decision before implementing a task. If the code needs to differ from the plan, update the plan first with `/openspec-update-change`. Don't let them drift apart silently.
- Workflow: `/openspec-explore` (think) → `/openspec-propose` (plan) → `/openspec-apply-change` (build) → `/openspec-archive-change` (merge into `openspec/specs/`).

## System at a glance

- **3 player agents** with fixed roles: Portal-Nether (`Fireboy`, the only diamond miner: it makes its own diamond pickaxe for the obsidian), Miner-Smith (`WillSmith`: iron gear, armor, shields and gold boots for the team), and Pearls-Navigator (`Vihreakuula`, also gathers and cooks food for the team, gathers wood and supplies and prepares the Nether trip). The whole team goes into the Nether together for the fortress and blaze rods. Nobody gathers wool until the stronghold beds (design decision 3).
  - Each has its own mine-ai-mcp host and bot. Hosts listen on ports 25575-25577, in that order. Bot names live only in the role definitions, and everything else is derived from them.
  - Each player sees only its role's tools, via an ADK `tool_filter` plus a callback guard. The basic survival, observation, hand-over and portal-travel tools are common to all roles. Only specialised ladder actions are role-specific (design decision 3).
  - Players coordinate only through public in-game chat. The loop labels each chat line with the sender's role.
  - **Planned, not built yet (tasks 7.1e and 7.1f):** code adds a team board to every prompt: base, shared chest, reached ladder steps and the player's next step. Every player makes its own stone tools, and the work is split from iron onwards (design decision 18).
  - Recipes, mob drops and tool requirements are looked up in code from the vanilla server jar, not left to the model's memory (design decision 17).
- **Admin agent:** a supervisor with no bot of its own. It observes read-only, from the orchestrator's trace, the status cache and server-log chat. Its only game action is `whisper(player, text)`, sent as RCON `msg` (confirmed by task 4.1: arrives from `Rcon`) and used to correct role drift. If the RCON gate test fails, a fallback Mineflayer bot sends whispers (design decision 7).
- **Proposer and Selector agents:** they run between runs and evolve the players' harness with SIM (Self-Improvement Memory, arXiv 2611.18856). Players see only the harness, never the SIM history.
- **Orchestration** has two levels: in-game group chat with a supervisor, and a propose → select pipeline between runs.
- **Model:** all agents use `Qwen3.8-Flash-Next-NVFP4` on Lehmus AI, through ADK's LiteLLM wrapper (OpenAI-compatible).
- **World:**
  - Minecraft Java 1.21.4, seed `97996358`, difficulty **Easy**. Never Peaceful: blazes and endermen don't spawn.
  - Each run starts from a fresh copy of the world.
- **Metric:** the 13-step ladder, from stone tools to the Ender Dragon. It is verified from server-side evidence, never from agent claims.

## Hard rules

- **Secrets:** the Lehmus API key lives only in `.env`, which is git-ignored. Never print, log, commit or hard-code it, and never read `.env` back into the conversation. Logs pass through a redaction filter.
- **Public repo:** course documents (`*.odt`, `*.pdf`, `*.docx`, `*.pptx`) and the `mine-ai-mcp-main/` checkout are git-ignored. Check `git status` before committing.
- **No pre-scouted knowledge:** no prompt, note, harness edit or memory may contain coordinates, routes or structure locations from the mine-ai-mcp dataset, seed maps or anything outside the current run. The team chose "knowledge level A" deliberately. The rule lookup may read only recipes, entity drops and their tags from the server jar, never structure, chest-loot or world-generation data.
- **mine-ai-mcp** is an external dependency, pinned to commit `95fe7572f8931f8afb4e002d9fac165ad2858f72`. `prepare-world` clones it into the git-ignored `server/mine-ai-mcp/`, and hosts run from there with `bun`. Every run checks the clone's commit. Don't copy its source into the tracked repo, and don't patch it.
- **Intent before action:** every tool call must carry a one-line intent in mine-ai-mcp's required `rationale` argument (1–200 characters). It is enforced in code: an empty rationale is refused, an over-long one is cut to 200 characters, and there is one game action per model response. Intents go to the run log and live view, never to game chat.
- **Weak-model design:** prefer hard checks in code (callbacks, validators, thresholds) over trusting the model to follow instructions.

## mine-ai-mcp facts that shape the code

- **Foreground actions are asynchronous.**
  - Submit with `submission_id` and a short `wait_timeout_ms`. If the result is `pending`, poll `wait_for_action` (at most 120 s per call).
  - A new action is refused with `RESULT_NOT_RETRIEVED` until the previous result has been read.
  - Set the MCP HTTP timeout above the longest wait.
- **`read_recent_events` advances that bot's read cursor.** Only the player loop calls it, once per turn in JSON mode (task 7.1e will make it once before every model call). The model never gets the tool, and the admin never connects to a player's host.
- **`send_message` is public chat only** and rejects text starting with `/`. Whispers can be received (event channel `whisper`) but not sent through mine-ai-mcp, so the admin whispers over RCON instead. A bot's own chat comes back with `direction: "outgoing"`, and the sender filter drops it.
- **Sessions** are closed after 30 minutes without traffic. Reconnect the toolset after a pause.
- **The host flag is `--listen-port`.** Each bot's database is `<data-root>/<world-id>/bots/<bot-id>/bot-data.sqlite`, in WAL mode.
- **`note_save` and `note_read` are private to each bot and persistent.** Shared team notes are our own run-scoped tool. Each run gives every host a fresh `--data-root`.
- **Requirements:** uv, Python 3.12+, Bun 1.4+, Java 21 for the server, and the University network or VPN for Lehmus. Node 24.15+ is needed only if task 1.4 finds the host needs it.

## Commands

- `openspec list` / `openspec status --change build-minecraft-agent-team`: show plan state.
- `openspec validate build-minecraft-agent-team --strict`: validate the change after editing it.
- `uv run pytest`
- `uv run ruff check` (linter)
- `uv run ty check` (type checker and language server)
- `uv run python -m mcteam prepare-world`
- Planned (see `design.md` decision 11):
  - `uv run python -m mcteam run [--minutes N] [--sim on|off] [--players ROLES] [--dry-run]`, where `--minutes` defaults to 30 and `--sim` defaults to `off`

## Git workflow

Every change reaches `main` through a pull request:

1. Branch from an up-to-date `main`, one branch per issue: `git switch -c <issue-number>-<slug>`.
2. Push the branch and open a draft PR (`gh pr create --draft`). Fill in the template: `Closes #<issue>` and the `tasks.md` items the PR ticks.
3. Merge with `gh pr merge <pr> --merge --delete-branch` once the user approves.

A checked-in hook (`.claude/hooks/block_push_to_main.py`) refuses any `git push` to `main` or to branches not matching `<issue-number>-<slug>`. When it fires, push a matching issue branch instead.

## Logs

Every run writes `runs/<timestamp>/run.jsonl`, the analysis output for the report. Keep the schema stable: add fields, never rename them. Record types and summary fields are defined in `specs/run-logging/spec.md` and design decision 10.
