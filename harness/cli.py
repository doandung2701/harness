"""harness: a closed loop around a coding agent.

Ideas from the Learn Harness Engineering course: the repo is the system of record, there is
one feature list, only verification sets a feature to passing, the maker never grades its
own work, every session ends clean, and every run writes a trace.
"""
import argparse
import datetime as dt
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from harness import monitor
from harness.agents import DEFAULT_ROUTING, TIERS, Router, default_agents, family, tail_line

PROFILES = Path(__file__).parent / "profiles"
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
                      "run `harness init --profile <app|video|roblox>` in the project root"))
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
    p = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True)
    out = p.stdout + p.stderr
    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(f"$ {cmd}\n{out}\nexit={p.returncode}\n")
    return p.returncode, out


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
    """Command that hooks call. Uses the installed binary if there is one, else this checkout."""
    w = shutil.which("harness")
    if w:
        return shlex.quote(w)
    pkg_parent = Path(__file__).resolve().parent.parent
    return f"env PYTHONPATH={shlex.quote(str(pkg_parent))} {shlex.quote(sys.executable)} -m harness"


def load_profile(name):
    p = PROFILES / name / "profile.json"
    if not p.exists():
        sys.exit(fail(f"Unknown profile {name}", "profiles live in harness/profiles/", f"pick one of: {', '.join(profile_names())}"))
    return json.loads(p.read_text())


def profile_names():
    return sorted(d.name for d in PROFILES.iterdir() if (d / "profile.json").exists())


