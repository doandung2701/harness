"""Agent Skills management: validation against Anthropic skill-authoring best practices + global/project CRUD."""
import os
import re
import shutil
from pathlib import Path

MAX_NAME, MAX_DESC, MAX_BODY_LINES = 64, 1024, 500
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
RESERVED = ("anthropic", "claude")
XML_RE = re.compile(r"<[^>]+>")
WHEN_RE = re.compile(r"\bwhen\b", re.I)
SECOND_PERSON_RE = re.compile(r"^(i|you|we)\b|\b(i can help|you can use|we can help)\b", re.I)
WIN_PATH_RE = re.compile(r"(?:\.{0,2}/)?(?:scripts|reference|references|examples|assets)\\[A-Za-z0-9_.-]+")
MD_LINK_RE = re.compile(r"\]\(([^)#]+?)(?:#[^)]*)?\)")
VALID_SCOPES = ("global", "project")


def global_root():
    return Path(os.environ.get("HARNESS_GLOBAL_SKILLS") or (Path.home() / ".claude" / "skills"))


def scope_root(scope, project=None):
    if scope == "global":
        return global_root()
    if scope == "project":
        if not project:
            raise ValueError("project path is required for project scope")
        p = Path(project).expanduser().resolve()
        if not p.is_dir():
            raise ValueError(f"project folder does not exist: {p}")
        return p / ".claude" / "skills"
    raise ValueError(f"unknown scope {scope!r}; use global or project")


def parse_frontmatter(text):
    """Simple YAML frontmatter: key: value, quoted strings, |/> blocks. -> (dict, body, errors)."""
    if not text.startswith("---"):
        return {}, text, ["missing YAML frontmatter (file must start with ---)"]
    lines = text.splitlines()
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return {}, text, ["frontmatter is not closed with ---"]
    fm, key, errors = {}, None, []
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0] in " \t" and key:
            fm[key] = (fm[key] + " " + line.strip()).strip()
            continue
        if ":" not in line:
            errors.append(f"frontmatter line is not `key: value`: {line.strip()[:60]}")
            continue
        key, val = line.split(":", 1)
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if val in ("|", ">"):
            val = ""
        fm[key] = val
    body = "\n".join(lines[end + 1:]).lstrip("\n")
    return fm, body, errors


def _links(text):
    return [m.strip() for m in MD_LINK_RE.findall(text) if m.strip().lower().endswith(".md") and not m.startswith(("http://", "https://"))]


def validate_text(dirname, text, files=None):
    """Validate a SKILL.md against the skill-authoring best practices. files: {relpath: text} for reference checks."""
    errors, warnings = [], []
    fm, body, fe = parse_frontmatter(text)
    errors += fe
    name, desc = fm.get("name", "").strip(), fm.get("description", "").strip()
    if not name:
        errors.append("frontmatter.name is required")
    else:
        if len(name) > MAX_NAME:
            errors.append(f"name is {len(name)} chars (max {MAX_NAME})")
        if not NAME_RE.match(name):
            errors.append("name must be lowercase letters, numbers and hyphens only (no leading/trailing/consecutive hyphens)")
        if XML_RE.search(name):
            errors.append("name cannot contain XML tags")
        for word in RESERVED:
            if word in name.lower():
                errors.append(f"name cannot contain reserved word '{word}'")
        if dirname and name != dirname:
            warnings.append(f"name '{name}' differs from folder name '{dirname}'")
    if not desc:
        errors.append("frontmatter.description is required")
    else:
        if len(desc) > MAX_DESC:
            errors.append(f"description is {len(desc)} chars (max {MAX_DESC})")
        if XML_RE.search(desc):
            errors.append("description cannot contain XML tags")
        if SECOND_PERSON_RE.search(desc):
            errors.append("description must be third person (what it does + when to use it), not 'I/You/We ...'")
        if not WHEN_RE.search(desc):
            errors.append("description must say when to use the skill (include 'Use when ...')")
    body_lines = body.splitlines()
    if len(body_lines) > MAX_BODY_LINES:
        errors.append(f"SKILL.md body is {len(body_lines)} lines (max {MAX_BODY_LINES}); move details into reference files")
    if WIN_PATH_RE.search(body):
        errors.append("use forward slashes in paths, not Windows-style backslashes")
    if files is not None:
        links = _links(body)
        for target in links:
            rel = target.lstrip("./")
            if rel not in files and not (rel.endswith("/")):
                errors.append(f"SKILL.md links to missing file: {target}")
            elif rel in files and not rel.lower().endswith(".md"):
                continue
        for rel, content in files.items():
            if rel.lower() == "skill.md" or not rel.lower().endswith(".md"):
                continue
            nested = _links(content)
            if nested:
                errors.append(f"references must stay one level deep: {rel} links to {', '.join(nested[:3])}")
            if len(content.splitlines()) > 100:
                head = "\n".join(content.splitlines()[:30]).lower()
                if "contents" not in head and "## contents" not in head:
                    warnings.append(f"{rel} is {len(content.splitlines())} lines; add a table of contents at the top")
        if not any("eval" in rel.lower() for rel in files):
            warnings.append("no evaluations found; add evals/ (at least three scenarios) per skill best practices")
    return {"ok": not errors, "errors": errors, "warnings": warnings}


