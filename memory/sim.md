# Self-Improvement Memory (SIM)

## P1: Persistent airborne stance bug causing repeated tool failures and wasting action cycles (opened 20261216-191232-661977)

### Attempt 1 — 20261216-191232-661977 (accepted, 2026-12-16, Qwen3.8-Flash-Next-NVFP4)
- **Roles:** Miner-Smith, Portal-Nether
- **Edit:** {"Miner-Smith": {"instructions": "If you are stuck 'airborne' or have a 'no stance' error, DO NOT just navigate or wait. Immediately use collect_block or place_block (without coordinates) or dig the block directly beneath you to force a physical reset of your position. This is more reliable than navigating.", "add_tools": [], "remove_tools": []}, "Portal-Nether": {"instructions": "If you are stuck 'airborne' or have a 'no stance' error, DO NOT just navigate or wait. Immediately use collect_block or place_block (without coordinates) or dig the block directly beneath you to force a physical reset of your position. This is more reliable than navigating.", "add_tools": [], "remove_tools": []}}
- **Rationale:** The log shows a widespread 'stance=airborne' bug affecting Fireboy and WillSmith repeatedly. This causes navigation, collect_block, and other movement-dependent tools to fail with tool_error. Players waste many turns trying to self-escape or relying on teammates. Instructions to immediately attempt a dig/place action when encountering this error, rather than just navigating or waiting, should reduce failed tool calls and time lost.
- **Predicted:** failed_tool_calls.total < 100, deaths.total < 7
- **Fixed:** none
- **Missed:** none
