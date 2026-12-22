"""Worker harness adapters: Claude Code, Codex and agy (Antigravity CLI), headless.

Each adapter turns "run one turn of member M with this prompt" into an argv,
and parses the turn's log afterwards (session id, errors, quota signals).

A worker gets agy's worker spec: no subagent tools, no tool that
asks the user, no MCP server except a browser one, not the coordinator's
`swarm` skill, and the swarm's hooks (scripts/hook): the head hook after every
step, the park guard when the turn ends, and the wait check that ends the turn
after swarm_wait.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import quota

# The texts Claude Code and Codex end a turn with when the plan is used up:
# "You've hit your 5-hour limit", "... usage limit", "... monthly spend limit"
# (not bare 429 / "rate limit", which also cover transient overload).
QUOTA_RE = re.compile(
    r"hit your (?:[\w'’-]+ ){0,3}limit|usage limit|usage_limit_reached|out of extra usage|spend cap|"
    r"insufficient_quota|credit balance|out of (?:credits|usage)|"
    r"exceeded your current quota",
    re.I,
)

CLAUDE_ALIASES = ["opus", "sonnet", "haiku", "opusplan", "default"]
# The suggested Claude models (`swarm models`), with notes in agy's style.
CLAUDE_SUGGESTED = [
    ("opus", "Claude Opus", "the strongest; for verifiers, architecture and ambiguous work"),
    ("sonnet", "Claude Sonnet", "for well-scoped work, exploration and support roles"),
    ("haiku", "Claude Haiku", "fast and cheap; for simple, well-defined tasks"),
]
# drops send_message / invoke_subagent / define_subagent /
# manage_subagents; Claude Code's equivalents, plus the tool that asks the user
# and the coordinator's skill.
CLAUDE_DENIED_TOOLS = ["Agent", "Task", "SendMessage", "ListAgents", "Workflow", "AskUserQuestion",
                       "Skill(swarm)"]
# workerBrowserServers: the only MCP servers a worker keeps.
BROWSER_MCP_RE = re.compile(r"chrome|browser|playwright|puppeteer|devtools", re.I)

# Env vars that would make a worker think it is the caller's session.
_SCRUB_PREFIXES = ("CLAUDE_CODE_", "CODEX_")
_SCRUB_EXACT = {"CLAUDECODE", "CLAUDE_PID", "CLAUDE_AGENT_SDK_VERSION", "CLAUDE_EFFORT"}
_KEEP = {"CODEX_HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
         "CLAUDE_CODE_OAUTH_TOKEN"}


def worker_env(base: dict, extra: dict) -> dict:
    env = {}
    for k, v in base.items():
        if k in _KEEP:
            env[k] = v
        elif k in _SCRUB_EXACT or k.startswith(_SCRUB_PREFIXES):
            continue
        else:
            env[k] = v
    env.update(extra)
    return env


def toml_str(s: str) -> str:
    # A JSON string literal is a valid TOML basic string.
    return json.dumps(s, ensure_ascii=False)


# A member's MCP servers (`add --mcp`): browser (agy: only a browser server),
# none, or all; ordered, as a worker may not give a helper more than its own.
MCP_MODES = ("none", "browser", "all")


def worker_mcp(mcp: str = "browser") -> str:
    v = (mcp or "browser").lower()
    return v if v in MCP_MODES else "browser"


def hook_command(hook: str, event: str, harness: str) -> str:
    return f"{hook} {event} --harness {harness}"


class Adapter:
    name = ""
    binary = ""
    # How long an idle conversation can count on its prompt cache: OpenAI's
    # documented minimum, also taken for Gemini, which promises none.
    cache_s = 1800.0
    # What the log of a compaction holds once it worked ("" = cannot compact).
    compacted_mark = ""
    readable_summary = False  # whether summary() can read what a compaction wrote

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def new_conversation_id(self) -> str:
        return ""

    def argv(self, *, kind: str, conv: str, fork_src: str, model: str, system: str,
             writable: list[str], permissions: str, hook: str = "", cwd: str = "",
             member: str = "", swarm_dir: str = "", mcp: str = "browser", effort: str = "") -> list[str]:
        """hook: the shell command prefix of scripts/hook ("" = no hooks);
        member / swarm_dir: the worker and its swarm's board directory;
        mcp: the member's MCP setting (browser, none, all); effort: its thinking
        level ("" = the harness's default; agy has it in the model slug)."""
        raise NotImplementedError

    def stdin_text(self, prompt: str) -> str:
        """What the turn's process reads on stdin (the turn's message)."""
        return prompt

    def parse(self, log_path: Path) -> dict:
        raise NotImplementedError

    def compact_argv(self, **kw) -> list[str]:
        """The run that compacts a conversation, from the arguments of argv. It is
        the member's normal turn otherwise: another prompt would miss the cache."""
        return self.argv(**kw)

    def context_tokens(self, log_path: Path, conv: str) -> int:
        """The size of the conversation after the turn in this log (0 = unknown)."""
        return 0

    def transcript(self, conv: str) -> str:
        """The file the harness keeps this conversation in ("" = not found)."""
        return ""

    def summary(self, conv: str) -> str:
        """The summary its last compaction left in the transcript, "" without one."""
        return ""

    def live_quota(self, log_path: Path, conv: str) -> dict | None:
        """The newest quota numbers a running turn has reported (a harness
        record of quota.py), None when it reports none while it runs."""
        return None

    def interactive_argv(self, conv: str, cwd: str) -> list[str]:
        raise NotImplementedError

    def models(self, include_all: bool = False) -> list[dict]:
        return []

    def sandbox_note(self, permissions: str) -> str:
        return ""


def _claude_browser_servers(cwd: str) -> dict:
    """The user's Claude Code MCP servers that drive a browser (user and
    project scope, .mcp.json)."""
    out: dict = {}
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home())
    cfgs = [Path(base) / ".claude.json"]
    try:
        top = json.loads(cfgs[0].read_text())
    except (OSError, ValueError):
        top = {}
    found = dict(top.get("mcpServers") or {})
    found.update(((top.get("projects") or {}).get(cwd) or {}).get("mcpServers") or {})
    try:
        found.update(json.loads((Path(cwd) / ".mcp.json").read_text()).get("mcpServers") or {})
    except (OSError, ValueError, AttributeError):
        pass
    for name, spec in found.items():
        if BROWSER_MCP_RE.search(name) and isinstance(spec, dict):
            out[name] = spec
    return out


