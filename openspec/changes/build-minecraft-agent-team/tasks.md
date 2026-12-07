# Tasks

Groups 2-6 and 8 can be built in parallel once group 1 is done (group 8 also needs 5.1 and 5.3). Group 7 needs all of them.

## 1. Foundation and connection test

- [x] 1.1 Add `.gitignore` covering `.env`, `*.odt`, `*.pdf`, `*.docx`, `*.pptx`, `mine-ai-mcp-main/`, `runs/`, `worlds/`, `server/`, `node_modules/` and Python caches, and verify with `git status` that none of these show as untracked
- [ ] 1.2 Create the Python package skeleton (`mcteam/`, `pyproject.toml` with google-adk, litellm, pytest) and `.env.example` (`LEHMUS_API_KEY`, `LEHMUS_BASE_URL`, `MODEL=Qwen3.8-Flash-Next-NVFP4`), and verify `pip install -e .` and `python -c "import mcteam"` succeed
- [ ] 1.3 Write `scripts/check_lehmus.py`, which makes one plain chat call and one tool-calling call to Qwen3.8 Flash on Lehmus through ADK + LiteLLM, and verify on VPN that both return valid output. If tool calls fail, try the fallbacks in design decision 1 and record which one works in design.md
- [ ] 1.4 Install Bun 1.4+, start one mine-ai-mcp host pinned to a commit against a local 1.21.4 server, and verify `GET /health` returns OK
- [ ] 1.5 Extend `check_lehmus.py` so that one ADK agent with an `McpToolset` calls `view_status` on that host, and verify the bot's position appears in the agent's answer

## 2. Game runtime

- [ ] 2.1 Add a `prepare-world` command that downloads the 1.21.4 server jar, writes `server.properties` (seed 97996358, difficulty easy, online-mode false, `white-list=true`, `enforce-whitelist=true`, RCON enabled with a password from `.env`) and a whitelist of the bot names plus the operator accounts from configuration, generates the world once and archives it to `worlds/seed-97996358.tar`, and verify that the archive exists and the server log shows the seed
- [ ] 2.2 Implement world reset (restore the pristine archive into the server directory), and verify with a test that a modified world directory is replaced by the archive contents
- [ ] 2.3 Implement the server process manager (start, wait for "Done", RCON command, stop), and verify that it refuses `difficulty=peaceful` and that a start/stop cycle leaves no Java process
- [ ] 2.4 Implement the mine-ai-mcp host manager (N hosts on ports 25575+, a fresh `--data-root` per run, pinned commit, `/health` wait, stack shutdown if any host fails), and verify by starting 4 hosts and seeing 4 bots online
- [ ] 2.5 Implement `.env` loading with fail-fast on a missing key, and verify with a test that a missing `LEHMUS_API_KEY` stops startup with a message naming the variable
- [ ] 2.6 Document server preparation and requirements (Java 21, Bun, VPN) in README.md, and verify the steps by following them on a clean checkout

## 3. Player agents

- [ ] 3.1 Write the four role definitions (instructions plus tool allow-lists, following design decision 3) and the base harness file `memory/harness.json`, and verify with a test that each role's tool list contains only existing mine-ai-mcp tool names and no `debug_*` or `raw_action`
- [ ] 3.2 Build player agent creation (`LlmAgent` + `McpToolset` with `tool_filter` + LiteLLM model), and verify that a player started against a live host lists only its role's tools
- [ ] 3.3 Implement the role guard `before_tool_callback` (refuses out-of-role tools and chat starting with `/`), and verify with unit tests on both refusal paths using a fake tool context
- [ ] 3.4 Implement intent capture (`after_model_callback`) and intent enforcement (`before_tool_callback`, information tools exempt), and verify with unit tests that a game action without intent is refused and that an intent is never sent to chat
- [ ] 3.5 Implement the async action wrapper (automatic `submission_id`, bounded `wait_timeout_ms`, MCP HTTP timeout of 180 s, helpful `RESULT_NOT_RETRIEVED` message), and verify in-game that a long `collect_block` goes pending → `wait_for_action` → settled without errors
- [ ] 3.6 Implement `team_note_save` and `team_note_read` as run-scoped function tools, and verify with a test that notes are shared between two players and empty in a new run
- [ ] 3.7 Implement the player loop (observe → intent → action → result, stop on a stop signal), and verify that one player alone collects at least 3 logs in a short in-game test
- [ ] 3.8 Implement the sender filter (`after_tool_callback` on `read_recent_events`, JSON mode; keep chat only from the four player bots and whispers only from the admin bot; log removed events as `filtered`) and apply the same chat rule in the admin's `read_team_chat`. Verify with unit tests on sample event payloads, and in-game that a human's chat line is logged as filtered and absent from the player's tool result

## 4. Admin supervisor

