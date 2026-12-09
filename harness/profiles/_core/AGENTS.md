# AGENTS.md ({{PROFILE}} project, managed by harness)
<!-- harness -->

This file is short on purpose. The repo holds the facts; this file tells you where to find them.

## Start of every session
1. `harness status`: which feature is active, and what comes next.
2. Read the last entry of `progress.md`: what the previous session did and left.
3. `make setup` if dependencies changed, then `make check` to confirm you start green.

## While working
- One feature at a time: the `active` one in `feature_list.json`, otherwise the first `not_started`.
- `feature_list.json` and `.harness/` belong to the harness. Do not edit them (hooks block it).
  New work: `harness add "<observable behavior>" --verify "<command that exits 0 when done>"`.
- A feature is done only when `harness verify <id>` exits 0. "Looks done" does not count.
- Never weaken, skip or delete a test to get green. Never `git commit --no-verify`.
- Harness errors say WHAT / WHY / FIX. Do the FIX.
- Human gates (`harness approve …`) are owner-only. When a check says PENDING, stop and report. Never approve your own work.

## End of every session (clean state)
- [ ] `harness check` passes (build + tests + no debug leftovers + valid feature list)
- [ ] `progress.md` has a new entry at the bottom: did / verified / next / blockers
- [ ] Commit. The pre-commit hook rechecks feature states.

## Verbs
| verb  | command      |
|-------|--------------|
| setup | `make setup` |
| dev   | `make dev`   |
| test  | `make test`  |
| check | `make check` |

{{PROFILE_SECTION}}