def _tail_lines(path: Path, nbytes: int = 400_000) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - nbytes))
            return f.read().decode(errors="replace").splitlines()
    except OSError:
        return []


def _text(content) -> str:
    """The text of a message's content, a string or blocks."""
    if isinstance(content, str):
        return content
    return "".join(x.get("text") or "" for x in content or [] if isinstance(x, dict))


def _last_line(path: str, mark: str, get) -> str:
    """get(line) of the last JSON line with `mark` for which it is not empty."""
    out = ""
    try:
        with open(path, errors="replace") as f:
            for ln in f:
                if mark in ln:
                    try:
                        out = get(json.loads(ln)) or out
                    except (ValueError, AttributeError):
                        pass
    except OSError:
        pass
    return out


def _json_from_end(path: str | Path, mark: str, nbytes: int = 4_000_000):
    """The JSON lines at the end of a log that hold `mark`, the last one first."""
    for ln in reversed(_tail_lines(Path(path), nbytes)):
        if mark in ln:
            try:
                j = json.loads(ln)
            except ValueError:
                continue
            if isinstance(j, dict):
                yield j


class ClaudeAdapter(Adapter):
    name = "claude"
    binary = "claude"
    cache_s = 3600.0
    compacted_mark = '"subtype":"compact_boundary"'
    readable_summary = True

    def new_conversation_id(self) -> str:
        return str(uuid.uuid4())

    def _sandbox_ok(self) -> bool:
        return bool(shutil.which("bwrap") and shutil.which("socat")) or os.uname().sysname == "Darwin"

    def sandbox_note(self, permissions: str) -> str:
        if permissions == "auto" and not self._sandbox_ok():
            return ("claude sandbox unavailable (needs bubblewrap + socat); "
                    "claude workers run unsandboxed with permissions bypassed")
        return ""

    def settings(self, permissions: str, hook: str) -> dict:
        st: dict = {}
        if permissions == "auto" and self._sandbox_ok():
            st["sandbox"] = {"enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False}
        if hook:
            st["hooks"] = {
                # the head hook and the wait check run after every step
                "PostToolUse": [{"hooks": [{"type": "command", "command": hook_command(hook, "step", "claude")}]}],
                # the park guard when the turn ends
                "Stop": [{"hooks": [{"type": "command", "command": hook_command(hook, "stop", "claude")}]}],
            }
        return st

    def argv(self, *, kind, conv, fork_src, model, system, writable, permissions, hook="", cwd="",
             mcp="browser", effort="", **_):
        # hook events go to the turn log too (what the swarm's hooks told the model)
        a = [self.binary, "-p", "--output-format", "stream-json", "--verbose", "--include-hook-events"]
        if kind == "fork":
            a += ["--resume", fork_src, "--fork-session", "--session-id", conv]
        elif kind == "start":
            a += ["--session-id", conv]
        else:
            a += ["--resume", conv]
        if model:
            a += ["--model", model]
        if effort:
            a += ["--effort", effort]
        a += ["--append-system-prompt", system]
        for d in writable:
            a += ["--add-dir", d]
        a += ["--permission-mode", "bypassPermissions"]
        a += ["--disallowedTools", ",".join(CLAUDE_DENIED_TOOLS)]
        mcp = worker_mcp(mcp)
        if mcp != "all":
            a += ["--strict-mcp-config"]
            servers = _claude_browser_servers(cwd or os.getcwd()) if mcp == "browser" else {}
            if servers:
                a += ["--mcp-config", json.dumps({"mcpServers": servers})]
        st = self.settings(permissions, hook)
        if st:
            a += ["--settings", json.dumps(st)]
        return a

    def parse(self, log_path: Path) -> dict:
        out = {"session_id": "", "error": "", "quota": False, "result": "", "cost": 0.0, "rate_limit": None,
               "rate_limit_t": 0.0}
        try:
            lines = log_path.read_text(errors="replace").splitlines()
        except FileNotFoundError:
            return out
        raw_tail = []
        api_error = ""
        rejected = False
        for ln in lines:
            try:
                j = json.loads(ln)
            except json.JSONDecodeError:
                raw_tail.append(ln)
                continue
            if not isinstance(j, dict):
                continue
            if j.get("session_id"):
                out["session_id"] = j["session_id"]
            t = j.get("type")
            if t == "rate_limit_event":
                info = j.get("rate_limit_info") or {}
                out["rate_limit"] = info
                out["rate_limit_t"] = quota.rfc3339(j.get("written_at"))
                rejected = rejected or info.get("status") == "rejected"
            elif t == "result":
                out["result"] = str(j.get("result") or "")
                out["cost"] = float(j.get("total_cost_usd") or 0)
                if j.get("is_error") or j.get("subtype") not in (None, "success"):
                    out["error"] = out["result"] or str(j.get("subtype"))
            elif t == "assistant" and j.get("error"):
                api_error = str(j.get("api_error") or j.get("error"))
                out["error"] = out["error"] or api_error
        if not out["result"] and not out["error"] and raw_tail:
            out["error"] = "\n".join(raw_tail[-5:])[-600:]
        if out["error"]:
            rec = quota.from_claude(out["rate_limit"]) if out["rate_limit"] else None
            if rejected and not (rec and rec.get("credits")):
                out["quota"] = True
            elif api_error in ("rate_limit", "billing_error") and quota.exhausted_record(rec):
                out["quota"] = True
            elif api_error == "usage_limit_reached" or QUOTA_RE.search(out["error"]):
                out["quota"] = True  # the harness says so, whatever the numbers and the credits say
        return out

    def context_tokens(self, log_path, conv):
        for j in _json_from_end(log_path, '"assistant"'):
            u = (j.get("message") or {}).get("usage") if j.get("type") == "assistant" else None
            if u and not j.get("error"):
                return sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                        "cache_creation_input_tokens", "output_tokens"))
        return 0

    def transcript(self, conv):
        return claude_transcript(conv)

    def summary(self, conv):
        text = _last_line(self.transcript(conv), '"isCompactSummary":true', lambda j: j.get("isCompactSummary") and
                          _text((j.get("message") or {}).get("content")))
        # without what it says to a session that goes on
        return text.partition("\nSummary:\n")[2].partition("\nIf you need specific details from before compaction")[0] \
            .strip() or text

    def live_quota(self, log_path, conv):
        for ln in reversed(_tail_lines(log_path)):
            if not ln.startswith('{"type":"rate_limit_event"'):
                continue
            try:
                j = json.loads(ln)
            except ValueError:
                continue
            return quota.from_claude(j.get("rate_limit_info") or {}, quota.rfc3339(j.get("written_at")))
        return None

    def interactive_argv(self, conv, cwd):
        return [self.binary, "--resume", conv]

    def models(self, include_all=False):
        out = [{"model": f"claude:{a}", "display_name": d, "notes": n} for a, d, n in CLAUDE_SUGGESTED]
        if include_all:
            out += [{"model": "claude:opusplan", "display_name": "Claude Opus Plan Mode",
                     "notes": "opus in plan mode, sonnet otherwise"},
                    {"model": "claude", "display_name": "Claude (configured default)",
                     "notes": "the model Claude Code is configured to use"}]
        return out


