"""Chat integrations: each tool's hook payloads -> one shape, our answer -> each tool's format, and the config files.

The owner only chats. Hooks make harness run on every prompt, every edit/command and every end of turn;
MCP lets the model call harness itself. Payload shapes were captured from codex 0.172 and agy 1.6;
Cursor's were read from the cursor-agent 2026.11 bundle.
"""
import json
import re
import shlex

TOOLS = ("claude", "codex", "agy", "cursor")
HOOK_FILES = (".claude/settings.json", ".codex/hooks.json", ".codex/config.toml", ".agents/hooks.json", ".cursor/hooks.json")
EVENTS = {
    "claude": {"UserPromptSubmit": "prompt", "PreToolUse": "tool", "Stop": "stop"},
    "codex": {"UserPromptSubmit": "prompt", "PreToolUse": "tool", "Stop": "stop"},
    "agy": {"PreInvocation": "prompt", "PreToolUse": "tool", "Stop": "stop"},
    "cursor": {"beforeSubmitPrompt": "prompt", "preToolUse": "tool", "stop": "stop"},
}
MATCHER = {"claude": "Edit|Write|MultiEdit|NotebookEdit|Bash", "codex": "Bash|apply_patch",
           "agy": "run_command|.*(write|edit|replace|create|delete|move).*"}
TIMEOUT = {"prompt": 20, "tool": 20, "stop": 900}  # seconds; stop runs the project's build and tests
WRITE_NAME = re.compile(r"write|edit|replace|create|delete|move", re.I)
PATCH_FILE = re.compile(r"^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$", re.M)


# ---------------------------------------------------------------- payloads
def normalize(tool, d):
    """Any tool's payload -> the Claude-shaped fields the guard and gate read, plus `calls` = [(name, input)]."""
    if tool in ("claude", "codex"):
        name, inp = d.get("tool_name", ""), d.get("tool_input") or {}
        out = dict(d)
        if name == "apply_patch":
            out["calls"] = [("Write", {"file_path": p}) for p in PATCH_FILE.findall(inp.get("command") or "")]
        else:
            out["calls"] = [(name, inp)]
        return out
    if tool == "agy":
        call = d.get("toolCall") or {}
        name, args = call.get("name", ""), call.get("args") or {}
        out = {"session_id": d.get("conversationId"), "cwd": d.get("cwd") or (d.get("workspacePaths") or [None])[0],
               "stop_hook_active": bool(d.get("continuationActive")),
               "skip": d.get("invocationNum", 0) != 0 or d.get("terminationReason", "NO_TOOL_CALL") != "NO_TOOL_CALL"}
        command = args.get("CommandLine") if name == "run_command" else None
    else:
        name, args = d.get("tool_name", ""), d.get("tool_input") or {}
        out = {"session_id": d.get("conversation_id"), "cwd": d.get("cwd") or (d.get("workspace_roots") or [None])[0],
               "stop_hook_active": (d.get("loop_count") or 0) > 0, "skip": d.get("status", "completed") != "completed"}
        command = args.get("command") if name == "Shell" else None
    if command is not None:
        out["calls"] = [("Bash", {"command": command})]
    elif WRITE_NAME.search(name) and not name.startswith("MCP"):
        out["calls"] = [("Write", {"file_path": v}) for k, v in args.items()
                        if isinstance(v, str) and re.search(r"(path|file|destination)$", k, re.I)]
    else:
        out["calls"] = []
    return out


def reply(tool, event, text="", blocked=False):
    """-> (stdout, stderr, exit code) in the format this tool understands."""
    if tool in ("claude", "codex"):
        if blocked:
            return "", text, 2
        return (text if event == "prompt" else ""), "", 0  # codex rejects plain stdout on Stop
    if tool == "agy":
        if event == "prompt":
            return json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]} if text else {}), "", 0
        if event == "tool":  # print nothing when fine: an explicit "allow" would skip the user's own permission prompt
            return (json.dumps({"decision": "deny", "reason": text}) if blocked else ""), "", 0
        return json.dumps({"decision": "continue", "reason": text} if blocked else {"decision": ""}), "", 0
    if event == "prompt":
        return json.dumps(dict({"continue": True}, **({"additional_context": text} if text else {}))), "", 0
    if event == "tool":
        return json.dumps({"permission": "deny", "user_message": text, "agent_message": text} if blocked else {}), "", 0
    return json.dumps({"followup_message": text} if blocked else {}), "", 0


