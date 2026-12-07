# Spec Delta

## Purpose

Provides the Minecraft world and the per-player game connections that the agents play through, and makes every run start from the same reproducible state.

## ADDED Requirements

### Requirement: Fixed world configuration
The game server SHALL run Minecraft Java Edition 1.21.4 in survival mode on difficulty Easy, with world seed `97996358`, offline-mode authentication and cheat commands unavailable to player bots.

#### Scenario: Server starts with the agreed world settings
- **WHEN** the runtime starts the game server for a run
- **THEN** the server reports version 1.21.4, seed `97996358`, game mode survival and difficulty easy

#### Scenario: Peaceful difficulty is rejected
- **WHEN** the configuration sets difficulty to peaceful
- **THEN** the runtime refuses to start a run and reports that blazes and endermen do not spawn on Peaceful

### Requirement: Fresh world per run
Each run SHALL start from a pristine copy of the seed's world, so no blocks, items, chests or player state carry over from an earlier run.

#### Scenario: Second run starts clean
- **GIVEN** a previous run left items in a chest and changed terrain
- **WHEN** a new run starts
- **THEN** the world contains no trace of the previous run and all players spawn with empty inventories at world spawn

### Requirement: One game connection per player
The runtime SHALL start one mine-ai-mcp host per player agent, each joined to the server under its own bot name and exposing its tools on its own local endpoint.

#### Scenario: Four players get four endpoints
- **WHEN** a run starts with four player agents
- **THEN** four mine-ai-mcp hosts are running, each reachable on a distinct local port, each controlling a different bot in the same world

#### Scenario: A host fails to join
- **WHEN** any mine-ai-mcp host cannot join the server within the startup timeout
- **THEN** the runtime stops the whole stack and reports which bot failed, and no agent starts playing

### Requirement: Pinned external game layer
The runtime SHALL use mine-ai-mcp at a fixed, recorded commit and SHALL NOT vendor its source code into this repository.

#### Scenario: Commit is recorded per run
- **WHEN** a run starts
- **THEN** the run log records the mine-ai-mcp commit in use

### Requirement: Single start and stop command
The whole stack SHALL be started with one command and stopped cleanly with one command or interrupt. The stack is the server, the mine-ai-mcp hosts, the admin bot and the agents.

#### Scenario: Clean shutdown
- **WHEN** the operator interrupts a running run
- **THEN** all agents, hosts, the admin bot and the server stop, the run log is closed with a summary, and no orphan processes remain

### Requirement: Secrets stay out of the repository
The Lehmus API key and other credentials SHALL be read only from a local, git-ignored environment file and SHALL NOT appear in source code, logs or committed files.

#### Scenario: Missing key
- **WHEN** the environment file lacks the Lehmus API key
- **THEN** startup fails before launching any process, with a message naming the missing variable

#### Scenario: Key never logged
- **WHEN** a run log or error message is written
- **THEN** it does not contain the API key
