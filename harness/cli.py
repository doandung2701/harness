"""harness: a closed loop around a coding agent.

Ideas from the Learn Harness Engineering course: the repo is the system of record, there is
one feature list, only verification sets a feature to passing, the maker never grades its
own work, every session ends clean, and every run writes a trace.
"""
import argparse
import contextlib
import datetime as dt
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from harness import connect, kb, monitor, workbench
from harness.agents import DEFAULT_ROUTING, TIERS, Router, default_agents, family, tail_line

VERSION = "0.3.0"
DEFAULT_POLICY = {
    "deny_commands": [r"rm\s+-rf\s+/(?!\w)", r"(curl|wget)[^|]*\|\s*(sh|bash)", r"chmod\s+777", r"git\s+push\s+.*--force",
                      r"core\.hooksPath"],
    "deny_paths": [".env", "**/.env", "**/*.pem", "**/id_rsa", ".git/hooks/**", ".claude/settings.json"],
    "deny_read_paths": [".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*"],
}

TEMPLATES = Path(__file__).parent / "templates"
# Starter values written to .harness/config.json by `harness init`; edit them there per project.
MAKER_BASH = ["make", "npm", "npx", "node", "python3", "./gradlew", "xcodebuild", "xcrun simctl",
              "git status", "git diff", "git log", "ls"]
DEBUG_PATTERNS = ["debugger;", ".only(", "breakpoint()", "pdb.set_trace", 'Log.d("DEBUG', 'print("DEBUG', 'fatalError("TODO']
GITIGNORE = ["node_modules/", ".venv/", "__pycache__/", "DerivedData/", ".gradle/", "local.properties",
             "keystore.properties", "*.jks"]
FEATURES = "feature_list.json"
HDIR = ".harness"
STATES = ("not_started", "active", "blocked", "passing")
AWAITING_OWNER = 3  # verification exit code: all checks pass except a human approval
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
READ_PREFIX = ("cat ", "head ", "tail ", "jq ", "grep ", "less ", "wc ", "ls ", "git diff", "git log",
               "git show", "git status", "harness ")


# ---------------------------------------------------------------- helpers
def now():
    return dt.datetime.now().isoformat(timespec="seconds")


def stamp():
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def fail(what, why, fix, code=1):
    print(f"WHAT: {what}\nWHY:  {why}\nFIX:  {fix}", file=sys.stderr)
    return code


def find_root(start=None):
    p = Path(start or os.getcwd()).resolve()
    for d in (p, *p.parents):
        if (d / HDIR / "config.json").exists():
            return d
    return None


def need_root():
    r = find_root()
    if not r:
        sys.exit(fail("No harness project here", "this command needs .harness/config.json",
                      "run `harness init` in the project root"))
    return r


def load_cfg(root):
    return json.loads((root / HDIR / "config.json").read_text())


def load_features(root):
    return json.loads((root / FEATURES).read_text())["features"]


def save_features(root, feats):
    (root / FEATURES).write_text(json.dumps({"features": feats}, indent=2) + "\n")


def get(feats, fid):
    for f in feats:
        if f["id"] == fid:
            return f
    sys.exit(fail(f"Unknown feature {fid}", "the id is not in feature_list.json", "`harness status` lists the ids"))


def read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def read_stdin_json():
    try:
        return json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return {}


def sh(cmd, cwd, log=None):
    rc, out, _ = run_cmd(cmd, cwd, log)
    return rc, out


def run_cmd(cmd, cwd, log=None, note=""):
    """Run a shell command, capture streams separately and timing. Returns (rc, combined, feedback_record)."""
    t0 = time.time()
    p = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True)
    rec = {"command": cmd, "stdout": p.stdout, "stderr": p.stderr, "exit_code": p.returncode,
           "duration_ms": int((time.time() - t0) * 1000), "started_at": now(), "agent_note": note}
    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"$ {cmd}\n{workbench.redact(p.stdout + p.stderr)}\nexit={p.returncode}\n")
    return p.returncode, p.stdout + p.stderr, rec


def changed_paths(root):
    """Files added or modified since HEAD, plus untracked files (harness-owned files excluded)."""
    out = set()
    if has_head(root):
        for line in git(root, "diff", "HEAD", "--name-only").splitlines():
            out.add(line)
    for line in git(root, "ls-files", "--others", "--exclude-standard").splitlines():
        out.add(line)
    return sorted(p for p in out if p and p != FEATURES and not p.startswith(HDIR + "/") and p != "progress.md")


def git(root, *args, check=True):
    p = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout


