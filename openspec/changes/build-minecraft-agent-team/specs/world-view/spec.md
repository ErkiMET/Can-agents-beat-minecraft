# Spec Delta

## Purpose

Lets the operators see where the agents are in the world and how they move, live during a run and as a replay afterwards, without giving the agents any extra knowledge and without changing the vanilla game.

## ADDED Requirements

### Requirement: Position sampling without side effects
During a run, the system SHALL record each player bot's dimension, position and health at a fixed, configurable interval (default 2 seconds). Sampling SHALL NOT call mine-ai-mcp tools, consume any bot's unread events or occupy any bot's action queue.

#### Scenario: Positions are recorded
- **WHEN** a run has been in progress for one minute with four player bots online
- **THEN** the run log contains position records for each of the four bots, each with the bot name, dimension, coordinates and time of sampling

#### Scenario: Player events are untouched
- **GIVEN** the sampler has recorded several positions of a player bot
- **WHEN** that player next reads its chat and events
- **THEN** it receives every message and event it has not read yet

#### Scenario: A bot is unavailable
- **WHEN** a bot's position cannot be read, for example while it is disconnected
- **THEN** the sampler skips that bot for that interval, the gap is visible in the log, and the run continues

### Requirement: Explored-area layer
The system SHALL record which chunks each bot has explored during the current run, by dimension, so the map can shade the area the team has seen.

#### Scenario: Exploration grows
- **WHEN** a bot travels into chunks it has not observed before in this run
- **THEN** those chunks are recorded as explored by that bot, and the map shades them

### Requirement: Map shows only in-run knowledge
The map SHALL show only what was recorded during the run being viewed. It SHALL NOT use pre-rendered terrain, seed maps, structure locations or any other source outside that run.

#### Scenario: Blank start
- **WHEN** the operator opens the map at the start of a run
- **THEN** the map shows the bots at spawn on an empty grid, with no terrain or structures that no bot has observed

### Requirement: Live map of the run
While a run is in progress, an operator SHALL be able to open a 2D top-down map in a web browser that shows, per dimension (Overworld, Nether, End):
- each player bot's current position, labelled with its bot name and role
- each bot's trail of earlier positions
- markers for deaths and ladder steps, taken from verified game evidence
- the latest intent of each player and the recent public chat and admin whispers

#### Scenario: Watching bots move
- **WHEN** a player bot walks 50 blocks during a run
- **THEN** the map shows its marker move and its trail grow within a few seconds

#### Scenario: Changing dimension
- **WHEN** a player bot goes through a Nether portal
- **THEN** its marker leaves the Overworld map and appears on the Nether map

#### Scenario: Death marker
- **WHEN** the server log shows that a player bot died
- **THEN** the map shows a death marker at that bot's last recorded position, with the cause of death

### Requirement: Replay of a finished run
An operator SHALL be able to open any finished run on the same map, using only that run's log, and move through it in time.

#### Scenario: Replay for the report
- **WHEN** the operator opens a run that finished the day before
- **THEN** the map shows the full trails, deaths and ladder steps of that run, and the operator can move to any point in time and see each bot's position at that moment

### Requirement: Map is operator-only
The map and its data SHALL be available only to human operators. No agent tool, prompt, note or harness content SHALL include map data or a way to reach the map. The launcher SHALL run this check over the built agent definitions and harness before starting a run, and refuse to start if any leak is found.

#### Scenario: Agents cannot reach the map
- **WHEN** the tool lists and instructions of the player agents, the admin, the Proposer and the Selector are inspected
- **THEN** none of them offers access to the map or contains position data from the sampler

#### Scenario: Startup refuses a leaking agent definition
- **WHEN** the launcher builds the player agents, admin, Proposer and Selector and runs the map-leak check
- **THEN** the run starts only if every built agent definition and the harness pass the check

### Requirement: Human spectator in the game
An operator SHALL be able to join the running world with a Minecraft Java client from the LAN, using an account on the server's whitelist, and watch the bots in spectator mode. The human spectator SHALL NOT take part in the game or in scoring. Human operators SHALL NOT be server ops.

#### Scenario: Operator joins
- **WHEN** a whitelisted operator account joins the server during a run
- **THEN** the runtime puts it in spectator mode over RCON as soon as the server log shows the join, normally within a second. The operator can then follow a bot by clicking it or through the spectator teleport menu, without any command. Operators are expected not to act during this short window.

#### Scenario: Unknown account
- **WHEN** an account that is not on the whitelist tries to join
- **THEN** the server refuses the connection

#### Scenario: Spectator is not scored
- **WHEN** the server log shows an advancement, death or chat message from the human spectator
- **THEN** it does not count toward the ladder, the deaths or any other run metric
