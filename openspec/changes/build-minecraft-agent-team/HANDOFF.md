# Handoff

Updated 2026-12-14. `main` at `ac5a153`, 247 tests pass.

## Done
- Sections 3, 4 and 5 (except 5.7) ticked in `tasks.md`; #44 (launcher, run summary, live view, dry run) and #46 (admin supervisor, task 4.4) merged to `main`.
- Admin: whisper cool-down gated in code, window cleared after each whisper, drift records carry `cooldown_active` and `threshold_met`, dropped label batches log a warning.
- 8.1 verified live (map-leak toolset check).

## Open caveats
- 4.4's live test feeds scripted farming intents to the admin (2-of-3 window, 600 s cool-down). No real player was told to farm. Rerun with one if time allows.
- The admin trusts the model's `team_request` flag. Decision 7 suggests a code-side chat check. Not built.

## Next
- 9.x: bounded prompt, death notices, LLM semaphore and retry, host supervisor, README offline commands.
- 6.x: SIM store, validator, grading, Proposer, Selector, `--sim off`.
- 2.6 and 5.7: README server prep, `docs/run-log.md`.
- 7.x: smoke runs, tuning, experiment series.
- 8.2-8.4, 8.6 are won't-do-unless-time.
