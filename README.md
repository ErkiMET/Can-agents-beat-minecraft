# Can agents beat Minecraft?

An AI-engineering experiment. A Minecraft bot plays on a local server, and an LLM decides what it does.
The LLM runs on **Lehmus AI** (University of Oulu). Mineflayer carries out the actions in the game.

There are two tasks (roles) the bot can do:

| Role | Goal |
|---|---|
| `wood` (default) | Collect 5 logs |
| `house` | Gather wood, get wool from sheep, craft a bed, and build a small house with the bed inside |

---

## 1. What you need

- **Node.js 22 or newer**: https://nodejs.org
- **Java 17 or newer**, to run the Minecraft server: https://adoptium.net
- **A Lehmus AI API key**: create one at https://portal.lehmus-ai.oulu.fi/. You need the university network or VPN.
- *(Optional)* **Minecraft Java Edition 1.20.4**, if you want to join the world yourself. You don't need it to watch the bot.

## 2. One-time setup

Open a terminal in this folder and run:

```
npm install
```

**Set up the Minecraft server** (skip this if `server/server.jar` already exists):

1. Download **Paper 1.20.4** from https://papermc.io/downloads/all and save it as `server/server.jar`.
2. Run it once. It creates its config files and then stops:
   ```
   cd server
   java -Xmx2G -jar server.jar nogui
   ```
3. Open `server/eula.txt` and change it to `eula=true`. This means you accept the Minecraft EULA.
4. Open `server/server.properties` and set:
   ```
   online-mode=false
   enforce-secure-profile=false
   ```
   *(Optional)* Also set `difficulty=peaceful` so monsters don't attack the bot.

**Add your API key:**

1. Copy `.env.example` to a new file called `.env`.
2. Paste your key after `LEHMUS_API_KEY=`, with no spaces or quotes.

`.env` is never committed to git, so your key stays private.

## 3. Run it

You need **two terminals**.

**Terminal 1: start the server**
```
cd server
java -Xmx2G -jar server.jar nogui
```
Wait until it prints `Done (...)! For help, type "help"`. To stop the server later, type `stop` in this terminal.

**Terminal 2: start the bot**
```
npm start
```

## 4. Watch the bot

When the bot starts, it prints:

```
[dashboard] Live view + agent thoughts at http://localhost:3008
```

Open **http://localhost:3008** in your browser. On the left you see the world through the bot's eyes. On the right, live:

- **What it's doing right now**: thinking, or running an action, with a timer. The timer turns red after 90 s, which usually means the bot is stuck.
- **Its chain of thought**: the model's reasoning before each action.
- **Each action and its result or error**, and progress updates from long actions, for example `explore north: 48/100 blocks` or `build: 20/38 blocks placed`.
- **Events**, such as the bot dying.
- **The run summary and the lessons** it learned, at the end.

The bot waits 10 seconds before it starts, so you have time to open the page. After the run, the dashboard stays up for 60 seconds so you can read the summary.

If you only want the 3D view, it's at http://localhost:3007.

**Joining the world yourself (optional):**
1. In the Minecraft Launcher, start version 1.20.4.
2. Go to Multiplayer → Add Server, and enter `localhost` as the address.
3. To fly around without getting in the bot's way, type `op <your name>` in the server terminal. Then type `/gamemode spectator` in game.

## 5. Settings (`.env`)

The most useful ones:

| Setting | What it does |
|---|---|
| `ROLE` | `wood` or `house` |
| `MODEL` | Which Lehmus model decides. The model IDs are listed in `.env.example`. The default is GPT OSS 120B. |
| `MAX_STEPS` | Maximum number of decisions. Leave it empty for the role's default: 30 for wood, 60 for house. |
| `GOAL_LOGS` | How many logs the `wood` role needs (default 5) |
| `VIEWER_PORT` | Browser viewer port (default 3007). Set it to `0` to turn the viewer off. |
| `VIEWER_FIRST_PERSON` | `true` shows the bot's view; `false` gives a camera you can rotate. |
| `VIEWER_START_DELAY_S` | Seconds to wait before the bot starts (default 10) |
| `DASHBOARD_PORT` | Live dashboard port (default 3008). Set it to `0` to turn it off. |
| `MEMORY` | `on` = learn from earlier runs, `off` = start fresh every run (see section 6) |

**To try the house task**, set `ROLE=house` in `.env` and run `npm start`.

The bot then has to do this itself:
1. Collect about 12 logs.
2. Craft planks and a crafting table.
3. Find and kill 3 sheep for wool. Some areas have no sheep, so the bot may need to explore.
4. Craft a bed.
5. Build the house. The house is 4x4, with 2-high walls, a flat roof, a doorway, and the bed inside.

## 6. Learning from past runs

The agent keeps a journal and learns from its mistakes.

**What happens during a run:** if something important happens, such as the bot dying, the agent is told immediately. For example: "You died (drowned) and dropped your whole inventory".

**After each run:** the agent reviews everything it did. Its memory is organised by **problem**, such as "no sheep near spawn" or "drowns while idle". For each problem it:
- **checks** whether the fix it used this run worked, by comparing it with the prediction it wrote earlier. The verdict is helped, no effect, hurt, or didn't come up.
- **adds or revises fixes**, for example "If hunt lists no sheep, call explore once, then hunt". Each fix comes with why it was written and a checkable **prediction**, such as "wool collected by step 15".
- writes down the **biggest mistake** of the run.

Fixes that made things worse are kept as "don't repeat this". Every fix records which model wrote it and which run tested it. This idea comes from the paper "Self-Improvement Memory Enables Continual Recursive Self-Improvement" (arXiv 2611.18856).

**On the next run:** each open problem's current fix, its track record, and the fixes that failed are added to the agent's instructions.

You can read the journal yourself in `memory/wood.md` or `memory/house.md`. It contains the current fixes, every problem with its full attempt history, and the history of every run (success, steps, deaths, and the biggest mistake). An old memory file with a flat list of lessons is converted automatically.

| To... | Do this |
|---|---|
| Make the agent forget everything | Delete the files in `memory/` |
| Run without memory (fair model comparisons) | Set `MEMORY=off` in `.env` |

Each role (`wood`, `house`) has its own memory.

## 7. Results

Every run saves a log file in `logs/` (`run_<time>.jsonl`), with one line per step. It records:
- what the bot saw
- what the LLM decided, and why
- what happened when it acted
- how many tokens it used and how long it took

The last line is a summary: whether it succeeded, why it stopped, how many steps it used, the total tokens, and the total time. The same summary is printed in the terminal at the end.

## Troubleshooting

| Problem | Fix |
|---|---|
| `Connection refused` | The server isn't running, or it hasn't finished starting yet. |
| `LLM call failed: 404` | `LEHMUS_BASE_URL` must be exactly `https://api.lehmus-ai.oulu.fi/v1`. |
| `LLM call failed: 401/403` | The API key is wrong, or it isn't allowed to use that model. |
| LLM calls time out | Connect to the university VPN. |
| Kicked because of the username | Another player or bot already uses the name `Agent1`. Change `MC_USERNAME`. |
| Kicked because of a secure profile or public key | Set `enforce-secure-profile=false` in `server/server.properties`, then restart the server. |