def has_head(root):
    return subprocess.run(["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=root,
                          capture_output=True).returncode == 0


def tail(text, n=60):
    return "\n".join(text.strip().splitlines()[-n:])


def harness_bin():
    """Command that hooks call. From a source checkout (tests/dev) use this checkout; otherwise the installed binary."""
    pkg_parent = Path(__file__).resolve().parent.parent
    if (pkg_parent / "pyproject.toml").exists():
        return f"env PYTHONPATH={shlex.quote(str(pkg_parent))} {shlex.quote(sys.executable)} -m harness"
    w = shutil.which("harness")
    if w:
        return shlex.quote(w)
    return f"env PYTHONPATH={shlex.quote(str(pkg_parent))} {shlex.quote(sys.executable)} -m harness"


# ---------------------------------------------------------------- init / doctor
def cmd_init(a):
    root = Path(a.dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if not (root / ".git").exists():
        git(root, "init", "-q")
    written, skipped = [], []

    def put(rel, text, mode=None):
        dst = root / rel
        if dst.exists() and not a.force:
            skipped.append(rel)
            return
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text)
        if mode:
            dst.chmod(mode)
        written.append(rel)

    agents = (TEMPLATES / "AGENTS.md").read_text()
    put("Makefile", (TEMPLATES / "Makefile").read_text())
    am = root / "AGENTS.md"
    if am.exists() and "<!-- harness -->" not in am.read_text() and not a.force:
        # keep the project's own rules and add the harness section under them
        am.write_text(am.read_text().rstrip() + "\n\n" + agents.replace("# AGENTS.md", "# Harness", 1))
        written.append("AGENTS.md (harness section appended)")
    else:
        put("AGENTS.md", agents)
    put("CLAUDE.md", "@AGENTS.md\n")
    put("progress.md", (TEMPLATES / "progress.md").read_text())
    put(FEATURES, json.dumps({"features": [{
        "id": "F01", "behavior": "Harness smoke: `make check` passes on a clean checkout",
        "verification": "make check", "state": "not_started", "evidence": None}]}, indent=2) + "\n")

    bash = ",".join(f"Bash({c}:*)" for c in MAKER_BASH)
    cfg = {
        "commands": {v: f"make {v}" for v in ("setup", "dev", "test", "check")},
        "debug_patterns": DEBUG_PATTERNS,
        "run": {
            "max_attempts": 3,
            "timeout_s": 3600,
            "budget_usd": 5.0,
            "budget_tokens": 3_000_000,
            "default_tier": "easy",
            "agents": default_agents(
                f"Read,Edit,Write,Glob,Grep,{bash}",
                "Read,Glob,Grep,Bash(git diff:*),Bash(git status:*),Bash(git log:*)"),
            "routing": DEFAULT_ROUTING,
        },
    }
    put(f"{HDIR}/config.json", json.dumps(cfg, indent=2) + "\n")
    put(f"{HDIR}/policy.json", json.dumps(DEFAULT_POLICY, indent=2) + "\n")
    put(f"{HDIR}/VERSION", VERSION + "\n")
    if (root / ".github" / "workflows").is_dir():
        put(".github/workflows/harness.yml",
            "# requires the harness CLI on PATH (install harness-kit in a prior step)\n"
            "name: harness\n"
            "on: [push, pull_request]\n"
            "jobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - run: harness ci --json\n")

    hb = harness_bin()
    wrote, problems = connect.connect(root, hb)
    written += wrote
    skipped += problems
    hook = root / ".git" / "hooks" / "pre-commit"
    if hook.exists() and not a.force:
        skipped.append(".git/hooks/pre-commit")
    else:
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(f"#!/bin/sh\nexec {hb} precommit\n")
        hook.chmod(0o755)
        written.append(".git/hooks/pre-commit")

    gi = root / ".gitignore"
    lines = gi.read_text().splitlines() if gi.exists() else []
    add = [x for x in [f"{HDIR}/logs/", f"{HDIR}/worktrees/", f"{HDIR}/clean_state.json", f"{HDIR}/run_state.json",
                       f"{HDIR}/approvals.jsonl", *GITIGNORE] if x not in lines]
    if add:
        gi.write_text("\n".join(lines + add) + "\n")

    print(f"harness init: {root}")
    for w in written:
        print(f"  + {w}")
    for s in skipped:
        print(f"  = {s}  (already exists, kept. Merge it by hand or rerun with --force)")
    print("\nDoctor:")
    rc = doctor()
    print("\nNext:\n  1. fix any MISSING tools above\n  2. put your build/test commands in the Makefile, then: make setup && make check"
          "\n  3. harness add \"<observable behavior>\" --verify \"<command>\"   (at least 3 features)"
          "\n  4. git add -A && git commit -m 'harness init'\n  5. just chat in Claude Code, Codex, Antigravity or Cursor: harness runs behind it   (or: harness run)")
    return rc


def doctor():
    tools = [
        {"name": "git", "cmd": ["git", "--version"], "why": "checkpoints and rollback", "fix": "xcode-select --install"},
        {"name": "make", "cmd": ["make", "--version"], "why": "setup/dev/test/check verbs", "fix": "xcode-select --install"},
    ] + [{"name": n, "cmd": [n, "--version"], "optional": True, "why": "agent CLI for `harness run` (at least one)",
           "fix": f"install {n}, or drop it from run.routing"} for n in ("claude", "codex", "agy", "cursor-agent", "grok")]
    missing = 0
    for t in tools:
        try:
            ok = subprocess.run(t["cmd"], capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        if ok:
            print(f"  OK       {t['name']}")
        else:
            tag = "OPTIONAL" if t.get("optional") else "MISSING"
            missing += 0 if t.get("optional") else 1
            print(f"  {tag:8} {t['name']:12} needed for: {t['why']}\n           FIX: {t['fix']}")
    return 1 if missing else 0


def cmd_doctor(a):
    need_root()
    return doctor()


# ---------------------------------------------------------------- features
def cmd_status(a):
    root = need_root()
    feats = load_features(root)
    print(f"root: {root}")
    for f in feats:
        print(f"  {f['id']}  [{f['state']:11}] {f['behavior']}\n        verify: {f['verification']}")
    counts = {s: sum(f["state"] == s for f in feats) for s in STATES}
    print("  " + "  ".join(f"{k}={v}" for k, v in counts.items()))
    if len(feats) < 3:
        print("  hint: add at least 3 features with `harness add` before building (lecture 6)")
    if counts["active"] > 1:
        return fail("More than one active feature", "the agent should work on one feature at a time", "finish or block the others")
    nxt = next((f for f in feats if f["state"] == "active"), None) or next((f for f in feats if f["state"] == "not_started"), None)
    print(f"  next: {nxt['id'] if nxt else 'nothing, all done or blocked'}")
    return 0


def cmd_add(a):
    root = need_root()
    feats = load_features(root)
    if a.behavior and a.verify:
        new = [(a.behavior, a.verify, a.tier, a.allow or None, a.forbid or None)]
    else:
        return fail("Nothing to add", "give a behavior and --verify", 'harness add "<behavior>" --verify "<cmd>"')
    for behavior, verify, tier, allow, forbid in new:
        n = max([int(re.sub(r"\D", "", f["id"]) or 0) for f in feats] + [0]) + 1
        feat = {"id": f"F{n:02d}", "behavior": behavior, "verification": verify, "state": "not_started", "evidence": None}
        if tier:
            feat["tier"] = tier
        if allow:
            feat["allowed_files"] = allow
        if forbid:
            feat["forbidden_files"] = forbid
        feats.append(feat)
        print(f"added F{n:02d}{f' [{tier}]' if tier else ''}: {behavior}")
    save_features(root, feats)
    return start(root, feats[-1]["id"]) if getattr(a, "start", False) else 0


def start(root, fid):
    feats = load_features(root)
    f = get(feats, fid)
    other = next((x["id"] for x in feats if x["state"] == "active" and x["id"] != fid), None)
    if other:
        return fail(f"{fid} not started: {other} is already active", "the agent should work on one feature at a time",
                    f"finish {other} with `harness verify {other}`, then `harness start {fid}`")
    if f["state"] == "passing":
        return fail(f"{fid} is already passing", "passing is never undone", "add a new feature for the new behavior")
    if f.get("approved") is False and not plan_approved(root):
        return fail(f"Plan not approved: {fid}", "features from `harness spec` wait for the owner", "owner: run `harness approve plan`")
    set_state(root, fid, "active")
    print(f"{fid} is active: {f['behavior']}\n  done when: {f['verification']}")
    return 0


def cmd_start(a):
    return start(need_root(), a.id)


def plan_approved(root):
    return any(r.get("key") == "plan" for r in read_jsonl(root / HDIR / "approvals.jsonl"))


def cmd_approve(a):
    """Owner sign-off for a human gate (design looked at, release checked). Agents are blocked from running it."""
    root = need_root()
    with open(root / HDIR / "approvals.jsonl", "a") as fh:
        fh.write(json.dumps({"key": a.key, "at": now(), "note": a.note or ""}) + "\n")
    print(f"approved: {a.key}")
    return 0


def run_verification(root, f):
    log = root / HDIR / "logs" / f"{f['id']}-{stamp()}.log"
    rc, out, rec = run_cmd(f["verification"], root, log, note=f"verify {f['id']}")
    workbench.write_feedback(root, rec)
    return rc, out, str(log.relative_to(root))


def mark_passing(root, fid, logrel):
    feats = load_features(root)
    f = get(feats, fid)
    f["state"], f["evidence"] = "passing", {"log": logrel, "at": now()}
    f.pop("note", None)
    save_features(root, feats)
    with open(root / HDIR / "verified.jsonl", "a") as fh:
        fh.write(json.dumps({"id": fid, "at": now(), "cmd": f["verification"], "log": logrel}) + "\n")


def set_state(root, fid, state, note=None):
    feats = load_features(root)
    f = get(feats, fid)
    f["state"] = state
    if note:
        f["note"] = note
    save_features(root, feats)


def cmd_verify(a):
    root = need_root()
    f = get(load_features(root), a.id)
    rc, out, logrel = run_verification(root, f)
    print(tail(out, 40))
    if rc == AWAITING_OWNER and f["state"] != "passing":
        return fail(f"{f['id']} is waiting for an owner approval", "everything checkable passed; a human gate is still open",
                    "owner: review it, run the `harness approve` line above, then `harness verify " + f["id"] + "`", code=3)
    if rc:
        if f["state"] == "passing":
            return fail(f"{f['id']} REGRESSED: verification now fails (exit {rc})",
                        "it passed before. The state stays passing, but the project is broken",
                        f"read {logrel}, fix the regression, rerun `harness verify {f['id']}`")
        return fail(f"{f['id']} verification failed (exit {rc})", "only a successful verification sets a feature to passing",
                    f"read {logrel}, fix the code (not the test), rerun `harness verify {f['id']}`")
    if f["state"] != "passing":
        mark_passing(root, f["id"], logrel)
    print(f"{f['id']} passing  (evidence: {logrel})\nnext: git add -A && git commit -m \"{f['id']}: {f['behavior'][:50]}\"")
    return 0


# ---------------------------------------------------------------- clean-state gate
def added_lines(root):
    """Yield (file, line) for lines added since HEAD, plus lines in untracked files."""
    skip = lambda p: p.endswith(".md") or p == FEATURES or p.startswith(HDIR + "/")
    if has_head(root):
        cur = None
        for line in git(root, "diff", "HEAD", "-U0", "--no-color").splitlines():
            if line.startswith("+++ "):
                cur = line[6:] if line.startswith("+++ b/") else None
            elif line.startswith("+") and cur and not skip(cur):
                yield cur, line[1:]
    for rel in git(root, "ls-files", "--others", "--exclude-standard").splitlines():
        p = root / rel
        if skip(rel) or not p.is_file() or p.stat().st_size > 1_000_000:
            continue
        try:
            for line in p.read_text().splitlines():
                yield rel, line
        except UnicodeDecodeError:
            pass


def quality_problems(root):
    """Knowledge base lint (blocking errors only)."""
    probs = []
    kbdir = root / HDIR / "kb"
    if kbdir.is_dir():
        for e in kb.lint(kbdir)["errors"]:
            probs.append((f"knowledge base: {e}", "kb entries keep valid frontmatter, ids and a fresh index",
                          "run `harness kb lint`, fix entries, then `harness kb index`"))
    return probs


def check_problems(root, cfg, run_checks=True, strict=False):
    probs = []
    feats = load_features(root)
    for f in feats:
        miss = [k for k in ("id", "behavior", "verification", "state") if not f.get(k)]
        if miss or f.get("state") not in STATES:
            probs.append((f"feature {f.get('id', '?')} is malformed ({miss or f.get('state')})",
                          "every feature needs an id, a behavior, a verification and a valid state",
                          "repair feature_list.json by hand (humans only)"))
    if sum(f["state"] == "active" for f in feats) > 1:
        probs.append(("more than one active feature", "one feature at a time", "set the extras back to not_started"))
    debug_ignore = cfg.get("debug_ignore", [])
    for rel, line in added_lines(root):
        if workbench.matches(rel, debug_ignore):
            continue
        for pat in cfg["debug_patterns"]:
            if pat in line:
                probs.append((f"debug leftover `{pat}` in {rel}: {line.strip()[:100]}",
                              "a session must end without debug code", "remove it or turn it into real logging"))
    active = next((f for f in feats if f.get("state") == "active"), None)
    if active and (active.get("allowed_files") or active.get("forbidden_files")):
        for path, kind, msg in workbench.scope_violations(changed_paths(root), active.get("allowed_files"), active.get("forbidden_files")):
            probs.append((f"scope violation ({kind}): {msg}", "the feature contract limits which files may change",
                          "revert the out-of-scope change or widen the feature contract (humans only)"))
    for p in workbench.clean_problems(root, changed_paths(root)):
        probs.append(p)
    probs += quality_problems(root)
    if run_checks:
        cmds = [cfg["commands"]["check"]] if cfg["commands"].get("check") else []
        cmds += cfg["commands"].get("extra_checks", [])
        for cmd in cmds:
            log = root / HDIR / "logs" / f"check-{stamp()}.log"
            rc, out, rec = run_cmd(cmd, root, log, note="clean-state gate")
            workbench.write_feedback(root, rec)
            if rc:
                probs.append((f"`{cmd}` failed (exit {rc}):\n{tail(out, 30)}",
                              "build and tests must pass at the end of every session",
                              f"fix the failure; full log in {log.relative_to(root)}"))
    return probs


def fmt(probs):
    return "\n\n".join(f"WHAT: {w}\nWHY:  {y}\nFIX:  {x}" for w, y, x in probs)


def last_assistant_text(data):
    if data.get("last_assistant_message"):
        return data["last_assistant_message"]
    try:
        lines = Path(data.get("transcript_path") or "").read_text().splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            m = json.loads(line).get("message") or {}
        except ValueError:
            continue
        if m.get("role") == "assistant":
            c = m.get("content")
            return c if isinstance(c, str) else " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    return ""


# ponytail: heuristic "ends with a question"; a classifier model is the upgrade if this misfires
ASK_RE = re.compile(r"(\?\s*$|\b(shall i|should i|do you want|would you like|want me to|let me know if|next step\?)\b)", re.I)


def asks_user(data, root):
    """Autonomous mode: maker runs, or config run.autonomous / HARNESS_AUTONOMOUS=1."""
    if not (os.environ.get("HARNESS_ROLE") == "maker" or os.environ.get("HARNESS_AUTONOMOUS") == "1"
            or load_cfg(root).get("run", {}).get("autonomous")):
        return False
    tail = last_assistant_text(data).strip()[-400:]
    return bool(tail) and bool(ASK_RE.search(tail))


def cmd_check(a):
    data = read_stdin_json() if a.hook else {}
    return 0 if a.hook and cursor_handles(data) else check(a, data)


def verify_active(root):
    """End of a chat turn: run the active feature's verification so nobody has to ask for it. -> problem or None."""
    f = next((x for x in load_features(root) if x["state"] == "active"), None)
    if not f or os.environ.get("HARNESS_ROLE"):  # `harness run` does its own verification
        return None
    rc, out, logrel = run_verification(root, f)
    if rc == 0:
        mark_passing(root, f["id"], logrel)
        monitor.event({"type": "auto_verify", "project": str(root), "ok": True, "detail": f["id"]})
        return None
    if rc == AWAITING_OWNER:
        set_state(root, f["id"], "blocked", "awaiting owner: " + tail(out, 5))
        return None
    return (f"{f['id']} is active but its verification fails (exit {rc}):\n{tail(out, 30)}",
            "a feature is done only when its verification passes",
            f"finish the work (full log in {logrel}). If you need an answer from the user first, ask it and stop again")


def check(a, data):
    if a.hook:
        monitor.session_ping(data, "waiting", "turn finished")
        if os.environ.get("HARNESS_ROLE") == "checker":
            return 0
        # ponytail: if the agent keeps failing, it is allowed to stop on the 2nd try (stop_hook_active) so it can't loop forever
        if data.get("stop_hook_active"):
            root = find_root(data.get("cwd"))
            if root and not check_problems(root, load_cfg(root)):
                verify_active(root)  # the retry may have finished the feature; record it, never block again
            return 0
    root = find_root(data.get("cwd")) if a.hook else need_root()
    if not root:
        return 0
    if a.hook and asks_user(data, root):
        print(fmt([("the turn ended by asking the user what to do next",
                    "this is an autonomous run; nobody is there to answer",
                    "pick the safest default, note it in progress.md, and continue to the next step")]), file=sys.stderr)
        return 2
    if a.hook and not git(root, "status", "--porcelain").strip():
        return 0  # nothing changed this session
    probs = check_problems(root, load_cfg(root), run_checks=not a.no_build, strict=getattr(a, "strict", False))
    workbench.write_clean_state(root, probs)
    monitor.event({"type": "session_check" if a.hook else "check", "project": str(root), "ok": not probs,
                   "detail": probs[0][0] if probs else "clean", "session_id": data.get("session_id")})
    if a.hook and not probs:
        p = verify_active(root)
        probs = [p] if p else []
    if probs:
        print(fmt(probs), file=sys.stderr)
        return 2 if a.hook else 1
    print("clean state: OK")
    return 0


# ---------------------------------------------------------------- hooks
_HOOK_SESSION = None


def block(what, why, fix):
    monitor.event({"type": "guard_block", "project": str(find_root() or os.getcwd()), "role": os.environ.get("HARNESS_ROLE", "session"),
                   "detail": what, "session_id": _HOOK_SESSION})
    return fail(what, why, fix, code=2)  # exit 2 = Claude Code blocks the tool call and shows stderr


def cursor_handles(data):
    """Cursor also loads .claude/settings.json. When .cursor/hooks.json has our hooks, run only those."""
    root = find_root((data.get("workspace_roots") or [None])[0]) if data.get("cursor_version") else None
    try:
        return bool(root) and " hook cursor " in (root / ".cursor" / "hooks.json").read_text()
    except OSError:
        return False


def cmd_guard(a):
    data = read_stdin_json()
    return 0 if cursor_handles(data) else guard(data)


def chat_context(root):
    """Told to the model with every chat message, so the owner never has to mention harness."""
    feats = load_features(root)
    act = next((f for f in feats if f["state"] == "active"), None)
    nxt = next((f for f in feats if f["state"] == "not_started"), None)
    show = lambda f: f"{f['id']} \"{f['behavior'][:120]}\" (verify: `{f['verification'][:160]}`)"
    return "\n".join([
        "harness note (not from the user): this project is managed by harness. The user only chats: run harness yourself and never ask them to run it.",
        f"Active: {show(act) if act else 'none'}." + (f" Next not started: {show(nxt)}." if nxt and not act else ""),
        "Question or discussion: just answer. Request to change the project:",
        "1. If no listed feature covers it, harness_add (observable behavior + a command that exits 0 only when it works); it starts right away. "
        "For one already listed, harness_start.",
        "2. Implement it. 3. harness_verify until it passes. Then tell the user the result in plain words.",
        "Use the harness_* MCP tools; without them run `harness add --start`, `harness start`, `harness verify` in the shell.",
    ])


def cmd_hook(a):
    """Entry point for every chat tool's hooks: translate the payload, run the guard/gate/context, answer in its format."""
    raw = read_stdin_json()
    text, blocked = "", False
    if not (a.tool == "claude" and cursor_handles(raw)):
        data = dict(connect.normalize(a.tool, raw), agent=a.tool)
        root = find_root(data.get("cwd"))
        if root and not data.get("skip"):
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                if a.event == "tool":
                    blocked = any(guard(dict(data, tool_name=n, tool_input=i)) == 2 for n, i in data["calls"])
                elif a.event == "stop":
                    blocked = check(argparse.Namespace(hook=True, no_build=False), data) == 2
                elif not os.environ.get("HARNESS_ROLE"):  # `harness run` has its own prompts
                    monitor.session_ping(data, "working", "new message")
                    text = chat_context(root)
            text = err.getvalue().strip() if blocked else text
    out, err, rc = connect.reply(a.tool, a.event, text, blocked)
    if out:
        print(out)
    if err:
        print(err, file=sys.stderr)
    return rc


def cmd_connect(a):
    root = need_root()
    written, problems = connect.connect(root, harness_bin(), a.tools or connect.TOOLS)
    for w in written:
        print(f"  + {w}")
    if not written:
        print("  already up to date")
    if "codex" in (a.tools or connect.TOOLS):
        print("codex: trust this folder when asked, then type /hooks once and approve the harness hooks (codex skips them until you do)")
    for p in problems:
        print(f"  ! {p}", file=sys.stderr)
    return 1 if problems else 0


def denied_command(c, pol):
    """-> (what, why, fix) when policy forbids the command, else None."""
    sec = workbench.secret_read(c, pol.get("deny_read_paths", []))
    if sec:
        return (f"Command reads a protected secret file ({sec})", "credentials must not enter agent context or logs",
                "ask the owner to use the secret via env/config without printing it")
    for pat in pol.get("deny_commands", []):
        if re.search(pat, c):
            return (f"Policy denies command matching `{pat}`", "this pattern is blocked by .harness/policy.json",
                    "ask the owner before running it")
    return None


def load_policy(root):
    try:
        return dict(DEFAULT_POLICY, **json.loads((root / HDIR / "policy.json").read_text()))
    except (OSError, ValueError, TypeError):
        return dict(DEFAULT_POLICY)


def guard(data):
    """Before a tool runs: feature_list.json, .harness/ and the hook configs are owned by the harness."""
    tool, inp = data.get("tool_name", ""), data.get("tool_input") or {}
    cwd = Path(data.get("cwd") or os.getcwd())
    root = find_root(cwd)
    what = inp.get("command") if tool == "Bash" else Path(inp.get("file_path") or inp.get("notebook_path") or "").name
    monitor.session_ping(data, "working", f"{tool}: {(what or '').strip().splitlines()[0] if (what or '').strip() else ''}")
    global _HOOK_SESSION
    _HOOK_SESSION = data.get("session_id")
    if not root:
        return 0
    if os.environ.get("HARNESS_ROLE") == "checker" and tool in WRITE_TOOLS:
        return block("Reviewer tried to modify files", "the checker is read-only, so it grades work and never makes it",
                     "report the problem in your verdict instead")
    pol = load_policy(root)
    if tool in WRITE_TOOLS:
        p = (cwd / (inp.get("file_path") or inp.get("notebook_path") or "")).resolve()
        if p == root / FEATURES or root / HDIR in p.parents:
            return block(f"Direct edit of {p.relative_to(root)}",
                         "the harness owns feature state. Only `harness verify` can set a feature to passing",
                         "use `harness add` for new features and `harness verify <id>` to finish one")
        try:
            rel = str(p.relative_to(root))
        except ValueError:
            rel = str(p)
        if rel in connect.HOOK_FILES:
            return block(f"Direct edit of {rel}", "it holds the hooks that run harness in this chat", "ask the owner; `harness connect` rewrites it")
        if workbench.matches(rel, pol.get("deny_paths", [])):
            return block(f"Policy denies writing {rel}", "this path is protected by .harness/policy.json",
                         "ask the owner; never edit secrets or git hooks")
        active = next((f for f in load_features(root) if f.get("state") == "active"), None)
        if active and workbench.scope_violations([rel], active.get("allowed_files"), active.get("forbidden_files")):
            return block(f"{rel} is outside the active feature's scope contract",
                         f"{active['id']} allows {active.get('allowed_files')}, forbids {active.get('forbidden_files')}",
                         "edit only files in the contract; ask the owner to widen it")
    elif tool == "Bash":
        c = inp.get("command", "").strip()
        if re.search(r"\bharness\s+approve\b", c):
            return block("Agent tried to approve", "approvals are the owner's sign-off on things only a human can judge",
                         "stop and ask the owner to review it and run `harness approve` themselves")
        if re.search(r"\bharness\s+kb\s+delete\b", c):
            return block("Agent tried to delete a knowledge entry", "deleting knowledge is an owner action; agents may add, update or archive",
                         "use `harness kb update <id> --status archived` or ask the owner")
        if any(x in c for x in connect.HOOK_FILES) and re.search(r">|\b(rm|mv|cp|tee|sed)\b", c):
            return block("Shell command changing a hook config", "it holds the hooks that run harness in this chat",
                         "ask the owner; `harness connect` rewrites it")
        bad = denied_command(c, pol)
        if bad:
            return block(*bad)
        if "--no-verify" in c:
            return block("git --no-verify", "it skips the pre-commit feature-list check", "commit normally and fix what the hook reports")
        # ponytail: string heuristic. The pre-commit hook is the backstop for anything that slips through
        if (FEATURES in c or f"{HDIR}/" in c) and (not c.startswith(READ_PREFIX) or re.search(r"[;&|>`]|\$\(", c)):
            return block("Shell command touching harness-owned files",
                         "feature_list.json and .harness/ are changed only by harness commands",
                         "read them with `harness status`; change them with `harness add` or `harness verify`")
    return 0


def cmd_precommit(a):
    root = need_root()

    def at(ref):
        p = subprocess.run(["git", "show", f"{ref}:{FEATURES}"], cwd=root, capture_output=True, text=True)
        return {f["id"]: f for f in json.loads(p.stdout)["features"]} if p.returncode == 0 else {}

    old, new = at("HEAD"), at("")
    verified = {(r["id"], r["cmd"]) for r in read_jsonl(root / HDIR / "verified.jsonl")}
    probs = []
    for fid, f in old.items():
        if f["state"] == "passing" and new.get(fid, {}).get("state") != "passing":
            probs.append((f"{fid} went from passing to {new.get(fid, {}).get('state', 'deleted')}",
                          "passing is irreversible: features never go backwards", "restore it; if it broke, fix the code"))
        elif f["state"] == "passing" and new[fid]["verification"] != f["verification"]:
            probs.append((f"{fid}: verification command of a passing feature changed",
                          "changing the check after it passed hides regressions", "add a new feature instead"))
    for fid, f in new.items():
        if f["state"] == "passing" and old.get(fid, {}).get("state") != "passing" and (fid, f["verification"]) not in verified:
            probs.append((f"{fid} marked passing without a recorded verification",
                          "only `harness verify` may set passing", f"run `harness verify {fid}`"))
    probs += quality_problems(root)
    if probs:
        print("harness pre-commit rejected this commit:\n\n" + fmt(probs), file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------- loop
MAKER = """You are the MAKER in a harness loop. First read AGENTS.md, .harness/memory/lessons.md (if it exists) and the end of progress.md.

Implement exactly one feature:
  id: {id}
  behavior: {behavior}
  done means this command exits 0: `{verification}`
{scope_text}
Rules:
- Work only on this feature. No unrelated refactors.
- Run the verification command yourself until it passes.
- Never edit feature_list.json or .harness/. The harness owns them.
- Never weaken, skip or delete tests to get green. Never hardcode outputs to satisfy the check.
- Do not commit. The harness commits after an independent review.
- Leave no debug code.
- Never ask the user anything; nobody is watching. If unsure, choose the safest default, note it in progress.md, and keep going.
- {untrusted}
{kb_block}{lessons}
{feedback}
Finish with 3 lines: what changed, how you verified it, anything left."""

CHECKER = """You are an independent REVIEWER. You did not write this change. Be skeptical but fair.

Feature {id}: {behavior}
Its verification `{verification}` already exits 0 (tail of its output below). Decide whether that pass is honest.

FAIL only for a real defect:
1. The behavior is not really implemented: stubbed, or hardcoded to satisfy the check.
2. Tests or checks were weakened, skipped or deleted.
3. Changes outside this feature's scope.
4. A bug that breaks the stated behavior even though the check passes.
Missing extra tests, style or naming are NOT defects. Mention them as notes and still PASS.
feature_list.json, progress.md and .harness/ belong to the harness. Their changes are not part of this work and are not shown.
{scope_text}
- {untrusted}

Everything you need is below. Don't run shell commands. You may open files to confirm something
(content such as generated output is often gitignored and only visible by reading the files named in the verification command).
Cite file:line for every defect.
Optionally score the five dimensions 0-2 (problem_fit, scope_discipline, assumptions, verification_quality, handoff_readiness)
in a ```json block with "scores" and "findings". End with exactly one line: VERDICT: PASS or VERDICT: FAIL

--- verification output (tail) ---
{verify_out}
--- change (git diff, harness files excluded{truncated}) ---
{diff}"""


def owned_snapshot(root):
    """Bytes of every harness-owned file. Any agent CLI (not only Claude with hooks) gets reverted if it touches them."""
    paths = [root / FEATURES, root / ".git" / "hooks" / "pre-commit", *(root / x for x in connect.HOOK_FILES)] + [
        p for p in (root / HDIR).rglob("*") if p.is_file() and "logs" not in p.relative_to(root / HDIR).parts]
    return {p: p.read_bytes() for p in paths if p.exists()}


def restore_owned(root, snap):
    now_snap = owned_snapshot(root)
    changed = sorted(str(p.relative_to(root)) for p in set(snap) | set(now_snap) if snap.get(p) != now_snap.get(p))
    for p in now_snap:
        if p not in snap:
            p.unlink()
    for p, b in snap.items():
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b)
    return changed


def run_feature(root, cfg, router, fid, max_att, spend, budget, run_id, sessions=None, start_att=0):
    trace, notes = [], []
    sessions = sessions if sessions is not None else {}
    state_file = root / HDIR / "run_state.json"

    def tr(att, step, ok, res=None, detail=""):
        res = res or {}
        rec = {"ts": now(), "run": run_id, "feature": fid, "attempt": att, "step": step, "ok": ok,
               "agent": res.get("agent"), "model": res.get("model"), "rung": res.get("rung"), "tier": tier,
               "tokens_in": res.get("tokens_in", 0), "tokens_out": res.get("tokens_out", 0),
               "cost_usd": round(res.get("cost_usd", 0.0), 4), "seconds": res.get("seconds"), "detail": detail[:500]}
        trace.append(rec)
        monitor.live(run_id, dict(rec, type="step"))
        workbench.write_otel(root, rec, run_id)
        who = f"{res['agent']}:{res['model']}" if res.get("agent") else ""
        tok = f"{(rec['tokens_in'] + rec['tokens_out']) / 1000:.1f}k tok" if res.get("agent") else ""
        print(f"  {fid} #{att} {step:8} {'ok  ' if ok else 'FAIL'} {who:30} {tok:12} {detail.splitlines()[0][:60] if detail else ''}")

    def finish(outcome, att, msg):
        # written after the rollback so failed attempts stay in the record
        with open(root / HDIR / "trace.jsonl", "a") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in trace)
        with open(root / "progress.md", "a") as fh:
            fh.write(f"\n## {now()} {fid} {outcome} (harness run {run_id}, {att} attempt(s))\n" + "\n".join(notes) + "\n")
        feats = load_features(root)
        nxt = next((x["id"] for x in feats if x["state"] == "not_started"), None)
        changed = [x for x in git(root, "diff", "--name-only", start).splitlines()
                   if x and x != FEATURES and x != "progress.md" and not x.startswith(HDIR + "/")]
        workbench.write_handoff(root, f0, outcome, summary=f"{fid} {outcome}: {f0['behavior']}",
                                changed_files=changed, commands=workbench.read_feedback(root, 10),
                                failed_attempts=notes,
                                open_risks=[n for n in notes if "blocked" in n.lower() or "awaiting" in n.lower()],
                                next_action=f"run `harness run --feature {nxt}`" if nxt else "all features done or blocked",
                                verdict_pointer=".harness/review_report.json, .harness/trace.jsonl")
        state_file.unlink(missing_ok=True)
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", msg)

    def starting(step, att, cand=None, rung=None):
        monitor.live(run_id, {"type": "step_start", "feature": fid, "step": step, "attempt": att,
                              "agent": (cand or {}).get("agent"), "model": (cand or {}).get("model") or ("default" if cand else None),
                              "rung": rung})

    def over_budget():
        return spend["usd"] >= budget["usd"] or spend["tokens"] >= budget["tokens"]

    def call(role, rung, prompt, avoid=None):
        """Call the first available agent at `rung` or above. Out-of-quota or missing CLIs fall through to the next one."""
        while True:
            r, cand = router.pick(role, rung, avoid)
            if cand is None:
                return None
            starting(role, cur_att[0], cand, r)
            key = f"{cand['agent']}:{cand.get('model') or 'default'}"
            res = router.call(cand, role, prompt, root, cfg["run"].get("timeout_s", 3600), session=sessions.get(key))
            if res.get("session"):
                sessions[key] = res["session"]
            res["rung"] = r
            spend["usd"] += res["cost_usd"]
            spend["tokens"] += res["tokens_in"] + res["tokens_out"]
            if not res["unavailable"]:
                return res
            tr(cur_att[0], "skipped", False, res, f"{role} {cand['agent']}:{res['model']} unavailable: {res['reason'][:120]}")

    f0 = get(load_features(root), fid)
    tier = f0.get("tier", cfg["run"].get("default_tier", "easy"))
    base_rung = TIERS.get(tier, 0)
    start = git(root, "rev-parse", "HEAD").strip()
    set_state(root, fid, "active")
    monitor.live(run_id, {"type": "feature", "feature": fid, "behavior": f0["behavior"], "tier": tier})
    feedback, att, cur_att = "", 0, [0]
    for att in range(start_att + 1, start_att + max_att + 1):
        cur_att[0] = att
        f = get(load_features(root), fid)
        if over_budget():
            feedback = f"budget exhausted (${spend['usd']:.2f}, {spend['tokens']} tokens)"
            tr(att, "budget", False, detail=feedback)
            break
        fb = f"\nThe previous attempt failed. Fix this:\n{feedback}\n" if feedback else ""
        scope_text = ""
        if f.get("allowed_files") or f.get("forbidden_files"):
            scope_text = f"\nScope contract: allowed={f.get('allowed_files') or 'any'}, forbidden={f.get('forbidden_files') or 'none'}"
        lessons = workbench.read_lessons(root) if not feedback else workbench.read_lessons(root, 4)
        lesson_block = f"\nLessons from past runs:\n{lessons}\n" if lessons else ""
        kb_sum = kb.prompt_summary(root / HDIR / "kb")
        kb_block = (f"\nKnowledge base: read .harness/kb/index.md and the relevant entries before editing.\n{kb_sum}\n"
                    if kb_sum else "\nKnowledge base: .harness/kb/index.md (when it exists, read it before editing).\n")
        state_file.write_text(json.dumps({"feature": fid, "attempt": att, "start": start, "sessions": sessions,
                                          "run": run_id, "at": now()}, indent=2) + "\n")
        snap = owned_snapshot(root)
        res = call("maker", base_rung + att - 1, MAKER.format(**f, feedback=fb, scope_text=scope_text, lessons=lesson_block,
                                                           kb_block=kb_block, untrusted=workbench.UNTRUSTED))
        if res is None:
            feedback = "no maker agent available: " + "; ".join(f"{k}: {v}" for k, v in router.down.items())
            tr(att, "maker", False, detail=feedback)
            break
        tampered = restore_owned(root, snap)
        tr(att, "maker", res["ok"], res, res["text"])
        if tampered:
            feedback = f"You modified harness-owned files {tampered}. They were reverted. Never edit them."
            tr(att, "tamper", False, detail=", ".join(tampered))
            notes.append(f"- attempt {att}: agent edited harness-owned files (reverted)")
            continue
        if f.get("allowed_files") or f.get("forbidden_files"):
            viol = workbench.scope_violations(changed_paths(root), f.get("allowed_files"), f.get("forbidden_files"))
            if viol:
                feedback = "Scope contract violated:\n" + "\n".join(m for _, _, m in viol)
                tr(att, "scope", False, detail=feedback)
                notes.append(f"- attempt {att}: scope violation ({', '.join(p for p, _, _ in viol)})")
                continue
            tr(att, "scope", True)
        starting("verify", att)
        rc, out, logrel = run_verification(root, f)
        awaiting = rc == AWAITING_OWNER
        tr(att, "verify", rc == 0 or awaiting, detail=tail(out, 5))
        if rc and not awaiting:
            feedback = f"Verification `{f['verification']}` failed (exit {rc}):\n{tail(out, 40)}"
            notes.append(f"- attempt {att} ({res['agent']}:{res['model']}): verification failed")
            continue
        starting("check", att)
        probs = check_problems(root, cfg)
        tr(att, "check", not probs, detail=fmt(probs))
        if probs:
            feedback = "The clean-state gate failed:\n" + fmt(probs)
            notes.append(f"- attempt {att}: clean-state gate failed")
            continue
        git(root, "add", "-A", "-N")  # so new files show up in `git diff HEAD`
        diff = git(root, "diff", "HEAD", "--", ".", f":(exclude){FEATURES}", f":(exclude){HDIR}", ":(exclude)progress.md")
        cap = cfg["run"].get("review_diff_chars", 30000)  # inline diff: the reviewer doesn't spend turns exploring
        prompt = CHECKER.format(**f, verify_out=tail(out, 15), diff=diff[:cap] or "(no tracked changes)",
                                scope_text=scope_text, untrusted=workbench.UNTRUSTED,
                                truncated=f"; truncated to {cap} chars, read the files for the rest" if len(diff) > cap else "")
        rev, verdict = None, []
        for _ in range(3):  # a reviewer that gives no verdict is broken, not a rejection: try the next one
            snap = owned_snapshot(root)
            rev = call("checker", 1 if tier == "hard" else 0, prompt, avoid=family(res["agent"], res["model"]))
            restore_owned(root, snap)
            if rev is None:
                break
            verdict = re.findall(r"VERDICT:\s*(PASS|FAIL)", rev["text"])
            if rev["ok"] and verdict:
                break
            tr(att, "checker", False, rev, "no verdict: " + tail_line(rev["text"]))
            router.down[f"checker:{rev['agent']}"] = "gave no verdict"
            rev = None
        if rev is None:
            feedback = "no working reviewer agent (see `harness agents --probe`)"
            tr(att, "checker", False, detail=feedback)
            notes.append(f"- attempt {att}: {feedback}")
            break
        passed = verdict[-1] == "PASS"
        report = dict(workbench.parse_review(rev["text"]), verdict=verdict[-1], feature=fid, attempt=att,
                      agent=rev["agent"], model=rev["model"], at=now())
        (root / HDIR / "review_report.json").write_text(json.dumps(report, indent=2) + "\n")
        tr(att, "checker", passed, rev, rev["text"][-300:])
        if not passed:
            feedback = f"The independent reviewer rejected the change:\n{tail(rev['text'], 40)}"
            notes.append(f"- attempt {att}: reviewer ({rev['agent']}:{rev['model']}) rejected")
            continue
        who = f"made by {res['agent']}:{res['model']}, reviewed by {rev['agent']}:{rev['model']}"
        if awaiting:  # work is good; only a human gate is open. Keep it, don't retry
            set_state(root, fid, "blocked", note="awaiting owner approval:\n" + tail(out, 10))
            notes.append(f"- attempt {att}: checks + reviewer passed ({who}); waiting for the owner\n- owner: {tail(out, 3)}")
            tr(att, "await", True, detail=tail(out, 3))
            finish("AWAITING OWNER", att, f"{fid}: ready for owner approval")
            return "awaiting_owner"
        mark_passing(root, fid, logrel)
        notes.append(f"- attempt {att}: PASS ({who}). Verified by `{f['verification']}` (log {logrel})\n- next: `harness status`")
        tr(att, "commit", True)
        finish("PASS", att, f"{fid}: {f['behavior']}")
        return "passing"
    git(root, "reset", "-q", "--hard", start)
    git(root, "clean", "-q", "-fd")  # safe: run refuses to start with untracked files
    set_state(root, fid, "blocked", note=tail(feedback, 15))
    workbench.append_lesson(root, f"{fid} blocked: {tail(feedback, 2).replace(chr(10), ' ')[:200]}")
    notes.append(f"- rolled back to {start[:8]}\n- blocker: {tail(feedback, 8)}")
    tr(att, "rollback", False, detail=feedback)
    finish("BLOCKED", att, f"{fid}: blocked after {att} attempt(s)")
    return "blocked"


def run_parallel(root, cfg, a, max_att, budget, run_id):
    """Run independent features concurrently in throwaway git worktrees, then apply + verify each on main."""
    feats = load_features(root)
    targets = [f for f in feats if f["state"] in ("active", "not_started")][:a.max_features]
    if not targets:
        print("nothing to do")
        return 0
    start = git(root, "rev-parse", "HEAD").strip()
    monitor.live(run_id, {"type": "start", "project": str(root), "pid": os.getpid(),
                          "max_attempts": max_att, "budget": budget})
    results = []
    for f in targets:
        fid = f["id"]
        branch = f"harness-{fid}-{run_id}"
        wt = root / HDIR / "worktrees" / fid
        if wt.exists():
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=root, capture_output=True)
        git(root, "worktree", "add", "-q", "-b", branch, str(wt), start)
        cmd = (f"{harness_bin()} run --feature {shlex.quote(fid)} --max-attempts {max_att}")
        env = dict(os.environ, HARNESS_WORKTREE="1")
        p = subprocess.run(["sh", "-c", cmd], cwd=wt, capture_output=True, text=True, env=env)
        outcome = "blocked"
        if p.returncode == 0:
            sha = git(wt, "rev-parse", "HEAD").strip()
            patch = git(root, "diff", start, sha, "--", ".", f":(exclude){FEATURES}", f":(exclude){HDIR}", ":(exclude)progress.md")
            ap = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], input=patch, cwd=root, text=True, capture_output=True)
            if ap.returncode:
                print(f"  {fid} merge conflict: {ap.stderr.strip()[:120]}")
                git(root, "reset", "-q", "--hard", start)
                set_state(root, fid, "blocked", note="merge conflict: " + ap.stderr.strip()[:200])
                outcome = "blocked"
            else:
                vr = subprocess.run(["sh", "-c", f"{harness_bin()} verify {shlex.quote(fid)}"], cwd=root,
                                    capture_output=True, text=True, env=env)
                if vr.returncode == 0:
                    with open(root / "progress.md", "a") as fh:
                        fh.write(f"\n## {now()} {fid} PASS (harness run {run_id}, parallel worktree)\n"
                                 f"- merged from worktree branch {branch} and re-verified on main\n")
                    git(root, "add", "-A")
                    git(root, "commit", "-q", "-m", f"{fid}: {f['behavior']}")
                    outcome = "passing"
                else:
                    git(root, "reset", "-q", "--hard", start)
                    set_state(root, fid, "blocked", note="merge verify failed: " + tail(vr.stdout + vr.stderr, 6))
        else:
            set_state(root, fid, "blocked", note=tail(p.stdout + p.stderr, 6))
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", f"{fid}: blocked in parallel worktree")
        print(f"  {fid} {outcome}  (worktree {wt.relative_to(root)})")
        results.append((fid, outcome))
        subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=root, capture_output=True)
        subprocess.run(["git", "branch", "-D", branch], cwd=root, capture_output=True)
    monitor.live(run_id, {"type": "end", "results": results, "spend": {"usd": 0, "tokens": 0}, "down": {}})
    return 0 if all(o in ("passing", "awaiting_owner") for _, o in results) else 1


