"""Quota signals (Claude rate_limit_event, Codex rollout rate_limits, agy's
`agy usage`) and agy's quota rules over them; the worker spec each adapter
builds (tools, MCP servers, skills, hooks); agy's stream-json output (real
captured runs in tests/fixtures/agy_*)."""

import json
import os
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/swarm/scripts"))

from apiary import adapters, quota, texts  # noqa: E402

NOW = 1_800_000_000
FIX = Path(__file__).resolve().parent / "fixtures"


def claude_info(five=0.17, week=0.6, status="allowed", overage="rejected", using=False, extra=None):
    uw = {"five_hour": {"utilization": five, "resetsAt": NOW + 3600, "status": status},
          "seven_day": {"utilization": week, "resetsAt": NOW + 86400, "status": "allowed"}}
    uw.update(extra or {})
    return {"status": status, "resetsAt": NOW + 3600, "rateLimitType": "five_hour", "overageStatus": overage,
            "isUsingOverage": using, "unifiedWindows": uw}


CODEX_RL = {"limit_id": "codex", "primary": {"used_percent": 12.0, "window_minutes": 300, "resets_at": NOW + 600},
            "secondary": {"used_percent": 100.0, "window_minutes": 10080, "resets_at": NOW + 7200},
            "credits": {"has_credits": True, "unlimited": False, "balance": "120.5"}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"APIARY_HOME": str(self.root / "state"),
                                                "CODEX_HOME": str(self.root / "codex"),
                                                "CLAUDE_CONFIG_DIR": str(self.root / "claude")})
        self.env.start()
        quota._refreshed.clear()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()


