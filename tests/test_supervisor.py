"""The supervisor's engine pieces, in-process: a Codex coordinator's ParkOnStop
and `codex queue` wake (agy's pointer text), adopting turns after a restart,
an agy worker's turn (NDJSON stdin, its custom agent, tokens, a denial)."""

import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/swarm/scripts"))

from apiary import adapters, hooks, manage, supervisor, switch, tools, view  # noqa: E402
from tests.test_tools import Base, _Claude  # noqa: E402


class CodexCoordinator(Base):
    def setUp(self):
        super().setUp()
        self.add("w")
        import os
        os.environ["SWARM_ID"] = self.sw().id
        with self.sw().edit() as d:
            d["members"]["coordinator"].update({"harness": "codex", "conversation_id": "T1"})
        self.queued = []
        self.patch = [
            mock.patch.object(adapters, "codex_last_completed_turn", return_value="turn-1"),
            mock.patch.object(adapters, "codex_idle", return_value=True),
            mock.patch.object(adapters, "codex_queue",
                              side_effect=lambda t, m: (self.queued.append((t, m)), (True, ""))[1]),
            mock.patch.object(supervisor, "now", return_value=time.time() + 30),
            mock.patch.object(supervisor, "log"),
        ]
        for p in self.patch:
            p.start()

    def tearDown(self):
        for p in reversed(self.patch):
            p.stop()
        super().tearDown()

    def test_turn_end_parks_and_a_ring_is_queued_as_a_pointer(self):
        self.j("post_message", "--text", "@coordinator [done] x", member="w")  # coordinator is mid-turn: a nudge
        sup = supervisor.Supervisor(self.sw())
        sup.notify_coordinator(self.sw().load())
        self.assertEqual(self.queued, [("T1", "[swarm] new board message #2\n[board] the latest message is #2 "
                                              "(you have read up to #1). Read anything you have missed, and wait for "
                                              "messages when you have nothing left to do.")])
        c = self.roster()["coordinator"]
        self.assertEqual((c["wake_mode"], c["rings"], c["nudges"], c["last_nudged_seq"]), ("working", [], [], 2))
        # the same completed turn is not parked again; nothing new: nothing queued
        sup.notify_coordinator(self.sw().load())
        self.assertEqual(len(self.queued), 1)

    def test_parked_coordinator_is_rung_once(self):
        self.text("swarm_wait", "--since", "1")
        self.j("post_message", "--text", "@coordinator ready", member="w")
        sup = supervisor.Supervisor(self.sw())
        sup.notify_coordinator(self.sw().load())
        self.assertTrue(self.queued[0][1].startswith("[swarm] new board message #2\n"))
        self.assertEqual(len(self.queued), 1)


    def test_rings_wait_while_its_model_is_out_of_quota(self):
        self.text("swarm_wait", "--since", "1")
        self.j("post_message", "--text", "@coordinator ready", member="w")
        sup = supervisor.Supervisor(self.sw())
        with mock.patch.object(tools, "coordinator_out_until", return_value=time.time() + 3600):
            sup.notify_coordinator(self.sw().load())
        self.assertEqual((self.queued, self.roster()["coordinator"]["rings"]), ([], [2]))
        sup.last_coord_queue = 0
        sup.notify_coordinator(self.sw().load())
        self.assertEqual(len(self.queued), 1)


class Adopt(Base):
    def test_only_a_dead_turn_is_an_interrupted_turn(self):
        self.add("a")
        self.add("b")
        import os
        os.environ["SWARM_ID"] = self.sw().id
        with self.sw().edit() as d:
            d["members"]["a"].update({"pid": 999999, "turns": 1, "wake_mode": "working"})
            d["members"]["b"].update({"pid": 0, "turns": 1, "wake_mode": "working", "rings": [2]})
        supervisor.Supervisor(self.sw()).adopt()
        a, b = self.roster()["a"], self.roster()["b"]
        self.assertEqual((a["pid"], a["wake_mode"], a["last_error"]),
                         (0, "mentions", "turn interrupted by a supervisor restart"))
        self.assertEqual((b["wake_mode"], b["rings"]), ("working", [2]))
        self.assertNotIn("last_error", b)


    def test_a_turn_that_ended_unseen_is_settled_from_its_log(self):
        import os
        for n in ("done", "out"):
            self.add(n)
        os.environ["SWARM_ID"] = self.sw().id
        logs = self.sw().logs
        (logs / "done.1.log").write_text("SESSION s-done\nRESULT ok\n")
        (logs / "out.1.log").write_text("SESSION s-out\nERROR You've hit your 5-hour limit\n")
        with self.sw().edit() as d:
            for n in ("done", "out"):
                d["members"][n].update({"pid": 999999, "turns": 1, "wake_mode": "working",
                                        "turn_log": str(logs / f"{n}.1.log")})
        with mock.patch.object(supervisor, "log"):
            supervisor.Supervisor(self.sw()).adopt()
        done, out = self.roster()["done"], self.roster()["out"]
        self.assertEqual((done["started"], done["last_error"]), (True, ""))
        # its conversation exists: the next turn resumes it instead of starting it again
        self.assertTrue(out["started"])
        self.assertTrue(out["quota_pause"]["probe"])