def cmd_run(a):
    root = need_root()
    cfg = load_cfg(root)
    if "routing" not in cfg["run"]:
        return fail("Old config: no run.routing", "this version routes work across agents and models",
                    "rerun `harness init --force` in a scratch copy and port run.agents/run.routing over")
    max_att = a.max_attempts or cfg["run"]["max_attempts"]
    budget = {"usd": a.budget if a.budget is not None else cfg["run"]["budget_usd"],
              "tokens": a.budget_tokens or cfg["run"].get("budget_tokens", 3_000_000)}
    if not has_head(root):
        return fail("No commits yet", "run rolls failed attempts back to the last commit", "make check && git add -A && git commit -m init")
    resume, sessions, start_att = None, {}, 0
    if getattr(a, "resume", False):
        sf = root / HDIR / "run_state.json"
        if sf.exists():
            try:
                resume = json.loads(sf.read_text())
            except ValueError:
                resume = None
        if resume:
            if git(root, "status", "--porcelain").strip():
                git(root, "reset", "-q", "--hard", resume.get("start", "HEAD"))
                git(root, "clean", "-q", "-fd")
            a.feature = a.feature or resume.get("feature")
            sessions = resume.get("sessions") or {}
            start_att = max(0, int(resume.get("attempt", 1)) - 1)
            print(f"resuming {resume.get('feature')} from attempt {start_att + 1} with {len(sessions)} saved session(s)")
    if git(root, "status", "--porcelain").strip():
        return fail("Working tree is dirty", "run rolls failed attempts back with git reset --hard, so uncommitted work would be lost",
                    "commit or stash first")
    feats0 = load_features(root)
    targets = [get(feats0, a.feature)] if a.feature else [x for x in feats0 if x["state"] in ("active", "not_started")][:a.max_features]
    plan_ok = plan_approved(root)
    unapproved = [x["id"] for x in targets if x.get("approved") is False] if not plan_ok else []
    if unapproved:
        return fail(f"Plan not approved: {', '.join(unapproved)}", "features from `harness spec` wait for the owner before tokens are spent",
                    "owner: review .harness/task-frame.json and .harness/plan.json, then run `harness approve plan`")
    run_id = f"{stamp()}-{uuid.uuid4().hex[:4]}"
    if getattr(a, "parallel", 1) > 1 and not a.feature:
        rc = run_parallel(root, cfg, a, max_att, budget, run_id)
        url = cfg["run"].get("webhook_url")
        if url:
            workbench.notify(url, {"event": "run_end", "run": run_id, "project": str(root), "ok": rc == 0})
        return rc
    router = Router(cfg["run"])
    spend, results = {"usd": 0.0, "tokens": 0}, []
    monitor.live(run_id, {"type": "start", "project": str(root), "pid": os.getpid(),
                          "max_attempts": max_att, "budget": budget})
    print(f"harness run {run_id}: budget ${budget['usd']:.2f} / {budget['tokens'] // 1000}k tokens, max {max_att} attempt(s) per feature")
    while len(results) < a.max_features and spend["usd"] < budget["usd"] and spend["tokens"] < budget["tokens"]:
        feats = load_features(root)
        if a.feature:
            f = get(feats, a.feature)
            if f["state"] == "passing" or results:
                break
        else:
            f = next((x for x in feats if x["state"] == "active"), None) or next((x for x in feats if x["state"] == "not_started"), None)
            if not f:
                break
        results.append((f["id"], run_feature(root, cfg, router, f["id"], max_att, spend, budget, run_id,
                                             sessions=sessions if a.feature == f["id"] else None,
                                             start_att=start_att if a.feature == f["id"] else 0)))
        a.feature, sessions, start_att, resume = None, {}, 0, None
    monitor.live(run_id, {"type": "end", "results": results, "spend": spend, "down": router.down})
    print(f"done: {results or 'nothing to do'}  spent ${spend['usd']:.2f} (known), {spend['tokens'] / 1000:.1f}k tokens")
    if router.down:
        print("unavailable this run: " + "; ".join(f"{k}: {v}" for k, v in router.down.items()))
    url = cfg["run"].get("webhook_url")
    if url:
        workbench.notify(url, {"event": "run_end", "run": run_id, "project": str(root), "results": results,
                               "spend": spend, "ok": all(o in ("passing", "awaiting_owner") for _, o in results)})
    return 0 if all(o in ("passing", "awaiting_owner") for _, o in results) else 1


