# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

An experiment in whether LLM agents can play Minecraft. `agent.js` connects one Mineflayer bot to a local Paper 1.20.4 server in `server/` (git-ignored; `online-mode=false`, `enforce-secure-profile=false`). An LLM on Lehmus AI, the University of Oulu's OpenAI-compatible gateway, picks each action. The goal comes from the selected **role** (`ROLE` in `.env`):
- `wood` (default): collect `GOAL_LOGS` logs. This is the original experiment. Keep its prompt and tools unchanged so results stay comparable across runs.
- `house`: gather wood, get wool from sheep, craft a bed, and build a 4x4 house with the bed inside.

User-facing setup is in README.md.

## Commands

- `npm install`: install dependencies. Needs Node 22+, which mineflayer requires.
- `npm start`: run the agent. Needs `.env` (copy it from `.env.example`) and a server running on `MC_HOST:MC_PORT`.
- `cd server; java -Xmx2G -jar server.jar nogui`: start the server.
- `node --check agent.js skills.js roles.js`: syntax check. There are no tests or linter. To test skills in-game without the LLM, write a throwaway script that creates its own bot and calls `createSkills` directly. Give it a different username so it doesn't collide with `MC_USERNAME`.

## Files

- `agent.js`: config, bot setup, the browser viewer, low-level actions (`collect_block`, `move_to`, `look_around`), the LLM loop and logging.
- `roles.js`: `getRole(name, cfg)` returns the role's goal, system prompt, allowed tool names and `defaultMaxSteps`. `MAX_STEPS` in `.env` overrides that default; leave it empty to use the role's value.
- `memory.js`: memory across runs, per role, structured like Self-Improvement Memory (SIM, arXiv 2611.18856). Lessons are grouped by recurring **problem** (root cause). Each problem has fix **attempts** with `lesson`, `rationale`, `predicted`, provenance (`model`, `role`, `run`, `date`) and `checks`, which are the observed outcome of every later run that used the fix, with a verdict of `helped`, `no_effect`, `hurt` or `not_applicable`.
  - The active fix is the newest attempt whose latest verdict isn't `hurt`.
  - `loadMemory` migrates the old v1 `{lessons}` file.
  - `formatForPrompt` is appended to the system prompt. It shows up to 8 open problems, each with its active fix, that fix's track record, and the failed fixes not to repeat.
  - `reflect` is one extra LLM call after the run. It grades the active fixes, adds or revises fixes (problems with the same root-cause text are merged), resolves problems and names the biggest mistake.
  - `saveMemory` writes `memory/<role>.json` for the agent and `memory/<role>.md` as a readable journal. `MEMORY=off` disables it. Memory changes the prompt, so model comparisons should use `MEMORY=off` or the same memory state for every model.
- `skills.js`: `createSkills(bot, getMcData, { withAbort })` returns the higher-level skills used by the house role: `craftItem`, `hunt`, `explore`, `buildHouse`, `houseStatus`, `houseComplete` and `observationExtras`.

## Architecture

- **LLM decides, Mineflayer executes.** The agent runs a manual tool-use loop on the OpenAI SDK's `client.chat.completions.create`, with `baseURL` pointing at Lehmus. `MODEL` is a Lehmus Public Model ID; the default is GPT OSS 120B, `azsydsttjnlbfjbgqnwd`. The loop sends `tool_choice: 'auto'` and doesn't send `parallel_tool_calls`, because the gateway only supports a subset of OpenAI parameters. If the model returns several tool calls, only the first is executed and the others get an error reply. `LEHMUS_BASE_URL` must end at `/v1`, because the SDK appends the endpoint path itself.
- **Tools** are defined once in `TOOL_DEFS` and filtered by `ROLE.tools` into the OpenAI function format in `TOOLS`. `executeAction` also rejects tools the role doesn't allow. Each tool schema has a required `reasoning` field, which is echoed to in-game chat.
- **History**: the conversation is kept across steps. Each tool result contains the action result or error plus a fresh observation, so the model can recover from failures. The assistant message is appended with only `content` and `tool_calls`; reasoning fields are dropped. For the house role, the observation also includes `observationExtras()`: planks, wool, beds, the nearest crafting table, the nearest sheep and the house status.
- **Timeouts and cancellation**: `collect_block`, `move_to` and `craft_item` use `withTimeout`, which on timeout stops the pathfinder and cancels the collectblock task. `withTimeout` does not stop the underlying promise, so long skills (`hunt`, `explore`, `build_house`) run through `runAbortable`. It passes an `isAborted()` callback that the skill checks in its loops. `build_house` has its own `BUILD_TIMEOUT_MS`, default 10 min.
- **Swimming reflex**: a `physicsTick` handler holds jump whenever the bot is in water and the pathfinder isn't actually moving it, and always when oxygen is below 15. Without it, the bot drowned twice in the first house run while idle or stuck. `liquidCost = 5` makes paths prefer land. The observation includes `in_water` and `oxygen` (20 = full).
- **Events**: a `messagestr` listener detects death messages for `MC_USERNAME`. Pending events are added to the next tool result as `EVENTS: ...`, so the model learns about them during the run. They are also kept in `stepRecords`, which feed the reflection.
- **Success** is decided by `goalReached()`: the log count for `wood`, `skills.houseComplete()` for `house`.
- **Viewer**: on spawn, `prismarine-viewer` serves a 3D browser view at `http://localhost:VIEWER_PORT` (default 3007; `0` disables it).
  - It's first person by default; `VIEWER_FIRST_PERSON=false` switches to a third-person orbit camera.
  - The agent then waits `VIEWER_START_DELAY_S` (default 10) before its first step.
  - The viewer needs the `canvas` package, and it closes when the process exits.
