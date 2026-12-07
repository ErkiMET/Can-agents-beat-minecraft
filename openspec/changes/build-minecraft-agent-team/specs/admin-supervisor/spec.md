# Spec Delta

## Purpose

Defines the admin agent, a supervisor that watches the players during a run and keeps each of them working within its role by sending private whispers, without ever playing itself.

## ADDED Requirements

### Requirement: Admin is present but cannot play
The admin SHALL have its own bot in the world, in spectator mode, so it can hear public chat but cannot break blocks, pick up items, fight or die.

#### Scenario: Admin bot joins as spectator
- **WHEN** a run starts
- **THEN** the admin bot is in the world in spectator mode before any player agent takes its first action

### Requirement: Read-only observation of players
The admin SHALL observe public chat, the players' logged intents and each player's status. Observing SHALL NOT change any player's state, including that player's unread chat and event feed.

#### Scenario: Chat from outside the team
- **WHEN** a public chat message comes from a sender that is not one of the four player bots
- **THEN** the admin's model does not receive it, and the run log records it as filtered

#### Scenario: Player still sees its events
- **GIVEN** the admin has read a player's recent status
- **WHEN** that player next reads its chat and events
- **THEN** it receives every message and event it has not read yet, none of them consumed by the admin

### Requirement: Whisper is the admin's only action
The admin SHALL be able to act only by whispering a single-line message of at most 256 characters to one named teammate. It SHALL have no other tool that changes the game.

#### Scenario: Valid whisper
- **WHEN** the admin whispers "You are the Gatherer: get back to collecting wood and food, the Smith has tools covered" to the Gatherer's bot
- **THEN** only that player receives the message as a whisper, and the whisper is recorded in the run log

#### Scenario: Whisper to a non-teammate
- **WHEN** the admin tries to whisper to a name that is not one of the four players
- **THEN** the whisper is refused and the refusal is logged

#### Scenario: Command injection
- **WHEN** the admin's whisper text starts with `/` or contains a line break
- **THEN** the whisper is refused and nothing is sent

### Requirement: Role drift is corrected
When a player has spent a sustained period on work outside its role, the admin SHALL whisper that player a correction naming its role and what to do next. A short detour does not count as drift, for example fleeing danger, answering a teammate's request or a shared end-game task.

#### Scenario: Justified detour
- **WHEN** a player leaves its role briefly to flee a hostile mob or to answer a teammate's chat request
- **THEN** the admin does not whisper a correction

### Requirement: Drift threshold is decided in code
Sustained drift SHALL mean that at least M of the player's last N intents are classified as off-role, and no teammate chat request in that window explains them. N and M are configuration. The admin's model classifies intents and writes the correction, but code decides whether the threshold is met.

#### Scenario: Sustained drift
- **GIVEN** at least M of the Portal-Nether player's last N intents were classified as farming food, and no teammate asked for food in that window
- **WHEN** the admin reviews the players
- **THEN** the admin whispers the Portal-Nether player a correction, and the run log records the drift classification, the threshold values and the whisper

#### Scenario: Below threshold
- **WHEN** fewer than M of a player's last N intents are off-role
- **THEN** the admin does not whisper that player

### Requirement: Admin does not micromanage
The admin SHALL NOT give step-by-step game instructions, coordinates or strategy beyond restating the player's role and its immediate role objective. It SHALL limit itself to one whisper per player within a cool-down window.

#### Scenario: Cool-down
- **WHEN** the admin has whispered a player within the cool-down window
- **THEN** a further whisper to that player is refused until the window has passed

### Requirement: Admin carries no pre-scouted knowledge
The admin SHALL have no coordinates, routes or structure locations from outside the current run.

#### Scenario: Admin prompt is clean
- **WHEN** the admin's instructions are built for a run
- **THEN** they contain no world coordinates or structure locations
