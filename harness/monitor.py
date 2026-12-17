"""Live telemetry and the `harness monitor` dashboard.

Every `harness run` (any project on this machine) appends events to ~/.harness/runs/<run>.jsonl:
start -> feature -> step_start/step ... -> end. Hooks from interactive sessions append to ~/.harness/events.jsonl.
The dashboard reads those files. Telemetry writes never raise: monitoring must not break a run.
The project's own .harness/trace.jsonl stays the source of truth; this is only a view.
"""
import json
import os
import re
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from harness import skills

DAY = 86400
SESSION_IDLE = 1800
_PROJECT = None  # default project folder for the Skills manager UI  # no hook for 30 min = idle (a long tool call, e.g. a render, fires no hooks while it runs)


def home():
    return Path(os.environ.get("HARNESS_HOME") or Path.home() / ".harness")


def _append(path, rec):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as fh:
            fh.write(json.dumps(dict(rec, t=time.time())) + "\n")
    except OSError:
        pass


def live(run_id, rec):
    _append(home() / "runs" / f"{run_id}.jsonl", dict(rec, run=run_id))


def event(rec):
    _append(home() / "events.jsonl", rec)


def session_ping(data, state, detail=""):
    """Interactive agent sessions (Claude Code hooks) heartbeat here: PreToolUse = working, Stop = waiting for you."""
    sid = data.get("session_id")
    if not sid or os.environ.get("HARNESS_ROLE"):  # agents inside `harness run` already show in their run's card
        return
    p = home() / "sessions" / f"{re.sub(r'[^A-Za-z0-9_-]', '', sid)}.json"
    try:
        cur = json.loads(p.read_text())
    except (OSError, ValueError):
        cur = {"session_id": sid, "started": time.time(), "tool_calls": 0}
    cur.update(project=data.get("cwd") or cur.get("project"), transcript=data.get("transcript_path") or cur.get("transcript"),
               state=state, detail=detail[:120], last_seen=time.time(), agent="claude-code")
    cur["tool_calls"] += state == "working"  # ponytail: read-modify-write, parallel tool calls can undercount by one
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur))
        os.replace(tmp, p)
    except OSError:
        pass


_TX = {}  # transcript path -> incremental parse state


def transcript_stats(path):
    """Tokens / model / title from a Claude Code transcript, parsing only bytes added since the last poll."""
    if not path:
        return {}
    st = _TX.setdefault(path, {"off": 0, "ids": set(), "tokens": 0, "model": None, "title": None, "turns": 0})
    try:
        with open(path, "rb") as fh:
            fh.seek(st["off"])
            chunk = fh.read()
    except OSError:
        return {}
    end = chunk.rfind(b"\n") + 1  # only complete lines; the rest is parsed next poll
    st["off"] += end
    for line in chunk[:end].splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "ai-title" and d.get("aiTitle"):
            st["title"] = d["aiTitle"]
        m = d.get("message") if d.get("type") == "assistant" else None
        if isinstance(m, dict) and m.get("usage") and m.get("id") not in st["ids"]:
            st["ids"].add(m.get("id"))  # one message spans several lines with the same usage
            u = m["usage"]
            st["tokens"] += u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("output_tokens", 0)
            st["model"] = m.get("model") or st["model"]
            st["turns"] += 1
    return {k: st[k] for k in ("tokens", "model", "title", "turns")}


def _read(path):
    out = []
    try:
        for line in path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass  # a line being written right now
    except OSError:
        pass
    return out


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, TypeError):
        return False


