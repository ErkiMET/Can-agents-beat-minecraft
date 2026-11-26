# Can-agents-beat-minecraft
AI - Engineering

Minimal single-agent test: one LLM-controlled bot (`Agent1`) joins a local Minecraft server
and collects 5 logs. The LLM decides (via Claude tool calling), Mineflayer executes.

## Requirements

- **Node.js 22+**. Current `mineflayer` / `minecraft-protocol` releases require Node 22, so Node 18 won't work.
- **Java 17 or 21** to run the Minecraft 1.20.4 server.
- An Anthropic API key.

## 1. Start a Minecraft 1.20.4 server (online-mode=false)

Use either Paper or vanilla. Run all commands from this repo; the server lives in `server/` (git-ignored).

**Option A: Paper (recommended, lighter)**

1. Open https://papermc.io/downloads/all, choose version **1.20.4**, and download the latest build.
2. Save it as `server/server.jar`.

**Option B: Vanilla** (requires `curl` and `jq`)

```bash
mkdir -p server && cd server
VERSION_URL=$(curl -s https://piston-meta.mojang.com/mc/game/version_manifest_v2.json \
  | jq -r '.versions[] | select(.id=="1.20.4") | .url')
curl -o server.jar "$(curl -s "$VERSION_URL" | jq -r '.downloads.server.url')"
cd ..
```

**Then (both options):**

```bash
cd server
java -Xmx2G -jar server.jar nogui      # first run generates eula.txt + server.properties, then exits
sed -i 's/eula=false/eula=true/' eula.txt
sed -i 's/online-mode=true/online-mode=false/' server.properties
java -Xmx2G -jar server.jar nogui      # start for real; leave this terminal open
```

Wait for `Done (...)! For help, type "help"` before you start the bot. The server listens on `localhost:25565`.
Optional: set `difficulty=peaceful` in `server.properties` so mobs don't interfere with the test.
If the bot is kicked at login or on its first chat message with a secure-profile or public-key error, set `enforce-secure-profile=false` in `server.properties` and restart the server.
Join from your own client with the same version (1.20.4, multiplayer → `localhost`) to watch the bot.

## 2. Run the bot

```bash
npm install
cp .env.example .env     # then put your key in ANTHROPIC_API_KEY
npm start                # = node agent.js
```

The bot says `Agent1 online` in chat, then posts each chosen action and its reasoning to chat as it plays.

### Configuration (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `ANTHROPIC_API_KEY` | – | Required |
| `MODEL` | `claude-haiku-5-5` | Claude model used for decisions |
| `MC_HOST` / `MC_PORT` / `MC_VERSION` | `localhost` / `25565` / `1.20.4` | Server connection |
| `MC_USERNAME` | `Agent1` | Bot name |
| `MAX_STEPS` | `30` | Max LLM decisions per run |
| `ACTION_TIMEOUT_MS` | `60000` | Timeout per `collect_block` / `move_to` action |
| `GOAL_LOGS` | `5` | Logs needed for success |

## How it works

Each step: build an observation (position, health, food, inventory, 5 nearest logs, time of day) →
send it to Claude with the goal → Claude calls exactly one tool → Mineflayer executes it → the result
(or error) plus a fresh observation goes back to Claude as the tool result. The full conversation is
kept, so the model can see its earlier failures and recover.

Tools: `collect_block(block_name, count)` (mineflayer-collectblock; `"log"` matches any log type),
`move_to(x, y, z)` (mineflayer-pathfinder), `look_around()`, `chat(message)`, `done(reason)`.
Each tool also takes a short `reasoning` string, which is what appears in chat.

The run stops when the inventory has 5 logs (success), the model calls `done`, the step limit is hit,
the bot is disconnected or kicked, or an API call fails.

## Logs

Each run writes `logs/run_<timestamp>.jsonl`, with one JSON object per line and a `type` field on each:

- `run_start`: config, goal, system prompt, and tool definitions (written once).
- `step`: `step`, `timestamp`, `observation`, `prompt` (system + full message history sent),
  `llm_response` (the raw API response), `action`, `action_result`, `action_error`, `input_tokens`,
  `output_tokens`, `llm_latency_ms`, `action_duration_ms`, `logs_in_inventory`.
- `summary`: `success`, `end_reason`, `steps_used`, token totals, `total_time_s`.

The same summary is printed to the console at the end of the run.

Quick look with jq:

```bash
jq -c 'select(.type=="step") | {step, tool: .action.tool, err: .action_error, logs: .logs_in_inventory, ms: .llm_latency_ms}' logs/run_*.jsonl
```
