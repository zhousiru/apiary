"""The on-disk format: board.jsonl and members.json as agy writes them."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/swarm/scripts"))

from apiary import board as B  # noqa: E402
from apiary import store  # noqa: E402
from apiary.errors import ToolError  # noqa: E402


class Format(unittest.TestCase):
    def test_board_line(self):
        line = store.encode_message({"channel": "ui", "text": "héllo <b>", "agent": "w", "seq": 3,
                                     "time": "2026-12-18 10:00:00", "kind": "", "request_id": "r1",
                                     "control": None})
        self.assertEqual(line, '{"seq":3,"agent":"w","text":"héllo <b>","time":"2026-12-18 10:00:00",'
                               '"request_id":"r1","channel":"ui"}')

    def test_member_order_and_omissions(self):
        row = B.new_member_row(conversation_id="c", role="worker", adder="coordinator", model="claude:opus",
                               workspace_mode="share", workspace="/w", channels=None, seq=4)
        row["harness"] = "claude"
        doc = store.encode_roster({"title": "t <x>", "members": {"w": row}, "cwd": "/"})
        self.assertIn('"title": "t \\u003cx\\u003e"', doc)
        data = json.loads(doc)
        self.assertEqual(list(data)[:2], ["title", "members"])
        w = data["members"]["w"]
        self.assertEqual(list(w), ["conversation_id", "role", "desired_state", "desired_model", "applied_model",
                                   "workspace_mode", "phase", "workspace", "wake_mode", "wait_since",
                                   "last_read_seq", "last_nudged_seq", "last_park_blocked_seq", "killed",
                                   "model", "harness"])
        self.assertEqual((w["workspace_mode"], w["workspace"]), ("share", "/w"))
        self.assertEqual((w["wake_mode"], w["last_read_seq"], w["wait_since"]), ("working", 4, 4))
        row2 = B.new_member_row(conversation_id="c", role="worker", adder="lead", model="m",
                                workspace_mode="", workspace="", channels=[], seq=1)
        w2 = json.loads(store.encode_roster({"members": {"h": row2}}))["members"]["h"]
        self.assertEqual((w2["added_by"], w2["workspace_mode"], w2["channels"]), ("lead", "inherit", []))
        self.assertNotIn("workspace", w2)

    def test_mark_killed(self):
        m = {"wake_mode": "mentions"}
        self.assertTrue(B.mark_killed(m))
        self.assertEqual((m["desired_state"], m["phase"], m["killed"], m["wake_mode"]),
                         ("KILLED", "KILLED", True, "working"))
        self.assertFalse(B.mark_killed(m))


class Swarm(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"APIARY_HOME": self.tmp.name})
        self.env.start()
        self.sw = store.Swarm.create("/tmp", {"harness": "other", "session_id": "s1", "model": "fake"}, {})

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_coordinator_row(self):
        c = self.sw.load()["members"]["coordinator"]
        self.assertEqual((c["role"], c["desired_state"], c["phase"], c["workspace_mode"], c["wake_mode"]),
                         ("coordinator", "RUNNING", "RUNNING", "inherit", "working"))
        self.assertEqual((c["conversation_id"], c["model"], c["applied_model"]), ("s1", "fake", "fake"))

    def test_request_id_dedupe(self):
        a, _ = self.sw.post("coordinator", "x", request_id="r1")
        b, _ = self.sw.post("coordinator", "x", request_id="r1")
        self.assertEqual(a["seq"], b["seq"])
        self.assertEqual(self.sw.head(), 1)

    def test_post_validates(self):
        with self.assertRaises(ToolError) as cm:
            self.sw.post("coordinator", "x", "nope")
        self.assertEqual(str(cm.exception), "no such channel: #nope (active channels: #main)")
        with self.assertRaises(ToolError):
            self.sw.post("ghost", "x")

    def test_rate_limit(self):
        with self.sw.edit() as d:
            d["rate_limit"] = {"tokens": 0.5, "t": store.now()}
        with self.assertRaises(ToolError) as cm:
            self.sw.post("coordinator", "x")
        self.assertEqual(str(cm.exception), "posting too fast; slow down and retry (limit 600 posts a minute)")
        with self.sw.edit() as d:
            d["rate_limit"] = {"tokens": 0, "t": store.now() - 1}  # refills 10/s
        self.sw.post("coordinator", "x")


if __name__ == "__main__":
    unittest.main()