def _codex_mcp_servers() -> list[str]:
    import tomllib
    base = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    try:
        with open(os.path.join(base, "config.toml"), "rb") as f:
            cfg = tomllib.load(f)
    except (OSError, ValueError):
        return []
    return list((cfg.get("mcp_servers") or {}).keys())


def _toml_key(k: str) -> str:
    return k if re.fullmatch(r"[A-Za-z0-9_-]+", k) else toml_str(k)


class CodexAdapter(Adapter):
    name = "codex"
    binary = "codex"
    compacted_mark = '"type": "compacted"'  # codex_compact.py's

    def argv(self, *, kind, conv, fork_src, model, system, writable, permissions, hook="", cwd="",
             mcp="browser", effort="", **_):
        # No subagent tools: --no-subagents is accepted only for a fresh thread
        # ("--subagents and --no-subagents require a fresh local exec prompt" on
        # resume / fork); the thread keeps the choice when it is resumed or forked.
        # A fork of a thread that had them (a Codex coordinator) gets the legacy
        # switch as well.
        a = [self.binary, "exec"]
        if kind == "fork":
            a += ["fork", fork_src, "-c", "features.multi_agent=false"]
        elif kind == "start":
            a += ["--no-subagents"]
        else:
            a += ["resume", conv]
        a += ["--json", "--skip-git-repo-check"]
        if model:
            a += ["-m", model]
        a += self._config(system, mcp, effort)
        if hook:
            for event, ev in (("PostToolUse", "step"), ("Stop", "stop")):
                cmd = toml_str(hook_command(hook, ev, "codex"))
                a += ["-c", f'hooks.{event}=[{{hooks=[{{type="command",command={cmd}}}]}}]']
            a += ["--dangerously-bypass-hook-trust"]
        if permissions == "bypass":
            a += ["--dangerously-bypass-approvals-and-sandbox"]
        else:
            roots = "[" + ",".join(toml_str(w) for w in writable) + "]"
            a += ["-c", 'sandbox_mode="workspace-write"',
                  "-c", "sandbox_workspace_write.writable_roots=" + roots,
                  "-c", 'approval_policy="never"']
        a += ["-"]
        return a

    def parse(self, log_path: Path) -> dict:
        out = {"session_id": "", "error": "", "quota": False, "result": "", "cost": 0.0, "rate_limits": None,
               "rate_limits_t": 0.0, "aborted": False}
        try:
            lines = log_path.read_text(errors="replace").splitlines()
        except FileNotFoundError:
            return out
        raw_tail = []
        for ln in lines:
            try:
                j = json.loads(ln)
            except json.JSONDecodeError:
                if "WARN" not in ln and "Reading additional input" not in ln:
                    raw_tail.append(ln)
                continue
            if not isinstance(j, dict):
                continue
            t = j.get("type")
            if t == "thread.started":
                out["session_id"] = j.get("thread_id", "")
            elif t == "item.completed" and (j.get("item") or {}).get("type") == "agent_message":
                out["result"] = j["item"].get("text", "")
            elif t == "turn.failed":
                out["error"] = str((j.get("error") or {}).get("message") or j)
            elif t == "error":
                out["error"] = str(j.get("message") or j)
        if not out["result"] and not out["error"] and raw_tail:
            out["error"] = "\n".join(raw_tail[-5:])[-600:]
        if out["session_id"]:
            path = codex_rollout(out["session_id"])
            if path:
                out["rate_limits"], out["rate_limits_t"] = quota.rollout_rate_limits(path)
        if out["error"]:
            rec = quota.from_codex(out["rate_limits"]) if out["rate_limits"] else None
            # the text counts with credits too: a spend cap stops a plan that still has some
            if quota.exhausted_record(rec) or QUOTA_RE.search(out["error"]):
                out["quota"] = True
        return out

    def _config(self, system: str, mcp: str, effort: str) -> list[str]:
        a = []
        if effort:
            a += ["-c", "model_reasoning_effort=" + toml_str(effort)]
        a += ["-c", "developer_instructions=" + toml_str(system)]
        # worker spec: no tool that asks the user, not the coordinator's skill
        a += ["-c", "tools.experimental_request_user_input.enabled=false",
              "-c", 'skills.config=[{name="swarm",enabled=false}]']
        mcp = worker_mcp(mcp)
        if mcp != "all":
            a += ["--disable", "apps"]  # ChatGPT connectors
            for name in _codex_mcp_servers():
                if mcp == "none" or not BROWSER_MCP_RE.search(name):
                    a += ["-c", f"mcp_servers.{_toml_key(name)}.enabled=false"]
        return a

    def compact_argv(self, *, conv, model, system, mcp="browser", effort="", **_):
        a = [sys.executable, str(Path(__file__).with_name("codex_compact.py")), conv]
        if model:
            a += ["-c", "model=" + toml_str(model)]
        return a + self._config(system, mcp, effort)

    def context_tokens(self, log_path, conv):
        path = codex_rollout(conv) if conv else ""
        for j in _json_from_end(path, '"token_count"') if path else ():
            info = (j.get("payload") or {}).get("info")
            if info:
                return int((info.get("last_token_usage") or {}).get("total_tokens") or 0)
        return 0

    def transcript(self, conv):
        return codex_rollout(conv) if conv else ""  # its summaries are encrypted

    def live_quota(self, log_path, conv):
        if not conv:  # a first turn: the thread's id is at the top of its log
            try:
                with open(log_path, errors="replace") as f:
                    m = re.search(r'"thread_id":\s*"([^"]+)"', f.read(8000))
            except OSError:
                return None
            conv = m[1] if m else ""
        path = codex_rollout(conv) if conv else ""
        rl, t = quota.rollout_rate_limits(path) if path else (None, 0.0)
        return quota.from_codex(rl, t) if rl else None

    def interactive_argv(self, conv, cwd):
        return [self.binary, "resume", conv, "-C", cwd]

    _catalog: list | None = None

    def models(self, include_all=False):
        if self._catalog is None:
            try:
                raw = subprocess.run([self.binary, "debug", "models"], capture_output=True,
                                     text=True, timeout=20).stdout
                data = json.loads(raw)
                data = data.get("models", data) if isinstance(data, dict) else data
                self._catalog = [m for m in data if isinstance(m, dict) and m.get("slug")]
            except Exception:
                return []
        data = self._catalog
        out = []
        for m in data:
            if not include_all and m.get("visibility") not in (None, "list"):
                continue
            out.append({"model": f"codex:{m.get('slug')}", "display_name": m.get("display_name", ""),
                        "notes": m.get("description", "")})
        return out


