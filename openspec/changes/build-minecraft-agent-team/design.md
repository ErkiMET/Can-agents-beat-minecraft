# Design

## Context

The repository is empty apart from this OpenSpec setup. See proposal.md for the motivation and the specs for the requirements. The design is shaped by these constraints:

- **mine-ai-mcp** (the game layer) is an MCP server over Streamable HTTP.
  - It controls **one bot per host process** and needs Bun 1.4+ and a 1.21.4 server.
  - Foreground actions are **asynchronous**: a call returns `accepted`/`pending`, and the caller then uses `wait_for_action` (at most 120 s per wait). A new action is refused with `RESULT_NOT_RETRIEVED` until the previous result has been read.
  - `read_recent_events` **advances the bot's read cursor**. `view_status` and `query_bot_data` do not consume events.
  - `send_message` sends **public chat only** and rejects text starting with `/`. Incoming whispers are recorded as events with `channel: "whisper"`. A bot's own chat is recorded too, with `direction: "outgoing"`.
  - `note_save`/`note_read` are **per bot** and persist in that bot's data root, so they are not team notes.
  - Every tool takes a required `rationale` string (1–200 characters, "why this action advances the current goal") and an optional `response_format` (`markdown` or `json`).
  - An MCP session with no traffic for 30 minutes is closed by the host.
  - The pinned commit is `95fe7572f8931f8afb4e002d9fac165ad2858f72` (main, 28.10.2026, 208 commits after the `beat-the-game` tag).
- **Lehmus AI** is OpenAI-compatible and reachable only from the University network or VPN. The previous project in this repo called `/v1/chat/completions` on it with tool calls successfully. The assignment documents `/v1/responses`.
- **Google ADK** (Python) is the required framework choice. It reaches non-Gemini models through its LiteLLM wrapper.
- **Qwen3.8-Flash-Next-NVFP4** is a small model. The design favours few tools per agent, short prompts and hard checks in code over trusting the model to follow rules.

## Goals / Non-Goals

**Goals:**
- A stack that one command starts and stops on a single machine.
- Seven agents in two orchestration levels:
  - **In-run:** a group chat among three players, supervised by the admin.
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
- **First task:** a connection test with one agent, one Lehmus call and one MCP tool call. It decides this before anything is built on top. The test also confirms that Qwen fills in the required `rationale` argument reliably, at least 9 of 10 calls (decision 5).
- **Sampling settings:** temperature and other sampling parameters are set explicitly in configuration and recorded in `run_start`.
- **Result (task 1.3, 2026-12-09):** plain chat and tool calling both work through chat completions, with `api_base` ending in `/v1`. No fallback was needed.
- **Result (task 1.4, 2026-12-09):** with Bun 1.4.5, `bun install --frozen-lockfile` and a host started with `--listen-port 25575` give `GET /health` 200 `ok: true`. The host ran with no `node` on its `PATH`, so it **needs Bun only, not Node**. The whitelist must hold the bots' offline-mode UUIDs: `whitelist add` over RCON stores the online UUID, and the bot is then kicked as not whitelisted.
- **Result (task 1.5, 2026-12-09):** an agent with `McpToolset` (`tool_filter=["view_status"]`) called `view_status` with `response_format: "json"` and reported the bot's exact position. ADK passes the whole `CallToolResult` to the model as a dict: `{"content": [], "structuredContent": {"response": {"format": "json", "data": {...}}, "notifications": ...}, "isError": false}`, so `structuredContent` reaches the model unchanged. The host's `tools/list` response is larger than the MCP SDK's default 1 MB SSE event limit, and ADK cannot pass `max_sse_event_size`, so the toolset lifts that SDK default (`streamable_http_client`) before connecting.

### 2. One process, one ADK `Runner` per agent, concurrent with asyncio
An orchestrator process creates the 6 agents. During a run, the 3 player loops and the admin loop run as concurrent asyncio tasks, each with its own ADK session. Each loop drives its agent turn by turn: observe → intent → tool call → result. A run ends on time-box, dragon kill, interrupt or LLM unavailable (decision 15). After the run, the orchestrator calls the Proposer and then the Selector (when SIM is enabled).
- **Why:** each agent needs independent pacing, because long Minecraft actions block one player but not the others. Explicit asyncio loops also give us control over stop conditions and logging.
- **Alternatives:**
  - ADK `ParallelAgent` of `LoopAgent`s: elegant, but harder to stop cleanly and to interleave the admin's periodic reviews.
  - Separate OS processes per agent: unnecessary isolation and harder shared logging.
- **Report naming:**
  - In-run: a decentralised group chat (through the game) with a supervisor agent.
  - Between runs: a sequential propose → select pipeline.

### 3. Game tools via ADK `McpToolset` with a per-role `tool_filter`
Each player connects to its own mine-ai-mcp host with `StreamableHTTPConnectionParams`. The toolset's `tool_filter` is that role's allow-list, so the model never sees the other tools. A `before_tool_callback` re-checks the allow-list as a second guard.

**Bot names and ports.** Each name is defined once, in the role definitions. The whitelist, the sender filter, whisper validation, the offline UUIDs and the port mapping are all derived from it. SIM edits cannot change names.

| Role | Bot name | Host port |
|---|---|---|
| Portal-Nether | `Fireboy` | 25575 |
| Miner-Smith | `WillSmith` | 25576 |
| Pearls-Navigator | `Vihreakuula` | 25577 |

- **Name rules, checked by a unit test:**
  - each name is 3–16 characters of `[A-Za-z0-9_]`
  - all names are different
  - no name is `Server` or `Rcon`, a name suggesting special powers (`Admin`, `Notch`, `Herobrine`), or a Minecraft entity, block or item name
- **The names don't say the role.** Each player's instructions list the teammates as `name = role` with any role-specific special tools in parentheses (for example `WillSmith = Miner-Smith (use_bucket)`), and every chat line the loop puts into a prompt carries the sender's role (decision 13).
- **Dimension-aware End-game schema gating.** The four `END_GAME` tools stay in every role's `role.tools` and `McpToolset` filter, while `before_model_callback` omits their declarations from `llm_request.config.tools` whenever the bot's observed dimension is known and not `the_end` (decision 14), avoiding Overworld/Nether schema token overhead.

**Tool lists.** The rule is that the common tools are everything a solo player needs to look around, move, stay alive and do basic work. A role's own tools are the specialised actions that move the team up the ladder. Everything else about a role lives in its instructions. These are the starting lists. Task 3.1 confirms the names against the pinned host, and task 7.4 tunes them.
- **Result (task 3.1, 2026-12-09):** all 25 pool tools exist in the pinned host's `tools/list` (snapshot in `tests/host_tools.txt`); it exposes no `debug_*` tools. `memory/harness.json` holds per-role `instructions`, `add_tools` and `remove_tools` over the base lists in `src/mcteam/roles.py`. Startup refuses an added tool outside the pool and a removed portal-entry or end-game tool.

| Role | Tools |
|---|---|
| **Common** | `view_status`, `view_blocks`, `view_frontier`, `view_crafting_requirements`, `wait_for_action`, `cancel_foreground_action`, `navigate`, `explore_frontier`, `pick_up_items`, `drop_item`, `eat_food`, `equip`, `use_container`, `send_message`, `craft_item`, `sleep`, `collect_block`, `place_block`, `collect_mob_drop`, `smelt_item`, `enter_nether_portal`, `enter_end_portal` |
| Portal-Nether | `use_bucket`, `build_structure`, `activate_portal` |
| Miner-Smith | `use_bucket` |
| Pearls-Navigator | `barter`, `locate_stronghold` (also gathers food, wood and supplies for the team) |
| **End game, all roles** | `destroy_end_crystal`, `shoot_dragon`, `attack_dragon_perch`, `prepare_dragon_perch` |

- **Why so much is common:**
  - `view_blocks`, `view_frontier`, `collect_block`, `place_block`, `collect_mob_drop` (food) and `sleep` (respawn point) are basic survival for every role.
  - `drop_item` is the only way to hand items to a nearby teammate.
  - **Portal entry is common, because:**
    - every role must be able to follow into the End
    - `barter` only works in the Nether
    - `enter_nether_portal` is also the way back out of the Nether
  - **Sleep:** `enter_end_portal` refuses unless the bot has slept in a bed within 128 blocks during the session, which is another reason `sleep` is common. No role gathers wool early. At the stronghold each player gets 3 wool, crafts a bed and sleeps near the End portal (by day this only sets the respawn point). Rejected: removing `sleep` and passing `allow_distant_respawn: true` in code, because a death in the End would then respawn the bot at world spawn, far from the fight.
  - **Cost:** the filter no longer stops a player from doing another role's basic work. That drift is left to the admin (decision 7). The filter still guarantees that only the right role builds and lights portals, barters or locates the stronghold.
