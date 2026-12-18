# Spec Delta

## Purpose

Provides the Minecraft world and the per-player game connections that the agents play through, and makes every run start from the same reproducible state.

## ADDED Requirements

### Requirement: Fixed world configuration
The game server SHALL run Minecraft Java Edition 1.21.4 in survival mode on difficulty Easy, with world seed `97996358`, offline-mode authentication and cheat commands unavailable to player bots.

#### Scenario: Server starts with the agreed world settings
- **WHEN** the runtime starts the game server for a run
- **THEN** the server reports version 1.21.4, seed `97996358`, game mode survival and difficulty easy

#### Scenario: EULA not accepted
- **WHEN** the operator has not accepted the Minecraft EULA in the local configuration
- **THEN** world preparation stops and asks the operator to accept it, and the tooling never accepts it on the operator's behalf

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

#### Scenario: Three players get three endpoints
- **WHEN** a run starts with three player agents
- **THEN** three mine-ai-mcp hosts are running, each reachable on a distinct local port, each controlling a different bot in the same world

#### Scenario: A host fails to start once
- **WHEN** a mine-ai-mcp host does not become healthy on its first attempt
- **THEN** it is stopped and started again, up to 3 attempts in total with a short backoff, and each failed attempt is reported

#### Scenario: A host fails to join
- **WHEN** any mine-ai-mcp host cannot join the server within the startup timeout on any of its attempts
- **THEN** the runtime stops the whole stack and reports which bot failed, and no agent starts playing

### Requirement: Pinned external game layer
The runtime SHALL use mine-ai-mcp at a fixed, recorded commit and SHALL NOT vendor its source code into this repository or patch it. Hosts SHALL run from a local, git-ignored clone prepared once, so starting a host needs no access to GitHub.

#### Scenario: Commit is recorded per run
- **WHEN** a run starts
- **THEN** the run log records the mine-ai-mcp commit in use

#### Scenario: Clone at the wrong commit
- **WHEN** the local mine-ai-mcp clone is not at the pinned commit
- **THEN** the runtime refuses to start the run and reports the expected and actual commits

### Requirement: Single start and stop command
The whole stack SHALL be started with one command and stopped cleanly with one command or interrupt. The stack is the server, the mine-ai-mcp hosts, the position sampler and the agents, plus the fallback admin bot if it is in use.

#### Scenario: Clean shutdown
- **WHEN** the operator interrupts a running run
- **THEN** all agents, hosts and the server stop, the run log is closed with a summary, and no orphan processes remain

### Requirement: Run end conditions
A run SHALL end when its time-box expires, when the dragon is verified as killed, when the operator interrupts it, or when the LLM stays unavailable after all retries. The time-box defaults to 30 minutes. Each run's summary SHALL record which condition ended it as exactly one of `time_box`, `dragon_killed`, `interrupted` or `llm_unavailable`.

#### Scenario: Time-box expires
- **GIVEN** a run started with the default 30-minute time-box
- **WHEN** 30 minutes have passed
- **THEN** every agent loop is stopped, the stack is torn down, and the summary records the end reason as `time_box`

#### Scenario: LLM unavailable
- **WHEN** LLM requests keep failing beyond the configured limit after all retries
- **THEN** the run ends cleanly and the summary records the end reason as `llm_unavailable`

#### Scenario: Dragon killed
- **WHEN** the dragon kill is verified from game evidence
- **THEN** the run ends and the summary records the end reason as dragon killed

### Requirement: Resilience to failures during a run
A failure in one part of the stack SHALL NOT crash the run. LLM request errors and timeouts SHALL be retried with backoff, and all agents share a limit on concurrent LLM requests. A player whose bot is disconnected or whose host has crashed SHALL be paused until its bot is back, and the host is restarted if needed. Every failure and recovery SHALL be logged.

#### Scenario: LLM request fails
- **WHEN** a request to Lehmus times out or returns a server error
- **THEN** it is retried with increasing delay up to a fixed number of attempts, and the run continues

#### Scenario: Malformed tool call
- **WHEN** the model returns a tool call with arguments that are not valid JSON
- **THEN** the call is not executed, the model gets an error result telling it to retry, and the error is logged

#### Scenario: Bot disconnected
- **WHEN** a player's bot is kicked or disconnected mid-run
- **THEN** that player pauses, its host reconnects the bot or is restarted, the player resumes, and the other players keep playing throughout

#### Scenario: Lehmus unreachable for a long time
- **WHEN** LLM requests keep failing after all retries
- **THEN** the run ends cleanly with a summary whose end reason is LLM unavailable

### Requirement: Offline dry run
The system SHALL provide a dry-run mode and a test suite that run without Lehmus and without a Minecraft server, using a fake game host and a fake model, so a reviewer can confirm that the code runs.

#### Scenario: Reviewer without VPN
- **WHEN** a reviewer on a clean checkout runs the test suite and the dry-run command without VPN or a Minecraft server
- **THEN** both complete without errors, and the dry run writes a run log and summary

### Requirement: Secrets stay out of the repository
The Lehmus API key, the RCON password and other credentials SHALL be read only from a local, git-ignored environment file and SHALL NOT appear in source code, logs or committed files.

#### Scenario: Missing key
- **WHEN** the environment file lacks the Lehmus API key
- **THEN** startup fails before launching any process, with a message naming the missing variable

#### Scenario: Key never logged
- **WHEN** a run log or error message is written
- **THEN** it does not contain the API key or the RCON password
