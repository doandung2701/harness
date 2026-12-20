"""Per-repo knowledge base: structured entries with lifecycle, generated index, search and lint.

Layout: .harness/kb/index.md (router) + .harness/kb/<type>s/<id>.md
Entry frontmatter: id, title, type, tags, status, owner, created, updated, source, expires.
Lifecycle: active -> stale -> archived (default delete is a soft archive; purge is explicit).
"""
import datetime as dt
import json
import re
from pathlib import Path

TYPES = ("decision", "pattern", "runbook", "fact")
FOLDERS = {"decision": "decisions", "pattern": "patterns", "runbook": "runbooks", "fact": "facts"}
STATUSES = ("active", "stale", "archived")
REQUIRED = ("id", "title", "type", "status", "created", "updated")
KB = ".harness/kb"


def today():
    return dt.date.today().isoformat()


def root(kb_root):
    return Path(kb_root)


def slugify(text):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:60] or "entry"


def _parse(text):
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return {}, text
    fm = {}
    for line in lines[1:end]:
        if ":" in line:
            k, v = line.split(":", 1)
            k, v = k.strip(), v.strip()
            if k == "tags":
                v = [t.strip() for t in v.strip("[]").split(",") if t.strip()]
            fm[k] = v
    return fm, "\n".join(lines[end + 1:]).lstrip("\n")


def _render(fm, body):
    lines = ["---"]
    for k in ("id", "title", "type", "tags", "status", "owner", "created", "updated", "source", "expires"):
        v = fm.get(k)
        if v in (None, "", []):
            continue
        lines.append(f"{k}: {v}" if k != "tags" else f"tags: [{', '.join(v)}]")
    lines += ["---", "", (body or "").strip(), ""]
    return "\n".join(lines)


def entries(kb_root, include_archived=False):
    base = root(kb_root)
    out = []
    if not base.is_dir():
        return out
    for p in sorted(base.rglob("*.md")):
        if p.parent == base:  # index.md
            continue
        fm, body = _parse(p.read_text(errors="replace"))
        if not include_archived and fm.get("status") == "archived":
            continue
        fm["_path"], fm["_body"] = p, body
        out.append(fm)
    return out


def _find(kb_root, eid):
    base = root(kb_root)
    for p in base.rglob("*.md") if base.is_dir() else []:
        if p.parent == base:
            continue
        fm, body = _parse(p.read_text(errors="replace"))
        if fm.get("id") == eid or p.stem == eid:
            return p, fm, body
    return None, None, None


def add(kb_root, title, etype="fact", body="", tags=None, owner="", source="", expires=""):
    if etype not in TYPES:
        raise ValueError(f"type must be one of {TYPES}")
    if not title.strip():
        raise ValueError("title is required")
    base = root(kb_root)
    eid = slugify(title)
    n = 2
    while _find(kb_root, eid)[0] is not None:
        eid = f"{slugify(title)}-{n}"
        n += 1
    d = base / FOLDERS[etype]
    d.mkdir(parents=True, exist_ok=True)
    fm = {"id": eid, "title": title.strip(), "type": etype, "tags": tags or [], "status": "active", "owner": owner,
          "created": today(), "updated": today(), "source": source, "expires": expires}
    (d / f"{eid}.md").write_text(_render(fm, body))
    rebuild_index(kb_root)
    return eid


def update(kb_root, eid, title=None, body=None, tags=None, status=None, owner=None, source=None, expires=None):
    p, fm, old_body = _find(kb_root, eid)
    if not p:
        raise KeyError(f"no knowledge entry '{eid}'")
    if status and status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    if title is not None:
        fm["title"] = title.strip()
    if body is not None:
        old_body = body
    if tags is not None:
        fm["tags"] = tags
    if status:
        fm["status"] = status
    for k, v in (("owner", owner), ("source", source), ("expires", expires)):
        if v is not None:
            fm[k] = v
    fm["updated"] = today()
    p.write_text(_render(fm, old_body))
    rebuild_index(kb_root)
    return fm["id"]


def delete(kb_root, eid, purge=False):
    """Default: archive (soft delete). purge=True removes the file for good."""
    p, fm, body = _find(kb_root, eid)
    if not p:
        raise KeyError(f"no knowledge entry '{eid}'")
    if purge:
        p.unlink()
        rebuild_index(kb_root)
        return "purged"
    fm["status"] = "archived"
    fm["updated"] = today()
    p.write_text(_render(fm, body))
    rebuild_index(kb_root)
    return "archived"


def show(kb_root, eid):
    p, fm, body = _find(kb_root, eid)
    if not p:
        raise KeyError(f"no knowledge entry '{eid}'")
    return {"entry": fm, "body": body, "path": str(p)}


def search(kb_root, query):
    q = query.lower()
    hits = []
    for e in entries(kb_root):
        hay = (e.get("title", "") + " " + " ".join(e.get("tags") or []) + " " + e["_body"]).lower()
        if q in hay:
            hits.append({k: v for k, v in e.items() if k not in ("_path", "_body")})
    return hits