class Quota(Base):
    def test_claude_windows_and_binding_window(self):
        quota.record("claude", quota.from_claude(claude_info(five=0.85)))
        q = quota.lookup(None, "claude:opus", now=NOW)
        self.assertAlmostEqual(q.remaining, 0.15)
        self.assertEqual(q.resets_at, NOW + 3600)
        self.assertFalse(q.credits)
        self.assertTrue(quota.is_low(q, now=NOW))
        self.assertEqual(quota.format_remaining(q), "15%")
        self.assertEqual(quota.format_resets(q), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 3600)))
        # a window whose reset has passed is stale and dropped
        q = quota.lookup(None, "claude:opus", now=NOW + 4000)
        self.assertAlmostEqual(q.remaining, 0.4)
        self.assertIsNone(quota.lookup(None, "claude:opus", now=NOW + 90000))

    def test_family_window_applies_to_its_models_only(self):
        quota.record("claude", quota.from_claude(claude_info(
            five=0.1, extra={"seven_day_opus": {"utilization": 0.97, "resetsAt": NOW + 5000}})))
        self.assertAlmostEqual(quota.lookup(None, "claude:opus", now=NOW).remaining, 0.03)
        self.assertAlmostEqual(quota.lookup(None, "claude:claude-opus-5-5", now=NOW).remaining, 0.03)
        self.assertAlmostEqual(quota.lookup(None, "claude:haiku", now=NOW).remaining, 0.4)

    def test_rejected_and_overage_as_credits(self):
        rec = quota.from_claude(claude_info(five=1.0, status="rejected"))
        self.assertTrue(quota.exhausted_record(rec, now=NOW))
        quota.record("claude", rec)
        q = quota.lookup(None, "claude:sonnet", now=NOW)
        self.assertEqual(q.remaining, 0.0)
        self.assertTrue(quota.exhausted(q, now=NOW))
        rec = quota.from_claude(claude_info(five=1.0, status="rejected", overage="allowed", using=True))
        self.assertTrue(rec["credits"])
        self.assertFalse(quota.exhausted_record(rec, now=NOW))

    def test_codex_rate_limits_and_credits(self):
        rec = quota.from_codex(CODEX_RL)
        self.assertEqual([w["remaining"] for w in rec["windows"]], [0.88, 0.0])
        self.assertTrue(rec["credits"])
        self.assertFalse(quota.exhausted_record(rec, now=NOW))
        quota.record("codex", rec)
        with mock.patch.dict(os.environ, {"APIARY_NO_QUOTA_REFRESH": "1"}):
            q = quota.lookup(None, "codex:gpt-6-luna", now=NOW)
        self.assertEqual((q.remaining, q.credits), (0.0, True))
        no_credits = dict(CODEX_RL, credits={"has_credits": False, "unlimited": False, "balance": "0"})
        self.assertTrue(quota.exhausted_record(quota.from_codex(no_credits), now=NOW))

    def test_codex_refresh_reads_the_newest_rollout(self):
        day = self.root / "codex" / "sessions" / "2026" / "12" / "19"
        day.mkdir(parents=True)
        (day / "rollout-x-abc.jsonl").write_text(
            json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": CODEX_RL}}) + "\n")
        q = quota.lookup(None, "codex:gpt-6-luna", now=NOW)
        self.assertEqual(q.remaining, 0.0)
        self.assertIn("codex", json.loads((self.root / "state" / "quota.json").read_text()))

    def test_numbers_are_as_old_as_their_report(self):
        # a long turn read last reports numbers from before another turn's rejection
        quota.record("claude", quota.from_claude(claude_info(five=1.0, status="rejected"), t=NOW))
        quota.record("claude", quota.from_claude(claude_info(five=0.99), t=NOW - 60))
        self.assertEqual(quota.lookup(None, "claude:opus", now=NOW).remaining, 0.0)
        day = self.root / "codex" / "sessions" / "2026" / "12" / "19"
        day.mkdir(parents=True)
        line = {"timestamp": "2026-12-18T17:17:24.500Z", "payload": {"type": "token_count", "rate_limits": CODEX_RL}}
        (day / "rollout-x-abc.jsonl").write_text(json.dumps(line) + "\n")
        quota.lookup(None, "codex:gpt-6-luna", now=NOW)
        self.assertEqual(quota.load()["codex"]["t"], 1797614244.5)

    def test_pause_ends(self):
        def end(rec, error="", model="claude:opus"):
            p = quota.pause(model, rec, error, now=NOW)
            return p["until"] - NOW, bool(p.get("probe"))
        both = quota.from_claude(claude_info(five=1.0, week=1.0, status="rejected"))
        self.assertEqual(end(quota.from_claude(claude_info(five=1.0, status="rejected"))), (3600, False))
        self.assertEqual(end(both), (86400, False))  # every used-up window has to reset
        self.assertEqual(end(quota.from_codex(CODEX_RL), model="codex:gpt-6-luna"), (7200, False))
        agy = "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h30m18s."
        self.assertEqual(end(None, agy, "agy:gemini-4-neon-high"), (9018, False))
        self.assertEqual(end(None, "You've hit your usage limit."), (quota.PROBE_S, True))

    def test_a_newer_report_lifts_a_pause(self):
        rejected = quota.from_claude(claude_info(five=1.0, status="rejected"), t=NOW)
        p = quota.pause("claude:opus", rejected, "", now=NOW)
        quota.record("claude", rejected)
        self.assertFalse(quota.lifted(p, NOW + 1))
        quota.record("claude", quota.from_claude(claude_info(five=1.0, status="rejected", overage="allowed"),
                                                 t=NOW + 2))
        self.assertFalse(quota.lifted(p, NOW + 3))  # credits said to pay did not
        quota.record("claude", quota.from_claude(claude_info(five=0.0), t=NOW + 4))
        self.assertTrue(quota.lifted(p, NOW + 5))
        self.assertFalse(quota.lifted(quota.pause("claude:opus", None, "", now=NOW), NOW + 5))

    def test_reserve(self):
        data = {"members": {"coordinator": {"harness": "claude"}}}
        lines = quota.reserve_lines(data, "claude")
        self.assertEqual(lines, [0.05, 0.02])
        self.assertIsNone(quota.reserve_lines(data, "codex"))  # not the coordinator's plan
        data["reserve"] = {"percent": 0.0, "weekly": 0.0, "harnesses": ["codex"]}
        self.assertIsNone(quota.reserve_lines(data, "codex"))  # off
        data["reserve"] = {"harnesses": ["agy"]}
        self.assertEqual(quota.reserve_lines(data, "agy"), [0.1, 0.02])

        def hit(harness, rec, model="opus"):
            (self.root / "state" / "quota.json").unlink(missing_ok=True)
            quota.record(harness, rec)
            p = quota.reserve_pause(f"{harness}:{model}", lines, now=NOW)
            return p and (p["until"] - NOW, p["weekly"])
        self.assertIsNone(hit("claude", quota.from_claude(claude_info(five=0.94, week=0.97))))
        self.assertEqual(hit("claude", quota.from_claude(claude_info(five=0.95))), (3600, False))
        self.assertEqual(hit("claude", quota.from_claude(claude_info(five=0.99, week=0.98))), (86400, True))
        self.assertIsNone(hit("claude", quota.from_claude(claude_info(five=0.99, overage="allowed"))))  # credits pay
        broke = dict(CODEX_RL, credits=None)
        self.assertEqual(hit("codex", quota.from_codex(broke), "gpt-6-luna"), (7200, True))
        self.assertEqual([quota.is_weekly(x) for x in ("Gemini Models: Weekly Limit Remaining",
                                                       "Gemini Models: Five Hour Limit Remaining",
                                                       "seven_day_opus", "primary (300 min)")],
                         [True, False, True, False])

    def test_burn_margin(self):
        self.assertEqual(quota.burn_margin([]), 0.0)
        self.assertEqual(quota.burn_margin([(NOW, 0.3), (NOW + 30, 0.2)]), 0.0)  # too short to tell
        # 18:52-18:56 of swarm 32762754, six workers: 22% to 4% left in 220 s, so it stops at 15% left
        self.assertAlmostEqual(quota.burn_margin([(NOW, 0.22), (NOW + 220, 0.04)]), 0.098, places=3)
        self.assertEqual(quota.burn_margin([(NOW, 0.5), (NOW + 60, 0.3)]), 0.15)  # at most
        self.assertAlmostEqual(quota.burn_margin([(NOW, 0.5), (NOW + 120, 0.44)]), 0.06)
        self.assertEqual(quota.burn_margin([(NOW, 0.4), (NOW + 120, 0.5)]), 0.0)
        s = []
        for x in ((NOW, 0.30, 9e3), (NOW + 30, 0.25, 9e3), (NOW + 40, 0.29, 9e3),  # a late report
                  (NOW + 20, 0.1, 9e3), (NOW + 100, 0.22, 9e3), (NOW + 160, 0.2, 9e3)):
            quota.track_burn(s, x)
        self.assertEqual(s, [(NOW + 40, 0.25, 9e3), (NOW + 100, 0.22, 9e3), (NOW + 160, 0.2, 9e3)])
        quota.track_burn(s, (NOW + 170, 0.97, 27e3))  # the reset
        self.assertEqual(s, [(NOW + 170, 0.97, 27e3)])
        self.assertEqual(quota.raised([0.05, 0.02], 0.06), [0.11, 0.02])
        self.assertEqual(quota.raised([0.0, 0.02], 0.06), [0.0, 0.02])  # off stays off
        self.assertIsNone(quota.raised(None, 0.06))

    def test_other_plans(self):
        quota.record("claude", quota.from_claude(claude_info(five=0.4, week=0.2)))
        quota.record("codex", quota.from_codex(dict(CODEX_RL, credits=None)))
        quota.record("agy", {"t": time.time(), "windows": [
            {"name": "Weekly", "remaining": 0.3, "resets_at": time.time() + 9000, "models": ["g-a"]},
            {"name": "Weekly", "remaining": 0.05, "resets_at": time.time() + 9000, "models": ["g-b"]}]})
        self.assertEqual(quota.other_plans("codex"), {"claude": 0.6, "agy": 0.3})
        self.assertEqual(quota.other_plans("claude"), {"agy": 0.3})  # codex is out

    def test_running_turns_report_quota(self):
        log = self.root / "t.log"
        log.write_text("\n".join(json.dumps(x, separators=(",", ":")) for x in (
            {"type": "rate_limit_event", "rate_limit_info": claude_info(five=0.5), "written_at": "2026-12-21T09:00:00Z"},
            {"type": "rate_limit_event", "rate_limit_info": claude_info(five=0.96),
             "written_at": "2026-12-21T09:02:00Z"},
            {"type": "user"})) + '\n{"type":"rate_limit_event","cut')
        rec = adapters.ClaudeAdapter().live_quota(log, "")
        self.assertEqual((rec["t"], round(rec["windows"][0]["remaining"], 2)), (1797843720.0, 0.04))
        day = self.root / "codex" / "sessions" / "2026" / "12" / "19"
        day.mkdir(parents=True)
        (day / "rollout-2026-T7.jsonl").write_text(json.dumps(
            {"timestamp": "2026-12-21T09:02:00Z", "payload": {"rate_limits": CODEX_RL}}) + "\n")
        log.write_text(json.dumps({"type": "thread.started", "thread_id": "T7"}) + "\n")
        adapters._rollout_cache.clear()
        self.assertEqual(adapters.CodexAdapter().live_quota(log, "")["t"], 1797843720.0)

    def test_low_warning_text(self):
        quota.record("claude", quota.from_claude(claude_info(five=0.86)))
        with mock.patch.object(quota.time, "time", return_value=NOW):
            line = quota.low_warning(None, "claude:opus")
        resets = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 3600))
        self.assertEqual(line, f"[quota] model claude:opus is low on quota (14% remaining, resets at {resets}) — "
                               'check swarm{action:"models"} or switch models with swarm{action:"model"}.')
        self.assertEqual(texts.quota_low("m", "5%", ""), '[quota] model m is low on quota (5% remaining) — check '
                         'swarm{action:"models"} or switch models with swarm{action:"model"}.')
        quota.record("claude", quota.from_claude(claude_info(five=0.95, overage="allowed")))
        with mock.patch.object(quota.time, "time", return_value=NOW):
            self.assertEqual(quota.low_warning(None, "claude:opus"), "")  # credits pay: no warning


