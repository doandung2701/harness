"""Agent adapters (claude, codex, agy, cursor, or any CLI) and model routing.

How the token spend stays balanced against quality:
- Deterministic checks go first (verification command, clean-state gate). They're free, so a cheap model's
  mistakes cost little: they're caught before any LLM review.
- The maker climbs a ladder: attempt 1 uses the feature's tier rung, and each failed attempt moves one rung up.
  Easy work stays on cheap models, and hard work starts higher instead of wasting a cheap try.
- When a model hits its limit, the same model is tried through another CLI first (claude sonnet -> agy's
  claude-sonnet), then one step stronger (same CLI first), and so on up the vendor's line. Only after that
  does the rung's next candidate take over. A login/API-key failure takes the whole CLI out.
- The reviewer is a different model family from the maker (independent judgment), and it's kept cheap because
  it only judges honesty. Correctness was already proven by the verification command.
- Every call records agent, model, tokens and cost in the trace. `harness usage` shows pass rate per rung,
  so the ladder gets tuned from data instead of guesses.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import time

UNAVAILABLE = re.compile(r"usage limit|rate.?limit|quota|429|insufficient.{0,20}credit|authentication required|not logged in|"
                         r"please log ?in|run .{0,20}login|api key", re.I)
AUTH = re.compile(r"authentication|not logged in|log ?in|api key|credit", re.I)  # the whole CLI is out, not one model
TIERS = {"easy": 0, "normal": 1, "hard": 2}


def default_agents(maker_tools, checker_tools):
    """Command templates. {prompt} and {model} are filled in; model_args are dropped when no model is set."""
    return {
        "claude": {"parse": "claude", "cmd": ["claude", "-p", "{prompt}", "--output-format", "json"],
                   "model_args": ["--model", "{model}"], "resume_args": ["--resume", "{session}"],
                   "maker_args": ["--max-turns", "60", "--allowedTools", maker_tools],
                   "checker_args": ["--max-turns", "20", "--allowedTools", checker_tools]},
        "codex": {"parse": "codex", "cmd": ["codex", "exec", "--json", "--skip-git-repo-check"],
                  "model_args": ["-m", "{model}"],
                  "maker_args": ["-s", "workspace-write"], "checker_args": ["-s", "read-only"], "tail": ["{prompt}"]},
        "agy": {"parse": "agy", "cmd": ["agy", "-p", "{prompt}", "--output-format", "json"],
                "model_args": ["--model", "{model}"],
                "maker_args": ["--dangerously-skip-permissions"], "checker_args": ["--mode", "plan"]},
        "cursor": {"parse": "generic", "cmd": ["cursor-agent", "-p", "{prompt}", "--output-format", "json"],
                   "model_args": ["--model", "{model}"], "maker_args": ["--force"], "checker_args": []},
        "grok": {"parse": "generic", "cmd": ["grok", "-p", "{prompt}", "--output-format", "json"],
                 "model_args": ["--model", "{model}"], "maker_args": [], "checker_args": []},
    }


# Rung = list of interchangeable candidates, cheapest rung first. Edit in .harness/config.json -> run.routing.
DEFAULT_ROUTING = {
    "maker": [
        [{"agent": "agy", "model": "gemini-4-neon-low"}, {"agent": "claude", "model": "haiku"}],
        [{"agent": "claude", "model": "sonnet"}, {"agent": "codex"}, {"agent": "agy", "model": "gemini-4-neon-high"}],
        [{"agent": "claude", "model": "opus"}, {"agent": "agy", "model": "claude-opus-5-5-high"}, {"agent": "codex"}],
    ],
    "checker": [
        [{"agent": "claude", "model": "haiku"}, {"agent": "agy", "model": "gemini-4-neon-low"}, {"agent": "codex"}],
        [{"agent": "claude", "model": "sonnet"}, {"agent": "agy", "model": "gemini-4-neon-high"}, {"agent": "codex"}],
    ],
}


# Same-vendor models, weakest first. Each row is one model and its id on every CLI that serves it.
# Edit in .harness/config.json -> run.equivalents.
DEFAULT_EQUIVALENTS = [
    [{"claude": "haiku"}, {"claude": "sonnet", "agy": "claude-sonnet-5-5-medium"},
     {"claude": "opus", "agy": "claude-opus-5-5-high"}],
    [{"agy": "gemini-4-neon-low"}, {"agy": "gemini-4-neon-medium"}, {"agy": "gemini-4-neon-high"}],
]


def substitutes(cand, equivalents):
    """Where to go when `cand` is out: the same model on other CLIs, then one step stronger (same CLI first,
    then other CLIs), and so on up. Never a weaker model: a limit shouldn't cost quality.
    claude:haiku -> claude:sonnet -> agy:claude-sonnet -> claude:opus -> agy:claude-opus."""
    a, m = cand["agent"], cand.get("model")
    for rows in equivalents:
        i = next((i for i, row in enumerate(rows) if row.get(a) == m), None)
        if i is None:
            continue
        out = []
        for row in rows[i:]:
            out += [{"agent": b, "model": x} for b, x in sorted(row.items(), key=lambda kv: kv[0] != a)]
        return [c for c in out if c != {"agent": a, "model": m}]
    return []


def family(agent, model):
    """Model vendor. The reviewer must come from a different one than the maker."""
    m = (model or "").lower()
    for key, fam in (("claude", "anthropic"), ("haiku", "anthropic"), ("sonnet", "anthropic"), ("opus", "anthropic"),
                     ("gemini", "google"), ("gpt", "openai"), ("codex", "openai")):
        if key in m:
            return fam
    return {"claude": "anthropic", "codex": "openai", "agy": "google"}.get(agent, agent)


class Router:
    def __init__(self, run_cfg):
        self.agents = run_cfg["agents"]
        self.routing = run_cfg["routing"]
        self.equivalents = run_cfg.get("equivalents", DEFAULT_EQUIVALENTS)
        self.sandbox = run_cfg.get("sandbox") or ""  # command prefix, e.g. "sandbox-exec -f profile.sb"
        self.down = {}  # "agent", "agent:model" or "role:agent" -> reason, for the rest of this run

    def available(self, c, role=""):
        a = self.agents.get(c["agent"])
        if not a:
            return False
        if {c["agent"], f"{role}:{c['agent']}", f"{c['agent']}:{c.get('model')}"} & self.down.keys():
            return False
        if not shutil.which(a["cmd"][0]):
            self.down[c["agent"]] = f"{a['cmd'][0]} not installed"
            return False
        return True

    def pick(self, role, rung, avoid_family=None):
        """First available candidate at `rung` or above. A reviewer prefers a family other than the maker's."""
        ladder = self.routing[role]
        for r in range(min(rung, len(ladder) - 1), len(ladder)):
            cands = []
            for c in ladder[r]:  # an unavailable candidate is replaced in place by its substitutes
                for s in [c] + ([] if self.available(c, role) else substitutes(c, self.equivalents)):
                    if s not in cands and self.available(s, role):
                        cands.append(s)
            if avoid_family:
                cands = [c for c in cands if family(c["agent"], c.get("model")) != avoid_family] or cands
            if cands:
                return r, cands[0]
        return None, None

    def call(self, cand, role, prompt, cwd, timeout, session=None):
        a = self.agents[cand["agent"]]
        model = cand.get("model")
        resume = a.get("resume_args", []) if session and a.get("resume_args") else []
        argv = a["cmd"] + (a.get("model_args", []) if model else []) + resume + a.get(f"{role}_args", []) + a.get("tail", [])
        argv = [x.replace("{prompt}", prompt).replace("{model}", model or "").replace("{session}", session or "") for x in argv]
        if self.sandbox:
            argv = shlex.split(self.sandbox) + argv
        t0 = time.time()
        try:
            p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                               env=dict(os.environ, HARNESS_ROLE=role), stdin=subprocess.DEVNULL)
            out, err, rc = p.stdout, p.stderr, p.returncode
        except subprocess.TimeoutExpired:
            out, err, rc = "", f"timed out after {timeout}s", 124
        text, ok, cost, tin, tout, new_session = parse(a.get("parse", "generic"), out, err, rc)
        unavailable = not ok and bool(UNAVAILABLE.search(text + "\n" + err))
        reason = ""
        if unavailable:
            reason = tail_line(text or err)
            self.down[cand["agent"] if AUTH.search(reason) else f"{cand['agent']}:{model}"] = reason
        return {"text": text, "ok": ok, "unavailable": unavailable, "reason": reason, "cost_usd": cost, "tokens_in": tin,
                "tokens_out": tout, "agent": cand["agent"], "model": model or "default", "seconds": round(time.time() - t0, 1),
                "session": new_session}


