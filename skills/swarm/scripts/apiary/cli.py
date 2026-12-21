"""The swarm tools as shell commands, named and shaped like agy's native tools:

    swarm <action> [--flag value ...]     swarm{action:"<action>", flag:value}
    post_message --text ...               post_message{text}
    read_board [--since N] ...            read_board{since}
    swarm_wait --since N ...              swarm_wait{since}

Flags take --snake_case or --kebab-case; a value of "-" reads stdin. Results
are agy's JSON (or agy's text, where agy answers in text) on stdout; a refusal
is agy's error text on stderr with exit status 1.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import adapters, view
from .errors import ToolError
from .store import Swarm, all_swarms, live_workers, swarm_path

SCRIPTS = Path(__file__).resolve().parents[1]
SKILL_DIR = SCRIPTS.parent
BIN = SCRIPTS / "swarm"

NO_SWARM = "no swarm yet; add a worker to start one"
NOT_MEMBER = "this conversation is not a member of the swarm: not a member of this swarm"


class UsageError(ToolError):
    """A malformed command line (apiary's own; agy's tools take JSON)."""


# --------------------------------------------------------------------- flags
def parse_flags(args: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    i = 0
    while i < len(args):
        a = args[i]
        if not a.startswith("--"):
            raise UsageError(f"unexpected argument {a!r}; flags look like --name value")
        key = a[2:]
        if "=" in key:
            key, val = key.split("=", 1)
        elif i + 1 < len(args) and not args[i + 1].startswith("--"):
            val = args[i + 1]
            i += 1
        else:
            val = "true"
        out.setdefault(key.replace("-", "_"), []).append(val)
        i += 1
    return out


class Flags:
    def __init__(self, raw: dict[str, list[str]]):
        self.raw = raw
        self._stdin: str | None = None

    def _val(self, v: str) -> str:
        if v == "-":
            if self._stdin is None:
                s = sys.stdin.read()
                # a heredoc always ends in a newline the author did not write
                self._stdin = s[:-1] if s.endswith("\n") else s
            return self._stdin
        return v

    def str(self, key: str, default: str = "") -> str:
        v = self.raw.get(key)
        return self._val(v[-1]) if v else default

    def list(self, key: str, split: bool = True) -> list[str]:
        out = []
        for v in self.raw.get(key, []):
            v = self._val(v)
            if v.lstrip().startswith("["):
                try:
                    out.extend(str(x) for x in json.loads(v))
                    continue
                except json.JSONDecodeError:
                    pass
            if split:
                out.extend(p.strip() for p in v.split(","))
            else:
                out.append(v)
        return out

    def int(self, key: str, default: int | None = None) -> int | None:
        v = self.str(key, "")
        if v == "":
            return default
        try:
            return int(v.strip().lstrip("#"))
        except ValueError:
            raise UsageError(f"--{key} wants a number, got {v!r}")

    def bool(self, key: str, default: bool) -> bool:
        v = self.str(key, "")
        if v == "":
            return default
        return v.lower() in ("1", "true", "yes", "y", "on")

    def has(self, key: str) -> bool:
        return key in self.raw


def channel_arg(s: str) -> str:
    """channelArg: TrimSpace, then one leading "#"; no lowercasing."""
    s = (s or "").strip()
    return s[1:] if s.startswith("#") else s


def out_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


# ------------------------------------------------------------------ identity
def me() -> str:
    return os.environ.get("SWARM_MEMBER") or "coordinator"


def in_codex_sandbox() -> bool:
    return bool(os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED") or os.environ.get("CODEX_SANDBOX"))


def resolve(flags: Flags, create: bool = False) -> Swarm | None:
    sid = flags.str("swarm") or os.environ.get("SWARM_ID", "")
    if sid:
        p = swarm_path(sid)
        if not (p / "members.json").exists():
            raise UsageError(f"no swarm {sid}")
        return Swarm(p)
    caller = adapters.detect_caller()
    # apiary: a session has one current swarm, the newest it has not ended
    # (`swarm end`); after an end, the next add starts a fresh one.
    swarms = [sw for sw in all_swarms() if not sw.load().get("ended")]
    if caller["session_id"]:
        for sw in swarms:
            c = sw.load()["members"].get("coordinator", {})
            if c.get("conversation_id") == caller["session_id"]:
                return sw
    cwd = os.getcwd()
    loose = []
    for sw in swarms:
        d = sw.load()
        c = d["members"].get("coordinator", {})
        if d.get("cwd") == cwd and not c.get("conversation_id") and \
                (live_workers(d) or view.supervisor_alive(sw)):
            loose.append(sw)
    if len(loose) == 1 and not caller["session_id"]:
        return loose[0]
    if create:
        model = adapters.detect_model(caller["harness"], caller["session_id"])
        harness = caller["harness"] if caller["harness"] in adapters.ADAPTERS else \
            os.environ.get("APIARY_DEFAULT_HARNESS", "claude")
        defaults = {"harness": harness,
                    "model": model if harness == caller["harness"] else "",
                    "permissions": "auto"}
        own = (f"{caller['harness']}:{model}" if model else caller["harness"]) \
            if caller["harness"] in adapters.ADAPTERS else ""
        return Swarm.create(cwd, {**caller, "model": own}, defaults)
    return None


def need(flags: Flags) -> Swarm:
    sw = resolve(flags)
    if not sw:
        raise ToolError(NO_SWARM)
    return sw


def actor_row(data: dict, actor: str) -> dict:
    m = data["members"].get(actor)
    if m is None:
        raise ToolError(NOT_MEMBER)
    return m


def ensure_supervisor(sw: Swarm, wait: float = 4.0) -> str:
    """Start the swarm's supervisor if it is not running; returns a note when
    it cannot be started from here."""
    if view.supervisor_alive(sw):
        return ""
    if in_codex_sandbox():
        return ("The swarm's supervisor is not running and cannot be started from inside Codex's "
                "sandbox: re-run this command with escalated permissions (outside the sandbox).")
    log = open(sw.logs / "supervisor.log", "ab")
    subprocess.Popen([sys.executable, str(BIN), "supervise", "--swarm", sw.id],
                     stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     start_new_session=True, cwd=str(sw.dir))
    deadline = time.time() + wait
    while time.time() < deadline:
        if view.supervisor_alive(sw) and (sw.load().get("board_url") or os.environ.get("APIARY_NO_WEB")):
            break
        time.sleep(0.1)
    return ""


def open_board(sw: Swarm) -> str:
    """agy's boardRef: how the user opens the live board."""
    url = sw.load().get("board_url") or ""
    if url:
        return url
    return f"Run python3 {SCRIPTS / 'board'} --swarm {sw.id} in a terminal to open the live board."


