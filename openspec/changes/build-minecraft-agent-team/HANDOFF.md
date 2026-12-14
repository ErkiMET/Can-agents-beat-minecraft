# Handoff

Updated 2026-12-14. `main` at `09323d6`, 286 tests pass, `ruff check` clean.

## Done
- Sections 3, 4 and 5 (except 5.7) ticked in `tasks.md`; #44 (launcher, run summary, live view, dry run) and #46 (admin supervisor, task 4.4) merged to `main`.
- Admin: whisper cool-down gated in code, window cleared after each whisper, drift records carry `cooldown_active` and `threshold_met`, dropped label batches log a warning.
- 8.1 verified live (map-leak toolset check).
- 6.1-6.3a merged (#36): SIM store, edit validator, grading, location-free digest. Review fixes (#51) added `SimStore.grade_last_accepted`, atomic save and truncated-log-line tolerance.
- Player-loop follow-ups merged (#50): `state` kept when unwrapping action envelopes, `RESULT_NOT_RETRIEVED` matched on `code` only, `NON_FOREGROUND_TOOLS` shared from `guards.py`. Two ruff errors fixed (#53).
- 6.4-6.6 merged (#56, #57): `optimizer.py` runs a SIM round after every SIM-on run (grade, Proposer, validator, Selector, apply to `memory/harness.json`, `sim` log record). `run_start` snapshots SIM and harness, and `--sim off` is a baseline. Tested with fakes only.
- 9.1-9.3, 9.7 (README "Try it offline", checked on a fresh clone), 5.7 (`docs/run-log.md`, test lists every record type) and the docs part of 2.6 (README server prep, `.env.example` vars) merged.
- Dry run (`run --dry-run --minutes 1`) passes: 7 agents, exit 0, `run.jsonl` with summary.

## Open caveats
- 4.4's live test feeds scripted farming intents to the admin (2-of-3 window, 600 s cool-down). No real player was told to farm. Rerun with one if time allows.
- #50's unwrap fix is tested only against fakes. Check one real `collect_block` response (task 3.5 live verification).
- SIM location regexes reject harmless number lists such as "slots 1, 2, 3". `SimStore.load` raises on a corrupt `sim.json`. `grade_last_accepted` orders runs by run-id string, so ids must sort by time.
- Proposer/Selector prompts have never run on the real model. Invalid JSON or bad predictions are logged as `invalid` and change nothing. Rejected edits are logged but not stored in SIM.
- 9.1-9.3 ticked (code and tests verified). 9.5 supervisor is tested, but its in-game kick check is still open. `ty check` shows 4 old errors in `check_lehmus.py` and its test.
- The admin trusts the model's `team_request` flag. Decision 7 suggests a code-side chat check. Not built.

## Next
All code-only tasks are done. What is left needs VPN, server and Java:
- 2.6: run `prepare-world` on a clean checkout (needs `ACCEPT_MINECRAFT_EULA=true` and an `RCON_PASSWORD`), then tick.
- 9.5: in-game kick check (kick one bot over RCON, only that player pauses and resumes).
- 7.2-7.3: smoke runs (10 min, SIM off, 7 agents), CPU/RAM, player count decision.
- 7.4-7.6: tuning, experiment series, report inputs. First runs on the real model also test the Proposer/Selector prompts.
- 8.2-8.4, 8.6 are won't-do-unless-time.