- **`sleep`:** the default `playersSleepingPercentage` is kept, so a night only passes when every Overworld player is asleep. The main value of the tool is setting the respawn point.
- **`smelt_item`** is common, so every role can smelt its own iron and cook its own food. It was first limited to the Miner-Smith and then shared with the Portal-Nether; in the run of 2026-12-17 the Pearls-Navigator held 36 raw iron and a furnace but could not smelt. Rejected: asking the Miner-Smith and falling back after no reply, because weak models track waiting badly and a promise to deliver guarantees nothing.
- **Shields:** `collect_mob_drop` refuses hostile mobs (blazes, endermen) unless the bot carries a shield or the call passes `allow_without_shield`. The Miner-Smith's instructions include crafting shields for the team and handing each one over before making the next. The shared goal text tells every role to use `allow_without_shield` when it has no shield, because the whole team fights blazes in the Nether.
- **General game knowledge in the instructions (issue #75):** both 30-minute runs stalled at the nether portal, so the base instructions state facts that hold in every world. They contain no locations from this one.
  - **Portal-Nether:** obsidian needs a diamond pickaxe, and diamonds are most common near Y=-58. Only the Portal-Nether mines diamonds (see the role split below).
  - **Pearls-Navigator:** hunt an enderman whenever one is near, by day or night, without first preparing a bow or shield. Pearls come before the Nether: bartering in the Nether is only a top-up.
  - **All roles:** eat before health drops, any log or plank works in recipes, craft one item per call, and answer teammates' requests in chat.
  - **Fuel, all roles:** mine `coal_ore` whenever it is in sight, even with a wooden pickaxe, and smelt with coal: one coal smelts 8 items, one log only 1.5. In the run of 2026-12-18 every smelt burned acacia logs, and the Miner-Smith's batch of 21 raw iron ran out of fuel, so it went back to the surface for logs.
  - **Food before the caves:** "get food early, before mining or exploring" is no longer a shared tip. In the run of 2026-12-18 it sent the Miner-Smith hunting 16 sheep (2 min 40 s) before any other work. The Portal-Nether and the Miner-Smith get at least 3 food items on the surface before their main work and then leave food for the team to the Pearls-Navigator, but feed themselves when an animal is near. The Pearls-Navigator gets food first (see the role split below).
    - **Why "feed yourself":** in the run `20261218-141807` the old text, "leave food gathering to the Pearls-Navigator", was read as "never hunt": the Portal-Nether, out of food on the surface, spent about 4 minutes (14:38–14:43) asking two teammates for food in chat.
  - **Recipes, drops and tool requirements** are not added here one by one. Code looks them up (decision 17).
- **Role split (revised 2026-12-18):** the move from four bots to three gave the Gatherer's duties to the Portal-Nether by mistake and dropped "find the fortress and collect blaze rods" from every role, so steps 6–7 had no owner. The duties are now:
  - **Portal-Nether (`Fireboy`), revised again 2026-12-18:** the whole portal chain, with no hand-over. In this order: flint and steel, a bucket, a stack of cobblestone and its own iron pickaxe (3 more iron); fill the bucket with water as soon as water is near; go down to diamond depth, mine 3 diamonds and craft a diamond pickaxe; get 10 obsidian with `collect_block` (mine-ai-mcp casts obsidian from lava with the carried water bucket), build and light the portal on the surface, and share its Overworld coordinates in chat and the team note.
    - **Why:** in the run of 2026-12-18 the Portal-Nether had flint and steel, the bucket and cobblestone at 10:12 and then waited about 13 minutes for the Miner-Smith's diamond pickaxe: 12 chat reminders and `pick_up_items` calls, a move to a lava pool, and a re-route by the Miner-Smith to the new spot. Its obsidian search then went down to Y -55 anyway, which is diamond depth, so diamonds and obsidian fit in one trip down.
    - **Rejected:** the Miner-Smith mines diamonds and the Portal-Nether mines them only after waiting. Both could mine diamonds at once, and a weak model handles "if you have waited" conditions badly.
  - **Miner-Smith (`WillSmith`), revised 2026-12-18:** in this order: stone and iron tools and the bucket; about 30 iron ore and 12 `gold_ore` (the `_ore` name also matches deepslate); then a **Nether kit** for each player: iron sword, shield, iron chestplate and gold boots, about 11 iron and 4 gold. Kits are made one per craft call, in the order Pearls-Navigator, Portal-Nether, its own, and each whole kit is handed over in one trip, at the portal meetup or to a teammate who asks and waits. A kit is not finished without gold boots, because piglins attack players who wear no gold. Helmets and leggings only if time is left. It never mines diamonds.
    - **Why, from run `20261218-141807`:** the old text, "iron armor and shields for the team", was read as three full sets. The Miner-Smith asked for 3 shields and 12 armor pieces (about 75 ingots) in one `craft_item` call, three times. mine-ai-mcp crafts nothing when any item in a call can't be planned, so with about 60 ingots it crafted none, and went mining for more each time: 71 raw iron in all, about 12 minutes of smelting at about 10 s per item. "Mine any gold ore you pass" got no gold, because `collect_block iron_ore` breaks only iron. The Portal-Nether entered the Nether at 25:46 without armor, shield, gold boots or a sword.
    - **Why this order:** the Pearls-Navigator has no iron gear of its own; the Portal-Nether has its pickaxes but no sword in that run; the Miner-Smith already has its iron sword. One trip per kit, because walking to a teammate twice costs exploring time.
    - **Rejected for now:** a cap on mined iron (a refusal of `collect_block iron_ore` once the carried iron covers the kits). The kit list and the lowered crafts may be enough; to revisit after the next run.
  - **Pearls-Navigator (`Vihreakuula`):** food, wood and supplies for the team by day, food first; hunt endermen by night. It cooks meat with a carried furnace and coal before handing it out, because cooked meat restores about three times as much as raw (cooked mutton 6 food points, raw mutton 2; in the run of 2026-12-18 every player ate raw mutton). It hands food out at the portal meetup and on a chat request, with `drop_item`. Before the Nether it prepares the expedition (food and spare blocks for bridging) and hunts endermen for pearls; in the Nether, bartering gold for pearls is only a top-up. No player held a pearl in any live run up to `20261218-141807`, so pearls get no portal check. It crafts the eyes of ender and locates the stronghold.
    - **Rejected for food delivery:** the shared chest (task 7.1f, not built, and players were often far from base), and walking food to every player (slow while players are spread out).
  - **Whole team:** enters the Nether as one group, finds the fortress and collects blaze rods together. One group rather than a split search, because a weak model coordinates badly at a distance.
  - **Rejected: a "bucket portal"** poured from lava into a cobblestone mold, which needs no diamonds. mine-ai-mcp has no cast tool, so the model would have to plan the mold and about ten exact lava pours itself.
- **Excluded for every role:**
  - `debug_*` and `raw_action`
  - `note_save`/`note_read`, because shared notes come from our own tool (decision 6)
  - `read_recent_events`, which only the player loop calls (decision 14)
  - `query_bot_data`, because it takes SQL, which a small model handles poorly, and the `view_*` tools cover what players need
  - `set_survival_policy`, because it changes the combat, retreat and health-threshold rules of the bot's automatic behaviour. If the defaults turn out wrong, the orchestrator sets a policy once per bot at startup, in code.
- **Allowed pool:** a constant in code lists every tool a role may ever have: the tools in the table above. Role lists from `memory/harness.json` are checked against it at startup, and a run with a tool outside the pool refuses to start. SIM edits (decision 8) can move tools between roles within the pool, but they can never add an excluded tool.
- **Chat rate limit:** the role guard counts each player's `send_message` calls in a sliding window, for example at most 3 per 10 s. Vanilla kicks non-op players for chat spam at roughly 10 quick messages, so the limit keeps bots well below that. Extra messages are refused and logged.
- **Chat length limit:** the role guard refuses chat text over 200 characters. Longer text would be split into several messages, and each one would count towards spam protection.

### 4. Async actions: bounded initial wait, JSON responses, and compact projection
Foreground calls are sent with a bounded `wait_timeout_ms` (default 30 s, max 60 s; configurable on `AsyncActionWrapper`) and a unique `submission_id`. If the result is `pending`, the player's next turns use `wait_for_action` with 30–60 s waits, or check `view_status`. The MCP client's HTTP timeout is set above the longest wait (180 s), so ADK never times out a call that is legitimately waiting.
- **Why:** mine-ai-mcp supports waits up to 120 s natively; raising the default from 5 s to 30 s avoids redundant `wait_for_action` LLM round-trips while keeping calls well under the 180 s HTTP timeout.
- **JSON enforcement and projection:** `AsyncActionWrapper` injects `response_format="json"` on MCP tool calls (excluding non-MCP note tools) so tool outputs return structured JSON instead of multi-kilobyte markdown blobs. Its `after_tool_callback` projects MCP envelopes and oversized (>1500-char) markdown responses into a compact dict for the LLM (stripping duplicate `content`, `survivalPolicy`, `survival`, `request`, and `endFight` outside `the_end`) while `run.jsonl` logs the full raw response (or `RESULT_NOT_RETRIEVED` rewrite) alongside typed error codes extracted from structured JSON and markdown fallbacks.
- **Guard:** the wrapper adds `submission_id` automatically. If the server returns `RESULT_NOT_RETRIEVED`, the error text tells the model which action to wait for.

### 5. The intent is mine-ai-mcp's `rationale`, checked in code
Every mine-ai-mcp tool already requires a `rationale` argument: one sentence of 1–200 characters saying why the action advances the current goal. `McpToolset` passes each tool's input schema to the model unchanged, so the model sees `rationale` as a required parameter on every call. The rationale is the call's intent.
- **Our `before_tool_callback` runs before anything reaches the host:**
  1. It trims the rationale and joins any line breaks into one line.
  2. It refuses an empty rationale with "state why in rationale".
  3. If a rationale is over 200 characters, it cuts it at a word boundary and appends `...` so the host still sees at most 200 characters, marking `rationale_truncated: true` on the `intent` record.
  4. A failure-streak guard counts consecutive real failures per player (ignoring handshake errors and pending waits; reset by any settled success): at 8 failures it refuses one non-survival action with a warning, and at 16 (and every 16 after) it blocks tools that failed at least 3 times for 5 turns, logging a `stuck` record.
  5. It allows one game action per response. It counts the game-changing calls in one model response, lets the first through, and refuses the rest with "wait for the result of <first action> first". This avoids `RESULT_NOT_RETRIEVED` loops when the model emits parallel tool calls.
  6. It then applies the role allow-list, game-rule and precondition checks (`pick_up_items`, `temporary_workstation`), `drop_item` `allow_equipped` defaulting, and the chat rules (appending the sender's position tag).
- **The host checks the same schema again,** so the rule is enforced twice in code.
- **Logging:**
  - Each rationale is logged as an `intent` record linked to its `tool_call`, with `kind: "action"` for game-changing tools and `kind: "info"` for information tools such as `view_status` and `wait_for_action`.
  - Intents go to the run log and live view, never to `send_message`.
  - The host also stores rationales in its own database, which gives an independent record to check the log against.
- **Calls the loop makes itself,** such as `read_recent_events` and `view_status` before each model call, send a fixed rationale (`"orchestrator: per-turn observation"`). They are logged as observations, not intents.
- **Why:** it reuses a field the host already enforces. Whether the model returns text next to its tool calls doesn't matter, so the empty-text deadlock can't happen. It needs no change to the tool schemas, and each intent is tied to exactly one tool call.
- **Alternatives:**
  - The model's response text as the intent, captured with an `after_model_callback`. Rejected, because OpenAI-compatible servers often return tool calls with empty content, which would refuse every action.
  - An extra `intent` argument added to every tool and stripped before forwarding. Rejected, because it duplicates `rationale`.
- **Result (task 1.3, 2026-12-09):** Qwen filled a required `rationale` with a sensible sentence in 10 of 10 calls (threshold 9).

### 6. Shared team notes are our own function tool
`team_note_save(text, rationale)` and `team_note_read(rationale, n)` are ADK function tools backed by an in-memory list that belongs to the run. The list is written to the run log and discarded at run end. Each run also starts every mine-ai-mcp host with a fresh `--data-root` under the run directory, so nothing persists inside mine-ai-mcp either.
- **Why:** mine-ai-mcp notes are private to each bot and persistent, which matches neither "shared" nor "reset per run".

### 7. Admin: an in-process agent that whispers over RCON
The admin has no bot of its own. Everything it observes already comes from the orchestrator and the server log.
- **Read tools:**
  - `read_team_chat`: public chat lines parsed from `latest.log` by the log watcher (decision 9), with the sender filter applied (decision 13). It returns at most the newest 50 unread lines, to keep the admin's prompt bounded. When older unread lines are dropped, the first line says so, as `(skipped N older lines)`; the dropped lines stay in `latest.log`.
  - `read_player_status(player)`: the latest status that the player's own loop fetched with `view_status` before its last model call (decision 14). It comes from an in-memory cache, together with its age. Before sending statuses to the Admin LLM, `summarize_player_status` projects each entry to a compact summary (`available`, `age_s`, `health`, `food`, `dimension`, `pos`, `on_ground`, `activity`, and top 8 `inventory` stacks), dropping large `endFight`, `nearby`, `tools`, `mobility`, and `survivalPolicy` blobs. The admin never opens a connection to a player's host, so it can't consume a player's events or take up its action queue.
  - **Intents and actions:** the players' recent intents, tool calls and results, from the orchestrator's in-memory trace.
- **The only acting tool is `whisper(player, text)`:**
  - **Validation, in Python first:** the name must be a teammate, the text must be one line of at most 200 characters with no leading `/`, and the per-player cool-down must have passed.
  - **Sending:** the tool then sends exactly `msg <player> <text>` over RCON. It never sends any other RCON command.
  - **What the player sees:** a whisper from `Rcon` (Minecraft 1.21.4's RCON command source).
- **Review cadence:** the admin runs a review turn on a fixed cadence (for example every 60 s) instead of continuously. A live run starts the admin with the default cadence, 60 s, without any option. From commit `a34da1e` until task 7.1m, the launcher started the admin only when a cadence was passed explicitly, which the command line never did, so the runs of 2026-12-18 had no admin. The tests always passed a cadence and missed it.
- **Drift detection is split between model and code:**
  - **Labelling:** in each review, one batched model call labels the rationale of every new player intent as `in_role`, `off_role` or `detour`. `detour` covers fleeing, eating or answering a teammate. Work a player needs for its own role is `in_role`: gathering wood, stone, iron or diamonds, crafting and smelting its own tools, and getting food for itself. The call asks for strict JSON only; `parse_admin_batch` strips markdown fences and extracts valid JSON objects or bare label lists even from prose-wrapped replies. When a reply still cannot be parsed or validated, it drops the batch and logs both a warning and a `recovery` record (`agent: "Admin"`, `reason: "admin_batch_dropped"`, `raw_len`, and a secret-redacted `<=200`-char `preview`).
  - **Why labels and not a code rule:** the tool filter already blocks out-of-role tools, so the drift that remains is visible only in what a player does with its common tools, for example the Portal-Nether player farming wheat with `collect_block`.
  - **Threshold, in code:** code keeps a sliding window of the last N labels per player and starts strict (for example M = 5 of N = 6). It allows a whisper only when at least M labels are `off_role`, no teammate chat in the window asked that player for that work, and the cool-down has passed. Erring towards silence is deliberate: a missed correction costs little, but a wrong one distracts a player that was doing the right thing.
  - **Whisper text:** once the threshold is met, code sends a fixed one-line text that names the player's role and its next step, the same line as on the team board (decision 18) but never with a position. "Return to your role objective" alone had no visible effect in the 10-minute run of 2026-12-17. It goes through the validation above. The model no longer writes it: in the run of 2026-12-17, 4 of 7 whispers were raw label JSON, because the same strict-JSON agent did both jobs.
  - **Shared team work is in-role.** The admin's prompt holds each role's own text and also the shared goal (`GOAL` in `roles.py`): the Nether as one group, the fortress and blaze rods, beds at the stronghold, the End fight. Work from the shared goal is `in_role` for every player.
  - **No corrections after the portal.** Once the ladder tracker (decision 9) has verified step 5, the nether portal, code sends no more drift corrections. Labels are still logged. From then on almost all work is shared, and a "return to your role" whisper could only pull a player away from the group. Rejected: relying on the shared goal in the prompt alone, because a weak model can still label a long fortress search as off-role, and a long run of similar intents is exactly what trips the threshold. Limit: drift after the portal goes uncorrected.
  - **Logging:** labels, thresholds and the decision are logged, so drift is measurable for SIM predictions.
  - **Checking label quality:** after the smoke run, a person labels about 50 logged intents by hand. The agreement rate with the admin's labels goes into the report and is used to set M and N (task 7.4).
- **Gate test (task 4.1):** right after the first host and RCON work, `msg <bot> test` is sent over RCON. The RCON path is used only if the bot's events in JSON mode show `channel: "whisper"` from the RCON sender.
  - **Result (verified via `scripts/check_whisper.py`):** PASS. `msg Gunther test` over RCON arrived in `read_recent_events` (JSON mode, `response.data.result.events`) with `type: "player_message"`, `channel: "whisper"`, `direction: "incoming"`, `username: "Rcon"`, `message: "test"`. RCON is the whisper path; the fallback bot is not needed.
- **Fallback if the gate fails:** a short Node.js Mineflayer bot sends the whispers instead. It uses the same Mineflayer fork and `minecraft-data` references that mine-ai-mcp's `package.json` pins, and joins in spectator mode, set over RCON. The `whisper` tool hides which path is used, so the rest of the design is unchanged. With that fallback, the sender filter allows whispers from the admin bot's name.
- **Why:** the admin bot only ever provided whispers and chat. RCON and the log watcher already exist, so dropping the bot removes a second runtime, an HTTP API, the spectator-mode step and one bot's load on the machine.
- **Alternatives:**
  - The Mineflayer bot as the primary path. Kept only as the fallback.
  - Injecting text straight into a player's context. Rejected, because it isn't in-game, so it can't be seen in a demo.

### 8. SIM as a JSON file following the paper's record format (Appendix D.3)
`memory/sim.json` holds `{next_id, problems:[{id, name, opened_run, attempts:[{run, accepted, what, rationale, roles, predicted, fixed, missed, model, date}]}]}`. The paper's merging of problems with identical root causes into aliases is left out. With about 7 SIM rounds, two problems with exactly the same text are not expected, and the Proposer cites existing problems by id. `memory/sim.md` is a generated journal for the report. The evolved harness is stored separately in `memory/harness.json`: per-role extra instructions and tool-filter changes. That is the only thing players see.

**Between-run flow:**
1. Build the run summary from the log.
2. Grade the last accepted attempt: compare its `predicted` items with the summary, then fill `fixed` and `missed`. A run whose end reason is `llm_unavailable` is not graded. It is reported as an infrastructure failure, and the attempt waits for the next valid run.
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
| 12 | ten crystals | RCON `execute in minecraft:the_end if entity @e[type=minecraft:end_crystal]` reports a count of 0 under the guards below (polled every 10 s while a bot is in the End) | none |
| 13 | Ender Dragon | advancement "Free the End" | none |

- "Acquire Hardware" (smelting an iron ingot) is logged as a game event, but it does not mark step 2.
- Stats give a time accurate to the polling interval, and the summary states that resolution.
- **Step-12 guards.** The query only counts loaded entities, and RCON commands run in the Overworld unless told otherwise.
  - **Dimension:** the query is pinned to the End with `execute in minecraft:the_end`.
  - **Count:** every reported count is logged, so the fall from 10 to 0 is data for the report.
  - **When a zero counts:** only while the position sampler shows a bot in the End within 64 blocks of (0, 0), and only after an earlier query has seen at least one crystal. Every pillar is then within about 110 blocks of that bot.
  - **View distance:** tuning (task 7.3) must keep it at 8 chunks or more, so the pillars stay loaded.
  - **No `forceload`:** it would change how the world ticks.

### 10. Run log: JSON Lines plus a minimal live view
`runs/<timestamp>/run.jsonl` holds one record per event with `type` ∈ {`run_start`, `intent`, `tool_call`, `tool_result`, `refusal`, `chat`, `whisper`, `game_event`, `ladder`, `position`, `explored`, `llm_call`, `drift`, `recovery`, `sim`, `summary`}. `llm_call` holds the agent, `duration_ms`, additive `queue_wait_ms` and `inference_ms` (splitting semaphore wait from model inference), token counts, additive `finish_reason` and `response_preview` when `output_tokens <= 5`, and the error and retry count if any. `drift` holds the admin's labels and threshold decisions (decision 7). `recovery` holds disconnects, reconnects, host restarts, turn-limit stops (decision 15) and dropped Admin label batches (`reason: "admin_batch_dropped"` with `raw_len` and redacted `preview`, decision 7). `chat` and `whisper` records carry `filtered: true` when the sender filter (decision 13) kept them from the agents. `position` and `explored` feed the world view (decision 12). `intent` records carry `kind` (`action` or `info`, decision 5). The summary's `end_reason` is exactly one of `time_box`, `dragon_killed`, `interrupted` or `llm_unavailable`. Alongside the original counts, `summary` includes additive `failed_tool_calls.by_code` (resolved error codes), duration-normalized `rates` (`deaths_per_hour`, `failed_tool_calls_per_hour`, `refusals_per_hour`, `tool_calls_per_hour`, `llm_calls_per_hour`), and per-agent `time_budget` (`llm_time_s`, `llm_time_pct`, `queue_wait_s`, `tool_calls`, `wait_for_action_calls`, `max_llm_calls_hits`, `still_pct`). These values are additive and fixed so runs across durations stay comparable. The live view starts as a colourised terminal tail that follows the log file. A small web page that streams the same file is optional. A redaction filter removes `Authorization` headers, the Lehmus key and the RCON password before writing.

### 11. Process supervision in one launcher
The package lives in `src/mcteam/` and is managed with uv (`uv sync`; `requires-python >=3.12`). `uv run python -m mcteam run [--minutes N]` performs the full sequence. `--minutes` defaults to 30.
1. checks `.env`, and checks that Lehmus is reachable
2. checks that the mine-ai-mcp clone in `server/mine-ai-mcp/` is at the pinned commit, and refuses to start otherwise
3. restores the pristine world from `worlds/seed-97996358.tar`
4. starts the server and waits for "Done"
5. starts 4 mine-ai-mcp hosts with `bun server/mine-ai-mcp/src/server/host.ts --listen-port <port> --data-root <fresh run dir> --username <bot name>` on ports 25575–25578, then waits on `/health`. A host that does not become healthy is stopped and started again, up to 3 attempts with a short backoff (also used for mid-run restarts). This is a workaround: mine-ai-mcp's fixed 5 s heartbeat watchdog can kill a slow cold start, and it has no flag to change it
6. starts the position sampler (decision 12). The map server starts only if it has been built (Priorities).
7. builds the agents (players, admin, Proposer, Selector) and runs the map-leak check over the built agent definitions and harness, refusing to start if any leak is found
8. runs the agents
9. writes the summary
10. tears everything down in reverse order

Ctrl-C triggers the same teardown.
- **`prepare-world`** runs once and does three things:
  1. It generates the pristine world.
  2. It writes `eula.txt`, but only when the operator has set `ACCEPT_MINECRAFT_EULA=true` in `.env`. Otherwise it stops with a link to the EULA.
  3. It clones mine-ai-mcp at the pinned commit into the git-ignored `server/mine-ai-mcp/` and runs `bun install --frozen-lockfile`. Upstream ships a `bun.lock`.
- **Why a clone instead of `bunx github:…#<commit>`:**
  - `bunx` can fetch mine-ai-mcp, a Mineflayer fork, a block-highlighter package and a `minecraft-data` tarball from GitHub at the start of every run, and four hosts starting at once race over the same package cache.
  - With the clone, starting a host needs no GitHub access. Lehmus still needs the University network or VPN.
  - The commit check proves which version ran.
  - Nothing is copied into the tracked repository or patched.

### 12. World view: a 2D map fed by a read-only SQLite sampler, plus a human spectator
Operators need to see where the bots are and how they move. The server stays **vanilla 1.21.4**, so the view is built from data we already have rather than from server plugins.

- **Sampler:**
  - **The database:**
    - Every mine-ai-mcp host keeps a SQLite database at `<data-root>/<world-id>/bots/<bot-id>/bot-data.sqlite`, in WAL mode. The sampler finds it once with a glob and then reuses the path.
    - Hosts are never started with `--bot-data-persistence temporary`, which would put the file in the system temp directory.
    - Its `bot_status` table holds `dimension`, `x`, `y`, `z`, `yaw`, `health` and `food`, refreshed on events and by a one-second heartbeat. Its `frontier_chunks` table holds the chunks the bot has observed, keyed by dimension.
  - **Sampling:**
    - Every 2 s (configurable), the orchestrator opens each database **read-only** (`mode=ro`) with a short busy timeout (about 200 ms).
    - It reads `bot_status` and writes one `position` record per bot. When `frontier_chunks` gains rows, it writes `explored` records with the new chunk keys.
    - A read that fails because the database is locked counts as a skipped sample and is logged. Task 8.1 verified 0/30 (0.0%) skipped samples over 60 s with `read_recent_events` intact, and recorded `journal_mode=wal`.
  - **No side effects:** it makes no MCP calls, so it never advances the `read_recent_events` cursor and never occupies a bot's action queue.
- **Map server:**
  - A small HTTP server in the orchestrator process serves one static page. The page gets `run.jsonl` records through Server-Sent Events.
  - Live view tails the current run. Replay loads a finished run's file and adds a time slider.
  - It draws a canvas per dimension with bot markers, trails, shading for explored chunks, death and ladder markers from the log watcher (decision 9), and a side feed of latest intents, chat and whispers.
  - It binds to `127.0.0.1` by default. LAN binding is an explicit option.
- **Human spectator:**
  - `server.properties` sets `white-list=true` and `enforce-whitelist=true`. The whitelist holds the three player bots and the operators' accounts, plus the admin bot only if the RCON whisper gate fails (decision 7).
  - **Joining as a spectator:**
    - The log watcher sees a join by any name that is not a player bot (the whitelist admits only operators), and the runtime runs `gamemode spectator <name>` over RCON. It logs a `game_event` with `event: "spectator"`, or a `recovery` with `reason: "spectator_failed"` if RCON fails.
    - `prepare-world` writes an empty `ops.json`, which also revokes op rights granted earlier.
    - There is a short window, typically under a second, between the join and the mode change. Operators are told not to act in it. It is not enforced, because vanilla has no per-player default game mode.
  - **Following a bot:**
    - Human operators are not ops, so they can't use `/spectate`, which needs operator level 2.
    - They follow a bot by clicking it, or with the spectator teleport menu (key `1`).
    - Making them ops would let a human change the world and spoil the evidence.
  - Non-bot names are excluded from ladder, death and chat metrics.
- **Why:**
  - It reuses the run log, so live view, replay and report figures all come from one source.
  - It needs no server mod, no 1.21.4 render support and no GPU.
- **Coupling:** the sampler reads mine-ai-mcp's internal tables. This is acceptable because the commit is pinned. A schema check at startup (the expected columns exist) fails fast if a commit bump changes them.
- **Alternatives:**
  - squaremap, BlueMap or Dynmap: rejected, because they need a Paper or Fabric server and we keep vanilla.
  - prismarine-viewer on a camera bot: rejected, because 1.21.4 support is uncertain, it is heavy on a laptop that already runs four bots, and it gives one bot's view rather than the team overview.
  - Polling `view_status` over MCP: rejected, because it adds tool traffic to every host and gives no explored-chunk history.

### 13. Sender filter on chat and whispers
- Only the player loop reads a player's events (decision 14). It calls `read_recent_events` in JSON mode before every model call and passes the structured events through a plain filter function before anything reaches the prompt:
  - It drops events with `direction: "outgoing"`, the bot's own messages, so a player doesn't read back its own chat as if a teammate sent it.
  - It keeps `chat` events only when `username` is one of the three player bots.
  - It keeps `whisper` events only when `username` is `Rcon`, the admin's RCON whispers. With the fallback admin bot (decision 7), the bot's name is allowed instead.
  - It labels every kept line with the sender's role, for example `<WillSmith (Miner-Smith)> need 3 obsidian` and `<Rcon (Admin)> ...`.
- The admin's `read_team_chat` applies the same chat rule to the chat lines from the log watcher.
- Every removed event is logged as `chat`/`whisper` with `filtered: true`. The summary counts them by sender.
- **Why a plain function:** a function on structured events is easier to unit-test than a callback that rewrites tool results, and the model never calls `read_recent_events` itself.
- **Why filter at all:** human spectators share the server, and in offline mode any name can join. Filtering in code keeps the agents' inputs to the team and the admin regardless of who else is present. The filtered records are also evidence for later safety evaluation.
- **Limit:** this does not protect against injection relayed by a teammate bot. Safety evaluation of bot-to-bot injection is planned as a separate capability.

### 14. Bounded player context
A 30-minute run produces hundreds of turns per player, and every `view_status` or `read_recent_events` result is large. Without a bound, the small model's context fills and its quality drops long before the run ends.
- **The loop owns event reading.** `read_recent_events` advances the bot's read cursor, so it has exactly one reader: the player loop. Before every model call, the loop:
  - calls `read_recent_events` once in JSON mode and filters the result (decision 13)
  - calls `view_status`, which also fills the admin's status cache (decision 7)

  It does this on every call and not only at the start of a turn, because a turn can last minutes, and an old status or an unseen request misleads the model.

  The model never gets `read_recent_events` (decision 3), so a weak model can't forget to check chat, and nothing competes for the cursor.
- Each player loop owns its prompt (`PlayerLoop` wires its own bounded `before_model_callback` directly to its status, chat and death tracker). Every turn, `before_model_callback` rebuilds `llm_request.contents` in **prefix-stable order** (`[*shortened_older_turns, header_content, *bounded_current_turn]`):
  - the system instructions: role, harness and the team list (`name = role` with special tools in parentheses)
  - the last K tool-using prior turns (for example K = 8), with old tool results shortened to one line; if the previous turn hit the call cap, its last tool result keeps the current-turn bound instead, because the model has not read it yet; completed prior turns with zero tool use are dropped before slicing so empty-reply loops cannot poison the prefix
  - a live header placed **after** older turns (so older turns stay a stable KV cache prefix):
    - a compact status line (`format_status_line`, backed by shared `extract_status_snapshot`): `health`, `food`, `dimension`, `position`, the whole inventory with identical items added together (`inv=[empty]` when it is known to hold nothing, left out when it is unknown), footing (`stance=airborne`, `in_water`, `in_lava`), clock `phase`, non-idle `activity`, and compact nearby `hostiles`, `mobs`, `players` and `drops`
    - the team board (decision 18)
    - the latest team notes
    - filtered chat and whispers from the last 5 minutes, newest 10 at most, each line with its age and the sender's role
  - the current turn's messages and tool responses, with oversized current-turn tool responses bounded (`max_current_result_chars=2400`)
- **Tool-choice and schema guards in `before_model_callback`:**
  - Sets `tool_config` mode to `ANY` on the first model call of a turn (before any tool has run in the current turn) and `AUTO` once a tool call has occurred, preventing text-only empty-turn loops.
  - Filters `END_GAME` tool declarations out of `llm_request.config.tools` whenever the observed dimension is known and not `the_end` (keeping them automatically in `the_end` or when dimension is unknown).
- The session still stores everything, and the run log keeps the full record.
- A turn is capped with `RunConfig(max_llm_calls=…)`, for example 6. Hitting the cap ends the turn, logs a `recovery` record and starts a new turn.
- A death is added to the next turn's status line as "you died (cause), items dropped at last position", which covers recovery after death. The death comes from the bot's own event feed, or from the log watcher, whichever reports it first.
- **Alternative:** summarising old turns with an extra LLM call. Deferred, because it doubles the calls per player. The window plus team notes is tried first.

### 15. Resilience: retries, concurrency limit, reconnects
- **LLM calls:**
  - All 7 agents share one `asyncio.Semaphore`, for example with 4 slots, around model calls, so Lehmus is not flooded.
  - Timeouts (including status 408), 429s and 5xx errors are retried with exponential backoff and jitter, up to 5 attempts.
  - The client's own retries are turned off (`max_retries=0`), so the 60 s timeout really is 60 s and every attempt is logged.
  - If every attempt fails for longer than a configured limit (for example 5 min), the run ends with end reason `llm_unavailable`.
- **Malformed tool calls:** invalid JSON arguments or an unknown tool name are turned into an error result for the model, not an exception, and they are logged as `refusal`.
- **Bots and hosts:**
  - A supervisor task polls each host's `/health` and watches the log watcher for kick and leave lines.
  - When a bot is gone, that player's loop pauses. The host is given a fixed time to reconnect, after which it is restarted with the same `--data-root`, and the player then resumes. Other players keep playing.
  - Each restart is a `recovery` record and is counted in the summary.
  - **Session encapsulation and expiry:** `BotSession` (`src/mcteam/session.py`) hides bot transport and lifecycle behind one seam with two adapters: `McpBotSession` (owning the same-task `_McpObserver` and role-filtered `McpToolset`) for live runs, and `FakeBotSession` (owning the offline fake toolset, advancing event cursor, and dry-run state) for dry runs. Because the host closes an MCP session after 30 minutes without traffic, `session.reconnect(agent)` resets the observer, swaps the toolset, and refreshes `agent.tools` (preserving non-MCP note tools) after any pause, loop error, or "missing or invalid session" error, and `session.close()` tears both down cleanly.
- **End conditions:** the orchestrator's main task waits on the first of these: time-box, verified dragon kill (decision 9), operator interrupt or LLM unavailable. It then cancels the agent tasks and runs the normal teardown.

### 16. Offline dry run and tests
Graders probably have neither VPN access nor a Minecraft server, and "runs without errors" is a requirement.
- **The fake toolset:**
  - A set of Python function tools with the real mine-ai-mcp tool names and canned results: pending then settled actions, events with chat, whispers and outgoing messages, and a `RESULT_NOT_RETRIEVED` case.
  - It takes the place of the MCP toolset, so the dry run skips only the MCP transport. Tasks 1.5 and 3.2 test the real transport.
  - It is about half the work of a fake MCP server, and every callback, guard, filter, logger and the summary still runs.
- **`FakeLlm`** is an ADK `BaseLlm` that replays scripted responses:
  - a tool call with a valid rationale
  - a tool call with an empty rationale
  - a tool call with an over-long rationale
  - two parallel calls
  - malformed JSON
- **The dry-run command:** `uv run python -m mcteam run --dry-run --minutes 1` runs all 6 agents against these fakes, with no server, Bun or Lehmus. It writes a normal `run.jsonl` and summary. `--sim` defaults to `off`; `--players` runs a role subset.
- `pytest` covers the guards, the filter, the validator, SIM grading, the ladder mapping and redaction, all offline.
- `ruff` (linter) and `ty` (type checker and language server) are included in the `dev` dependency group and run offline via `uv run ruff check` and `uv run ty check`.
- README explains both commands first, before the full setup.

### 17. Game rules are looked up in code
In the runs of 2026-12-16 and 2026-12-17 the bots acted on wrong game facts: an iron pickaxe for obsidian (about 8 minutes), string from sheep (about 4.5 minutes), clay for a furnace (about 4 minutes). mine-ai-mcp's errors did not correct them. `CRAFT_PLAN_UNAVAILABLE` never names the missing item, and "missing `pale_oak_log`" only means any log. So code looks the rule up and shows it when it is needed.
- **Source:** the vanilla 1.21.4 server jar that `prepare-world` already downloads (`server/versions/1.21.4/server-1.21.4.jar`). It is read once at startup. Nothing from it is copied into the repository.
  - **Folders read:** `recipe`, `loot_table/entities`, and the item and block tags those need (including `needs_*_tool`). Never structure, chest-loot or world-generation data, so knowledge level A holds.
  - **No jar,** as in the dry run or on a grader's machine: the lookup is empty, `run_start` records `game_rules: 0`, and the run continues without rule lines.
- **What a rule line says:** how an item is crafted, smelted, dropped or mined, for example `furnace: 8 cobblestone or blackstone or cobbled_deepslate`, `string: dropped by spider, cave_spider`, `obsidian: needs a diamond or netherite pickaxe`. Item groups are written as "any planks" or "any logs", not as one wood type.
- **Five uses, in build order:**
  1. **Rule lines from the intent.** When a call's rationale or item arguments name an item the lookup knows, its rule line is added to the result the model sees. At most 3 lines per result, and each item at most once per player per 5 minutes. Sticks and planks are left out as too common.
  2. **Clear crafting errors.** When `craft_item` or `view_crafting_requirements` fails with `CRAFT_PLAN_UNAVAILABLE` or `CRAFT_MATERIALS_MISSING`, the model sees the recipe for the requested amount and what is missing. What it carries is already in the prompt header. For an item the lookup doesn't know, the original error stays. A metal ingot smelted from a raw ore gets its smelting rule instead, because its only crafting recipe takes nuggets.
  3. **Refusing impossible collection,** in the `before_tool_callback`:
     - `collect_mob_drop`, when the mob's loot table (including its variant tables, such as sheep colours) doesn't list the drop **and** another mob's table does. The refusal names those mobs. The second condition matters because worn gear, such as a skeleton's bow, is in no loot table and must stay allowed.
     - `collect_block`, when the block needs a better pickaxe than any the player carries. The refusal names the pickaxe. If the inventory is unknown, the call goes through.
     - `collect_block` for stone-type blocks, when the player carries no pickaxe at all. The refusal says to craft a wooden pickaxe first and how many logs that takes. mine-ai-mcp rejects these calls too, but its error starts with "none could be reached", and in 6 of 15 such failures the bot's next three actions were neither getting wood nor crafting.
       - The blocks are the jar's tags for Overworld stone, Nether stone and coal ores, plus `cobblestone` and `cobbled_deepslate`. The wider `mineable/pickaxe` tag is not used, because 62 of its blocks, such as rails and lanterns, also drop without a pickaxe.
  4. **Swapping `cobblestone` for `stone`** in `collect_block`, just before the call runs. The tool mines only blocks with the given name, and natural cobblestone is mostly the wall of a spawner room, while stone is almost everywhere and drops cobblestone, which the tool counts towards the request.
     - In the 30-minute run of 2026-12-17 (13:11 UTC) two players walked over 100 blocks into a spawner room this way, and a third followed one of them. Two of them died. The tool's own description warns about this, so another prompt tip would not be enough.
     - It happens only when the player is known to be in the Overworld and gave no exact coordinates. The Nether has no stone, and coordinates mean that one block is wanted.
     - It is a swap and not a refusal, because a refusal costs another model call. The player is told in the result's rule lines. This use needs no server jar.
     - **Limit:** it removes the pull towards spawner rooms. Mining stone can still open a cave.
     - **Item names are swapped for the block that drops them** in the same place: `raw_iron`, `raw_gold`, `raw_copper`, `diamond`, `coal`, `lapis_lazuli`, `redstone` and `emerald` become their `_ore` block, and `flint` becomes `gravel`. mine-ai-mcp's `collect_block` matches exact block names only (and `logs`). For a name that is no block it finds no targets but still explores outward until cancelled. In all live runs up to 2026-12-18, `raw_iron` got nothing in 6 of 6 calls (807 s) and `flint` in 4 of 4 (227 s). In the run of 2026-12-18 one player walked 497 blocks for `raw_iron`, while another got 16 from `iron_ore` within 23 blocks. Its `_ore` names also match the deepslate variant, so the swap needs no depth.
       - It is a fixed table and not derived from the jar's block loot tables, because the rule lookup reads only recipes, entity drops and tags (see Source). The table covers every failure seen. Unknown non-block names, such as `diamond_pickaxe` (3 calls), still go through.
       - Like the cobblestone swap, it applies only without exact coordinates and needs no server jar. Unlike that swap, it applies in every dimension, because no item name is ever a block.
  5. **Water, food, fuel and gear, from the runs of 2026-12-18** (added 2026-12-18). None of these needs the server jar.
     - **Obsidian needs a water bucket unless it is near.** mine-ai-mcp's `collect_block obsidian` casts obsidian from lava only when the bot carries a `water_bucket`; otherwise it searches for obsidian that already exists. In that run the Portal-Nether carried an empty bucket, walked 136 blocks down to Y -55 and spent 216 s. So, in the `before_tool_callback`, a `collect_block` for obsidian without exact coordinates and without a carried `water_bucket` calls `view_blocks find obsidian`. If the nearest is within **32 blocks** the call goes through, because walking there is faster than fetching water and finding lava. Otherwise it is refused: fill the bucket with `use_bucket` at water, then ask again, and with a water bucket `collect_block` makes obsidian from lava. An unknown inventory lets the call through, like the other refusals.
     - **Water is pointed out to an empty bucket.** Before each turn in the Overworld, when the player is known to carry an empty `bucket` and no `water_bucket`, the loop calls `view_blocks find water`. Water within **16 blocks** adds one line to the prompt header: the distance and position, and "fill your bucket now with use_bucket". It is a nudge and not an action by code, because a fill is a game action and carries the model's intent. It applies to every role: mine-ai-mcp also uses a carried water bucket to break falls. The position comes from this run's own observation, so knowledge level A holds.
     - **Eating continues to a full bar.** mine-ai-mcp's `eat_food` eats one item per call, so a weak model ate one bite and went back to work (16 `eat_food` calls in that run, each a model turn of about 16 s), while health only comes back at 18 food points or more. After a settled, successful `eat_food`, code calls it again with the same food until food is 18 or more, that food runs out, a bite fails, or 10 bites. These bites are code's, with a fixed rationale, so they cost no model call. Rejected: telling the model to keep eating, which costs a model turn per bite and is still often ignored.
     - **Cooked food is eaten first.** An `eat_food` call that names a raw meat or fish while the player is known to carry its cooked form eats the cooked one, from a fixed table (`beef`, `porkchop`, `mutton`, `chicken`, `rabbit`, `cod`, `salmon` and `potato` to their cooked or baked forms). The result says so. It is a swap, like the cobblestone swap, so it costs no extra model call.
     - **Hints after a failure.** When `eat_food` fails because the player carries no such food, the result adds the first hint that applies:
       - **An animal in view:** "hunt cow (6 m) with collect_mob_drop", naming the nearest mob in the player's last status that drops a raw food item. A mob counts when the jar's entity drops (`GameRules.drops`) include a key of the cooked-food table, so there is no hand-kept animal list.
       - **The Pearls-Navigator itself:** "go up to the surface (Y 63+) and hunt animals".
       - **Otherwise:** "ask Vihreakuula (Pearls-Navigator) for cooked food in chat", with the name taken from the role definitions.
       - **Why, from run `20261218-141807`:** the only hint was "ask Vihreakuula". The Portal-Nether followed it on the surface instead of hunting the animals in view. The Pearls-Navigator, out of food at Y 6, would have been told to ask itself.
       - **Rejected:** code hunts by itself when food is low (it takes the body from the model for a long action), and a refusal to go underground with fewer than 3 food (a new refusal rule; to revisit if the hint and the reserve are not enough).
     - **Food hand-overs keep a reserve.** In the `before_tool_callback`, a `drop_item` call lowers its food counts so the giver keeps at least 3 food items: the raw and cooked forms of the cooked-food table, plus bread and apple. When no food can be spared, the food in the call is refused (`food_reserve`). Other items in the call are unaffected, and an unknown inventory lets the call through. In run `20261218-141807` the Pearls-Navigator handed 7 of its 8 cooked mutton to the Miner-Smith, unasked; `drop_item` with `to_player` walked it down to the Miner-Smith at Y 16. It stayed below to hunt endermen, ran out of food at 14:31 and starved at Y 12. Three mutton would have let it climb out.
       - **Rejected for now:** refusing a food hand-over when the recipient is far underground. It treats the descent itself, but needs a depth threshold. To revisit after the next run.
     - **Crafts are lowered to what the player can make** (added 2026-12-18). In the `before_tool_callback`, a `craft_item` call whose items need more metal ingots or diamonds than the player carries is lowered item by item, in the order given, to what the carried ones make, from the jar's recipes; an item none of can be made is removed. Wood is not counted, because planks and sticks come from logs along the way and use 2 already explains it. If nothing can be made, or the inventory or recipes are unknown, the call goes through and use 2 explains the error. The player is told, and the `tool_call` record gets `requested_items`. In run `20261218-141807` this would have turned the Miner-Smith's 75-ingot call into kits from its 60 ingots at 11:19.
       - **The craft error names the shortfall:** when a batch fails, use 2 also says how many of each ingot the player carries ("missing: 15 iron_ingot (you carry 60)"). Replaying that run, use 2 did explain all three failed batches ("missing: 15 iron_ingot" on the last), but the explanation reached only the model and was never logged, so the log looked silent. The Miner-Smith then mined more iron instead of crafting less, which the lowering above prevents. The explanation is now logged in an additive `craft_explained` field of the `tool_result` record.
     - **No Nether without a kit before minute 22.** In the `before_tool_callback`, `enter_nether_portal` is refused (`nether_kit`) unless the player carries or wears gold boots, an iron or better chestplate, a shield and an iron or better sword. The refusal names what is missing and says to wait at the portal and say so in chat. From minute 22 of the run, or with an unknown inventory, the call goes through. It reads the inventory code already keeps and the run clock, so it costs no model or game call. The inventory must include worn items, to be checked while building it.
       - **Why the cap:** without it a Miner-Smith that never finishes the kits would keep everyone out of the Nether for the whole 30-minute run. Minute 22 leaves about 8 minutes for the fortress, which the last run reached 4 minutes after entering.
       - **Rejected:** a pearl count at the portal for the Pearls-Navigator (no pearls in any run so far, so it could never enter), and no gate at all (the Portal-Nether went in alone and unarmed).
     - When `smelt_item` fails with `SMELT_FUEL_MISSING`, it adds "mine coal_ore nearby: any pickaxe works, and one coal smelts 8 items".
     - **Limit:** the 32- and 16-block distances are first guesses, to be checked against the next runs. A player can still ignore the water line.
- **Logging:** `run.jsonl` keeps mine-ai-mcp's raw result. The `tool_result` record gains an additive `rules_shown` list (and `craft_explained` when use 2 rewrote a crafting error), and refusals are logged as `refusal` with the reason `impossible_source`, `tool_tier`, `no_water_bucket`, `food_reserve` or `nether_kit`. A swapped call's `tool_call` record holds the arguments that ran, plus an additive `requested_block` with the name the player asked for (`requested_food` for the cooked-food swap, `requested_items` for a hand-over lowered to keep the food reserve or a craft lowered to the carried ingots). Each extra bite while eating to a full bar is logged as a `tool_call` and `tool_result` with an additive `by_code: true`.
- **Evidence so far:** replaying the three run logs, the items in the intents matched every one of the 12 wrong-fact cases checked, and about 35% of calls would get a rule line, about 60 characters each. This shows the right rule would appear, not that the model follows it.
- **Alternatives:**
  - More facts in the prompt: only covers mistakes already seen.
  - Telling the model to call `view_crafting_requirements` first: it was called 8 times in three runs, and its plan is empty for items such as shears.
  - Every recipe in the prompt: about 810 craftable items.
  - A second model checking each action: slower, and it can be wrong too.
- **Limit:** it corrects facts, not priorities. The next-step line on the team board (decision 18) is meant for those.
- **For the report:** the players no longer rely only on what the model knows about Minecraft. Runs made before this change are not comparable with later ones, so the SIM-off baselines are run after it.

### 18. Team board and shared chest
In the two 30-minute runs the players chased each other to hand items over (5 of 12 attempts in run 1 worked), a request was visible for one turn only, and nothing told a player what its team needed next. Code now writes a short board into every player's prompt header.
- **The board is written by code only.** Players can't write to it, so it is not a channel between them. It holds:
  - **Base:** the Portal-Nether player's position at its first status, so it comes from the current run.
  - **Chest:** the position of the first chest placed near the base, taken from the settled `place_block` result. Until then: "no chest yet".
  - **Ladder steps done,** from the ladder tracker (decision 9), never from claims.
  - **This player's next step,** one line, with the rule line from decision 17 when the step is an item to craft.
  - **Teammates,** one line each: live position, distance and `moving` or `waiting`, from the status cache that each player's own loop fills (decision 14, the same cache the admin reads). A status older than **60 s** is marked stale (a first guess). In run `20261218-141807` the Portal-Nether and the Pearls-Navigator each navigated to the other's chat coordinates, which went stale as soon as both moved: they passed within about 70 blocks at 14:37 and ended 198 blocks apart.
- **Next step, per role:** the first step in the role's range that the team has not reached.

  | Role | Own steps | When they are done, until step 11 |
  |---|---|---|
  | Portal-Nether | 4–5 (with its own iron pickaxe, diamonds and diamond pickaxe before step 5) | help with the team's lowest missing step |
  | Miner-Smith | 1–3 | Nether kits (sword, shield, chestplate, gold boots): Pearls-Navigator, Portal-Nether, itself |
  | Pearls-Navigator | 8–10 (plus food/wood/chest early, and expedition supplies) | help with the team's lowest missing step |

  Steps 6–7 (fortress, blaze rods) belong to the whole team as one group. From step 11 all roles share the same next step. The texts are constants in code, one line per step, and hold no locations.
- **The work is split from iron onwards.** Every player makes its own wood and stone tools, because waiting for one smith would have been slower in all logged runs. After that each works on its own steps. Only the Portal-Nether goes for diamonds, for its own diamond pickaxe, so nobody waits for a hand-over on the way to the portal (decision 3, role split). Otherwise no player waits for another: it smelts its own iron if nobody has delivered any.
- **Handing items over:** with `drop_item` when the teammate is within about 30 blocks, otherwise through the chest with `use_container`. The instructions say so, and the Pearls-Navigator's tell it to craft and place the chest early.
- **The player who asks for help waits.** Every role's instructions say: a player that asks for help or an item stays where it is, says in chat that it is waiting there, and moves only to escape danger (the bot's own hostile reflex still flees). The helper comes to it and brings items with `drop_item` and `to_player`, which walks to the recipient's live position rather than to coordinates from an old chat line. It is a prompt rule, because code can't tell reliably which chat line is a request for help; the teammate lines above show whether it is followed.
- **`in_a_hole` is refused** unless every item is on a short junk list in code (dirt, gravel, granite, diorite, andesite and similar). It makes a sealed disposal pit, and the Miner-Smith lost 4 ingots, a shield and 12 raw iron in it while meaning to store them.
- **Chat stays visible for 5 minutes** with its age, and is read before every model call (decision 14).
- **Limit:** players were often 50–250 blocks from spawn, so a trip to the chest can still be too long. The board only informs, and a player may ignore it.
- **Alternatives:**
  - The Miner-Smith makes all early tools: rejected, see above.
  - Showing a request until someone answers it: rejected, because code can't tell reliably whether a reply answers it.

## Priorities

About 11 days remain (today is 7.12, the deadline is 18.12).
- **Must ship:**
  - groups 1–3
  - a minimal admin (group 4)
  - logging, ladder and summary (5.1–5.5)
  - SIM (group 6)
  - the position sampler and the no-map-access check (8.1, 8.5)
  - resilience, context and the dry run (group 9)
  - the launcher and the experiment runs (group 7)

  These cover every course requirement and the research question.
- **Won't do unless time allows** after 16.12:
  - the web map and replay (8.2, 8.3)
  - the automated human-spectator setup (8.4)
  - the map documentation (8.6)

  The terminal live view (5.6) and plots made from `run.jsonl` are enough for the report.
- **Already cut:**
  - the Node admin bot, unless the RCON gate fails (decision 7)
  - the text-content intent mechanism (decision 5)
  - SIM's merging of identical problems (decision 8)
  - the fake MCP server, replaced by a fake toolset (decision 16)
- **Number of players:** decided at the smoke run. The team drops to 3 only if the logs show LLM calls queueing behind the shared concurrency limit. Three players plus the admin, Proposer and Selector still meet the course minimum of 3 agents.
- **Checkpoints:**

  ```
  8.12 ------ 12.12 ------ 13.12 | 14.12 | 15.12-16.12 | 17.12-18.12
  parallel    FIRST FULL   feature| smoke |  experiment |  report,
  tickets     4-PLAYER RUN freeze | +tune |  chain      |  slides
  ```

  - **12.12:** one real 10-minute run with all agents, even if rough, so integration problems surface while there is still time to fix them.
  - **13.12:** feature freeze. After this, only bug fixes and tuning.
  - **17.12, exception to the freeze:** the rule lookup (decision 17) first, then a 10-minute run, then the team board (decision 18). If time runs out, the board is dropped first.
- **Experiment series:**
  - **Runs:** 30-minute time-boxed runs, 3 SIM-off baselines first, then 6–7 consecutive SIM-on runs. They are chained with a shell loop on a VPN-connected machine. One cycle takes about 35 minutes.
  - **Baselines first,** so a cut-short block still has both conditions.
  - **Optional:** one longer showcase run with the best harness, as a demo only, outside the data.
  - **If too little happens:** if the smoke run shows almost nothing happens in 30 minutes, task 7.4 can raise `--minutes` to 45 before the series starts.
- **Reporting:** a feasibility study with descriptive results. The metrics are fixed in proposal.md before the runs. Results are one row per run, with SIM journal excerpts and no significance claims. The limitations are stated up front: one seed, k = 1, no held-out split, few runs, and a small model.

## Risks / Trade-offs

- [LiteLLM ↔ Lehmus ↔ Qwen tool-call format mismatch] → Task 1 is a connection test. Fallbacks are the responses bridge, then a custom `BaseLlm`.
- [Lehmus only reachable on VPN] → All runs happen on VPN or campus. The launcher checks connectivity before starting the world.
- [A weak model ignores the protocol (empty rationale, wrong tool, forgets to wait)] → Hard refusals with corrective error text, specialised tools only where a role needs them, short prompts. Refusal counts are logged so SIM can target them.
- [The model writes vague rationales] → Rationales are still logged and linked to their actions. The report shows a sample, and SIM can target vague intents through refusal and drift metrics.
- [About 21–25 tools per player is a lot for a small model] → Most are simple observation or movement tools. Task 7.4 trims the lists if the smoke run shows tool confusion.
- [Blaze rods: mine-ai-mcp's own docs list fortress collection and exit as not yet fully qualified] → Expect step 7 to fail more often than earlier steps, and report it as a limitation of the game layer.
- [The context window fills during long runs] → A rebuilt, windowed prompt per turn and a per-turn call cap (decision 14).
- [Lehmus rate limits or outages with 7 concurrent agents] → A shared semaphore, backoff, and a clean end with `llm_unavailable` (decision 15).
- [Bots kicked for chat spam] → A per-player chat rate limit in the role guard (decision 3).
- [SIM memorises the fixed seed's map across runs] → A location-free optimizer digest plus a validator for coordinates and direction-distance phrases (decision 8).
- [SIM widens tool access] → A fixed allowed-tool pool checked at startup and by the validator (decisions 3 and 8).
- [Not enough time before 18.12] → Must-ship and won't-do tiers, checkpoints and a feature freeze on 13.12 (Priorities).
- [Graders cannot reach Lehmus or run a server] → Offline dry run and tests (decision 16).
- [Four Mineflayer bots plus a server on one laptop] → Measure CPU and RAM in the first full run. If needed, give the server `-Xmx3G` and lower the view distance, but not below 8 chunks (decision 9).
- [Long runs and the deadline] → 30-minute time-boxed runs give about 10 runs in a 6-hour block. The ladder measures early progress anyway.
- [Few SIM rounds, noisy outcomes, no measurable effect] → This is a stated limitation, not a mitigated risk. The study is framed as feasibility with descriptive results, against 3 SIM-off baselines (Priorities).
- [RCON whispers might not reach the bots as whisper events] → The gate test (task 4.1) decides early, and the Mineflayer admin bot is the documented fallback (decision 7).
- [The MCP session expires during a long pause] → Reconnect the toolset after any pause, and on a session error (decision 15).
- [The admin over-whispers and distracts players] → Cool-down per player, plus a spec rule to restate only the role and its immediate objective.
- [A rule line or refusal is wrong and blocks a valid action] → Only two clear impossibilities are refused, unknown cases go through, and every refusal is logged (decision 17).
- [The board and rule lines lengthen every prompt] → The board is a few lines, and rule lines are capped and not repeated for 5 minutes. Input tokens are compared with earlier runs in the 10-minute run.
- [Pre-scouted knowledge leaks in through teammates' "help"] → A validator rejects any harness or prompt text containing coordinate patterns or direction-distance phrases. Spec rule: knowledge level A.
- [mine-ai-mcp updates break us] → Pin the commit, check it at every start, and record it in every run log (decision 11).
- [GitHub is unavailable at run start] → Hosts run from the local clone made by `prepare-world`, so starting a host needs no GitHub access (decision 11).
- [The sampler depends on mine-ai-mcp's internal SQLite schema] → Pinned commit, plus a column check at startup that fails fast after a commit bump.
- [Offline mode lets anyone on the network join under any name, including a bot's] → The server runs on the LAN only, with an enforced whitelist, which also means nobody can join as `Rcon` or `Server`. The sender filter (decision 13) is the second layer, but it trusts names, so the whitelist is what stops impersonation.
- [An operator's knowledge from the map leaks into prompts or harness edits] → The map only shows in-run data, and the existing coordinate validator still rejects coordinate-bearing harness edits.
- [Code-reuse rule for assignments 2+3] → Everything is written fresh in Python for this project. The old JS agent's ideas (SIM, intent trace) are reimplemented, not copied.

## Migration Plan

Not applicable, since this is a new system.

To roll back a bad harness evolution, restore `memory/harness.json` and `memory/sim.json` from git or from the snapshot in the run log.

## Open Questions

- **Tuning in task 7.4:**
  - final per-role tool lists, starting from decision 3
  - admin review cadence and cool-down
  - the drift window (M, N), set from the hand-labelled agreement check
  - the context window size K, the per-turn call cap and the LLM concurrency slots

  All of these are configuration only.
- **Number of players:** 4, or 3 if the smoke run shows the shared LLM limit is the bottleneck.
- **Whisper path:** RCON (`username: "Rcon"`, verified in task 4.1).
- **Still to verify:**
  - Lehmus rate limits (smoke run)
