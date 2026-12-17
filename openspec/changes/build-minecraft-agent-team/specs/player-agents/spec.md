# Spec Delta

## Purpose

Defines the four role-bound player agents that play the game through mine-ai-mcp tools, coordinate through public chat and pursue the goal of defeating the Ender Dragon.

## ADDED Requirements

### Requirement: Four players with fixed roles
The system SHALL run four player agents bound to fixed roles — Gatherer (`Gunther`), Miner-Smith (`WillSmith`), Portal-Nether (`Fireboy`) and Pearls-Navigator (`Vihreakuula`). Each role's instructions SHALL state its 13-step ladder duties, the shared Ender Dragon goal, and every teammate's name and role. Bot names SHALL be unique, 3–16 chars of `[A-Za-z0-9_]`, and SHALL NOT be `Server`, `Rcon`, a special-power name, or a Minecraft entity, block or item name.

#### Scenario: Roles are assigned at start
- **WHEN** a run starts
- **THEN** each of the four players receives exactly one distinct role, and the run log records which bot holds which role

#### Scenario: Invalid bot name
- **WHEN** a role definition uses a bot name that breaks the name rules
- **THEN** startup refuses and reports the name and the rule it breaks

#### Scenario: End game is shared
- **WHEN** the team has entered the End
- **THEN** every player's instructions allow it to work on the crystals and the dragon regardless of its role

### Requirement: Per-role tool access
Each player SHALL be offered only its role's mine-ai-mcp tools: common tools (observe, move, survive, build basics, hand over items, use portals) plus its role-specific ladder actions. Any other tool call SHALL be refused before reaching the game. Role tool lists SHALL be a subset of a fixed code-defined pool that excludes `debug_*`, `raw_action`, `note_save`, `note_read`, `read_recent_events` (loop-only), `query_bot_data`, and `set_survival_policy`.

#### Scenario: Excluded tool cannot be added
- **WHEN** a harness or configuration change adds `raw_action` to a role's tool list
- **THEN** the run refuses to start and reports the tool that is outside the allowed pool

#### Scenario: Out-of-role tool is refused
- **GIVEN** the Gatherer's tool list does not include `build_structure`
- **WHEN** the Gatherer's model calls `build_structure`
- **THEN** the call is refused with an error naming the allowed tools, and nothing happens in the game

#### Scenario: Every role smelts its own iron
- **WHEN** any player holds raw iron and needs an iron ingot
- **THEN** `smelt_item` is among its offered tools

#### Scenario: Every role can enter the End
- **WHEN** the team is ready to enter the End
- **THEN** every player has the End portal entry tool and the end-game tools, regardless of its role

### Requirement: Intent before every action
Every tool call a player makes SHALL carry a one-line intent in mine-ai-mcp's required `rationale` argument, saying why the action advances the current goal. A call whose rationale is empty or longer than 200 characters SHALL be refused in code before it reaches the game, and the player told to state its intent in the rationale. Line breaks in a rationale are joined into one line.

#### Scenario: Action with intent
- **WHEN** a player calls `collect_block` with the rationale "Mining iron at the cave north of base so the Smith can make a bucket"
- **THEN** the action is executed, and the intent and the action are both recorded in the run log, linked to each other

#### Scenario: Missing rationale
- **WHEN** a player calls a game action with an empty rationale
- **THEN** the action is refused, nothing happens in the game, and the refusal is recorded in the run log

#### Scenario: Rationale too long
- **WHEN** a player's rationale is longer than 200 characters
- **THEN** the call is refused with a request for a shorter rationale, and the rationale is never truncated

#### Scenario: Intents stay out of game chat
- **WHEN** a player states an intent
- **THEN** the intent is not sent to the in-game public chat

### Requirement: One game action per model response
A player SHALL execute at most one game-changing action per model response. Further game actions in the same response SHALL be refused, with a message telling the model to wait for the first result. Information tools are not limited.

#### Scenario: Two actions in one response
- **WHEN** a model response contains a `navigate` call and a `collect_block` call
- **THEN** only `navigate` is executed, `collect_block` is refused, and the refusal is logged

### Requirement: Bounded player context
Each player's conversation history SHALL stay within a fixed budget for the whole run. Older turns are dropped or summarised, and the player always keeps its role instructions, its latest status and the team notes. The status SHALL be refreshed before every model call and SHALL include every item the player carries. A single turn SHALL be limited to a fixed number of model calls.

