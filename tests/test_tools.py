"""The four tools as CLI commands, in-process (no supervisor): agy's JSON
results, texts, refusals and cursor effects."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/swarm/scripts"))

from apiary import adapters, cli, grants, manage, models, tools  # noqa: E402


class _Claude(adapters.ClaudeAdapter):
    def available(self):
        return True


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        (self.repo / "a.txt").write_text("a\n")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i"], cwd=self.repo,
                       check=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "SWARM_", "APIARY_",
                                                                         "ANTHROPIC_MODEL"))}
        env.update({"APIARY_HOME": str(root / "state"), "APIARY_DEFAULT_HARNESS": "fake", "APIARY_NO_WEB": "1",
                    "CLAUDE_CONFIG_DIR": str(root / "claude")})
        self.patches = [
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.dict(adapters.ADAPTERS, {"fake": adapters.FakeAdapter("fake"), "claude": _Claude()},
                            clear=True),
            mock.patch.object(manage, "ensure_supervisor", return_value=""),
            mock.patch.object(tools, "ensure_supervisor", return_value=""),
        ]
        for p in self.patches:
            p.start()
        self.cwd = os.getcwd()
        os.chdir(self.repo)

    def tearDown(self):
        os.chdir(self.cwd)
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv, member="coordinator"):
        out, err = io.StringIO(), io.StringIO()
        env = {"SWARM_MEMBER": member} if member != "coordinator" else {}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(list(argv))
        return rc, out.getvalue().strip(), err.getvalue().strip()

    def j(self, *argv, member="coordinator"):
        rc, out, err = self.run_cli(*argv, member=member)
        self.assertEqual(rc, 0, err)
        return json.loads(out)

    def text(self, *argv, member="coordinator"):
        rc, out, err = self.run_cli(*argv, member=member)
        self.assertEqual(rc, 0, err)
        return out

    def err(self, *argv, member="coordinator"):
        rc, out, err = self.run_cli(*argv, member=member)
        self.assertEqual(rc, 1, out)
        return err

    def sw(self):
        return cli.resolve(cli.Flags({}))

    def roster(self):
        return self.sw().load()["members"]

    def add(self, name, brief="go", member="coordinator", **flags):
        argv = ["swarm", "add", "--name", name, "--brief", brief]
        for k, v in flags.items():
            argv += [f"--{k}", v]
        return self.j(*argv, member=member)


class PostMessage(Base):
    def setUp(self):
        super().setUp()
        self.add("w")

    def test_result_and_warnings(self):
        self.j("swarm", "channel", "--op", "create", "--channel", "ui")
        out = self.j("post_message", "--text", "@w @ghost @#nope hi")
        self.assertEqual(out, {"status": "posted", "seq": 3, "warnings": [
            "`@#nope` addressed nobody (unknown channel)", "`@ghost` addressed nobody (unknown member)"]})
        out = self.j("post_message", "--text", "in ui", "--channel", "#ui")
        self.assertEqual(out, {"status": "posted", "seq": 4, "channel": "ui"})
        self.assertEqual(self.j("post_message", "--text", "   ")["seq"], 5)  # whitespace is a post

    def test_screenshot_warnings(self):
        sw = self.sw()
        shots = sw.dir.parent.parent / "screenshots" / "w"
        shots.mkdir(parents=True)
        (shots / "ok.png").write_bytes(b"png")
        outside = Path(self.tmp.name) / "out.png"
        outside.write_bytes(b"png")
        text = (f"done\nScreenshot: {shots / 'ok.png'} | fine\nScreenshot: {outside} | elsewhere\n"
                f"- Screenshot: `{shots / 'gone.png'}`")
        out = self.j("post_message", "--text", text, member="w")
        self.assertEqual(out["warnings"], [
            f"`Screenshot: {outside}` will not show on the board (it is outside the swarm's brain folder); "
            f"copy it under {shots}/ and flag the copy's path in a new post",
            f"`Screenshot: {shots / 'gone.png'}` will not show on the board (no such file); "
            f"copy it under {shots}/ and flag the copy's path in a new post"])
        # The coordinator's posts are not frames (its briefs quote the format).
        self.assertNotIn("warnings", self.j("post_message", "--text", f"Screenshot: {outside}"))

    def test_refusals(self):
        self.assertEqual(self.err("post_message", "--text", ""), "text is required")
        self.assertEqual(self.err("post_message", "--text", "x" * 65537),
                         "message too large; post a summary and write details to a file (65537 bytes, limit 65536)")
        self.assertEqual(self.err("post_message", "--text", "x", "--channel", "nope"),
                         "failed to post to the board: no such channel: #nope (active channels: #main)")
        self.assertEqual(self.err("post_message", "--text", "x", "--channel", "UI"),
                         "failed to post to the board: no such channel: #UI (active channels: #main)")
        self.assertIn("placeholder mention", self.err("post_message", "--text", "@<name> go"))

    def test_main_channel_mention_only_with_channels(self):
        self.j("post_message", "--text", "@#main ok while the board has no channels")
        self.j("swarm", "channel", "--op", "create", "--channel", "ui")
        self.assertEqual(self.err("post_message", "--text", "`@#main` hi"),
                         "invalid argument: `@#main` is everyone; write `@all`")

    def test_home_channel_skips_archived(self):
        for c in ("a", "b"):
            self.j("swarm", "channel", "--op", "create", "--channel", c)
        self.j("swarm", "channel", "--op", "subscribe", "--channel", "a", "--name", "w")
        self.j("swarm", "channel", "--op", "subscribe", "--channel", "b", "--name", "w")
        self.assertEqual(self.j("post_message", "--text", "x", member="w")["channel"], "a")
        self.j("swarm", "channel", "--op", "archive", "--channel", "a")
        self.assertEqual(self.j("post_message", "--text", "x", member="w")["channel"], "b")

    def test_request_id(self):
        a = self.j("post_message", "--text", "x", "--request_id", "r")
        b = self.j("post_message", "--text", "x", "--request_id", "r")
        self.assertEqual(a["seq"], b["seq"])

    def test_own_posts_are_never_unread(self):
        self.j("post_message", "--text", "one")
        self.j("post_message", "--text", "two")
        self.assertEqual(self.roster()["coordinator"]["last_read_seq"], 3)


class ReadBoard(Base):
    def setUp(self):
        super().setUp()
        self.add("w")  # #1 brief

    def test_shape_and_defaults(self):
        for i in range(25):
            self.j("post_message", "--text", f"m{i}", member="w")
        page = self.j("read_board", "--limit", "0")
        self.assertEqual(len(page["messages"]), 20)
        self.assertEqual(page["head"], 26)
        self.assertEqual(page["messages"][-1]["seq"], 26)
        self.assertEqual(set(page["messages"][0]), {"seq", "agent", "text", "time", "request_id"})
        page = self.j("read_board", "--seqs", "1,3,99")
        self.assertEqual([m["seq"] for m in page["messages"]], [1, 3])
        self.assertEqual(page["messages"][0]["kind"], "brief")

    def test_control_payload_dropped(self):
        self.j("swarm", "channel", "--op", "create", "--channel", "ui", "--topic", "the ui")
        m = self.j("read_board")["messages"][-1]
        self.assertEqual(m["text"], "[channel] coordinator created #ui: the ui")
        self.assertNotIn("control", m)

    def test_unknown_channel(self):
        self.j("swarm", "channel", "--op", "create", "--channel", "ui")
        self.j("swarm", "channel", "--op", "create", "--channel", "old")
        self.j("swarm", "channel", "--op", "archive", "--channel", "old")
        self.assertEqual(self.err("read_board", "--channel", "nope"),
                         "no such channel: #nope (channels: #main, #old (archived), #ui)")

    def test_cursor_moves_for_own_view_only(self):
        self.j("swarm", "channel", "--op", "create", "--channel", "ui")
        self.j("post_message", "--text", "news", member="w")
        start = self.roster()["coordinator"]["last_read_seq"]
        self.j("read_board", "--channel", "main")
        self.assertEqual(self.roster()["coordinator"]["last_read_seq"], start)
        self.j("read_board")
        self.assertEqual(self.roster()["coordinator"]["last_read_seq"], 3)

    def test_missed_note(self):
        for i in range(3):
            self.j("post_message", "--text", f"@coordinator ask {i}" if i == 0 else f"m{i}", member="w")
        page = self.j("read_board", "--limit", "1")
        self.assertEqual(page["note"], "Unread #2 calls on you and is not on this page; more after it may too. "
                         "Read on from it with since=1 until you reach the head before you swarm_wait.")
        self.assertEqual(self.roster()["coordinator"]["last_read_seq"], 1)
        self.j("read_board", "--since", "1")
        self.assertEqual(self.roster()["coordinator"]["last_read_seq"], 4)

    def test_fit_keeps_the_newest_and_never_cuts_a_post(self):
        for i in range(6):
            self.j("post_message", "--text", f"{i}" * 300, member="w")
        with mock.patch.object(tools, "READ_BOARD_BUDGET", 1300 + 416):
            page = self.j("read_board")
            self.assertEqual(page["messages"][-1]["seq"], 7)
            k = len(page["messages"])
            self.assertLess(k, 7)
            self.assertEqual(page["note"], f"Only the newest {k} of 7 messages fit in the output; read older "
                             "ones with since.")
            page = self.j("read_board", "--since", "1")
            last = page["messages"][-1]["seq"]
            self.assertEqual(page["messages"][0]["seq"], 2)
            self.assertEqual(page["note"], f"Only the oldest {len(page['messages'])} of 6 messages fit in the "
                             f"output; read on with since={last}.")
            page = self.j("read_board", "--seqs", "2,3,4,5,6,7")
            self.assertTrue(page["note"].endswith("messages asked for fit in the output; ask for the rest by seqs."))
            page = self.j("read_board", "--channel", "*")
            self.assertTrue(page["note"].endswith(' Pass channel "*" again.'))
        with mock.patch.object(tools, "READ_BOARD_BUDGET", 500):
            page = self.j("read_board", "--seqs", "2")
            self.assertEqual(len(page["messages"][0]["text"]), 300)
        self.assertEqual(tools.cut_note("since", 2, 5, 9, "ui"),
                         'Only the oldest 2 of 5 messages fit in the output; read on with since=9. Pass channel '
                         '"ui" again.')

    def test_status_view(self):
        self.add("v")
        self.j("swarm", "channel", "--op", "create", "--channel", "ui")
        self.j("swarm", "channel", "--op", "subscribe", "--channel", "ui", "--name", "w")
        self.j("swarm", "kill", "--name", "v")
        out = self.text("read_board", "--status")
        lines = out.splitlines()
        self.assertEqual(lines[0], "head: #4 (1 killed omitted)")
        self.assertEqual(lines[1], "channels: #ui (1)")
        self.assertEqual(lines[2], "| member | state | parked on | read | last post | channels | unread |")
        self.assertEqual(lines[3], "|---|---|---|---|---|---|---|")
        self.assertTrue(lines[4].startswith("| coordinator | "))
        self.assertIn("| * | 0 |", lines[4])
        self.assertTrue(lines[5].startswith("| w | stopped | — | #4 | — | ui | 0 |"), lines[5])


class SwarmWait(Base):
    def setUp(self):
        super().setUp()
        self.add("w")

    def test_worker_parks_at_max_floor(self):
        out = self.text("swarm_wait", "--since", "0", member="w")
        self.assertEqual(out.splitlines()[0],
                         "Waiting for a message that calls on you by name, or on @all posted after #1.")
        w = self.roster()["w"]
        self.assertEqual((w["wake_mode"], w["wait_since"]), ("mentions", 1))
        out = self.text("swarm_wait", "--since", "1", "--mentions_only", "false", member="w")
        self.assertTrue(out.startswith("Waiting for any message posted after #1."))

    def test_anything_names_its_channels(self):
        self.j("swarm", "channel", "--op", "create", "--channel", "ui")
        self.j("swarm", "channel", "--op", "subscribe", "--channel", "ui", "--name", "w")
        out = self.text("swarm_wait", "--since", "3", "--mentions_only", "false", member="w")
        self.assertTrue(out.startswith("Waiting for any message in #main, #ui, or that names you posted after #3."))

    def test_park_guard_when_posts_are_waiting(self):
        self.j("post_message", "--text", "@w first")
        out = self.text("swarm_wait", "--since", "1", member="w")
        self.assertEqual(out, "Waiting for a message that calls on you by name, or on @all posted after #1.\n"
                         "[board] new messages arrived; read_board before waiting again")
        w = self.roster()["w"]
        self.assertEqual((w["wake_mode"], w["last_park_blocked_seq"]), ("working", 2))
        # once per head: waiting again without reading parks
        out = self.text("swarm_wait", "--since", "1", member="w")
        self.assertNotIn("[board]", out)

    def test_parked_member_is_rung(self):
        self.text("swarm_wait", "--since", "1", member="w")
        self.j("post_message", "--text", "@w go")
        w = self.roster()["w"]
        self.assertEqual((w["wake_mode"], w["rings"]), ("working", [2]))


class ChannelAction(Base):
    def setUp(self):
        super().setUp()
        self.add("w")

    def test_ops(self):
        self.assertEqual(self.j("swarm", "channel", "--op", "create", "--channel", "#ui", "--topic", "front"), {
            "status": "created", "channel": "ui", "seq": 2,
            "note": 'Created #ui. Put workers in it with add{channels:["ui"]} or op:"subscribe", and post its work '
                    'there with post_message{channel:"ui"}.'})
        self.assertEqual(self.j("swarm", "channel", "--op", "subscribe", "--channel", "ui", "--name", "@w")["note"],
                         "w now sees #ui's posts from here on, but not earlier ones: read_board{channel:\"ui\"} "
                         "reads its history.")
        self.assertEqual(self.j("swarm", "channel", "--op", "subscribe", "--channel", "ui", "--name", "w"),
                         {"status": "unchanged", "channel": "ui"})
        self.assertEqual(self.j("swarm", "channel", "--op", "unsubscribe", "--channel", "ui", member="w")["note"],
                         "You no longer see #ui's posts, except those that name you.")
        self.assertEqual(self.j("swarm", "channel", "--op", "archive", "--channel", "ui")["note"],
                         "Archived #ui: no more posts there; its history stays readable with read_board{channel:\"ui\"}.")
        self.assertEqual(self.j("swarm", "channel", "--op", "list"), {
            "channels": [{"name": "ui", "topic": "front", "created_by": "coordinator", "archived": True, "members": 0}],
            "note": "Everyone is always in main. members counts the members subscribed by name; the coordinator, "
                    "narrator and monitor see every channel."})
        board = self.j("read_board", "--since", "1", "--channel", "*")
        self.assertEqual([m["text"] for m in board["messages"]], [
            "[channel] coordinator created #ui: front", "[channel] w subscribed to #ui (by coordinator)",
            "[channel] w unsubscribed from #ui", "[channel] coordinator archived #ui"])

    def test_errors(self):
        self.assertEqual(self.err("swarm", "channel", "--op", "create"), 'channel is required for op "create"')
        self.assertEqual(self.err("swarm", "channel", "--op", "join", "--channel", "x"),
                         'unknown channel op "join": want one of create, archive, subscribe, unsubscribe, list')
        self.assertEqual(self.err("swarm", "channel", "--op", "create", "--channel", "UI"),
                         "failed to create #UI: invalid argument: channel name \"UI\" must be 1-24 lowercase letters, "
                         "digits or '-', starting with a letter")


class Add(Base):
    def test_sharded_tasks(self):
        out = self.j("swarm", "add", "--name", "lint", "--task", "dir a", "--task", "```\ncode\n```", "--brief",
                     "lint it")
        self.assertEqual(out["names"], ["lint-1", "lint-2"])
        self.assertEqual(out["note"], "The brief is on the board as #1, where every member of the swarm can read "
                         "it. When you reply to the user, end with open_board, exactly as given, on its own line, so "
                         "they can open the live board.")
        post = self.j("read_board", "--seqs", "1")["messages"][0]
        self.assertEqual(post["text"], "@lint lint it\n\nAssigned slices:\n- @lint-1: dir a\n- @lint-2:\n```\ncode\n```")
        r = self.roster()
        self.assertEqual(r["lint-2"]["first_message"], "You have just started. Your assignment (recorded on the board "
                         "as #1 for @lint-2):\n\nAssigned slice:\n```\ncode\n```\n\nlint it")
        out = self.j("swarm", "add", "--name", "solo", "--task", "only this")
        self.assertEqual(self.j("read_board", "--seqs", "2")["messages"][0]["text"], "@solo only this")
        self.assertEqual(out["name"], "solo")

    def test_copies(self):
        self.j("swarm", "add", "--name", "w", "--n", "3", "--brief", "split")
        r = self.roster()
        self.assertEqual(r["w-3"]["first_message"],
                         "You have just started. You are @w-3 (copy 3 of 3 in the @w group; when sharding a directory, "
                         "list, or stream of @w posts without per-worker assignments, take items where 0-based index "
                         "mod 3 == 2 unless directed otherwise). Your assignment (recorded on the board as #1 for "
                         "@w-3):\n\nsplit")
        self.assertEqual(self.j("read_board", "--seqs", "1")["messages"][0]["text"], "@w split")

    def test_refusals(self):
        e = self.err
        self.assertEqual(e("swarm", "add", "--name", "x", "--n", "2", "--task", "a"),
                         "n (2) must match len(tasks) (1), or omit n")
        self.assertEqual(e("swarm", "add", "--name", "x", "--task", "a", "--task", " "),
                         "tasks[1] is empty: every worker needs an assignment")
        self.assertEqual(e("swarm", "add", "--name", "x"),
                         "brief is required: a worker starts fresh and does nothing without one")
        self.assertEqual(e("swarm", "add", "--name", "x", "--n", "-1", "--brief", "b"), "n must be at least 1, got -1")
        self.assertEqual(e("swarm", "add", "--name", "Parser", "--brief", "b"),
                         'name "Parser" must be lowercase letters, digits, - or _, starting with a letter or digit, '
                         "so that @Parser addresses it")
        self.assertEqual(e("swarm", "add", "--name", "a" * 23, "--n", "2", "--brief", "b"),
                         f'name "{"a" * 23}-1" is longer than 24 characters; name a worker after its job')
        self.assertEqual(e("swarm", "add", "--name", "x", "--brief", "y" * 262145),
                         "message too large; post a summary and write details to a file (262145 bytes, limit 262144)")
        self.assertEqual(e("swarm", "add", "--name", "x", "--brief", "ask @name"),
                         "invalid argument: placeholder mention: `@name` addresses nobody; name a swarm member or "
                         "`@all` (wrap placeholders in backticks to quote them)")
        self.assertEqual(e("swarm", "add", "--name", "x", "--brief", "b", "--workspace", "copy"),
                         'workspace must be inherit, share or branch, got "copy"')
        self.assertEqual(e("swarm", "add", "--name", "x", "--brief", "b", "--fork", "@ghost"),
                         'cannot fork "ghost": no swarm member with that name')
        self.assertEqual(e("swarm", "add", "--name", "x", "--brief", "b", "--channels", "nope"),
                         "no such channel: #nope (active channels: #main)")
        self.add("x")
        self.assertEqual(e("swarm", "add", "--name", "x", "--brief", "b"), 'the swarm already has a member named "x"')
        self.assertEqual(e("swarm", "add", "--name", "y", "--brief", "b", member="ghost"),
                         "this conversation is not a member of the swarm: not a member of this swarm")

    def test_worker_adds_a_helper(self):
        self.assertEqual(self.err("swarm", "channel", "--op", "create", "--channel", "ui"),
                         "no swarm yet; add a worker to start one")
        self.add("first")
        self.j("swarm", "channel", "--op", "create", "--channel", "ui")
        self.add("lead", channels="ui")
        out = self.add("helper", "help @lead", member="lead")
        self.assertEqual(out["note"],
                         "The brief is on the board as #4 in #ui, the new workers' home channel, which is where their "
                         "posts go by default. You added it, so its results are yours to integrate: a post that names "
                         "@lead wakes you, so if the brief does not already say so, post to @helper now telling it to "
                         "report back to @lead by name (not @coordinator) when it is done, and swarm_wait for it. You "
                         "may kill it or switch its model; killing you does not kill it, so kill it yourself once its "
                         "work is done and integrated.")
        self.assertNotIn("open_board", out)
        r = self.roster()
        self.assertEqual((r["helper"]["added_by"], r["helper"]["channels"]), ("lead", ["ui"]))
        self.add("solo", member="lead", channels="main")
        self.assertEqual(self.roster()["solo"]["channels"], [])
        self.assertEqual(self.err("swarm", "add", "--name", "z", "--brief", "b", member="ghost"),
                         "this conversation is not a member of the swarm: not a member of this swarm")

    def test_brief_wakes_nobody_and_advances_cursors(self):
        self.add("a")
        self.text("swarm_wait", "--since", "1", member="a")
        self.add("b", "then hand off to @a")
        a = self.roster()["a"]
        self.assertEqual((a["wake_mode"], a["last_read_seq"], a.get("rings")), ("mentions", 2, None))
        b = self.roster()["b"]
        self.assertEqual((b["wake_mode"], b["last_read_seq"], b["wait_since"], b["last_nudged_seq"]),
                         ("working", 2, 2, 2))


class KillModelTitle(Base):
    def setUp(self):
        super().setUp()
        self.add("lead")
        self.j("swarm", "add", "--name", "lint", "--n", "2", "--brief", "lint")
        self.add("helper", member="lead")

    def test_kill_targets(self):
        e = self.err
        self.assertEqual(e("swarm", "kill", "--name", "all"), 'no swarm member named "all"')
        self.assertEqual(e("swarm", "kill", "--name", "coordinator"),
                         "the coordinator is this conversation and cannot be killed")
        self.assertEqual(e("swarm", "kill", "--name", "coordinator", member="lead"),
                         "you cannot kill @coordinator; you may kill only the workers you added")
        self.assertEqual(e("swarm", "kill", "--name", "lint", member="lead"),
                         "you may kill only the workers you added, not @lint-1, @lint-2; ask @coordinator on the board")
        self.assertEqual(e("swarm", "kill", "--name", "lead", member="lead"),
                         "you may kill only the workers you added, not @lead; ask @coordinator on the board")
        self.assertEqual(self.j("swarm", "kill", "--name", "helper", member="lead"), {"status": "killed", "name": "helper"})
        self.assertEqual(self.j("swarm", "kill", "--name", "lint-1"), {"status": "killed", "name": "lint-1"})
        self.assertEqual(e("swarm", "kill", "--name", "lint"), 'member was killed: "lint-1"')
        self.assertEqual(self.roster()["lint-1"]["phase"], "KILLED")

    def test_model(self):
        e = self.err
        self.assertEqual(e("swarm", "model", "--name", "lead", member="lead"),
                         "model is required when switching your own model")
        self.assertEqual(e("swarm", "model", "--name", "coordinator", "--model", "fake:b", member="lead"),
                         "you cannot switch the model of @coordinator; you may switch the model of only the workers you added")
        self.assertIn("unknown model \"fake:zz\": name one of the suggested models ",
                      e("swarm", "model", "--name", "lead", "--model", "fake:zz"))
        self.assertTrue(e("swarm", "model", "--name", "lead", "--model", "fake:zz").endswith(
            ', or any model listed by swarm{action:"models", all:true}'))
        out = self.j("swarm", "model", "--name", "lead", "--model", "Fake B")  # a display name
        self.assertEqual(out, {"status": "switched", "name": "lead", "model": "fake:b"})
        lead = self.roster()["lead"]
        self.assertEqual((lead["model"], lead["desired_model"], lead["revive"]), ("fake:b", "fake:b", True))
        self.assertEqual(lead["notice"], "The coordinator switched you to the model fake:b. If your assignment is "
                         "unfinished, carry on with it where you left off; otherwise call swarm_wait.")
        out = self.j("swarm", "model", "--name", "helper", "--model", "fake:b", member="lead")
        self.assertTrue(self.roster()["helper"]["notice"].startswith("@lead switched you to the model fake:b. If "))
        out = self.j("swarm", "model", "--name", "lead", "--model", "fake:a", member="lead")
        self.assertEqual((out["status"], out["model"]), ("switched", "fake:a"))
        lead = self.roster()["lead"]
        self.assertEqual((lead["desired_model"], lead["applied_model"]), ("fake:a", "fake:b"))
        self.assertTrue(lead["notice"].startswith("You switched to the model fake:a. If your assignment"))

    def test_bulk_model_skips_busy_workers(self):
        with self.sw().edit() as d:
            d["members"]["lint-2"]["pid"] = os.getpid()
        out = self.j("swarm", "model", "--name", "lint", "--model", "fake:b")
        self.assertEqual(out, {"status": "switched", "names": ["lint-1"], "skipped": {
            "lint-2": 'worker "lint-2" is mid-turn; switch its model once status shows it waiting'}, "model": "fake:b"})
        self.assertEqual(self.err("swarm", "model", "--name", "lint-2", "--model", "fake:b"),
                         'worker "lint-2" is mid-turn; switch its model once status shows it waiting')
        out = self.j("swarm", "model", "--name", "all", "--model", "fake:a", member="lead")
        self.assertEqual(out["names"], ["helper"])
        self.j("swarm", "kill", "--name", "helper", member="lead")
        self.assertEqual(self.err("swarm", "model", "--name", "all", "--model", "fake:a", member="lead"),
                         "no live workers to switch")
        self.assertEqual(self.err("swarm", "model", "--name", "helper", "--model", "fake:a", member="lead"),
                         '"helper" was killed and cannot be revived; add a new worker instead')

    def test_title(self):
        self.assertEqual(self.err("swarm", "title", "--title", ""), "title is required")
        long = "t" * 200
        self.assertEqual(self.j("swarm", "title", "--title", long), {"status": "titled", "title": long})
        self.assertEqual(self.err("swarm", "title", "--title", "x", member="lead"),
                         'failed to set the swarm title: only the coordinator may do this: "lead" is not the coordinator')

    def test_status(self):
        st = self.j("swarm", "status")
        self.assertEqual([m["name"] for m in st["members"]], ["coordinator", "helper", "lead", "lint-1", "lint-2"])
        self.assertIn("open_board", st)
        self.assertEqual(st["head"], 3)
        self.assertNotIn("open_board", self.j("swarm", "status", member="lead"))
        self.assertNotIn("unread", st["members"][0])
        self.j("swarm", "channel", "--op", "create", "--channel", "ui")
        st = self.j("swarm", "status")
        self.assertEqual(st["channels"], [{"name": "ui", "created_by": "coordinator", "members": 0}])
        self.assertEqual(st["members"][2]["unread"], 0)

    def test_unknown_action(self):
        self.assertEqual(self.err("swarm", "dance"),
                         'unknown action "dance": want one of status, models, add, model, kill, title, channel')


class Models(Base):
    def test_default_is_the_callers_current_model(self):
        current = {"m": "claude-sonnet-x"}
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "s1"}), \
                mock.patch.object(adapters, "detect_model", side_effect=lambda h, s: current["m"]):
            self.assertEqual(self.add("a")["model"], "claude:claude-sonnet-x")
            current["m"] = "claude-opus-y"  # the user switched /model
            self.assertEqual(self.add("b")["model"], "claude:claude-opus-y")  # re-detected per call
            self.assertEqual(self.add("c", member="a")["model"], "claude:claude-sonnet-x")  # a worker: its own

    def test_opusplan_pair(self):
        cfg = Path(os.environ["CLAUDE_CONFIG_DIR"])
        cfg.mkdir()
        (cfg / "settings.json").write_text(json.dumps({"model": "opusplan"}))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "s1"}), \
                mock.patch.object(adapters, "detect_model", return_value="claude-opus-y"):
            self.assertEqual(self.add("a")["model"], "claude:sonnet")
            out = self.j("swarm", "models")
            self.assertIn("execution model `claude:sonnet`", out["note"])
            self.assertEqual(self.add("b", model="opusplan")["model"], "claude:opusplan")

    def test_resolution(self):
        data = {"members": {"coordinator": {"harness": "fake"}}, "defaults": {"harness": "fake"}}
        self.assertEqual(models.resolve("opus", data, "coordinator"), "claude:opus")
        self.assertEqual(models.resolve("claude", data, "coordinator"), "claude")
        self.assertEqual(models.resolve("sonnet[1m]", data, "coordinator"), "claude:sonnet[1m]")
        self.assertEqual(models.resolve("fake a", data, "coordinator"), "fake:a")
        with self.assertRaises(Exception) as cm:
            models.resolve("gpt-9", data, "coordinator")
        self.assertIn('unknown model "gpt-9"', str(cm.exception))

    def test_models_action(self):
        out = self.j("swarm", "models")
        self.assertEqual(out["note"], "Suggestions only. Any served model is accepted by add; use exactly the model "
                         "the user asks for. Pass all:true to list every model.")
        self.assertIn({"name": "claude:opus", "display_name": "Claude Opus",
                       "notes": "the strongest; for verifiers, architecture and ambiguous work"}, out["suggested"])
        out = self.j("swarm", "models", "--all")
        self.assertIn("claude:opusplan", out["models"])
        self.assertEqual(out["display_names"]["fake:a"], "Fake A")


class QuotaRules(Base):
    """checkQuota / models quota fields / the [quota] warning, over
    the numbers the harnesses reported (quota.json)."""

    def record(self, util, status="allowed", overage="rejected"):
        import time as _t
        from apiary import quota
        self.reset = int(_t.time()) + 3600
        quota.record("claude", quota.from_claude({
            "status": status, "overageStatus": overage, "isUsingOverage": False,
            "unifiedWindows": {"five_hour": {"utilization": util, "resetsAt": self.reset, "status": status}}}))
        return __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime(self.reset))

    def test_models_shows_quota(self):
        resets = self.record(0.83)
        row = next(x for x in self.j("swarm", "models")["suggested"] if x["name"] == "claude:opus")
        self.assertEqual((row["quota_remaining"], row["quota_resets"]), ("17%", resets))
        self.assertEqual(list(row), ["name", "display_name", "quota_remaining", "quota_resets", "notes"])
        out = self.j("swarm", "models", "--all")
        self.assertEqual(out["quotas"]["claude:haiku"], {"quota_remaining": "17%", "quota_resets": resets})
        self.assertNotIn("quota_note", out)

    def test_out_of_quota_refused_unless_credits(self):
        resets = self.record(1.0, status="rejected")
        self.add("w")
        self.assertEqual(self.err("swarm", "add", "--name", "x", "--model", "claude:opus", "--brief", "b"),
                         f'model claude:opus is out of quota until {resets}; pick another from swarm{{action:"models"}}')
        self.assertEqual(self.err("swarm", "model", "--name", "w", "--model", "claude:opus"),
                         f'model claude:opus is out of quota until {resets}; pick another from swarm{{action:"models"}}')
        self.record(1.0, status="rejected", overage="allowed")
        self.assertEqual(self.j("swarm", "add", "--name", "x", "--model", "claude:opus", "--brief", "b")["status"],
                         "added")
        self.assertIn("quota_note", self.j("swarm", "models"))

    def test_worker_wait_says_nothing_more(self):
        self.add("w")
        self.assertEqual(self.text("swarm_wait", "--since", "1", member="w"),
                         "Waiting for a message that calls on you by name, or on @all posted after #1.")
        self.assertEqual(self.roster()["w"]["wait_ended"], 1)


class AgyModels(Base):
    """agy workers: `agy:<model>` validated against `agy models`, display
    names, `swarm models`, and fork refused (agy cannot fork)."""

    def setUp(self):
        super().setUp()

        class _Agy(adapters.AgyAdapter):
            def available(self):
                return True

        ad = _Agy()
        ad._catalog = adapters.parse_agy_models(
            (Path(__file__).resolve().parent / "fixtures" / "agy_models.txt").read_text())
        p = mock.patch.dict(adapters.ADAPTERS, {"agy": ad})
        p.start()
        self.patches.append(p)
        os.environ["APIARY_NO_QUOTA_REFRESH"] = "1"

    def test_agy_models_and_fork(self):
        self.add("g", model="agy:gemini-4-carbon-high")
        self.assertEqual(self.roster()["g"]["model"], "agy:gemini-4-carbon-high")
        self.assertEqual(self.roster()["g"]["harness"], "agy")
        with self.sw().edit() as d:
            d["members"]["g"]["conversation_id"] = "C1"  # as after its first turn
        self.add("h", model="Gemini 4 Neon (Low)")  # a display name, harness guessed
        self.assertEqual(self.roster()["h"]["model"], "agy:gemini-4-neon-low")
        self.assertIn('unknown model "agy:gemini-9"', self.err("swarm", "add", "--name", "x", "--brief", "b",
                                                              "--model", "agy:gemini-9"))
        self.assertEqual(self.err("swarm", "add", "--name", "x", "--brief", "b", "--model", "agy:gemini-4-neon-high",
                                  "--fork", "g"),
                         'cannot fork "g" into an agy worker: agy cannot fork a conversation; leave fork unset, so the '
                         "helper starts fresh from its brief")
        self.assertIn("a fork needs the same harness",
                      self.err("swarm", "add", "--name", "x", "--brief", "b", "--model", "fake:a", "--fork", "g"))
        rows = self.j("swarm", "models")["suggested"]
        self.assertIn({"name": "agy:gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)",
                       "notes": adapters.AGY_FAMILY_NOTES["neon"]}, rows)
        self.assertIn("agy:claude-opus-5-5-high", self.j("swarm", "models", "--all", "true")["models"])
        # effort: agy has the level in the model name
        self.add("e", model="agy:gemini-4-neon-high", effort="low")
        self.assertEqual((self.roster()["e"]["model"], self.roster()["e"]["effort"]), ("agy:gemini-4-neon-low", ""))
        self.assertIn("agy has no max variant of gemini-4-neon-high: its levels are high, low, medium, xhigh",
                      self.err("swarm", "add", "--name", "x", "--brief", "b", "--model", "agy:gemini-4-neon-high",
                               "--effort", "max"))
        # another harness: the part starts afresh there, on the old brief and the old turns' logs
        logs = self.sw().logs
        for f in ("g.2.log", "g.1.compact.log", "g.1.log", "g.10.log", "gx.1.log"):
            (logs / f).write_text("{}\n")
        first = self.roster()["g"]["first_message"]
        with self.sw().edit() as d:
            d["members"]["g"].update({"started": True, "turns": 10,
                                      "quota_pause": {"model": "agy:gemini-4-carbon-high", "until": 9e9}})
        self.assertEqual(self.j("swarm", "model", "--name", "g", "--model", "fake:a")["model"], "fake:a")
        g = self.roster()["g"]
        self.assertEqual((g["harness"], g["model"], g["started"], g["conversation_id"], g["revive"]),
                         ("fake", "fake:a", False, g["conversation_id"], True))
        self.assertNotEqual(g["conversation_id"], "C1")
        self.assertNotIn("quota_pause", g)
        self.assertTrue(g["first_message"].startswith(
            "[swarm] You take this part over from a worker on agy:gemini-4-carbon-high"))
        self.assertTrue(g["first_message"].endswith("\n\n" + first))
        names = [f.rsplit("/", 1)[1] for f in re.findall(r"\S+\.log", g["first_message"])]
        self.assertEqual(names, ["g.1.log", "g.1.compact.log", "g.2.log", "g.10.log"])


class Permissions(Base):
    """apiary: the coordinator picks each worker's permissions and MCP servers;
    bypass comes only from it and is recorded outside every sandbox."""

    def test_add_flags_and_status(self):
        out = self.add("w", permissions="bypass", mcp="none")
        self.assertEqual((out["permissions"], out["mcp"]), ("bypass", "none"))
        self.assertIn("It runs with permissions bypass: no sandbox.", out["note"])
        m = self.roster()["w"]
        self.assertEqual((m["permissions"], m["mcp"]), ("bypass", "none"))
        self.assertTrue(grants.granted(self.sw().id, "w"))
        self.add("v")
        rows = {r["name"]: r for r in self.j("swarm", "status")["members"]}
        self.assertEqual((rows["v"]["permissions"], rows["v"]["mcp"]), ("auto", "browser"))
        self.assertEqual((rows["w"]["permissions"], rows["w"]["mcp"]), ("bypass", "none"))
        self.assertNotIn("permissions", rows["coordinator"])
        self.assertFalse(grants.granted(self.sw().id, "v"))
        self.assertIn("--mcp is browser, none or all", self.err("swarm", "add", "--name", "x", "--brief", "go",
                                                                   "--mcp", "some"))

    def test_environment_is_not_consulted(self):
        with mock.patch.dict(os.environ, {"APIARY_PERMISSIONS": "bypass", "APIARY_WORKER_MCP": "all"}):
            self.add("w")
        m = self.roster()["w"]
        self.assertEqual((m["permissions"], m["mcp"]), ("auto", "browser"))

    def test_swarm_default(self):
        self.add("a")
        out = self.j("swarm", "permissions", "--mode", "bypass")
        self.assertEqual((out["status"], out["default_permissions"]), ("set", "bypass"))
        self.assertEqual(self.roster()["a"]["permissions"], "auto")  # running workers keep theirs
        self.add("b")
        self.assertEqual(self.roster()["b"]["permissions"], "bypass")
        self.assertTrue(grants.granted(self.sw().id, "b"))
        self.add("c", permissions="auto")
        self.assertEqual(self.roster()["c"]["permissions"], "auto")
        self.assertEqual(self.j("swarm", "status")["default_permissions"], "bypass")
        self.assertIn("only @coordinator sets the swarm's default permissions",
                      self.err("swarm", "permissions", "--mode", "auto", member="a"))

    def test_change_a_worker(self):
        self.add("w")
        out = self.j("swarm", "permissions", "--name", "w", "--mode", "bypass")
        self.assertEqual((out["name"], out["permissions"]), ("w", "bypass"))
        self.assertIn("From its next turn", out["note"])
        self.assertEqual(self.roster()["w"]["permissions"], "bypass")
        self.assertTrue(grants.granted(self.sw().id, "w"))
        self.j("swarm", "permissions", "--name", "w", "--mode", "auto")
        self.assertEqual(self.roster()["w"]["permissions"], "auto")
        self.assertFalse(grants.granted(self.sw().id, "w"))
        self.assertIn("--mode is auto or bypass", self.err("swarm", "permissions", "--name", "w", "--mode", "x"))
        self.assertIn("its permissions are your harness's",
                      self.err("swarm", "permissions", "--name", "coordinator", "--mode", "bypass"))

    def test_a_sandboxed_worker_cannot_grant_bypass(self):
        self.add("lead")
        self.add("other")
        e = self.err("swarm", "add", "--name", "h", "--brief", "go", "--permissions", "bypass", member="lead")
        self.assertIn("you run with permissions auto and cannot give a worker bypass: only @coordinator grants "
                      "bypass", e)
        self.assertIn("cannot give a worker mcp all",
                      self.err("swarm", "add", "--name", "h", "--brief", "go", "--mcp", "all", member="lead"))
        # its helpers take its own settings, even under a bypass swarm default
        self.j("swarm", "permissions", "--mode", "bypass")
        self.add("h", member="lead", mcp="none")
        self.assertEqual((self.roster()["h"]["permissions"], self.roster()["h"]["mcp"]), ("auto", "none"))
        self.assertIn("you run with permissions auto",
                      self.err("swarm", "permissions", "--name", "h", "--mode", "bypass", member="lead"))
        # nor change the workers it did not add
        self.assertIn("other", self.err("swarm", "permissions", "--name", "other", "--mode", "auto", member="lead"))
        self.assertFalse(grants.granted(self.sw().id, "h"))
        # a helper of h, with mcp none, cannot get browser
        self.assertIn("cannot give a worker mcp browser",
                      self.err("swarm", "add", "--name", "h2", "--brief", "go", "--mcp", "browser", member="h"))

    def test_a_bypass_worker_may_grant_bypass(self):
        self.add("lead", permissions="bypass", mcp="all")
        self.add("h", member="lead")
        m = self.roster()["h"]
        self.assertEqual((m["permissions"], m["mcp"]), ("bypass", "all"))
        self.assertTrue(grants.granted(self.sw().id, "h"))
        self.j("swarm", "permissions", "--name", "h", "--mode", "auto", member="lead")
        self.assertEqual(self.roster()["h"]["permissions"], "auto")

    def test_grant_needs_the_ledger(self):
        self.add("w")
        with mock.patch.object(grants, "grant", side_effect=PermissionError("read-only")):
            e = self.err("swarm", "permissions", "--name", "w", "--mode", "bypass")
            self.assertIn("cannot grant permissions bypass from inside a sandbox", e)
            self.assertIn("cannot grant permissions bypass from inside a sandbox",
                          self.err("swarm", "add", "--name", "x", "--brief", "go", "--permissions", "bypass"))
        self.assertEqual(self.roster()["w"]["permissions"], "auto")
        self.assertNotIn("x", self.roster())



class Extras(Base):
    """apiary: effort for Claude workers, --help on any tool, the board link and
    its network access."""

    def test_effort(self):
        out = self.add("c", model="claude:opus", effort="high")
        self.assertEqual(self.roster()["c"]["effort"], "high")
        rows = {r["name"]: r for r in self.j("swarm", "status")["members"]}
        self.assertEqual(rows["c"]["effort"], "high")
        self.assertEqual(out["status"], "added")
        self.j("swarm", "model", "--name", "c", "--model", "claude:sonnet", "--effort", "low")
        self.assertEqual((self.roster()["c"]["model"], self.roster()["c"]["effort"]), ("claude:sonnet", "low"))
        self.add("d", model="claude:opus")
        self.assertNotIn("effort", {r["name"]: r for r in self.j("swarm", "status")["members"]}["d"])
        self.assertIn("--effort is low, medium, high, xhigh or max",
                      self.err("swarm", "add", "--name", "x", "--brief", "b", "--effort", "huge"))

    def test_help_anywhere(self):
        for argv in (("--help",), ("swarm", "add", "--help"), ("post_message", "--help")):
            rc, out, _ = self.run_cli(*argv)
            self.assertEqual(rc, 0)
            self.assertTrue(out.startswith("usage"), argv)

    def test_board(self):
        self.add("w")
        with self.sw().edit() as d:
            d["board_url"] = "http://localhost:1/?conversationId=x&t=k"
        self.assertEqual(self.j("swarm", "board"), {"open_board": "http://localhost:1/?conversationId=x&t=k",
                                                    "lan": False})
        self.assertIn("only @coordinator", self.err("swarm", "board", "--lan", "true", member="w"))

        def supervisor_applies(sw):  # what the supervisor does when it restarts the board
            with sw.edit() as d:
                d["board_lan_applied"] = bool(d.get("board_lan"))
                d["board_url"] = "http://192.168.1.2:1/?conversationId=x&t=k" if d["board_lan"] else \
                    "http://localhost:1/?conversationId=x&t=k"
            return ""
        with mock.patch.object(manage, "ensure_supervisor", side_effect=supervisor_applies):
            out = self.j("swarm", "board", "--lan", "true")
            self.assertEqual((out["status"], out["lan"], out["open_board"]),
                             ("set", True, "http://192.168.1.2:1/?conversationId=x&t=k"))
            self.assertIn("token in the link is its only lock", out["note"])
            out = self.j("swarm", "board", "--lan", "false")
            self.assertEqual((out["lan"], out["open_board"]), (False, "http://localhost:1/?conversationId=x&t=k"))
            self.assertNotIn("note", out)


class OneWait(Base):
    """apiary: a coordinator's newest swarm_wait owns the wake; an older one
    takes no rings and ends with it."""

    def test_wait_clears_its_claim(self):
        self.add("w")
        out = self.text("swarm_wait", "--since", "1", "--timeout", "1")
        self.assertIn("[timeout] nothing for you after #1", out)
        self.assertNotIn("wait_pid", self.roster()["coordinator"])

    def test_superseded_wait_ends_with_the_owner(self):
        import threading
        import time
        self.add("w")
        sw = self.sw()
        with sw.edit() as d:
            d["members"]["coordinator"].update({"wait_pid": os.getppid(), "wake_mode": "mentions",
                                                "rings": [{"seq": 9}]})

        def owner_returns():
            time.sleep(0.8)
            with sw.edit() as d:
                d["members"]["coordinator"].pop("wait_pid")
        threading.Thread(target=owner_returns).start()
        t0 = time.time()
        out = tools._block(sw, "coordinator", 1, 30, time.time() + 30, {"flag": False}, os.getpid())
        self.assertEqual(out, tools.WAIT_SUPERSEDED)
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(self.roster()["coordinator"]["rings"], [{"seq": 9}])  # left for the owner's successor


class EndSwarm(Base):
    """apiary: one current swarm per session; `swarm end` finishes it, and the
    next add starts a fresh one (new board, title and names)."""

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "S1"})
        p.start()
        self.patches.append(p)

    def test_end_then_a_fresh_swarm(self):
        self.j("swarm", "title", "--title", "first job")
        self.add("verifier")
        old = self.sw()
        self.assertIn("only @coordinator ends the swarm", self.err("swarm", "end", member="verifier"))
        out = self.j("swarm", "end")
        self.assertEqual((out["status"], out["swarm"], out["title"], out["killed"]),
                         ("ended", old.id, "first job", ["verifier"]))
        self.assertIn(f"pass --swarm {old.id}", out["note"])
        self.assertTrue(old.load()["members"]["verifier"].get("killed"))
        self.assertEqual(self.j("swarm", "status"), {"status": "no swarm yet; add a worker to start one"})
        # the next add starts a new swarm: the name is free again, the board starts at #1
        out = self.add("verifier")
        new = self.sw()
        self.assertNotEqual(new.id, old.id)
        self.assertEqual(new.head(), 1)
        self.assertEqual(new.load()["title"], "")
        rows = {r["swarm"]: r for r in self.j("swarm", "list")["swarms"]}
        self.assertTrue(rows[old.id]["ended"])
        self.assertNotIn("ended", rows[new.id])
        # the old board stays readable; it takes no new workers
        self.assertEqual(len(self.j("read_board", "--swarm", old.id, "--since", "0")["messages"]), 1)
        self.assertIn(f"swarm {old.id} has ended",
                      self.err("swarm", "add", "--swarm", old.id, "--name", "x", "--brief", "go"))

    def test_end_with_no_workers_left(self):
        self.add("w")
        self.j("swarm", "kill", "--name", "w")
        out = self.j("swarm", "end")
        self.assertNotIn("killed", out)
        self.assertEqual(self.err("swarm", "end"), cli.NO_SWARM)

    def test_a_pending_wait_returns_when_the_swarm_ends(self):
        self.add("w")
        sw = self.sw()
        with sw.edit() as d:
            d["ended"] = 1
        out = tools._block(sw, "coordinator", 1, 30, __import__("time").time() + 30, {"flag": False}, os.getpid())
        self.assertEqual(out, tools.WAIT_SWARM_ENDED)


if __name__ == "__main__":
    unittest.main()