def tail_line(s):
    lines = [x for x in s.strip().splitlines() if x.strip()]
    return lines[-1][:200] if lines else ""


def parse(kind, out, err, rc):
    """-> (text, ok, cost_usd, tokens_in, tokens_out, session_id). Cache reads aren't counted as input: they cost ~10%."""
    try:
        if kind == "claude":
            j = json.loads(out)
            u = j.get("usage") or {}
            return (str(j.get("result", "")), rc == 0 and not j.get("is_error"), float(j.get("total_cost_usd") or 0),
                    u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0), u.get("output_tokens", 0),
                    j.get("session_id"))
        if kind == "agy":
            j = json.loads(out)
            u = j.get("usage") or {}
            return (str(j.get("response", "")) or err, rc == 0 and j.get("status") == "SUCCESS", 0.0,
                    u.get("input_tokens", 0), u.get("output_tokens", 0) + u.get("thinking_tokens", 0),
                    j.get("session_id") or j.get("conversation_id"))
        if kind == "codex":
            text, tin, tout, errs, sid = "", 0, 0, [], None
            for line in out.splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                t = e.get("type")
                if t == "thread.started":
                    sid = e.get("thread_id")
                elif t == "item.completed" and (e.get("item") or {}).get("type") == "agent_message":
                    text = e["item"].get("text", "")
                elif t == "turn.completed":
                    u = e.get("usage") or {}
                    tin += u.get("input_tokens", 0)
                    tout += u.get("output_tokens", 0)
                elif t in ("error", "turn.failed"):
                    errs.append(e.get("message") or (e.get("error") or {}).get("message", ""))
            return text or "\n".join(errs) or err, rc == 0 and not errs, 0.0, tin, tout, sid
        j = json.loads(out)
        text = next((str(j[k]) for k in ("result", "response", "text", "output") if k in j), out)
        return text, rc == 0 and not j.get("is_error"), float(j.get("total_cost_usd") or 0), 0, 0, j.get("session_id")
    except (ValueError, AttributeError, TypeError):
        return (out + err).strip(), rc == 0, 0.0, 0, 0, None