# ------------------------------------------------------------------ agy
# The worker's tools: agy's custom-agent tool names (read_file = view_file,
# edit_file = replace/multi_replace, write_file = write_to_file). Left out, per
# agy's worker spec: invoke_subagent / define_subagent / manage_subagents /
# browser_subagent / run_workflow (subagents), ask_question (asks the user),
# send_message, and agy's native swarm tools.
AGY_TOOLS = ["read_file", "edit_file", "write_file", "run_command", "manage_task", "search_web"]
# Model notes for `swarm models` (agy's antigravity_guide skill).
# Keyed by the slug's family (`gemini-4-neon-high` -> "neon"), not by the
# display name: agy renames those ("Gemini 4 Neon" became "Gemini Neon").
AGY_FAMILY_NOTES = {
    "neon": "agy's flagship Gemini reasoning model; for verifiers, architecture and ambiguous work",
    "carbon": "frontier Gemini model; for well-scoped work, exploration and support roles",
    "hydrogen": "fast Gemini model on every plan; for simple, well-defined tasks",
}
AGY_EFFORTS = ("low", "medium", "high", "xhigh")
# Texts agy prints when the plan's quota or the credits ran out (not
# MODEL_CAPACITY_EXHAUSTED / 503 or a per-minute rate limit, which agy retries).
AGY_QUOTA_RE = re.compile(
    r"exhausted your quota|quota (?:is )?(?:exhausted|exceeded|reached)|out of quota|credits balance is too low|"
    r"prepaid balance is insufficient|(?:weekly|5-hour|five hour) limit|usage limit",
    re.I,
)
AGY_NATIVE_SWARM_NOTE = (
    "You run in agy (Antigravity CLI), but this swarm is not agy's native swarm: its tools are only the "
    "shell commands below. Never start or use agy's native swarm (no /swarm, and no native post_message, "
    "read_board, swarm_wait or swarm tools); when these instructions say post_message, read_board, "
    "swarm_wait or swarm, run the command through run_command.\n\n")


