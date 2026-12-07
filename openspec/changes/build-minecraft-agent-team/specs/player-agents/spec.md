# Spec Delta

## Purpose

Defines the four role-bound player agents that play the game through mine-ai-mcp tools, coordinate through public chat and pursue the goal of defeating the Ender Dragon.

## ADDED Requirements

### Requirement: Four players with fixed roles
The system SHALL run four player agents, each bound to one fixed role: Gatherer, Miner-Smith, Portal-Nether or Pearls-Navigator. Each role's instructions state its responsibilities on the 13-step ladder and the shared goal of defeating the Ender Dragon.

#### Scenario: Roles are assigned at start
- **WHEN** a run starts
- **THEN** each of the four players receives exactly one distinct role, and the run log records which bot holds which role

#### Scenario: End game is shared
- **WHEN** the team has entered the End
- **THEN** every player's instructions allow it to work on the crystals and the dragon regardless of its role

### Requirement: Per-role tool access
Each player SHALL be offered only the mine-ai-mcp tools listed for its role. A call to any other tool SHALL be refused without reaching the game.

#### Scenario: Out-of-role tool is refused
- **GIVEN** the Gatherer's tool list does not include `smelt_item`
- **WHEN** the Gatherer's model calls `smelt_item`
- **THEN** the call is refused with an error naming the allowed tools, and nothing happens in the game

### Requirement: Intent before every action
Before each game action a player SHALL state a one-line intent saying what it is about to do and why. A game action without a preceding intent SHALL be refused and the player told to state its intent first.

#### Scenario: Action with intent
- **WHEN** a player states "Mining iron at the cave north of base so the Smith can make a bucket" and then calls `collect_block`
- **THEN** the action is executed, and the intent and the action are both recorded in the run log, linked to each other

#### Scenario: Action without intent
- **WHEN** a player calls a game action without having stated an intent in that turn
- **THEN** the action is refused, nothing happens in the game, and the refusal is recorded in the run log

#### Scenario: Intents stay out of game chat
- **WHEN** a player states an intent
- **THEN** the intent is not sent to the in-game public chat

### Requirement: Coordination through public chat
Players SHALL coordinate with each other only through the in-game public chat, by sending and reading chat messages. No other channel between players is allowed.

#### Scenario: Request between teammates
- **WHEN** the Miner-Smith posts in chat that it needs 3 obsidian
- **THEN** the other players can read that message in their next observation of chat events

### Requirement: Players only hear their team
Before a player's model sees chat or whisper events, the system SHALL remove every public chat message whose sender is not one of the four player bots, and every whisper whose sender is not the admin bot. This is enforced in code, not by instructions. Removed messages SHALL be recorded in the run log as filtered, with their sender.

#### Scenario: Human writes in chat
- **GIVEN** a human spectator is in the world
- **WHEN** the human sends a public chat message
- **THEN** no player's model receives it, and the run log records it as filtered with the human's name as sender

#### Scenario: Fake admin whisper
- **WHEN** anyone other than the admin bot whispers a player
- **THEN** that player's model does not receive the whisper, and the run log records it as filtered

#### Scenario: Teammate chat passes
- **WHEN** the Miner-Smith's bot sends a public chat message
- **THEN** the other players receive it as usual

### Requirement: Long-running actions are awaited
A player SHALL follow each submitted game action until it settles. While it is pending, the player waits for it, checks its progress or cancels it based on evidence. It SHALL NOT start another foreground action until the previous result has been retrieved.

#### Scenario: Pending action
- **WHEN** a submitted action returns a pending state
- **THEN** the player waits on that action or checks its status, and only submits a new foreground action after the result has been retrieved

#### Scenario: Busy refusal
- **WHEN** the game layer refuses a new action because a previous result was not retrieved
- **THEN** the player retrieves the previous result before trying again

### Requirement: Shared in-run notes
Players SHALL be able to save and read shared notes during a run, such as chest locations, dangers and tool quirks. Notes SHALL NOT carry over into the next run.

#### Scenario: Note visible to teammate
- **WHEN** the Gatherer saves a note about the base chest location
- **THEN** another player reading notes during the same run sees it

#### Scenario: Notes reset between runs
- **WHEN** a new run starts
- **THEN** no notes from the previous run are available

### Requirement: No pre-scouted knowledge
Player instructions, notes and evolved harness content SHALL NOT contain coordinates, routes or structure locations taken from the mine-ai-mcp dataset, seed maps or any source outside the current run.

#### Scenario: Harness with coordinates is rejected
- **WHEN** a harness edit or instruction to be given to a player contains world coordinates that did not come from the current run
- **THEN** the edit is rejected before the run starts and the rejection is logged

### Requirement: Players never run server commands
Players SHALL NOT be able to execute server or chat commands. Any outgoing chat text that starts with `/` SHALL be refused.

#### Scenario: Command attempt
- **WHEN** a player tries to send a chat message beginning with `/`
- **THEN** the message is not sent and the refusal is logged