def rebuild_index(kb_root):
    base = root(kb_root)
    base.mkdir(parents=True, exist_ok=True)
    items = entries(kb_root)
    by_type = {t: [e for e in items if e.get("type") == t] for t in TYPES}
    active = sum(e.get("status") == "active" for e in items)
    lines = ["# Knowledge base", "",
             f"Generated {today()} · {active} active / {len(items)} entries. One idea per entry; archived entries are hidden.",
             "", "Workflow: `harness kb add` · `harness kb update` · `harness kb delete` (archive) · `harness kb lint`.", ""]
    for t in TYPES:
        if not by_type[t]:
            continue
        lines.append(f"## {t.capitalize()}s")
        for e in sorted(by_type[t], key=lambda x: x.get("id", "")):
            rel = e["_path"].relative_to(base).as_posix()
            tags = f" · tags: {', '.join(e.get('tags') or [])}" if e.get("tags") else ""
            stale = " *(stale)*" if e.get("status") == "stale" else ""
            lines.append(f"- [{e.get('title', e.get('id'))}]({rel}) `{e.get('id')}`{tags}{stale}")
        lines.append("")
    text = "\n".join(lines).rstrip() + "\n"
    (base / "index.md").write_text(text)
    return text


def lint(kb_root):
    """Validate frontmatter, ids, types, links, staleness and index freshness. -> {"errors": [], "warnings": []}."""
    base = root(kb_root)
    errors, warnings = [], []
    if not base.is_dir():
        return {"errors": errors, "warnings": warnings}
    ids, seen_paths = {}, []
    today_date = dt.date.today()
    for p in sorted(base.rglob("*.md")):
        if p.parent == base:
            continue
        seen_paths.append(p)
        fm, body = _parse(p.read_text(errors="replace"))
        label = str(p.relative_to(base))
        if not fm:
            errors.append(f"{label}: missing frontmatter")
            continue
        for k in REQUIRED:
            if not fm.get(k):
                errors.append(f"{label}: missing required field '{k}'")
        if fm.get("type") not in TYPES:
            errors.append(f"{label}: invalid type '{fm.get('type')}'")
        elif p.parent.name != FOLDERS[fm["type"]]:
            errors.append(f"{label}: type '{fm['type']}' should live in {FOLDERS[fm['type']]}/")
        if fm.get("status") and fm["status"] not in STATUSES:
            errors.append(f"{label}: invalid status '{fm.get('status')}'")
        if fm.get("id") and p.stem != fm["id"]:
            errors.append(f"{label}: filename does not match id '{fm['id']}'")
        if fm.get("id"):
            if fm["id"] in ids:
                errors.append(f"{label}: duplicate id '{fm['id']}' (also {ids[fm['id']]})")
            ids[fm["id"]] = label
        exp = fm.get("expires")
        if exp:
            try:
                if fm.get("status") == "active" and dt.date.fromisoformat(exp) < today_date:
                    warnings.append(f"{label}: expired on {exp}; review, update, or archive it")
            except ValueError:
                warnings.append(f"{label}: expires is not YYYY-MM-DD: {exp}")
        if body.strip() and len(body.splitlines()) > 300:
            warnings.append(f"{label}: over 300 lines; consider splitting")
    for p, fm, body in [(p, *_parse(p.read_text(errors="replace"))) for p in seen_paths]:
        for ref in re.findall(r"\[\[([a-z0-9-]+)\]\]", body):
            if ref not in ids:
                warnings.append(f"{p.relative_to(base)}: links to unknown entry [[{ref}]]")
    idx = base / "index.md"
    if seen_paths and not idx.exists():
        errors.append("index.md is missing; run `harness kb index`")
    elif idx.exists():
        before = idx.read_text()
        # compare without touching disk
        tmp = _index_text(kb_root)
        if before != tmp:
            warnings.append("index.md is stale; run `harness kb index`")
    return {"errors": errors, "warnings": warnings}


def _index_text(kb_root):
    """Same render as rebuild_index but without writing (for lint)."""
    base = root(kb_root)
    items = entries(kb_root)
    by_type = {t: [e for e in items if e.get("type") == t] for t in TYPES}
    active = sum(e.get("status") == "active" for e in items)
    lines = ["# Knowledge base", "",
             f"Generated {today()} · {active} active / {len(items)} entries. One idea per entry; archived entries are hidden.",
             "", "Workflow: `harness kb add` · `harness kb update` · `harness kb delete` (archive) · `harness kb lint`.", ""]
    for t in TYPES:
        if not by_type[t]:
            continue
        lines.append(f"## {t.capitalize()}s")
        for e in sorted(by_type[t], key=lambda x: x.get("id", "")):
            rel = e["_path"].relative_to(base).as_posix()
            tags = f" · tags: {', '.join(e.get('tags') or [])}" if e.get("tags") else ""
            stale = " *(stale)*" if e.get("status") == "stale" else ""
            lines.append(f"- [{e.get('title', e.get('id'))}]({rel}) `{e.get('id')}`{tags}{stale}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def prompt_summary(kb_root, n=30):
    """Compact router for agent prompts: active entry titles grouped by type."""
    items = [e for e in entries(kb_root) if e.get("status") != "archived"][:n]
    if not items:
        return ""
    return "\n".join(f"- {e.get('type')}: {e.get('title')} ({e.get('id')})" for e in items)
