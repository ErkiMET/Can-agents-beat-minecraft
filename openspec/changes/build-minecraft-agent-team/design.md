# Design

## Context

The repository is empty apart from this OpenSpec setup. See proposal.md for the motivation and the specs for the requirements. The design is shaped by these constraints:

- **mine-ai-mcp** (the game layer) is an MCP server over Streamable HTTP.
  - It controls **one bot per host process** and needs Bun 1.4+ and a 1.21.4 server.
  - Foreground actions are **asynchronous**: a call returns `accepted`/`pending`, and the caller then uses `wait_for_action` (at most 120 s per wait). A new action is refused with `RESULT_NOT_RETRIEVED` until the previous result has been read.
  - `read_recent_events` **advances the bot's read cursor**. `view_status` and `query_bot_data` do not consume events.
  - `send_message` sends **public chat only** and rejects text starting with `/`. Incoming whispers are recorded as events with `channel: "whisper"`.
  - `note_save`/`note_read` are **per bot** and persist in that bot's data root, so they are not team notes.
- **Lehmus AI** is OpenAI-compatible and reachable only from the University network or VPN. The previous project in this repo called `/v1/chat/completions` on it with tool calls successfully. The assignment documents `/v1/responses`.
- **Google ADK** (Python) is the required framework choice. It reaches non-Gemini models through its LiteLLM wrapper.
- **Qwen3.8-Flash-Next-NVFP4** is a small model. The design favours few tools per agent, short prompts and hard checks in code over trusting the model to follow rules.

## Goals / Non-Goals

**Goals:**
- A stack that one command starts and stops on a single machine.
- Seven agents in two orchestration levels:
  - **In-run:** a group chat among four players, supervised by the admin.
  - **Between runs:** a Proposer → Selector loop that evolves the player harness (SIM).
- Hard enforcement in code (callbacks and tool wrappers) of the rules the specs make non-negotiable: intent first, role tools, no commands, whisper limits, no pre-scouted coordinates.
- Logs good enough to write the report from.

**Non-Goals:**
- Matching the paper's code-writing agents. Our players call mine-ai-mcp's high-level tools and do not write JavaScript.
- Multi-machine or cloud deployment.
- Pixel or vision input.
- Comparing several models. The model is fixed, and we compare SIM on vs. off instead.
- Forking or patching mine-ai-mcp.

## Decisions

### 1. ADK → Lehmus through LiteLLM's OpenAI-compatible provider (chat completions)
Each agent uses `LiteLlm(model="openai/<model id>", api_base=<Lehmus /v1>, api_key=<env>)`.
- **Why:** it's the standard ADK path for OpenAI-compatible servers, and chat-completions tool calling on Lehmus is already proven.
- **Alternatives:**
  - The Responses API through LiteLLM's responses bridge: kept as a fallback if chat completions misbehaves.
  - A custom ADK `BaseLlm` wrapping the OpenAI SDK directly: the last resort, roughly 100 lines.
- **First task:** a connection test with one agent, one Lehmus call and one MCP tool call. It decides this before anything is built on top.

### 2. One process, one ADK `Runner` per agent, concurrent with asyncio
An orchestrator process creates the 7 agents. During a run, the 4 player loops and the admin loop run as concurrent asyncio tasks, each with its own ADK session. Each loop drives its agent turn by turn: observe → intent → tool call → result. A run ends on time-box, dragon kill or interrupt. After the run, the orchestrator calls the Proposer and then the Selector (when SIM is enabled).
- **Why:** each agent needs independent pacing, because long Minecraft actions block one player but not the others. Explicit asyncio loops also give us control over stop conditions and logging.
- **Alternatives:**
  - ADK `ParallelAgent` of `LoopAgent`s: elegant, but harder to stop cleanly and to interleave the admin's periodic reviews.
  - Separate OS processes per agent: unnecessary isolation and harder shared logging.
- **Report naming:**
  - In-run: a decentralised group chat (through the game) with a supervisor agent.
  - Between runs: a sequential propose → select pipeline.

