# Can Agents Beat Minecraft?

University of Oulu AI Engineering group project. A team of LLM agents built with **Google ADK** (Python) plays Minecraft Java 1.21.4 through **mine-ai-mcp** tools and tries to defeat the Ender Dragon.

> **Status:** Work in progress. Specs and implementation tasks live in `openspec/changes/build-minecraft-agent-team/`.

## Try it offline

No VPN, API key, Minecraft server or Bun needed, only Python 3.12+ and [uv](https://docs.astral.sh/uv/):

```bash
uv sync
uv run pytest                                      # unit tests
uv run python -m mcteam run --dry-run --minutes 1  # all 6 agents on a fake model and fake tools
```

The dry run prints `Run finished: ...` and writes `runs/<timestamp>-dry-run/run.jsonl`, which ends with the run summary.

## How it works

- **3 Player Agents** with fixed roles: Portal-Nether (`Fireboy`, also gathers food, wood, wool and supplies), Miner-Smith (`WillSmith`), and Pearls-Navigator (`Vihreakuula`). Each runs on its own `mine-ai-mcp` host, sees only its role's tools, and coordinates solely through public in-game chat.
- **Admin Agent:** Read-only supervisor (no in-game bot) that watches the run and sends RCON whispers to correct role drift.
- **Proposer & Selector Agents:** Run between attempts to evolve the players' harness using SIM (Self-Improvement Memory).
- **Model:** `Qwen3.8-Flash-Next-NVFP4` on Lehmus AI via ADK's LiteLLM wrapper.
- **Evaluation:** A 13-step progression ladder from stone tools to the Ender Dragon, verified from server-side evidence. Each run starts from a fresh copy of seed `97996358` on Easy difficulty and writes a structured log to `runs/<timestamp>/run.jsonl`.

## Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- [Bun](https://bun.sh/) 1.4+ (runs `mine-ai-mcp`; Node is not needed)
- Java 21 (runs the Minecraft 1.21.4 server)
- `git` and internet access for `prepare-world`
- University of Oulu network or VPN (access to Lehmus AI, only for real runs)

## Setup

1. Install Python dependencies:

   ```bash
   uv sync
   ```

2. Create `.env` from `.env.example` and fill it in (never commit `.env`):

   ```bash
   cp .env.example .env
   ```

   - `LEHMUS_API_KEY`, `LEHMUS_BASE_URL`, `MODEL`: the model endpoint.
   - `RCON_PASSWORD`: any password. The server and the admin's whispers use it. `RCON_PORT` is optional (default 25585).
   - `ACCEPT_MINECRAFT_EULA=true`: set it after reading <https://aka.ms/MinecraftEULA>. Without it `prepare-world` stops.
   - `OPERATORS`: optional, comma-separated extra names for the server whitelist.

3. Prepare the server once. This downloads the 1.21.4 server jar (checked against Mojang's SHA-1), writes `eula.txt`, `server.properties` (seed `97996358`, Easy, offline mode, whitelist, RCON) and the whitelist, generates the world once into `worlds/seed-97996358.tar`, and clones `mine-ai-mcp` at the pinned commit into `server/mine-ai-mcp/` with `bun install --frozen-lockfile`:

   ```bash
   uv run python -m mcteam prepare-world
   ```

   It takes a few minutes. Re-running it keeps the existing archive and jar. Each run restores the world from the archive, so the files in `server/` are disposable. `server/`, `worlds/` and `.env` are git-ignored.

## Usage

A real run needs the setup above and the University network or VPN:

```bash
uv run python -m mcteam run                          # 30-minute time box, SIM off by default
uv run python -m mcteam run --minutes 60 --sim on    # longer run with SIM between-run harness evolution
uv run python -m mcteam run --players Portal-Nether,Miner-Smith  # run a subset of roles
```

A run ends when the time box runs out, the dragon dies, you press Ctrl-C, or the model stays unreachable. To follow it from a second terminal (the latest run by default):

```bash
uv run python -m mcteam watch [runs/<timestamp>/run.jsonl] [--no-color]
```

The log records are described in [docs/run-log.md](docs/run-log.md).

## Development

Run the quality checks locally:

```bash
uv run pytest
uv run ruff check
uv run ty check
```

Check OpenSpec plan progress:

```bash
openspec status --change build-minecraft-agent-team
```
