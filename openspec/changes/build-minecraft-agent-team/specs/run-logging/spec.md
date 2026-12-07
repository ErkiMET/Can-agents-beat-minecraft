# Spec Delta

## Purpose

Records everything the agents intend, do and say during a run, scores the run's progress from verified game evidence, and produces the summary that SIM and the final report rely on.

## ADDED Requirements

### Requirement: Structured run log
Every run SHALL write one append-only structured log of timestamped records with a type field. It covers run start (configuration, roles, mine-ai-mcp commit, model, SIM snapshot), player intents, tool calls and results, public chat (including chat filtered out before reaching the agents), admin whispers, game events such as deaths and advancements, bot positions and explored areas for the world view, and the run summary.

#### Scenario: Action is traceable
- **WHEN** a player takes an action
- **THEN** the log contains, linked by player and step, the intent, the tool name with arguments, and the settled result or error

#### Scenario: Schema stability
- **WHEN** new fields are added to log records
- **THEN** existing field names and meanings are unchanged so earlier runs remain comparable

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
Ladder steps, deaths and the dragon kill SHALL be determined from verifiable game evidence, such as the server log, advancements or observed inventories. An agent's chat or intent alone never counts as evidence.

#### Scenario: False claim
- **WHEN** a player announces in chat that it has crafted eyes of ender, but no game evidence shows it
- **THEN** the step is not recorded as reached, and the summary notes the unverified claim

#### Scenario: Dragon defeated
- **WHEN** the server log shows the "Free the End" advancement for any player
- **THEN** the run is marked as having beaten the game

### Requirement: Run summary
At the end of every run, including runs that are interrupted or time-boxed, the system SHALL write a summary with:
- duration
- highest ladder step and time to each step
- deaths by cause and by player
- failed tool calls by error
- refused actions (no intent, out-of-role, commands)
- admin whispers per player
- filtered chat and whispers by sender
- whether SIM was enabled

#### Scenario: Filtered messages are counted
- **WHEN** a human spectator sent three chat messages during a run
- **THEN** the summary reports three filtered messages from that sender

#### Scenario: Interrupted run
- **WHEN** the operator stops a run early
- **THEN** a summary is still written, and it marks the run as interrupted

### Requirement: Logs contain no secrets
Run logs and summaries SHALL NOT contain the Lehmus API key or other credentials.

#### Scenario: Error with request details
- **WHEN** an LLM request fails and its error is logged
- **THEN** the logged error has any authorization header or key removed