### 3. Game tools via ADK `McpToolset` with a per-role `tool_filter`
Each player connects to its own mine-ai-mcp host with `StreamableHTTPConnectionParams`. The toolset's `tool_filter` is that role's allow-list, so the model never sees the other tools. A `before_tool_callback` re-checks the allow-list as a second guard.
- Every player gets the common tools: `view_status`, `read_recent_events`, `send_message`, `wait_for_action`, `cancel_foreground_action`, `navigate`, `pick_up_items`, `eat_food`, `equip`, `use_container`.
- Each role adds its own, for example the Gatherer gets `collect_block`, `collect_mob_drop` and `craft_item`. The final lists are tuned during the first test runs.
- `debug_*` and `raw_action` are excluded for every role.
- mine-ai-mcp's `note_save`/`note_read` are excluded too, because shared notes come from our own tool (decision 6).

### 4. Async actions: short initial wait, then `wait_for_action`
Foreground calls are sent with a bounded `wait_timeout_ms` (default 5000) and a unique `submission_id`. If the result is `pending`, the player's next turns use `wait_for_action` with 30-60 s waits, or check `view_status`. The MCP client's HTTP timeout is set above the longest wait (for example 180 s), so ADK never times out a call that is legitimately waiting.
- **Why:** this follows mine-ai-mcp's documented protocol, and it keeps each tool call shorter than any client timeout.
- **Guard:** a wrapper adds `submission_id` automatically. If the server returns `RESULT_NOT_RETRIEVED`, the error text tells the model which action to wait for.

### 5. Intent-before-action is enforced with callbacks
- An `after_model_callback` stores the text part of the model's response as the turn's intent.
- A `before_tool_callback` on game-changing tools refuses the call when that turn has no non-empty intent. It returns an error result that the model sees, and the game is not touched.
- Information tools (`view_status`, `read_recent_events`, `wait_for_action`) are exempt, so the trace isn't flooded.
- Intents go to the run log and live view, never to `send_message`.
- **Alternative:** adding a required `intent` argument to every tool schema. Rejected, because it means rewriting the MCP schemas, and mine-ai-mcp already has its own `rationale` field that is logged next to the intent.

### 6. Shared team notes are our own function tool
`team_note_save(text)` and `team_note_read(n)` are ADK function tools backed by an in-memory list that belongs to the run. The list is written to the run log and discarded at run end. Each run also starts every mine-ai-mcp host with a fresh `--data-root` under the run directory, so nothing persists inside mine-ai-mcp either.
- **Why:** mine-ai-mcp notes are private to each bot and persistent, which matches neither "shared" nor "reset per run".

### 7. Admin: a Node.js Mineflayer bot behind a tiny local HTTP API
- The admin's bot is a short Node.js script, with Mineflayer at the version mine-ai-mcp pins.
  - It exposes `POST /whisper {to, text}`, which calls `bot.whisper`.
  - It exposes `GET /chat?since=<id>`, which returns public chat seen by the bot.
- The admin ADK agent has two read tools:
  - `read_team_chat`
  - `read_player_status(player)`, which calls `view_status` on that player's host and never `read_recent_events`
- It also reads the players' recent intents from the orchestrator's in-memory trace.
- Its only acting tool is `whisper(player, text)`, validated in Python first: a team name, one line, at most 256 characters, no leading `/`, and the per-player cool-down.
- The admin runs a review turn on a fixed cadence (for example every 60 s) instead of continuously.
- Spectator mode is set by the runtime over RCON (`gamemode spectator <admin>`) once the bot has joined. The admin bot itself has no operator rights.
- **Alternatives:** RCON `tell` for whispers (rejected: it's unclear whether players' bots classify it as a whisper), and injecting text straight into a player's context (rejected: not in-game, so it can't be seen in the logs or a demo).

### 8. SIM as a JSON file following the paper's record format (Appendix D.3)
`memory/sim.json` holds `{next_id, aliases, problems:[{id, name, opened_run, attempts:[{run, accepted, what, rationale, roles, predicted, fixed, missed, model, date}]}]}`. `memory/sim.md` is a generated journal for the report. The evolved harness is stored separately in `memory/harness.json`: per-role extra instructions and tool-filter changes. That is the only thing players see.