class QuotaPause(Base):
    """A turn that fails on quota pauses its member until the reset, on every harness."""

    def fail(self, harness, model, res):
        import os
        self.add("w")
        os.environ["SWARM_ID"] = self.sw().id
        os.environ["APIARY_NO_QUOTA_REFRESH"] = "1"
        with self.sw().edit() as d:
            d["members"]["w"].update({"harness": harness, "model": model, "desired_model": model, "turns": 1,
                                      "wake_mode": "working"})

        class _Ad(adapters.FakeAdapter):
            def parse(self, log):
                return {"session_id": "s1", "error": "limit", "quota": True, **res}

            def argv(self, **kw):
                return ["true"]

        self.t = time.time()
        for p in (mock.patch.dict(adapters.ADAPTERS, {harness: _Ad("x")}), mock.patch.object(supervisor, "log"),
                  mock.patch.object(supervisor, "now", side_effect=lambda: self.t)):
            p.start()
            self.addCleanup(p.stop)
        sup = supervisor.Supervisor(self.sw())
        sup.turn_ended("w", {"log": Path("x")}, 1)
        return sup

    def check(self, sup, reset):
        w = self.roster()["w"]
        self.assertAlmostEqual(w["quota_pause"]["until"], reset, delta=2)
        self.assertEqual(int(w.get("failures") or 0), 0)
        # posts naming it do not run it into the limit again; they are kept
        for text in ("@w go on", "@w hello?"):
            self.j("post_message", "--text", text)
            sup.schedule(self.sw().load())
        self.assertEqual((sup.procs, self.roster()["w"]["rings"]), ({}, [2]))
        # the reset resumes it, with what it missed
        self.t = reset + supervisor.quota.RESET_GRACE_S + 3
        sup.schedule(self.sw().load())
        sup.procs.pop("w")["popen"].wait()
        w = self.roster()["w"]
        self.assertNotIn("quota_pause", w)
        self.assertEqual((w["turns"], w["rings"]), (2, []))
        prompt = (self.sw().logs / "w.2.in").read_text()
        self.assertTrue(prompt.startswith(f"[quota] The pause is over: {w['model']} has quota again"))
        self.assertIn("\n[swarm] new board message #2", prompt)

    def test_claude(self):
        reset = time.time() + 3000
        info = {"status": "rejected", "rateLimitType": "five_hour", "resetsAt": reset,
                "unifiedWindows": {"five_hour": {"utilization": 1, "resetsAt": reset, "status": "rejected"}}}
        self.check(self.fail("claude", "claude:opus", {"rate_limit": info}), reset)

    def test_codex(self):
        reset = time.time() + 3000
        rl = {"limit_id": "codex", "secondary": {"used_percent": 100.0, "window_minutes": 10080, "resets_at": reset},
              "credits": {"has_credits": True, "balance": "5"}}
        self.check(self.fail("codex", "codex:gpt-6-luna", {"rate_limits": rl}), reset)

    def test_agy(self):
        # no usage numbers: agy's own words
        self.check(self.fail("agy", "agy:gemini-4-neon-high",
                             {"error": "Individual quota reached. Resets in 50m0s."}), time.time() + 3000)

    def test_naming_the_same_model_retries_now(self):
        reset = time.time() + 3000
        info = {"status": "rejected", "rateLimitType": "five_hour", "resetsAt": reset}
        sup = self.fail("fake", "fake:a", {"rate_limit": info})
        with mock.patch.object(manage.view, "supervisor_alive", return_value=True):
            row = [m for m in self.j("swarm", "status")["members"] if m["name"] == "w"][0]
            self.assertEqual(row["state"], "paused")
            self.assertEqual(row["resumes"], supervisor.quota.format_time(reset))
            self.assertIn(f"paused until {row['resumes']}", self.text("read_board", "--status"))
        self.assertIn("is out of quota until", self.err("swarm", "add", "--name", "x", "--model", "fake:a",
                                                        "--brief", "b"))
        self.j("swarm", "model", "--name", "w", "--model", "fake:a")
        sup.schedule(self.sw().load())
        sup.procs.pop("w")["popen"].wait()
        self.assertEqual(self.roster()["w"]["turns"], 2)