def cmd_replay(a):
    root = need_root()
    recs = read_jsonl(root / HDIR / "trace.jsonl")
    runs = list(dict.fromkeys(r["run"] for r in recs))
    if not runs:
        print("no runs yet")
        return 0
    rid = a.run or runs[-1]
    rows = [r for r in recs if r["run"] == rid]
    print(f"run {rid}   (runs: {', '.join(runs[-5:])})")
    for r in rows:
        who = f"{r.get('agent')}:{r.get('model')}" if r.get("agent") else ""
        tok = r.get("tokens_in", 0) + r.get("tokens_out", 0)
        print(f"{r['ts']}  {r['feature']} #{r['attempt']} {r['step']:8} {'ok  ' if r['ok'] else 'FAIL'} {who:30} "
              f"{tok / 1000:6.1f}k ${r['cost_usd']:.3f}  {(r['detail'].splitlines() or [''])[0][:60]}")
    print(f"total ${sum(r['cost_usd'] for r in rows):.2f}, {sum(r.get('tokens_in', 0) + r.get('tokens_out', 0) for r in rows) / 1000:.1f}k tokens")
    return 0


def cmd_usage(a):
    """Per agent:model and role: calls, tokens, cost, and how often a maker attempt passed verification. Tune the ladder from this."""
    root = need_root()
    recs = read_jsonl(root / HDIR / "trace.jsonl")
    verified = {(r["run"], r["feature"], r["attempt"]): r["ok"] for r in recs if r["step"] == "verify"}
    rows = {}
    for r in recs:
        if r["step"] not in ("maker", "checker") or not r.get("agent"):
            continue
        k = (r["step"], f"{r['agent']}:{r['model']}", r.get("tier") or "-")
        s = rows.setdefault(k, {"calls": 0, "tok": 0, "usd": 0.0, "pass": 0})
        s["calls"] += 1
        s["tok"] += r.get("tokens_in", 0) + r.get("tokens_out", 0)
        s["usd"] += r["cost_usd"]
        s["pass"] += verified.get((r["run"], r["feature"], r["attempt"]), False) if r["step"] == "maker" else r["ok"]
    if not rows:
        print("no agent calls recorded yet")
        return 0
    print(f"{'role':8} {'agent:model':34} {'tier':7} {'calls':>5} {'pass%':>6} {'tok/call':>9} {'$ total':>8}")
    for (role, who, tier), s in sorted(rows.items()):
        print(f"{role:8} {who:34} {tier:7} {s['calls']:5} {100 * s['pass'] / s['calls']:5.0f}% {s['tok'] / s['calls'] / 1000:8.1f}k {s['usd']:8.2f}")
    print("\nTuning: a maker with pass% < 40 over 5+ calls in a tier is wasting tokens there. Raise that tier's start rung"
          "\n(feature `tier`) or swap the rung's first candidate. A cheap maker at ≥ 80% means a pricier rung isn't needed for that tier.")
    return 0


