"""End to end: real CLI + supervisor, fake harness for the workers."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "skills/swarm/scripts/swarm"
FAKE = ROOT / "tests/fake_harness.py"
sys.path.insert(0, str(BIN.parent))

from apiary.store import Swarm  # noqa: E402

START = "You have just started"


class E2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="apiary-test-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        (self.repo / "a.txt").write_text("hello\n")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
                       cwd=self.repo, check=True)
        self.rules = self.tmp / "rules.json"
        self.flog = self.tmp / "fake.log"
        self.flog.touch()
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("CLAUDE", "CODEX", "SWARM_", "APIARY_"))}
        env.update({"APIARY_HOME": str(self.tmp / "state"), "APIARY_FAKE_HARNESS": str(FAKE),
                    "APIARY_DEFAULT_HARNESS": "fake", "APIARY_FAKE_RULES": str(self.rules),
                    "APIARY_FAKE_LOG": str(self.flog), "APIARY_NO_WEB": "1", "APIARY_IDLE_EXIT": "3",
                    "APIARY_AGY_BIN": str(self.tmp / "no-agy"),  # the real agy CLI is not part of these tests
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                    "GIT_COMMITTER_EMAIL": "t@t"})
        self.env = env

    def tearDown(self):
        sd = self.swarm_dir()
        if sd:
            for n, m in json.loads((sd / "members.json").read_text())["members"].items():
                if n != "coordinator" and not m.get("killed"):
                    self.sw("swarm", "kill", "--name", n, ok=False)
            lock = sd / ".supervisor.lock"
            try:
                pid = int(lock.read_text().strip() or 0)
                os.kill(pid, 15)
            except (OSError, ValueError):
                pass
        time.sleep(0.2)
        if not os.environ.get("APIARY_KEEP"):
            shutil.rmtree(self.tmp, ignore_errors=True)
        else:
            print("kept", self.tmp)

    def swarm_dir(self):
        hits = list((self.tmp / "state").glob("brain/*/.system_generated/swarm"))
        return hits[0] if hits else None

    def roster(self):
        return json.loads((self.swarm_dir() / "members.json").read_text())

    def sw(self, *args, stdin=None, ok=True):
        p = subprocess.run([sys.executable, str(BIN), *args], env=self.env, cwd=self.repo,
                           input=stdin, capture_output=True, text=True, timeout=60)
        if ok and p.returncode != 0:
            self.fail(f"swarm {' '.join(args)} failed: {p.stdout}\n{p.stderr}")
        return p.stdout + p.stderr

    def js(self, *args, stdin=None):
        return json.loads(self.sw(*args, stdin=stdin))

    def set_rules(self, rules):
        self.rules.write_text(json.dumps(rules))

    def turns(self, member=None):
        out = [json.loads(ln) for ln in self.flog.read_text().splitlines() if ln.strip()]
        return [t for t in out if member is None or t["member"] == member]

    def turn(self, member, i):
        """The member's i-th turn; the fake harness logs a turn only when it ends, which can be
        just after the post or park a test waited for."""
        self.wait_for(lambda: len(self.turns(member)) > (i if i >= 0 else -i - 1))
        return self.turns(member)[i]

    def wait_for(self, pred, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return True
            time.sleep(0.2)
        return False

    def wait_until_posted(self, needle, timeout=40):
        """The coordinator's loop: swarm_wait from what it has read, then read."""
        end = time.time() + timeout
        seen = 0
        outs = []
        while time.time() < end:
            out = self.sw("swarm_wait", "--since", str(seen), "--timeout", "20")
            outs.append(out)
            page = self.js("read_board", "--since", str(seen), "--limit", "50")
            for m in page["messages"]:
                seen = max(seen, m["seq"])
                if needle in m["text"]:
                    return outs, m
        self.fail(f"{needle!r} never posted; waits: {outs}")

    def test_full_loop(self):
        self.set_rules([
            {"member": "parser", "when": "You own a.txt", "post": "@coordinator [done] parsed it"},
            {"member": "parser", "when": "also lex", "post": "@verifier check the lexer please"},
            {"member": "verifier", "when": "check the lexer", "post": "@coordinator [done] verified the lexer"},
            {"member": "verifier", "when": START, "wait": True},
        ])
        out = self.js("swarm", "add", "--name", "parser", "--brief", "-",
                      stdin="You own a.txt. Post [done] to @coordinator.\n")
        self.assertEqual(out["status"], "added")
        self.assertEqual(out["name"], "parser")
        self.assertIn("open_board", out)
        self.assertIn("The brief is on the board as #1", out["note"])
        self.assertIn("end with open_board", out["note"])
        self.js("swarm", "add", "--name", "verifier", "--brief", "Wait for @verifier asks.")
        self.assertEqual(self.js("swarm", "title", "--title", "test swarm"),
                         {"status": "titled", "title": "test swarm"})
        st = self.js("swarm", "status")
        self.assertEqual(st["title"], "test swarm")
        self.assertEqual([m["name"] for m in st["members"]], ["coordinator", "parser", "verifier"])
        # the coordinator (harness "other") blocks in swarm_wait until a post concerns it
        outs, _ = self.wait_until_posted("parsed it")
        # agy parks at max(since, last read): the coordinator's cursor advances over its own briefs,
        # so it parks after #1, or after #2 when the verifier's brief lands before parser's report
        self.assertRegex(outs[0], r"Waiting for a message that calls on you by name, or on @all posted after #[12]\.")
        self.assertTrue(any("[swarm] new board message #" in o or "[board] new messages arrived" in o
                            for o in outs), outs)
        first = self.turn("parser", 0)
        self.assertEqual(first["kind"], "start")
        self.assertIn("You have just started. Your assignment (recorded on the board as #1 for @parser):",
                      first["prompt"])
        self.assertIn("You own a.txt", first["prompt"])
        # hand more work by name; parser asks the verifier, who reports back
        self.js("post_message", "--text", "@parser also lex the input")
        self.wait_until_posted("verified the lexer")
        pt = self.turns("parser")
        self.assertEqual(pt[-1]["kind"], "resume")
        self.assertEqual(pt[-1]["conv"], pt[0]["conv"])  # same conversation resumed
        board = self.js("read_board", "--since", "0", "--limit", "50")
        texts = [m["text"] for m in board["messages"]]
        self.assertIn("@verifier check the lexer please", texts)
        self.assertEqual(board["messages"][0]["kind"], "brief")
        rb = self.sw("read_board", "--status", "true")
        self.assertIn("| member | state | parked on | read | last post |", rb)
        self.assertIn("| parser |", rb)

    def test_coordinator_woken_by_ring(self):
        self.set_rules([{"member": "w", "when": "go now", "post": "@coordinator [done] went"},
                        {"member": "w", "when": START, "wait": True}])
        self.sw("swarm", "add", "--name", "w", "--brief", "wait for go")
        self.assertTrue(self.wait_for(lambda: self.roster()["members"]["w"].get("wake_mode") == "mentions"))
        self.js("post_message", "--text", "@w go now")
        out = self.sw("swarm_wait", "--since", "2", "--timeout", "30")
        self.assertIn("[swarm] new board message #3", out)
        self.assertIn("[board] the latest message is #3 (you have read up to #2).", out)
        self.assertEqual(self.roster()["members"]["coordinator"]["wake_mode"], "working")

    def test_mentions_only_sleeps_through_chatter(self):
        self.set_rules([{"member": "*", "when": START, "wait": True}])
        self.sw("swarm", "add", "--name", "a", "--brief", "wait")
        self.sw("swarm", "add", "--name", "b", "--brief", "wait")
        self.assertTrue(self.wait_for(lambda: len(self.turns()) >= 2))
        self.assertTrue(self.wait_for(lambda: all(
            m.get("wake_mode") == "mentions" for n, m in self.roster()["members"].items() if n != "coordinator")))
        self.sw("post_message", "--text", "status: nothing for anyone")
        self.sw("post_message", "--text", "@b your turn")
        self.assertTrue(self.wait_for(lambda: len(self.turns("b")) >= 2))
        time.sleep(1.5)
        self.assertEqual(len(self.turns("a")), 1)
        b = self.turn("b", -1)
        self.assertIn("your turn", b["prompt"] + b["seen"])

    def test_brief_wakes_nobody(self):
        self.set_rules([{"member": "*", "when": START, "wait": True}])
        self.sw("swarm", "add", "--name", "reviewer", "--brief", "review what you are sent")
        self.assertTrue(self.wait_for(lambda: self.roster()["members"]["reviewer"].get("wake_mode") == "mentions"))
        # a brief naming the parked reviewer does not ring it (agy: kind "brief" wakes nobody)
        self.sw("swarm", "add", "--name", "author", "--brief", "write it, then hand off to @reviewer")
        self.assertTrue(self.wait_for(lambda: len(self.turns("author")) >= 1))
        time.sleep(2)
        self.assertEqual(len(self.turns("reviewer")), 1)
        r = self.roster()["members"]["reviewer"]
        self.assertEqual(r["last_read_seq"], 2)  # advanced over the brief

    def test_group_add_and_kill(self):
        self.set_rules([{"member": "*", "when": START, "wait": True}])
        out = self.js("swarm", "add", "--name", "lint", "--task", "dir a", "--task", "dir b",
                      "--brief", "lint your slice")
        self.assertEqual(out["names"], ["lint-1", "lint-2"])
        self.assertTrue(self.wait_for(lambda: len(self.turns()) >= 2))
        self.assertIn("Assigned slice: dir b\n\nlint your slice", self.turns("lint-2")[0]["prompt"])
        board = self.js("read_board", "--seqs", "1")
        self.assertEqual(board["messages"][0]["text"],
                         "@lint lint your slice\n\nAssigned slices:\n- @lint-1: dir a\n- @lint-2: dir b")
        self.assertTrue(self.wait_for(lambda: all(
            m.get("wake_mode") == "mentions" for n, m in self.roster()["members"].items() if n != "coordinator")))
        self.sw("post_message", "--text", "@lint go")
        self.assertTrue(self.wait_for(lambda: len(self.turns("lint-1")) >= 2 and len(self.turns("lint-2")) >= 2))
        self.assertEqual(self.js("swarm", "kill", "--name", "lint"), {"status": "killed", "names": ["lint-1", "lint-2"]})
        out = self.sw("swarm", "add", "--name", "lint-1", "--brief", "x", ok=False)
        self.assertIn('the swarm already has a member named "lint-1"', out)
        out = self.sw("swarm", "kill", "--name", "lint", ok=False)
        self.assertIn('member was killed: "lint-1"', out)

    def test_copies_are_told_their_shard(self):
        self.set_rules([{"member": "*", "when": START, "wait": True}])
        self.js("swarm", "add", "--name", "w", "--n", "2", "--brief", "split the list")
        self.assertTrue(self.wait_for(lambda: len(self.turns("w-2")) >= 1))
        self.assertIn("You are @w-2 (copy 2 of 2 in the @w group;", self.turns("w-2")[0]["prompt"])
        self.assertIn("index mod 2 == 1 unless directed otherwise", self.turns("w-2")[0]["prompt"])

    def test_fork_notice_live_and_killed_source(self):
        # agy 1.6.0 forkNotice: a live source "is still working with its own copy";
        # a killed source "has been killed and is no longer running"
        self.set_rules([{"member": "*", "when": START, "wait": True}])
        self.js("swarm", "add", "--name", "orig", "--brief", "investigate")
        self.assertTrue(self.wait_for(lambda: len(self.turns("orig")) >= 1))
        self.assertTrue(self.wait_for(lambda: self.roster()["members"]["orig"].get("turns", 0) >= 1
                                      and not self.roster()["members"]["orig"].get("pid")))
        self.js("swarm", "add", "--name", "twin", "--fork", "orig", "--brief", "take branch b")
        self.assertTrue(self.wait_for(lambda: len(self.turns("twin")) >= 1))
        first = self.turn("twin", 0)
        self.assertEqual(first["kind"], "fork")
        self.assertIn("@orig is still working with its own copy", first["prompt"])
        self.js("swarm", "kill", "--name", "orig")
        self.js("swarm", "add", "--name", "heir", "--fork", "orig", "--brief", "finish what orig started")
        self.assertTrue(self.wait_for(lambda: len(self.turns("heir")) >= 1))
        prompt = self.turn("heir", 0)["prompt"]
        self.assertIn("@orig has been killed and is no longer running", prompt)
        self.assertNotIn("still working with its own copy", prompt)

    def test_share_workspace_carries_changes(self):
        self.set_rules([{"member": "*", "when": START, "wait": True}])
        (self.repo / "a.txt").write_text("changed\n")
        (self.repo / "new.txt").write_text("untracked\n")
        out = self.js("swarm", "add", "--name", "author", "--workspace", "share", "--brief", "edit")
        self.assertIn("Each worker works in its own workspace, which kill deletes", out["note"])
        self.assertTrue(self.wait_for(lambda: len(self.turns("author")) >= 1))
        wd = Path(self.turn("author", 0)["cwd"])
        self.assertNotEqual(wd, self.repo)
        self.assertEqual((wd / "a.txt").read_text(), "changed\n")
        self.assertEqual((wd / "new.txt").read_text(), "untracked\n")
        m = self.roster()["members"]["author"]
        self.assertEqual(m["workspace_mode"], "share")
        self.assertEqual(m["workspace"], str(wd))
        out = self.js("swarm", "kill", "--name", "author")
        self.assertIn("kept", out["note"])
        self.assertFalse(wd.exists())

    def test_branch_kill_keeps_the_branch(self):
        self.set_rules([
            {"member": "*", "when": START, "sh": "echo branch-work > b.txt && git add b.txt && "
                                                 "git commit -qm 'branch work'"},
            {"member": "*", "when": START, "wait": True},
        ])
        self.js("swarm", "add", "--name", "brancher", "--workspace", "branch", "--brief", "commit")
        self.assertTrue(self.wait_for(lambda: self.roster()["members"]["brancher"].get("wake_mode") == "mentions"))
        sid = self.swarm_dir().parent.parent.name
        branch = f"swarm/{sid}/brancher"
        out = self.js("swarm", "kill", "--name", "brancher")
        self.assertIn(f"branch {branch} kept", out["note"])
        log = subprocess.run(["git", "log", "--format=%s", branch], cwd=self.repo, capture_output=True,
                             text=True)
        self.assertEqual(log.returncode, 0, log.stderr)
        self.assertIn("branch work", log.stdout)

    def test_quota_pause_and_model_switch(self):
        rejected = {"status": "rejected", "resetsAt": int(time.time()) + 3600, "rateLimitType": "five_hour",
                    "overageStatus": "rejected", "isUsingOverage": False,
                    "unifiedWindows": {"five_hour": {"utilization": 1.0, "resetsAt": int(time.time()) + 3600,
                                                     "status": "rejected"}}}
        self.set_rules([
            {"member": "q", "when": "", "model": "a", "rate_limit": rejected, "error": "API Error: 429"},
            {"member": "q", "when": "", "model": "b", "post": "@coordinator [done] on model b"},
        ])
        self.sw("swarm", "add", "--name", "q", "--model", "fake:a", "--brief", "go")
        self.assertTrue(self.wait_for(lambda: self.roster()["members"]["q"].get("quota_pause")))
        q = self.roster()["members"]["q"]
        self.assertEqual((q["quota_pause"]["model"], q["quota_pause"]["until"]), ("fake:a", rejected["resetsAt"]))
        self.assertEqual((q["wake_mode"], q["wait_since"]), ("mentions", 1))
        # agy only logs the pause: nothing on the board
        self.assertEqual([m["seq"] for m in self.js("read_board", "--since", "0")["messages"]], [1])
        # the quota numbers it reported: `models` shows them, add/model onto it is refused
        out = self.sw("swarm", "add", "--name", "q2", "--model", "fake:a", "--brief", "x", ok=False)
        self.assertIn("model fake:a is out of quota until ", out)
        self.assertIn('; pick another from swarm{action:"models"}', out)
        # an unrelated post does not rerun it (agy: only a post that concerns it)
        self.sw("post_message", "--text", "status: nothing for q")
        time.sleep(2)
        self.assertEqual(len(self.turns("q")), 1)
        # nor does one naming it: it would fail again; the ring waits
        self.sw("post_message", "--text", "@q try again")
        time.sleep(2)
        self.assertEqual(len(self.turns("q")), 1)
        self.assertEqual(self.roster()["members"]["q"]["rings"], [3])
        # the plan's quota comes back (here: forget the recorded numbers), then switch
        (self.tmp / "state" / "quota.json").write_text("{}")
        out = self.js("swarm", "model", "--name", "q", "--model", "fake:b")
        self.assertEqual(out, {"status": "switched", "name": "q", "model": "fake:b"})
        self.wait_until_posted("on model b")
        last = self.turn("q", -1)
        self.assertEqual(last["model"], "b")
        self.assertTrue(last["prompt"].startswith("The coordinator switched you to the model fake:b. If your "
                                                  "assignment is unfinished, carry on with it where you left off; "
                                                  "otherwise call swarm_wait."), last["prompt"])
        self.assertNotIn("quota_pause", self.roster()["members"]["q"])

    def test_quota_reset_resumes_the_worker_and_holds_the_coordinators_wake(self):
        self.env["APIARY_QUOTA_GRACE"] = "0"
        reset = int(time.time()) + 8
        rejected = {"status": "rejected", "resetsAt": reset, "rateLimitType": "five_hour",
                    "unifiedWindows": {"five_hour": {"utilization": 1.0, "resetsAt": reset, "status": "rejected"}}}
        self.set_rules([
            {"member": "q", "when": START, "rate_limit": rejected, "error": "You've hit your 5-hour limit"},
            {"member": "q", "when": "The pause is over", "post": "@coordinator [done] after the reset"},
        ])
        self.sw("swarm", "add", "--name", "q", "--model", "fake:a", "--brief", "go")
        self.assertTrue(self.wait_for(lambda: self.roster()["members"]["q"].get("quota_pause")))
        # a coordinator on the same plan: its wait outlives its own timeout until the reset
        with Swarm(self.swarm_dir()).edit() as d:
            d["members"]["coordinator"].update({"harness": "fake", "model": "fake:a"})
        out = self.sw("swarm_wait", "--since", "1", "--timeout", "1")
        self.assertGreaterEqual(time.time(), reset)
        self.assertIn("[timeout]", out)
        self.wait_until_posted("after the reset")
        self.assertEqual(len(self.turns("q")), 2)

    def test_a_running_turn_stops_at_the_reserve(self):
        self.env.update({"APIARY_QUOTA_GRACE": "0", "APIARY_QUOTA_WATCH": "0.2"})
        reset = int(time.time()) + 9
        near = {"status": "allowed_warning", "unifiedWindows": {"five_hour": {"utilization": 0.96, "resetsAt": reset}}}
        self.set_rules([
            {"member": "w", "when": START, "rate_limit": near, "sh": "sleep 2.5", "post": "status: step one"},
            {"member": "w", "when": "The pause is over", "post": "@coordinator [done] step two"},
        ])
        self.sw("swarm", "add", "--name", "w", "--model", "fake:a", "--brief", "go")
        self.js("swarm", "reserve", "--harness", "fake")
        self.assertTrue(self.wait_for(lambda: self.roster()["members"]["w"].get("quota_pause")))
        self.assertEqual(self.turn("w", 0)["ended"], "hook: paused until the quota resets; you are told when "
                                                     "to go on")
        self.assertEqual(self.roster()["members"]["w"]["last_error"], "")
        self.wait_until_posted("step two")
        self.assertGreaterEqual(time.time(), reset)
        self.assertEqual(len(self.turns("w")), 2)

    def test_pointer_wakes_and_head_hook(self):
        self.set_rules([{"member": "w", "when": START, "wait": True},
                        {"member": "w", "when": "do it", "post": "@coordinator [done] did it"}])
        self.sw("swarm", "add", "--name", "w", "--brief", "wait for work")
        self.assertTrue(self.wait_for(lambda: self.roster()["members"]["w"].get("wake_mode") == "mentions"))
        first = self.turn("w", 0)
        self.assertEqual(first["prompt"], "You have just started. Your assignment (recorded on the board as #1 "
                                          "for @w):\n\nwait for work")
        # the wait check ended the first turn right after swarm_wait
        self.assertEqual(first["ended"], "hook: swarm_wait ended the turn")
        self.sw("post_message", "--text", "status: unrelated")
        self.sw("post_message", "--text", "@w do it")
        self.wait_until_posted("did it")
        t = self.turn("w", 1)
        # the wake is agy's pointer plus the head hook line; the posts are not inlined
        self.assertEqual(t["prompt"], "[swarm] new board message #3\n\n[board] the latest message is #3 (you "
                                      "have read up to #1). Read anything you have missed, and wait for messages "
                                      "when you have nothing left to do.")
        self.assertIn("do it", t["seen"])
        w = self.roster()["members"]["w"]
        # it ended its turn without swarm_wait: parked on mentions from what it read (ParkOnStop)
        # (its own post #4 advanced its cursors: agy's Advance)
        self.assertEqual((w["wake_mode"], w["wait_since"], w["last_read_seq"]), ("mentions", 4, 4))

    def test_wait_check_ends_the_turn(self):
        self.set_rules([{"member": "w", "when": START, "wait": True, "then_post": "@coordinator too late"}])
        self.sw("swarm", "add", "--name", "w", "--brief", "go")
        self.assertTrue(self.wait_for(lambda: len(self.turns("w")) >= 1))
        time.sleep(1)
        texts = [m["text"] for m in self.js("read_board", "--since", "0")["messages"]]
        self.assertNotIn("@coordinator too late", texts)
        self.assertEqual(self.roster()["members"]["w"]["wake_mode"], "mentions")

    def test_park_guard_rings_in_the_same_turn(self):
        # w posts, then a post naming it lands before its turn ends: the stop hook
        # parks it and rings it at once (ParkOnStop), inside the same turn.
        self.set_rules([
            {"member": "w", "when": START, "sh": f"SWARM_MEMBER= {sys.executable} {BIN} post_message --text '@w ping'"},
            {"member": "w", "when": "ping", "post": "@coordinator [done] pong"},
        ])
        self.sw("swarm", "add", "--name", "w", "--brief", "go")
        self.wait_until_posted("pong")
        turns = self.turns("w")
        self.assertEqual(len(turns), 1)
        self.assertIn("[swarm] new board message #2", turns[0]["hooks"][0])
        w = self.roster()["members"]["w"]
        self.assertEqual(w["last_park_blocked_seq"], 2)
        self.assertEqual(w["wake_mode"], "mentions")

    def test_self_model_switch_resumes_on_the_new_model(self):
        self.set_rules([
            {"member": "w", "when": START, "model": "a", "self_model": "fake:b", "post": "@coordinator never"},
            {"member": "w", "when": "You switched to the model fake:b", "model": "b",
             "post": "@coordinator [done] on b"},
        ])
        self.sw("swarm", "add", "--name", "w", "--model", "fake:a", "--brief", "go")
        self.wait_until_posted("on b")
        t = self.turns("w")
        self.assertEqual(t[0]["ended"], "hook: you go on, on another model, in a moment")
        self.assertTrue(t[1]["prompt"].startswith("You switched to the model fake:b. If your assignment is "
                                                  "unfinished, carry on with it where you left off; otherwise "
                                                  "call swarm_wait."))
        self.assertEqual(t[1]["conv"], t[0]["conv"])
        w = self.roster()["members"]["w"]
        self.assertEqual((w["model"], w["applied_model"], w["desired_model"]), ("fake:b", "fake:b", "fake:b"))

    def test_without_hooks_the_supervisor_rings(self):
        self.env["APIARY_NO_HOOKS"] = "1"
        self.set_rules([
            {"member": "w", "when": START, "sh": f"SWARM_MEMBER= {sys.executable} {BIN} post_message --text '@w ping'"},
            {"member": "w", "when": "ping", "post": "@coordinator [done] pong"},
        ])
        self.sw("swarm", "add", "--name", "w", "--brief", "go")
        self.wait_until_posted("pong")
        t = self.turns("w")
        self.assertEqual(len(t), 2)
        self.assertTrue(t[1]["prompt"].startswith("[swarm] new board message #2"), t[1]["prompt"])

    def test_placeholder_refused(self):
        self.set_rules([])
        self.sw("swarm", "add", "--name", "a", "--brief", "x")
        out = self.sw("post_message", "--text", "@name do it", ok=False)
        self.assertIn("invalid argument: placeholder mention: `@name` addresses nobody", out)

    def test_worker_adds_helper_and_owns_it(self):
        self.set_rules([
            {"member": "lead", "when": START, "add": ["helper", "help @lead with it"]},
            {"member": "helper", "when": START, "post": "@lead [done] helped"},
            {"member": "lead", "when": "helped", "post": "@coordinator [done] lead+helper"},
        ])
        self.sw("swarm", "add", "--name", "lead", "--brief", "lead it")
        self.wait_until_posted("lead+helper")
        self.assertEqual(self.roster()["members"]["helper"]["added_by"], "lead")
        self.assertNotIn("added_by", self.roster()["members"]["lead"])


if __name__ == "__main__":
    unittest.main()