# ---------------------------------------------------------------- init / doctor
def cmd_init(a):
    root = Path(a.dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    prof = load_profile(a.profile)
    pdir = PROFILES / a.profile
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

    files = pdir / "files"
    for src in sorted(files.rglob("*")):
        if src.is_file():
            rel = "/".join("." + c[4:] if c.startswith("dot-") else c for c in src.relative_to(files).parts)
            put(rel, src.read_text(), 0o755 if os.access(src, os.X_OK) else None)

    core = PROFILES / "_core"
    agents = ((core / "AGENTS.md").read_text().replace("{{PROFILE}}", a.profile)
              .replace("{{PROFILE_SECTION}}", (pdir / "agents.md").read_text().strip()))
    am = root / "AGENTS.md"
    if am.exists() and "<!-- harness -->" not in am.read_text() and not a.force:
        # keep the project's own rules and add the harness section under them
        am.write_text(am.read_text().rstrip() + "\n\n" + agents.replace("# AGENTS.md", "# Harness", 1))
        written.append("AGENTS.md (harness section appended)")
    else:
        put("AGENTS.md", agents)
    put("CLAUDE.md", "@AGENTS.md\n")
    put("progress.md", (core / "progress.md").read_text())
    put(FEATURES, json.dumps({"features": [dict(f, state="not_started", evidence=None)
                                           for f in prof["seed_features"]]}, indent=2) + "\n")

    bash = ",".join(f"Bash({c}:*)" for c in prof["agent_bash"] + ["git status", "git diff", "git log", "ls"])
    cfg = {
        "profile": a.profile,
        "commands": prof["commands"],
        "debug_patterns": prof["debug_patterns"],
        "run": {
            "max_attempts": 3,
            "timeout_s": prof.get("timeout_s", 3600),
            "budget_usd": 5.0,
            "budget_tokens": 3_000_000,
            "default_tier": "easy",
            "agents": default_agents(
                f"Read,Edit,Write,Glob,Grep,{bash}",
                "Read,Glob,Grep,Bash(git diff:*),Bash(git status:*),Bash(git log:*)"
                + "".join(f",Bash({c}:*)" for c in prof.get("checker_bash", []))),
            "routing": DEFAULT_ROUTING,
        },
    }
    put(f"{HDIR}/config.json", json.dumps(cfg, indent=2) + "\n")

    hb = harness_bin()
    ours = {"PreToolUse": [{"matcher": "Edit|Write|MultiEdit|NotebookEdit|Bash",
                            "hooks": [{"type": "command", "command": f"{hb} guard"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": f"{hb} check --hook"}]}]}
    sf = root / ".claude" / "settings.json"
    if sf.exists() and not a.force:
        try:
            st = json.loads(sf.read_text())
        except ValueError:
            st = None
        if st is None:
            skipped.append(".claude/settings.json (invalid JSON, add the hooks by hand)")
        elif " guard" in json.dumps(st.get("hooks", {})):
            skipped.append(".claude/settings.json")
        else:
            for ev, entries in ours.items():
                st.setdefault("hooks", {}).setdefault(ev, []).extend(entries)
            sf.write_text(json.dumps(st, indent=2) + "\n")
            written.append(".claude/settings.json (hooks merged)")
    else:
        put(".claude/settings.json", json.dumps({"hooks": ours}, indent=2) + "\n")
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
    add = [x for x in [f"{HDIR}/logs/", *prof.get("gitignore", [])] if x not in lines]
    if add:
        gi.write_text("\n".join(lines + add) + "\n")

    print(f"harness init: profile '{a.profile}' in {root}")
    for w in written:
        print(f"  + {w}")
    for s in skipped:
        print(f"  = {s}  (already exists, kept. Merge it by hand or rerun with --force)")
    print("\nDoctor:")
    rc = doctor(root, prof)
    print("\nNext:\n  1. fix any MISSING tools above\n  2. make setup && make check"
          "\n  3. harness add \"<observable behavior>\" --verify \"<command>\"   (at least 3 features)"
          "\n  4. git add -A && git commit -m 'harness init'\n  5. harness run   (or work interactively in claude)")
    return rc


def doctor(root, prof):
    core = [
        {"name": "git", "cmd": ["git", "--version"], "why": "checkpoints and rollback", "fix": "xcode-select --install"},
        {"name": "make", "cmd": ["make", "--version"], "why": "setup/dev/test/check verbs", "fix": "xcode-select --install"},
    ] + [{"name": n, "cmd": [n, "--version"], "optional": True, "why": "agent CLI for `harness run` (at least one)",
           "fix": f"install {n}, or drop it from run.routing"} for n in ("claude", "codex", "agy", "cursor-agent")]
    missing = 0
    for t in core + prof["tools"]:
        if t.get("when") and not (root / t["when"]).exists():
            print(f"  SKIP     {t['name']:12} (no {t['when']}/ yet)")
            continue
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
    root = need_root()
    return doctor(root, load_profile(load_cfg(root)["profile"]))


# ---------------------------------------------------------------- features
def cmd_status(a):
    root = need_root()
    feats = load_features(root)
    print(f"profile: {load_cfg(root)['profile']}   root: {root}")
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
    if a.template:
        tpls = load_profile(load_cfg(root)["profile"]).get("feature_templates", {})
        if a.template not in tpls:
            return fail(f"No template '{a.template}'", "templates come from the profile", f"available: {', '.join(tpls) or 'none'}")
        kv = dict(x.split("=", 1) for x in a.set)
        try:
            new = [(t["behavior"].format(**kv), t["verification"].format(**{k: shlex.quote(v) for k, v in kv.items()}),
                    a.tier or t.get("tier")) for t in tpls[a.template]]
        except KeyError as e:
            return fail(f"Template '{a.template}' needs --set {e.args[0]}=...", "it is used in the template text", f"add --set {e.args[0]}=<value>")
    elif a.behavior and a.verify:
        new = [(a.behavior, a.verify, a.tier)]
    else:
        return fail("Nothing to add", "give a behavior and --verify, or --template", 'harness add "<behavior>" --verify "<cmd>"')
    for behavior, verify, tier in new:
        n = max([int(re.sub(r"\D", "", f["id"]) or 0) for f in feats] + [0]) + 1
        feat = {"id": f"F{n:02d}", "behavior": behavior, "verification": verify, "state": "not_started", "evidence": None}
        if tier:
            feat["tier"] = tier
        feats.append(feat)
        print(f"added F{n:02d}{f' [{tier}]' if tier else ''}: {behavior}")
    save_features(root, feats)
    return 0


def cmd_approve(a):
    """Owner sign-off for a human gate (storyboard looked at, mix listened to). Agents are blocked from running it."""
    root = need_root()
    with open(root / HDIR / "approvals.jsonl", "a") as fh:
        fh.write(json.dumps({"key": a.key, "at": now(), "note": a.note or ""}) + "\n")
    print(f"approved: {a.key}")
    return 0


def run_verification(root, f):
    log = root / HDIR / "logs" / f"{f['id']}-{stamp()}.log"
    rc, out = sh(f["verification"], root, log)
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


def check_problems(root, cfg, run_cmd=True):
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
    for rel, line in added_lines(root):
        for pat in cfg["debug_patterns"]:
            if pat in line:
                probs.append((f"debug leftover `{pat}` in {rel}: {line.strip()[:100]}",
                              "a session must end without debug code", "remove it or turn it into real logging"))
    if run_cmd and cfg["commands"].get("check"):
        log = root / HDIR / "logs" / f"check-{stamp()}.log"
        rc, out = sh(cfg["commands"]["check"], root, log)
        if rc:
            probs.append((f"`{cfg['commands']['check']}` failed (exit {rc}):\n{tail(out, 30)}",
                          "build and tests must pass at the end of every session",
                          f"fix the failure; full log in {log.relative_to(root)}"))
    return probs


def fmt(probs):
    return "\n\n".join(f"WHAT: {w}\nWHY:  {y}\nFIX:  {x}" for w, y, x in probs)


def cmd_check(a):
    data = {}
    if a.hook:  # Claude Code Stop hook
        data = read_stdin_json()
        monitor.session_ping(data, "waiting", "turn finished")
        # ponytail: if the agent keeps failing, it is allowed to stop on the 2nd try (stop_hook_active) so it can't loop forever
        if os.environ.get("HARNESS_ROLE") == "checker" or data.get("stop_hook_active"):
            return 0
    root = need_root()
    if a.hook and not git(root, "status", "--porcelain").strip():
        return 0  # nothing changed this session
    probs = check_problems(root, load_cfg(root), run_cmd=not a.no_build)
    monitor.event({"type": "session_check" if a.hook else "check", "project": str(root), "ok": not probs,
                   "detail": probs[0][0] if probs else "clean", "session_id": data.get("session_id")})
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


def cmd_guard(a):
    """PreToolUse hook: feature_list.json and .harness/ are owned by the harness."""
    data = read_stdin_json()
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
    if tool in WRITE_TOOLS:
        p = (cwd / (inp.get("file_path") or inp.get("notebook_path") or "")).resolve()
        if p == root / FEATURES or root / HDIR in p.parents:
            return block(f"Direct edit of {p.relative_to(root)}",
                         "the harness owns feature state. Only `harness verify` can set a feature to passing",
                         "use `harness add` for new features and `harness verify <id>` to finish one")
    elif tool == "Bash":
        c = inp.get("command", "").strip()
        if re.search(r"\bharness\s+approve\b", c):
            return block("Agent tried to approve", "approvals are the owner's sign-off on things only a human can judge",
                         "stop and ask the owner to review it and run `harness approve` themselves")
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
    if probs:
        print("harness pre-commit rejected this commit:\n\n" + fmt(probs), file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------- loop
MAKER = """You are the MAKER in a harness loop. First read AGENTS.md and the end of progress.md.

Implement exactly one feature:
  id: {id}
  behavior: {behavior}
  done means this command exits 0: `{verification}`

Rules:
- Work only on this feature. No unrelated refactors.
- Run the verification command yourself until it passes.
- Never edit feature_list.json or .harness/. The harness owns them.
- Never weaken, skip or delete tests to get green. Never hardcode outputs to satisfy the check.
- Do not commit. The harness commits after an independent review.
- Leave no debug code.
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

Everything you need is below. Don't run shell commands. You may open files to confirm something
(content such as episodes/renders is often gitignored and only visible by reading the files named in the verification command).
Cite file:line for every defect. End with exactly one line: VERDICT: PASS or VERDICT: FAIL

--- verification output (tail) ---
{verify_out}
--- change (git diff, harness files excluded{truncated}) ---
{diff}"""


def owned_snapshot(root):
    """Bytes of every harness-owned file. Any agent CLI (not only Claude with hooks) gets reverted if it touches them."""
    paths = [root / FEATURES] + [p for p in (root / HDIR).rglob("*")
                                 if p.is_file() and "logs" not in p.relative_to(root / HDIR).parts]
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


def run_feature(root, cfg, router, fid, max_att, spend, budget, run_id):
    trace, notes = [], []

    def tr(att, step, ok, res=None, detail=""):
        res = res or {}
        rec = {"ts": now(), "run": run_id, "feature": fid, "attempt": att, "step": step, "ok": ok,
               "agent": res.get("agent"), "model": res.get("model"), "rung": res.get("rung"), "tier": tier,
               "tokens_in": res.get("tokens_in", 0), "tokens_out": res.get("tokens_out", 0),
               "cost_usd": round(res.get("cost_usd", 0.0), 4), "seconds": res.get("seconds"), "detail": detail[:500]}
        trace.append(rec)
        monitor.live(run_id, dict(rec, type="step"))
        who = f"{res['agent']}:{res['model']}" if res.get("agent") else ""
        tok = f"{(rec['tokens_in'] + rec['tokens_out']) / 1000:.1f}k tok" if res.get("agent") else ""
        print(f"  {fid} #{att} {step:8} {'ok  ' if ok else 'FAIL'} {who:30} {tok:12} {detail.splitlines()[0][:60] if detail else ''}")

    def finish(outcome, att, msg):
        # written after the rollback so failed attempts stay in the record
        with open(root / HDIR / "trace.jsonl", "a") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in trace)
        with open(root / "progress.md", "a") as fh:
            fh.write(f"\n## {now()} {fid} {outcome} (harness run {run_id}, {att} attempt(s))\n" + "\n".join(notes) + "\n")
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
            res = router.call(cand, role, prompt, root, cfg["run"].get("timeout_s", 3600))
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
    for att in range(1, max_att + 1):
        cur_att[0] = att
        f = get(load_features(root), fid)
        if over_budget():
            feedback = f"budget exhausted (${spend['usd']:.2f}, {spend['tokens']} tokens)"
            tr(att, "budget", False, detail=feedback)
            break
        fb = f"\nThe previous attempt failed. Fix this:\n{feedback}\n" if feedback else ""
        snap = owned_snapshot(root)
        res = call("maker", base_rung + att - 1, MAKER.format(**f, feedback=fb))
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
    notes.append(f"- rolled back to {start[:8]}\n- blocker: {tail(feedback, 8)}")
    tr(att, "rollback", False, detail=feedback)
    finish("BLOCKED", att, f"{fid}: blocked after {att} attempt(s)")
    return "blocked"


def cmd_run(a):
    root = need_root()
    cfg = load_cfg(root)
    if "routing" not in cfg["run"]:
        return fail("Old config: no run.routing", "this version routes work across agents and models",
                    "rerun `harness init --profile <p> --force` in a scratch copy and port run.agents/run.routing over")
    max_att = a.max_attempts or cfg["run"]["max_attempts"]
    budget = {"usd": a.budget if a.budget is not None else cfg["run"]["budget_usd"],
              "tokens": a.budget_tokens or cfg["run"].get("budget_tokens", 3_000_000)}
    if not has_head(root):
        return fail("No commits yet", "run rolls failed attempts back to the last commit", "make check && git add -A && git commit -m init")
    if git(root, "status", "--porcelain").strip():
        return fail("Working tree is dirty", "run rolls failed attempts back with git reset --hard, so uncommitted work would be lost",
                    "commit or stash first")
    run_id = f"{stamp()}-{uuid.uuid4().hex[:4]}"
    router = Router(cfg["run"])
    spend, results = {"usd": 0.0, "tokens": 0}, []
    monitor.live(run_id, {"type": "start", "project": str(root), "profile": cfg["profile"], "pid": os.getpid(),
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
        results.append((f["id"], run_feature(root, cfg, router, f["id"], max_att, spend, budget, run_id)))
    monitor.live(run_id, {"type": "end", "results": results, "spend": spend, "down": router.down})
    print(f"done: {results or 'nothing to do'}  spent ${spend['usd']:.2f} (known), {spend['tokens'] / 1000:.1f}k tokens")
    if router.down:
        print("unavailable this run: " + "; ".join(f"{k}: {v}" for k, v in router.down.items()))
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


# ---------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(prog="harness", description="Closed-loop harness for coding agents")
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("init", help="scaffold a project for a profile")
    p.add_argument("--profile", required=True, choices=profile_names())
    p.add_argument("--dir", default=".")
    p.add_argument("--force", action="store_true", help="overwrite existing files")
    sp.add_parser("profiles", help="list profiles")
    sp.add_parser("doctor", help="check required tools for this project's profile")
    sp.add_parser("status", help="feature states and what's next")
    p = sp.add_parser("add", help="add a feature, or a profile template's features")
    p.add_argument("behavior", nargs="?")
    p.add_argument("--verify", help="shell command that exits 0 when the feature is done")
    p.add_argument("--template", help="profile feature template, e.g. episode")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="template value, e.g. ep=projects/x/y")
    p.add_argument("--tier", choices=list(TIERS), help="easy = start on the cheapest model rung, hard = start on the strongest")
    p = sp.add_parser("approve", help="OWNER ONLY: sign off a human gate, e.g. '<episode>#storyboard'")
    p.add_argument("key")
    p.add_argument("--note")
    p = sp.add_parser("verify", help="run a feature's verification; the only path to passing")
    p.add_argument("id")
    p = sp.add_parser("check", help="clean-state gate: feature list, debug leftovers, make check")
    p.add_argument("--hook", action="store_true", help="Claude Code Stop-hook mode")
    p.add_argument("--no-build", action="store_true", help="skip the check command")
    sp.add_parser("guard", help="Claude Code PreToolUse hook")
    sp.add_parser("precommit", help="git pre-commit hook")
    p = sp.add_parser("run", help="maker -> verify -> gate -> checker -> commit | rollback")
    p.add_argument("--feature")
    p.add_argument("--max-features", type=int, default=1)
    p.add_argument("--max-attempts", type=int)
    p.add_argument("--budget", type=float, help="USD cap for the whole run (only CLIs that report cost count)")
    p.add_argument("--budget-tokens", type=int, help="token cap for the whole run (all CLIs)")
    p = sp.add_parser("monitor", help="live dashboard of every harness run and session on this machine")
    p.add_argument("--port", type=int, default=7777)
    p.add_argument("--no-open", action="store_true", help="don't open a browser")
    p.add_argument("--json", action="store_true", help="print the dashboard state once and exit")
    sp.add_parser("usage", help="tokens, cost and pass rate per agent:model, role and tier (tune the routing)")
    p = sp.add_parser("agents", help="configured agent CLIs and the model ladder")
    p.add_argument("--probe", action="store_true", help="send each CLI a 1-line prompt to catch quota/login problems")
    p = sp.add_parser("replay", help="print a run's trace")
    p.add_argument("run", nargs="?")
    a = ap.parse_args(argv)
    if a.cmd == "profiles":
        for n in profile_names():
            print(f"{n:8} {load_profile(n)['description']}")
        return 0
    return globals()[f"cmd_{a.cmd}"](a)


if __name__ == "__main__":
    sys.exit(main())
