"""agy's board rules: mentions, channels and validation."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/swarm/scripts"))

from apiary import board as B  # noqa: E402
from apiary.errors import ToolError  # noqa: E402


def msg(seq, agent, text, channel=None, control=None, kind=None):
    m = {"seq": seq, "agent": agent, "text": text, "time": "2026-12-18 10:00:00"}
    if channel:
        m["channel"] = channel
    if control:
        m["control"] = control
    if kind:
        m["kind"] = kind
    return m


def names(text):
    return [m.name for m in B.scan_member_mentions(text)]


class Mentions(unittest.TestCase):
    def test_word_start_and_boundary(self):
        self.assertTrue(B.mentions("@parser take it", "parser"))
        self.assertTrue(B.mentions("ok, @Parser.", "parser"))
        self.assertFalse(B.mentions("me@parser.com", "parser"))
        self.assertFalse(B.mentions("@parsers", "parser"))
        self.assertFalse(B.mentions("@parser-x", "parser"))
        self.assertTrue(B.mentions("`@parser` routing ignores code", "parser"))

    def test_group_prefix_and_all(self):
        self.assertTrue(B.mentions("@lint go", "lint-2"))
        self.assertTrue(B.mentions("@lint-2 go", "lint-2"))
        self.assertFalse(B.mentions("@lint-1 go", "lint-2"))
        self.assertTrue(B.mentions("@all stop", "anyone"))

    def test_copy_prefix_rejects_leading_zero(self):
        self.assertEqual(B.copy_prefix("w-3"), ("w", 3))
        self.assertIsNone(B.copy_prefix("w-0"))
        self.assertIsNone(B.copy_prefix("w-01"))
        self.assertIsNone(B.copy_prefix("w-"))
        self.assertIsNone(B.copy_prefix("-3"))
        self.assertIsNone(B.copy_prefix("w-٣"))  # Unicode digits are not copy numbers
        self.assertFalse(B.mentions("@w go", "w-01"))

    def test_name_rune_is_letter_or_decimal_digit(self):
        self.assertTrue(B.is_name_rune("é"))
        self.assertTrue(B.is_name_rune("٣"))
        self.assertFalse(B.is_name_rune("²"))  # No, not Nd
        self.assertTrue(B.mentions("@bob² hi", "bob"))


class Scan(unittest.TestCase):
    def test_fences(self):
        self.assertEqual(names("```\n@a\n```\n@b"), ["b"])
        self.assertEqual(names("~~~ py\n@a\n~~~\n@b"), ["b"])
        self.assertEqual(names("   ```\n@a\n   ```\n@b"), ["b"])
        self.assertEqual(names("    ```\n@a\n```"), ["a"])  # 4 spaces: not a fence
        self.assertEqual(names("```\n@a\n``\n@b"), [])  # a shorter run does not close
        self.assertEqual(names("````\n@a\n```\n@b\n````\n@c"), ["c"])
        self.assertEqual(names("```\n@a\n~~~\n@b"), [])  # unclosed: the rest is code
        self.assertEqual(names("```x`y\n@a"), ["a"])  # backtick in a ``` info string: no fence
        self.assertEqual(names("```\n@a\n``` x\n@b"), [])  # text after a closer: not a closer

    def test_inline_spans(self):
        self.assertEqual(names("`@a` @b"), ["b"])
        self.assertEqual(names("``@a ` @b`` @c"), ["c"])
        self.assertEqual(names("`@a\n@b` @c"), ["c"])  # a span crosses a single newline
        self.assertEqual(names("`@a\n\n@b` @c"), ["a", "b", "c"])  # not across a blank line
        self.assertEqual(names("` @a"), ["a"])  # unmatched run is literal
        self.assertEqual(names("`` @a `"), ["a"])  # only exactly n closes

    def test_non_mention_suffixes(self):
        self.assertEqual(names("@types/node @scope/pkg @x/.y"), [])
        self.assertEqual(names("mail @example.com or @v1.2 or @x._"), [])
        self.assertEqual(names("@fn(1) @bob."), ["bob"])
        self.assertEqual(names("@http//x"), [])
        self.assertEqual(names("@name( and @mention("), ["name", "mention"])

    def test_placeholders_and_dedupe(self):
        ms = B.scan_member_mentions("@<Name> @<mention> @Bob @bob")
        self.assertEqual([(m.token, m.name, m.placeholder) for m in ms],
                         [("<name>", "<name>", True), ("<mention>", "<mention>", True), ("Bob", "bob", False)])
        self.assertEqual(names("a@b @#chan @ x"), [])


class Lint(unittest.TestCase):
    roster = {"coordinator": {"role": "coordinator"}, "parser": {}, "old": {"killed": True},
              "lint-1": {"killed": True}, "lint-2": {"killed": True}, "idle": {"phase": "STOPPED"},
              "w-1": {"killed": True}, "w-2": {}}

    def test_placeholder_refused_unless_quoted(self):
        with self.assertRaises(ToolError) as cm:
            B.check_member_mentions("@name please", self.roster)
        self.assertEqual(str(cm.exception), "invalid argument: placeholder mention: `@name` addresses nobody; "
                         "name a swarm member or `@all` (wrap placeholders in backticks to quote them)")
        self.assertEqual(B.check_member_mentions("write `@name` in your posts", self.roster), [])
        with self.assertRaises(ToolError) as cm:
            B.check_member_mentions("ask @<name> then @name", self.roster)
        self.assertIn("`@<name>`", str(cm.exception))

    def test_ordinary_words_only_warn(self):
        w = B.check_member_mentions("@worker @x @who @agent", self.roster)
        self.assertEqual(w, ["`@worker` addressed nobody (unknown member)", "`@x` addressed nobody (unknown member)",
                             "`@who` addressed nobody (unknown member)", "`@agent` addressed nobody (unknown member)"])

    def test_name_is_fine_when_a_member(self):
        self.assertEqual(B.check_member_mentions("@name hi", {**self.roster, "name": {}}), [])
        self.assertEqual(B.check_member_mentions("@name hi", {**self.roster, "name-1": {}}), [])

    def test_warnings_in_order(self):
        w = B.check_member_mentions("@ghost @parser @old @lint @idle @w @all @coordinator", self.roster)
        self.assertEqual(w, ["`@ghost` addressed nobody (unknown member)", "`@old` addressed nobody (killed member)",
                             "`@lint` addressed nobody (killed member)", "`@idle` addressed nobody (inactive member)"])

    def test_placeholder_in_add(self):
        B.check_placeholder_mentions("@worker go", ["coordinator", "a"])
        with self.assertRaises(ToolError):
            B.check_placeholder_mentions("@name go", ["coordinator", "a"])
        B.check_placeholder_mentions("@name go", ["coordinator", "name-1"])
        with self.assertRaises(ToolError):
            B.check_placeholder_mentions("tell @<mention>", ["coordinator"])

    def test_channel_mentions(self):
        self.assertEqual(B.channel_mentions("@#parser is it stable? @#Main @#all"), ["parser", "main"])
        reg = B.registry([msg(1, "c", "", control={"op": "create", "channel": "ui"}),
                          msg(2, "c", "", control={"op": "create", "channel": "old"}),
                          msg(3, "c", "", control={"op": "archive", "channel": "old"})])
        self.assertEqual(B.check_channel_mentions("@#ui @#old @#nope", reg),
                         ["`@#old` addressed nobody (archived channel)", "`@#nope` addressed nobody (unknown channel)"])
        with self.assertRaises(ToolError) as cm:
            B.check_channel_mentions("quote `@#main` in code", reg)
        self.assertEqual(str(cm.exception), "invalid argument: `@#main` is everyone; write `@all`")


class Channels(unittest.TestCase):
    def setUp(self):
        self.msgs = [
            msg(1, "coordinator", "[channel] coordinator created #ui", control={"op": "create", "channel": "ui"}),
            msg(2, "a", "ui chatter", channel="ui"),
            msg(3, "a", "@#ui anyone?", channel="ui"),
            msg(4, "coordinator", "[channel] u subscribed to #ui (by coordinator)",
                control={"op": "subscribe", "channel": "ui", "members": ["u"], "prev": {"u": None},
                         "next": {"u": ["ui"]}}),
            msg(5, "a", "later ui post", channel="ui"),
            msg(6, "b", "@w hi from main"),
        ]
        self.reg = B.registry(self.msgs)

    def test_default_sets(self):
        self.assertEqual(B.effective_channels("coordinator", {"role": "coordinator"}), ["*"])
        self.assertEqual(B.effective_channels("monitor", {"role": "worker"}), ["*"])
        self.assertEqual(B.effective_channels("monitor-2", {"role": ""}), ["*"])
        self.assertEqual(B.effective_channels("w", {"role": "worker"}), [])
        self.assertEqual(B.effective_channels("w", {"role": "worker", "channels": []}), [])

    def test_channels_at_hides_history_before_a_subscribe(self):
        u = {"role": "worker", "channels": ["ui"]}
        vis = B.member_visible("u", u, self.msgs, self.reg)
        self.assertEqual(vis, [True, False, False, True, True, True])
        self.assertFalse(B.called_on_in("u", u, self.msgs[:4], 0, self.reg))  # @#ui before it joined

    def test_unsubscribe_keeps_what_it_saw(self):
        msgs = self.msgs + [msg(7, "coordinator", "[channel] u unsubscribed from #ui (by coordinator)",
                                control={"op": "unsubscribe", "channel": "ui", "members": ["u"],
                                         "prev": {"u": ["ui"]}, "next": {"u": []}}),
                            msg(8, "a", "after leaving", channel="ui")]
        u = {"role": "worker", "channels": []}
        vis = B.member_visible("u", u, msgs, B.registry(msgs))
        self.assertEqual(vis[4], True)
        self.assertEqual(vis[7], False)

    def test_channel_call_needs_active_channel(self):
        msgs = self.msgs + [msg(7, "c", "", control={"op": "archive", "channel": "ui"}),
                            msg(8, "b", "@#ui still there?")]
        reg = B.registry(msgs)
        u = {"role": "worker", "channels": ["ui"]}
        self.assertTrue(B.mentions_in(msgs[2]["text"], "u", ["ui"], reg, 3))
        self.assertFalse(B.mentions_in(msgs[7]["text"], "u", ["ui"], reg, 8))
        self.assertFalse(B.mentions_in("@#ui x", "u", ["ui"], {}, 3))  # no registry: no channel calls
        self.assertTrue(B.mentions_in("@#ui x", "m", ["*"], reg, 3))
        self.assertFalse(B.mentions_in("@#ui x", "m", ["*"], reg, 0))  # before its create
        _ = u

    def test_views(self):
        members = {"u": {"role": "worker", "channels": ["ui"]}, "w": {"role": "worker"}}
        self.assertEqual([x["seq"] for x in B.View(channels=["ui"]).latest(members, self.msgs, self.reg, 20)],
                         [2, 3, 5])
        self.assertEqual([x["seq"] for x in B.View(channels=["main", "ui"]).latest(members, self.msgs, self.reg, 2)],
                         [5, 6])
        self.assertEqual(len(B.View(all=True).since(members, self.msgs, self.reg, 2, 0)), 4)
        self.assertEqual([x["seq"] for x in B.View(member="w").latest(members, self.msgs, self.reg, 20)],
                         [1, 4, 6])
        with self.assertRaises(ToolError) as cm:
            B.View(member="x").visible(members, self.msgs, self.reg)
        self.assertEqual(str(cm.exception), 'not a member of this swarm: "x"')
        with self.assertRaises(ToolError) as cm:
            B.View().visible(members, self.msgs, self.reg)
        self.assertEqual(str(cm.exception), "invalid argument: empty view")

    def test_unread_count_skips_controls(self):
        w = {"role": "worker", "last_read_seq": 0}
        self.assertEqual(B.unread_count("w", w, self.msgs, self.reg), 1)

    def test_home_and_brief_channel(self):
        reg = {"a": {"archived": True}, "b": {"archived": False}}
        self.assertEqual(B.home_channel_in(["a", "b"], reg), "b")
        self.assertEqual(B.home_channel_in(["a"], reg), "")
        self.assertEqual(B.home_channel_in(["*", "b"], reg), "")
        self.assertEqual(B.home_channel_in(None, reg), "")
        self.assertEqual(B.brief_channel("main", ["b"], reg), "")
        self.assertEqual(B.brief_channel("", ["b"], reg), "b")

    def test_inherit_channels(self):
        worker = {"role": "worker", "channels": ["ui"]}
        self.assertEqual(B.inherit_channels(None, worker), ["ui"])
        self.assertIsNone(B.inherit_channels(None, {"role": "monitor", "channels": ["ui"]}))
        self.assertIsNone(B.inherit_channels(None, {"role": "worker"}))
        self.assertEqual(B.inherit_channels(["main"], worker), [])
        self.assertEqual(B.inherit_channels(["ui", "main", "ui", "x"], None), ["ui", "x"])

    def test_registry_archive_without_create(self):
        reg = B.registry([msg(1, "c", "", control={"op": "archive", "channel": "x"})])
        self.assertTrue(reg["x"]["archived"])


class ChannelOps(unittest.TestCase):
    def setUp(self):
        self.members = {"coordinator": {"role": "coordinator"}, "w": {"role": "worker"},
                        "h": {"role": "worker", "added_by": "w"}, "dead": {"role": "worker", "killed": True}}
        self.reg = {"ui": {"name": "ui", "created_by": "coordinator", "archived": False},
                    "old": {"name": "old", "created_by": "w", "archived": True}}

    def op(self, op, actor, target, chans, topic=""):
        return B.prepare_channel_op(op, actor, target, chans, topic, self.members, self.reg)

    def err(self, *a, **k):
        with self.assertRaises(ToolError) as cm:
            self.op(*a, **k)
        return str(cm.exception)

    def test_create(self):
        text, ctl = self.op("create", "w", "", ["db"], "the db")
        self.assertEqual(text, "[channel] w created #db: the db")
        self.assertEqual(ctl, {"op": "create", "channel": "db", "topic": "the db"})
        self.assertEqual(self.err("create", "w", "", ["ui"]), "name already used in this swarm: channel #ui")
        self.assertEqual(self.err("create", "w", "", ["old"]), "name already used in this swarm: channel #old")
        self.assertEqual(self.err("create", "w", "", ["Parser"]),
                         "invalid argument: channel name \"Parser\" must be 1-24 lowercase letters, digits or '-', "
                         "starting with a letter")
        self.assertEqual(self.err("create", "w", "", ["here"]), 'invalid argument: channel name "here" is reserved')
        self.assertEqual(self.err("create", "w", "", ["db"], topic="ask @w"),
                         "invalid argument: a topic may not contain '@' or line breaks")
        self.assertEqual(self.err("create", "w", "", ["db"], topic="x" * 1025),
                         "invalid argument: topic is longer than 1024 bytes")
        self.assertEqual(self.err("create", "dead", "", ["db"]), 'member was killed: "dead"')

    def test_archive(self):
        self.assertEqual(self.op("archive", "coordinator", "", ["ui"]),
                         ("[channel] coordinator archived #ui", {"op": "archive", "channel": "ui"}))
        self.assertIsNone(self.op("archive", "w", "", ["old"]))  # already archived: no-op
        self.assertEqual(self.err("archive", "w", "", ["ui"]),
                         'only the coordinator may do this: #ui was created by "coordinator"')
        self.assertEqual(self.err("archive", "w", "", ["nope"]), "no such channel: #nope")

    def test_subscribe(self):
        text, ctl = self.op("subscribe", "w", "", ["ui"])
        self.assertEqual(text, "[channel] w subscribed to #ui")
        self.assertEqual(ctl, {"op": "subscribe", "channel": "ui", "members": ["w"], "prev": {"w": None},
                               "next": {"w": ["ui"]}})
        text, _ = self.op("subscribe", "w", "h", ["ui", "*"])
        self.assertEqual(text, "[channel] h subscribed to #ui, every channel (by w)")
        self.assertIsNone(self.op("subscribe", "coordinator", "", ["ui"]))  # holds "*"
        self.assertIsNone(self.op("subscribe", "w", "", ["main"]))
        self.assertEqual(self.err("subscribe", "w", "", ["old"]),
                         "channel is archived: #old (active channels: #main, #ui)")
        self.assertEqual(self.err("subscribe", "w", "", ["nope"]),
                         "no such channel: #nope (active channels: #main, #ui)")
        self.assertEqual(self.err("subscribe", "h", "w", ["ui"]),
                         'only the coordinator may do this: "w" was not added by "h"')
        self.assertEqual(self.err("subscribe", "w", "", []), "invalid argument: no channels to subscribe")
        self.members["w"]["channels"] = ["ui"]
        self.assertIsNone(self.op("subscribe", "w", "", ["ui"]))

    def test_unsubscribe(self):
        self.members["w"]["channels"] = ["ui", "old"]
        text, ctl = self.op("unsubscribe", "w", "", ["old"])
        self.assertEqual(text, "[channel] w unsubscribed from #old")
        self.assertEqual(ctl["next"], {"w": ["ui"]})
        self.assertEqual(self.err("unsubscribe", "w", "", ["main"]),
                         "every member is always in #main: it cannot be unsubscribed from")
        self.assertEqual(self.err("unsubscribe", "w", "", ["nope"]), "no such channel: #nope")
        self.assertEqual(self.err("unsubscribe", "coordinator", "", ["ui"]),
                         'invalid argument: "coordinator" is subscribed to every channel (*); unsubscribe it from * first')
        self.assertIsNone(self.op("unsubscribe", "h", "", ["ui"]))  # not in it: nothing changes

    def test_apply_control(self):
        B.apply_control(self.members, {"op": "subscribe", "members": ["w", "ghost"], "next": {"w": ["ui"]}})
        self.assertEqual(self.members["w"]["channels"], ["ui"])


class Validate(unittest.TestCase):
    def err(self, fn, *a):
        with self.assertRaises(ToolError) as cm:
            fn(*a)
        return str(cm.exception)

    def test_worker_names(self):
        for ok in ("parser", "w2", "2nd", "a_b", "a-b", "x" * 24):
            B.validate_worker_name(ok)
        v = B.validate_worker_name
        self.assertEqual(self.err(v, ""), "name is required")
        self.assertEqual(self.err(v, "all"), '"all" is the broadcast token: a worker named it would be woken by '
                         "every post and could never be addressed alone")
        self.assertEqual(self.err(v, "coordinator"),
                         "\"coordinator\" is the root conversation's roster name and cannot be given to a worker")
        self.assertEqual(self.err(v, "coordinator-2"), 'names starting with "coordinator-" are reserved for '
                         "coordinators; name a worker after its job")
        self.assertEqual(self.err(v, "x" * 25), f'name "{"x" * 25}" is longer than 24 characters; name a worker '
                         "after its job")
        self.assertEqual(self.err(v, "Parser"), 'name "Parser" must be lowercase letters, digits, - or _, starting '
                         "with a letter or digit, so that @Parser addresses it")
        self.assertIn("must be lowercase", self.err(v, "-x"))

    def test_post(self):
        members = {"w": {}, "k": {"killed": True}, "s": {"phase": "STOPPED"}}
        reg = {"ui": {"archived": False}, "old": {"archived": True}}
        B.validate_post(members, reg, "w", "x" * 65536, "")
        self.assertEqual(self.err(B.validate_post, members, reg, "w", "é" * 32769, ""),
                         "message too large; post a summary and write details to a file (65538 bytes, limit 65536)")
        self.assertEqual(self.err(B.validate_post, members, reg, "z", "x", ""), 'not a member of this swarm: "z"')
        self.assertEqual(self.err(B.validate_post, members, reg, "k", "x", ""), 'member was killed: "k"')
        self.assertEqual(self.err(B.validate_post, members, reg, "s", "x", ""),
                         'invalid argument: "s" is STOPPED, not running')
        self.assertEqual(self.err(B.validate_post, members, reg, "w", "x", "old"),
                         "channel is archived: #old (active channels: #main, #ui)")
        self.assertEqual(self.err(B.validate_post, members, reg, "w", "x", "", "brief"),
                         'invalid argument: kind "brief" may only be posted by AddMembers')

    def test_live_worker_cap(self):
        members = {"coordinator": {}, "a": {}, "b": {"killed": True}}
        B.check_live_worker_cap(members, 5, 0)
        self.assertEqual(self.err(B.check_live_worker_cap, members, 3, 2),
                         "live worker limit reached: cannot add 3 worker(s): limit is 2")
        self.assertEqual(self.err(B.check_live_worker_cap, members, 2, 2),
                         "live worker limit reached: cannot add 2 worker(s): swarm already has 1 live worker(s) "
                         "(limit 2); kill a finished worker to free a slot")

    def test_kill_ownership(self):
        members = {"coordinator": {}, "w": {}, "h": {"added_by": "w"}}
        B.validate_kill(members, "w", ["h"])
        self.assertEqual(self.err(B.validate_kill, members, "w", ["w"]),
                         'only the coordinator may do this: "w" was not added by "w"')


if __name__ == "__main__":
    unittest.main()