def summarize(lines, now):
    meta = next((x for x in lines if x.get("type") == "start"), {})
    end = next((x for x in lines if x.get("type") == "end"), None)
    steps = [x for x in lines if x.get("type") == "step"]
    status = "finished" if end else ("running" if _alive(meta.get("pid")) else "crashed")
    current = None
    if status == "running":
        st = [x for x in lines if x.get("type") == "step_start"]
        if st and (not steps or st[-1]["t"] >= steps[-1]["t"]):
            current = {k: st[-1].get(k) for k in ("step", "feature", "attempt", "agent", "model", "rung", "t")}
    features = {}
    for x in lines:
        if x.get("type") == "feature":
            features[x["feature"]] = {"id": x["feature"], "behavior": x.get("behavior", ""), "tier": x.get("tier"), "outcome": "running"}
        elif x.get("type") == "step" and x.get("step") in ("commit", "await", "rollback") and x.get("feature") in features:
            features[x["feature"]]["outcome"] = {"commit": "passing", "await": "awaiting_owner", "rollback": "blocked"}[x["step"]]
    if status == "crashed":
        for f in features.values():
            if f["outcome"] == "running":
                f["outcome"] = "interrupted"
    tok = sum(x.get("tokens_in", 0) + x.get("tokens_out", 0) for x in steps)
    return {
        "run": meta.get("run") or (lines[0].get("run") if lines else "?"),
        "project": meta.get("project", "?"), "profile": meta.get("profile", "?"), "pid": meta.get("pid"),
        "started": meta.get("t"), "ended": end.get("t") if end else (steps[-1]["t"] if steps and status != "running" else None),
        "status": status, "current": current, "max_attempts": meta.get("max_attempts"),
        "budget": meta.get("budget", {}), "tokens": tok, "usd": round(sum(x.get("cost_usd", 0) for x in steps), 4),
        "features": list(features.values()),
        "steps": [{k: x.get(k) for k in ("t", "feature", "attempt", "step", "ok", "agent", "model", "rung",
                                         "tokens_in", "tokens_out", "cost_usd", "seconds", "detail")} for x in steps[-60:]],
        "_all_steps": steps,
    }


