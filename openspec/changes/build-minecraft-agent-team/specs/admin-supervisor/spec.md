# Spec Delta

## Purpose

Defines the admin agent, a supervisor that watches the players during a run and keeps each of them working within its role by sending private whispers, without ever playing itself.

## ADDED Requirements

### Requirement: Admin cannot play
The admin SHALL have no way to break blocks, pick up items, fight, move or die in the game. It has no player bot of its own, and its only game-facing tool is the whisper.

#### Scenario: Admin has no game body
- **WHEN** the admin's tools are built for a run
- **THEN** they include read tools and `whisper`, and nothing that moves, mines, places, fights or crafts

### Requirement: Read-only observation of players
The admin SHALL observe public chat, the players' logged intents and actions, and each player's status. Observing SHALL NOT change any player's state, including that player's unread chat and event feed. The admin SHALL NOT open any connection to a player's game host. It reads status from the orchestrator's per-player cache instead.

#### Scenario: Chat from outside the team
- **WHEN** a public chat message comes from a sender that is not one of the player bots
- **THEN** the admin's model does not receive it, and the run log records it as filtered

#### Scenario: Player still sees its events
- **GIVEN** the admin has read a player's recent status
- **WHEN** that player next reads its chat and events
- **THEN** it receives every message and event it has not read yet, none of them consumed by the admin

#### Scenario: Status comes from the cache
- **WHEN** the admin reads a player's status
- **THEN** it gets the status that player's loop last fetched, together with its age, and no request is sent to that player's host

### Requirement: Whisper is the admin's only action
The admin SHALL be able to act only by whispering a single-line message of at most 200 characters to one named teammate. It SHALL have no other tool that changes the game. The whisper is delivered as exactly one `msg <player> <text>` command over RCON, unless the RCON path has been found not to deliver whispers, in which case a fallback bot sends it. The admin SHALL NOT be able to send any other server command.

#### Scenario: Valid whisper
- **WHEN** the admin whispers "You are the Portal-Nether player: get back to supplies and the portal, the Smith has tools covered" to `Fireboy`
- **THEN** only that player receives the message as a whisper, and the whisper is recorded in the run log

#### Scenario: Whisper too long
- **WHEN** the admin's whisper text is longer than 200 characters
- **THEN** the whisper is refused and nothing is sent, so the admin can write a shorter one

#### Scenario: Whisper to a non-teammate
- **WHEN** the admin tries to whisper to a name that is not one of the player bots
- **THEN** the whisper is refused and the refusal is logged

#### Scenario: Command injection
- **WHEN** the admin's whisper text starts with `/` or contains a line break
- **THEN** the whisper is refused and nothing is sent

### Requirement: Role drift is corrected
When a player has spent a sustained period on work outside its role, the admin SHALL whisper that player a correction naming its role and its next step from the team board. Gathering materials, tools or food that the player needs for its own role is in-role work. A short detour does not count as drift, for example fleeing danger, answering a teammate's request or a shared end-game task.

#### Scenario: Correction says what to do
- **GIVEN** the Portal-Nether player has drifted and its next step is the nether portal
- **WHEN** the admin whispers the correction
- **THEN** the whisper names the Portal-Nether role and the nether portal, and contains no coordinates

#### Scenario: Preparing for its own role
- **WHEN** the Portal-Nether player mines iron and crafts a pickaxe it needs for the portal
- **THEN** those intents count as in-role, and the admin does not whisper a correction

#### Scenario: Justified detour
- **WHEN** a player leaves its role briefly to flee a hostile mob or to answer a teammate's chat request
- **THEN** the admin does not whisper a correction

#### Scenario: Shared team work
- **WHEN** the admin's instructions are built
- **THEN** they hold the shared team goal, and say that work from it, such as searching for the fortress, collecting blaze rods or crafting a bed at the stronghold, is in-role for every player

#### Scenario: No corrections after the portal
- **GIVEN** the ladder tracker has verified step 5, the nether portal
- **WHEN** a player's intents meet the drift threshold
- **THEN** the admin sends no correction, and the labels are still logged

### Requirement: Admin runs in every live run
A live run SHALL start the admin with the default review cadence unless the run is told otherwise.

#### Scenario: Default run
- **WHEN** a run starts without an admin cadence option
- **THEN** the admin's review loop starts with the 60 s default cadence

### Requirement: Drift threshold is decided in code
Sustained drift SHALL mean that at least M of the player's last N intents are classified as off-role, and no teammate chat request in that window explains them. N and M are configuration and start strict. The admin's model only classifies intents, in one batched call per review. Code decides whether the threshold is met and sends a fixed correction text.

#### Scenario: Sustained drift
- **GIVEN** at least M of the Portal-Nether player's last N intents were classified as farming food, and no teammate asked for food in that window
- **WHEN** the admin reviews the players
- **THEN** the admin whispers the Portal-Nether player a correction, and the run log records the drift classification, the threshold values and the whisper

#### Scenario: Below threshold
- **WHEN** fewer than M of a player's last N intents are off-role
- **THEN** the admin does not whisper that player

### Requirement: Admin does not micromanage
The admin SHALL NOT give step-by-step game instructions, coordinates or strategy beyond restating the player's role and its next step on the team board. It SHALL limit itself to one whisper per player within a cool-down window.

#### Scenario: Cool-down
- **WHEN** the admin has whispered a player within the cool-down window
- **THEN** a further whisper to that player is refused until the window has passed

### Requirement: Admin carries no pre-scouted knowledge
The admin SHALL have no coordinates, routes or structure locations from outside the current run.

#### Scenario: Admin prompt is clean
- **WHEN** the admin's instructions are built for a run
- **THEN** they contain no world coordinates or structure locations