def parse_agy_models(raw: str) -> list[tuple[str, str]]:
    """`agy models` stdout ("<slug>\t<display name>" per line)."""
    out = []
    for ln in raw.splitlines():
        if "\t" not in ln:
            continue
        slug, disp = ln.split("\t", 1)
        if slug.strip() and " " not in slug.strip():
            out.append((slug.strip(), disp.strip()))
    return out


def agy_family(slug: str) -> str:
    """'gemini-4-neon-high' -> 'neon' for the suggested Gemini families, else ''."""
    parts = slug.lower().split("-")
    if not parts or parts[0] != "gemini" or "orchestrator" in parts:
        return ""
    return next((p for p in parts if p in AGY_FAMILY_NOTES), "")


def agy_effort_slug(slug: str, effort: str) -> str:
    """The same model at another thinking level ('gemini-4-neon-high', 'low' ->
    'gemini-4-neon-low'); agy puts the level in the slug."""
    base, _, last = slug.rpartition("-")
    return f"{base}-{effort}" if base and last in AGY_EFFORTS else f"{slug}-{effort}"


def _agy_sandbox_ok() -> bool:
    """agy's terminal sandbox needs unprivileged user namespaces on Linux
    (docs/sandbox: without them --sandbox has no effect and
    proceed-in-sandbox behaves like request-review)."""
    if os.uname().sysname == "Darwin":
        return True
    for path, bad in (("/proc/sys/kernel/unprivileged_userns_clone", "0"),
                      ("/proc/sys/user/max_user_namespaces", "0"),
                      ("/proc/sys/kernel/apparmor_restrict_unprivileged_userns", "1")):
        try:
            if Path(path).read_text().strip() == bad:
                return False
        except OSError:
            continue
    return True


def _yaml_list(items: list[str]) -> str:
    return "[" + ", ".join(json.dumps(x) for x in items) + "]"


