# Handoff

Updated 2026-12-16. `main` at `0b0050e`. Tests and lint not re-run for this update (last recorded 2026-12-15: 286 pass, `ruff check` clean).

## Done
- Sections 3, 4 and 5 (except 5.7) ticked in `tasks.md`; #44 (launcher, run summary, live view, dry run) and #46 (admin supervisor, task 4.4) merged to `main`.
- Admin: whisper cool-down gated in code, window cleared after each whisper, drift records carry `cooldown_active` and `threshold_met`, dropped label batches log a warning.
- 8.1 verified live (map-leak toolset check).
- 6.1-6.3a merged (#36): SIM store, edit validator, grading, location-free digest. Review fixes (#51) added `SimStore.grade_last_accepted`, atomic save and truncated-log-line tolerance.
- Player-loop follow-ups merged (#50): `state` kept when unwrapping action envelopes, `RESULT_NOT_RETRIEVED` matched on `code` only, `NON_FOREGROUND_TOOLS` shared from `guards.py`. Two ruff errors fixed (#53).
- 6.4-6.6 merged (#56, #57): `optimizer.py` runs a SIM round after every SIM-on run (grade, Proposer, validator, Selector, apply to `memory/harness.json`, `sim` log record). `run_start` snapshots SIM and harness, and `--sim off` is a baseline. Tested with fakes only.
- 9.1-9.3, 9.7 (README "Try it offline", checked on a fresh clone), 5.7 (`docs/run-log.md`, test lists every record type) and 2.6 (README server prep, `.env.example` vars; `prepare-world` verified on a fresh clone, #64) merged.
- 9.5 merged (#66): `scripts/check_supervisor.py` kicks one bot over RCON on a live server and checks that only it pauses and resumes (no Lehmus needed).
- Dry run (`run --dry-run --minutes 1`) passes: 7 agents, exit 0, `run.jsonl` with summary.

## First full run: what to check
Run `20261216-191232-661977`: 30 min, SIM on, real model, 4 players. Ran to the time box. Ladder highest step 8, but only steps 1 (stone tools) and 8 (ender pearls) have a record. 7 deaths, 117 failed tool calls, 21 refusals, about 14.3M tokens, no model errors. Roughly in priority order:

1. **Iron chain never started.** No `smelt_item` call in the run, so no iron, bucket or flint and steel. Only Miner-Smith has the tool (`roles.py:18`), but Portal-Nether is told to make flint and steel. Fireboy concluded in chat that nobody could smelt: `team_list()` gives only bot = role. Decide: tool access or prompt (design decision 3).
   - **Fixed, not yet seen live:** Portal-Nether now has `smelt_item` (design decision 3).
2. **Bots stuck "airborne".** In tool results 23 times for WillSmith, 11 for Fireboy; this kept the only smelter out of play. The first case for each was 16+ blocks from any teammate, so bot overlap did not start it, though chat shows bots on top of each other later. Also involves trees. Cause unknown.
3. **SIM grading ignores run length.** `grade_attempt` (`sim.py:130`) compares raw totals. The accepted edit predicts `failed_tool_calls.total < 100` and `deaths.total < 7` from a 30-min run, but the next run is 60 min. Keep run length fixed in the 7.5 series, or predict rates.
4. **Admin reviews dropped.** 8 dropped as unparseable label batches (19 Admin requests). `launcher.py:271` logs only the length, so the cause is unknown: log the raw text.
5. **Error summary too coarse.** 109 of 117 failures are `tool_error` in `failed_tool_calls.by_error`. The results hold real codes (`NAVIGATION_STOPPED`, `NO_REACHABLE_MATCHING_TARGETS`, `COLLECT_TARGET_MISMATCH`, `PLACE_FAILED`). Add a field; don't rename.
6. **Turn cap hit 58 times** (`recovery` records, `max_llm_calls=6`): WillSmith 18, Fireboy 15, Vihreakuula 14, Gunther 11. Check what those turns spend calls on. ADK also prints a traceback for each, which buries real errors in the console.
7. **Smaller:**
   - 16 rationales over 200 characters.
   - Argument validation errors: `collect_block` with coordinates and `count` > 1, `pick_up_items` with `count`.
   - `navigate` failures where the bot ends about 1 block away with range 1.
   - 2 `out_of_role` calls (`read_recent_events`, `check_pending_foreground_actions`).
   - 1 host stopped on a missing heartbeat (check CPU load, 7.3).

## Incomplete second run
`20261216-195346-140693`: planned 60 min, SIM on, with the harness edited by the run above. Stopped after about 34 min because the machine ran low on memory (not a code failure). No summary record and no SIM round, so the accepted edit is still ungraded. Only ladder record: step 1 (Fireboy, 29 min). Don't count it in comparisons. Check free memory before long runs (7.3). `memory/harness.json`, `sim.json` and `sim.md` hold the first run's changes, uncommitted.

## Failed 30-min re-run attempts (host startup)
Two consecutive attempts to re-run `uv run python -m mcteam run --minutes 30` failed during `HostManager.start()` (`runtime.py:312-332`) before any run started (no `run.jsonl` written; only `bot-data/host-incidents/`):
- `20261216-213426-642716` (1m3s): `Gunther` (port 25575) hit `RUNTIME_UNRESPONSIVE` (`Runtime event-loop heartbeat absent for 5077 ms`), its `mine-ai-mcp` supervisor stopped the runtime, and `_start_and_wait` raised `Host for bot 'Gunther' on port 25575 failed health check`.
- `20261216-213614-546862` (1m29s): `Gunther`, `WillSmith`, and `Fireboy` all became ready (~9–12 s each), then `Vihreakuula` (port 25578) hit `RUNTIME_UNRESPONSIVE` (`5095 ms`) and aborted the whole run.

In both incidents the supervisor's 5 s heartbeat watchdog fired during cold start (`activity: null`, `pending: []`) and killed that host permanently; `_start_and_wait` has no retry, so one startup stall aborts all 4 bots. Same class of missing-heartbeat failure as item 7 above.

**Since then:** `_start_and_wait` retries 3 times (unit-tested only). This is a workaround. The likely cause is low free RAM: about 2.6 of 16 GB free with Firefox, WoW and Discord open (checked later, not during the runs). The same failure also shows in the 0-byte `run.jsonl` runs of 14-16 Dec.

Next run: close other programs; look for `start attempt N/3` on stderr and for Fireboy smelting iron; save process memory every 30 s (7.3).

`HostManager.stop()` also ends a retry in progress. The same change covers items 3-5 above (rate metrics, Admin reply parsing, `by_code`); tested offline only.

## Open caveats
- 4.4's live test used scripted farming intents. The full run had one real whisper (drift labels: 147 in role, 33 detour, 32 off role); whether it changed behavior is unchecked.
- #50's unwrap fix is tested only against fakes. The run log now has real `collect_block` responses to check it against (task 3.5).
- SIM location regexes reject harmless number lists such as "slots 1, 2, 3". `SimStore.load` raises on a corrupt `sim.json`. `grade_last_accepted` orders runs by run-id string, so ids must sort by time.
- Proposer/Selector have run once on the real model (edit accepted). Grading of a real prediction is not yet observed.
- 9.5 verified live: recovery was a host restart (no rejoin within the 30 s grace), logged as reason `leave`. `ty check` showed 4 old errors in `check_lehmus.py` and its test.
- The admin trusts the model's `team_request` flag. Decision 7 suggests a code-side chat check. Not built.

## Next
All code-only tasks are done. What is left needs VPN, server and Java:
- 7.2-7.3: smoke runs (10 min, SIM off, 7 agents), CPU/RAM, player count decision. The 30-min SIM-on run above does not satisfy 7.2 as written.
- 7.4-7.6: tuning, experiment series, report inputs.
- 8.2-8.4, 8.6 are won't-do-unless-time.
