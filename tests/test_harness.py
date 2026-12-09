"""End-to-end tests: each one drives the real CLI against a temp git repo.  python3 -m unittest -v"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ENV = dict(os.environ, PYTHONPATH=str(REPO), GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
           GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
ENV.pop("HARNESS_ROLE", None)
TELEMETRY = tempfile.mkdtemp(prefix="harness-home-")  # tests never write to the real ~/.harness
ENV["HARNESS_HOME"] = TELEMETRY

# Fake agent CLI: prints Claude-style JSON. The maker writes whatever $FAKE_MAKER_WRITES says;
# the reviewer answers $FAKE_VERDICT.
FAKE_AGENT = textwrap.dedent("""
    import json, os, sys
    prompt, name = sys.argv[1], sys.argv[2]
    open(".fake_calls", "a").write(name + "\\n")
    if name == "limited":
        print(json.dumps({"result": "You've hit your usage limit.", "is_error": True})); sys.exit(1)
    if os.environ.get("FAKE_TAMPER") and "MAKER" in prompt:
        open("feature_list.json", "a").write(" ")
    if "independent REVIEWER" in prompt:
        open(".last_review_prompt", "w").write(prompt)
        v = os.environ.get("FAKE_VERDICT", "PASS")
        print(json.dumps({"result": "reviewed" + ("" if v == "none" else "\\nVERDICT: " + v), "total_cost_usd": 0.01}))
    else:
        name, body = os.environ.get("FAKE_MAKER_WRITES", "done.txt:ok").split(":", 1)
        open(name, "w").write(body + "\\n")
        print(json.dumps({"result": "implemented by " + name, "total_cost_usd": 0.02, "usage": {"input_tokens": 1000, "output_tokens": 200}}))