class AgyAdapter(Adapter):
    """agy (Antigravity CLI) workers, headless: `agy --no-server
    --input-format stream-json --output-format stream-json`, the turn's
    message as one NDJSON line on stdin.

    The worker spec and hooks live in a custom agent the adapter writes into
    the swarm's directory (<swarm>/agy/.agents/agents/apiary-<member>.md),
    found because that folder is added to the session's workspace (--add-dir):
    the worker prompt is the agent's system prompt (it is stored with the
    conversation, so it holds across turns and compaction), `tools` drops
    subagents / ask_question / send_message / agy's native swarm tools,
    `inheritScopes: repo_and_org` keeps the project's rules but not the user's
    skills, plugins (agy's native swarm plugin among them) and global MCP
    servers, `inheritMcp: false` drops MCP servers, and `hooks` points at the
    swarm's hooks (PreInvocation = head hook + wait check, Stop = park guard).
    """
    name = "agy"
    compacted_mark = '"step_type":"checkpoint"'
    readable_summary = True

    @property
    def binary(self) -> str:
        return os.environ.get("APIARY_AGY_BIN") or "agy"

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    # ------------------------------------------------------------ the agent
    @staticmethod
    def agent_name(member: str) -> str:
        return f"apiary-{member}"

    @staticmethod
    def agent_root(swarm_dir: str) -> Path:
        return Path(swarm_dir) / "agy"

    def write_agent(self, swarm_dir: str, member: str, system: str, hook: str, mcp: str = "browser") -> Path:
        """Write the member's custom agent (and its hooks file); returns the
        folder to add to the workspace."""
        root = self.agent_root(swarm_dir)
        (root / ".agents" / "agents").mkdir(parents=True, exist_ok=True)
        fm = [f"name: {self.agent_name(member)}",
              f"description: {json.dumps('apiary swarm worker ' + member)}",
              "mainAgent: true", "subagent: false", "hidden: true",
              f"tools: {_yaml_list(AGY_TOOLS)}"]
        if worker_mcp(mcp) == "all":
            fm.append("inheritScopes: all")
        else:
            fm += ["inheritScopes: repo_and_org", "inheritMcp: false"]
        if hook:
            # outside .agents/: a workspace hooks.json would run for every member
            hp = root / "hooks" / f"{member}.json"
            hp.parent.mkdir(parents=True, exist_ok=True)
            spec = {"apiary-swarm": {
                "PreInvocation": [{"type": "command", "command": hook_command(hook, "step", "agy"), "timeout": 30}],
                "Stop": [{"type": "command", "command": hook_command(hook, "stop", "agy"), "timeout": 30}],
            }}
            hp.write_text(json.dumps(spec, indent=1))
            fm.append(f"hooks: {_yaml_list([str(hp)])}")
        text = "---\n" + "\n".join(fm) + "\n---\n" + AGY_NATIVE_SWARM_NOTE + system.strip() + "\n"
        (root / ".agents" / "agents" / f"{self.agent_name(member)}.md").write_text(text)
        return root

    # ------------------------------------------------------------ permissions
    def sandbox_note(self, permissions: str) -> str:
        if permissions == "auto" and not _agy_sandbox_ok():
            return ("agy sandbox unavailable (unprivileged user namespaces are blocked); "
                    "agy workers run unsandboxed with permissions bypassed")
        return ""

    def permission_args(self, permissions: str, writable: list[str]) -> list[str]:
        """bypass: --dangerously-skip-permissions (no sandbox, network on).
        auto: the terminal sandbox (no network; writes only to the workspace,
        temp dirs and `write_file` grants), workspace edits approved, sandboxed
        commands run without asking; anything that would need approval is
        denied (headless), so a worker cannot leave the sandbox."""
        if permissions == "bypass" or not _agy_sandbox_ok():
            return ["--dangerously-skip-permissions"]
        from .store import state_root
        skill = Path(__file__).resolve().parents[2]
        allow = [f"write_file({w})" for w in writable]
        reads = [str(skill), str(state_root())]
        if not sys.prefix.startswith("/usr"):
            reads.append(sys.prefix)  # the interpreter the swarm tools run on
        allow += [f"read_file({r})" for r in reads]
        st = {"toolPermission": "proceed-in-sandbox", "permissions": {"allow": allow}}
        return ["--sandbox", "--mode", "accept-edits", "--settings", json.dumps(st)]

    # ------------------------------------------------------------ a turn
    def argv(self, *, kind, conv, fork_src, model, system, writable, permissions, hook="", cwd="",
             member="", swarm_dir="", mcp="browser", **_):
        # agy cannot fork a conversation (refused at add); kind "fork" never reaches here
        root = self.write_agent(swarm_dir or (writable[0] if writable else cwd), member or "worker", system, hook,
                                mcp)
        a = [self.binary, "--no-server", "--input-format", "stream-json", "--output-format", "stream-json",
             "--disable-slash-commands"]
        if kind == "resume" and conv:
            a += ["--conversation", conv]  # the conversation keeps its agent
        else:
            a += ["--agent", self.agent_name(member or "worker")]
        a += ["--add-dir", str(root)]
        if model:
            a += ["--model", model]
        a += self.permission_args(permissions, writable)
        return a

    def compact_argv(self, **kw):
        # with --mode, agy hands "/compact" to the model as text
        return [x for x in self.argv(**kw) if x not in ("--disable-slash-commands", "--mode", "accept-edits")]

    def transcript(self, conv):
        p = Path.home() / ".gemini" / "antigravity-cli" / "brain" / conv / ".system_generated" / "logs" / \
            "transcript_full.jsonl"
        return str(p) if conv and p.is_file() else ""

    def summary(self, conv):
        text = _last_line(self.transcript(conv), '"CHECKPOINT"', lambda j: j.get("type") == "CHECKPOINT" and
                          str(j.get("content") or ""))
        return text.partition("<summary>")[2].partition("</summary>")[0].strip() or text

    def context_tokens(self, log_path, conv):
        for j in _json_from_end(log_path, '"usage"'):
            u = (j.get("step_update") or {}).get("usage")
            if u:
                return sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_tokens", "output_tokens"))
        return 0

    def stdin_text(self, prompt: str) -> str:
        return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"

    def parse(self, log_path: Path) -> dict:
        out = {"session_id": "", "error": "", "quota": False, "result": "", "cost": 0.0, "tokens": 0,
               "agy_usage": None, "denied": []}
        try:
            lines = log_path.read_text(errors="replace").splitlines()
        except FileNotFoundError:
            return out
        raw_tail = []
        status = ""
        agy_error: dict = {}
        for ln in lines:
            try:
                j = json.loads(ln)
            except json.JSONDecodeError:
                s = ln.strip()
                if s.startswith("AGY_ERROR:"):
                    try:
                        agy_error = json.loads(s[len("AGY_ERROR:"):])
                    except ValueError:
                        pass
                if s and not s.startswith(("warning:", "[agy]")):
                    raw_tail.append(s)
                continue
            if not isinstance(j, dict):
                continue
            ev = j.get("event")
            if ev == "init":
                out["session_id"] = j.get("conversation_id") or out["session_id"]
            elif ev == "result":
                r = j.get("result") or {}
                out["session_id"] = r.get("conversation_id") or out["session_id"]
                out["result"] = str(r.get("response") or "")
                status = str(r.get("status") or "")
                out["tokens"] = int((r.get("usage") or {}).get("total_tokens") or 0)
                out["denied"] = [d.get("action", "") for d in r.get("denied_actions") or [] if isinstance(d, dict)]
                if status and status != "SUCCESS":
                    out["error"] = str(r.get("error") or r.get("finished_reason") or status)
        if not status and raw_tail:
            out["error"] = "\n".join(raw_tail[-5:])[-600:]
        if out["error"]:
            text = out["error"] + " " + json.dumps(agy_error)
            capacity = "CAPACITY" in text.upper() or "503" in text
            if AGY_QUOTA_RE.search(text) or (agy_error.get("status") == "RESOURCE_EXHAUSTED" and not capacity):
                out["quota"] = True
            if not os.environ.get("APIARY_NO_QUOTA_REFRESH"):
                out["agy_usage"] = self.usage_record()  # fresh numbers after a failure
        return out

    def interactive_argv(self, conv, cwd):
        return [self.binary, "--conversation", conv]

    # ------------------------------------------------------------ models, quota
    _catalog: list | None = None

    CATALOG_TTL_S = 6 * 3600.0

    def catalog(self) -> list[tuple[str, str]]:
        """[(slug, display name)] from `agy models` (tab-separated; it asks
        the server, so the list is cached in the state root for a few hours)."""
        if self._catalog is not None:
            return self._catalog
        from .store import state_root
        cache = state_root() / "agy_models.json"
        try:
            c = json.loads(cache.read_text())
            if time.time() - float(c.get("t") or 0) < self.CATALOG_TTL_S and c.get("bin") == self.binary:
                self._catalog = [tuple(x) for x in c["models"]]
                return self._catalog
        except (OSError, ValueError, KeyError, TypeError):
            pass
        try:
            raw = subprocess.run([self.binary, "models"], capture_output=True, text=True, timeout=60).stdout
        except Exception:  # noqa: BLE001
            return []
        rows = parse_agy_models(raw)
        if not rows:
            return []
        self._catalog = rows
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({"t": time.time(), "bin": self.binary, "models": rows}))
        except OSError:
            pass  # e.g. a worker's sandbox
        return rows

    def models(self, include_all=False):
        cat = self.catalog()
        out = []
        if include_all:
            return [{"model": f"agy:{s}", "display_name": d, "notes": ""} for s, d in cat]
        # suggested: one variant per Gemini family (agy's default effort, High, when listed)
        seen: dict[str, tuple[str, str]] = {}
        for s, d in cat:
            fam = agy_family(s)
            if not fam:
                continue
            if fam not in seen or s.endswith("-high"):
                seen[fam] = (s, d)
        for fam, (s, d) in seen.items():
            out.append({"model": f"agy:{s}", "display_name": d, "notes": AGY_FAMILY_NOTES[fam]})
        return out

    def usage_record(self) -> dict | None:
        """`agy usage --json` -> a quota record (None when it cannot be read)."""
        try:
            p = subprocess.run([self.binary, "usage", "--json"], capture_output=True, text=True, timeout=60)
            data = json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else None
        except Exception:  # noqa: BLE001
            return None
        return quota.from_agy(data, self.catalog(), _agy_credits())