class ClaudeSpec(Base):
    def argv(self, **kw):
        a = dict(kind="start", conv="c1", fork_src="", model="haiku", system="SYS", writable=["/sw"],
                 permissions="bypass", hook="python3 /x/hook", cwd=str(self.root))
        a.update(kw)
        return adapters.ClaudeAdapter().argv(**a)

    def test_worker_spec_and_hooks(self):
        a = self.argv()
        self.assertEqual(a[a.index("--disallowedTools") + 1],
                         "Agent,Task,SendMessage,ListAgents,Workflow,AskUserQuestion,Skill(swarm)")
        self.assertIn("--strict-mcp-config", a)
        self.assertNotIn("--mcp-config", a)
        st = json.loads(a[a.index("--settings") + 1])
        self.assertEqual(st["hooks"]["PostToolUse"][0]["hooks"][0],
                         {"type": "command", "command": "python3 /x/hook step --harness claude"})
        self.assertEqual(st["hooks"]["Stop"][0]["hooks"][0]["command"], "python3 /x/hook stop --harness claude")

    def test_effort(self):
        a = self.argv(effort="xhigh")
        self.assertEqual(a[a.index("--effort") + 1], "xhigh")
        self.assertNotIn("--effort", self.argv())

    def test_browser_mcp_servers_only(self):
        (self.root / "claude").mkdir()
        (self.root / "claude" / ".claude.json").write_text(json.dumps({"mcpServers": {
            "chrome-devtools": {"command": "npx", "args": ["chrome-devtools-mcp"]},
            "linear": {"url": "https://x"}}}))
        a = self.argv()
        self.assertEqual(json.loads(a[a.index("--mcp-config") + 1]),
                         {"mcpServers": {"chrome-devtools": {"command": "npx", "args": ["chrome-devtools-mcp"]}}})
        a = self.argv(mcp="all")
        self.assertNotIn("--strict-mcp-config", a)
        # the setting is the member's (add --mcp), not the environment's
        with mock.patch.dict(os.environ, {"APIARY_WORKER_MCP": "all"}):
            self.assertIn("--strict-mcp-config", self.argv())
        a = self.argv(mcp="none")
        self.assertIn("--strict-mcp-config", a)
        self.assertNotIn("--mcp-config", a)

    def test_parse_quota_signals(self):
        log = self.root / "t.log"

        def parse(*events):
            log.write_text("\n".join(json.dumps(e) for e in events) + "\n")
            return adapters.ClaudeAdapter().parse(log)

        fail = {"type": "result", "subtype": "success", "is_error": True, "result": "API Error: 429 rate limit"}
        res = parse({"type": "rate_limit_event", "rate_limit_info": claude_info(five=1.0, status="rejected")}, fail)
        self.assertTrue(res["quota"])
        self.assertEqual(res["rate_limit"]["status"], "rejected")
        # a 429 with the plan still allowed is a transient error, not quota
        res = parse({"type": "rate_limit_event", "rate_limit_info": claude_info()}, fail)
        self.assertFalse(res["quota"])
        res = parse(fail)  # no structured signal: "rate limit" alone is not quota
        self.assertFalse(res["quota"])
        for text in ("You've hit your usage limit", "You've hit your 5-hour limit · resets 6pm (Asia/Singapore)",
                     "You've hit your monthly spend limit"):
            self.assertTrue(parse({"type": "result", "is_error": True, "result": text})["quota"], text)
        # the harness's own verdict, with overage claimed to pay
        res = parse({"type": "rate_limit_event", "written_at": "2026-12-21T09:06:52.500Z",
                     "rate_limit_info": claude_info(five=1.0, status="rejected", overage="allowed")},
                    {"type": "assistant", "error": "rate_limit", "api_error": "usage_limit_reached"}, fail)
        self.assertTrue(res["quota"])
        self.assertEqual(res["rate_limit_t"], 1797844012.5)


