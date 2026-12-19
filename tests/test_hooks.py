"""The harness hooks (scripts/hook, apiary/hooks.py): agy's head hook, wait
check and park guard for workers; the coordinator's silent-wait reminder and
park guard; the worker prompt's channels paragraph."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/swarm/scripts"))

from apiary import hooks, supervisor, texts  # noqa: E402
from tests.test_tools import Base  # noqa: E402

LATEST = ("[board] the latest message is #{h} (you have read up to #{r}). Read anything you have missed, and "
          "wait for messages when you have nothing left to do.")


class WorkerHooks(Base):
    def setUp(self):
        super().setUp()
        self.add("w")  # brief #1; w's cursors are at #1
        os.environ["SWARM_ID"] = self.sw().id  # (restored by Base's env patch)

    def step(self, harness="claude"):
        return hooks.worker_step(self.sw(), "w", harness, {"tool_name": "Bash"})

    def stop(self):
        return hooks.worker_stop(self.sw(), "w", "claude", {"stop_hook_active": False})

    def test_head_hook_after_each_step(self):
        self.assertIsNone(self.step())
        self.j("post_message", "--text", "chatter")
        self.assertEqual(self.step(), {"hookSpecificOutput": {
            "hookEventName": "PostToolUse", "additionalContext": LATEST.format(h=2, r=1)}})
        self.assertIsNone(self.step())  # once per head
        self.assertEqual(self.roster()["w"]["last_nudged_seq"], 2)

    def test_wait_check_ends_the_turn(self):
        self.text("swarm_wait", "--since", "1", member="w")
        self.assertEqual(self.roster()["w"]["wait_ended"], hooks.WAIT_PENDING)
        self.assertEqual(self.step(), {"continue": False, "stopReason": "swarm_wait ended the turn"})
        self.assertEqual(self.roster()["w"]["wait_ended"], hooks.WAIT_CONSUMED)
        self.assertIsNone(self.step())  # once

    def test_wait_check_skips_a_blocked_wait(self):
        self.j("post_message", "--text", "@w first")
        out = self.text("swarm_wait", "--since", "1", member="w")
        self.assertTrue(out.endswith("[board] new messages arrived; read_board before waiting again"))
        self.assertFalse(self.roster()["w"].get("wait_ended"))
        self.assertNotEqual((self.step() or {}).get("continue"), False)

    def test_wait_check_interrupts_codex(self):
        self.text("swarm_wait", "--since", "1", member="w")
        with mock.patch.object(hooks, "_codex_pid", return_value=4242), \
                mock.patch.object(hooks.os, "kill") as kill:
            self.assertIsNone(self.step("codex"))
        kill.assert_called_once_with(4242, hooks.signal.SIGINT)

    def test_self_model_switch_ends_the_turn_without_a_park(self):
        self.j("swarm", "model", "--model", "fake:b", member="w")
        self.assertEqual(self.step(), {"continue": False, "stopReason": "your model switch ended the turn"})
        self.assertIsNone(self.stop())
        w = self.roster()["w"]
        self.assertEqual((w["wake_mode"], w["revive"], w["self_switch"]), ("working", True, True))

    def test_stop_parks(self):
        self.assertIsNone(self.stop())
        w = self.roster()["w"]
        self.assertEqual((w["wake_mode"], w["wait_since"]), ("mentions", 1))

    def test_stop_rings_once_per_head(self):
        self.j("post_message", "--text", "@w your turn")
        self.assertEqual(self.stop(), {"decision": "block",
                                       "reason": "[swarm] new board message #2\n" + LATEST.format(h=2, r=1)})
        w = self.roster()["w"]
        self.assertEqual((w["wake_mode"], w["last_park_blocked_seq"], w["last_nudged_seq"]), ("working", 2, 2))
        self.assertIsNone(self.stop())  # ended again without reading: parked, not rung again
        self.assertEqual(self.roster()["w"]["wake_mode"], "mentions")

    def test_stop_after_wait_is_check_stop(self):
        self.text("swarm_wait", "--since", "1", member="w")
        self.step()
        with self.sw().edit() as d:  # a post that concerns it lands, but the ring is already queued
            d["members"]["w"]["wake_mode"] = "mentions"
        self.j("post_message", "--text", "@w now")
        with self.sw().edit() as d:
            d["members"]["w"]["wake_mode"] = "mentions"
            d["members"]["w"]["rings"] = []
        self.assertEqual(self.stop(), {"decision": "block",
                                       "reason": "[board] new messages arrived; read_board before waiting again"})

    def test_killed_member_is_left_alone(self):
        self.j("post_message", "--text", "@w x")
        self.j("swarm", "kill", "--name", "w")
        self.assertIsNone(self.stop())
        self.assertIsNone(self.step())

    def test_hook_entry_point_reads_env(self):
        sw = self.sw()
        self.j("post_message", "--text", "@w go")
        env = {"SWARM_DIR": str(sw.dir), "SWARM_MEMBER": "w"}
        import io
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "stdin", io.StringIO("{}")), \
                mock.patch.object(sys, "stdout", out):
            self.assertEqual(hooks.main(["stop", "--harness", "claude"]), 0)
        self.assertEqual(json.loads(out.getvalue())["decision"], "block")
        with mock.patch.dict(os.environ, {"SWARM_DIR": "/nonexistent", "SWARM_MEMBER": "w"}), \
                mock.patch.object(sys, "stdin", io.StringIO("not json")):
            self.assertEqual(hooks.main(["step"]), 0)


class AgyWorkerHooks(Base):
    """The same hooks in agy's shapes: `step` runs as a PreInvocation hook
    (injected system message / terminate), `stop` as a Stop hook (continue)."""

    def setUp(self):
        super().setUp()
        self.add("w")
        os.environ["SWARM_ID"] = self.sw().id

    def run_main(self, event, payload):
        import io
        out = io.StringIO()
        env = {"SWARM_DIR": str(self.sw().dir), "SWARM_MEMBER": "w"}
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                mock.patch.object(sys, "stdout", out):
            self.assertEqual(hooks.main([event, "--harness", "agy"]), 0)
        return json.loads(out.getvalue()) if out.getvalue() else None

    def test_agy_head_hook_is_a_system_message(self):
        self.assertIsNone(self.run_main("step", {"hookEventName": "PreInvocation", "invocationNum": 1}))
        self.j("post_message", "--text", "chatter")
        self.assertEqual(self.run_main("step", {"hookEventName": "PreInvocation", "invocationNum": 2}),
                         {"injectSteps": [{"systemMessage": {"systemMessage": LATEST.format(h=2, r=1)}}]})

    def test_agy_wait_check_terminates_before_the_next_model_call(self):
        self.text("swarm_wait", "--since", "1", member="w")
        self.assertEqual(self.run_main("step", {"hookEventName": "PreInvocation"}),
                         {"terminationBehavior": "terminate"})
        self.assertEqual(self.roster()["w"]["wait_ended"], hooks.WAIT_CONSUMED)
        # the Stop hook that follows (terminationReason TERMINAL_CUSTOM_HOOK) is CheckStop: nothing new, no block
        self.assertIsNone(self.run_main("stop", {"terminationReason": "TERMINAL_CUSTOM_HOOK"}))

    def test_agy_park_guard_continues(self):
        self.j("post_message", "--text", "@w your turn")
        self.assertEqual(self.run_main("stop", {"terminationReason": "NO_TOOL_CALL", "continuationActive": False}),
                         {"decision": "continue", "reason": "[swarm] new board message #2\n" + LATEST.format(h=2, r=1)})

    def test_agy_stop_on_an_error_is_left_to_the_supervisor(self):
        self.j("post_message", "--text", "@w your turn")
        self.assertIsNone(self.run_main("stop", {"terminationReason": "ERROR", "error": "quota"}))
        self.assertEqual(self.roster()["w"]["wake_mode"], "working")  # not parked by the hook

    def test_attached_member_gets_no_hook(self):
        self.j("post_message", "--text", "@w your turn")
        with self.sw().edit() as d:
            d["members"]["w"]["attached"] = True
        self.assertIsNone(self.run_main("stop", {"terminationReason": "NO_TOOL_CALL"}))
        self.assertIsNone(self.run_main("step", {}))


class CoordinatorHooks(Base):
    def setUp(self):
        super().setUp()
        self.add("w")
        os.environ["SWARM_ID"] = self.sw().id  # (restored by Base's env patch)
        with self.sw().edit() as d:
            d["members"]["coordinator"]["conversation_id"] = "S1"
        self.tdir = tempfile.TemporaryDirectory()
        self.transcript = Path(self.tdir.name) / "t.jsonl"

    def tearDown(self):
        self.tdir.cleanup()
        super().tearDown()

    def write_transcript(self, *entries):
        self.transcript.write_text("\n".join(json.dumps(e) for e in entries) + "\n")

    def wait_call(self):
        return {"session_id": "S1", "tool_name": "Bash", "transcript_path": str(self.transcript),
                "tool_input": {"command": "$SWARM swarm_wait --since 3", "run_in_background": True}}

    def test_an_ended_swarm_has_no_coordinator_hooks(self):
        self.assertEqual(hooks.coordinator_swarm("S1").id, self.sw().id)
        with self.sw().edit() as d:
            d["ended"] = 1
        self.assertIsNone(hooks.coordinator_swarm("S1"))
        self.assertIsNone(hooks.coordinator_stop({"session_id": "S1"}))

    def test_silent_wait_reminder_once_per_user_turn(self):
        user = {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "how is it going?"}}
        wait = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "x swarm_wait --since 3"}}]}}
        self.write_transcript(user, wait)
        self.assertEqual(hooks.coordinator_step(self.wait_call()), {"hookSpecificOutput": {
            "hookEventName": "PostToolUse", "additionalContext": texts.SILENT_WAIT_REMINDER}})
        self.assertIsNone(hooks.coordinator_step(self.wait_call()))  # already reminded for this prompt
        said = {"type": "assistant", "message": {"content": [{"type": "text", "text": "All three are working."}]}}
        self.write_transcript(dict(user, uuid="u2"), said, wait)
        self.assertIsNone(hooks.coordinator_step(self.wait_call()))
        note = {"type": "user", "uuid": "n1", "origin": {"kind": "task-notification"},
                "message": {"content": "<task-notification>...</task-notification>"}}
        self.write_transcript(note, wait)
        self.assertIsNone(hooks.coordinator_step(self.wait_call()))
        other = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}}
        self.write_transcript(dict(user, uuid="u3"), other, wait)
        self.assertIsNone(hooks.coordinator_step(self.wait_call()))

    def test_wait_detection(self):
        yes = ['"$SWARM" swarm_wait --since 3', "/x/scripts/swarm swarm_wait", 'S=/x/swarm; "$S" swarm_wait --since 1',
               "cd /r && $SWARM swarm_wait"]
        no = ["\"$SWARM\" swarm add --name e --brief - <<'B'\nPost it, then call swarm_wait --since 1.\nB",
              '"$SWARM" post_message --text "then swarm_wait here"', "grep swarm_waiter f", "echo hi"]
        for c in yes:
            self.assertTrue(hooks._is_wait(c), c)
        for c in no:
            self.assertFalse(hooks._is_wait(c), c)

    def test_unknown_session_is_ignored(self):
        self.assertIsNone(hooks.coordinator_stop({"session_id": "other"}))
        self.assertIsNone(hooks.coordinator_step({"session_id": ""}))

    def test_step_nudges_only_while_working(self):
        self.j("post_message", "--text", "@coordinator x", member="w")
        inp = {"session_id": "S1", "tool_name": "Read", "tool_input": {}}
        self.assertEqual(hooks.coordinator_step(inp)["hookSpecificOutput"]["additionalContext"],
                         LATEST.format(h=2, r=1))
        self.j("post_message", "--text", "more", member="w")
        with self.sw().edit() as d:
            d["members"]["coordinator"]["wake_mode"] = "mentions"
        self.assertIsNone(hooks.coordinator_step(inp))

    def test_stop_with_a_background_wait_hands_the_ring_to_it(self):
        self.text("swarm_wait", "--since", "1", "--no_block", "true")
        with self.sw().edit() as d:
            d["members"]["coordinator"]["wait_since"] = 1
        self.j("post_message", "--text", "@coordinator done", member="w")
        with self.sw().edit() as d:  # say the ring was taken, then the turn ends
            d["members"]["coordinator"].update({"rings": [], "wake_mode": "mentions"})
        bg = [{"id": "b1", "type": "shell", "status": "running", "command": "x swarm_wait --since 1"}]
        self.assertIsNone(hooks.coordinator_stop({"session_id": "S1", "background_tasks": bg}))
        c = self.roster()["coordinator"]
        self.assertEqual((c["rings"], c["last_park_blocked_seq"]), ([2], 2))

    def test_stop_without_a_wait(self):
        self.j("post_message", "--text", "@coordinator done", member="w")
        out = hooks.coordinator_stop({"session_id": "S1", "background_tasks": []})
        self.assertEqual(out["decision"], "block")
        self.assertTrue(out["reason"].startswith("[swarm] new board message #2\n"), out)
        # nothing to ring, a live worker, no wait running: told once per head
        self.assertEqual(hooks.coordinator_stop({"session_id": "S1"}),
                         {"decision": "block", "reason": texts.NO_WAIT_RUNNING})
        self.assertIsNone(hooks.coordinator_stop({"session_id": "S1"}))
        self.assertEqual(self.roster()["coordinator"]["wake_mode"], "mentions")


class WorkerPrompt(unittest.TestCase):
    def test_channels_paragraph(self):
        self.assertEqual(texts.worker_channels_paragraph(None), "")
        self.assertEqual(texts.worker_channels_paragraph(["main"]), "")
        self.assertEqual(texts.worker_channels_paragraph(["*", "ui"]), "")
        self.assertEqual(texts.worker_channels_paragraph(["parser", "main", "lexer", "parser"]), (
            "\nChannels:\n\nThe board is split into channels, one per work area. You are in #parser, #lexer and\n"
            "#main; you see their posts, and any post that names you. Post your area's work\n"
            "in #parser (post_message's default); use #main (post_message{channel:\"main\"})\n"
            "only for what the whole swarm needs: results, decisions, asks of other areas.\n"
            "@name reaches anyone, whatever channel it is posted in. read_board{channel}\n"
            "reads another channel when you need it.\n"))

    def test_system_prompt(self):
        class SW:
            id = "s1"
            dir = Path("/tmp/s1")
        text = supervisor.system_prompt(SW(), "w", {"channels": ["ui"]})
        self.assertIn(texts.worker_channels_paragraph(["ui"]) + "</swarm_worker>", text)
        self.assertNotIn("If a command or path is refused", text)  # the "sizing" variant's extra
        self.assertNotIn("{{", supervisor.system_prompt(SW(), "w", {"channels": []}))


if __name__ == "__main__":
    unittest.main()