#### Scenario: Long run
- **WHEN** a player has taken several hundred turns in a run
- **THEN** the context sent to the model is still within the budget, and the player still has its role instructions and latest status

#### Scenario: Status changes during a turn
- **WHEN** a tool call changes the player's inventory or health and the model is called again in the same turn
- **THEN** the prompt shows the changed status

#### Scenario: Result at the call limit
- **WHEN** a turn is stopped at the call limit right after a tool result
- **THEN** the next turn's prompt still holds that result within the limit for current results, not shortened like older ones

#### Scenario: Looping turn
- **WHEN** a player's model keeps calling tools without ending its turn
- **THEN** the turn is stopped at the call limit, the stop is logged, and the player's loop continues with a new turn

### Requirement: Recovery after death
After its bot dies and respawns, a player SHALL keep playing in its role. Its next observation SHALL tell it that it died, the cause, and that its items were dropped where it died.

#### Scenario: Player dies
- **WHEN** a player's bot is killed by a zombie
- **THEN** the player's next turn starts with a note of the death and its cause, and the player loop continues without a restart

### Requirement: Coordination through public chat
Players SHALL coordinate with each other only through the in-game public chat, by sending and reading chat messages. No other channel between players is allowed. A player's own loop reads its chat and events once per turn and puts the new ones into the player's prompt. The model does not poll for them. Each chat line shown to a model SHALL carry the sender's role next to its bot name. A player's chat messages SHALL be at most 200 characters.

#### Scenario: Request between teammates
- **WHEN** the Miner-Smith posts in chat that it needs 3 obsidian
- **THEN** the other players see that message in their next turn as `<WillSmith (Miner-Smith)> ...`

#### Scenario: Chat flood
- **WHEN** a player tries to send more chat messages than the per-player rate limit allows
- **THEN** the extra messages are refused in code before they reach the game, the refusal is logged, and the bot is not kicked by the server's spam protection

#### Scenario: Chat message too long
- **WHEN** a player tries to send a chat message longer than 200 characters
- **THEN** the message is refused in code before it reaches the game, and the refusal is logged

### Requirement: Players only hear their team
Before a player's model sees chat or whisper events, the system SHALL remove:
- every public chat message whose sender is not one of the four player bots
- every whisper whose sender is not the admin's sender (`Rcon` for RCON whispers)
- every event the player's own bot sent

This is enforced in code, not by instructions. Removed messages from other senders SHALL be recorded in the run log as filtered, with their sender.

#### Scenario: Human writes in chat
- **GIVEN** a human spectator is in the world
- **WHEN** the human sends a public chat message
- **THEN** no player's model receives it, and the run log records it as filtered with the human's name as sender

#### Scenario: Fake admin whisper
- **WHEN** anyone other than the admin's sender whispers a player
- **THEN** that player's model does not receive the whisper, and the run log records it as filtered

#### Scenario: Teammate chat passes
- **WHEN** the Miner-Smith's bot sends a public chat message
- **THEN** the other players receive it as usual

#### Scenario: Own message is not read back
- **WHEN** a player's bot has sent a chat message
- **THEN** that player's next prompt does not show the message as if a teammate had sent it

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
Player instructions, notes and evolved harness content SHALL NOT contain coordinates, routes or structure locations from the mine-ai-mcp dataset, seed maps, earlier runs of the same seed or any other source outside the current run. General game knowledge that holds in every world is allowed, and notes from the current run may hold that run's coordinates.

#### Scenario: Harness with coordinates is rejected
- **WHEN** a harness edit or instruction to be given to a player contains world coordinates
- **THEN** the edit is rejected before the run starts and the rejection is logged

#### Scenario: Location given as direction and distance
- **WHEN** a harness edit says "the fortress is about 300 blocks northeast of spawn"
- **THEN** the edit is rejected as location knowledge, and the rejection is logged

#### Scenario: General game knowledge
- **WHEN** a harness edit says "mine for diamonds near Y=-58"
- **THEN** the edit is not rejected for location knowledge, because it holds in every world

### Requirement: Players never run server commands
Players SHALL NOT be able to execute server or chat commands. Any outgoing chat text that starts with `/` SHALL be refused.

#### Scenario: Command attempt
- **WHEN** a player tries to send a chat message beginning with `/`
- **THEN** the message is not sent and the refusal is logged
