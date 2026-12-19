"""The supervisor's engine pieces, in-process: a Codex coordinator's ParkOnStop
and `codex queue` wake (agy's pointer text), adopting turns after a restart,
an agy worker's turn (NDJSON stdin, its custom agent, tokens, a denial)."""

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/swarm/scripts"))

from apiary import adapters, supervisor  # noqa: E402
from tests.test_tools import Base  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
