# Can Agents Beat Minecraft?

University of Oulu AI Engineering group project. A team of LLM agents built with **Google ADK** (Python) plays Minecraft Java 1.21.4 through **mine-ai-mcp** tools and tries to defeat the Ender Dragon.

> **Status:** Work in progress. Specs and implementation tasks live in `openspec/changes/build-minecraft-agent-team/`.

## Try it offline

No VPN, API key, Minecraft server or Bun needed, only Python 3.12+ and [uv](https://docs.astral.sh/uv/):

```bash
uv sync
uv run pytest                                      # unit tests
uv run python -m mcteam run --dry-run --minutes 1  # all 7 agents on a fake model and fake tools
```

The dry run prints `Run finished: ...` and writes `runs/<timestamp>-dry-run/run.jsonl`, which ends with the run summary.

## How it works

- **4 Player Agents** with fixed roles: Gatherer (`Gunther`), Miner-Smith (`WillSmith`), Portal-Nether (`Fireboy`), and Pearls-Navigator (`Vihreakuula`). Each runs on its own `mine-ai-mcp` host, sees only its role's tools, and coordinates solely through public in-game chat.
- **Admin Agent:** Read-only supervisor (no in-game bot) that watches the run and sends RCON whispers to correct role drift.
- **Proposer & Selector Agents:** Run between attempts to evolve the players' harness using SIM (Self-Improvement Memory).
- **Model:** `Qwen3.8-Flash-Next-NVFP4` on Lehmus AI via ADK's LiteLLM wrapper.
- **Evaluation:** A 13-step progression ladder from stone tools to the Ender Dragon, verified from server-side evidence. Each run starts from a fresh copy of seed `97996358` on Easy difficulty and writes a structured log to `runs/<timestamp>/run.jsonl`.

## Requirements

- Python 3.12+ and [uv](https://docs.astral.sh/uv/)
- [Bun](https://bun.sh/) 1.4+ (runs `mine-ai-mcp`)
- Java 21 (runs the Minecraft 1.21.4 server)
- University of Oulu network or VPN (access to Lehmus AI)

## Setup

1. Install Python dependencies:

   ```bash
   uv sync
   ```

2. Create `.env` from `.env.example` and fill in your credentials (never commit `.env`):

   ```bash
   cp .env.example .env
   ```

   Required variables: `LEHMUS_API_KEY`, `LEHMUS_BASE_URL`, `MODEL`.

3. Download the Minecraft server, generate the base world archive, and clone `mine-ai-mcp`:

   ```bash
   uv run python -m mcteam prepare-world
   ```

## Usage

Running a full team session is currently under development (planned command):

```bash
uv run python -m mcteam run [--minutes 30] [--sim on|off] [--dry-run]
```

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