- [ ] 4.1 Write the Node.js admin bot (`admin-bot/`, Mineflayer at mine-ai-mcp's pinned version, `POST /whisper`, `GET /chat?since=`), and verify with curl that a whisper reaches a test player and that chat is returned
- [ ] 4.2 Have the runtime set the admin bot to spectator mode over RCON after it joins, and verify in-game that the admin cannot be damaged or pick up items
- [ ] 4.3 Implement the admin tools: `read_team_chat`, `read_player_status` (`view_status` only), and `whisper` with Python validation (team name, one line, ≤256 chars, no `/`, cool-down). Verify with unit tests for every refusal rule, and verify in-game that a player's `read_recent_events` still returns messages after the admin has read its status
- [ ] 4.4 Write the admin instructions (role table, what counts as drift and what is a justified detour, restate the role only) and the review loop on a fixed cadence, and verify in a test run that a player told to farm off-role receives exactly one corrective whisper within the cool-down window

## 5. Run logging and verification

- [ ] 5.1 Implement the JSONL run logger with record types from design decision 10 and the key-redaction filter, and verify with a test that a record containing the API key or an `Authorization` header is written redacted
- [ ] 5.2 Wire intents, tool calls and results, refusals, chat and whispers from groups 3 and 4 into the logger, and verify that a short run's log links every action to its intent
- [ ] 5.3 Implement the server log watcher (advancements, deaths with cause, chat), and verify with a test against a sample `latest.log` excerpt
- [ ] 5.4 Implement ladder tracking (advancement mapping plus periodic inventory snapshots, never agent claims), and verify with tests that a chat claim without evidence does not mark a step and that "Free the End" marks the game as beaten
- [ ] 5.5 Implement the run summary (all fields from the run-logging spec, including interrupted runs), and verify that Ctrl-C during a run still produces a summary marked interrupted
- [ ] 5.6 Implement the live view (colourised terminal tail of `run.jsonl`, per-agent labels), and verify that new events appear within a few seconds during a run
- [ ] 5.7 Document the log schema in `docs/run-log.md`, and verify that every record type the logger emits is listed

## 6. SIM memory

- [ ] 6.1 Implement the SIM store (`memory/sim.json` per design decision 8, merging identical root causes into aliases, generated `memory/sim.md`), and verify with tests for merging, alias recording, and attempts surviving save and load
- [ ] 6.2 Implement the edit validator (JSON shape, predictions restricted to summary metric keys, no coordinate patterns in any text), and verify with tests that an uncheckable prediction and a coordinate-bearing edit are both rejected
- [ ] 6.3 Implement mechanical grading of the last accepted attempt against the run summary (fill `fixed` and `missed`), and verify with a test on a hand-written summary
- [ ] 6.4 Write the Proposer agent (full SIM, summary and harness in; one JSON edit out; paper D.2 guidance in its instructions), and verify on a recorded summary that it cites an existing problem when the same failure recurs
- [ ] 6.5 Write the Selector agent (accept or reject with a reason), apply accepted edits to `memory/harness.json`, and verify that players in the next run get the edit while their prompt contains no SIM history
- [ ] 6.6 Add the `--sim off` baseline mode and the per-run SIM and harness snapshot in `run_start`, and verify that a baseline run skips the Proposer and Selector and is marked baseline in the summary

## 7. Integration and first runs

- [ ] 7.1 Implement the single launcher `python -m mcteam run [--minutes N] [--sim on|off]` (sequence and teardown from design decision 11), and verify that a full start → Ctrl-C leaves no orphan Java, Bun or Node processes
- [ ] 7.2 Run a short smoke run (10 min, SIM off) with all 7 agents, and verify that it completes without crashes and that the summary reports at least ladder step 1 or a logged reason why not
- [ ] 7.3 Measure CPU and RAM during the smoke run, and tune server memory and view distance if needed. Verify that a second smoke run shows no timeouts caused by load
- [ ] 7.4 Tune the per-role tool lists and the admin cadence and cool-down from the smoke-run logs, and record the final values in design.md, replacing the open questions
- [ ] 7.5 Run the experiment series (SIM-off baselines plus consecutive SIM-on runs, time-boxed), and verify that every run has a summary and that `memory/sim.md` shows the attempts with fixed and missed outcomes
- [ ] 7.6 Produce report inputs from the run summaries (ladder-per-run table, deaths by cause, SIM journal excerpt, agents table content for the `.pptx`), and verify that the numbers match the run logs

## 8. World view

- [ ] 8.1 Implement the position sampler (read-only SQLite on each host's `--data-root`, `position` records every 2 s, `explored` records for new `frontier_chunks` rows, startup column check). Verify with a test against a fixture database, and in-game that a player's `read_recent_events` still returns all unread events after a minute of sampling
- [ ] 8.2 Implement the map server and page (SSE stream of `run.jsonl`, one canvas per dimension, markers, trails, explored shading, death and ladder markers, intent/chat/whisper feed, binds to 127.0.0.1 unless LAN is configured). Verify during a run that a bot's movement appears within a few seconds and that a dimension change moves its marker to the other map
- [ ] 8.3 Add replay of a finished run with a time slider, and verify on a recorded run that the trails, deaths and ladder steps match the log and that the slider shows positions at the chosen time
- [ ] 8.4 Put whitelisted operator accounts into spectator mode over RCON when they join, and exclude non-bot names from ladder, death and chat metrics. Verify in-game that an operator lands in spectator mode, that a non-whitelisted name is refused, and that the operator's advancement does not mark a ladder step
- [ ] 8.5 Check that no agent tool list, prompt or harness contains map data or a map URL, and verify with a test over the built agent definitions
- [ ] 8.6 Document how to open the map and join as a spectator in README.md, and verify by following the steps during a smoke run

## Workflow follow-up

- Fill in the course report template and the agents table from 7.6, outside this change.
- Make the repository public only after checking that no key, `.odt` or `.pdf` is in the git history.
- Archive this change with `/openspec-archive-change` once the implementation is done and reviewed.