class Reserve(Base):
    """Workers on the coordinator's plan leave the end of its quota to it."""

    def setUp(self):
        import os
        super().setUp()
        self.add("w")
        os.environ["SWARM_ID"] = self.sw().id
        with self.sw().edit() as d:
            d["members"]["coordinator"].update({"harness": "fake", "model": "fake:a"})
            d["members"]["w"].update({"model": "fake:a", "desired_model": "fake:a"})
        for p in (mock.patch.object(supervisor, "log"),
                  mock.patch.object(adapters.FakeAdapter, "argv", lambda *a, **kw: ["true"])):
            p.start()
            self.addCleanup(p.stop)
        self.sup = supervisor.Supervisor(self.sw())

    def report(self, five, week=0.1):
        self.reset = int(time.time()) + 3000
        supervisor.quota.record("fake", supervisor.quota.from_claude({"unifiedWindows": {
            "five_hour": {"utilization": five, "resetsAt": self.reset},
            "seven_day": {"utilization": week, "resetsAt": self.reset + 90000}}}))

    def test_nothing_starts_under_the_reserve(self):
        self.report(0.96)
        self.sup.schedule(self.sw().load())
        w = self.roster()["w"]
        self.assertEqual((self.sup.procs, w["quota_pause"]["until"]), ({}, self.reset))
        self.assertNotIn("notices", self.roster()["coordinator"])
        self.assertIn("swarm reserve --percent 0", self.err("swarm", "model", "--name", "w", "--model", "fake:a"))
        with mock.patch.object(manage.view, "supervisor_alive", return_value=True):
            row = [m for m in self.j("swarm", "status")["members"] if m["name"] == "w"][0]
        self.assertEqual((row["state"], row["paused_for"]), ("paused", "the quota reserve (swarm reserve)"))
        self.assertEqual(self.j("swarm", "reserve", "--percent", "2%"),
                         {"status": "set", "reserve": {"fake": {"percent": 2.0, "weekly": 2.0}}})
        self.sup.schedule(self.sw().load())
        self.sup.procs.pop("w")["popen"].wait()
        self.assertTrue((self.sw().logs / "w.1.in").read_text().startswith("You have just started."))

    def test_other_plans_are_not_held(self):
        with self.sw().edit() as d:
            d["members"]["coordinator"]["harness"] = "claude"
        self.report(0.96)
        self.sup.schedule(self.sw().load())
        self.sup.procs.pop("w")["popen"].wait()

    def test_settings_are_checked(self):
        self.assertEqual(self.j("swarm", "reserve"), {"reserve": {"fake": {"percent": 5.0, "weekly": 2.0}}})
        self.assertIn("0 (off) to 50", self.err("swarm", "reserve", "--percent", "95"))
        self.assertIn("unknown harness", self.err("swarm", "reserve", "--harness", "nope"))
        self.assertIn("only @coordinator", self.err("swarm", "reserve", "--percent", "0", member="w"))

    def test_a_weekly_reserve_is_told_once(self):
        self.add("v")
        with self.sw().edit() as d:
            d["members"]["v"].update({"model": "fake:a", "desired_model": "fake:a"})
        self.report(0.5, week=0.98)
        self.sup.schedule(self.sw().load())
        self.assertEqual(len(self.roster()["coordinator"]["notices"]), 1)
        out = self.text("swarm_wait", "--since", "2", "--timeout", "5")
        self.assertIn("[quota] The fake plan is out until", out)
        self.assertIn("but for its 2% reserve", out)
        self.assertNotIn("[timeout]", out)
        self.assertNotIn("notices", self.roster()["coordinator"])

    def running(self):
        import subprocess
        p = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.sup.procs["w"] = {"pid": p.pid, "popen": p, "log": None, "kind": "start", "started": time.time()}
        with self.sw().edit() as d:
            d["members"]["w"].update({"pid": p.pid, "turns": 1, "started": True, "turn_kind": "start"})
        return p

    def test_a_fast_burn_ends_turns_early(self):
        p = self.running()
        self.report(0.88)  # 12% left: over the 5% reserve
        self.sup.watch_quota(self.sw().load())
        self.assertNotIn("quota_stop", self.roster()["w"])
        self.sup.burn["fake:a"] = [(time.time() - 120, 0.24, self.reset)]  # but 6% a minute: 12% in two
        self.sup.quota_watched = 0
        self.sup.watch_quota(self.sw().load())
        stop = self.roster()["w"]["quota_stop"]
        self.assertEqual((stop["floor"], stop.get("done")), ([0.05, 0.02], None))
        self.assertAlmostEqual(stop["lines"][0], 0.17, places=2)
        self.assertIsNone(p.poll())  # it ends after its step

    def test_under_half_the_reserve_a_turn_stops_at_once(self):
        p = self.running()
        self.report(0.98)
        self.sup.watch_quota(self.sw().load())
        self.assertEqual(p.wait(5), -2)  # SIGINT
        self.assertTrue(self.roster()["w"]["quota_stop"]["done"])
        self.sup.reap()
        w = self.roster()["w"]
        self.assertEqual((w["quota_pause"]["until"], w.get("failures"), view.member_state("w", w, True)),
                         (self.reset, 0, "paused"))
        self.assertFalse(w["quota_pause"]["compact"])  # what is left is the coordinator's

    def test_a_pause_of_days_is_told_with_the_choices(self):
        d = {"members": {"coordinator": {}}}
        until = time.time() + 3 * 86400
        with mock.patch.object(supervisor.quota, "other_plans", return_value={"codex": 0.62}):
            self.sup.tell_long(d, {"model": "fake:a", "until": time.time() + 3 * 3600})  # a 5-hour window: no
            self.assertNotIn("notices", d["members"]["coordinator"])
            self.sup.tell_long(d, {"model": "fake:a", "until": until})  # ran out: no reserve to offer
            self.sup.tell_long(d, {"model": "fake:a", "until": until + 60})  # the same reset
        (n,) = d["members"]["coordinator"]["notices"]
        self.assertTrue(n.startswith("[quota] The fake plan is out until "))
        self.assertNotIn("reserve", n)
        self.assertIn("swarm model --name <worker> --model <model>", n)
        self.assertTrue(n.endswith("Quota left: codex 62%."))

    def test_a_wait_with_only_paused_workers_times_out_once(self):
        self.report(0.96)
        self.sup.schedule(self.sw().load())
        with mock.patch.object(tools.view, "supervisor_alive", return_value=True):
            self.assertIn("paused for quota: w until", self.text("swarm_wait", "--since", "1", "--timeout", "1"))
        sw, stop = self.sw(), {"flag": False}
        import threading
        threading.Timer(1.5, lambda: stop.__setitem__("flag", True)).start()
        t0 = time.time()
        tools._block(sw, "coordinator", 1, 0, t0, stop, 1)
        self.assertGreater(time.time() - t0, 1)  # held until it was stopped
        with mock.patch.object(tools, "WAIT_MAX_S", 1.0):  # but not until its prompt cache goes cold
            t0 = time.time()
            self.assertIn("paused for quota: w until", tools._block(sw, "coordinator", 1, 0, t0, {"flag": False}, 1))
            self.assertLess(time.time() - t0, 3)