**Between-run flow:**
1. Build the run summary from the log.
2. Grade the last accepted attempt: compare its `predicted` items with the summary, then fill `fixed` and `missed`.
3. The Proposer, given the full SIM, the summary and the current harness, outputs one JSON edit: cited or new problem, `what`, `rationale`, `predicted`.
4. A deterministic validator rejects edits that are malformed, have uncheckable predictions or contain coordinates.
5. The Selector accepts or rejects.
6. Apply the edit to the harness, append the attempt and save.

- **Deviation from the paper:** k = 1 candidate per round and no evolve/held-out split. Every candidate costs a full game run, so the Selector screens before running instead of comparing several runs. This goes in the report as a limitation.
- **Prediction vocabulary:** predictions are restricted to metric keys from the run summary (for example `deaths.drowning <= 1`, `ladder.max >= 3`, `refusals.no_intent == 0`), so grading in step 2 is mechanical rather than another LLM judgement.

### 9. Ladder verification from server-side evidence
A log watcher tails the server's `latest.log` for advancements, deaths and chat. Ladder steps map to vanilla advancements where one exists, for example "Acquire Hardware" for iron, "We Need to Go Deeper" for the Nether, "Eye Spy" for the stronghold, "The End?" and "Free the End". Steps without a matching advancement are checked by inventory snapshots: the orchestrator calls `view_status` on each player host periodically and logs the result. Agent claims are never used.

### 10. Run log: JSON Lines plus a minimal live view
`runs/<timestamp>/run.jsonl` holds one record per event with `type` ∈ {`run_start`, `intent`, `tool_call`, `tool_result`, `refusal`, `chat`, `whisper`, `game_event`, `ladder`, `position`, `explored`, `sim`, `summary`}. `chat` and `whisper` records carry `filtered: true` when the sender filter (decision 13) kept them from the agents. `position` and `explored` feed the world view (decision 12). The live view starts as a colourised terminal tail that follows the log file. A small web page that streams the same file is optional. A redaction filter removes `Authorization` headers and anything matching the key pattern before writing.

### 11. Process supervision in one launcher
`python -m mcteam run` performs the full sequence:
1. checks `.env`
2. restores the pristine world from `worlds/seed-97996358.tar`
3. starts the server and waits for "Done"
4. starts 4 mine-ai-mcp hosts (`bunx github:aibengineering/mine-ai-mcp#<commit>`) on ports 25575-25578, each with a fresh `--data-root`, and waits on `/health`
5. starts the admin bot and sets spectator mode over RCON
6. starts the position sampler and the map server (decision 12)
7. runs the agents
8. writes the summary
9. tears everything down in reverse order

Ctrl-C triggers the same teardown. The pristine world is generated once by a `prepare-world` command.

### 12. World view: a 2D map fed by a read-only SQLite sampler, plus a human spectator
Operators need to see where the bots are and how they move. The server stays **vanilla 1.21.4**, so the view is built from data we already have rather than from server plugins.

- **Sampler:**
  - Every mine-ai-mcp host keeps a SQLite database in its `--data-root`. Its `bot_status` table holds `dimension`, `x`, `y`, `z`, `yaw`, `health` and `food`, refreshed on events and by a one-second heartbeat. Its `frontier_chunks` table holds the chunks the bot has observed, keyed by dimension.
  - Every 2 s (configurable), the orchestrator opens each database **read-only** (`mode=ro`), reads `bot_status` and writes one `position` record per bot. When `frontier_chunks` gains rows, it writes `explored` records with the new chunk keys.
  - It makes no MCP calls, so it never advances the `read_recent_events` cursor and never occupies a bot's action queue.
- **Map server:**
  - A small HTTP server in the orchestrator process serves one static page. The page gets `run.jsonl` records through Server-Sent Events.
  - Live view tails the current run. Replay loads a finished run's file and adds a time slider.
  - It draws a canvas per dimension with bot markers, trails, shading for explored chunks, death and ladder markers from the log watcher (decision 9), and a side feed of latest intents, chat and whispers.
  - It binds to `127.0.0.1` by default. LAN binding is an explicit option.
- **Human spectator:**
  - `server.properties` sets `white-list=true` and `enforce-whitelist=true`. The whitelist holds the four player bots, the admin bot and the operators' accounts.
  - The log watcher sees an operator join and the runtime runs `gamemode spectator <name>` over RCON. The operator then uses `/spectate <bot>`.
  - Non-bot names are excluded from ladder, death and chat metrics.