def collect(now=None, limit=200):
    now = now or time.time()
    files = sorted((home() / "runs").glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    runs = [summarize(_read(p), now) for p in files]
    runs = [r for r in runs if r["started"]]
    day_steps = [s for r in runs for s in r.pop("_all_steps") if s.get("t", 0) >= now - DAY]
    verified = {(s["run"], s["feature"], s["attempt"]): s["ok"] for s in day_steps if s["step"] == "verify"}
    models, hourly = {}, [{"maker": 0, "checker": 0} for _ in range(24)]
    for s in day_steps:
        if s["step"] not in ("maker", "checker") or not s.get("agent"):
            continue
        k = f"{s['agent']}:{s['model']}"
        m = models.setdefault(k, {"model": k, "maker_calls": 0, "maker_pass": 0, "checker_calls": 0, "checker_pass": 0,
                                  "tokens": 0, "usd": 0.0, "seconds": 0.0})
        m[f"{s['step']}_calls"] += 1
        ok = verified.get((s["run"], s["feature"], s["attempt"]), False) if s["step"] == "maker" else s["ok"]
        m[f"{s['step']}_pass"] += bool(ok)
        t = s.get("tokens_in", 0) + s.get("tokens_out", 0)
        m["tokens"] += t
        m["usd"] += s.get("cost_usd", 0)
        m["seconds"] += s.get("seconds") or 0
        hourly[min(23, int((s["t"] - (now - DAY)) // 3600))][s["step"]] += t
    day_runs = [r for r in runs if (r["ended"] or now) >= now - DAY]
    outcomes = [f["outcome"] for r in day_runs for f in r["features"]]
    makers = [m for m in models.values() if m["maker_calls"]]
    events = [e for e in _read(home() / "events.jsonl")[-300:] if e.get("t", 0) >= now - DAY][-50:]
    sessions = []
    for p in (home() / "sessions").glob("*.json"):
        try:
            x = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if x.get("last_seen", 0) < now - DAY:
            continue
        quiet = now - x["last_seen"]
        x["status"] = "idle" if quiet > SESSION_IDLE else ("working" if x.get("state") == "working" else "waiting")
        x.update(transcript_stats(x.pop("transcript", None)))
        last_check = next((e for e in reversed(events) if e.get("session_id") == x["session_id"] and e["type"] == "session_check"), None)
        x["last_check"] = {"ok": last_check["ok"], "detail": last_check["detail"], "t": last_check["t"]} if last_check else None
        sessions.append(x)
    sessions.sort(key=lambda x: -x["last_seen"])
    kpi = {
        "active": sum(r["status"] == "running" for r in runs),
        "sessions_working": sum(x["status"] == "working" for x in sessions),
        "sessions_waiting": sum(x["status"] == "waiting" for x in sessions),
        "session_tokens_24h": sum(x.get("tokens") or 0 for x in sessions),
        "tokens_24h": sum(m["tokens"] for m in models.values()),
        "usd_24h": round(sum(m["usd"] for m in models.values()), 2),
        "maker_pass_24h": round(100 * sum(m["maker_pass"] for m in makers) / sum(m["maker_calls"] for m in makers)) if makers else None,
        "passing_24h": outcomes.count("passing"), "blocked_24h": outcomes.count("blocked"),
        "awaiting_24h": outcomes.count("awaiting_owner"),
    }
    return {"now": now, "home": str(home()), "kpi": kpi, "runs": runs[:50],
            "models": sorted(models.values(), key=lambda m: -m["tokens"]), "hourly": hourly, "events": events[::-1],
            "sessions": sessions}


class _Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise ValueError("request body too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def _project(self, qs, body=None):
        raw = (body or {}).get("project") or (qs.get("project") or [None])[0] or _PROJECT or os.getcwd()
        return str(Path(raw).expanduser().resolve())

    def _skill_route(self):
        u = urlparse(self.path)
        if not u.path.startswith("/api/skills"):
            return None
        parts = [unquote(x) for x in u.path.split("/") if x]
        qs = parse_qs(u.query)
        return parts, qs

    def do_GET(self):
        u = urlparse(self.path)
        if u.path.startswith("/api/state"):
            self._send(200, collect())
            return
        if u.path in ("/", "/index.html"):
            self._send(200, (Path(__file__).parent / "monitor.html").read_bytes(), "text/html; charset=utf-8")
            return
        if u.path in ("/skills", "/skills.html"):
            self._send(200, (Path(__file__).parent / "skills.html").read_bytes(), "text/html; charset=utf-8")
            return
        route = self._skill_route()
        if route:
            parts, qs = route
            try:
                project = self._project(qs)
                if len(parts) == 2:  # /api/skills
                    self._send(200, {"project_path": project, "global_path": str(skills.global_root()),
                                     "global": skills.list_skills("global"),
                                     "project": skills.list_skills("project", project)})
                elif len(parts) == 4:  # /api/skills/<scope>/<name>
                    self._send(200, skills.get_skill(parts[2], project, parts[3]))
                else:
                    self._send(404, {"error": "not found"})
            except FileNotFoundError as e:
                self._send(404, {"error": str(e)})
            except ValueError as e:
                self._send(400, {"error": str(e)})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        route = self._skill_route()
        if not route:
            self._send(404, {"error": "not found"})
            return
        parts, qs = route
        try:
            body = self._json_body()
            if len(parts) != 2:
                self._send(404, {"error": "not found"})
                return
            project = self._project(qs, body)
            out = skills.create_skill(body.get("scope"), project if body.get("scope") == "project" else None,
                                      body.get("name", ""), body.get("description", ""), body.get("body", ""))
            self._send(201, out)
        except FileExistsError as e:
            self._send(409, {"error": str(e)})
        except ValueError as e:
            self._send(422, {"error": str(e), "errors": str(e).split("; ")})
        except (OSError, KeyError, json.JSONDecodeError) as e:
            self._send(400, {"error": str(e)})

    def do_PUT(self):
        route = self._skill_route()
        if not route:
            self._send(404, {"error": "not found"})
            return
        parts, qs = route
        try:
            body = self._json_body()
            if len(parts) != 4:
                self._send(404, {"error": "not found"})
                return
            project = self._project(qs, body)
            out = skills.update_skill(parts[2], project if parts[2] == "project" else None, parts[3],
                                      description=body.get("description"), body=body.get("body"),
                                      content=body.get("content"))
            self._send(200, out)
        except FileNotFoundError as e:
            self._send(404, {"error": str(e)})
        except ValueError as e:
            self._send(422, {"error": str(e), "errors": str(e).split("; ")})
        except (OSError, KeyError, json.JSONDecodeError) as e:
            self._send(400, {"error": str(e)})

    def do_DELETE(self):
        route = self._skill_route()
        if not route:
            self._send(404, {"error": "not found"})
            return
        parts, qs = route
        try:
            if len(parts) != 4:
                self._send(404, {"error": "not found"})
                return
            project = self._project(qs)
            skills.delete_skill(parts[2], project if parts[2] == "project" else None, parts[3])
            self._send(200, {"deleted": parts[3], "scope": parts[2]})
        except FileNotFoundError as e:
            self._send(404, {"error": str(e)})
        except ValueError as e:
            self._send(400, {"error": str(e)})

    def log_message(self, *a):
        pass


def serve(port=7777, open_browser=True, project=None):
    global _PROJECT
    _PROJECT = project
    # ponytail: localhost only, no auth. Put it behind a real proxy + auth before exposing it to a network.
    srv = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print(f"harness monitor: {url}  (reading {home()}; Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
