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
- Hard enforcement in code (callbacks and tool wrappers) of the rules the specs make non-negotiable: intent first, one action per response, role tools within a fixed pool, no commands, chat rate limit, whisper limits, no pre-scouted locations.
- Runs that survive LLM errors, disconnects and long durations without crashing, plus an offline dry run that proves the code runs.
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
- **First task:** a connection test with one agent, one Lehmus call and one MCP tool call. It decides this before anything is built on top. The test also records whether Qwen returns text content alongside tool calls, or only tool calls with any text in a separate reasoning field. That answer selects the intent mechanism in decision 5.
- **Sampling settings:** temperature and other sampling parameters are set explicitly in configuration and recorded in `run_start`.

### 2. One process, one ADK `Runner` per agent, concurrent with asyncio
An orchestrator process creates the 7 agents. During a run, the 4 player loops and the admin loop run as concurrent asyncio tasks, each with its own ADK session. Each loop drives its agent turn by turn: observe → intent → tool call → result. A run ends on time-box, dragon kill, interrupt or LLM unavailable (decision 15). After the run, the orchestrator calls the Proposer and then the Selector (when SIM is enabled).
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
- **Allowed pool:** a constant in code lists every tool a role may ever have. Role lists from `memory/harness.json` are checked against it at startup, and a run with a tool outside the pool refuses to start. SIM edits (decision 8) can therefore move tools between roles, but they can never add excluded tools.
- **Chat rate limit:** the role guard counts each player's `send_message` calls in a sliding window, for example at most 3 per 10 s. Vanilla kicks non-op players for chat spam at roughly 10 quick messages, so the limit keeps bots well below that. Extra messages are refused and logged.

### 4. Async actions: short initial wait, then `wait_for_action`
Foreground calls are sent with a bounded `wait_timeout_ms` (default 5000) and a unique `submission_id`. If the result is `pending`, the player's next turns use `wait_for_action` with 30-60 s waits, or check `view_status`. The MCP client's HTTP timeout is set above the longest wait (for example 180 s), so ADK never times out a call that is legitimately waiting.
- **Why:** this follows mine-ai-mcp's documented protocol, and it keeps each tool call shorter than any client timeout.
- **Guard:** a wrapper adds `submission_id` automatically. If the server returns `RESULT_NOT_RETRIEVED`, the error text tells the model which action to wait for.

### 5. Intent-before-action is enforced with callbacks
- An `after_model_callback` stores the text part of the model's response as the turn's intent.
- A `before_tool_callback` on game-changing tools refuses the call when that turn has no non-empty intent. It returns an error result that the model sees, and the game is not touched.
- Information tools (`view_status`, `read_recent_events`, `wait_for_action`) are exempt, so the trace isn't flooded.
- Intents go to the run log and live view, never to `send_message`.
- **One game action per response:** the same `before_tool_callback` counts game-changing calls within one model response. It lets the first one through and refuses the rest with "wait for the result of <first action> first". This avoids `RESULT_NOT_RETRIEVED` loops when the model emits parallel tool calls.
- **Primary mechanism:** the response's text content is the intent, as above.
- **Fallback, chosen by task 1.3:** OpenAI-compatible servers often return empty `content` with tool calls, and Qwen3 may put its text in a reasoning field. If the connection test shows this, the primary mechanism would refuse every action and deadlock the run. In that case the wrapper from decision 4 adds a required `intent` string argument to the schema of each game-changing tool. The callback reads it, logs it as the intent, and strips it before the call reaches mine-ai-mcp. If mine-ai-mcp's own `rationale` field is present and non-empty, it is accepted as the intent too. This was originally rejected as rewriting the MCP schemas, but decision 4 already wraps these tools, so the extra cost is small.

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
- **Drift detection is split between model and code:**
  - In each review, the admin's model labels every new player intent as `in_role`, `off_role` or `detour`, the last covering fleeing, eating or answering a teammate. It returns structured output, not free text.
  - Code keeps a sliding window of the last N labels per player (for example N = 6). It allows a whisper only when at least M labels are `off_role` (for example M = 4), no teammate chat in the window asked that player for that work, and the cool-down has passed.
  - Only then does the admin's model write the whisper text, which goes through the validation above. Labels, thresholds and the decision are logged, so drift is measurable for SIM predictions.
