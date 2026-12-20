# harness

A closed loop around coding agents, so **"done" means verified, not claimed**.

Built from the [Learn Harness Engineering](https://walkinglabs.github.io/learn-harness-engineering/en/) course and the
[Agent Engineering / Agent Workbench](https://aiengineeringfromscratch.com/learn/agent-engineering) curriculum.
The run loop is a fixed graph in the spirit of GraphARC:
`maker → verify → gate → independent checker → commit | rollback`.

---

## 1. Why we need it

Coding agents fail in predictable, repeatable ways even when the model is strong:

| Problem | What goes wrong | How harness fixes it |
|---|---|---|
| **Claimed done ≠ done** | The agent says "implemented" after a superficial edit; nothing proved it works | Every feature has an executable **verification command**; only `harness verify` can set `passing` |
| **Self-grading** | The same agent writes the code and blesses it | The **maker never grades itself**: a fresh, read-only reviewer from a **different model family** must say `VERDICT: PASS` |
| **Silent damage** | An agent edits `feature_list.json`, `.harness/`, hooks, or dips into secrets | Guard + policy + owned-file snapshot/revert + pre-commit, for every CLI |
| **Runaway scope** | One feature touches 30 unrelated files | Per-feature **scope contract** (`allowed_files` / `forbidden_files`) checked at guard, gate, and run |
| **State lost between sessions** | The next session re-discovers the repo and repeats old mistakes | Repo IS the system of record: `feature_list.json`, `progress.md`, `.harness/memory/lessons.md`, `.harness/handoff.json`, `.harness/kb/` |
| **Bad work survives failure** | Half-finished attempts pile up into a broken tree | Each failed attempt is fed back as failure context; after N attempts the tree is **rolled back** and the feature marked `blocked` |
| **Token waste** | A frontier model is used for trivial work, or a cheap model burns tokens failing | **Builder ladder**: cheap-first, escalate one rung per failure, switch CLI on quota, never drop model quality; `harness usage` tunes from data |
| **Opaque runs** | You cannot see what the agent did, how much it cost, or where it got stuck | One trace per run (`.harness/trace.jsonl`), structured feedback record, OTel spans, live monitor UI |
| **Prompt injection** | Files/web/tool output tell the agent to skip checks or leak secrets | Maker/reviewer prompts treat all content as **untrusted data**; policy denies risky commands; secrets redacted from logs |
| **Knowledge evaporates** | Decisions, runbooks, and patterns live only in chat | Per-repo **knowledge base** with lifecycle, lint, and a generated router |
| **No isolation or parallelism** | Parallel agents overwrite each other; runs need a clean handoff | Throwaway **git worktrees** per feature, merge + re-verify on main; resumable sessions; generated handoff packet |
| **Nothing improves over time** | The same correction is given every session | Corrections become durable **lessons**, KB entries, scope contracts, or gate rules |

The core idea: **deterministic checks go first** (free, fast, no LLM), then a cheap independent reviewer checks honesty
only, then a human owner signs off what only a human can judge. It works with `claude`, `codex`, `agy` (Antigravity),
`cursor-agent`, `grok`, or any CLI you add under `run.agents`.

---

## 2. High-level design

```
                       ┌──────────────────────────── harness ─────────────────────────────┐
                       │                                                                  │
  feature_list.json ──▶│  pick feature (tier) ─▶ maker ladder ─▶ verify cmd ─▶ gate ─▶ reviewer │──▶ commit (passing)
        ▲              │                          │  cheap→strong    │ log      │ checks    │  ▲
        │              │                          │  CLI fallback    │          │ scope     │  │
        │              │                          └── fail feedback ◀─┴──────────┴───────────┘  │
        │              │                                       │ no attempts left                │
        │              │                                       ▼                                  │
        │              │                              rollback to start commit ─▶ blocked ────────┘
        │              └──────────────────────────────────────────────────────────────────┘
        │
  only `harness verify` writes `passing`; pre-commit rejects manual edits / regressions
```

### Workbench surfaces (the seven things reliable agents need)

| Surface | Files / mechanisms |
|---|---|
| **Instructions** | `AGENTS.md` (short router), `CLAUDE.md` → imports it |
| **State** | `feature_list.json` (single source of truth), `.harness/run_state.json`, git commits, `.harness/trace.jsonl` |
| **Scope** | `allowed_files` / `forbidden_files` per feature; guard + gate checks |
| **Feedback** | verification logs, `.harness/feedback_record.jsonl` (redacted, timed, rotated), `.harness/logs/` |
| **Verification** | per-feature verify command, clean-state gate (`make check` + extra checks + debug scan + scope + quality) |
| **Review** | read-only checker process from another model family, `.harness/review_report.json` |
| **Handoff** | `progress.md`, `.harness/handoff.json` / `handoff.md`, `.harness/memory/lessons.md`, `.harness/kb/` |

### Guardrail layers (defense in depth)

```
1. Prompt rules (AGENTS.md, maker/checker prompts, untrusted-content rule)
2. Claude Code PreToolUse guard  ── owned files, policy, scope, secrets, approve/kb delete
3. Harness-owned snapshot/revert ── every agent call, all CLIs (.harness, feature_list, settings, pre-commit)
4. Deterministic verify command  ── the only path to `passing`
5. Clean-state gate (`harness check`) ── build/tests, debug leftovers, scope, scratch files, detached HEAD, kb
6. Independent reviewer          ── read-only, different model family, sees diff + verify output
7. git pre-commit hook           ── passing irreversibility, recorded verification, quality checks
8. Owner gates                   ── approvals (`approve`, `approve plan`) blocked for agents
9. Policy & isolation            ── `.harness/policy.json`, optional `run.sandbox`, worktree isolation
10. Redaction & audit            ── secrets stripped from logs/feedback, trace + OTel spans, monitor events
```

---

## 3. Detail design

### 3.1 Modules (this repository)

| File | Responsibility |
|---|---|
| `harness/cli.py` | All commands, the run loop, guard/pre-commit hooks, spec/eval/ci/mcp, monitor launch |
| `harness/agents.py` | Agent CLI adapters (`claude`, `codex`, `agy`, `cursor`, `grok`), output parsing, session ids, routing ladder + equivalents, sandbox prefix |
| `harness/connect.py` | Chat integrations: hook payload adapters and config files for Claude Code, Codex, Antigravity, Cursor |
| `harness/workbench.py` | Scope matching, redaction, structured feedback + rotation, clean-state checks, handoff generator, lessons, OTel spans, spec validation, review parsing, webhook |
| `harness/kb.py` | Per-repo knowledge base: entries, lifecycle, generated index, search, lint |
| `harness/monitor.py` | Telemetry collector, dashboard server, `/api/state` |
| `harness/monitor.html` | Live dashboard (runs, graphs, KPIs, sessions, events) |
| `harness/templates/` | AGENTS.md, progress.md and Makefile written by `harness init` |
| `tests/test_harness.py` | End-to-end tests driving the real CLI against temp git repos |

### 3.2 The `harness run` loop, step by step

1. **Preconditions**: git repo has a commit, working tree is clean (unless `--resume` restores state), no unapproved spec features.
2. **Pick feature**: explicit `--feature`, else the active one, else the first `not_started`.
3. **Tier → start rung**: `easy=0`, `normal=1`, `hard=2`; failed attempt climbs one rung.
4. **Maker call**: routed through the ladder. Candidates are interchangeable; on quota/login the same model is sought on
   another CLI, then one step stronger; auth errors take the whole CLI out for the run. Session id is saved and reused
   on retries of the same `agent:model`. A snapshot of harness-owned files is taken before the call.
5. **Tamper check**: owned files modified by any CLI are reverted; attempt fails with feedback.
6. **Scope check**: changed files must satisfy the feature's `allowed_files` / `forbidden_files`.
7. **Verify**: run the feature's verification command with feedback capture; exit 0 required (exit 3 = owner gate).
8. **Clean-state gate**: `commands.check` + `commands.extra_checks`, debug pattern scan on added lines, feature-list
   validity, active scope, scratch files, detached HEAD, KB lint.
9. **Independent review**: read-only checker from another model family receives the diff inline and the verify output.
   No verdict ⇒ reviewer replaced (builder not blamed). Report saved to `.harness/review_report.json`.
10. **Finish**:
    - PASS → `harness verify`-recorded `passing`, progress entry, handoff written, commit.
    - Awaiting owner (exit 3) → commit work, mark `blocked` with owner instructions, stop.
    - Exhausted attempts/budget → `git reset --hard` + `git clean -fd` to the start commit, mark `blocked`, record a
      lesson, write progress + handoff, commit the blocked record.
11. Telemetry: every step goes to `.harness/trace.jsonl`, `~/.harness/runs/<run>.jsonl`, and OTel spans to
    `.harness/logs/otel.jsonl`. Optional webhook summary.

### 3.3 Feature record and scope contract

`feature_list.json`:

```json
{
  "features": [
    {
      "id": "F02",
      "behavior": "User can export a render as MP4",
      "verification": "npm test -- export",
      "state": "not_started | active | blocked | passing",
      "evidence": {"log": ".harness/logs/F02-....log", "at": "..."},
      "tier": "easy | normal | hard",
      "allowed_files": ["src/export/**"],
      "forbidden_files": ["src/generated/**"],
      "plan": "T1",
      "approved": true,
      "note": "reason when blocked"
    }
  ]
}
```

- `passing` is irreversible: pre-commit rejects `passing → anything` and rejects changing the verification command of a
  passing feature.
- A feature moves to `passing` only when `verified.jsonl` has a matching `(id, verification)` record.
- Scope rules: `forbidden_files` always blocks; `allowed_files` (when set) blocks anything outside it. Harness-owned
  paths (`feature_list.json`, `.harness/`, `progress.md`) are excluded from the diff.

### 3.4 Spec / plan gate

`harness spec --file spec.json` accepts:

```json
{
  "frame": {
    "goal": "observable outcome",
    "facts": ["README.md:12 explains the layout"],
    "allowed_paths": ["src/**"],
    "forbidden_paths": ["src/generated/**"],
    "acceptance": "test -f out/file",
    "unknowns": []
  },
  "plan": [
    {"id": "T1", "change": "what changes", "evidence": "file:line", "deps": [], "proof": "test -f out/file"}
  ]
}
```

Validation rejects missing fields, duplicate ids, unknown deps, dependency cycles, and allowed/forbidden overlap.
Each ordered plan item becomes a feature with `approved: false` and inherits the frame's scope. `harness run` refuses
until the owner runs `harness approve plan`. `harness plan` shows the stored frame + ordered plan.

### 3.5 Routing, models and sessions

- `run.routing.maker` = list of rungs; each rung = list of interchangeable candidates `{agent, model}`.
- `run.equivalents` maps the same model across CLIs and to stronger models (never weaker).
- `family(agent, model)` determines vendor (`anthropic`, `openai`, `google`) so the checker avoids the maker's family.
- Reviewers get the diff inline (cap `run.review_diff_chars`, default 30000) and do not run commands; they may open
  files to confirm content.
- Session ids are parsed from Claude/Codex output; adapters with `resume_args` receive `--resume <id>` on retry.
- `harness run --resume` restores the saved feature/attempt/sessions from `.harness/run_state.json` and resets the
  tree to the saved start commit before retrying.
- `run.sandbox` wraps all agent argv with a command prefix (you supply e.g. `bwrap ...` or `sandbox-exec ...`).

### 3.6 Parallel isolation

`harness run --parallel N --max-features M`:

1. Creates a branch + git worktree per feature under `.harness/worktrees/<fid>` at the start commit.
2. Runs a full `harness run --feature <fid>` inside each worktree.
3. On success, applies the worktree diff (excluding `feature_list.json`, `.harness/`, `progress.md`) onto main,
   re-runs `harness verify` on the merged tree, then commits.
4. On conflict or failed merge verify: reset main to start, mark the feature `blocked`.
5. Removes worktrees and temporary branches.

Parallel features must touch disjoint files; overlapping patches fail as merge conflicts.

### 3.7 Knowledge base design (`.harness/kb/`)

```
.harness/kb/
├── index.md              # generated router (do not edit by hand; run `harness kb index`)
├── decisions/<id>.md     # why choices were made (ADRs)
├── patterns/<id>.md      # reusable implementation patterns
├── runbooks/<id>.md      # repeatable operational procedures
└── facts/<id>.md         # stable repo facts (layout, contracts, commands)
```

Entry format:

```markdown
---
id: render-pipeline-layout
title: Render pipeline layout
type: pattern
tags: [render, video]
status: active
owner: me
created: 2026-12-17
updated: 2026-12-17
source: src/render/index.ts:40
expires: 2027-03-01
---

One idea per entry. Link related entries with [[other-entry-id]].
```

- **Lifecycle**: `active → stale → archived`. `harness kb delete <id>` soft-archives; `--purge` removes the file
  (agents are blocked from deleting).
- **Best practices enforced**: one idea per file, stable slug id, required frontmatter, type folder matches type,
  filename matches id, cross-links resolve, expiry reviews, index freshness (`harness kb lint`; errors block the gate,
  warnings advise).
- **Agent integration**: maker prompts include active-entry titles and point at `.harness/kb/index.md`; direct edits to
  `.harness/kb/` are blocked — agents use `harness kb add/update`.

### 3.8 Telemetry, feedback and handoff files

| File | Content |
|---|---|
| `.harness/config.json` | commands, debug patterns, run settings, agents, routing, equivalents, sandbox, webhook |
| `.harness/policy.json` | declarative deny commands/paths/read-paths (merged with defaults) |
| `feature_list.json` | features, states, evidence, tiers, scope contracts |
| `progress.md` | append-only human-readable session log |
| `.harness/trace.jsonl` | every run step: run, feature, attempt, step, ok, agent, model, rung, tokens, cost, seconds |
| `.harness/verified.jsonl` | verification records backing `passing` (pre-commit checks this) |
| `.harness/feedback_record.jsonl` | structured command feedback: stdout/stderr tails, exit code, duration, redaction; rotates at 1 MB |
| `.harness/logs/*.log` | full verify/gate logs (redacted) + `otel.jsonl` |
| `.harness/review_report.json` | last reviewer verdict, optional rubric scores/findings, model, attempt |
| `.harness/handoff.json` / `.harness/handoff.md` | generated packet: summary, changed files, commands, failed attempts, risks, next action, verdict pointer |
| `.harness/run_state.json` | crash/resume state: feature, attempt, start commit, sessions (gitignored) |
| `.harness/clean_state.json` | last clean-state gate result with blocking list (gitignored) |
| `.harness/memory/lessons.md` | append-only lessons from failed runs / `harness learn`, injected into maker prompts |
| `.harness/approvals.jsonl` | owner approvals and plan approvals (gitignored) |
| `.harness/evals.json` | optional golden eval tasks for `harness eval` |
| `~/.harness/runs/*.jsonl`, `events.jsonl`, `sessions/*.json` | machine-wide telemetry for the monitor (never fails a run) |

### 3.9 Agents and config reference

`run.agents.<name>` fields: `parse` (`claude|codex|agy|generic`), `cmd`, `model_args`, `resume_args`, `maker_args`,
`checker_args`, `tail`. Prompts substitute `{prompt}`, `{model}`, `{session}`.

`run` settings: `max_attempts`, `timeout_s`, `budget_usd`, `budget_tokens`, `default_tier`, `review_diff_chars`,
`sandbox`, `webhook_url`, `agents`, `routing`, `equivalents`.

`commands`: `setup`, `dev`, `test`, `check`, optional `extra_checks: [...]` (multi-signal gate).

---

## 4. Folder structure, do's and don'ts

### 4.1 This repository

```
harness/
├── README.md
├── pyproject.toml
├── harness/
│   ├── cli.py            # commands, run loop, hooks
│   ├── agents.py         # CLI adapters, parsing, routing
│   ├── connect.py        # chat tool hooks + config files
│   ├── workbench.py      # scope/feedback/handoff/otel/spec/review helpers
│   ├── kb.py             # knowledge base
│   ├── monitor.py        # dashboard server
│   ├── monitor.html      # dashboard UI
│   └── templates/        # AGENTS.md, progress.md, Makefile written by `harness init`
└── tests/test_harness.py
```

| Folder | Do | Don't |
|---|---|---|
| `harness/` | Keep modules focused; add a test for logic branches | Don't store generated `.harness` state in the package |
| `harness/templates/` | Keep AGENTS.md short (router); put invariants in the gate/hooks | Don't write long prose instructions that cannot be checked |
| `tests/` | Drive the real CLI in temp git repos; isolate `HARNESS_HOME` | Don't depend on network or the user's real `~/.claude` |

### 4.2 A project after `harness init` (plus later artifacts)

```
my-project/
├── AGENTS.md                 # short rules router (start-of-session, while working, end-of-session)
├── CLAUDE.md                 # imports @AGENTS.md
├── Makefile                  # setup / dev / test / check verbs
├── progress.md               # append-only session log
├── feature_list.json         # single source of truth for features (harness-owned)
├── .claude/
│   └── settings.json         # PreToolUse guard, Stop check
├── .harness/                 # harness-owned (guard blocks direct agent edits)
│   ├── config.json           # agents, routing, commands, run settings
│   ├── policy.json           # deny commands/paths/read-paths
│   ├── VERSION
│   ├── approvals.jsonl       # owner sign-offs (gitignored)
│   ├── clean_state.json      # last gate result (gitignored)
│   ├── run_state.json        # resume state (gitignored)
│   ├── feedback_record.jsonl # structured command feedback
│   ├── trace.jsonl           # run trace
│   ├── verified.jsonl        # verification records
│   ├── review_report.json    # last reviewer report
│   ├── handoff.json/.md      # generated handoff packet
│   ├── memory/lessons.md     # durable lessons
│   ├── kb/                   # knowledge base (index.md, decisions/, patterns/, runbooks/, facts/)
│   ├── logs/                 # verify/gate logs + otel.jsonl (gitignored)
│   └── worktrees/            # parallel isolation (gitignored)
└── .git/hooks/pre-commit     # passing irreversibility + quality gate
```

| Location | Do | Don't |
|---|---|---|
| `AGENTS.md` | Keep it a router: where things live, how to start/end, verbs | Don't paste long explanations; link `docs/`, `.harness/kb/index.md` |
| `feature_list.json` | Add via `harness add` / `harness spec`; write observable behaviors + exact verify commands | Don't hand-edit in a session; don't weaken/rewrite a passing feature's command |
| `progress.md` | One entry per session: did / verified / next / blockers | Don't rewrite history; append only |
| `.harness/` | Change via harness commands (`add`, `verify`, `spec`, `kb`, `approve`) | Don't edit directly; don't commit secrets or logs |
| `.harness/kb/` | One idea per entry; set owner/source/expires; update on change; archive stale | Don't dump chat transcripts or multi-topic documents; don't edit `index.md` by hand |
| `.harness/memory/lessons.md` | Add the *root-cause* lesson after a failure; retire stale ones | Don't paste raw logs or one-off noise |
| `.claude/settings.json` | Keep harness hooks installed | Don't disable/remove guard hooks or add conflicting hooks |
| Source dirs | Respect `allowed_files` / `forbidden_files` in the active feature | Don't mix unrelated refactors into a feature |
| Project root | Keep `Makefile` verbs working (`setup`, `dev`, `test`, `check`) | Don't make `check` mutate source or require network when offline |
| Test fixtures | Keep small, deterministic | Don't let rollback depend on gitignored files being unchanged |

---

## 5. How to use

### 5.1 Install

```
uv tool install .          # or: pipx install .
harness --version
```
If you installed an earlier version, rerun `uv tool install .` to refresh `~/.local/bin/harness`.

### 5.2 Initialise a project

```
cd my-project
harness init                      # scaffolds + runs doctor with FIX lines
# put your build/test commands in the Makefile: `make check` fails until you do
make setup && make check
harness verify F01                # smoke feature: the gate passes
git add -A && git commit -m "harness init"
```

`doctor` lists each missing tool with its fix; `--force` overwrites existing files (default keeps them and reports).

### 5.3 Core feature workflow

```
harness status
harness add "<observable behavior>" --verify "<command that exits 0 when done>" --tier easy|normal|hard
harness run --budget 2 --budget-tokens 500000     # maker → verify → gate → independent reviewer → commit | rollback
harness replay                                     # trace of the last run
harness handoff                                    # generated packet for the next session
```

Interactive alternative: just chat (5.3.1). By hand: `harness start <id>`, finish with
`harness verify <id>` then commit. New work always via `harness add`.

### 5.3.1 Just chat (Claude Code, Codex, Antigravity, Cursor)

`harness init` sets this up; for an existing project, or after moving the folder, run `harness connect` once
(or `harness connect codex` for one tool). It keeps hooks and MCP servers you added yourself. Then open the folder in the
tool and chat. Harness runs behind every message:

| When | What runs | Result |
|---|---|---|
| you send a message | `harness hook <tool> prompt` | the model is told the current feature and to run harness itself |
| it edits a file or runs a command | `harness hook <tool> tool` | the guard blocks harness-owned files, secrets, out-of-scope edits, denied commands |
| it ends its turn with changes | `harness hook <tool> stop` | gate, then the active feature's verification. Pass: marked `passing`. Fail: sent back to keep working, once per message |

| Tool | Hooks | MCP | One-time step |
|---|---|---|---|
| Claude Code | `.claude/settings.json` | `.mcp.json` | approve the project's MCP server when asked |
| Codex | `.codex/hooks.json` | `.codex/config.toml` | trust the folder, then approve the hooks in `/hooks` (again whenever they change) |
| Antigravity | `.agents/hooks.json` | `.agents/plugins/harness/` | - |
| Cursor | `.cursor/hooks.json` | `.cursor/mcp.json` | enable the MCP server if asked |

Tested so far: Claude Code in real chats. Experimental: Codex (real CLI, scripted model replies), Antigravity (hooks load and
payloads match, no full chat yet), Cursor (written from its CLI bundle, never run). Reports are welcome.

Other tools that read `AGENTS.md` get the rules only; add `harness mcp --dir <project>` to their MCP settings for the tools.
Web chats (claude.ai, chatgpt.com) cannot reach local files or hooks, so they are not supported.
The config files hold absolute paths: run `harness connect` on each machine.

### 5.4 Scope contract and spec-driven features

```
harness add "Export MP4" --verify "npm test -- export" --allow "src/export/**" --forbid "src/generated/**"
```

```
harness spec --file spec.json      # validated task frame + dependency plan -> unapproved features
harness plan                       # inspect stored frame + ordered plan
harness approve plan               # OWNER ONLY
harness run --feature F02
```

### 5.5 Parallel features

```
harness run --parallel 2 --max-features 2
```
Independent features run in separate git worktrees from the same start commit; each merged patch is re-verified on
main. If two features touch the same file, the second merge is rejected and marked blocked.

### 5.6 Routing, agents and cost

```
harness agents                     # configured CLIs + ladder
harness agents --probe             # 1-line prompt to each CLI; catches quota/login
harness usage                      # calls, pass %, tokens, $ per agent:model / role / tier
harness run --budget 2 --budget-tokens 500000
```
Tuning rule: a maker with pass% < 40 over 5+ calls in a tier is wasting tokens — raise that tier's start rung or
reorder the rung. A cheap maker at ≥ 80% means a pricier rung is unnecessary for that tier.

### 5.7 Knowledge base workflow

```
harness kb add "Render pipeline layout" --type pattern --tags render,video \
  --owner me --source src/render/index.ts:40 --expires 2027-03-01 --file note.md
harness kb list                     # active + stale
harness kb list --all               # include archived
harness kb show render-pipeline-layout
harness kb search "cuts.json"
harness kb update render-pipeline-layout --status stale --owner me
harness kb delete render-pipeline-layout            # archive (reversible)
harness kb delete render-pipeline-layout --purge    # owner-only hard delete
harness kb lint
harness kb index                    # rebuild index.md
```
Run `harness kb lint` before committing KB changes; errors block the clean-state gate and pre-commit.

### 5.8 Monitor and telemetry

```
harness monitor                    # live dashboard on 127.0.0.1:7777
harness monitor --no-open --port 9000
harness monitor --json             # one-shot JSON state for scripts
```
Shows: running runs (step, agent:model, rung, attempt, budget meter, step graph), 24 h KPIs, hourly tokens, tokens by
model, model performance table, recent runs with per-step detail, interactive session cards, guard/session events.
Telemetry lives in `~/.harness` (`HARNESS_HOME` overrides). Writes never fail a run.

### 5.9 Owner gates

Only the human runs `harness approve <key>` / `harness approve plan`; the guard blocks agents from `harness approve`
and `harness kb delete`. Human-gated checks return exit 3; `harness run` commits the work and marks the feature
`blocked` with a note telling the owner what to review, then `harness verify <id>` completes it.

### 5.10 Evals, CI, MCP, webhook

```
harness eval --k 3 --json          # tasks from .harness/evals.json or feature verify commands; pass@k, $/pass
harness ci --json                  # headless gate for CI (non-zero exit on failure)
harness mcp --dir <project>        # MCP stdio server: harness_status, _check, _add, _start, _verify
```
`.harness/evals.json`: `{"tasks": [{"name": "smoke", "verify": "make check"}]}`.
Set `run.webhook_url` in `.harness/config.json` to receive a JSON run summary at the end of `harness run`.
`harness init` adds `.github/workflows/harness.yml` when `.github/workflows/` exists.

### 5.11 Resume, recovery and handoff

```
harness run --resume               # continue feature/attempt/sessions saved in .harness/run_state.json
harness handoff [--json]           # last generated packet: changed files, commands, risks, next action
harness learn "always run make check first"
harness learn --retire 2
```
After a crashed run: `harness run --resume` resets to the saved start commit and re-runs from the saved attempt with
saved agent sessions. After a blocked feature: read the note/handoff, fix the root cause, add/update KB or lessons,
then add or rerun.

### 5.12 Policy and sandbox

Edit `.harness/policy.json`:

```json
{
  "deny_commands": ["rm\\s+-rf\\s+/(?!\\w)", "core\\.hooksPath"],
  "deny_paths": [".env", "**/*.pem", ".git/hooks/**", ".claude/settings.json"],
  "deny_read_paths": [".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*"]
}
```
User lists override defaults for those keys; missing keys inherit defaults. Set `run.sandbox` in
`.harness/config.json` to a command prefix (e.g. `bwrap ...` or `sandbox-exec -f profile.sb`) to wrap every agent call.

### 5.13 Troubleshooting

| Symptom | Fix |
|---|---|
| `No harness project here` | run inside a project initialised with `harness init`, or pass `--project` |
| `Working tree is dirty` | commit or stash; or `harness run --resume` after a crash |
| `Plan not approved` | owner runs `harness approve plan` |
| Feature `blocked` | read the feature note + `.harness/handoff.md` + logs, fix root cause, rerun or add a new feature |
| Reviewer rejected / no verdict | `harness agents --probe`, check logs in `.harness/logs`, ensure a different-family reviewer is configured |
| KB lint errors | fix frontmatter/ids/folder placement, then `harness kb index` |
| Monitor shows **Crashed** | process died; rerun with `harness run --resume` |

---

## 6. What is enforced (quick checklist)

- `passing` only via `harness verify`; never reversible; verification command of a passing feature cannot change.
- Agents cannot edit `feature_list.json`, `.harness/`, `.claude/settings.json`, `.git/hooks/`, secret files; cannot
  `--no-verify`; cannot run `harness approve` or `harness kb delete`.
- Sessions cannot end with failing checks, debug leftovers, scope violations or broken KB.
- `harness run`: maker never grades itself; independent read-only reviewer from another model family required;
  failed attempts fed back; rollback + `blocked` after attempts/budget exhausted; every step traced.
- Knowledge base entries must pass lint (frontmatter, ids, folders, links, freshness); deletions are soft archives.
- All agent calls can be wrapped by an optional sandbox and are snapshotted/reverted if harness-owned files change.

## 7. Limits

- Guard is a string/pattern heuristic for shell commands plus `.harness/policy.json`; the pre-commit hook and owned-file
  snapshot are the real backstop. Claude Code, Codex, Antigravity and Cursor have native hooks; grok and other CLIs rely on the
  snapshot, scope check, reviewer, and pre-commit.
- `run.sandbox` is a command prefix you supply; no OS sandbox is installed for you.
- `stop_hook_active` allows an interactive session to stop after a second hook failure to prevent infinite loops.
- Gitignored files are not rolled back (by design); review them explicitly.
- Parallel runs require disjoint files; overlapping patches are rejected as merge conflicts.
- MCP server is a minimal stdio JSON-RPC implementation (status/check/add/verify); no ACP adapter yet.
- The monitor server binds to `127.0.0.1` only with no authentication; do not expose it to a network.

## 8. Develop

```
python3 -m unittest discover -s tests -v      # end-to-end tests in temp git repos
```

## License

Open source under the [MIT License](LICENSE).
