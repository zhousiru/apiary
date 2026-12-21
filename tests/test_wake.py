"""agy's wake-engine cursor rules and the evaluation of each
post at append (store.Swarm.append -> wake.evaluate)."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/swarm/scripts"))

from apiary import board as B  # noqa: E402
from apiary import store, wake  # noqa: E402


def msg(seq, agent, text, channel=None, control=None, kind=None):
    m = {"seq": seq, "agent": agent, "text": text, "time": "2026-12-18 10:00:00"}
    if channel:
        m["channel"] = channel
    if control:
        m["control"] = control
    if kind:
        m["kind"] = kind
    return m


def member(**kw):
    m = {"role": "worker", "wake_mode": "working", "wait_since": 0, "last_read_seq": 0,
         "last_nudged_seq": 0, "last_park_blocked_seq": 0, "killed": False}
    m.update(kw)
    return m


class Cursors(unittest.TestCase):
    def test_advance_only_when_caught_up(self):
        m = member(last_read_seq=4, wait_since=4, last_nudged_seq=2)
        wake.advance(m, 5)
        self.assertEqual((m["last_read_seq"], m["wait_since"], m["last_nudged_seq"]), (5, 5, 5))
        m = member(last_read_seq=3, wait_since=4)
        wake.advance(m, 6)
        self.assertEqual((m["last_read_seq"], m["wait_since"]), (3, 4))

    def test_park_floor_is_max(self):
        m = member(last_read_seq=7)
        self.assertEqual(wake.park(m, 3, "mentions"), 7)
        self.assertEqual((m["wake_mode"], m["wait_since"]), ("mentions", 7))
        self.assertEqual(wake.park(m, 9, "anything"), 9)
        self.assertEqual(m["last_read_seq"], 7)
        self.assertEqual(wake.floor(m), 9)

    def test_mark_read(self):
        m = member(last_read_seq=5)
        self.assertFalse(wake.mark_read(m, 4))
        self.assertTrue(wake.mark_read(m, 8))
        self.assertEqual(m["last_read_seq"], 8)


class MarkSeen(unittest.TestCase):
    def setUp(self):
        self.msgs = [msg(1, "a", "x"), msg(2, "b", "@w look"), msg(3, "a", "y"), msg(4, "a", "z")]

    def test_contiguous_page_advances(self):
        m = member()
        self.assertEqual(wake.mark_seen("w", m, self.msgs, [1, 2, 3], 0, 4, {}), 0)
        self.assertEqual(m["last_read_seq"], 3)

    def test_unseen_mention_holds_the_cursor(self):
        m = member()
        self.assertEqual(wake.mark_seen("w", m, self.msgs, [3, 4], 0, 4, {}), 2)
        self.assertEqual(m["last_read_seq"], 0)

    def test_harmless_gap_advances(self):
        m = member(last_read_seq=2)
        self.assertEqual(wake.mark_seen("w", m, self.msgs, [4], 0, 4, {}), 0)
        self.assertEqual(m["last_read_seq"], 4)

    def test_through_moves_over_the_rest_of_the_view(self):
        m = member(last_read_seq=2)
        self.assertEqual(wake.mark_seen("w", m, self.msgs, [3], 4, 4, {}), 0)
        self.assertEqual(m["last_read_seq"], 4)

    def test_floor_counts_wait_since(self):
        m = member(last_read_seq=0, wait_since=2)
        self.assertEqual(wake.mark_seen("w", m, self.msgs, [3, 4], 0, 4, {}), 0)
        self.assertEqual(m["last_read_seq"], 4)

    def test_nothing_shown(self):
        m = member()
        self.assertEqual(wake.mark_seen("w", m, self.msgs, [], 0, 4, {}), 0)
        self.assertEqual(m["last_read_seq"], 0)


class Evaluate(unittest.TestCase):
    def roster(self):
        return {"coordinator": member(role="coordinator", wake_mode="mentions"),
                "a": member(wake_mode="mentions"), "b": member(wake_mode="anything"),
                "c": member(wake_mode="working"), "k": member(killed=True, wake_mode="mentions"),
                "ui": member(wake_mode="anything", channels=["ui"])}

    def test_post_rings_parked_members_it_concerns(self):
        r = self.roster()
        rings = wake.evaluate(r, msg(1, "a", "@coordinator done, @c fyi"), {})
        got = {(x.name, x.nudge) for x in rings}
        self.assertEqual(got, {("coordinator", False), ("b", False), ("c", True), ("ui", False)})
        self.assertEqual(r["coordinator"]["wake_mode"], "working")
        self.assertEqual(r["b"]["wake_mode"], "working")
        self.assertEqual(r["c"]["wake_mode"], "working")
        self.assertEqual(r["a"]["last_read_seq"], 1)  # the poster follows its own post
        self.assertEqual(r["coordinator"]["last_read_seq"], 0)  # not read: it was rung
        self.assertEqual(r["k"]["wake_mode"], "mentions")

    def test_brief_and_control_wake_nobody(self):
        for m in (msg(1, "coordinator", "@a @b do it", kind="brief"),
                  msg(1, "coordinator", "[channel] x", control={"op": "create", "channel": "x"})):
            r = self.roster()
            self.assertEqual(wake.evaluate(r, m, {}), [])
            self.assertEqual(r["a"]["wake_mode"], "mentions")
            self.assertEqual(r["a"]["last_read_seq"], 1)
            self.assertEqual(r["coordinator"]["last_read_seq"], 1)

    def test_invisible_posts_advance(self):
        r = self.roster()
        reg = {"ui": {"archived": False, "created_seq": 0}}
        rings = wake.evaluate(r, msg(1, "ui", "ui stuff", channel="ui"), reg)
        self.assertEqual(rings, [])  # nobody is mentioned
        self.assertEqual(r["b"]["last_read_seq"], 1)  # b (main only) does not see it
        self.assertEqual(r["coordinator"]["last_read_seq"], 0)  # coordinator sees every channel

    def test_parked_member_wakes_only_after_wait_since(self):
        r = {"a": member(wake_mode="mentions", wait_since=5, last_read_seq=5)}
        self.assertEqual(wake.evaluate(r, msg(5, "b", "@a old"), {}), [])
        self.assertEqual(len(wake.evaluate(r, msg(6, "b", "@a new"), {})), 1)

    def test_queries(self):
        msgs = [msg(1, "b", "chatter"), msg(2, "b", "@a hey")]
        a = member(wake_mode="mentions")
        self.assertTrue(wake.called_on("a", a, msgs, 1, {}))
        self.assertFalse(wake.called_on("a", a, msgs, 2, {}))
        self.assertTrue(wake.visible_after("a", a, msgs[:1], 0, {}))
        self.assertTrue(wake.has_concerning("a", a, msgs, {}))
        self.assertEqual(a["wake_mode"], "working")


class AppendEvaluates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"APIARY_HOME": self.tmp.name})
        self.env.start()
        self.sw = store.Swarm.create("/tmp", {"harness": "other", "session_id": ""}, {})
        with self.sw.edit() as d:
            d["members"]["w"] = B.new_member_row(conversation_id="c1", role="worker", adder="coordinator",
                                                 model="fake", workspace_mode="inherit", workspace="",
                                                 channels=None, seq=0)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_own_posts_keep_the_author_caught_up(self):
        self.sw.append("coordinator", "hello")
        self.sw.append("coordinator", "again")
        c = self.sw.load()["members"]["coordinator"]
        self.assertEqual((c["last_read_seq"], c["wait_since"], c["last_nudged_seq"]), (2, 2, 2))

    def test_ring_is_recorded_on_the_row(self):
        with self.sw.edit() as d:
            wake.park(d["members"]["w"], 0, "mentions")
        _, rings = self.sw.append("coordinator", "@w go")
        self.assertEqual([r.name for r in rings], ["w"])
        w = self.sw.load()["members"]["w"]
        self.assertEqual((w["wake_mode"], w["rings"]), ("working", [1]))
        with self.sw.edit() as d:
            self.assertEqual(wake.take_rings(d["members"]["w"]), ([1], []))
        self.assertEqual(self.sw.load()["members"]["w"]["rings"], [])

    def test_seq_comes_from_the_board(self):
        self.sw.append("coordinator", "one")
        with open(self.sw.board_path, "a") as f:
            f.write("not json\n\n")
        msg2, _ = self.sw.append("coordinator", "two")
        self.assertEqual(msg2["seq"], 3)  # the unparsable line counts, the blank one does not
        self.assertNotIn("head", self.sw.load())
        with open(self.sw.board_path, "a") as f:
            f.write('{"seq":4,"agent":"x","text":"torn')  # a torn last line
        sw2 = store.Swarm(self.sw.dir)
        self.assertEqual(sw2.head(), 4)
        msg5, _ = sw2.append("coordinator", "five")
        self.assertEqual(msg5["seq"], 5)
        self.assertEqual(json.loads(self.sw.board_path.read_text().splitlines()[-1])["seq"], 5)


if __name__ == "__main__":
    unittest.main()


class TurnRules(unittest.TestCase):
    """Nudge (head hook), ParkOnStop, CheckStop, sitOutForQuota."""

    def setUp(self):
        self.msgs = [msg(1, "coordinator", "@w brief", kind="brief"), msg(2, "x", "chatter"),
                     msg(3, "x", "@w over to you")]

    def test_nudge(self):
        m = member(wake_mode="mentions")
        self.assertFalse(wake.nudge("w", m, [], 0, {}))  # head 0: only marks it working
        self.assertEqual(m["wake_mode"], "working")
        m = member(last_read_seq=1, last_nudged_seq=1)
        self.assertTrue(wake.nudge("w", m, self.msgs, 3, {}))
        self.assertEqual(m["last_nudged_seq"], 3)
        self.assertFalse(wake.nudge("w", m, self.msgs, 3, {}))  # once per head
        m = member(last_read_seq=3, last_nudged_seq=1)  # read past the last nudge: write, no nudge
        self.assertFalse(wake.nudge("w", m, self.msgs, 3, {}))
        self.assertEqual(m["last_nudged_seq"], 3)
        # keepDeferred (a user turn of a parked member): only a post that calls on it, no write otherwise
        m = member(wake_mode="mentions", last_read_seq=1, last_nudged_seq=1)
        self.assertFalse(wake.nudge("w", m, self.msgs[:2], 2, {}, keep_deferred=True))
        self.assertEqual((m["wake_mode"], m["last_nudged_seq"]), ("mentions", 1))
        self.assertTrue(wake.nudge("w", m, self.msgs, 3, {}, keep_deferred=True))
        self.assertEqual((m["wake_mode"], m["last_nudged_seq"]), ("mentions", 3))

    def test_park_on_stop_auto_parks_and_rings_once_per_head(self):
        m = member(last_read_seq=1, wait_since=1)
        self.assertEqual(wake.park_on_stop("w", m, self.msgs, 3, {}), 3)
        self.assertEqual((m["wake_mode"], m["wait_since"], m["last_park_blocked_seq"]), ("mentions", 1, 3))
        self.assertEqual(wake.park_on_stop("w", m, self.msgs, 3, {}), 0)  # already rung at this head
        m = member(last_read_seq=3, wait_since=1)  # read everything: parks at its read cursor, no ring
        self.assertEqual(wake.park_on_stop("w", m, self.msgs, 3, {}), 0)
        self.assertEqual((m["wake_mode"], m["wait_since"]), ("mentions", 3))
        m = member(last_read_seq=2, deferred_park={"mode": "anything", "since": 1})  # DeferPark restored
        self.assertEqual(wake.park_on_stop("w", m, self.msgs, 3, {}), 3)
        self.assertEqual((m["wake_mode"], m["wait_since"]), ("anything", 2))
        self.assertNotIn("deferred_park", m)
        m = member(wake_mode="anything", wait_since=1, last_read_seq=1)  # already parked
        self.assertEqual(wake.park_on_stop("w", m, self.msgs[:2], 2, {}), 2)
        self.assertEqual(m["wake_mode"], "anything")

    def test_check_stop(self):
        m = member(wake_mode="mentions", wait_since=1, last_read_seq=1)
        self.assertEqual(wake.check_stop("w", m, self.msgs, 3, {}, can_block=True),
                         "[board] new messages arrived; read_board before waiting again")
        self.assertEqual((m["wake_mode"], m["last_park_blocked_seq"]), ("working", 3))
        m = member(last_read_seq=1)
        self.assertEqual(wake.check_stop("w", m, self.msgs, 3, {}, can_block=True),
                         "[board] new messages call on you; read_board before ending your turn")
        self.assertEqual(m["wake_mode"], "working")
        self.assertEqual(wake.check_stop("w", m, self.msgs, 3, {}, can_block=True), "")  # once per head
        m = member(last_read_seq=1)  # an error end: no block, no ring, parked
        self.assertEqual(wake.check_stop("w", m, self.msgs, 3, {}, can_block=False), "")
        self.assertEqual((m["wake_mode"], m["wait_since"], m["last_park_blocked_seq"]), ("mentions", 1, 0))
        m = member(last_read_seq=1, deferred_park={"mode": "anything", "since": 1})
        self.assertEqual(wake.check_stop("w", m, self.msgs[:2], 2, {}, can_block=True),
                         "[board] new messages arrived; read_board before waiting again")

    def test_quota_hold(self):
        def paused(until):
            return member(quota_pause={"model": "claude:opus", "t": 0, "until": until})
        self.assertTrue(wake.quota_hold(paused(1000), "claude:opus", 900))
        self.assertTrue(wake.quota_hold(paused(1000), "claude:opus", 1000))  # a little past the reset
        self.assertFalse(wake.quota_hold(paused(1000), "claude:opus", 1001 + wake.quota.RESET_GRACE_S))
        self.assertFalse(wake.quota_hold(paused(1000), "claude:sonnet", 900))  # its model changed
        self.assertFalse(wake.quota_hold(member(), "claude:opus", 900))
        # a pause written before pauses had an end does not hold
        self.assertFalse(wake.quota_hold(member(quota_pause={"head": 5, "model": "claude:opus"}), "claude:opus", 900))
