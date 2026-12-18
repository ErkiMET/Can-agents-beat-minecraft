# Spec Delta

## Purpose

Lets the team improve from run to run by keeping a Self-Improvement Memory (SIM) of recurring problems, the harness edits tried against them, their predicted and observed effects, and where each came from, following arXiv 2611.18856.

## ADDED Requirements

### Requirement: SIM is organized by recurring problem
SIM SHALL store a list of problems. Each problem has an id, a root-cause statement, the run in which it was first diagnosed, and an ordered list of attempts. A new attempt against a known problem cites that problem's id.

#### Scenario: Attempt cites a known problem
- **GIVEN** SIM holds problem P3
- **WHEN** an accepted edit cites P3
- **THEN** the edit is appended as a new attempt under P3, and no new problem is opened

### Requirement: Attempts carry the full record
Each attempt SHALL record:
- the harness edit and its rationale
- the outcomes predicted before the next run
- the outcomes observed after it, split into fixed and missed
- whether the edit was accepted
- provenance: run id, model, role(s) affected and date

#### Scenario: Attempt recorded after a run
- **WHEN** a run that used an accepted edit has finished
- **THEN** that edit's attempt lists which predicted outcomes were observed (fixed) and which were not (missed)

#### Scenario: Run lost to LLM outage is not graded
- **WHEN** a run ends with end reason `llm_unavailable`
- **THEN** the last accepted attempt is not graded against it, and the run is reported as an infrastructure failure

### Requirement: Predictions are written before the run
Each proposed edit SHALL list concrete, checkable predicted outcomes before the run that tests it starts. Each prediction is about something observable in the run log, such as deaths by cause, failed tool calls by error, a ladder step reached or admin drift warnings.

#### Scenario: Unverifiable prediction
- **WHEN** a proposed edit's prediction cannot be checked against the run log, for example "the agent will be smarter"
- **THEN** the edit is rejected before selection

### Requirement: Proposer and Selector agents
Between runs a Proposer agent SHALL read the full SIM, the last run's summary and a cleaned digest of the last run's log. It SHALL propose an edit to the players' harness that either cites an existing problem or opens a new one. A separate Selector agent SHALL then read the same inputs and accept or reject that edit before the next run.

#### Scenario: Optimizer inputs carry no locations
- **GIVEN** the last run's log holds positions, team notes with coordinates and chat about where a fortress is
- **WHEN** the Proposer's and Selector's inputs are built
- **THEN** they contain no positions, coordinates, note text or chat text naming locations, only metrics, refusals, deaths by cause, intents with locations removed and other location-free events

#### Scenario: Accepted edit applied
- **WHEN** the Selector accepts the Proposer's edit
- **THEN** the next run's player harness includes the edit, and SIM records it as an accepted attempt

#### Scenario: Rejected edit
- **WHEN** the Selector rejects the edit
- **THEN** the harness is unchanged, and the run log records the rejection reason

### Requirement: Full SIM is given to the optimizer
The Proposer and Selector SHALL receive the entire SIM without retrieval or truncation. Their instructions SHALL tell them to:
- reuse existing diagnoses when they explain a failure
- revise or replace edits when evidence warrants
- revisit tested directions only on new evidence
- open new problems only when no existing diagnosis fits

#### Scenario: Known problem recurs
- **GIVEN** SIM holds a problem "players drown when idle in water" with an accepted edit that missed its prediction
- **WHEN** the last run shows drowning deaths again
- **THEN** the Proposer cites the existing problem and proposes a revised edit instead of opening a duplicate problem

### Requirement: Harness edits stay within fixed bounds
A harness edit SHALL only change role instructions and add or remove tools within the fixed pool of allowed tools. It SHALL NOT change or turn off the code guards: intent enforcement, role tool checks, command refusal, the chat rate limit, the sender filter and whisper validation. A deterministic validator SHALL reject any edit that goes outside these bounds or contains location knowledge as defined in the player-agents spec.

#### Scenario: Edit adds a forbidden tool
- **WHEN** the Proposer's edit adds `raw_action` to the Portal-Nether's tools
- **THEN** the validator rejects the edit before selection, and the rejection is logged

#### Scenario: Edit carries a location
- **WHEN** the Proposer's edit tells the Portal-Nether player to build the portal "200 blocks west of spawn by the lava lake"
- **THEN** the validator rejects the edit before selection, and the rejection is logged

### Requirement: Players see the harness, not SIM
Player agents SHALL receive only the current evolved harness: their prompt, role instructions and tool filter. They SHALL NOT receive the SIM history.

#### Scenario: Player prompt content
- **WHEN** a player's instructions are built for a run
- **THEN** they include the accepted harness edits and no SIM problems, attempts or verdicts

### Requirement: Failed edits are kept
An accepted edit SHALL stay in SIM even if it regressed or missed its predictions. A later attempt may replace it in the harness, but the record SHALL NOT be deleted.

#### Scenario: Regressing edit replaced
- **WHEN** a later accepted edit replaces an earlier one that increased deaths
- **THEN** both attempts remain in SIM under the same problem, the earlier one with its missed outcomes

### Requirement: SIM can be disabled and snapshotted
A run SHALL be startable with SIM disabled, meaning a base harness with no Proposer or Selector step. Every run SHALL log a snapshot of the SIM and harness it started from.

#### Scenario: Baseline run
- **WHEN** a run is started with SIM disabled
- **THEN** players use the base harness, no Proposer or Selector runs afterwards, and the run log marks the run as a baseline

### Requirement: SIM is persistent and human-readable
SIM SHALL be stored on disk in a machine-readable file that survives between runs, plus a human-readable version for the report.

#### Scenario: Restart between runs
- **WHEN** the whole stack is stopped and restarted
- **THEN** SIM contains every problem and attempt recorded before the restart
