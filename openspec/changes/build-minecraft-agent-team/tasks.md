# Tasks

**Order:**
- Groups 2–6, 8 and 9 can be built in parallel once group 1 is done.
- Group 8 also needs 5.1 and 5.3.
- In group 9:
  - the fakes and dry run (9.4, 9.6, 9.7) can start right after 1.2, so the guards can be unit-tested offline from the start
  - 9.1, 9.2 and 9.5 need the player loop (3.7)
- Group 7 needs all must-ship tasks.

**Priority (design.md, Priorities):** every task is must-ship except those marked **[won't do unless time allows]**. Pick those up only if there is slack after 16.12.

**Checkpoints:**
- 12.12: first full 4-player run (a real 10-minute run with all agents, even if rough)
- 13.12: feature freeze
- 14.12: smoke run and tuning
- 15.–16.12: experiment chain
- 17.–18.12: report and slides

## 1. Foundation and connection test

- [x] 1.1 Add `.gitignore` covering `.env`, `*.odt`, `*.pdf`, `*.docx`, `*.pptx`, `mine-ai-mcp-main/`, `runs/`, `worlds/`, `server/`, `node_modules/` and Python caches, and verify with `git status` that none of these show as untracked
- [x] 1.2 Turn the uv project into the package skeleton:
  - rename the package to `src/mcteam/`
  - set `[tool.uv.build-backend] module-name = "mcteam"`
  - set `requires-python >=3.12`
  - add the dependencies google-adk, litellm and pytest
  - add `.env.example` with `LEHMUS_API_KEY`, `LEHMUS_BASE_URL` and `MODEL=Qwen3.8-Flash-Next-NVFP4`

  Verify that `uv sync` and `uv run python -c "import mcteam"` succeed.
- [x] 1.3 Write `scripts/check_lehmus.py`, which makes one plain chat call and one tool-calling call to Qwen3.8 Flash on Lehmus through ADK + LiteLLM. Verify on VPN that both return valid output. If tool calls fail, try the fallbacks in design decision 1 and record which one works in design.md. Also check that, given a tool whose schema requires a `rationale` string, Qwen fills it in with a sensible sentence in at least 9 of 10 calls, and record the result in design.md (decision 5).
- [x] 1.4 Install Bun 1.4+, clone mine-ai-mcp at the pinned commit into `server/mine-ai-mcp/`, run `bun install --frozen-lockfile`, and start one host from the clone with `--listen-port` against a local 1.21.4 server. Verify that `GET /health` returns OK, and record whether the host needs Node as well as Bun.
- [x] 1.5 Extend `check_lehmus.py` so that one ADK agent with an `McpToolset` calls `view_status` on that host. Verify that the bot's position appears in the agent's answer, and record how `McpToolset` passes on `structuredContent` for a JSON-mode call.

## 2. Game runtime

- [x] 2.1 Add a `prepare-world` command that:
  - downloads the 1.21.4 server jar
  - writes `eula.txt` only if `ACCEPT_MINECRAFT_EULA=true` is set in `.env`, and otherwise stops with a link to the EULA
  - writes `server.properties`: seed 97996358, difficulty easy, online-mode false, `white-list=true`, `enforce-whitelist=true`, RCON enabled with a password from `.env`
  - writes a whitelist built from the role definitions' bot names plus the operator accounts from configuration
  - generates the world once and archives it to `worlds/seed-97996358.tar`
  - clones mine-ai-mcp at the pinned commit into `server/mine-ai-mcp/` and runs `bun install --frozen-lockfile`

  Verify that the archive exists, that the server log shows the seed, and that the clone's `HEAD` matches the pin.
- [x] 2.2 Implement world reset (restore the pristine archive into the server directory), and verify with a test that a modified world directory is replaced by the archive contents
- [x] 2.3 Implement the server process manager (start, wait for "Done", RCON command, stop), and verify that it refuses `difficulty=peaceful` and that a start/stop cycle leaves no Java process
- [x] 2.4 Implement the mine-ai-mcp host manager:
  - checks that the clone is at the pinned commit, and refuses otherwise
  - starts N hosts from the clone with `--listen-port` 25575+ and `--username`
  - gives each run a fresh `--data-root`, with persistent bot data (never `--bot-data-persistence temporary`)
  - waits on `/health`
  - shuts the stack down if any host fails

  Verify by starting 4 hosts with no GitHub access (for example with the network off for this check only) and seeing 4 bots online, and with a test that a clone at the wrong commit is refused.
- [x] 2.5 Implement `.env` loading with fail-fast on a missing key, and verify with a test that a missing `LEHMUS_API_KEY` stops startup with a message naming the variable
- [x] 2.6 Document server preparation and requirements in README.md: Java 21, Bun 1.4+, uv, VPN, plus Node 24.15+ if 1.4 found the host needs it. Use the `uv run` commands. Verify the steps by following them on a clean checkout.

## 3. Player agents

- [x] 3.1 Write the four role definitions and the base harness `memory/harness.json`. Each role definition has its instructions, its bot name (`Gunther`, `WillSmith`, `Fireboy`, `Vihreakuula`), the team list (name = role) and its tool allow-list from the table in design decision 3. Also write the allowed-tool pool constant. The instructions include the shield guidance: the Miner-Smith crafts shields for the team, and Portal-Nether and Pearls-Navigator use `allow_without_shield` when they have none.
- [x] 3.1a Give Portal-Nether `smelt_item` so it can smelt its own iron (design decision 3). Verified with the roster tests in `tests/test_roles.py`; not yet seen in a live run.

  Verify with tests that:
  - each role's tool list contains only tool names the pinned host exposes, within the pool
  - a harness adding `raw_action`, `read_recent_events` or `set_survival_policy` makes startup refuse
  - every role has the common tools, the portal entry tools and the end-game tools
  - every bot name follows the name rules (3–16 characters of `[A-Za-z0-9_]`, all different, not `Server` or `Rcon`, not a special-power name, not a Minecraft entity, block or item name)
- [x] 3.2 Build player agent creation (`LlmAgent` + `McpToolset` with `tool_filter` + LiteLLM model), and verify that a player started against a live host lists only its role's tools
- [x] 3.3 Implement the role guard `before_tool_callback`. It refuses out-of-role tools, chat starting with `/`, chat over 200 characters, and chat over the per-player rate limit. Verify with unit tests on all four refusal paths using a fake tool context.
- [x] 3.4 Implement the rationale checks in the `before_tool_callback` (design decision 5):
  - trim the rationale and join line breaks into one line
  - refuse an empty rationale
  - refuse a rationale over 200 characters, never truncating
  - allow at most one game-changing action per model response
  - log the rationale as an `intent` record with `kind` `action` or `info`, linked to its tool call

  Verify with unit tests that an empty rationale is refused, that an over-long rationale is refused, that the second game action in one response is refused, and that an intent is never sent to chat.
- [x] 3.5 Implement the async action wrapper (automatic `submission_id`, bounded `wait_timeout_ms`, MCP HTTP timeout of 180 s, helpful `RESULT_NOT_RETRIEVED` message), and verify in-game that a long `collect_block` goes pending → `wait_for_action` → settled without errors
- [x] 3.6 Implement `team_note_save` and `team_note_read` as run-scoped function tools, and verify with a test that notes are shared between two players and empty in a new run
- [x] 3.7 Implement the player loop. Each turn it:
  - calls `read_recent_events` once in JSON mode and calls `view_status`, both with a fixed orchestrator rationale
  - fills the admin's status cache
  - builds the prompt
  - runs the model, which states its intent and makes an action, and handles the result

  It stops on a stop signal. Verify that one player alone collects at least 3 logs in a short in-game test.
- [x] 3.8 Implement the sender filter as a plain function over the loop's JSON events (design decision 13):
  - drop `direction: "outgoing"` events
  - keep chat only from the four player bots
  - keep whispers only from `Rcon`, or from the admin bot's name if the fallback is in use
  - label each kept line with the sender's role
  - log removed events as `filtered`

  Apply the same chat rule in the admin's `read_team_chat`. Verify with unit tests on sample event payloads, and in-game that a human's chat line is logged as filtered and absent from the player's prompt.

## 4. Admin supervisor

- [x] 4.1 Gate test for the whisper path. With one host and RCON working (after 1.4 and 2.3), send `msg <bot> test` over RCON. Verify that the bot's `read_recent_events` in JSON mode shows `channel: "whisper"` and `username: "Rcon"`, and record the result in design.md decision 7.
  - **If it passes:** RCON is the whisper path.
  - **If it fails:** write the fallback Node.js Mineflayer bot instead. It uses the Mineflayer fork and `minecraft-data` references pinned in mine-ai-mcp's `package.json`, exposes `POST /whisper`, and joins in spectator mode set over RCON. Verify with curl that its whisper reaches a test player.
- [x] 4.2 Implement `read_team_chat` from the server log watcher's chat lines (5.3), with the sender filter's chat rule. Verify with a test on a sample `latest.log` excerpt that team chat is returned and a human's line is filtered.
- [x] 4.3 Implement the remaining admin tools:
  - `read_player_status`, which reads the orchestrator's status cache and returns the status with its age
  - `whisper`, with Python validation first: a teammate name, one line, at most 200 characters, no leading `/`, and the cool-down. It then sends exactly `msg <player> <text>` over RCON, or calls the fallback bot.

  Verify with unit tests for every refusal rule and that no other RCON command can be sent, and with a test that the admin's tools open no connection to any player host.
- [x] 4.4 Write the admin instructions (role table with bot names, intent labels `in_role`/`off_role`/`detour` as structured output from one batched call per review, restate the role only). Also write the code-side drift window, starting strict (for example M = 5 of N = 6, no teammate request, cool-down; design decision 7), and the review loop on a fixed cadence. Verify with unit tests that the threshold decides correctly on labelled intent sequences, and in a test run that a player told to farm off-role receives exactly one corrective whisper within the cool-down window.

## 5. Run logging and verification

- [x] 5.1 Implement the JSONL run logger with record types from design decision 10 and the redaction filter, and verify with a test that a record containing the API key, the RCON password or an `Authorization` header is written redacted
- [x] 5.2 Wire intents (rationales), tool calls and results, refusals, chat and whispers from groups 3 and 4 into the logger, and verify that a short run's log links every action to its intent
- [x] 5.3 Implement the server log watcher (advancements, deaths with cause, chat), and verify with a test against a sample `latest.log` excerpt
- [x] 5.4 Implement ladder tracking per the evidence table in design decision 9:
  - advancements
  - a stats poller with `save-all` and `world/stats/<uuid>.json`
  - the RCON end-crystal count in the End, with the step-12 guards
  - inventory snapshots as backup
  - never agent claims

  Verify with tests that:
  - every one of the 13 steps has a mapped source
  - "Acquire Hardware" alone does not mark iron tools
  - a crafted-eyes stat marks step 9 with no inventory evidence
  - a chat claim without evidence does not mark a step
  - "Free the End" marks the game as beaten
  - a zero crystal count with no bot near (0, 0) does not mark step 12
  - a zero count after an earlier count of 3, with a bot within 64 blocks of (0, 0), does
- [x] 5.5 Implement the run summary: all fields from the run-logging spec, including `end_reason` as one of `time_box`, `dragon_killed`, `interrupted` or `llm_unavailable`, LLM usage per agent, and disconnects and restarts. Verify that Ctrl-C during a run still produces a summary marked `interrupted`.
- [x] 5.6 Implement the live view: a colourised terminal tail of `run.jsonl`, with per-agent labels showing bot name and role. Verify that new events appear within a few seconds during a run.
- [x] 5.7 Document the log schema in `docs/run-log.md`, and verify that every record type the logger emits is listed

## 6. SIM memory

- [x] 6.1 Implement the SIM store (`memory/sim.json` per design decision 8, without alias merging, plus a generated `memory/sim.md`), and verify with tests that an attempt citing a known problem is appended under it and that attempts survive save and load
- [x] 6.2 Implement the edit validator (JSON shape, predictions restricted to summary metric keys, changes only to role instructions and tool lists within the allowed pool, no coordinate patterns or direction-distance phrases; a lone `Y=` level allowed), and verify with tests that an uncheckable prediction, a coordinate-bearing edit, a "300 blocks northeast of spawn" edit and an edit adding `raw_action` are all rejected, and that "mine diamonds near Y=-58" passes
- [x] 6.3 Implement mechanical grading of the last accepted attempt against the run summary (fill `fixed` and `missed`; skip runs with end reason `llm_unavailable`). Verify with a test on a hand-written summary, and with a test that an `llm_unavailable` summary leaves the attempt ungraded.
- [x] 6.3a Implement the location-free optimizer digest (design decision 8, step 3), and verify with a test on a recorded log containing positions, notes with coordinates and location chat that none of them appear in the digest
- [x] 6.4 Write the Proposer agent (full SIM, digest and harness in; one JSON edit out; paper D.2 guidance in its instructions), and verify on a recorded summary that it cites an existing problem when the same failure recurs
- [x] 6.5 Write the Selector agent (accept or reject with a reason), apply accepted edits to `memory/harness.json`, and verify that players in the next run get the edit while their prompt contains no SIM history
- [x] 6.6 Add the `--sim off` baseline mode and the per-run SIM and harness snapshot in `run_start`, and verify that a baseline run skips the Proposer and Selector and is marked baseline in the summary

## 7. Integration and first runs

- [x] 7.1 Implement the single launcher `uv run python -m mcteam run [--minutes N] [--sim on|off] [--dry-run]`, with `--minutes` defaulting to 30. Follow the sequence, end conditions and teardown from design decisions 11 and 15. Verify that a full start → Ctrl-C leaves no orphan Java, Bun or Node processes, and that a 2-minute time-box ends the run with end reason `time_box`.
- [x] 7.1a Retry a host that fails to start, up to 3 attempts with backoff. Verified with fake-process tests in `tests/test_runtime.py`; not yet seen in a live run.
- [x] 7.1b Fix the bot interaction problems found in the two 30-minute runs (issue #75, design decisions 3, 7, 14 and 15):
  - game knowledge and teamwork tips in the base instructions, and `smelt_item` common to all roles
  - the status refreshed before every model call, the whole inventory shown, and a capped turn's last result kept readable
  - a fixed whisper text, and preparation for a player's own role labelled `in_role`
  - client retries off, and status 408 retried by our limiter

  Verified with unit tests for each fix, and run live in the 10-minute run of 2026-12-17 (09:43 UTC), which sent one whisper with the fixed text.
- [x] 7.1c Add the rule lookup (issue #75, design decision 17, uses 1 and 2):
  - read recipes, entity loot tables and the tags they need from the local server jar, and nothing else from it
  - add rule lines to results when an intent or item argument names a known item, with the limits from decision 17
  - replace the two unclear crafting errors with the recipe and what is missing
  - log `rules_shown`, and document it in `docs/run-log.md`
  - change the Pearls-Navigator instructions to hunt an enderman whenever one is near

  Verify with unit tests on a small fixture jar for the furnace, shield, shears and any-wood cases, the 5-minute limit, the unchanged raw result in the log, and a missing jar in the dry run.
- [x] 7.1d Refuse impossible collection (design decision 17, use 3). Verify with unit tests that string from sheep and obsidian with an iron pickaxe are refused with the right advice, and that white wool from sheep, a bow from a skeleton and a call with an unknown inventory go through. Then run 10 minutes with SIM off, check that no refusal blocked a valid action, and compare input tokens with the 10-minute run of 2026-12-17.
  - Result (10-minute run `20261217-191616`): one rule refusal, `diamond_ore` with only a stone pickaxe, which was correct. Player calls averaged 22,264 input tokens, against 23,230 in run `20261217-094350`.
- [ ] 7.1e Add the team board (design decision 18):
  - base, chest, reached steps and the next step in the prompt header
  - one line per teammate: live position, distance and `moving` or `waiting` from the status cache, marked stale after 60 s
  - the split from iron onwards in the instructions
  - events read before every model call, and chat kept for 5 minutes with its age
  - the next step in the whisper text

  Verify with unit tests for each role's next step before and after its own steps, for a moving, a waiting and a stale teammate, for a chest placement, for a message arriving mid-turn and expiring, and that a whisper never holds coordinates.
- [ ] 7.1f Add the shared chest and safe handover (design decision 18): the handover instructions, and the `in_a_hole` refusal. Verify with unit tests that ingots are refused and dirt is allowed. Then run 10 minutes with SIM off, and record whether the chest was placed and whether any item changed hands.
- [x] 7.1g Mine stone for cobblestone and state an empty inventory (issue #75, design decisions 14 and 17, use 4):
  - swap `cobblestone` for `stone` in `collect_block` in the Overworld, tell the player, and log `requested_block`
  - show `inv=[empty]` when the player is known to carry nothing

  Verify with unit tests for the swap, for the Nether, an unknown dimension and exact coordinates, and for an empty and an unknown inventory. Then run 10 minutes with SIM off, check that the status line and any swap work live, and record whether a swap happened.
  - Result: one swap in the 10-minute run `20261217-191616` and three in the 30-minute run `20261217-194115`. The status line is not logged, so it is only confirmed indirectly: in the 10-minute run a player's first intent said its inventory was empty before any status call.
- [x] 7.1h Fix the first five problems from the review of PR #76 (issue #75, design decision 17):
  - a mistyped `items` or `count` argument no longer crashes the code after a tool call, so the `tool_result` is always logged
  - a failed craft of an iron or gold ingot says to smelt the raw ore, not to collect nuggets
  - intents that name diamonds or raw ores get their pickaxe rule
  - each player's prompt holds one team roster, also after SIM moves a tool
  - mob and drop names with spaces or hyphens are checked like the game host reads them

  Verify with a unit test for each fix, and check the ingot and ore rules against the real server jar when it is present.
- [x] 7.1i Fix the remaining problems from the review of PR #76 (issue #75, design decisions 7 and 17):
  - the admin ignores labels for names that are not player bots
  - the admin instructions separate gathering food for the team from getting food for oneself
  - an inventory in an unknown format counts as unknown, not as empty
  - nugget and wool rules name the right ingredient, a craft of several items counts each carried item once, and names with `minecraft:` do not repeat a recipe
  - `scripts/check_admin.py` redacts secrets and logs dropped label batches

  Verify with a unit test for each code fix, with nuggets, wool and a two-item craft checked on the real server jar when it is present, and with tests that rule lines survive a shortened result, that a craft failing through `wait_for_action` is explained, and that a dry run with a small jar refuses a block using the bot's own inventory.
- [x] 7.1j Refuse stone-type blocks without a pickaxe (issue #75, design decision 17, use 3). Verify with unit tests that stone with a known empty inventory is refused with the advice to craft a wooden pickaxe, that a wooden or golden pickaxe, an unknown inventory and a rail go through, and that the block list is right on the real server jar when it is present.
  - Seen live in the 30-minute run `20261217-194115`: five refusals told three players to craft a wooden pickaxe. All three did, but one only after its third refusal.
- [ ] 7.1k Rewrite the role texts for the revised role split (design decision 3, role split; decision 18 table): `BASE_INSTRUCTIONS` and `GOAL` in `src/mcteam/roles.py`. Gathering moves from Portal-Nether to Pearls-Navigator without wool; the Miner-Smith alone mines diamonds and hands the pickaxe over before armor, shields and gold boots; the Portal-Nether prepares flint and steel, water bucket, cobblestone and lava while it waits; the shared goal sends the whole team into the Nether as one group for the fortress and blaze rods, with `allow_without_shield`, and has each player make a bed from 3 wool at the stronghold. Verify with a unit test for the "Ladder duties have one owner each" scenario, then run 30 minutes with SIM off and compare the ladder with the 30-minute run `20261217-194115` (step 5 at 27:43).
  - Stopped at 13 minutes in run `20261218-121016`: two players walked hundreds of blocks asking `collect_block` for `raw_iron`, which is no block (tasks 7.1l and 7.1m come first).
  - 30-minute run `20261218-130727` after 7.1l and 7.1m: steps 1–4 and 8, no step 5. The Portal-Nether waited about 13 minutes for the diamond pickaxe and then mined existing obsidian 136 blocks away with an empty bucket; the Miner-Smith hunted food first and went back up for logs as fuel; everyone ate raw mutton one bite at a time. Tasks 7.1n–7.1p follow from it.
- [x] 7.1l Swap item names for the block that drops them in `collect_block` (design decision 17, use 4; player-agents requirement "Item names mine the block that drops them"), next to the cobblestone swap. Verify with a unit test for each name in the table, that the result note and `requested_block` are written, and that block names and calls at exact coordinates go through unchanged.
- [x] 7.1m Fix the admin (design decision 7; admin-supervisor requirements "Role drift is corrected" and "Admin runs in every live run"): start it with the default cadence in a live run, add the shared goal to its instructions, and send no drift correction once the ladder tracker has verified step 5. Verify with unit tests that a run without a cadence option starts the admin loop, that the instructions hold the shared goal, and that a player meeting the drift threshold after step 5 gets no whisper while its labels are still logged.
- [x] 7.1n Move the diamond route to the Portal-Nether and split the food work (design decision 3, role split and general game knowledge; decision 18 table; player-agents requirements "Ladder duties per role" and "Food and fuel duties"): in `src/mcteam/roles.py`, the Portal-Nether makes its own iron pickaxe, fills its bucket with water, mines 3 diamonds and crafts the diamond pickaxe; the Miner-Smith no longer mines diamonds; the Portal-Nether and the Miner-Smith get at least 3 food items on the surface; the Pearls-Navigator gets food first, cooks it and hands it out at the portal meetup and on request; "get food early" leaves `TIPS`, and a coal tip joins it. Update the admin instructions in `src/mcteam/admin.py` so diamonds are in-role for the Portal-Nether. Verify with the updated unit test for the "Ladder duties have one owner each" scenario, a unit test for each "Food and fuel duties" scenario, and a test that the admin text names the Portal-Nether for diamonds.
- [x] 7.1o Add the obsidian check and the water line (design decision 17, use 5; player-agents requirements "Obsidian needs a water bucket unless it is near" and "Water is pointed out to an empty bucket"): the `no_water_bucket` refusal with a code `view_blocks` search within 32 blocks, and the prompt-header water line within 16 blocks. Verify with unit tests for each scenario of both requirements, including an unknown inventory and exact coordinates, and that the water search runs only while an empty bucket is carried in the Overworld.
- [ ] 7.1p Add eating to a full bar, the cooked-food swap and the two failure hints (design decision 17, use 5; player-agents requirements "Eating continues to a full bar", "Cooked food is eaten first" and "Hints after failed eating and smelting"). The out-of-food hint has three branches: hunt a food mob in the last status, named from `GameRules.drops`; the Pearls-Navigator goes up to hunt; otherwise ask Vihreakuula. Verify with unit tests for each scenario, including an unknown status or game data, that code bites carry `by_code: true` and a fixed rationale and stop at 10, and that a pending `eat_food` result starts no code bite.
  - The 30-minute run `20261218-141807` had the first version of the hints, with only "ask Vihreakuula": steps 1–6. The run was stopped for low memory after its 30 minutes, without a summary record. The hint sent the Portal-Nether asking for food with animals in view, so the hint branches above and task 7.1q follow from it.
  - Then run 30 minutes with SIM off and compare with run `20261218-130727`: the time from flint and steel to step 5, the obsidian search distance, the number of `eat_food` model calls, and any smelt that ran out of fuel.
- [ ] 7.1q Keep a food reserve and set the meeting rule (design decision 17, use 5; decisions 3 and 18; player-agents requirements "Food hand-overs keep a reserve", "Food and fuel duties" and "The player who asks for help waits"): lower food counts in `drop_item` so the giver keeps 3 food items, or refuse with `food_reserve`; log `requested_items` on a lowered call; in `src/mcteam/roles.py`, `SURFACE_FOOD` tells the Portal-Nether and the Miner-Smith to feed themselves when an animal is near, and every role gets the meeting rule. Verify with unit tests for each scenario of the three requirements, including an unknown inventory and non-food items in the same call. Then run 30 minutes with SIM off and compare with run `20261218-141807`: time spent asking for food, food `drop_item` calls that were lowered or refused, and whether any player starved.
  - Code and unit tests done for 7.1p's hint branches and for 7.1q (`out_of_food_hint`, `keep_food_reserve` and the `drop_item` callback in `src/mcteam/player.py`, the texts in `src/mcteam/roles.py`); full suite, ruff, ty and a 1-minute dry run pass. Both tasks wait for one 30-minute live run.
- [ ] 7.1r Add the Nether kits, the lowered crafts and the portal check (design decision 3, role split; decision 17, use 5; decision 18 table; player-agents requirements "Ladder duties per role", "Nether kits", "Crafts are lowered to what the player can make" and "No Nether without a kit before minute 22"): in `src/mcteam/roles.py`, the Miner-Smith mines about 30 iron and 12 gold ore and makes the kits in the order Pearls-Navigator, Portal-Nether, itself, one kit per craft call and one trip per kit; every role waits for its kit before minute 22, the Portal-Nether at the portal; the Pearls-Navigator hunts endermen for pearls before the Nether. In `src/mcteam/player.py`, lower `craft_item` counts to the carried ingots and diamonds with `requested_items`, make the craft error name the ingot shortfall (first find why it added nothing in run `20261218-141807`), and refuse `enter_nether_portal` with `nether_kit`. Update the admin instructions in `src/mcteam/admin.py` if they still name full armor. Verify with unit tests for each scenario of the four requirements, including worn kit items, an unknown inventory and the minute-22 cap. Then run 30 minutes with SIM off and compare with run `20261218-141807`: kits handed over and to whom, the time the first player entered the Nether, whether anyone entered without a kit, raw iron mined, and ender pearls held.
  - Code and unit tests done (`GameRules.affordable` and the carried count in `craft_error` in `src/mcteam/game_rules.py`; `_lower_craft`, `_nether_kit`, `missing_kit` and `craft_explained` in `src/mcteam/player.py`; the run clock from `src/mcteam/launcher.py`; the texts in `src/mcteam/roles.py`; `tests/test_nether_kit.py`). Worn items are counted: mine-ai-mcp lists them as inventory stacks (`torso`, `feet`, `off-hand`) and `carried_items` keeps every slot. Full suite, ruff, ty and a 1-minute dry run pass. Waits for one 30-minute live run.
- [ ] 7.2 Run a short smoke run (10 min, SIM off) with all 7 agents, and verify that it completes without crashes and that the summary reports at least ladder step 1 or a logged reason why not. Decide the number of players from its logs: drop to 3 only if LLM calls queue behind the shared concurrency limit, and record the decision in design.md.
- [ ] 7.3 Measure CPU and RAM during the smoke run, and tune server memory and view distance if needed, keeping the view distance at 8 chunks or more (step-12 guard). Verify that a second smoke run shows no timeouts caused by load.
- [ ] 7.4 Tune from the smoke-run logs, and record the final values in design.md, replacing the open questions:
  - the per-role tool lists
  - the admin cadence and cool-down
  - the drift window
  - the context window size and the per-turn call cap
  - the LLM concurrency slots
  - `--minutes`, raised to 45 if almost nothing happens in 30

  Hand-label about 50 logged intents and compare them with the admin's labels. Record the agreement rate, and use it to set M and N.
- [ ] 7.5 Run the experiment series:
  - 3 SIM-off baselines first, then 6–7 consecutive SIM-on runs
  - 30-minute time-box
  - chained unattended on a VPN-connected machine
  - optionally, one longer showcase run with the best harness, outside the data

  Verify that every run has a summary and that `memory/sim.md` shows the attempts with fixed and missed outcomes.
- [ ] 7.6 Produce report inputs from the run summaries:
  - a ladder-per-run table, one row per run, with no significance claims
  - deaths by cause
  - the admin label agreement rate
  - a SIM journal excerpt
  - the stated limitations (one seed, k = 1, no held-out split, few runs, small model)
  - the agents table content for the `.pptx`

  Verify that the numbers match the run logs.

## 8. World view

- [x] 8.1 Implement the position sampler:
  - finds each host's `bot-data.sqlite` under `--data-root` with a glob
  - opens it read-only with about a 200 ms busy timeout
  - writes `position` records every 2 s and `explored` records for new `frontier_chunks` rows
  - logs skipped samples
  - checks the expected columns at startup

  Verify with a test against a fixture database, and in-game that a player's `read_recent_events` still returns all unread events after a minute of sampling, that fewer than about 5% of samples are skipped, and record the journal mode found.
- [ ] 8.2 **[won't do unless time allows]** Implement the map server and page: an SSE stream of `run.jsonl`, one canvas per dimension, markers, trails, explored shading, death and ladder markers, and an intent/chat/whisper feed. It binds to 127.0.0.1 unless LAN is configured. Verify during a run that a bot's movement appears within a few seconds, and that a dimension change moves its marker to the other map.
- [ ] 8.3 **[won't do unless time allows]** Add replay of a finished run with a time slider, and verify on a recorded run that the trails, deaths and ladder steps match the log and that the slider shows positions at the chosen time
- [x] 8.4 **[won't do unless time allows]** Put whitelisted operator accounts into spectator mode over RCON when they join (never as ops), and exclude non-bot names from ladder, death and chat metrics. Verify in-game that an operator lands in spectator mode and can follow a bot by clicking it, that a non-whitelisted name is refused, and that the operator's advancement does not mark a ladder step.
- [ ] 8.5 Check that no agent tool list, prompt or harness contains map data or a map URL (including at launcher startup before running agents, decision 11), and verify with a test over the real built player, admin, Proposer and Selector agent definitions and `memory/harness.json`
- [ ] 8.6 **[won't do unless time allows]** Document in README.md how to open the map and join as a spectator: follow a bot by clicking it or with the teleport menu, no `/spectate`. Verify by following the steps during a smoke run.

## 9. Context, resilience and offline check

- [x] 9.1 Implement the bounded player prompt. A `before_model_callback` rebuilds the request from:
  - instructions and the team list
  - the status line
  - team notes
  - new filtered chat with the sender's role on each line
  - the last K turns, with old tool results shortened

  Also add the per-turn `max_llm_calls` cap. Verify with a test that a 300-turn fake session stays within the budget and keeps the role instructions and latest status.
- [x] 9.2 Add death notices, from the bot's event feed or the log watcher, to the dying player's next status line. Verify with a test that the next turn after a sample death mentions the death and cause.
- [x] 9.3 Implement the shared LLM concurrency semaphore and retry with exponential backoff for timeouts, 429 and 5xx, and the `llm_unavailable` end condition, and verify with a fake model that fails N times then succeeds, and with one that never succeeds
- [x] 9.4 Turn malformed tool-call arguments and unknown tool names into error results instead of exceptions, and verify with unit tests using `FakeLlm`
- [x] 9.5 Implement the host and bot supervisor:
  - polls `/health` and detects kicks and leaves
  - pauses the player
  - reconnects, or restarts the host with the same `--data-root`
  - reconnects the player's MCP toolset after any pause or on a "missing or invalid session" error
  - resumes the player
  - writes `recovery` records

  Verify in-game that kicking one bot over RCON pauses only that player and that it resumes after reconnecting, and with a test that a session error triggers a toolset reconnect.
- [x] 9.6 Implement the fake toolset (Python function tools with the real tool names and canned results; design decision 16), `FakeLlm` and the `--dry-run` mode. Verify on a clean checkout without VPN or a Minecraft server that `uv run pytest` (plus `uv run ruff check` and `uv run ty check`) passes and that `uv run python -m mcteam run --dry-run --minutes 1` writes a run log and summary.
- [x] 9.7 Put the offline test and dry-run commands at the top of README.md, and verify by following them on a clean checkout

## Workflow follow-up

- Fill in the course report template and the agents table from 7.6, outside this change.
- Make the repository public only after checking that no key, `.odt` or `.pdf` is in the git history.
- Archive this change with `/openspec-archive-change` once the implementation is done and reviewed.