- Spectator mode is set by the runtime over RCON (`gamemode spectator <admin>`) once the bot has joined. The admin bot itself has no operator rights.
- **Alternatives:** RCON `tell` for whispers (rejected: it's unclear whether players' bots classify it as a whisper), and injecting text straight into a player's context (rejected: not in-game, so it can't be seen in the logs or a demo).

### 8. SIM as a JSON file following the paper's record format (Appendix D.3)
`memory/sim.json` holds `{next_id, aliases, problems:[{id, name, opened_run, attempts:[{run, accepted, what, rationale, roles, predicted, fixed, missed, model, date}]}]}`. `memory/sim.md` is a generated journal for the report. The evolved harness is stored separately in `memory/harness.json`: per-role extra instructions and tool-filter changes. That is the only thing players see.

**Between-run flow:**
1. Build the run summary from the log.
2. Grade the last accepted attempt: compare its `predicted` items with the summary, then fill `fixed` and `missed`.
3. Build the optimizer digest: the summary plus a location-free extract of the log. It covers refusals, tool errors, deaths by cause, drift labels, LLM errors, and intents with coordinates and direction-distance phrases masked. It excludes `position`, `explored`, team-note text and chat text.
4. The Proposer, given the full SIM, the digest and the current harness, outputs one JSON edit: cited or new problem, `what`, `rationale`, `predicted`.
5. A deterministic validator rejects an edit when:
   - it is malformed
   - a prediction is not checkable against the summary's metric keys
   - it changes anything other than role instructions or role tool lists within the allowed pool (decision 3)
   - it contains location knowledge: coordinate patterns (`x y z`, `x, z` pairs, `X=`/`Z=` values), or a direction with a distance ("300 blocks northeast", "west of spawn").

   A lone `Y=` level is allowed, because ore heights hold in every world.
6. The Selector, given the same inputs, accepts or rejects.
7. Apply the edit to the harness, append the attempt and save.

- **Why the digest:** every run uses the same seed, so a location seen in run N is still true in run N+1. If the optimizer saw raw positions or notes, SIM would slowly memorise the map, which breaks knowledge level A. The validator is the second layer. The digest keeps location knowledge from reaching the optimizer in the first place.

- **Deviation from the paper:** k = 1 candidate per round and no evolve/held-out split. Every candidate costs a full game run, so the Selector screens before running instead of comparing several runs. This goes in the report as a limitation.
- **Prediction vocabulary:** predictions are restricted to metric keys from the run summary (for example `deaths.drowning <= 1`, `ladder.max >= 3`, `refusals.no_intent == 0`), so grading in step 2 is mechanical rather than another LLM judgement.

### 9. Ladder verification from server-side evidence
A log watcher tails the server's `latest.log` for advancements, deaths and chat. A stats poller runs `save-all` over RCON every 30 s and reads each bot's `world/stats/<uuid>.json`. Offline-mode UUIDs are derived from the bot name. Inventory snapshots from `view_status` (which does not consume events) are a backup source. Agent claims are never used.

| # | Step | Primary evidence | Backup |
|---|------|------------------|--------|
| 1 | stone tools | advancement "Getting an Upgrade" (stone pickaxe) | stats `crafted` any stone tool |
| 2 | iron tools | advancement "Isn't It Iron Pick" | stats `crafted` any iron tool |
| 3 | bucket | stats `crafted` `minecraft:bucket` | inventory |
| 4 | flint and steel | stats `crafted` `minecraft:flint_and_steel` | inventory |
| 5 | nether portal | advancement "We Need to Go Deeper" (entered the Nether) | position dimension = nether |
| 6 | nether fortress | advancement "A Terrible Fortress" | none |
| 7 | blaze rods | advancement "Into Fire" | stats `picked_up` `minecraft:blaze_rod` |
| 8 | ender pearls | stats `picked_up` `minecraft:ender_pearl` | inventory |
| 9 | eyes of ender | stats `crafted` `minecraft:ender_eye` | inventory |
| 10 | stronghold | advancement "Eye Spy" (entered a stronghold) | none |
| 11 | the End | advancement "The End?" | position dimension = end |
| 12 | ten crystals | RCON `execute if entity @e[type=minecraft:end_crystal]` returns 0 while a bot is in the End (polled every 10 s in the End) | none |
| 13 | Ender Dragon | advancement "Free the End" | none |

