# Spec Delta

## Purpose

Records everything the agents intend, do and say during a run, scores the run's progress from verified game evidence, and produces the summary that SIM and the final report rely on.

## ADDED Requirements

### Requirement: Structured run log
Every run SHALL write one append-only structured log of timestamped records with a type field. It covers run start, player intents, tool calls and results, public chat (including chat filtered out before reaching the agents), admin whispers, game events such as deaths and advancements, bot positions and explored areas for the world view, and the run summary.

#### Scenario: Action is traceable
- **WHEN** a player takes an action
- **THEN** the log contains, linked by player and step, the intent, the tool name with arguments, and the settled result or error

#### Scenario: Schema stability
- **WHEN** new fields are added to log records
- **THEN** existing field names and meanings are unchanged so earlier runs remain comparable

### Requirement: Run configuration and LLM usage are recorded
The run start record SHALL hold the configuration, roles, mine-ai-mcp commit, model with its sampling parameters (such as temperature) and the SIM snapshot. Every LLM request SHALL be logged with its agent, latency, token counts, and any error and retry.

#### Scenario: Comparing runs
- **WHEN** two runs are compared for the report
- **THEN** both runs' start records show the model, temperature and harness they used

#### Scenario: Failed LLM request
- **WHEN** an LLM request fails and is retried
- **THEN** the log holds a record of the failure and the retry, with the agent that made it

### Requirement: Live view of the run
While a run is in progress, an operator SHALL be able to follow each player's intents, actions and results, the public chat and the admin's whispers as they happen.

#### Scenario: Following a player
- **WHEN** an operator opens the live view during a run
- **THEN** each new intent, action, result, chat message and whisper appears within a few seconds of it happening, labelled with the agent that produced it

### Requirement: Progress on the 13-step ladder
The run SHALL be scored on the ladder below, recording for each step the time first reached and the player who reached it:
1. stone tools
2. iron tools
3. bucket
4. flint and steel
5. nether portal
6. nether fortress
7. blaze rods
8. ender pearls
9. eyes of ender
10. stronghold
11. the End
12. ten crystals
13. Ender Dragon

#### Scenario: Step reached
- **WHEN** a player first obtains a bucket
- **THEN** the log records ladder step "bucket" with the elapsed time and the player's bot name

#### Scenario: Highest step in summary
- **WHEN** a run ends
- **THEN** the summary reports the highest ladder step reached and the time to each reached step

### Requirement: Progress is verified, not claimed
Ladder steps, deaths and the dragon kill SHALL be determined from verifiable server-side game evidence: advancements in the server log, the server's per-player statistics (items crafted and picked up), RCON queries and observed inventories. Every one of the 13 steps SHALL have at least one defined evidence source. An agent's chat or intent alone never counts as evidence.

#### Scenario: Item used up between snapshots
- **WHEN** a player crafts eyes of ender and throws them before the next inventory snapshot
- **THEN** the step "eyes of ender" is still recorded, from the server's crafted-items statistic

#### Scenario: Ten crystals
- **GIVEN** an earlier query in this run found at least one end crystal
- **WHEN** a bot is in the End within 64 blocks of the main island's centre and an RCON query in the End finds no end crystals left
- **THEN** the step "ten crystals" is recorded with the time of that query

#### Scenario: Crystals out of range
- **WHEN** a query finds no end crystals, but no bot is near the main island's centre
- **THEN** the step is not recorded, because the crystals may simply not be loaded

#### Scenario: False claim
- **WHEN** a player announces in chat that it has crafted eyes of ender, but no game evidence shows it
- **THEN** the step is not recorded as reached, and the summary notes the unverified claim

#### Scenario: Dragon defeated
- **WHEN** the server log shows the "Free the End" advancement for any player
- **THEN** the run is marked as having beaten the game

### Requirement: Run summary
At the end of every run, including runs that are interrupted or time-boxed, the system SHALL write a summary with:
- duration and end reason, exactly one of `time_box`, `dragon_killed`, `interrupted` or `llm_unavailable`
- highest ladder step and time to each step
- deaths by cause and by player
- failed tool calls by error
- refused actions (missing or over-long rationale, out-of-role, commands, chat limits)
- admin whispers per player
- filtered chat and whispers by sender
- whether SIM was enabled

#### Scenario: Filtered messages are counted
- **WHEN** a human spectator sent three chat messages during a run
- **THEN** the summary reports three filtered messages from that sender

#### Scenario: Interrupted run
- **WHEN** the operator stops a run early
- **THEN** a summary is still written, and it marks the run as interrupted

### Requirement: Summary reports operational health
The run summary SHALL also report LLM usage per agent (requests, tokens, mean latency, errors and retries) and the number of bot disconnects and host restarts.

#### Scenario: Unstable run
- **WHEN** one bot was disconnected twice and Lehmus returned errors during a run
- **THEN** the summary shows two disconnects for that bot and the LLM error and retry counts per agent

### Requirement: Logs contain no secrets
Run logs and summaries SHALL NOT contain the Lehmus API key, the RCON password or other credentials.

#### Scenario: Error with request details
- **WHEN** an LLM request fails and its error is logged
- **THEN** the logged error has any authorization header or key removed