def read_skill_files(directory):
    files = {}
    for p in sorted(Path(directory).rglob("*")):
        if p.is_file():
            rel = str(p.relative_to(directory))
            if p.suffix.lower() in (".md", ".txt", ".json", ".yaml", ".yml", ""):
                try:
                    files[rel] = p.read_text(errors="replace")
                except OSError:
                    pass
    return files


def validate_dir(directory):
    directory = Path(directory)
    f = directory / "SKILL.md"
    if not f.exists():
        return {"ok": False, "errors": ["missing SKILL.md"], "warnings": []}
    return validate_text(directory.name, f.read_text(errors="replace"), read_skill_files(directory))


def ensure_name(name):
    if not isinstance(name, str) or not NAME_RE.match(name) or len(name) > MAX_NAME:
        raise ValueError("skill name must be lowercase letters/numbers/hyphens, max 64 chars, e.g. 'processing-pdfs'")
    if any(w in name.lower() for w in RESERVED):
        raise ValueError("skill name cannot contain reserved words 'anthropic' or 'claude'")
    return name


def list_skills(scope, project=None):
    root = scope_root(scope, project)
    out = []
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir() or not (d / "SKILL.md").exists():
            continue
        text = (d / "SKILL.md").read_text(errors="replace")
        fm, body, _ = parse_frontmatter(text)
        v = validate_dir(d)
        out.append({"scope": scope, "dir": d.name, "name": fm.get("name") or d.name,
                    "description": fm.get("description", ""), "path": str(d), "lines": len(text.splitlines()),
                    "files": sorted(str(p.relative_to(d)) for p in d.rglob("*") if p.is_file()),
                    "ok": v["ok"], "errors": v["errors"], "warnings": v["warnings"]})
    return out


def get_skill(scope, project, dirname):
    root = scope_root(scope, project)
    ensure_name(dirname)
    d = root / dirname
    if not (d / "SKILL.md").exists():
        raise FileNotFoundError(f"skill '{dirname}' not found in {scope} scope")
    text = (d / "SKILL.md").read_text(errors="replace")
    fm, body, _ = parse_frontmatter(text)
    v = validate_dir(d)
    return {"scope": scope, "dir": dirname, "name": fm.get("name", dirname), "description": fm.get("description", ""),
            "body": body, "content": text, "path": str(d),
            "files": sorted(str(p.relative_to(d)) for p in d.rglob("*") if p.is_file()),
            "ok": v["ok"], "errors": v["errors"], "warnings": v["warnings"]}


def render_skill(name, description, body, extra_fm=None):
    lines = ["---", f"name: {name}", f"description: {description}"]
    for k, v in (extra_fm or {}).items():
        if k not in ("name", "description"):
            lines.append(f"{k}: {v}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + (body or "").strip() + "\n"


def create_skill(scope, project, name, description, body=""):
    root = scope_root(scope, project)
    ensure_name(name)
    text = render_skill(name, description, body)
    v = validate_text(name, text, {"SKILL.md": text})
    if not v["ok"]:
        raise ValueError("; ".join(v["errors"]))
    d = root / name
    if d.exists():
        raise FileExistsError(f"skill '{name}' already exists in {scope} scope")
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(text)
    return get_skill(scope, project, name)


def update_skill(scope, project, dirname, description=None, body=None, content=None):
    root = scope_root(scope, project)
    ensure_name(dirname)
    d = root / dirname
    f = d / "SKILL.md"
    if not f.exists():
        raise FileNotFoundError(f"skill '{dirname}' not found in {scope} scope")
    if content is not None:
        text = content
    else:
        fm, old_body, _ = parse_frontmatter(f.read_text(errors="replace"))
        desc = fm.get("description", "") if description is None else description
        text = render_skill(fm.get("name", dirname), desc, old_body if body is None else body, fm)
    v = validate_text(dirname, text, {**read_skill_files(d), "SKILL.md": text})
    if not v["ok"]:
        raise ValueError("; ".join(v["errors"]))
    f.write_text(text)
    return get_skill(scope, project, dirname)


def delete_skill(scope, project, dirname):
    root = scope_root(scope, project)
    ensure_name(dirname)
    d = (root / dirname).resolve()
    if d.parent != root.resolve() or not d.is_dir():
        raise FileNotFoundError(f"skill '{dirname}' not found in {scope} scope")
    shutil.rmtree(d)