- "Acquire Hardware" (smelting an iron ingot) is logged as a game event, but it does not mark step 2.
- Stats give a time accurate to the polling interval, and the summary states that resolution.
- The step-12 query only counts loaded entities. It runs only while a bot is in the End near the main island, and it is meaningful only after the summary has seen at least one crystal earlier.

### 10. Run log: JSON Lines plus a minimal live view
`runs/<timestamp>/run.jsonl` holds one record per event with `type` ∈ {`run_start`, `intent`, `tool_call`, `tool_result`, `refusal`, `chat`, `whisper`, `game_event`, `ladder`, `position`, `explored`, `llm_call`, `drift`, `recovery`, `sim`, `summary`}. `llm_call` holds the agent, latency, token counts, and the error and retry count if any. `drift` holds the admin's labels and threshold decisions (decision 7). `recovery` holds disconnects, reconnects, host restarts and turn-limit stops (decision 15). `chat` and `whisper` records carry `filtered: true` when the sender filter (decision 13) kept them from the agents. `position` and `explored` feed the world view (decision 12). The live view starts as a colourised terminal tail that follows the log file. A small web page that streams the same file is optional. A redaction filter removes `Authorization` headers, the Lehmus key and the RCON password before writing.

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

Ctrl-C triggers the same teardown. The pristine world is generated once by a `prepare-world` command. `prepare-world` writes `eula.txt` only when the operator has set `ACCEPT_MINECRAFT_EULA=true` in `.env`. Otherwise it stops with a link to the EULA. In step 6 the map server starts only when it is built (it is stretch work, see Priorities).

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
  - The log watcher sees an operator join and the runtime runs `gamemode spectator <name>` over RCON. The operator then uses `/spectate <bot>`. There is a short window, typically under a second, between the join and the mode change. Operators are told not to act in it. It is not enforced, because vanilla has no per-player default game mode.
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

### 14. Bounded player context
A 45-60 min run produces hundreds of turns per player, and every `view_status` or `read_recent_events` result is large. Without a bound, the small model's context fills and its quality drops long before the run ends.
- Each player loop owns its prompt. Every turn, it rebuilds the request from:
  - the system instructions (role plus harness)
  - a compact status line (health, food, dimension, position, key inventory)
  - the latest team notes
  - new filtered chat and whispers since the last turn
  - the last K turns (for example K = 8), with old tool results shortened to one line
- In ADK this is done with a `before_model_callback` that trims `llm_request.contents` to the window. The session still stores everything, and the run log keeps the full record.
- A turn is capped with `RunConfig(max_llm_calls=…)`, for example 6. Hitting the cap ends the turn, logs a `recovery` record and starts a new turn.
- A death event from the log watcher is injected into the next turn's status line as "you died (cause), items dropped at last position", which covers recovery after death.
- **Alternative:** summarising old turns with an extra LLM call. Deferred, because it doubles the calls per player. The window plus team notes is tried first.

### 15. Resilience: retries, concurrency limit, reconnects
- **LLM calls:**
  - All 7 agents share one `asyncio.Semaphore`, for example with 4 slots, around model calls, so Lehmus is not flooded.
  - Timeouts, 429s and 5xx errors are retried with exponential backoff and jitter, up to 5 attempts.
  - If every attempt fails for longer than a configured limit (for example 5 min), the run ends with end reason `llm_unavailable`.
- **Malformed tool calls:** invalid JSON arguments or an unknown tool name are turned into an error result for the model, not an exception, and they are logged as `refusal`.
- **Bots and hosts:**
  - A supervisor task polls each host's `/health` and watches the log watcher for kick and leave lines.
  - When a bot is gone, that player's loop pauses. The host is given a fixed time to reconnect, after which it is restarted with the same `--data-root`, and the player then resumes. Other players keep playing.
  - Each restart is a `recovery` record and is counted in the summary.
- **End conditions:** the orchestrator's main task waits on the first of these: time-box, verified dragon kill (decision 9), operator interrupt or LLM unavailable. It then cancels the agent tasks and runs the normal teardown.