def cmd_monitor(a):
    if a.json:
        print(json.dumps(monitor.collect(), indent=2))
        return 0
    return monitor.serve(a.port, not a.no_open)


def cmd_agents(a):
    """Show configured agent CLIs and routing. --probe sends a 1-line prompt to each (tiny token cost) to catch quota/login problems."""
    root = need_root()
    run = load_cfg(root)["run"]
    router = Router(run)
    for name, ag in run.get("agents", {}).items():
        exe = shutil.which(ag["cmd"][0])
        line = f"  {name:8} {'installed' if exe else 'NOT INSTALLED':14}"
        if exe and a.probe:
            model = next((c.get("model") for rung in run["routing"]["maker"] + run["routing"]["checker"]
                          for c in rung if c["agent"] == name), None)
            res = router.call({"agent": name, "model": model}, "checker", "Reply with exactly: OK", root, 180)
            state = "OK" if res["ok"] else ("UNAVAILABLE" if res["unavailable"] else "ERROR")
            line += f" probe {state:11} {res['agent']}:{res['model']} {res['tokens_in'] + res['tokens_out']} tok  {tail_line(res['text'])[:70]}"
        print(line)
    for role in ("maker", "checker"):
        print(f"\n{role} ladder " + ("(tier easy starts at rung 0, normal at 1, hard at 2; each failed attempt climbs one rung):"
                                     if role == "maker" else "(rung 0, rung 1 for hard; always a different model family from the maker):"))
        for i, rung in enumerate(run["routing"][role]):
            print(f"  rung {i}: " + "  |  ".join(f"{c['agent']}:{c.get('model') or 'default'}" for c in rung))
    return 0



