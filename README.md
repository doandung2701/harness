# harness

A closed loop around a coding agent, so "done" means verified, not claimed.
Built from the [Learn Harness Engineering](https://walkinglabs.github.io/learn-harness-engineering/en/) course.
The run loop is a fixed graph (maker → verify → gate → checker → commit | rollback), in the spirit of GraphARC.

## Install
    uv tool install .          # or: pipx install .

## Profiles
| profile  | for                         | gate (`make check`)                                      |
|----------|-----------------------------|----------------------------------------------------------|
| `app`    | iOS / Android / web apps    | xcodebuild test, gradlew testDebugUnitTest + assembleDebug, npm test/build (each only if its dir exists) |
| `video`  | content video studios (tiktok-studio shape: Node/TS engine + `channels/` + `projects/<channel>/<episode>`) | engine: build + lint + tests. Episodes: `.harness/tools/check_episode.py` per stage |
| `roblox` | Roblox games (Rojo)         | selene + StyLua + Lune specs + `rojo build`              |

## Quickstart
    harness init --profile video      # scaffold + doctor (shows each missing tool with its fix)
    make setup && make check
    harness verify F01                # smoke feature: the gate passes
    harness add "<observable behavior>" --verify "<command that exits 0 when done>"
    git add -A && git commit -m "harness init"
    harness run --budget 2            # maker -> verify -> gate -> independent checker -> commit | rollback
    harness replay                    # trace of the last run

## Agents and models: spend tokens where they buy quality
Works with `claude`, `codex`, `agy` (Antigravity) and `cursor-agent`, or any CLI you add under `run.agents` in `.harness/config.json`.

    harness agents --probe     # which CLIs work right now (catches quota / login problems)
    harness add "..." --verify "..." --tier easy|normal|hard
    harness run --budget 2 --budget-tokens 500000
    harness usage              # calls, tokens, $ and pass% per agent:model, role and tier

- **Builder ladder** (`run.routing.maker`): rung 0 cheap, rung 1 mid, rung 2 strongest. A feature starts at its tier's rung
  (easy 0, normal 1, hard 2), and each failed attempt climbs one rung. Cheap-first is safe because the verification command
  and the clean-state gate are deterministic and free, so a cheap model's mistakes get caught before any LLM review.
- **Each rung lists interchangeable candidates.** When a model hits its limit, the harness keeps the model and switches CLI first (claude `sonnet` → agy `claude-sonnet-5-5-medium`), then moves one step stronger, same CLI first (haiku → sonnet → opus), and never drops to a weaker model. A login or API-key error takes the whole CLI out for the run. The model lines live in `run.equivalents`, and only after they run out does the rung's next candidate take over.
- **Reviewer** (`run.routing.checker`): cheap, always from a **different model family** than the builder, and it gets the diff inline
  (harness files excluded), so it doesn't spend turns exploring. It fails only for real defects. A reviewer that returns no verdict is replaced, and the builder isn't blamed.
- **Any agent, same guardrails:** harness-owned files are snapshotted around every call and reverted if touched. That covers CLIs without Claude Code hooks too.
- **Tuning from data:** `harness usage` shows where cheap models pass (keep them) and where they burn tokens failing (raise that tier's start rung or reorder the rung).
- Templates set tiers per task. For video episodes, the script stage is `normal` (creative work, so start on a strong model), and media/voices/render are `easy` (running tools).

## Monitor: every run and session on this machine, live
    harness monitor              # http://127.0.0.1:7777, opens your browser (--port, --no-open)
    harness monitor --json       # the same state once, for scripts

- **Running now:** project, feature, current step (builder / verification / gate / reviewer), agent:model and rung, attempt N of M, live timer, token budget meter, step timeline.
- **Last 24 h:** KPIs (tokens, known $, builder pass rate, features passed/blocked/awaiting owner), tokens per hour (builder vs reviewer),
  tokens by agent:model, a performance table (pass %, tokens/call, avg time) to tune routing, recent runs with per-step detail, and session events
  (guard blocks and end-of-session checks from interactive Claude Code sessions).
- Telemetry goes to `~/.harness/runs/*.jsonl` and `~/.harness/events.jsonl` (`HARNESS_HOME` to move it). Writes never fail a run.
  A run whose process died shows as **Crashed**. The server binds to 127.0.0.1 only.

## Video studios: episodes are features
    harness add --template episode --set ep=projects/<channel>/<episode>   # 4 features: script, media, voices, render
    python3 .harness/tools/check_episode.py <ep> --stage render             # what each one verifies
    harness approve "<ep>#storyboard"                                       # OWNER ONLY (agents are blocked)

- Rules layer: `.harness/checks/_default.json`, then `kind-<kind>.json`, then `channels/<id>/channel.json` `length.long`, then `.harness/checks/<channel>.json`.
  Per-channel examples (life-before, the-kid-was-right) are in `examples/tiktok-studio/checks/`.
- Checks: script (sources, pauses, word counts), every shot drawn plus storyboard, voice clips per language,
  deliverables per language (size, fps, duration window, integrated LUFS, dub length = EN video ±50 ms, SRT order, covers).
  Extra commands per stage (e.g. a whisper pass) go in `commands.<stage>`, with `{ep}` as the episode path.
- Exit 3 = everything passes except an owner gate. `harness run` then commits the work and stops (no retries, no rollback).
- Episodes are usually gitignored. Rollback never touches them, and the reviewer reads the folder directly.

## What is enforced
- `feature_list.json` states only move to `passing` through `harness verify`, and never move back (pre-commit hook).
- The agent can't edit `feature_list.json` or `.harness/` (Claude Code PreToolUse hook), can't `--no-verify`.
- The agent can't end a session with failing build/tests or debug leftovers (Stop hook runs `harness check`).
- `harness run`: the maker never grades itself. A fresh read-only reviewer session must say `VERDICT: PASS`.
  Failed attempts get the failure as feedback. After N attempts the run rolls back to the start commit and marks the feature `blocked`.
  Every step goes to `.harness/trace.jsonl`, and every outcome to `progress.md`.

## Files it creates
`AGENTS.md` (+ `CLAUDE.md` importing it), `feature_list.json`, `progress.md`, `Makefile`, `.harness/config.json`,
`.claude/settings.json` (hooks), `.git/hooks/pre-commit`, plus profile starter files. Existing files are never overwritten without `--force`.

## Limits
- The guard is a string heuristic for shell commands. The pre-commit hook is the real backstop.
- Roblox: Studio-only behavior (physics, UI, DataStores) is not covered by `make check`.
- App: iOS uses `ios/*.xcodeproj`. With CocoaPods workspaces, pass `IOS_SCHEME`/edit the test line.
- One feature at a time, sequentially. No parallel worktrees yet.

## Develop
    python3 -m unittest discover -s tests -v