""")


def h(root, *args, stdin=None, env=None):
    return subprocess.run([sys.executable, "-m", "harness", *args], cwd=root, input=stdin, text=True,
                          capture_output=True, env=env or ENV)


class Base(unittest.TestCase):
    profile = "video"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        r = h(self.root, "init", "--profile", self.profile)
        self.assertIn("harness init", r.stdout, r.stderr)
        cfg = json.loads((self.root / ".harness/config.json").read_text())
        cfg["commands"]["check"] = "true"  # keep gate fast; profile check commands are tested separately
        fake = self.root / ".fake_agent.py"
        fake.write_text(FAKE_AGENT)
        fake_agent = lambda name: {"parse": "claude", "cmd": [sys.executable, str(fake), "{prompt}", name]}
        cfg["run"]["agents"] = {"maker1": fake_agent("maker1"), "maker2": fake_agent("maker2"),
                                "limited": fake_agent("limited"), "rev": fake_agent("rev")}
        cfg["run"]["routing"] = {"maker": [[{"agent": "limited"}, {"agent": "maker1", "model": "cheap"}],
                                           [{"agent": "maker2", "model": "strong"}]],
                                 "checker": [[{"agent": "maker1", "model": "cheap"}, {"agent": "rev", "model": "gemini-x"}]]}
        (self.root / ".harness/config.json").write_text(json.dumps(cfg))
        (self.root / ".gitignore").write_text((self.root / ".gitignore").read_text() + ".fake_agent.py\n.fake_calls\n.last_review_prompt\n")
        subprocess.run(["git", "add", "-A"], cwd=self.root, env=ENV, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.root, env=ENV, check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def feats(self):
        return {f["id"]: f for f in json.loads((self.root / "feature_list.json").read_text())["features"]}

    def commit(self):
        subprocess.run(["git", "add", "-A"], cwd=self.root, env=ENV, check=True)
        return subprocess.run(["git", "commit", "-qm", "x"], cwd=self.root, env=ENV, capture_output=True, text=True)


class InitTest(unittest.TestCase):
    def test_every_profile_scaffolds_and_makefile_parses(self):
        for prof in ("app", "video", "roblox"):
            with self.subTest(prof), tempfile.TemporaryDirectory() as d:
                h(d, "init", "--profile", prof)
                for rel in ("AGENTS.md", "CLAUDE.md", "progress.md", "feature_list.json", "Makefile",
                            ".harness/config.json", ".claude/settings.json", ".git/hooks/pre-commit"):
                    self.assertTrue((Path(d) / rel).exists(), f"{prof}: {rel}")
                self.assertNotIn("{{", (Path(d) / "AGENTS.md").read_text())
                self.assertEqual(subprocess.run(["make", "-n", "check"], cwd=d, capture_output=True).returncode, 0)

    def test_init_keeps_existing_files(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "Makefile").write_text("mine:\n\ttrue\n")
            r = h(d, "init", "--profile", "app")
            self.assertEqual((Path(d) / "Makefile").read_text(), "mine:\n\ttrue\n")
            self.assertIn("= Makefile", r.stdout)


class FeatureTest(Base):
    def test_add_and_verify(self):
        h(self.root, "add", "file exists", "--verify", "test -f a.txt")
        self.assertEqual(h(self.root, "verify", "F02").returncode, 1)
        self.assertEqual(self.feats()["F02"]["state"], "not_started")
        (self.root / "a.txt").write_text("x")
        self.assertEqual(h(self.root, "verify", "F02").returncode, 0)
        self.assertEqual(self.feats()["F02"]["state"], "passing")
        self.assertEqual(self.commit().returncode, 0)

    def test_precommit_rejects_hand_marked_passing(self):
        fl = self.root / "feature_list.json"
        data = json.loads(fl.read_text())
        data["features"][0]["state"] = "passing"
        fl.write_text(json.dumps(data))
        r = self.commit()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("without a recorded verification", r.stderr)

    def test_precommit_rejects_passing_going_backwards(self):
        h(self.root, "add", "t", "--verify", "true")
        h(self.root, "verify", "F02")
        self.assertEqual(self.commit().returncode, 0)
        fl = self.root / "feature_list.json"
        fl.write_text(fl.read_text().replace('"passing"', '"not_started"'))
        self.assertIn("passing is irreversible", self.commit().stderr)


class GuardTest(Base):
    def guard(self, tool, inp, role=None):
        env = dict(ENV, HARNESS_ROLE=role) if role else ENV
        return h(self.root, "guard", stdin=json.dumps({"tool_name": tool, "tool_input": inp, "cwd": str(self.root)}), env=env).returncode

    def test_guard(self):
        self.assertEqual(self.guard("Edit", {"file_path": str(self.root / "feature_list.json")}), 2)
        self.assertEqual(self.guard("Write", {"file_path": ".harness/verified.jsonl"}), 2)
        self.assertEqual(self.guard("Edit", {"file_path": "src/x.py"}), 0)
        self.assertEqual(self.guard("Bash", {"command": "sed -i '' s/a/b/ feature_list.json"}), 2)
        self.assertEqual(self.guard("Bash", {"command": "cat feature_list.json > /tmp/x"}), 2)
        self.assertEqual(self.guard("Bash", {"command": "cat feature_list.json"}), 0)
        self.assertEqual(self.guard("Bash", {"command": "git commit --no-verify -m x"}), 2)
        self.assertEqual(self.guard("Write", {"file_path": "src/x.py"}, role="checker"), 2)


class CheckTest(Base):
    def test_debug_leftover_blocks_stop(self):
        (self.root / "render.py").write_text("breakpoint()\n")
        r = h(self.root, "check", "--hook", stdin="{}")
        self.assertEqual(r.returncode, 2)
        self.assertIn("breakpoint()", r.stderr)
        self.assertEqual(h(self.root, "check", "--hook", stdin='{"stop_hook_active": true}').returncode, 0)

    def test_clean_tree_skips_hook(self):
        self.assertEqual(h(self.root, "check", "--hook", stdin="{}").returncode, 0)


class RunTest(Base):
    def test_run_passes_and_commits(self):
        h(self.root, "add", "done file", "--verify", "grep -q ok done.txt")
        self.commit()
        r = h(self.root, "run", "--feature", "F02")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.feats()["F02"]["state"], "passing")
        log = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=self.root, capture_output=True, text=True).stdout
        self.assertIn("F02: done file", log)
        self.assertIn("commit", h(self.root, "replay").stdout)

    def test_failed_attempts_roll_back_and_block(self):
        h(self.root, "add", "never", "--verify", "false")
        self.commit()
        env = dict(ENV, FAKE_MAKER_WRITES="junk.txt:x")
        r = h(self.root, "run", "--feature", "F02", "--max-attempts", "2", env=env)
        self.assertEqual(r.returncode, 1)
        self.assertFalse((self.root / "junk.txt").exists())
        self.assertEqual(self.feats()["F02"]["state"], "blocked")
        self.assertIn("BLOCKED", (self.root / "progress.md").read_text())
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=self.root, capture_output=True, text=True).stdout, "")
        self.assertEqual(sum(1 for line in (self.root / ".harness/trace.jsonl").read_text().splitlines() if '"maker"' in line), 2)

    def test_reviewer_fail_blocks(self):
        h(self.root, "add", "done file", "--verify", "grep -q ok done.txt")
        self.commit()
        r = h(self.root, "run", "--feature", "F02", "--max-attempts", "1", env=dict(ENV, FAKE_VERDICT="FAIL"))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.feats()["F02"]["state"], "blocked")

    def calls(self):
        return (self.root / ".fake_calls").read_text().split()

    def test_routing_fallback_escalation_and_independent_reviewer(self):
        h(self.root, "add", "never", "--verify", "false")
        self.commit()
        h(self.root, "run", "--feature", "F02", "--max-attempts", "2")
        # attempt 1: 'limited' is out of quota, so the same rung falls back to maker1; attempt 2 climbs to maker2
        self.assertEqual(self.calls(), ["limited", "maker1", "maker2"])
        trace = [json.loads(x) for x in (self.root / ".harness/trace.jsonl").read_text().splitlines()]
        makers = [r for r in trace if r["step"] == "maker"]
        self.assertEqual([(r["agent"], r["rung"], r["tokens_in"]) for r in makers], [("maker1", 0, 1000), ("maker2", 1, 1000)])

    def test_hard_tier_starts_on_strong_rung_and_reviewer_is_other_family(self):
        h(self.root, "add", "done file", "--verify", "grep -q ok done.txt", "--tier", "hard")
        self.commit()
        self.assertEqual(h(self.root, "run", "--feature", "F02").returncode, 0)
        self.assertEqual(self.calls(), ["maker2", "maker1"])  # maker1 reviews: different family from 'strong' maker2
        self.assertIn("maker1:cheap", h(self.root, "usage").stdout)

    def test_reviewer_avoids_maker_family(self):
        h(self.root, "add", "done file", "--verify", "grep -q ok done.txt")
        self.commit()
        h(self.root, "run", "--feature", "F02")
        self.assertEqual(self.calls(), ["limited", "maker1", "rev"])  # maker1 made it, so rev (other family) reviews

    def test_reviewer_without_verdict_is_replaced_not_blamed(self):
        h(self.root, "add", "done file", "--verify", "grep -q ok done.txt")
        self.commit()
        r = h(self.root, "run", "--feature", "F02", env=dict(ENV, FAKE_VERDICT="none"))
        # rev gives no verdict -> next reviewer candidate (maker1, same family as maker, used only as last resort)
        self.assertEqual(self.calls(), ["limited", "maker1", "rev", "maker1"])
        self.assertEqual(r.returncode, 1)  # fake maker1 also says 'none' -> no working reviewer -> blocked, maker not escalated
        self.assertNotIn("maker2", self.calls())

    def test_reviewer_sees_inline_diff_without_harness_files(self):
        h(self.root, "add", "done file", "--verify", "grep -q ok done.txt")
        self.commit()
        h(self.root, "run", "--feature", "F02")
        prompt = (self.root / ".last_review_prompt").read_text()
        self.assertIn("+ok", prompt)
        self.assertNotIn("feature_list.json", prompt.split("--- change")[1])

    def test_any_agent_tampering_is_reverted(self):
        h(self.root, "add", "done file", "--verify", "grep -q ok done.txt")
        self.commit()
        before = (self.root / "feature_list.json").read_text()
        h(self.root, "run", "--feature", "F02", "--max-attempts", "1", env=dict(ENV, FAKE_TAMPER="1"))
        trace = (self.root / ".harness/trace.jsonl").read_text()
        self.assertIn('"tamper"', trace)
        self.assertEqual(self.feats()["F02"]["state"], "blocked")

    def test_dirty_tree_refused(self):
        (self.root / "wip.txt").write_text("x")
        self.assertIn("dirty", h(self.root, "run").stderr)


class FallbackOrderTest(unittest.TestCase):
    def test_limit_keeps_the_model_then_climbs_the_same_cli(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from harness.agents import DEFAULT_ROUTING, Router
        agents = {k: {"cmd": [sys.executable]} for k in ("claude", "agy", "codex")}
        r = Router({"agents": agents, "routing": DEFAULT_ROUTING})
        pick = lambda: r.pick("checker", 0, avoid_family="google")[1]
        self.assertEqual(pick(), {"agent": "claude", "model": "haiku"})
        r.down["claude:haiku"] = "usage limit"  # haiku limited: no other CLI serves haiku -> claude sonnet
        self.assertEqual(pick(), {"agent": "claude", "model": "sonnet"})
        r.down["claude:sonnet"] = "usage limit"  # same model through agy before a stronger claude model
        self.assertEqual(pick(), {"agent": "agy", "model": "claude-sonnet-5-5-medium"})
        r.down["claude"] = "Invalid API key"  # whole CLI out -> agy's claude models, still not the maker's family
        self.assertEqual(pick(), {"agent": "agy", "model": "claude-sonnet-5-5-medium"})
        r.down["agy:claude-sonnet-5-5-medium"] = "quota"
        self.assertEqual(pick(), {"agent": "agy", "model": "claude-opus-5-5-high"})


class MonitorTest(Base):
    def state(self):
        return json.loads(h(self.root, "monitor", "--json").stdout)

    def test_finished_run_shows_tokens_models_and_outcome(self):
        h(self.root, "add", "done file", "--verify", "grep -q ok done.txt")
        self.commit()
        h(self.root, "run", "--feature", "F02")
        st = self.state()
        run = next(r for r in st["runs"] if r["project"] == str(self.root.resolve()))
        self.assertEqual(run["status"], "finished")
        self.assertEqual(run["features"][0]["outcome"], "passing")
        self.assertEqual(run["tokens"], 1200)  # maker1 reports 1200; the out-of-quota agent and the fake reviewer report none
        self.assertTrue(any(m["model"] == "maker1:cheap" and m["maker_pass"] >= 1 for m in st["models"]))

    def test_live_run_shows_current_step(self):
        sys.path.insert(0, str(REPO))
        os.environ["HARNESS_HOME"] = TELEMETRY
        from harness import monitor
        monitor.live("live-1", {"type": "start", "project": "/x/demo", "profile": "video", "pid": os.getpid(), "max_attempts": 3,
                                "budget": {"tokens": 1000}})
        monitor.live("live-1", {"type": "feature", "feature": "F09", "behavior": "render ep", "tier": "easy"})
        monitor.live("live-1", {"type": "step_start", "feature": "F09", "step": "maker", "attempt": 1, "agent": "agy", "model": "m", "rung": 0})
        run = next(r for r in monitor.collect()["runs"] if r["run"] == "live-1")
        self.assertEqual(run["status"], "running")
        self.assertEqual((run["current"]["step"], run["current"]["agent"]), ("maker", "agy"))
        monitor.live("live-2", {"type": "start", "project": "/x/dead", "profile": "app", "pid": 999999})
        self.assertEqual(next(r for r in monitor.collect()["runs"] if r["run"] == "live-2")["status"], "crashed")

    def test_fallback_is_recorded_for_the_graph(self):
        h(self.root, "add", "done file", "--verify", "grep -q ok done.txt")
        self.commit()
        h(self.root, "run", "--feature", "F02")
        run = next(r for r in self.state()["runs"] if r["project"] == str(self.root.resolve()))
        steps = [(s["step"], s["agent"]) for s in run["steps"]]
        self.assertEqual(steps[0], ("skipped", "limited"))  # the out-of-quota hop is a node in the run graph
        self.assertEqual(steps[-1][0], "commit")

    def test_interactive_session_is_tracked(self):
        tx = self.root / "transcript.jsonl"
        msg = {"type": "assistant", "message": {"id": "m1", "model": "claude-opus-5-5",
                                                "usage": {"input_tokens": 10, "cache_creation_input_tokens": 90, "cache_read_input_tokens": 5000, "output_tokens": 400}}}
        tx.write_text("\n".join(json.dumps(x) for x in [{"type": "ai-title", "aiTitle": "Fix the render"}, msg, msg]) + "\n")  # same id twice
        hook = {"session_id": "sess-1", "transcript_path": str(tx), "cwd": str(self.root)}
        h(self.root, "guard", stdin=json.dumps(dict(hook, tool_name="Bash", tool_input={"command": "npm test"})))
        x = next(x for x in self.state()["sessions"] if x["session_id"] == "sess-1")
        self.assertEqual((x["status"], x["detail"], x["tool_calls"]), ("working", "Bash: npm test", 1))
        self.assertEqual((x["tokens"], x["model"], x["title"]), (500, "claude-opus-5-5", "Fix the render"))  # cache reads excluded, deduped
        self.assertGreaterEqual(self.state()["kpi"]["sessions_working"], 1)
        h(self.root, "check", "--hook", stdin=json.dumps(hook))
        self.assertEqual(next(x for x in self.state()["sessions"] if x["session_id"] == "sess-1")["status"], "waiting")
        h(self.root, "guard", stdin=json.dumps(dict(hook, session_id="sess-maker", tool_name="Bash", tool_input={"command": "ls"})),
          env=dict(ENV, HARNESS_ROLE="maker"))
        self.assertFalse(any(x["session_id"] == "sess-maker" for x in self.state()["sessions"]))  # run agents show in run cards

    def test_guard_block_is_an_event_and_dashboard_serves(self):
        h(self.root, "guard", stdin=json.dumps({"tool_name": "Bash", "tool_input": {"command": "harness approve x"}, "cwd": str(self.root)}))
        self.assertTrue(any(e["type"] == "guard_block" for e in self.state()["events"]))
        from http.server import ThreadingHTTPServer
        import threading, urllib.request
        sys.path.insert(0, str(REPO))
        from harness import monitor
        srv = ThreadingHTTPServer(("127.0.0.1", 0), monitor._Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        self.assertIn("Harness monitor", urllib.request.urlopen(base + "/").read().decode())
        self.assertIn("kpi", json.loads(urllib.request.urlopen(base + "/api/state").read()))
        srv.shutdown()


FF = ["ffmpeg", "-v", "error", "-y"]


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class EpisodeCheckTest(Base):
    """A synthetic episode run through every stage of .harness/tools/check_episode.py."""

    def setUp(self):
        super().setUp()
        r = self.root
        (r / "channels/demo").mkdir(parents=True)
        (r / "channels/demo/channel.json").write_text(json.dumps({"kind": "cuts"}))
        self.rules({"short": {"dur": [1, 3]}, "lufs": [-60, 0], "script": {"min_pause": 0.45},
                    "langs": {"vi": ["audio-vi.wav", "subtitles.vi.srt"]}})
        self.ep = r / "projects/demo/ep1"
        for d in ("media", "voice-en", "voice-vi", "out/en", "out/vi"):
            (self.ep / d).mkdir(parents=True)
        self.script(0.5)
        for f in ("media/s01.png", "out/storyboard.png", "out/en/cover.png"):
            (self.ep / f).write_bytes(b"png")
        (self.ep / "out/en/caption.txt").write_text("caption")
        srt = "1\n00:00:00,000 --> 00:00:01,000\nHi\n\n2\n00:00:01,000 --> 00:00:02,000\nthere\n"
        (self.ep / "out/en/subtitles.en.srt").write_text(srt)
        (self.ep / "out/vi/subtitles.vi.srt").write_text(srt)
        tone = ["-f", "lavfi", "-i", "sine=d=2"]
        subprocess.run(FF + ["-f", "lavfi", "-i", "color=c=black:s=1080x1920:d=2:r=30", *tone, "-shortest",
                             "-c:v", "mpeg4", "-c:a", "aac", str(self.ep / "out/en/video.mp4")], check=True)
        subprocess.run(FF + [*tone, str(self.ep / "out/vi/audio-vi.wav")], check=True)
        for lang in ("en", "vi"):
            shutil.copy(self.ep / "out/vi/audio-vi.wav", self.ep / f"voice-{lang}/l1.wav")

    def rules(self, d):
        (self.root / ".harness/checks/demo.json").write_text(json.dumps(d))

    def script(self, pause):
        (self.ep / "cuts.json").write_text(json.dumps({"sources": ["https://example.org"], "scenes": [
            {"lines": [{"text": "Every night I shrink.", "pause": 0.45}, {"text": "Dad laughed at me.", "pause": pause}],
             "views": [{"media": "s01.png"}]}]}))

    def check(self, stage):
        r = subprocess.run([sys.executable, ".harness/tools/check_episode.py", "projects/demo/ep1", "--stage", stage],
                           cwd=self.root, capture_output=True, text=True)
        return r.returncode, r.stdout + r.stderr

    def test_script_rules(self):
        self.script(0.2)
        rc, out = self.check("script")
        self.assertEqual(rc, 1)
        self.assertIn("script.min_pause", out)
        self.script(0.5)
        self.assertEqual(self.check("script")[0], 0)

    def test_owner_gates_then_pass(self):
        self.assertEqual(self.check("media")[0], 3)
        self.assertEqual(self.check("voices")[0], 0)
        rc, out = self.check("render")
        self.assertEqual(rc, 3, out)
        h(self.root, "approve", "projects/demo/ep1#storyboard")
        h(self.root, "approve", "projects/demo/ep1#listen")
        self.assertEqual(self.check("all")[0], 0)

    def test_render_spec_failures(self):
        self.rules({"short": {"size": "1920x1080", "dur": [5, 9]}, "lufs": [-60, 0],
                    "langs": {"vi": ["audio-vi.wav", "subtitles.vi.srt"]}})
        subprocess.run(FF + ["-f", "lavfi", "-i", "sine=d=2.5", str(self.ep / "out/vi/audio-vi.wav")], check=True)
        (self.ep / "out/en/caption.txt").unlink()
        rc, out = self.check("render")
        self.assertEqual(rc, 1)
        for want in ("1080x1920 != 1920x1080", "not in 5–9s", "dub_sync_ms", "missing out/en/caption.txt"):
            self.assertIn(want, out)

    def test_template_adds_four_stage_features(self):
        h(self.root, "add", "--template", "episode", "--set", "ep=projects/demo/ep1")
        stages = [f["verification"].split("--stage ")[1] for f in self.feats().values() if "check_episode" in f["verification"]]
        self.assertEqual(stages, ["script", "media", "voices", "render"])

    def test_agent_cannot_approve(self):
        r = h(self.root, "guard", stdin=json.dumps({"tool_name": "Bash", "tool_input": {"command": "harness approve 'x#listen'"},
                                                    "cwd": str(self.root)}))
        self.assertEqual(r.returncode, 2)

    def test_run_stops_at_owner_gate_without_retrying(self):
        h(self.root, "add", "--template", "episode", "--set", "ep=projects/demo/ep1")
        self.commit()
        r = h(self.root, "run", "--feature", "F03")  # media stage: needs storyboard approval
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        f = self.feats()["F03"]
        self.assertEqual(f["state"], "blocked")
        self.assertIn("awaiting owner", f["note"])
        self.assertEqual(sum(" maker " in l and " skipped " not in l for l in r.stdout.splitlines()), 1)
        h(self.root, "approve", "projects/demo/ep1#storyboard")
        self.assertEqual(h(self.root, "verify", "F03").returncode, 0)
        self.assertEqual(self.feats()["F03"]["state"], "passing")


if __name__ == "__main__":
    unittest.main()