### 16. Offline dry run and tests
Graders probably have neither VPN access nor a Minecraft server, and "runs without errors" is a requirement.
- `FakeMcpHost` is a small in-process MCP server that exposes the same tool names with canned results: pending, then settled actions, events with chat and whispers, and a `RESULT_NOT_RETRIEVED` case.
- `FakeLlm` is an ADK `BaseLlm` that replays scripted responses: an intent plus a tool call, an empty-content tool call, two parallel calls, and malformed JSON.
- `python -m mcteam run --dry-run --minutes 1` runs all 7 agents against these fakes, with no server, Bun or Lehmus. It writes a normal `run.jsonl` and summary.
- `pytest` covers the guards, the filter, the validator, SIM grading, the ladder mapping and redaction, all offline.
- README explains both commands first, before the full setup.

## Priorities

About 11 days remain (today is 7.12, the deadline is 18.12). Work is split into two tiers, and the stretch tier is cut first if time runs short.
- **Must ship:**
  - groups 1-3
  - a minimal admin (group 4)
  - logging, ladder and summary (5.1-5.5)
  - SIM (group 6)
  - resilience, context and the dry run (group 9)
  - the launcher and the experiment runs (group 7)

  These cover every course requirement and the research question.
- **Stretch:**
  - the web map and replay (8.2, 8.3)
  - the automated human-spectator setup (8.4)
  - the map documentation (8.6)

  The terminal live view (5.6) and plots made from `run.jsonl` are enough for the report. The position sampler (8.1) is cheap and feeds plots, so it stays in the must-ship tier.

## Risks / Trade-offs

- [LiteLLM ↔ Lehmus ↔ Qwen tool-call format mismatch] → Task 1 is a connection test. Fallbacks are the responses bridge, then a custom `BaseLlm`.
- [Lehmus only reachable on VPN] → All runs happen on VPN or campus. The launcher checks connectivity before starting the world.
- [A weak model ignores the protocol (no intent, wrong tool, forgets to wait)] → Hard refusals with corrective error text, few tools per role, short prompts. Refusal counts are logged so SIM can target them.
- [Qwen returns tool calls with empty text, so intent enforcement deadlocks] → Task 1.3 checks this first, and the `intent` argument fallback in decision 5 is ready.
- [The context window fills during long runs] → A rebuilt, windowed prompt per turn and a per-turn call cap (decision 14).
- [Lehmus rate limits or outages with 7 concurrent agents] → A shared semaphore, backoff, and a clean end with `llm_unavailable` (decision 15).
- [Bots kicked for chat spam] → A per-player chat rate limit in the role guard (decision 3).
- [SIM memorises the fixed seed's map across runs] → A location-free optimizer digest plus a validator for coordinates and direction-distance phrases (decision 8).
- [SIM widens tool access] → A fixed allowed-tool pool checked at startup and by the validator (decisions 3 and 8).
- [Not enough time before 18.12] → Must-ship and stretch tiers (Priorities). The map is cut first.
- [Graders cannot reach Lehmus or run a server] → Offline dry run and tests (decision 16).
- [Five Mineflayer bots plus a server on one laptop] → Measure CPU and RAM in the first full run. If needed, give the server `-Xmx3G` and lower the view distance.
- [Long runs and the deadline] → Time-boxed runs (proposed 45-60 min) give more SIM rounds. The ladder measures early progress anyway.
- [Few SIM rounds, noisy outcomes] → Report results descriptively, compare against SIM-off baseline runs, and state the single-seed, k = 1 limitations.
- [The admin over-whispers and distracts players] → Cool-down per player, plus a spec rule to restate only the role and its immediate objective.
- [Pre-scouted knowledge leaks in through teammates' "help"] → A validator rejects any harness or prompt text containing coordinate patterns or direction-distance phrases. Spec rule: knowledge level A.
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
- Admin review cadence, cool-down and drift window values (N, M). They're configuration only.
- Context window size K, the per-turn call cap and the LLM concurrency slots. They get tuned in the smoke runs.
- Which intent mechanism Qwen needs (text content or the `intent` argument). Task 1.3 decides it.
