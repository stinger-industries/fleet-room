"""Tests for fleet_room.py. Fake partners stand in for Claude, Codex and Grok so no quota is spent.

Run:  python -m unittest tests.test_fleet_room -v
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "fleet_room.py"
FAKE = ROOT / "tests" / "fake_partner.py"

GOOD_BRIEF = """Order: echo this brief back
Owner quote: "test"
Stop time: 2 minutes
Result file: none
Row: fleet-room TEST-1
"""


def run(args, env, timeout=120):
    return subprocess.run([sys.executable, str(FLEET), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, timeout=timeout)


class FleetRoomTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fleetroom-"))
        self.home = self.tmp / "home"
        partners = {
            # echoes stdin, exits 0
            "claude": {"argv": [sys.executable, str(FAKE), "echo"], "brief": "stdin", "model_flag": ["--model"], "model_after": 0},
            # echoes stdin, exits 0, pretends to be codex (so the cap applies)
            "codex": {"argv": [sys.executable, str(FAKE), "echo"], "brief": "stdin", "model_flag": ["--model"], "model_after": 0},
            # takes a brief pointer file as an argument, exits 0
            "grok": {"argv": [sys.executable, str(FAKE), "arg", "{brief}"], "brief": "file", "model_flag": []},
            # sleeps 120 s: for the stop-time and stop tests
            "slow": {"argv": [sys.executable, str(FAKE), "sleep", "120"], "brief": "stdin", "model_flag": []},
            # exits 7
            "bad": {"argv": [sys.executable, str(FAKE), "fail"], "brief": "stdin", "model_flag": []},
            # takes a brief pointer file like agy; the model sits in argv and --model replaces it
            "antigravity": {"argv": [sys.executable, str(FAKE), "arg", "{brief}", "MODEL-A"], "brief": "file",
                            "model_flag": [], "model_replace": "MODEL-A"},
            # stdin like the Gemini CLI, and only on the Google sign-in
            "gemini": {"argv": [sys.executable, str(FAKE), "echo"], "brief": "stdin", "model_flag": ["-m"],
                       "model_after": 0, "ready": "gemini_oauth"},
        }
        self.gemini_dir = self.tmp / "gemini"
        self.gemini_dir.mkdir()
        self.pfile = self.tmp / "partners.json"
        self.pfile.write_text(json.dumps(partners), encoding="utf-8")
        self.env = {**os.environ, "FLEET_ROOM_HOME": str(self.home), "FLEET_ROOM_PARTNERS": str(self.pfile),
                    "FLEET_ROOM_MIN_FREE_GB": "0", "FLEET_ROOM_SESSION": "tester",
                    "FLEET_ROOM_GEMINI_DIR": str(self.gemini_dir)}
        self.brief = self.tmp / "brief.md"
        self.brief.write_text(GOOD_BRIEF, encoding="utf-8")

    def open_room(self, name="t"):
        r = run(["open", "--name", name, "--cwd", str(self.tmp)], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def wait(self, room, timeout=90):
        return run(["wait", room, "--timeout", str(timeout)], self.env, timeout=timeout + 30)

    def status(self, room):
        r = run(["status", room, "--json"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)[0]["jobs"]

    # -- brief check -------------------------------------------------------------------

    def test_brief_without_fields_is_refused(self):
        room = self.open_room()
        bad = self.tmp / "bad.md"
        bad.write_text("Order: do a thing\nRow: a b\n", encoding="utf-8")
        r = run(["send", room, "claude", "--brief", str(bad)], self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("missing field 'Owner quote:'", r.stderr)
        self.assertIn("missing field 'Stop time:'", r.stderr)
        self.assertIn("missing field 'Result file:'", r.stderr)
        self.assertEqual(self.status(room), [])

    def test_brief_needs_exactly_one_row_line(self):
        room = self.open_room()
        two = self.tmp / "two.md"
        two.write_text(GOOD_BRIEF + "Row: other thing\n", encoding="utf-8")
        r = run(["send", room, "claude", "--brief", str(two)], self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("exactly one 'Row:", r.stderr)
        r = run(["send", room, "claude", "--brief", str(two), "--loose"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)

    # -- round trip ----------------------------------------------------------------------

    def test_send_wait_read_round_trip_with_tools_block(self):
        room = self.open_room()
        r = run(["send", room, "claude", "--brief", str(self.brief)], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        job = r.stdout.strip()
        w = self.wait(room)
        self.assertEqual(w.returncode, 0, w.stdout + w.stderr)
        out = run(["read", room, job], self.env).stdout
        self.assertIn("Row: fleet-room TEST-1", out)             # the brief reached the partner
        self.assertIn("## Tools you have", out)                   # with the tools block
        self.assertIn(str(FLEET.resolve()), out)                  # absolute script path prevents cwd hijack
        self.assertIn("say <room|all>", out)                      # runnable commands are named
        self.assertNotIn("python fleet_room.py say", out)
        self.assertIn("Result file named in the brief", out)
        meta = self.status(room)[0]
        self.assertEqual(meta["state"], "done")
        self.assertEqual(meta["exit_code"], 0)
        self.assertIsNotNone(meta["pid"])
        self.assertIsNotNone(meta["pid_start_time"])

    def test_grok_gets_brief_as_file_pointer_with_closing_line(self):
        room = self.open_room()
        r = run(["send", room, "grok", "--brief", str(self.brief), "--no-tools"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        job = r.stdout.strip()
        self.assertEqual(self.wait(room).returncode, 0)
        out = run(["read", room, job], self.env).stdout
        # Brief text is never passed inline on CLI args; a pointer to brief.md is passed instead.
        self.assertIn("Read that file first", out)
        self.assertIn("brief.md", out)
        self.assertNotIn("Row: fleet-room TEST-1", out)
        saved = (self.home / "rooms" / room / "jobs" / job / "brief.md").read_text(encoding="utf-8")
        self.assertIn("Row: fleet-room TEST-1", saved)
        self.assertIn("write your full answer as your final message", saved)
        meta = self.status(room)[0]
        self.assertEqual(meta["brief_handed"], "file")

    def test_failed_partner_is_reported_as_failed(self):
        room = self.open_room()
        r = run(["send", room, "bad", "--brief", str(self.brief)], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        w = self.wait(room)
        self.assertEqual(w.returncode, 2)
        meta = self.status(room)[0]
        self.assertEqual(meta["state"], "failed")
        self.assertEqual(meta["exit_code"], 7)

    # -- many sessions, many rooms, in parallel -------------------------------------------

    def test_two_rooms_fan_out_three_partners_each_in_parallel(self):
        env_a = {**self.env, "FLEET_ROOM_SESSION": "antigravity-A"}
        env_b = {**self.env, "FLEET_ROOM_SESSION": "antigravity-B"}
        ra = run(["open", "--name", "A", "--cwd", str(self.tmp)], env_a).stdout.strip()
        rb = run(["open", "--name", "B", "--cwd", str(self.tmp)], env_b).stdout.strip()
        t0 = time.monotonic()
        sa = run(["spawn", ra, "--brief", str(self.brief), "--partners", "claude,codex,grok"], env_a)
        sb = run(["spawn", rb, "--brief", str(self.brief), "--partners", "claude,codex,grok"], env_b)
        self.assertEqual(sa.returncode, 0, sa.stderr)
        self.assertEqual(sb.returncode, 0, sb.stderr)
        self.assertLess(time.monotonic() - t0, 60, "spawn must return at once, not wait for partners")
        self.assertEqual(len(sa.stdout.strip().splitlines()), 3)
        self.assertEqual(len(sb.stdout.strip().splitlines()), 3)
        self.assertEqual(self.wait(ra).returncode, 0)
        self.assertEqual(self.wait(rb).returncode, 0)
        for room, who in ((ra, "antigravity-A"), (rb, "antigravity-B")):
            jobs = self.status(room)
            self.assertEqual(sorted(j["partner"] for j in jobs), ["claude", "codex", "grok"])
            self.assertTrue(all(j["state"] == "done" for j in jobs), jobs)
            self.assertTrue(all(j["sent_by"] == who for j in jobs))
        # each room's jobs live under their own folder; nothing crossed over
        self.assertEqual(len(list((self.home / "rooms" / ra / "jobs").iterdir())), 3)
        self.assertEqual(len(list((self.home / "rooms" / rb / "jobs").iterdir())), 3)

    # -- alerts ----------------------------------------------------------------------------

    def test_alerts_flow_between_sessions_and_stay_room_scoped(self):
        room = self.open_room("alerts")
        r = run(["send", room, "claude", "--brief", str(self.brief)], self.env)
        job = r.stdout.strip()
        self.assertEqual(self.wait(room).returncode, 0)
        run(["say", room, "codex, read the claude answer first", "--from", "antigravity-A"], self.env)

        a = run(["inbox", "--room", room, "--as", "antigravity-A"], self.env).stdout
        self.assertIn("[job.started]", a)
        self.assertIn("[job.done]", a)
        self.assertIn(str(FLEET.resolve()), a)
        self.assertIn(f"read {room} {job}", a)
        self.assertNotIn(f"python fleet_room.py read {room} {job}", a)
        self.assertIn("[say]", a)
        self.assertIn("codex, read the claude answer first", a)

        again = run(["inbox", "--room", room, "--as", "antigravity-A"], self.env).stdout
        self.assertIn("no new messages", again)                   # A's cursor moved

        b = run(["inbox", "--room", room, "--as", "antigravity-B"], self.env).stdout
        self.assertIn("[job.done]", b)                            # B still sees everything

        # Private room traffic must NOT be copied into the global 'all' inbox.
        allbox = run(["inbox", "--as", "watcher"], self.env).stdout
        self.assertIn("[room.opened]", allbox)
        self.assertNotIn("[job.done]", allbox)
        self.assertNotIn("codex, read the claude answer first", allbox)

    def test_watch_returns_when_a_message_arrives(self):
        room = self.open_room("watch")
        run(["inbox", "--room", room, "--as", "w"], self.env)     # drain
        watcher = subprocess.Popen([sys.executable, str(FLEET), "watch", "--room", room, "--as", "w", "--timeout", "30"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env)
        time.sleep(1.5)
        run(["say", room, "ping from another session", "--from", "other"], self.env)
        out, _ = watcher.communicate(timeout=40)
        self.assertEqual(watcher.returncode, 0)
        self.assertIn("ping from another session", out)

    # -- limits ------------------------------------------------------------------------------

    def test_stop_time_kills_the_partner_and_posts_timeout(self):
        room = self.open_room("slow")
        pf = json.loads(self.pfile.read_text(encoding="utf-8"))
        pf["slow"]["argv"] = [sys.executable, str(FAKE), "sleep", "90"]
        self.pfile.write_text(json.dumps(pf), encoding="utf-8")
        r = run(["send", room, "slow", "--brief", str(self.brief), "--stop-minutes", "1"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        w = self.wait(room, timeout=100)
        self.assertEqual(w.returncode, 2, w.stdout)
        meta = self.status(room)[0]
        self.assertEqual(meta["state"], "timeout")
        self.assertFalse(_alive(meta["pid"]))
        box = run(["inbox", "--room", room, "--as", "x"], self.env).stdout
        self.assertIn("[job.timeout]", box)

    def test_stop_command_kills_only_that_job(self):
        room = self.open_room("stop")
        r1 = run(["send", room, "slow", "--brief", str(self.brief)], self.env)
        r2 = run(["send", room, "slow", "--brief", str(self.brief)], self.env)
        j1, j2 = r1.stdout.strip(), r2.stdout.strip()
        time.sleep(3)
        jobs = {j["job"]: j for j in self.status(room)}
        self.assertEqual(jobs[j1]["state"], "running")
        self.assertEqual(jobs[j2]["state"], "running")
        s = run(["stop", room, j1], self.env)
        self.assertEqual(s.returncode, 0, s.stderr)
        time.sleep(2)
        jobs = {j["job"]: j for j in self.status(room)}
        self.assertEqual(jobs[j1]["state"], "stopped")
        self.assertFalse(_alive(jobs[j1]["pid"]))
        self.assertEqual(jobs[j2]["state"], "running")
        self.assertTrue(_alive(jobs[j2]["pid"]))
        run(["close", room], self.env)
        time.sleep(2)
        jobs = {j["job"]: j for j in self.status(room)}
        self.assertEqual(jobs[j2]["state"], "stopped")
        self.assertFalse(_alive(jobs[j2]["pid"]))

    def test_codex_cap_refuses_the_fourth_run(self):
        pf = json.loads(self.pfile.read_text(encoding="utf-8"))
        pf["codex"] = pf["slow"]
        self.pfile.write_text(json.dumps(pf), encoding="utf-8")
        env = {**self.env, "FLEET_ROOM_MAX_CODEX": "3"}
        room = self.open_room("cap")
        for _ in range(3):
            r = run(["send", room, "codex", "--brief", str(self.brief)], env)
            self.assertEqual(r.returncode, 0, r.stderr)
        time.sleep(2)
        r = run(["send", room, "codex", "--brief", str(self.brief)], env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("3 Codex runs already going; the cap is 3", r.stderr)
        run(["close", room], env)

    def test_memory_floor_refuses_when_free_memory_is_below_it(self):
        env = {**self.env, "FLEET_ROOM_MIN_FREE_GB": "100000"}
        room = self.open_room("mem")
        r = run(["send", room, "claude", "--brief", str(self.brief)], env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("need 100000 GB to start a partner", r.stderr)

    def test_darwin_vm_stat_parser_and_default_floor(self):
        import importlib.util
        from unittest import mock
        spec = importlib.util.spec_from_file_location("fr_mod", str(FLEET))
        mod = importlib.util.module_from_spec(spec)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLEET_ROOM_MIN_FREE_GB", None)
            spec.loader.exec_module(mod)
        self.assertEqual(mod.MIN_FREE_GB, 2.0)
        sample = (
            "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
            "Pages free:                               100000.\n"
            "Pages active:                             200000.\n"
            "Pages inactive:                           100000.\n"
            "Pages speculative:                         62144.\n"
        )
        fake = mock.Mock(returncode=0, stdout=sample)
        with mock.patch.object(mod.subprocess, "run", return_value=fake):
            gb = mod._free_memory_gb_darwin()
        expected = (100000 + 100000 + 62144) * 16384 / 1024 ** 3
        self.assertAlmostEqual(gb, expected, places=4)

    def test_long_brief_is_handed_as_a_file_to_command_line_partners(self):
        room = self.open_room("long")
        big = self.tmp / "big.md"
        big.write_text(GOOD_BRIEF + "x" * 40000, encoding="utf-8")
        for partner in ("grok", "antigravity"):
            r = run(["send", room, partner, "--brief", str(big)], self.env)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.wait(room).returncode, 0)
        for j in self.status(room):
            self.assertEqual(j["state"], "done", j)
            self.assertEqual(j["brief_handed"], "file")
            out = run(["read", room, j["job"]], self.env).stdout
            self.assertIn("Read that file first", out)
            self.assertIn("brief.md", out)
            self.assertNotIn("x" * 1000, out)          # the 40 K brief itself did not go on the command line
            saved = (self.home / "rooms" / room / "jobs" / j["job"] / "brief.md").read_text(encoding="utf-8")
            self.assertIn("x" * 40000, saved)          # but it is there, whole, for the partner to read
            self.assertIn("## Tools you have", saved)

    def test_antigravity_takes_brief_as_file_and_model_replaces(self):
        room = self.open_room("agy")
        r = run(["send", room, "antigravity", "--brief", str(self.brief), "--no-tools", "--model", "MODEL-B"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        job = r.stdout.strip()
        self.assertEqual(self.wait(room).returncode, 0)
        out = run(["read", room, job], self.env).stdout
        self.assertIn("Read that file first", out)
        self.assertIn("brief.md", out)
        saved = (self.home / "rooms" / room / "jobs" / job / "brief.md").read_text(encoding="utf-8")
        self.assertIn("Row: fleet-room TEST-1", saved)
        meta = self.status(room)[0]
        self.assertEqual(meta["brief_handed"], "file")
        self.assertIn("MODEL-B", meta["argv"])
        self.assertNotIn("MODEL-A", meta["argv"])

    def test_gemini_is_refused_on_api_key_auth_and_runs_on_google_sign_in(self):
        room = self.open_room("gem")
        (self.gemini_dir / "settings.json").write_text(json.dumps({"security": {"auth": {"selectedType": "gemini-api-key"}}}), encoding="utf-8")
        r = run(["send", room, "gemini", "--brief", str(self.brief)], self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("not the subscription", r.stderr)
        (self.gemini_dir / "settings.json").write_text(json.dumps({"security": {"auth": {"selectedType": "oauth-personal"}}}), encoding="utf-8")
        r = run(["send", room, "gemini", "--brief", str(self.brief)], self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("has not signed in yet", r.stderr)
        (self.gemini_dir / "oauth_creds.json").write_text("{}", encoding="utf-8")
        r = run(["send", room, "gemini", "--brief", str(self.brief), "--no-tools"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.wait(room).returncode, 0)
        out = run(["read", room, r.stdout.strip()], self.env).stdout
        self.assertIn("Row: fleet-room TEST-1", out)

    def test_closed_room_refuses_new_jobs(self):
        room = self.open_room("closed")
        run(["close", room], self.env)
        r = run(["send", room, "claude", "--brief", str(self.brief)], self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("is closed", r.stderr)

    # -- security hardening tests (F01-F11) --------------------------------------------------

    def test_sandbox_write_modes_require_explicit_opt_in(self):
        room = self.open_room("sandbox")
        r = run(["send", room, "codex", "--brief", str(self.brief), "--sandbox", "workspace-write"], self.env)
        self.assertEqual(r.returncode, 1)
        self.assertIn("--allow-writes", r.stderr)

        r2 = run(["send", room, "codex", "--brief", str(self.brief), "--sandbox", "danger-full-access", "--allow-writes"], self.env)
        self.assertEqual(r2.returncode, 1)
        self.assertIn("--unsafe-auto-approve", r2.stderr)

        r3 = run(["send", room, "codex", "--brief", str(self.brief), "--sandbox", "workspace-write", "--allow-writes"], self.env)
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(self.wait(room).returncode, 0)

    def test_id_traversal_and_runner_containment_rejected(self):
        room = self.open_room("sec")
        for bad_id in ("../escape", "..\\escape", "a/b", "..", ".hidden", "room with space"):
            r = run(["status", bad_id], self.env)
            self.assertNotEqual(r.returncode, 0, bad_id)
            self.assertIn("invalid room id", r.stderr)

            r2 = run(["read", room, bad_id], self.env)
            self.assertNotEqual(r2.returncode, 0, bad_id)
            self.assertIn("invalid job id", r2.stderr)

            r3 = run(["inbox", "--room", bad_id], self.env)
            self.assertNotEqual(r3.returncode, 0, bad_id)
            self.assertIn("invalid inbox name", r3.stderr)

        # Internal _run must reject any directory outside FLEET_ROOM_HOME/rooms/<room>/jobs/<job>
        rogue = self.tmp / "rogue_job"
        rogue.mkdir()
        (rogue / "meta.json").write_text("{}", encoding="utf-8")
        r4 = run(["_run", str(rogue)], self.env)
        self.assertNotEqual(r4.returncode, 0)
        self.assertIn("escapes trusted root", r4.stderr)

    def test_ansi_control_sequences_stripped_on_read_and_inbox(self):
        room = self.open_room("ansi")
        ansi_brief = self.tmp / "ansi_brief.md"
        ansi_brief.write_text(
            GOOD_BRIEF + "\x1b[31mRED_ALERT\x1b[0m\x1b]0;pwned-title\x07\nclean\tline\rFAKE_PROMPT\n",
            encoding="utf-8",
        )
        r = run(["send", room, "claude", "--brief", str(ansi_brief), "--no-tools"], self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        job = r.stdout.strip()
        self.assertEqual(self.wait(room).returncode, 0)

        sanitized = run(["read", room, job], self.env).stdout
        self.assertNotIn("\x1b", sanitized)
        self.assertNotIn("\x07", sanitized)
        self.assertNotIn("\r", sanitized)
        self.assertIn("RED_ALERT", sanitized)
        self.assertIn("clean\tline", sanitized)

        raw = run(["read", room, job, "--raw"], self.env).stdout
        self.assertIn("\x1b[31m", raw)

        run(["say", room, "\x1b[2J\x1b]0;hijack\x07hello from partner", "--from", "p1"], self.env)
        box = run(["inbox", "--room", room, "--as", "reader1"], self.env).stdout
        self.assertNotIn("\x1b", box)
        self.assertNotIn("\x07", box)
        self.assertIn("hello from partner", box)

    def test_routing_redacts_urls_helpers_and_paths(self):
        fake_home = self.tmp / "fake_user_home"
        (fake_home / ".claude").mkdir(parents=True)
        (fake_home / ".claude" / "settings.json").write_text(json.dumps({
            "model": "claude-sonnet",
            "apiKeyHelper": "/usr/local/bin/secret-helper --token=SUPERSECRET",
            "env": {"ANTHROPIC_BASE_URL": "https://private-proxy.internal/v1"},
        }), encoding="utf-8")
        (fake_home / ".codex").mkdir(parents=True)
        (fake_home / ".codex" / "auth.json").write_text(json.dumps({
            "auth_mode": "chatgpt", "OPENAI_API_KEY": "sk-secret",
        }), encoding="utf-8")
        (fake_home / ".codex" / "config.toml").write_text(
            'model_provider = "openai"\nbase_url = "https://codex-private.internal/v1"\n',
            encoding="utf-8",
        )
        (fake_home / ".grok").mkdir(parents=True)
        (fake_home / ".grok" / "auth.json").write_text("{}", encoding="utf-8")

        env = {**self.env, "HOME": str(fake_home), "USERPROFILE": str(fake_home)}
        r = run(["routing"], env)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        self.assertIn("custom base_url: yes", out)
        self.assertIn("apiKeyHelper: yes", out)
        self.assertIn("grok: provider=xai-cli   configured: yes", out)
        self.assertNotIn("private-proxy.internal", out)
        self.assertNotIn("secret-helper", out)
        self.assertNotIn("SUPERSECRET", out)
        self.assertNotIn("codex-private.internal", out)
        self.assertNotIn("sk-secret", out)
        self.assertNotIn(str(fake_home), out)


class SecurityUnitTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT))
        import fleet_room
        self.fr = fleet_room

    def test_partner_env_uses_minimal_allowlist(self):
        poisoned = {
            "OPENAI_API_KEY": "k", "ANTHROPIC_BASE_URL": "u", "ANTHROPIC_API_KEY": "k",
            "OPENROUTER_API_KEY": "k", "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "x",
            "LITELLM_PROXY": "p", "XAI_API_KEY": "k", "GEMINI_API_KEY": "k", "GOOGLE_API_KEY": "k",
            "AWS_SECRET_ACCESS_KEY": "aws-sec", "DATABASE_URL": "postgres://user:pass@host/db",
            "GITHUB_TOKEN": "ghp_12345", "STRIPE_API_KEY": "sk_live_123", "RANDOM_SECRET": "shh",
            "PATH": "keep-path", "FLEET_ROOM_SESSION": "sess-1",
        }
        saved = dict(os.environ)
        try:
            os.environ.update(poisoned)
            env = self.fr.child_env()
        finally:
            os.environ.clear()
            os.environ.update(saved)
        for k in poisoned:
            if k not in ("PATH", "FLEET_ROOM_SESSION"):
                self.assertNotIn(k, env, f"secret env var leaked: {k}")
        self.assertEqual(env["PATH"], "keep-path")
        self.assertEqual(env["FLEET_ROOM_SESSION"], "sess-1")

    def test_default_partners_have_no_bypass_approval_flags(self):
        forbidden = ("--dangerously-skip-permissions", "--always-approve", "--approval-mode", "yolo", "approval_policy=never")
        for name, spec in self.fr.DEFAULT_PARTNERS.items():
            argv = self.fr.build_argv(name, spec, brief_text="ptr", cwd=Path("."), sandbox="read-only", model=None, unsafe_auto_approve=False)
            for tok in forbidden:
                self.assertNotIn(tok, argv, f"{name} default argv must not contain {tok}: {argv}")
            self.assertNotEqual(spec.get("brief"), "arg", f"{name} must not pass raw brief inline")

            # Opt-in unsafe mode adds the partner's unsafe_flags
            unsafe_argv = self.fr.build_argv(name, spec, brief_text="ptr", cwd=Path("."), sandbox="read-only", model=None, unsafe_auto_approve=True)
            for flag in spec.get("unsafe_flags", []):
                self.assertIn(flag, unsafe_argv)

    def test_resolve_executable_refuses_relative_and_cwd_hijack(self):
        with self.assertRaises(OSError):
            self.fr.resolve_executable("./evil_bin")
        with self.assertRaises(OSError):
            self.fr.resolve_executable("..\\evil_bin")
        with tempfile.TemporaryDirectory() as d:
            fake_exe = Path(d) / ("hijack_test_bin.exe" if os.name == "nt" else "hijack_test_bin")
            fake_exe.write_text("echo pwned", encoding="utf-8")
            if os.name != "nt":
                os.chmod(fake_exe, 0o755)
            old_cwd = os.getcwd()
            old_path = os.environ.get("PATH", "")
            try:
                os.chdir(d)
                os.environ["PATH"] = "." + os.pathsep + old_path
                with self.assertRaises(OSError):
                    self.fr.resolve_executable("hijack_test_bin")
            finally:
                os.chdir(old_cwd)
                os.environ["PATH"] = old_path

    def test_pid_matches_rejects_mismatched_start_time(self):
        self.assertTrue(self.fr.pid_matches(os.getpid(), self.fr.process_start_time(os.getpid())))
        self.assertFalse(self.fr.pid_matches(os.getpid(), expected_start_time=999999999999999999))

    def test_no_dated_incident_or_private_boilerplate(self):
        src = FLEET.read_text(encoding="utf-8")
        self.assertIsNone(self.fr.re.search(r"\b\d{1,2}\s+[A-Z][a-z]{2}\s+202\d\b", src))
        self.assertNotIn("force-push", self.fr.TOOLS_MD)
        self.assertNotIn("no passwords", self.fr.TOOLS_MD)


def _alive(pid):
    sys.path.insert(0, str(ROOT))
    import fleet_room
    return fleet_room.pid_alive(int(pid))


if __name__ == "__main__":
    unittest.main()