- **Why:**
  - It reuses the run log, so live view, replay and report figures all come from one source.
  - It needs no server mod, no 1.21.4 render support and no GPU.
- **Coupling:** the sampler reads mine-ai-mcp's internal tables. This is acceptable because the commit is pinned. A schema check at startup (the expected columns exist) fails fast if a commit bump changes them.
- **Alternatives:**
  - squaremap, BlueMap or Dynmap: rejected, because they need a Paper or Fabric server and we keep vanilla.
  - prismarine-viewer on a camera bot: rejected, because 1.21.4 support is uncertain, it is heavy on a laptop that already runs five bots, and it gives one bot's view rather than the team overview.
  - Polling `view_status` over MCP: rejected, because it adds tool traffic to every host and gives no explored-chunk history.

### 13. Sender filter on chat and whispers
- Players read chat through `read_recent_events`, so an ADK `after_tool_callback` on that tool rewrites the result before the model sees it:
  - It keeps `chat` events only when `username` is one of the four player bots.
  - It keeps `whisper` events only when `username` is the admin bot.
  - The host is called in JSON mode so the callback filters structured events rather than rendered text.
- The admin's `read_team_chat` applies the same chat rule.
- Every removed event is logged as `chat`/`whisper` with `filtered: true`. The summary counts them by sender.
- **Why:** human spectators share the server, and in offline mode any name can join. Filtering in code keeps the agents' inputs to the team and the admin regardless of who else is present. The filtered records are also evidence for later safety evaluation.
- **Limit:** this does not protect against injection relayed by a teammate bot. Safety evaluation of bot-to-bot injection is planned as a separate capability.

## Risks / Trade-offs

- [LiteLLM ↔ Lehmus ↔ Qwen tool-call format mismatch] → Task 1 is a connection test. Fallbacks are the responses bridge, then a custom `BaseLlm`.
- [Lehmus only reachable on VPN] → All runs happen on VPN or campus. The launcher checks connectivity before starting the world.
- [A weak model ignores the protocol (no intent, wrong tool, forgets to wait)] → Hard refusals with corrective error text, few tools per role, short prompts. Refusal counts are logged so SIM can target them.
- [Five Mineflayer bots plus a server on one laptop] → Measure CPU and RAM in the first full run. If needed, give the server `-Xmx3G` and lower the view distance.
- [Long runs and the deadline] → Time-boxed runs (proposed 45-60 min) give more SIM rounds. The ladder measures early progress anyway.
- [Few SIM rounds, noisy outcomes] → Report results descriptively, compare against SIM-off baseline runs, and state the single-seed, k = 1 limitations.
- [The admin over-whispers and distracts players] → Cool-down per player, plus a spec rule to restate only the role and its immediate objective.
- [Pre-scouted knowledge leaks in through teammates' "help"] → A validator rejects any harness or prompt text containing coordinate patterns. Spec rule: knowledge level A.
- [mine-ai-mcp updates break us] → Pin the commit, and record it in every run log.
- [The sampler depends on mine-ai-mcp's internal SQLite schema] → Pinned commit, plus a column check at startup that fails fast after a commit bump.
- [Offline mode lets anyone on the network join under any name, including a bot's or the admin's] → The server runs on the LAN only, with an enforced whitelist. The sender filter (decision 13) is the second layer, but it trusts names, so the whitelist is what stops impersonation.
- [An operator's knowledge from the map leaks into prompts or harness edits] → The map only shows in-run data, and the existing coordinate validator still rejects coordinate-bearing harness edits.
- [Code-reuse rule for assignments 2+3] → Everything is written fresh in Python for this project. The old JS agent's ideas (SIM, intent trace) are reimplemented, not copied.

## Migration Plan

Not applicable, since this is a new system.

To roll back a bad harness evolution, restore `memory/harness.json` and `memory/sim.json` from git or from the snapshot in the run log.

## Open Questions

- Exact run time-box (45 vs 60 min, or open-ended for a final showcase run). This is a launcher setting and doesn't change the design.
- Exact per-role tool lists beyond the common set. They get tuned in the first test runs.
- Admin review cadence and cool-down values. They're configuration only.
