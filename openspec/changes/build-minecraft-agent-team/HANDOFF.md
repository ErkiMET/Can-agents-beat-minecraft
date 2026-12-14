# Handoff

Updated 2026-12-14. `main` at `7c6eead`, 275 tests pass, `ruff check` clean.

## Done
- Sections 3, 4 and 5 (except 5.7) ticked in `tasks.md`; #44 (launcher, run summary, live view, dry run) and #46 (admin supervisor, task 4.4) merged to `main`.
- Admin: whisper cool-down gated in code, window cleared after each whisper, drift records carry `cooldown_active` and `threshold_met`, dropped label batches log a warning.
- 8.1 verified live (map-leak toolset check).
- 6.1-6.3a merged (#36): SIM store, edit validator, grading, location-free digest. Review fixes (#51) added `SimStore.grade_last_accepted`, atomic save and truncated-log-line tolerance.
- Player-loop follow-ups merged (#50): `state` kept when unwrapping action envelopes, `RESULT_NOT_RETRIEVED` matched on `code` only, `NON_FOREGROUND_TOOLS` shared from `guards.py`. Two ruff errors fixed (#53).

## Open caveats
- 4.4's live test feeds scripted farming intents to the admin (2-of-3 window, 600 s cool-down). No real player was told to farm. Rerun with one if time allows.
- #50's unwrap fix is tested only against fakes. Check one real `collect_block` response (task 3.5 live verification).
- SIM location regexes reject harmless number lists such as "slots 1, 2, 3". `SimStore.load` raises on a corrupt `sim.json`. `grade_last_accepted` orders runs by run-id string, so ids must sort by time.
- The admin trusts the model's `team_request` flag. Decision 7 suggests a code-side chat check. Not built.

## Next
- 9.x: bounded prompt, death notices, LLM semaphore and retry, host supervisor, README offline commands.
- 6.4-6.6: Proposer, Selector, `--sim off` (store, validator, grading and digest are done).
- 2.6 and 5.7: README server prep, `docs/run-log.md`.
- 7.x: smoke runs, tuning, experiment series.
- 8.2-8.4, 8.6 are won't-do-unless-time.