class CodexSpec(Base):
    def setUp(self):
        super().setUp()
        (self.root / "codex").mkdir()
        (self.root / "codex" / "config.toml").write_text(
            '[mcp_servers.home-assistant]\ncommand = "x"\n[mcp_servers.playwright]\ncommand = "y"\n'
            '[mcp_servers."odd.name"]\ncommand = "z"\n')

    def test_worker_spec_and_hooks(self):
        a = adapters.CodexAdapter().argv(kind="resume", conv="T1", fork_src="", model="gpt-6-luna", system="SYS",
                                         writable=["/sw"], permissions="auto", hook="python3 /x/hook")
        self.assertEqual(a[:4], ["codex", "exec", "resume", "T1"])  # the thread keeps --no-subagents
        self.assertNotIn("--no-subagents", a)
        start = adapters.CodexAdapter().argv(kind="start", conv="", fork_src="", model="", system="S",
                                             writable=[], permissions="bypass", hook="")
        self.assertEqual(start[:3], ["codex", "exec", "--no-subagents"])
        self.assertNotIn("--dangerously-bypass-hook-trust", start)
        fork = adapters.CodexAdapter().argv(kind="fork", conv="", fork_src="T0", model="", system="S",
                                            writable=[], permissions="bypass", hook="")
        self.assertEqual(fork[:6], ["codex", "exec", "fork", "T0", "-c", "features.multi_agent=false"])
        cs = [a[i + 1] for i, x in enumerate(a) if x == "-c"]
        self.assertIn("tools.experimental_request_user_input.enabled=false", cs)
        self.assertIn('skills.config=[{name="swarm",enabled=false}]', cs)
        self.assertIn("mcp_servers.home-assistant.enabled=false", cs)
        self.assertIn('mcp_servers."odd.name".enabled=false', cs)
        self.assertNotIn("mcp_servers.playwright.enabled=false", cs)
        self.assertEqual(a[a.index("--disable") + 1], "apps")
        self.assertIn("--dangerously-bypass-hook-trust", a)
        hooks = {}
        for c in cs:
            if c.startswith("hooks."):
                hooks.update(tomllib.loads(c.replace("hooks.", "", 1)))
        self.assertEqual(hooks["PostToolUse"][0]["hooks"][0]["command"], "python3 /x/hook step --harness codex")
        self.assertEqual(hooks["Stop"][0]["hooks"][0]["command"], "python3 /x/hook stop --harness codex")
        for c in cs:  # every override is valid TOML
            tomllib.loads(c)

    def test_effort(self):
        def cs(**kw):
            a = adapters.CodexAdapter().argv(kind="resume", conv="T1", fork_src="", model="gpt-6-luna", system="S",
                                             writable=[], permissions="auto", hook="", **kw)
            return [a[i + 1] for i, x in enumerate(a) if x == "-c"]
        self.assertIn('model_reasoning_effort="high"', cs(effort="high"))
        self.assertFalse([c for c in cs() if c.startswith("model_reasoning_effort")])

    def test_member_mcp(self):
        def cs(mcp):
            a = adapters.CodexAdapter().argv(kind="start", conv="", fork_src="", model="", system="S",
                                             writable=[], permissions="auto", hook="", mcp=mcp)
            return a, [a[i + 1] for i, x in enumerate(a) if x == "-c"]
        a, c = cs("all")
        self.assertNotIn("--disable", a)
        self.assertFalse([x for x in c if x.startswith("mcp_servers.")])
        a, c = cs("none")
        self.assertIn("mcp_servers.playwright.enabled=false", c)
        self.assertIn("mcp_servers.home-assistant.enabled=false", c)

    def test_parse_quota_from_the_rollout(self):
        day = self.root / "codex" / "sessions" / "2026" / "12" / "19"
        day.mkdir(parents=True)
        rl = dict(CODEX_RL, credits={"has_credits": False, "unlimited": False, "balance": "0"},
                  secondary=dict(CODEX_RL["secondary"], resets_at=time.time() + 3600))
        (day / "rollout-2026-T9.jsonl").write_text(
            json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": rl}}) + "\n")
        log = self.root / "t.log"
        log.write_text(json.dumps({"type": "thread.started", "thread_id": "T9"}) + "\n" +
                       json.dumps({"type": "turn.failed", "error": {"message": "stream error"}}) + "\n")
        adapters._rollout_cache.clear()
        res = adapters.CodexAdapter().parse(log)
        self.assertEqual(res["rate_limits"]["secondary"]["used_percent"], 100.0)
        self.assertTrue(res["quota"])
        rl["credits"] = {"has_credits": True, "balance": "5"}
        (day / "rollout-2026-T9.jsonl").write_text(
            json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": rl}}) + "\n")
        self.assertFalse(adapters.CodexAdapter().parse(log)["quota"])
        # credits left, but the harness stopped on the limit all the same
        log.write_text(log.read_text().replace("stream error", "You've hit your usage limit."))
        self.assertTrue(adapters.CodexAdapter().parse(log)["quota"])


class AgySpec(Base):
    def setUp(self):
        super().setUp()
        self.swd = self.root / "sw"
        self.swd.mkdir()
        self.ad = adapters.AgyAdapter()
        self.ad._catalog = adapters.parse_agy_models((FIX / "agy_models.txt").read_text())

    def argv(self, **kw):
        a = dict(kind="start", conv="", fork_src="", model="gemini-4-neon-high", system="SYS PROMPT",
                 writable=[str(self.swd)], permissions="auto", hook="python3 /x/hook", cwd=str(self.root),
                 member="w", swarm_dir=str(self.swd))
        a.update(kw)
        with mock.patch.object(adapters, "_agy_sandbox_ok", return_value=True):
            return self.ad.argv(**a)

    def agent(self, member="w"):
        return (self.swd / "agy" / ".agents" / "agents" / f"apiary-{member}.md").read_text()

    def test_start_argv_and_custom_agent(self):
        a = self.argv()
        self.assertEqual(a[:7], ["agy", "--no-server", "--input-format", "stream-json", "--output-format",
                                 "stream-json", "--disable-slash-commands"])
        self.assertEqual(a[a.index("--agent") + 1], "apiary-w")
        self.assertEqual(a[a.index("--add-dir") + 1], str(self.swd / "agy"))
        self.assertEqual(a[a.index("--model") + 1], "gemini-4-neon-high")
        text = self.agent()
        fm, body = text.split("\n---\n", 1)
        self.assertIn("name: apiary-w", fm)
        self.assertIn('tools: ["read_file", "edit_file", "write_file", "run_command", "manage_task", "search_web"]',
                      fm)
        for line in ("mainAgent: true", "subagent: false", "inheritScopes: repo_and_org", "inheritMcp: false"):
            self.assertIn(line, fm)
        self.assertTrue(body.startswith(adapters.AGY_NATIVE_SWARM_NOTE))
        self.assertTrue(body.rstrip().endswith("SYS PROMPT"))
        hp = self.swd / "agy" / "hooks" / "w.json"
        self.assertIn(f'hooks: ["{hp}"]', fm)
        spec = json.loads(hp.read_text())["apiary-swarm"]
        self.assertEqual(spec["PreInvocation"][0]["command"], "python3 /x/hook step --harness agy")
        self.assertEqual(spec["Stop"][0]["command"], "python3 /x/hook stop --harness agy")
        self.assertFalse((self.swd / "agy" / ".agents" / "hooks.json").exists())  # would run for every member

    def test_auto_is_the_sandbox_with_the_board_writable(self):
        a = self.argv()
        self.assertIn("--sandbox", a)
        self.assertEqual(a[a.index("--mode") + 1], "accept-edits")
        self.assertNotIn("--dangerously-skip-permissions", a)
        st = json.loads(a[a.index("--settings") + 1])
        self.assertEqual(st["toolPermission"], "proceed-in-sandbox")
        self.assertIn(f"write_file({self.swd})", st["permissions"]["allow"])
        skill = Path(adapters.__file__).resolve().parents[2]
        self.assertIn(f"read_file({skill})", st["permissions"]["allow"])

    def test_bypass_and_no_sandbox(self):
        a = self.argv(permissions="bypass")
        self.assertIn("--dangerously-skip-permissions", a)
        self.assertNotIn("--sandbox", a)
        with mock.patch.object(adapters, "_agy_sandbox_ok", return_value=False):
            self.assertIn("--dangerously-skip-permissions", self.ad.permission_args("auto", []))
            self.assertIn("unsandboxed", self.ad.sandbox_note("auto"))
        self.assertEqual(self.ad.sandbox_note("bypass"), "")

    def test_resume_keeps_the_conversation_agent(self):
        a = self.argv(kind="resume", conv="C1", model="")
        self.assertEqual(a[a.index("--conversation") + 1], "C1")
        self.assertNotIn("--agent", a)
        self.assertNotIn("--model", a)
        self.assertIn("--add-dir", a)
        self.assertEqual(self.ad.interactive_argv("C1", "/w"), ["agy", "--conversation", "C1"])

    def test_mcp_all_and_no_hooks(self):
        self.argv(hook="", mcp="all")
        fm = self.agent().split("\n---\n", 1)[0]
        self.assertIn("inheritScopes: all", fm)
        self.assertNotIn("inheritMcp", fm)
        self.assertNotIn("hooks:", fm)

    def test_bin_override_and_stdin(self):
        with mock.patch.dict(os.environ, {"APIARY_AGY_BIN": "/opt/agy"}):
            self.assertEqual(self.argv()[0], "/opt/agy")
        line = self.ad.stdin_text("You have just started.\n\nbrief")
        self.assertEqual(json.loads(line), {"event": "user", "message": {"content": "You have just started.\n\nbrief"}})
        self.assertTrue(line.endswith("\n") and line.count("\n") == 1)

    def parse(self, name=None, text=None):
        log = self.root / "t.log"
        log.write_text(text if text is not None else (FIX / name).read_text())
        with mock.patch.dict(os.environ, {"APIARY_NO_QUOTA_REFRESH": "1"}):
            return self.ad.parse(log)

    def test_parse_real_runs(self):
        res = self.parse("agy_hooks_ok.jsonl")  # PreInvocation system message + Stop continue in one run
        self.assertEqual(res["session_id"], "cc04518e-0306-48f2-a732-6a2afa4bc825")
        self.assertEqual((res["error"], res["quota"]), ("", False))
        self.assertIn("FALCON", res["result"])
        self.assertEqual(res["tokens"], 8706)
        res = self.parse("agy_wait_terminated.jsonl")  # PreInvocation terminate after swarm_wait
        self.assertEqual((res["error"], res["result"]), ("", ""))
        self.assertTrue(res["session_id"])
        res = self.parse("agy_denied.jsonl")  # headless denial of write_file outside the workspace
        self.assertEqual((res["error"], res["denied"]), ("", ["write_file"]))
        res = self.parse("agy_error.jsonl")
        self.assertIn('unknown agent "no-such-agent"', res["error"])
        self.assertEqual((res["session_id"], res["quota"]), ("", False))

    def test_parse_quota_failures(self):
        def result(err):
            return json.dumps({"event": "result", "result": {"conversation_id": "C", "status": "ERROR",
                                                             "response": "", "error": err, "finished_reason": "error",
                                                             "usage": {"total_tokens": 0}}}) + "\n"
        q = 'AGY_ERROR: {"short_error":"You have exhausted your quota on this model.","status":"RESOURCE_EXHAUSTED"}\n'
        self.assertTrue(self.parse(text=q + result("You have exhausted your quota on this model."))["quota"])
        self.assertTrue(self.parse(text=result("Your AI credits balance is too low to continue."))["quota"])
        cap = 'AGY_ERROR: {"short_error":"model overloaded","status":"RESOURCE_EXHAUSTED","code":"MODEL_CAPACITY_EXHAUSTED"}\n'
        self.assertFalse(self.parse(text=cap + result("model overloaded"))["quota"])  # capacity, not quota
        self.assertFalse(self.parse(text=result("stream error"))["quota"])
        # a failure reads the account's numbers again
        log = self.root / "t.log"
        log.write_text(result("stream error"))
        with mock.patch.object(self.ad, "usage_record", return_value={"t": 1, "windows": []}) as ur:
            self.assertEqual(self.ad.parse(log)["agy_usage"], {"t": 1, "windows": []})
        ur.assert_called_once()

    def test_models_from_agy_models(self):
        names = [x["model"] for x in self.ad.models()]
        self.assertEqual(names, ["agy:gemini-4-neon-high", "agy:gemini-4-carbon-high", "agy:gemini-4-hydrogen-high"])
        every = self.ad.models(True)
        self.assertEqual(len(every), 23)
        self.assertIn({"model": "agy:claude-sonnet-5-5-high", "display_name": "Claude Sonnet 5.5 (High)",
                       "notes": ""}, every)
        self.assertEqual(adapters.parse_model_spec("gemini-4-neon-low", "claude"), ("agy", "gemini-4-neon-low"))

    def test_quota_from_agy_usage(self):
        data = json.loads((FIX / "agy_usage.json").read_text())
        rec = quota.from_agy(data, self.ad._catalog)
        gem = [w for w in rec["windows"] if w["name"].startswith("Gemini")]
        self.assertEqual(len(gem), 2)
        self.assertIn("gemini-pro-orchestrator", gem[0]["models"])
        self.assertNotIn("claude-opus-5-5-high", gem[0]["models"])
        quota.record("agy", rec)
        now = rec["windows"][1]["resets_at"] - 60  # before both Gemini resets
        with mock.patch.dict(os.environ, {"APIARY_NO_QUOTA_REFRESH": "1"}):
            q = quota.lookup(None, "agy:gemini-4-neon-high", now=now)
            self.assertAlmostEqual(q.remaining, data["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"])
            self.assertEqual(quota.lookup(None, "agy:claude-opus-5-5-high", now=now).remaining, 1.0)
        # without a catalog, a group applies to the models its name names
        bare = quota.from_agy(data, None)
        self.assertEqual(bare["windows"][2]["prefixes"], ["claude", "gpt"])
        self.assertTrue(quota._applies(bare["windows"][2], "claude-opus-5-5-high"))
        self.assertFalse(quota._applies(bare["windows"][2], "gemini-4-neon-high"))
        # an exhausted bucket with a reset ahead refuses the model
        data["command"]["data"]["groups"][0]["buckets"][1]["remaining_fraction"] = 0
        quota.record("agy", dict(quota.from_agy(data, self.ad._catalog), t=time.time() + 1))
        with mock.patch.dict(os.environ, {"APIARY_NO_QUOTA_REFRESH": "1"}):
            self.assertTrue(quota.exhausted(quota.lookup(None, "agy:gemini-4-neon-high", now=now), now=now))

    def test_quota_and_suggestions_survive_renamed_display_names(self):
        # agy renamed "Gemini 4 Neon" to "Gemini Neon": a cached catalog and a fresh usage
        # (or the other way round) must still put every Gemini model in the Gemini windows
        data = json.loads((FIX / "agy_usage.json").read_text())
        renamed_data = json.loads(json.dumps(data).replace("Gemini 4 ", "Gemini "))
        renamed_cat = [(s, d.replace("Gemini 4 ", "Gemini ")) for s, d in self.ad._catalog]
        for d, cat in ((renamed_data, self.ad._catalog), (data, renamed_cat), (renamed_data, renamed_cat)):
            gem = [w for w in quota.from_agy(d, cat)["windows"] if w["name"].startswith("Gemini")][0]
            for slug in ("gemini-4-neon-high", "gemini-4-carbon-low", "gemini-4-hydrogen-xhigh"):
                self.assertIn(slug, gem["models"])
            self.assertNotIn("claude-opus-5-5-high", gem["models"])
        self.ad._catalog = renamed_cat
        self.assertEqual([x["model"] for x in self.ad.models()],
                         ["agy:gemini-4-neon-high", "agy:gemini-4-carbon-high", "agy:gemini-4-hydrogen-high"])
        self.assertEqual(adapters.agy_effort_slug("gemini-4-neon-high", "low"), "gemini-4-neon-low")
        self.assertEqual(adapters.agy_family("gemini-pro-orchestrator-neon"), "")

    def test_agy_refresh_at_most_every_few_minutes(self):
        with mock.patch.dict(adapters.ADAPTERS, {"agy": self.ad}), \
                mock.patch.object(self.ad, "available", return_value=True), \
                mock.patch.object(self.ad, "usage_record",
                                  side_effect=lambda: {"t": time.time(), "windows": [], "credits": False}) as ur:
            quota.lookup(None, "agy:gemini-4-neon-high")
            quota.lookup(None, "agy:gemini-4-neon-high")
            self.assertEqual(ur.call_count, 1)
            with mock.patch.object(quota.time, "time", return_value=time.time() + quota.AGY_REFRESH_S + 5):
                quota.lookup(None, "agy:gemini-4-neon-high")
            self.assertEqual(ur.call_count, 2)


class Compaction(Base):
    """How each harness compacts a conversation, and tells its size and that it worked."""
    KW = dict(kind="resume", conv="C1", fork_src="", model="m", system="SYS", writable=["/sw"], permissions="bypass",
              hook="python3 /x/hook")

    def log(self, *lines):
        p = self.root / "t.log"
        p.write_text("\n".join(json.dumps(x, separators=(",", ":")) for x in lines) + "\n")
        return p

    def test_claude(self):
        ad = adapters.ClaudeAdapter()
        kw = {**self.KW, "cwd": str(self.root)}
        self.assertEqual(ad.compact_argv(**kw), ad.argv(**kw))  # the same run, so the cache serves it
        usage = {"input_tokens": 2, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 500_000,
                 "output_tokens": 98}
        log = self.log({"type": "assistant", "message": {"usage": usage}},
                       {"type": "assistant", "error": "rate_limit", "message": {"usage": {"input_tokens": 0}}},
                       {"type": "result", "usage": {"input_tokens": 9}})
        self.assertEqual(ad.context_tokens(log, "C1"), 502_100)
        self.assertEqual(ad.context_tokens(self.root / "none", "C1"), 0)
        self.assertIn(ad.compacted_mark, self.log({"type": "system", "subtype": "compact_boundary"}).read_text())
        p = self.root / "claude" / "projects" / "x" / "C1.jsonl"
        p.parent.mkdir(parents=True)

        def summary(text):
            return json.dumps({"isCompactSummary": True, "message": {"content": text}}, separators=(",", ":")) + "\n"
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / "claude")}):
            self.assertEqual((ad.transcript("C1"), ad.summary("C1")), ("", ""))
            p.write_text(summary("old") + summary(
                "This session is being continued ...\n\nSummary:\n1. Built X.\n\nIf you need specific details from "
                "before compaction (like ...), read the full transcript at: /x") + '{"type":"user"}\n')
            self.assertEqual((ad.transcript("C1"), ad.summary("C1")), (str(p), "1. Built X."))
            p.write_text(summary("another form"))
            self.assertEqual(ad.summary("C1"), "another form")

    def test_agy(self):
        ad = adapters.AgyAdapter()
        kw = {**self.KW, "member": "w", "swarm_dir": str(self.root), "permissions": "auto"}
        with mock.patch.object(adapters, "_agy_sandbox_ok", return_value=True):
            turn, compact = ad.argv(**kw), ad.compact_argv(**kw)
        # either of these makes "/compact" a text for the model
        self.assertEqual([x for x in turn if x not in compact], ["--disable-slash-commands", "--mode", "accept-edits"])
        log = self.log({"event": "step_update", "step_update": {"usage": {
                            "input_tokens": 3000, "cache_read_tokens": 400_000, "output_tokens": 7}}},
                       {"event": "result", "result": {"usage": {"input_tokens": 9_000_000}}})
        self.assertEqual(ad.context_tokens(log, "C1"), 403_007)
        logs = self.root / ".gemini/antigravity-cli/brain/C1/.system_generated/logs"
        logs.mkdir(parents=True)
        with mock.patch.object(adapters.Path, "home", return_value=self.root):
            self.assertEqual((ad.transcript("C1"), ad.summary("C1")), ("", ""))
            (logs / "transcript_full.jsonl").write_text(json.dumps(
                {"type": "CHECKPOINT", "content": "# Resuming\n<summary>\nBuilt X.\n</summary>"}) + "\n")
            self.assertEqual((ad.transcript("C1"), ad.summary("C1")),
                             (str(logs / "transcript_full.jsonl"), "Built X."))

    def test_codex(self):
        ad = adapters.CodexAdapter()
        a = ad.compact_argv(**self.KW, effort="high")
        self.assertEqual((a[2], a[3:5]), ("C1", ["-c", 'model="m"']))
        self.assertIn('developer_instructions="SYS"', a)
        log = self.log({"payload": {"type": "token_count", "info": {"last_token_usage": {"total_tokens": 240_000}}}},
                       {"payload": {"type": "token_count", "info": None}})
        with mock.patch.object(adapters, "codex_rollout", return_value=str(log)):
            self.assertEqual(ad.context_tokens(self.root / "none", "C1"), 240_000)

    def codex(self, status):
        """Run codex_compact.py against a scripted app server."""
        import subprocess
        (self.root / "bin").mkdir(exist_ok=True)
        exe = self.root / "bin" / "codex"
        exe.write_text(f"""#!{sys.executable}
import json, sys
for line in sys.stdin:
    j = json.loads(line)
    if j["method"] == "thread/resume" and j["params"]["threadId"] != "C1":
        print(json.dumps({{"id": j["id"], "error": {{"message": "no such thread"}}}}), flush=True)
    elif "id" in j:
        print(json.dumps({{"id": j["id"], "result": {{}}}}), flush=True)
    if j["method"] == "thread/compact/start":
        turn = {{"status": "{status}", "error": {{"message": "usage limit"}} if "{status}" == "failed" else None}}
        print(json.dumps({{"method": "turn/completed", "params": {{"turn": turn}}}}), flush=True)
""")
        exe.chmod(0o755)
        env = {**os.environ, "PATH": f"{exe.parent}:{os.environ['PATH']}"}

        def run(thread):
            argv = adapters.CodexAdapter().compact_argv(**{**self.KW, "conv": thread})
            log = self.root / "c.log"
            log.write_text(subprocess.run(argv, capture_output=True, text=True, env=env, timeout=30).stdout)
            with mock.patch.object(adapters, "codex_rollout", return_value=""):
                return adapters.CodexAdapter.compacted_mark in log.read_text(), adapters.CodexAdapter().parse(log)
        return run

    def test_codex_app_server(self):
        done, res = self.codex("completed")("C1")
        self.assertEqual((done, res["session_id"], res["error"]), (True, "C1", ""))
        done, res = self.codex("failed")("C1")
        self.assertEqual((done, res["error"], res["quota"]), (False, "usage limit", True))
        done, res = self.codex("completed")("C2")
        self.assertEqual((done, res["error"]), (False, "no such thread"))


if __name__ == "__main__":
    unittest.main()