# ------------------------------------------------------------------- dispatch
USAGE = f"""usage (agy tool -> command):
  swarm{{action:"status"}}            {BIN} swarm status
  swarm{{action:"add", name, brief}}  {BIN} swarm add --name parser --brief - <<'EOF' ... EOF
        [--model claude:opus|codex:<model>|agy:<model>] [--n K | --task T --task T] [--fork member]
        [--workspace inherit|share|branch] [--channels a,b] [--permissions auto|bypass] [--mcp browser|none|all]
        [--effort low|medium|high|xhigh|max]   thinking level (agy: picks the model's variant of that level)
  swarm{{action:"models"|"model"|"kill"|"title"|"channel"}}   {BIN} swarm <action> --flag value ...
  swarm end                             end this swarm (kills its workers); the next add starts a new one
  swarm list                            every swarm on this machine, ended ones included
  swarm board [--lan true|false]        the board's link; --lan true opens it to other devices on the network
  swarm reserve [--percent 5] [--weekly 2] [--harness claude,codex]   pause workers when this much of the
        5-hour / weekly quota is left (0 = off); by default on the coordinator's own harness
  swarm permissions --mode auto|bypass [--name w[,w2]]   a worker's permissions from its next turn, or
        (no name, coordinator) the swarm default for later adds; only the coordinator grants bypass
  post_message{{text}}                {BIN} post_message --text - <<'EOF' ... EOF  [--channel c]
  read_board{{since}}                 {BIN} read_board [--since N] [--limit 20] [--seqs 4,7] [--channel c|*] [--status]
  swarm_wait{{since}}                 {BIN} swarm_wait --since N [--mentions_only false]
extras: swarm schedule --every 180|--off · swarm plan < plan.json · swarm attach --name w · swarm list · swarm doctor
"""


def main(argv: list[str]) -> int:
    from . import manage, tools
    if not argv or argv[0] in ("-h", "--help", "help") or any(a in ("-h", "--help") for a in argv[1:3]):
        print(USAGE)  # `swarm add --help` too: flags are parsed as tool arguments otherwise
        return 0
    tool, rest = argv[0], argv[1:]
    try:
        if tool == "supervise":
            from .supervisor import run
            flags = Flags(parse_flags(rest))
            return run(flags.str("swarm"))
        if tool == "swarm":
            if rest and not rest[0].startswith("-"):
                action, rest = rest[0], rest[1:]
                raw = parse_flags(rest)
            else:
                raw = parse_flags(rest)
                action = (raw.pop("action", None) or [""])[-1]
            raw.pop("action", None)
            print(manage.run_action(action, Flags(raw)))
            return 0
        if tool in manage.ACTIONS or tool in manage.EXTRAS:  # `add ...` typed without the tool word
            print(manage.run_action(tool, Flags(parse_flags(rest))))
            return 0
        fn = tools.TOOLS.get(tool)
        if fn is None:
            raise UsageError(f"unknown tool {tool!r}\n{USAGE}")
        print(fn(Flags(parse_flags(rest))))
        return 0
    except ToolError as e:
        print(str(e), file=sys.stderr)
        return 1
