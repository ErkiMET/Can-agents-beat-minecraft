# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Experiment in whether LLM agents can play Minecraft. Currently a single-agent test: `agent.js` connects a Mineflayer bot to a local 1.20.4 server (online-mode=false) and lets Claude choose actions until it has collected 5 logs. Server setup is in README.md.

## Commands

- `npm install`: install dependencies. Requires Node 22+, which mineflayer needs.
- `npm start`: run the agent. Needs `.env` (copy `.env.example`) and a running server on `MC_HOST:MC_PORT`.
- `node --check agent.js`: syntax check. There are no tests or linter.

## Architecture (agent.js)

- **LLM decides, Mineflayer executes.** There's a manual tool-use loop on `client.messages.create`. It uses `tool_choice: auto` with `disable_parallel_tool_use` rather than forced tool choice, because Opus 5.5, Sonnet 5.5 and Fable 5.1 return a 400 on forced `tool_choice`, and `MODEL` is configurable. Each tool schema has a required `reasoning` field, which is echoed to in-game chat.
- The conversation history is kept across steps. Each tool result contains the action result or error plus a fresh observation, so the model can recover from failures. `response.content` is appended unchanged, thinking blocks included.
- `collect_block` and `move_to` are wrapped in `withTimeout`. On timeout, it stops the pathfinder and cancels the collectblock task.
- `safeChat` truncates messages and strips a leading `/`, so the LLM can't run server commands.
- **Logs are the analysis output.** Each run writes `logs/run_<ts>.jsonl` with `type` set to `run_start`, `step` or `summary`. Keep this schema stable. If you add fields, append them rather than renaming existing ones.