- **Dashboard** (`dashboard.js`): a plain `http` server with Server-Sent Events on `DASHBOARD_PORT` (default 3008; `0` disables it). The page embeds the viewer in an iframe, next to a live feed.
  - `report(type, {text, step})` and `setStatus(text)` in `agent.js` push to it.
  - Feed types: `status`, `thought`, `action`, `result`, `error`, `event`, `progress`, `info`, `summary`.
  - The chain of thought comes from `message.reasoning` or `message.reasoning_content`, which vLLM's reasoning parsers return, falling back to `content`.
  - Skills report progress through the `progress` callback passed to `createSkills`. Inside `buildHouse` the callback is aliased `reportProgress`, because the loop has a local `progress` flag.
  - After the run, the process stays alive `DASHBOARD_LINGER_S` (default 60) before exiting.
- **`safeChat`** truncates messages and strips a leading `/`, so the LLM can't run server commands.

## Mineflayer gotchas (learned in testing)

- **Inventory updates arrive late after crafting.** Calling `bot.craft(recipe, n)` with n > 1 fails with "missing ingredient". `craftItem` therefore crafts one batch at a time and calls `waitForInventorySettled()` between crafts.
- **Beds have extra recipes.** `recipesAll` also returns "re-dye a bed" recipes, so `describeRecipe` prefers the one that uses wool.
- **The house is a fixed layout.** It's built relative to an origin corner: a 4x4 footprint, 2-high walls, a flat roof, a door gap at (1, 0), and the bed at (1, 1)→(1, 2).
  - The bed is placed first, from the spot outside the door, facing +z, so it points into the house.
  - Then the walls and roof go up in passes; each block needs a solid neighbour to be placed against.
  - While building, the bot uses `Movements` with `canDig = false` and no scaffolding blocks, so it never digs through or builds into its own walls. It stands on spots two blocks outside the walls.
  - `houseOrigin` persists, so calling `build_house` again resumes the same house.
- **The pathfinder can "finish" a goal without moving.** `explore` therefore counts a leg that failed or moved under 3 blocks as stuck, and stops after 2 stuck legs in a row. Before that change, it looped until its 3-minute timeout.
- **The pathfinder gives up after 5 s of planning by default** ("Took to long to decide path to goal!"), which happens near spawn in hilly terrain. `bot.pathfinder.thinkTimeout` is set from `PATH_THINK_TIMEOUT_MS` (default 15000).
- **A respawn teleports the bot.** `explore` watches the `death` event and stops with an error, instead of counting the teleport as distance walked.
- **The server runs on `difficulty=peaceful`** for now. At night on easy, the bot died to a creeper while exploring for sheep without any gear. Switch back to `easy` for full survival experiments.
- **Sheep may be missing.** Some areas have no sheep; the test world near spawn had only cows and chickens. That's why `hunt` lists the mobs it can see and the role has an `explore` tool.

## Logs

**Logs are the analysis output.** Each run writes `logs/run_<ts>.jsonl` with `type` set to `run_start`, `step` or `summary`.
- Keep this schema stable. If you add fields, append them rather than renaming existing ones.
- The summary already appends `role`, `house` (house role only), `deaths`, `lessons` (the active fixes), `biggest_mistake`, `memory_problems` (the full SIM snapshot), `memory_changes` and `reflection_error`.
- `run_start` appends `memory_lessons`. Its `system` field holds the full prompt, memory included.
- `logs_in_inventory` is kept for every role.