class Compaction(Base):
    """A long conversation is compacted before a pause that outlives its prompt cache."""

    def setUp(self):
        super().setUp()
        self.add("w")
        os.environ["SWARM_ID"] = self.sw().id
        self.runs = []

        def argv(_, **kw):
            self.runs.append(kw["kind"])
            return ["echo", self.output]
        self.output = "COMPACTED"
        for p in (mock.patch.object(supervisor, "log"), mock.patch.object(adapters.FakeAdapter, "argv", argv)):
            p.start()
            self.addCleanup(p.stop)
        self.sup = supervisor.Supervisor(self.sw())

    def stopped(self, resumes_in=7200, context=300_000, **row):
        """The turn of w ends at the reserve."""
        log = self.sw().logs / "w.1.log"
        log.write_text(f"SESSION s-w\nCONTEXT {context}\n")
        stop = {"model": "fake:a", "t": 0, "until": time.time() + resumes_in, "windows": True, "lines": [0.05, 0.02],
                "done": True}
        with self.sw().edit() as d:
            d["members"]["coordinator"].update({"harness": "fake", "model": "fake:a"})
            d["members"]["w"].update({"model": "fake:a", "desired_model": "fake:a", "turns": 1, "pid": 1,
                                      "turn_log": str(log), "turn_kind": "start", "quota_stop": stop, **row})
        self.sup.turn_ended("w", {"kind": "start", "log": log}, 0)
        self.sup.schedule(self.sw().load())

    def finish(self):
        self.sup.procs["w"]["popen"].wait()
        self.sup.reap()

    def test_not_out_of_the_coordinators_part(self):
        supervisor.quota.record("fake", supervisor.quota.from_claude({"unifiedWindows": {
            "five_hour": {"utilization": 0.97, "resetsAt": int(time.time()) + 7200}}}))
        log = self.sw().logs / "w.1.log"
        log.write_text("SESSION s-w\nCONTEXT 300000\n")
        m = {"model": "fake:a", "harness": "fake", "started": True, "turn_log": str(log), "turn_ended": time.time(),
             "turn_kind": "start"}
        pause = {"model": "fake:a", "until": time.time() + 7200}
        self.assertTrue(self.sup.compacts(m, pause))
        self.assertFalse(self.sup.compacts(m, dict(pause, floor=[0.05, 0.02])))
        for used, out in ((0.98, True), (0.99, False)):  # of the week, half the reserve is enough
            supervisor.quota.record("fake", supervisor.quota.from_claude({"unifiedWindows": {
                "seven_day": {"utilization": used, "resetsAt": int(time.time()) + 86400}}}))
            self.assertEqual(self.sup.compacts(m, dict(pause, floor=[0.05, 0.02])), out)

    def test_compacts_once_then_sleeps_and_says_so_at_the_resume(self):
        self.stopped()
        w = self.roster()["w"]
        self.assertEqual((self.runs, w["turn_kind"], w["turns"]), (["compact"], "compact", 1))
        self.assertEqual((self.sw().logs / "w.1.compact.in").read_text(), "/compact")
        self.assertEqual(view.member_state("w", w, True), "paused")
        # it does nothing else, no hook gives it work, and the reserve does not stop it
        self.assertIs(hooks.worker_step(self.sw(), "w", "fake", {})["continue"], False)
        self.assertIsNone(hooks.worker_step(self.sw(), "w", "agy", {}))  # agy's runs before the compaction too
        self.assertEqual(hooks.worker_step(self.sw(), "w", "agy", {}), {"terminationBehavior": "terminate"})
        self.assertIsNone(hooks.worker_stop(self.sw(), "w", "fake", {}))
        self.j("post_message", "--text", "@w one more thing")  # waits for the reset
        self.sup.watch_quota(self.sw().load())
        self.finish()
        self.sup.schedule(self.sw().load())
        w = self.roster()["w"]
        self.assertEqual((self.runs, w["pid"], w["compacted"], w["last_error"]), (["compact"], 0, True, ""))
        self.assertNotIn("quota_stop", w)
        with self.sw().edit() as d:
            d["members"]["w"]["quota_pause"]["until"] = 0
        self.sup.schedule(self.sw().load())
        self.finish()
        prompt = (self.sw().logs / "w.2.in").read_text()
        self.assertEqual((self.runs, self.roster()["w"]["compacted"]), (["compact", "resume"], False))
        self.assertIn("[quota] The pause is over", prompt)
        self.assertIn("[swarm] new board message #2", prompt)
        self.assertIn("Read your brief again (#1)", prompt)

    def test_a_failure_leaves_a_plain_pause(self):
        self.output = "ERROR nope"
        self.stopped()
        self.finish()
        self.sup.schedule(self.sw().load())
        w = self.roster()["w"]
        self.assertEqual((self.runs, self.sup.procs, w["compacted"], w["last_error"]), (["compact"], {}, False, ""))
        self.assertGreater(w["quota_pause"]["until"], time.time())

    def test_a_restart_settles_it(self):
        self.stopped()
        self.sup.procs.pop("w")["popen"].wait()
        supervisor.Supervisor(self.sw()).adopt()
        w = self.roster()["w"]
        self.assertEqual((w["compacted"], w["last_error"], w["pid"]), (True, "", 0))

    def test_one_that_hangs_is_stopped(self):
        self.stopped()
        p = self.sup.procs["w"]
        with mock.patch.object(supervisor.os, "killpg") as kill:
            self.sup.limit_compaction("w", p)
            kill.assert_not_called()
            p["started"] -= supervisor.COMPACT_TIMEOUT_S + 1
            self.sup.limit_compaction("w", p)
            kill.assert_called_once()
        self.finish()

    def test_not_worth_it(self):
        for name, kw in {"the cache outlives the pause": {"resumes_in": 1200}, "short": {"context": 100_000},
                         "size unknown": {"context": 0}, "another model": {"revive": True}}.items():
            with self.subTest(name):
                self.stopped(**kw)
                self.assertEqual(self.runs, [])

    def test_a_cold_cache_is_left_alone(self):
        m = {"harness": "fake", "started": True, "turn_kind": "resume", "turn_log": "x", "turn_ended": time.time()}
        pause = {"until": time.time() + 9000}
        with mock.patch.object(adapters.FakeAdapter, "context_tokens", return_value=10**6):
            self.assertTrue(self.sup.compacts(m, pause))
            self.assertFalse(self.sup.compacts({**m, "turn_ended": time.time() - 1801}, pause))
            self.assertFalse(self.sup.compacts({**m, "turn_kind": "compact"}, pause))


