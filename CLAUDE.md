# CLAUDE.md

This file guides Claude Code (claude.ai/code) when working in this repository.

## Project

**Can agents beat Minecraft?** This is a University of Oulu AI Engineering group project (3 students), due **18.12.2026**. A team of LLM agents built with **Google ADK** (Python) plays Minecraft through **mine-ai-mcp** tools and tries to defeat the Ender Dragon. Course requirements: at least 3 agents, a multi-agent orchestration pattern, at least 1 tool call, an agent framework, code that runs without errors, and a **public** GitHub repo. Code from course assignments 2 and 3 must not be reused.

**Status:** planning is done; there is no implementation yet. Work is spec-driven with OpenSpec.

## Where the plan lives

- `openspec/changes/build-minecraft-agent-team/`: the active change. It is the source of truth until it is archived.
  - `proposal.md`: why and what
  - `specs/<capability>/spec.md`: required behavior for `game-runtime`, `player-agents`, `admin-supervisor`, `sim-memory`, `run-logging` and `world-view`
  - `design.md`: technical decisions with alternatives, risks and open questions
  - `tasks.md`: the implementation checklist. Tick a box (`- [x]`) only after its stated verification passes.
- Read the relevant spec and design decision before implementing a task. If the code needs to differ from the plan, update the plan first with `/openspec-update-change`. Don't let them drift apart silently.
- Workflow: `/openspec-explore` (think) → `/openspec-propose` (plan) → `/openspec-apply-change` (build) → `/openspec-archive-change` (merge into `openspec/specs/`).

## System at a glance

- **4 player agents** with fixed roles: Gatherer, Miner-Smith, Portal-Nether and Pearls-Navigator.
  - Each has its own mine-ai-mcp host and bot. Hosts listen on ports 25575-25578.
  - Each player sees only its role's tools, via an ADK `tool_filter` plus a callback guard.
  - Players coordinate only through public in-game chat.
- **Admin agent:** a supervisor with its own Node.js Mineflayer bot in spectator mode. It observes read-only. Its only game action is `whisper(player, text)`, used to correct role drift.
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
- **No pre-scouted knowledge:** no prompt, note, harness edit or memory may contain coordinates, routes or structure locations from the mine-ai-mcp dataset, seed maps or anything outside the current run. The team chose "knowledge level A" deliberately.
- **mine-ai-mcp** is an external, pinned dependency, run with `bunx github:aibengineering/mine-ai-mcp#<commit>`. Don't copy its source into this repo and don't patch it.
- **Intent before action:** every game-changing tool call must be preceded by a one-line intent. This is enforced in code, not just in prompts. Intents go to the run log and live view, never to game chat.
- **Weak-model design:** prefer hard checks in code (callbacks, validators, thresholds) over trusting the model to follow instructions.

## mine-ai-mcp facts that shape the code

- **Foreground actions are asynchronous.**
  - Submit with `submission_id` and a short `wait_timeout_ms`. If the result is `pending`, poll `wait_for_action` (at most 120 s per call).
  - A new action is refused with `RESULT_NOT_RETRIEVED` until the previous result has been read.
  - Set the MCP HTTP timeout above the longest wait.
- **`read_recent_events` advances that bot's read cursor.** The admin must never call it on a player's host. Use `view_status` or `query_bot_data` instead.
- **`send_message` is public chat only** and rejects text starting with `/`. Whispers can be received (event channel `whisper`) but not sent through mine-ai-mcp. That's why the admin has its own bot.
- **`note_save` and `note_read` are private to each bot and persistent.** Shared team notes are our own run-scoped tool. Each run gives every host a fresh `--data-root`.
- **Requirements:** Bun 1.4+, Java 21 for the server, and the University network or VPN for Lehmus.

## Commands

- `openspec list` / `openspec status --change build-minecraft-agent-team`: show plan state.
- `openspec validate build-minecraft-agent-team --strict`: validate the change after editing it.
- Planned, not yet implemented (see `design.md` decision 11): `python -m mcteam prepare-world` and `python -m mcteam run [--minutes N] [--sim on|off]`.

## Logs

Every run writes `runs/<timestamp>/run.jsonl`, the analysis output for the report. Keep the schema stable: add fields, never rename them. Record types and summary fields are defined in `specs/run-logging/spec.md` and design decision 10.