# ---------------------------------------------------------------- spec, plan, memory, handoff, eval, ci, mcp
def cmd_spec(a):
    """Validate a task frame + dependency plan, persist them, and turn the plan into unapproved features."""
    root = need_root()
    try:
        raw = Path(a.file).read_text() if a.file else sys.stdin.read()
        data = json.loads(raw)
    except (OSError, ValueError) as e:
        return fail("Spec is not valid JSON", str(e), "pass --file spec.json or pipe JSON on stdin")
    probs, ordered, ids = workbench.validate_spec(data)
    if probs:
        return fail("Spec is invalid", "\n".join(probs), "fix the task frame / plan and run `harness spec` again")
    fr = data["frame"]
    (root / HDIR / "task-frame.json").write_text(json.dumps(fr, indent=2) + "\n")
    items = ordered or [{"id": "T1", "change": fr["goal"], "evidence": "", "proof": fr["acceptance"], "deps": []}]
    (root / HDIR / "plan.json").write_text(json.dumps({"frame": "task-frame.json", "wave_order": [x["id"] for x in items],
                                                      "items": items}, indent=2) + "\n")
    feats = load_features(root)
    added = []
    for it in items:
        n = max([int(re.sub(r"\D", "", f["id"]) or 0) for f in feats] + [0]) + 1
        feat = {"id": f"F{n:02d}", "behavior": it["change"], "verification": it["proof"], "state": "not_started",
                "evidence": None, "plan": it["id"], "approved": False}
        if fr.get("allowed_paths"):
            feat["allowed_files"] = fr["allowed_paths"]
        if fr.get("forbidden_paths"):
            feat["forbidden_files"] = fr["forbidden_paths"]
        feats.append(feat)
        added.append(f"F{n:02d} <- {it['id']}: {it['change']}")
    save_features(root, feats)
    for line in added:
        print("added " + line)
    print("\nowner: review .harness/task-frame.json and .harness/plan.json, then run `harness approve plan`")
    return 0