class AgyTurn(Base):
    def test_agy_turn_in_and_out(self):
        import json
        import os
        self.add("g")
        os.environ["SWARM_ID"] = self.sw().id
        os.environ["APIARY_NO_QUOTA_REFRESH"] = "1"
        with self.sw().edit() as d:
            d["members"]["g"].update({"harness": "agy", "conversation_id": "", "model": "agy:gemini-4-neon-high",
                                      "desired_model": "agy:gemini-4-neon-high"})
        calls = []

        class _Agy(adapters.AgyAdapter):
            def argv(self, **kw):
                calls.append(kw)
                return ["true"]

        fix = Path(__file__).resolve().parent / "fixtures" / "agy_denied.jsonl"
        usage = {"t": time.time(), "windows": [], "credits": False}
        with mock.patch.dict(adapters.ADAPTERS, {"agy": _Agy()}), mock.patch.object(supervisor, "log"), \
                mock.patch.object(supervisor.quota, "record") as rec:
            sup = supervisor.Supervisor(self.sw())
            sup.start_turn("g", "start")
            p = sup.procs.pop("g")
            p["popen"].wait()
            line = Path(str(p["log"])[:-4] + ".in").read_text()
            self.assertEqual(json.loads(line)["event"], "user")
            self.assertTrue(json.loads(line)["message"]["content"].startswith("You have just started."))
            self.assertEqual((calls[0]["member"], calls[0]["swarm_dir"], calls[0]["model"]),
                             ("g", str(self.sw().dir), "gemini-4-neon-high"))
            p["log"].write_text(fix.read_text())
            with mock.patch.object(_Agy, "usage_record", return_value=usage):
                orig = adapters.AgyAdapter.parse
                with mock.patch.object(_Agy, "parse", lambda self_, lp: dict(orig(self_, lp), agy_usage=usage)):
                    sup.turn_ended("g", p, 0)
            rec.assert_called_with("agy", usage)
        g = self.roster()["g"]
        self.assertEqual((g["conversation_id"], g["started"]), ("01c6491b-64b9-45cb-a317-e85cd8f87478", True))
        self.assertEqual(g["tokens"], 22227)
        self.assertTrue(g["last_error"].startswith("agy denied write_file"))
        self.assertEqual(g["wake_mode"], "mentions")  # parked (ParkOnStop), not failed
        self.assertEqual(self.j("swarm", "status")["members"][1]["tokens"], 22227)