def _agy_credits() -> bool:
    """agy's useG1Credits setting (AI credits after the plan's quota); read only."""
    p = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        return bool(json.loads(p.read_text()).get("useG1Credits"))
    except (OSError, ValueError, AttributeError):
        return False


ADAPTERS = {"claude": ClaudeAdapter(), "codex": CodexAdapter(), "agy": AgyAdapter()}


# Tests can register a fake harness via APIARY_FAKE_HARNESS=<path to script>.
class FakeAdapter(Adapter):
    """A scripted harness (tests/fake_harness.py). It runs the swarm's hooks
    the way Claude Code does (APIARY_FAKE_HOOK) and reports quota like Claude's
    stream-json (`RATE_LIMIT <rate_limit_info JSON>` lines)."""
    name = "fake"
    compacted_mark = "COMPACTED"

    def __init__(self, binary: str = ""):
        self.binary = binary

    def available(self):
        return True

    def new_conversation_id(self):
        return str(uuid.uuid4())

    def argv(self, *, kind, conv, fork_src, model, system, writable, permissions, hook="", cwd="", **_):
        a = ["python3", self.binary, kind, conv, fork_src or "-", model or "-"]
        if hook:
            a += [hook]
        return a

    def compact_argv(self, **kw):
        return self.argv(**{**kw, "kind": "compact"})

    def context_tokens(self, log_path, conv):
        return next((int(ln[8:]) for ln in reversed(_tail_lines(log_path)) if ln.startswith("CONTEXT ")), 0)

    def parse(self, log_path):
        out = {"session_id": "", "error": "", "quota": False, "result": "", "cost": 0.0, "rate_limit": None}
        try:
            for ln in log_path.read_text().splitlines():
                if ln.startswith("SESSION "):
                    out["session_id"] = ln.split()[1]
                elif ln.startswith("ERROR "):
                    out["error"] = ln[6:]
                elif ln.startswith("RESULT "):
                    out["result"] = ln[7:]
                elif ln.startswith("RATE_LIMIT "):
                    out["rate_limit"] = json.loads(ln[11:])
        except FileNotFoundError:
            pass
        if out["error"]:
            info = out["rate_limit"]
            rec = quota.from_claude(info) if info else None
            out["quota"] = bool(rec and rec.get("rejected") and not rec.get("credits")) or \
                (not info and bool(QUOTA_RE.search(out["error"])))
        return out

    def live_quota(self, log_path, conv):
        info = next((ln[11:] for ln in reversed(_tail_lines(log_path)) if ln.startswith("RATE_LIMIT ")), "")
        return quota.from_claude(json.loads(info), log_path.stat().st_mtime) if info else None

    def interactive_argv(self, conv, cwd):
        return ["true"]

    def models(self, include_all=False):
        return [{"model": "fake:a", "display_name": "Fake A", "notes": ""},
                {"model": "fake:b", "display_name": "Fake B", "notes": ""}]