def cmd_plan(a):
    root = need_root()
    for name in ("task-frame.json", "plan.json"):
        p = root / HDIR / name
        if p.exists():
            print(f"--- {name} ---")
            print(p.read_text().rstrip())
    if not (root / HDIR / "plan.json").exists():
        return fail("No plan", "run `harness spec --file spec.json` first", "write a task frame + plan, then pipe it to `harness spec`")
    return 0


def cmd_learn(a):
    root = need_root()
    path = root / workbench.LESSONS
    if a.retire:
        lines = path.read_text().splitlines() if path.exists() else []
        lessons = [i for i, x in enumerate(lines) if x.startswith("- ")]
        if not 1 <= a.retire <= len(lessons):
            return fail(f"No lesson {a.retire}", f"there are {len(lessons)} lessons", "`harness learn` lists them with numbers")
        removed = lines.pop(lessons[a.retire - 1])
        path.write_text("\n".join(lines) + "\n")
        print(f"retired: {removed}")
        return 0
    if a.text:
        workbench.append_lesson(root, a.text)
        print("lesson recorded")
        return 0
    if not path.exists():
        print("no lessons yet")
        return 0
    n = 0
    for line in path.read_text().splitlines():
        if line.startswith("- "):
            n += 1
            print(f"{n:3} {line}")
    return 0


def cmd_handoff(a):
    root = need_root()
    p = root / HDIR / ("handoff.json" if a.json else "handoff.md")
    if not p.exists():
        return fail("No handoff yet", "handoffs are generated at the end of `harness run`",
                    "run a feature with `harness run`")
    text = p.read_text().rstrip()
    print(json.dumps(json.loads(text), indent=2) if a.json else text)
    return 0


def cmd_eval(a):
    """Run golden checks k times each: pass@k and cost per passing task, written to .harness/eval_report.json."""
    root = need_root()
    evals_file = root / HDIR / "evals.json"
    if evals_file.exists():
        tasks = json.loads(evals_file.read_text()).get("tasks") or []
    else:
        tasks = [{"name": f["id"], "verify": f["verification"]} for f in load_features(root)]
    if not tasks:
        return fail("No eval tasks", ".harness/evals.json has no tasks and feature_list.json is empty",
                    'create .harness/evals.json with {"tasks": [{"name": "...", "verify": "cmd"}]}')
    k = a.k or 1
    trace = root / HDIR / "trace.jsonl"
    cost0 = sum(r.get("cost_usd", 0) for r in read_jsonl(trace))
    results = []
    for t in tasks:
        passes, secs = 0, 0.0
        for _ in range(k):
            t0 = time.time()
            rc, out, rec = run_cmd(t["verify"], root, note=f"eval {t['name']}")
            workbench.write_feedback(root, rec)
            secs += time.time() - t0
            passes += rc == 0
        results.append({"name": t["name"], "k": k, "passes": passes, "pass_rate": round(passes / k, 3),
                        "avg_s": round(secs / k, 2)})
    cost = round(sum(r.get("cost_usd", 0) for r in read_jsonl(trace)) - cost0, 4)
    total_pass = sum(r["passes"] for r in results)
    report = {"at": now(), "k": k, "tasks": results,
              "pass_rate": round(total_pass / max(1, k * len(results)), 3),
              "cost_per_pass": round(cost / total_pass, 4) if total_pass else None}
    (root / HDIR / "eval_report.json").write_text(json.dumps(report, indent=2) + "\n")
    if a.json:
        print(json.dumps(report, indent=2))
    else:
        for r in results:
            print(f"  {r['name']:24} {r['passes']}/{r['k']}  {r['pass_rate'] * 100:5.0f}%  {r['avg_s']:.1f}s")
        print(f"pass_rate={report['pass_rate']:.0%}  cost_per_pass=${report['cost_per_pass']}")
    return 0 if report["pass_rate"] == 1.0 else 1


def cmd_ci(a):
    """Headless CI gate: same clean-state checks, machine-readable report, non-zero exit on failure."""
    root = need_root()
    cfg = load_cfg(root)
    probs = check_problems(root, cfg, run_checks=True, strict=True)
    workbench.write_clean_state(root, probs)
    feats = load_features(root)
    counts = {s: sum(f["state"] == s for f in feats) for s in STATES}
    report = {"ok": not probs, "features": counts,
              "problems": [{"what": w, "why": y, "fix": x} for w, y, x in probs]}
    monitor.event({"type": "ci", "project": str(root), "ok": not probs, "detail": probs[0][0] if probs else "clean"})
    if a.json:
        print(json.dumps(report, indent=2))
    else:
        print(fmt(probs) if probs else "clean state: OK")
    return 0 if not probs else 1


MCP_TOOLS = [
    {"name": "harness_status", "description": "Feature states and what is next",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "harness_check", "description": "Run the clean-state gate (build, tests, debug leftovers, scope)",
     "inputSchema": {"type": "object", "properties": {"no_build": {"type": "boolean"}}}},
    {"name": "harness_add", "description": "Add a feature before changing the project: an observable behavior and a shell command that "
                                          "exits 0 only when it works. Starts it unless start is false",
     "inputSchema": {"type": "object", "properties": {"behavior": {"type": "string"}, "verify": {"type": "string"},
                                                      "start": {"type": "boolean"}},
                     "required": ["behavior", "verify"]}},
    {"name": "harness_start", "description": "Make a listed feature the active one before working on it",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "harness_verify", "description": "Run a feature's verification; the only path to passing",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
]


def cmd_mcp(a):
    """Minimal MCP stdio server (newline-delimited JSON-RPC) exposing status/check/add/start/verify."""
    if a.dir:
        os.chdir(a.dir)
    def handle(name, args):
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                if name == "harness_status":
                    rc = cmd_status(argparse.Namespace())
                elif name == "harness_check":
                    rc = cmd_check(argparse.Namespace(hook=False, no_build=bool(args.get("no_build")), strict=False))
                elif name == "harness_add":
                    # chat tools may run MCP servers outside their sandbox, so policy applies to the command here too
                    bad = denied_command(args.get("verify") or "", load_policy(need_root()))
                    rc = fail(*bad) if bad else cmd_add(argparse.Namespace(
                        behavior=args.get("behavior"), verify=args.get("verify"), tier=None, allow=None, forbid=None,
                        start=args.get("start", True)))
                elif name == "harness_start":
                    rc = cmd_start(argparse.Namespace(id=args.get("id")))
                elif name == "harness_verify":
                    rc = cmd_verify(argparse.Namespace(id=args.get("id")))
                else:
                    return f"unknown tool {name}", 1
        except SystemExit as e:
            return buf.getvalue().strip() or f"exit {e.code}", e.code if isinstance(e.code, int) else 1
        return buf.getvalue().strip(), int(rc or 0)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mid, method = msg.get("id"), msg.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "harness", "version": VERSION}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": MCP_TOOLS}
        elif method == "tools/call":
            params = msg.get("params") or {}
            text, rc = handle(params.get("name"), params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": rc != 0}
        elif mid is None:
            continue
        else:
            print(json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}}), flush=True)
            continue
        if mid is not None:
            print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}), flush=True)
    return 0



