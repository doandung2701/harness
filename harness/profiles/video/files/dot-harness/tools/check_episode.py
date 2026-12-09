#!/usr/bin/env python3
"""Check one episode against its channel's rules, one production stage at a time.

  python3 .harness/tools/check_episode.py projects/<channel>/<episode> --stage script|media|voices|render|all
  python3 .harness/tools/check_episode.py <episode> --print-config

Rules = .harness/checks/_default.json, then kind-<kind>.json, then <channel>.json (later wins, per key).
The channel's kind comes from channels/<channel>/channel.json, and so does length.long when that is set.
Exit codes: 0 = OK, 1 = rule broken, 3 = everything OK except an owner approval (`harness approve "<key>"`).
This file lives in .harness/, so the agent can't edit it or the rules: owners change the rules.
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

SCRIPTS = ("cuts.json", "explainer.json", "story.json", "sketch.json")
STAGES = ("script", "media", "voices", "render")


def find_root(p):
    for d in (p, *p.parents):
        if (d / ".harness").is_dir():
            return d
    return p


def merge(a, b):
    out = dict(a)
    for k, v in b.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_config(root, ep):
    channel = ep.parent.name
    chan_json = root / "channels" / channel / "channel.json"
    chan = json.loads(chan_json.read_text()) if chan_json.exists() else {}
    kind = chan.get("kind", "")
    layer = lambda name: json.loads(f.read_text()) if (f := root / ".harness" / "checks" / f"{name}.json").exists() else {}
    long_len = (chan.get("length") or {}).get("long")
    cfg = merge(merge(layer("_default"), layer(f"kind-{kind}")), {"long": {"dur": long_len[:2]}} if long_len else {})
    cfg = merge(cfg, layer(channel))
    cfg["_channel"], cfg["_kind"] = channel, kind
    return cfg


# ---------------------------------------------------------------- media probes
def probe(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
                       capture_output=True, text=True)
    return json.loads(p.stdout) if p.returncode == 0 else None


def lufs(path):
    p = subprocess.run(["ffmpeg", "-nostats", "-hide_banner", "-i", str(path), "-af", "ebur128", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", p.stderr)
    return float(m[-1]) if m else None


def duration(info):
    return float(info["format"].get("duration", 0)) if info else 0.0


SRT_TIME = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{3})")


def srt_cues(text):
    sec = lambda h, m, s, ms: int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000
    return [(sec(*g[:4]), sec(*g[4:])) for g in SRT_TIME.findall(text)]


# ---------------------------------------------------------------- stages
class Checker:
    def __init__(self, root, ep, cfg):
        self.root, self.ep, self.cfg = root, ep, cfg
        self.rel = str(ep.relative_to(root)) if ep.is_relative_to(root) else str(ep)
        self.fails, self.pending = [], []
        self.script_name = next((s for s in SCRIPTS if (ep / s).exists()), None)
        try:
            self.script = json.loads((ep / self.script_name).read_text()) if self.script_name else None
        except ValueError as e:
            self.script = None
            self.fail("script", f"{self.script_name} is not valid JSON: {e}", "fix the JSON")
        self.fmt = "long" if (self.script or {}).get("format") == "long" else "short"

    def fail(self, stage, what, fix, rule=None):
        src = f" (rule: {rule}; owner edits .harness/checks/)" if rule else ""
        self.fails.append(f"FAIL {stage}: {what}{src}\n     FIX: {fix}")

    def approvals(self, stage):
        f = self.root / ".harness" / "approvals.jsonl"
        have = {json.loads(x)["key"] for x in f.read_text().splitlines() if x.strip()} if f.exists() else set()
        for gate in self.cfg.get("approvals", {}).get(stage, []):
            key = f"{self.rel}#{gate}"
            if key not in have:
                self.pending.append(f"PENDING {stage}: owner approval '{gate}'\n     OWNER: review it, then run  harness approve \"{key}\"")

    def commands(self, stage):
        for cmd in self.cfg.get("commands", {}).get(stage, []):
            cmd = cmd.replace("{ep}", self.rel)
            p = subprocess.run(cmd, shell=True, cwd=self.root, capture_output=True, text=True)
            if p.returncode:
                out = "\n       ".join((p.stdout + p.stderr).strip().splitlines()[-12:])
                self.fail(stage, f"`{cmd}` exited {p.returncode}:\n       {out}", "fix what it reports")

    def stage_script(self):
        if not self.script_name:
            return self.fail("script", f"no script file ({' / '.join(SCRIPTS)}) in {self.rel}", "write the script first")
        if self.script is None:
            return
        rules = self.cfg.get("script", {})
        if rules.get("sources_required") and not self.script.get("sources"):
            self.fail("script", "no `sources`", "add the real, checked sources for every fact", "script.sources_required")
        min_words, min_pause, first_pause = rules.get("min_words"), rules.get("min_pause"), rules.get("first_line_pause")
        for si, scene in enumerate(self.script.get("scenes", [])):
            for li, line in enumerate(scene.get("lines", [])):
                where = f"scene {si + 1} line {li + 1} \"{line.get('text', '')[:40]}\""
                pause = line.get("pause", 0.2)  # 0.2 s is the engine default when unset
                need = first_pause if li == 0 and si > 0 and first_pause else min_pause
                if need and pause < need:
                    self.fail("script", f"{where}: pause {pause}s < {need}s", f"set \"pause\": {need} or more",
                              "script.first_line_pause" if need == first_pause and li == 0 else "script.min_pause")
                if min_words and len(line.get("text", "").split()) < min_words:
                    self.fail("script", f"{where}: fewer than {min_words} words", "merge it with a neighbour line", "script.min_words")
        self.commands("script")
        self.approvals("script")

    def stage_media(self):
        if self.script is None:
            return self.fail("media", "no readable script", "pass --stage script first")
        missing = list(dict.fromkeys(v["media"] for s in self.script.get("scenes", []) for v in s.get("views", [])
                                     if v.get("media") and not (self.ep / "media" / v["media"]).exists()))
        if missing:
            self.fail("media", f"{len(missing)} picture(s) not drawn yet: {', '.join(missing[:8])}", "run the draw step for the missing shots")
        if self.cfg.get("media", {}).get("storyboard") and not (self.ep / "out" / "storyboard.png").exists():
            self.fail("media", "out/storyboard.png missing", "build the storyboard (cuts_storyboard)", "media.storyboard")
        self.commands("media")
        self.approvals("media")

    def stage_voices(self):
        for lang, files in self.cfg.get("langs", {}).items():
            if not files:
                continue
            d = self.ep / f"voice-{lang}"
            clips = [p for p in d.glob("*") if p.suffix in (".wav", ".mp3", ".m4a")] if d.is_dir() else []
            if not clips:
                self.fail("voices", f"no voice clips in voice-{lang}/", f"voice the {lang} lines")
        self.commands("voices")
        self.approvals("voices")

    def video_spec(self, rel):
        if rel.startswith("shorts/") or "/shorts/" in rel:
            return "short"
        if Path(rel).name == "long.mp4":
            return "long"
        return self.fmt

    def check_media_file(self, lang, rel, path):
        spec = self.cfg.get(self.video_spec(rel), {})
        lo_hi = self.cfg.get("lufs")
        info = probe(path)
        if not info:
            return self.fail("render", f"{lang}/{rel} is unreadable", "re-render it")
        v = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
        has_audio = any(s["codec_type"] == "audio" for s in info["streams"])
        dur = duration(info)
        name = f"{lang}/{rel}"
        if v:
            if spec.get("size") and f"{v['width']}x{v['height']}" != spec["size"]:
                self.fail("render", f"{name}: {v['width']}x{v['height']} != {spec['size']}", "render at the right size",
                          f"{self.video_spec(rel)}.size")
            n, d = v.get("avg_frame_rate", "0/1").split("/")
            fps = float(n) / float(d) if float(d) else 0
            if self.cfg.get("fps") and abs(fps - self.cfg["fps"]) > 0.05:
                self.fail("render", f"{name}: {fps:.2f} fps != {self.cfg['fps']}", "render at the channel fps", "fps")
            if spec.get("dur") and not spec["dur"][0] <= dur <= spec["dur"][1]:
                self.fail("render", f"{name}: {dur:.2f}s not in {spec['dur'][0]}–{spec['dur'][1]}s",
                          "cut or extend the script; don't speed up the voice", f"{self.video_spec(rel)}.dur")
            if not has_audio:
                self.fail("render", f"{name}: no audio track", "mux the mix into the video")
        if has_audio and lo_hi:
            lu = lufs(path)
            if lu is None or not lo_hi[0] <= lu <= lo_hi[1]:
                self.fail("render", f"{name}: loudness {lu} LUFS not in {lo_hi[0]}…{lo_hi[1]}", "re-normalize the final mix", "lufs")
        ref = self.cfg.get("dub_ref")
        if not v and ref and (self.ep / "out" / ref).exists() and self.cfg.get("dub_sync_ms") is not None:
            diff = abs(dur - duration(probe(self.ep / "out" / ref))) * 1000
            if diff > self.cfg["dub_sync_ms"]:
                self.fail("render", f"{name}: {diff:.0f} ms longer/shorter than {ref}", f"pad/trim the dub to the exact length of {ref}",
                          "dub_sync_ms")

    def check_srt(self, lang, rel, path):
        cues = srt_cues(path.read_text(errors="replace"))
        if not cues:
            return self.fail("render", f"{lang}/{rel}: no subtitle cues", "regenerate subtitles")
        bad = [i + 1 for i, (a, b) in enumerate(cues) if b < a or (i and a < cues[i - 1][0])]
        if bad:
            self.fail("render", f"{lang}/{rel}: cues out of order at {bad[:5]}", "regenerate subtitles")

    def stage_render(self):
        for lang, files in self.cfg.get("langs", {}).items():
            if not files:
                continue
            base = self.ep / "out" / lang
            for pattern in files:
                hits = sorted(base.glob(pattern)) if any(c in pattern for c in "*?[") else [base / pattern]
                hits = [h for h in hits if h.exists() and h.stat().st_size > 0]
                if not hits:
                    self.fail("render", f"missing out/{lang}/{pattern}", "render/export it", "langs")
                    continue
                for h in hits:
                    rel = str(h.relative_to(base))
                    if h.suffix in (".mp4", ".mov", ".wav", ".mp3", ".m4a") and not (h.suffix == ".mp3" and h.with_suffix(".wav").exists()):
                        self.check_media_file(lang, rel, h)
                    elif h.suffix == ".srt":
                        self.check_srt(lang, rel, h)
        self.commands("render")
        self.approvals("render")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("episode")
    ap.add_argument("--stage", default="all", choices=(*STAGES, "all"))
    ap.add_argument("--print-config", action="store_true")
    a = ap.parse_args(argv)
    ep = Path(a.episode).resolve()
    if not ep.is_dir():
        print(f"WHAT: {a.episode} is not a folder\nFIX:  pass projects/<channel>/<episode>", file=sys.stderr)
        return 1
    root = find_root(ep)
    cfg = load_config(root, ep)
    if a.print_config:
        print(json.dumps(cfg, indent=2))
        return 0
    c = Checker(root, ep, cfg)
    for st in (STAGES if a.stage == "all" else (a.stage,)):
        getattr(c, f"stage_{st}")()
    head = f"{c.rel} [{cfg['_channel']}, {cfg['_kind'] or 'unknown kind'}, {c.fmt}] stage={a.stage}"
    if c.fails:
        print(head + "\n" + "\n".join(c.fails + c.pending), file=sys.stderr)
        return 1
    if c.pending:
        print(head + "\n" + "\n".join(c.pending), file=sys.stderr)
        return 3
    print(f"OK {head}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