if os.environ.get("APIARY_FAKE_HARNESS"):
    ADAPTERS["fake"] = FakeAdapter(os.environ["APIARY_FAKE_HARNESS"])


# ------------------------------------------------------------------ callers
def detect_caller() -> dict:
    """Who is running this command: a worker, or the coordinator's harness."""
    if os.environ.get("CODEX_THREAD_ID"):
        return {"harness": "codex", "session_id": os.environ["CODEX_THREAD_ID"]}
    if os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CLAUDECODE"):
        return {"harness": "claude", "session_id": os.environ.get("CLAUDE_CODE_SESSION_ID", "")}
    return {"harness": "other", "session_id": ""}


def claude_transcript(session_id: str) -> str:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    files = glob.glob(os.path.join(base, "projects", "*", session_id + ".jsonl")) if session_id else []
    return files[0] if files else ""


def detect_model(harness: str, session_id: str) -> str:
    """Best effort: the model the caller's own session is running on."""
    if not session_id:
        return ""
    try:
        if harness == "claude":
            path = claude_transcript(session_id)
            if not path:
                return ""
            model = ""
            with open(path, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 400_000))
                for ln in f.read().decode(errors="replace").splitlines():
                    if '"model"' not in ln:
                        continue
                    try:
                        j = json.loads(ln)
                    except json.JSONDecodeError:
                        continue
                    mm = (j.get("message") or {}).get("model")
                    if mm and not mm.startswith("<"):
                        model = mm
            return model
        if harness == "codex":
            path = codex_rollout(session_id)
            if not path:
                return ""
            model = ""
            with open(path, errors="replace") as f:
                for ln in f:
                    if '"turn_context"' in ln:
                        try:
                            model = json.loads(ln)["payload"].get("model") or model
                        except Exception:
                            pass
            return model
    except OSError:
        return ""
    return ""


_rollout_cache: dict[str, str] = {}


def codex_rollout(thread_id: str) -> str:
    if thread_id in _rollout_cache and os.path.exists(_rollout_cache[thread_id]):
        return _rollout_cache[thread_id]
    base = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    hits = glob.glob(os.path.join(base, "sessions", "*", "*", "*", f"rollout-*{thread_id}.jsonl"))
    if hits:
        _rollout_cache[thread_id] = hits[0]
        return hits[0]
    return ""


def codex_idle(thread_id: str) -> bool | None:
    """True when the codex session's last turn has completed. None if unknown."""
    path = codex_rollout(thread_id)
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 200_000))
            tail = f.read().decode(errors="replace")
    except OSError:
        return None
    last_start = max(tail.rfind('"type":"task_started"'), tail.rfind('"type": "task_started"'))
    last_end = max(tail.rfind('"type":"task_complete"'), tail.rfind('"type": "task_complete"'),
                   tail.rfind('"type":"turn_aborted"'), tail.rfind('"type": "turn_aborted"'))
    if last_start < 0 and last_end < 0:
        return None
    return last_end > last_start


def codex_last_completed_turn(thread_id: str) -> str:
    """The id of the session's last turn when it has completed (task_complete
    after the last task_started), else ""."""
    path = codex_rollout(thread_id)
    if not path:
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 200_000))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return ""
    for ln in reversed(lines):
        if '"task_started"' in ln:
            return ""
        if '"task_complete"' in ln or '"turn_aborted"' in ln:
            try:
                p = json.loads(ln).get("payload") or {}
            except ValueError:
                continue
            return str(p.get("turn_id") or p.get("root_turn_id") or "?")
    return ""


def codex_queue(thread_id: str, message: str) -> tuple[bool, str]:
    try:
        p = subprocess.run(["codex", "queue", "--thread", thread_id, "--message", message],
                           capture_output=True, text=True, timeout=60)
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    return p.returncode == 0, (p.stdout + p.stderr)[-400:]


def parse_model_spec(spec: str, default_harness: str) -> tuple[str, str]:
    """'claude:opus' -> (claude, opus); 'opus' -> (claude, opus); 'codex' -> (codex, '')."""
    spec = (spec or "").strip()
    if not spec:
        return default_harness, ""
    if ":" in spec:
        h, m = spec.split(":", 1)
        return h.strip().lower(), m.strip()
    low = spec.lower()
    if low in ADAPTERS:
        return low, ""
    if low in CLAUDE_ALIASES or low.startswith("claude"):
        return "claude", spec
    if low.startswith(("gpt", "codex", "o1", "o3", "o4")):
        return "codex", spec
    if low.startswith("gemini"):
        return "agy", spec
    return default_harness, spec