# ---------------------------------------------------------------- config files
def _ours(handler):
    c = handler.get("command") or ""
    return "harness" in c and bool(re.search(r" (guard|check --hook|skill validate --hook|hook (claude|codex|agy|cursor) \w+)$", c))


def _strip(groups):
    """Drop our handlers (any version), keep everything the user added."""
    out = []
    for g in groups:
        if "hooks" in g:
            kept = [x for x in g["hooks"] if not _ours(x)]
            if kept:
                out.append(dict(g, hooks=kept))
        elif not _ours(g):
            out.append(g)
    return out


def _hooks(tool, hb, old):
    if tool == "agy":
        own = {}
    else:
        own = {ev: g for ev, g in ((ev, _strip(gs)) for ev, gs in (old.get("hooks") or {}).items()) if g}
    for ev, kind in EVENTS[tool].items():
        h = {"type": "command", "command": f"{hb} hook {tool} {kind}", "timeout": TIMEOUT[kind]}
        if tool == "cursor":
            h.pop("type")
            g = dict(h, loop_limit=2) if kind == "stop" else h
        elif tool == "agy" and kind != "tool":
            g = h
        else:
            g = {"hooks": [h]}
            if kind == "tool":
                g = dict(matcher=MATCHER[tool], **g)
        own.setdefault(ev, []).append(g)
    if tool == "agy":
        return dict(old, harness=own)
    return dict(old, **({"version": old.get("version", 1)} if tool == "cursor" else {}), hooks=own)


def connect(root, hb, tools=TOOLS):
    """Write or refresh each tool's project config. -> (written, problems). Other people's entries are kept."""
    written, problems = [], []
    cmd = shlex.split(hb) + ["mcp", "--dir", str(root)]
    server = {"command": cmd[0], "args": cmd[1:]}

    def merge(rel, change):
        p = root / rel
        try:
            old = json.loads(p.read_text()) if p.exists() else {}
            new = change(old)
        except (ValueError, AttributeError, TypeError):
            problems.append(f"{rel} is not the JSON this tool expects; fix it, then run `harness connect` again")
            return
        if new != old:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(new, indent=2) + "\n")
            written.append(rel)

    def mcp(old):
        return dict(old, mcpServers=dict(old.get("mcpServers") or {}, harness=server))

    for tool in tools:
        if tool == "claude":
            merge(".claude/settings.json", lambda old: _hooks("claude", hb, old))
            merge(".mcp.json", mcp)
        elif tool == "codex":
            merge(".codex/hooks.json", lambda old: _hooks("codex", hb, old))
            p = root / ".codex" / "config.toml"
            text = p.read_text() if p.exists() else ""
            if "[mcp_servers.harness]" not in text:  # JSON strings/arrays are valid TOML here
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text((text.rstrip() + "\n\n" if text.strip() else "") + "[mcp_servers.harness]\n"
                             f"command = {json.dumps(cmd[0])}\nargs = {json.dumps(cmd[1:])}\n"
                             "tool_timeout_sec = 900\n")
                written.append(".codex/config.toml")
        elif tool == "agy":
            merge(".agents/hooks.json", lambda old: _hooks("agy", hb, old))
            merge(".agents/plugins/harness/plugin.json", lambda old: dict(old, name="harness"))
            merge(".agents/plugins/harness/mcp_config.json", mcp)
        elif tool == "cursor":
            merge(".cursor/hooks.json", lambda old: _hooks("cursor", hb, old))
            merge(".cursor/mcp.json", mcp)
    return written, problems