# ---------------------------------------------------------------- knowledge base
def cmd_kb(a):
    root = need_root()
    kbdir = root / HDIR / "kb"
    act = a.kb_action

    def body_from(args):
        if getattr(args, "file", None):
            return sys.stdin.read() if args.file == "-" else Path(args.file).read_text()
        return getattr(args, "body", None)

    try:
        if act == "add":
            body = body_from(a) or ""
            tags = [t.strip() for t in (a.tags or "").split(",") if t.strip()]
            eid = kb.add(kbdir, a.title, a.type, body, tags, a.owner or "", a.source or "", a.expires or "")
            print(f"added {eid}  (index rebuilt: .harness/kb/index.md)")
            return 0
        if act == "list":
            items = kb.entries(kbdir, include_archived=a.all)
            if a.json:
                print(json.dumps([{k: v for k, v in e.items() if k in
                                   ("id", "title", "type", "tags", "status", "owner", "updated", "expires")} for e in items], indent=2))
            else:
                if not items:
                    print("knowledge base is empty; add entries with `harness kb add \"<title>\" --type decision --file note.md`")
                for e in items:
                    print(f"  {e.get('id'):32} {e.get('type','?'):8} {e.get('status','?'):8} {e.get('title','')}")
            return 0
        if act == "show":
            x = kb.show(kbdir, a.id)
            if a.json:
                print(json.dumps(x, indent=2))
            else:
                print(kb._render(x["entry"], x["body"]))
            return 0
        if act == "update":
            tags = [t.strip() for t in a.tags.split(",") if t.strip()] if a.tags is not None else None
            kb.update(kbdir, a.id, title=a.title, body=body_from(a), tags=tags, status=a.status,
                      owner=a.owner, source=a.source, expires=a.expires)
            print(f"updated {a.id}  (index rebuilt)")
            return 0
        if act == "delete":
            res = kb.delete(kbdir, a.id, purge=a.purge)
            print(f"{res}: {a.id}")
            return 0
        if act == "search":
            hits = kb.search(kbdir, a.query)
            if a.json:
                print(json.dumps(hits, indent=2))
            else:
                for e in hits:
                    print(f"  {e.get('id'):32} {e.get('title','')}")
                if not hits:
                    print("no matches")
            return 0
        if act == "index":
            kb.rebuild_index(kbdir)
            print("rebuilt .harness/kb/index.md")
            return 0
        if act == "lint":
            v = kb.lint(kbdir)
            if a.json:
                print(json.dumps(v, indent=2))
            else:
                for w in v["warnings"]:
                    print(f"WARN:  {w}")
                for e in v["errors"]:
                    print(f"ERROR: {e}", file=sys.stderr)
                if not v["errors"] and not v["warnings"]:
                    print("kb lint: OK")
            return 1 if v["errors"] else 0
    except (ValueError, KeyError, OSError) as e:
        return fail(f"kb {act} failed", str(e), "run `harness kb list` and check arguments")
    return 0


# ---------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(prog="harness", description="Closed-loop harness for coding agents")
    ap.add_argument("--version", action="version", version=f"harness {VERSION}")
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("init", help="scaffold a project")
    p.add_argument("--dir", default=".")
    p.add_argument("--force", action="store_true", help="overwrite existing files")
    sp.add_parser("doctor", help="check required tools")
    sp.add_parser("status", help="feature states and what's next")
    p = sp.add_parser("add", help="add a feature")
    p.add_argument("--start", action="store_true", help="make it the active feature")
    p.add_argument("behavior", nargs="?")
    p.add_argument("--verify", help="shell command that exits 0 when the feature is done")
    p.add_argument("--tier", choices=list(TIERS), help="easy = start on the cheapest model rung, hard = start on the strongest")
    p.add_argument("--allow", action="append", metavar="GLOB", help="scope contract: paths allowed to change (repeatable)")
    p.add_argument("--forbid", action="append", metavar="GLOB", help="scope contract: paths that must never change (repeatable)")
    p = sp.add_parser("approve", help="OWNER ONLY: sign off a human gate, e.g. '<item>#design'")
    p.add_argument("key")
    p.add_argument("--note")
    p = sp.add_parser("verify", help="run a feature's verification; the only path to passing")
    p.add_argument("id")
    p = sp.add_parser("check", help="clean-state gate: feature list, debug leftovers, make check")
    p.add_argument("--hook", action="store_true", help="Claude Code Stop-hook mode")
    p.add_argument("--no-build", action="store_true", help="skip the check command")
    p.add_argument("--strict", action="store_true", help="promote warnings to blocking problems")
    sp.add_parser("guard", help="Claude Code PreToolUse hook (older projects; new ones use `hook`)")
    sp.add_parser("precommit", help="git pre-commit hook")
    p = sp.add_parser("run", help="maker -> verify -> gate -> checker -> commit | rollback")
    p.add_argument("--feature")
    p.add_argument("--max-features", type=int, default=1)
    p.add_argument("--max-attempts", type=int)
    p.add_argument("--budget", type=float, help="USD cap for the whole run (only CLIs that report cost count)")
    p.add_argument("--budget-tokens", type=int, help="token cap for the whole run (all CLIs)")
    p.add_argument("--parallel", type=int, default=1, help="run N independent features concurrently in git worktrees")
    p.add_argument("--resume", action="store_true", help="resume the feature/attempt saved in .harness/run_state.json")
    p = sp.add_parser("monitor", help="live dashboard of every harness run and session on this machine")
    p.add_argument("--port", type=int, default=7777)
    p.add_argument("--no-open", action="store_true", help="don't open a browser")
    p.add_argument("--json", action="store_true", help="print the dashboard state once and exit")
    sp.add_parser("usage", help="tokens, cost and pass rate per agent:model, role and tier (tune the routing)")
    p = sp.add_parser("agents", help="configured agent CLIs and the model ladder")
    p.add_argument("--probe", action="store_true", help="send each CLI a 1-line prompt to catch quota/login problems")
    p = sp.add_parser("replay", help="print a run's trace")
    p.add_argument("run", nargs="?")
    p = sp.add_parser("spec", help="validate a task frame + plan and add its features (unapproved until owner approves)")
    p.add_argument("--file", help="JSON file; default stdin")
    sp.add_parser("plan", help="show the task frame and plan")
    p = sp.add_parser("learn", help="record or retire a lesson injected into future maker prompts")
    p.add_argument("text", nargs="?")
    p.add_argument("--retire", type=int, metavar="N")
    p = sp.add_parser("handoff", help="show the generated handoff packet for the last run")
    p.add_argument("--json", action="store_true")
    p = sp.add_parser("eval", help="run golden checks k times: pass@k and cost per passing task")
    p.add_argument("--k", type=int, default=1)
    p.add_argument("--json", action="store_true")
    p = sp.add_parser("ci", help="headless CI gate with machine-readable report")
    p.add_argument("--json", action="store_true")
    p = sp.add_parser("mcp", help="MCP stdio server: status, check, add, start, verify")
    p.add_argument("--dir", help="project folder (chat tools start the server from anywhere)")
    p = sp.add_parser("connect", help="let chat tools run harness for you: " + ", ".join(connect.TOOLS))
    p.add_argument("tools", nargs="*", metavar="tool", help="default: all")
    p = sp.add_parser("hook", help="called by chat tools' hooks, not by people")
    p.add_argument("tool", choices=connect.TOOLS)
    p.add_argument("event", choices=("prompt", "tool", "stop"))
    p = sp.add_parser("start", help="make a feature the active one")
    p.add_argument("id")
    p = sp.add_parser("kb", help="per-repo knowledge base: add, list, show, update, delete, search, lint, index")
    ks = p.add_subparsers(dest="kb_action", required=True)
    k = ks.add_parser("add", help="add an entry"); k.add_argument("title")
    k.add_argument("--type", default="fact", choices=list(kb.TYPES)); k.add_argument("--body")
    k.add_argument("--file", help="markdown body file, or - for stdin"); k.add_argument("--tags", default="")
    k.add_argument("--owner"); k.add_argument("--source"); k.add_argument("--expires", help="YYYY-MM-DD review date")
    k = ks.add_parser("list", help="list entries"); k.add_argument("--all", action="store_true", help="include archived")
    k.add_argument("--json", action="store_true")
    k = ks.add_parser("show", help="show one entry"); k.add_argument("id"); k.add_argument("--json", action="store_true")
    k = ks.add_parser("update", help="update an entry"); k.add_argument("id")
    k.add_argument("--title"); k.add_argument("--body"); k.add_argument("--file")
    k.add_argument("--tags"); k.add_argument("--status", choices=list(kb.STATUSES))
    k.add_argument("--owner"); k.add_argument("--source"); k.add_argument("--expires")
    k = ks.add_parser("delete", help="archive an entry (or purge with --purge)"); k.add_argument("id")
    k.add_argument("--purge", action="store_true")
    k = ks.add_parser("search", help="search title, tags and body"); k.add_argument("query"); k.add_argument("--json", action="store_true")
    k = ks.add_parser("lint", help="check frontmatter, ids, links, expiry and index freshness"); k.add_argument("--json", action="store_true")
    ks.add_parser("index", help="rebuild index.md")
    a = ap.parse_args(argv)
    if a.cmd == "connect" and set(a.tools) - set(connect.TOOLS):
        ap.error(f"unknown tool; choose from {', '.join(connect.TOOLS)}")
    return globals()[f"cmd_{a.cmd}"](a)


if __name__ == "__main__":
    sys.exit(main())