class Grants(Base):
    """A member runs bypass only when the grants ledger (outside every sandbox)
    says so; members.json alone, which a sandboxed worker can write, is not enough."""

    def launch(self, name):
        import os
        os.environ["SWARM_ID"] = self.sw().id
        calls = []

        class _Fake(adapters.FakeAdapter):
            def argv(self, **kw):
                calls.append(kw)
                return ["true"]

        with mock.patch.dict(adapters.ADAPTERS, {"fake": _Fake("fake")}), mock.patch.object(supervisor, "log") as lg:
            sup = supervisor.Supervisor(self.sw())
            sup.start_turn(name, "start")
            sup.procs.pop(name)["popen"].wait()
        return calls[0], lg

    def test_granted_bypass_runs_bypass(self):
        self.add("w", permissions="bypass", mcp="none")
        kw, _ = self.launch("w")
        self.assertEqual((kw["permissions"], kw["mcp"]), ("bypass", "none"))

    def test_bypass_written_into_members_runs_sandboxed(self):
        self.add("w")
        with self.sw().edit() as d:  # what a sandboxed worker could do to the board directory
            d["members"]["w"]["permissions"] = "bypass"
        kw, lg = self.launch("w")
        self.assertEqual((kw["permissions"], kw["mcp"]), ("auto", "browser"))
        lg.assert_any_call("w: permissions bypass is not in the grants ledger; running it sandboxed (auto)")


