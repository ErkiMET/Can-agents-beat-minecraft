# Run log schema

Every run writes `runs/<timestamp>/run.jsonl` (dry runs: `<timestamp>-dry-run`). One JSON object per line, append-only. Every record has:

- `ts`: ISO 8601 UTC, millisecond precision
- `type`: one of the types below

Secrets (API key, RCON password, Bearer tokens, `Authorization` headers, credential-like keys) are redacted to `[REDACTED]` before writing. The schema is stable: fields are added, never renamed. A record may omit a field that does not apply. Source: `src/mcteam/log.py` (the type list), spec `openspec/changes/build-minecraft-agent-team/specs/run-logging/spec.md`, design decision 10.

`player` is a bot name (`Fireboy`, `WillSmith`, `Vihreakuula`) and `role` its role (`Portal-Nether`, `Miner-Smith`, `Pearls-Navigator`).

### `run_start`
First record. `model`, `temperature`, `minutes`, `sim_enabled`, `baseline`, `dry_run`, `mine_ai_mcp_commit`, `game_rules` (recipes read from the server jar; 0 means the rule lookup is empty and the run has no rule lines), `roles` (per role: `bot`, `port`, `tools`), `harness` (the harness the run started with), `sim` (SIM snapshot, null when SIM is off).

### `intent`
The one-line intent before each tool call. `player`, `role`, `tool`, `kind` (`action` or `info`), `rationale`, `call_id`. `rationale_truncated: true` when an over-long rationale was cut to 200 characters.

### `stuck`
The failure-streak guard acted on a player. `player`, `role`, `action` (`nudge`: one action refused with a warning; `block`: tools blocked for 5 turns), `blocked` (tool names, empty for a nudge), `failures` (consecutive real failures), `last_error`.

### `tool_call`
`player`, `role`, `tool`, `args`, `call_id`. Links to its `intent` by `call_id`. `requested_block` is present when code swapped the block: the player asked for it, and `args` holds what ran (`stone` for `cobblestone`, design decision 17).

### `tool_result`
`player`, `role`, `tool`, `call_id`, `result`, and `error` when the call failed. Team-note saves also log `tool_result` with `tool` `team_note_save` and `text`. `rules_shown` lists the game-rule lines added to what the model saw (design decision 17); `result` and `error` stay as the game layer returned them.

### `refusal`
A call or message the code guards refused. `player`, `role`, `tool`, `reason`, `detail`. Reasons `impossible_source` (the mob never drops the item) and `tool_tier` (no carried pickaxe can mine the block) come from the game rules. Admin whisper refusals use `agent` `Admin`, `tool` `whisper`, `player`, `reason`, `text`.

### `chat`
Public game chat. `sender`, `text`, `filtered` (true when the sender filter dropped it), `role` of the sender when it is one of the bots. A message dropped by a player's sender filter has `player` (the receiving bot) and `direction` instead of `role`.

### `whisper`
An admin whisper that was sent. `agent` (`Admin`), `player`, `text`. A whisper dropped by a player's sender filter also appears here: `player`, `sender`, `direction`, `text`, `filtered` true.

### `game_event`
Server-side facts. `event` is one of:
- `advancement`: `player`, `advancement`, `kind`
- `death`: `player`, `cause`
- `end_crystals`: `count`

### `ladder`
A ladder step reached, from server-side evidence. `step`, `name`, `player`, `elapsed_s`, `source`.

### `position`
Sampler row from a bot's database. `player`, `dimension`, `x`, `y`, `z`, `yaw`, `health`, `food`. When sampling failed: `player`, `skipped` true, `reason`.

### `explored`
`player`, `dimension`, `chunks`.

### `llm_call`
One model request. `agent`, `attempt`, `retries`, `ok`, `duration_ms` (total wall time including semaphore wait), `queue_wait_ms` (time waiting on the shared concurrency semaphore), `inference_ms` (model request time after acquiring the semaphore), token counts (`input_tokens`, `output_tokens`, `total_tokens`) when the model reports them, `finish_reason` and `response_preview` when `output_tokens <= 5`, `error` on failure.

### `drift`
An admin role-drift check. `player`, `labels`, `off_role_count`, `window_n`, `threshold_m`, `team_request`, `cooldown_active`, `threshold_met`, `triggered`.

### `recovery`
Something failed or was restarted. `player` or `agent`, `reason`, plus one of:
- `action` (`recovery_failed`, `toolset_reconnected`, host restart) with `error` or `data_root`
- `error`: a loop crashed (`player_loop_error`, `admin_loop_error`, `poller_error`)
- `event` `max_llm_calls` with `max_llm_calls`: a turn hit the per-turn model call cap
- `raw_len` and `preview` (secret-redacted single-line preview, `<=200` chars) when `agent` is `Admin` and `reason` is `admin_batch_dropped`

### `sim`
The post-run SIM round. `status` (`accepted`, `rejected`, `invalid` or `error`), `reason`, `graded_run`, `edit` (the proposed edit, when it was valid), `proposal` (raw Proposer reply, when invalid), `dry_run`. `error` alone means the round crashed. Absent when SIM is off or the run ended with `llm_unavailable` or `interrupted`.

### `summary`
Last record. `duration_s`, `end_reason` (`time_box`, `dragon_killed`, `interrupted` or `llm_unavailable`), `sim_enabled`, `baseline`, `ladder` (`max`, `highest_step`, `dragon_beaten`, `steps`, `stats_poll_interval_s`, `unverified_claims`), and counts with `total` plus a breakdown: `deaths` (`by_cause`, `by_player`), `failed_tool_calls` (`by_error`, `by_code` with resolved error codes), `refusals` (`by_reason`), `admin_whispers` (`by_player`), `filtered_messages` (`by_sender`), `disconnects` (`by_player`), `host_restarts` (`by_player`). `llm_usage` is per agent: `requests`, `input_tokens`, `output_tokens`, `total_tokens`, `mean_latency_ms`, `errors`, `retries`. Duration-normalized `rates` holds `deaths_per_hour`, `failed_tool_calls_per_hour`, `refusals_per_hour`, `tool_calls_per_hour`, and `llm_calls_per_hour`. Per-agent `time_budget` holds `llm_time_s`, `llm_time_pct`, `queue_wait_s`, `tool_calls`, `wait_for_action_calls`, `max_llm_calls_hits`, and `still_pct` for each observed player or agent.