class AgyCredits(Base):
    """useG1Credits on, yet a turn failed on quota: credits are not assumed to pay
    again until the exhausted windows reset."""

    def test_failed_credits_stick_until_reset(self):
        from apiary import quota
        reset = time.time() + 3600
        rec = {"t": time.time(), "credits": True,
               "windows": [{"name": "Gemini: 5h", "remaining": 0.0, "resets_at": reset, "prefixes": ["gemini"]}]}
        supervisor.record_quota("agy", {"quota": True, "agy_usage": rec})
        stored = quota.load()["agy"]
        self.assertEqual((stored["credits"], stored["credits_failed_until"]), (False, reset))
        quota.record("agy", dict(rec, t=time.time() + 1))  # a fresh `agy usage` reading, setting still on
        self.assertFalse(quota.load()["agy"]["credits"])
        quota.record("agy", dict(rec, t=reset + 1))  # after the reset the setting counts again
        self.assertTrue(quota.load()["agy"]["credits"])


class LanAddress(unittest.TestCase):
    def test_private_lan_address_beats_tunnels_and_bridges(self):
        import subprocess as sp
        out = sp.CompletedProcess([], 0, stdout="198.18.0.1 172.17.0.1 192.168.60.120 fe80::1\n")
        with mock.patch.object(supervisor.subprocess, "run", return_value=out):
            self.assertEqual(supervisor.lan_ip(), "192.168.60.120")
        out = sp.CompletedProcess([], 0, stdout="198.18.0.1\n")
        with mock.patch.object(supervisor.subprocess, "run", return_value=out), \
                mock.patch.object(supervisor.socket, "socket", side_effect=OSError):
            self.assertEqual(supervisor.lan_ip(), "198.18.0.1")  # nothing better: still a link



class Switch(Base):
    """swarm model: a long conversation is compacted on the old model first, and
    another harness gets the brief, the summary and the transcript."""

    def setUp(self):
        super().setUp()
        self.add("w", brief="build the thing")
        os.environ["SWARM_ID"] = self.sw().id
        self.runs = []

        def argv(ad, **kw):
            self.runs.append((ad.name, kw["kind"], kw["model"]))
            return ["echo", self.output]
        self.output = "COMPACTED"
        self.transcript = Path(self.tmp.name) / "conv.jsonl"
        self.transcript.write_text("{}\n")
        for p in (mock.patch.object(supervisor, "log"), mock.patch.object(adapters.FakeAdapter, "argv", argv),
                  mock.patch.object(_Claude, "argv", argv),
                  mock.patch.object(adapters.FakeAdapter, "transcript", lambda *_: str(self.transcript)),
                  mock.patch.object(adapters.FakeAdapter, "summary", lambda *_: "half done"),
                  mock.patch.object(adapters.FakeAdapter, "readable_summary", True)):
            p.start()
            self.addCleanup(p.stop)
        self.sup = supervisor.Supervisor(self.sw())

    def ran(self, context=300_000, **row):
        """w has had a turn and sleeps."""
        log = self.sw().logs / "w.1.log"
        log.write_text(f"CONTEXT {context}\n")
        with self.sw().edit() as d:
            d["members"]["w"].update({"model": "fake:a", "desired_model": "fake:a", "turns": 1, "started": True,
                                      "conversation_id": "C1", "turn_log": str(log), "turn_ended": time.time(),
                                      "turn_kind": "start", "wake_mode": "mentions", **row})

    def step(self):
        """The supervisor's next tick, and the end of what it ran."""
        self.sup.schedule(self.sw().load())
        for p in self.sup.procs.values():
            p["popen"].wait()
        self.sup.reap()

    def test_a_long_conversation_is_compacted_first(self):
        self.ran()
        self.assertEqual(self.j("swarm", "model", "--name", "w", "--model", "fake:b")["status"], "switching")
        self.step()
        self.assertEqual((self.runs, self.roster()["w"]["model"]), ([("fake", "compact", "a")], "fake:a"))
        self.step()
        w = self.roster()["w"]
        self.assertEqual((w["model"], w["conversation_id"]), ("fake:b", "C1"))
        self.assertNotIn("switch", w)
        self.step()
        self.assertEqual(self.runs[1:], [("fake", "resume", "b")])
        prompt = (self.sw().logs / "w.2.in").read_text()
        self.assertTrue(prompt.startswith("The coordinator switched you to the model fake:b."))
        self.assertIn("Your conversation was compacted. Read your brief again (#1)", prompt)

    def test_a_failed_compaction_does_not_hold_the_switch(self):
        self.ran()
        self.j("swarm", "model", "--name", "w", "--model", "fake:b")
        self.output = "ERROR nope"
        self.step()
        self.step()
        self.assertEqual((len(self.runs), self.roster()["w"]["model"]), (1, "fake:b"))

    def test_nothing_to_gain_switches_at_once(self):
        for row in ({"context": 50_000}, {"turn_ended": time.time() - 7200}, {"compacted": True}):
            self.ran(**row)
            self.assertEqual(self.j("swarm", "model", "--name", "w", "--model", "fake:b")["status"], "switched", row)
        self.ran()  # the same model again: its cache is there
        self.assertEqual(self.j("swarm", "model", "--name", "w", "--model", "fake:a")["status"], "switched")
        self.assertEqual(self.runs, [])

    def test_a_running_turn_ends_after_its_step(self):
        self.ran(context=50_000, pid=os.getpid())
        self.assertEqual(self.j("swarm", "model", "--name", "w", "--model", "fake:b")["status"], "switching")
        self.assertIs(hooks.worker_step(self.sw(), "w", "fake", {})["continue"], False)
        self.assertIsNone(hooks.worker_stop(self.sw(), "w", "fake", {}))
        self.sup.turn_ended("w", {"kind": "start", "log": self.sw().logs / "w.1.log"}, 0)
        self.assertEqual(self.roster()["w"]["pid"], 0)
        self.step()
        w = self.roster()["w"]
        self.assertEqual((w["model"], w["last_error"], w["failures"]), ("fake:b", "", 0))

    def test_another_harness_starts_afresh_on_the_summary(self):
        self.ran(context=50_000, turn_ended=time.time() - 7200)  # whatever its size
        self.j("swarm", "model", "--name", "w", "--model", "claude:opus")
        for _ in range(3):
            self.step()
        self.assertEqual(self.runs, [("fake", "compact", "a"), ("claude", "start", "opus")])
        w = self.roster()["w"]
        self.assertEqual((w["harness"], w["model"]), ("claude", "claude:opus"))
        self.assertNotEqual(w["conversation_id"], "C1")
        copy = self.sw().logs / "w.1.transcript.jsonl"
        self.assertEqual(copy.read_text(), "{}\n")
        prompt = (self.sw().logs / "w.2.in").read_text()
        self.assertTrue(prompt.startswith(
            "[swarm] You take this part over from a worker on fake:a. Its work is in your workspace, commits and "
            f"uncommitted changes. Its transcript, to look things up in: {copy}\n\nYou have just started."), prompt)
        self.assertLess(prompt.index("build the thing"), prompt.index("its last compaction:\nhalf done"))

    def test_another_harness_without_a_readable_summary(self):
        self.ran()
        with mock.patch.object(adapters.FakeAdapter, "readable_summary", False), \
                mock.patch.object(adapters.FakeAdapter, "summary", lambda *_: ""):
            self.assertEqual(self.j("swarm", "model", "--name", "w", "--model", "claude:opus")["status"], "switched")
        self.step()
        self.assertEqual(self.runs, [("claude", "start", "opus")])
        prompt = (self.sw().logs / "w.2.in").read_text()
        self.assertIn("w.1.transcript.jsonl", prompt)
        self.assertNotIn("last compaction", prompt)

    def test_an_empty_plan_cannot_compact(self):
        self.ran(quota_pause={"model": "fake:a", "until": time.time() + 9000})
        self.assertEqual(self.j("swarm", "model", "--name", "w", "--model", "claude:opus")["status"], "switched")
        w = self.roster()["w"]
        self.assertNotIn("quota_pause", w)
        self.assertTrue(w["handoff"]["summary"])  # of an earlier compaction

    def test_before_its_first_turn_there_is_nothing_to_hand_over(self):
        self.j("swarm", "model", "--name", "w", "--model", "claude:opus")
        self.assertNotIn("handoff", self.roster()["w"])
        self.step()
        self.assertTrue((self.sw().logs / "w.1.in").read_text().startswith("You have just started."))

    def test_a_fork_does_not_claim_the_memory_it_left(self):
        self.ran(fork_name="x", first_message="You are @w. Everything before this turn is @x's memory.\n\nYour part.",
                 compacted=True)
        self.j("swarm", "model", "--name", "w", "--model", "claude:opus")
        self.step()
        prompt = (self.sw().logs / "w.2.in").read_text()
        self.assertNotIn("memory", prompt)
        self.assertIn("\n\nYour part.", prompt)


if __name__ == "__main__":
    unittest.main()
