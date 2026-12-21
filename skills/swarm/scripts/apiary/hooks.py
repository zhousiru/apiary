"""agy's swarm hooks, run by the harness inside a member's turn
(scripts/hook <event> [--harness claude|codex|agy|fake], the hook's JSON on
stdin, the hook's JSON answer on stdout).

Workers (installed by the supervisor through `claude --settings` / `codex -c
hooks.*` / the hooks file of the member's agy custom agent; the member comes
from $SWARM_DIR / $SWARM_MEMBER):

- `step` (PostToolUse, after every tool call):
  - agy's wait check: after swarm_wait parked the member,
    or after it switched its own model, the turn ends. Claude Code: `continue:
    false`. Codex ignores `continue:false` from PostToolUse, so the hook
    interrupts the `codex exec` process (SIGINT; the turn is aborted and the
    conversation resumes normally on the next wake). agy runs `step` as a
    PreInvocation hook (before every model call, so after every step) and
    ends the turn with `terminationBehavior: terminate`.
  - otherwise agy's head hook (wake Nudge): `[board] the latest
    message is #H (you have read up to #R). ...` as additional context (agy:
    an injected system message), once per new head with something the member
    sees.
- `stop` (Stop, the turn is about to end): agy's park guard.
  A plain end of turn is ParkOnStop: the member is parked (on mentions, from
  what it has read) and, if posts that would wake it are already there, rung
  once per head; the ring is delivered at once by blocking the stop with agy's
  `[swarm] new board message #N` and the head-hook line (in agy the ring starts
  a new execution of the same conversation). After swarm_wait (when the harness
  still runs the stop hook) it is CheckStop: `[board] new messages arrived;
  read_board before waiting again`. agy blocks a stop with `decision:
  continue`; a stop on an error or a cancel is left to the supervisor.
- A member the user is attached to (`swarm attach`) gets no hook: agy keeps a
  conversation's hooks in interactive sessions too.

The coordinator (Claude Code: SKILL.md frontmatter hooks, active once the user
ran /swarm; the swarm is the one whose coordinator conversation is the hook's
session):

- `coordinator-step` (PostToolUse): the silent-wait reminder after a swarm_wait
  call in a user turn with nothing visible said yet, else the head hook while it is working.
- `coordinator-stop` (Stop): ParkOnStop. While its background swarm_wait runs,
  a ring is handed to that wait (it returns, and its completion wakes the
  coordinator); with no wait running the ring blocks the stop, and with live
  workers and nothing to ring it is told once per head that nothing can wake
  it (apiary only: agy rings a parked conversation itself).
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import sys
import time
import traceback
from pathlib import Path

from . import board as B
from . import texts, wake
from .store import Swarm, all_swarms

WAIT_PENDING = 1    # swarm_wait parked the member in this turn (set by the tool)
WAIT_CONSUMED = 2   # the wait check ended the turn on it
AGY_STOP_SKIP = ("ERROR", "USER_CANCELED")  # agy Stop reasons the park guard leaves alone


def _out(obj: dict | None) -> None:
    if obj:
        sys.stdout.write(json.dumps(obj))
        sys.stdout.flush()


def _context(event: str, text: str, harness: str = "") -> dict:
    if harness == "agy":  # PreInvocation: a system message before the model call
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def _codex_pid(m: dict) -> int:
    """The `codex exec` process running this hook: an ancestor named codex,
    or the turn's pid."""
    want = int(m.get("pid") or 0)
    pid = os.getppid()
    for _ in range(12):
        if pid <= 1:
            break
        try:
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
            ppid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
        if comm == "codex" or pid == want:
            return pid
        pid = ppid
    return want


def _end_turn(harness: str, m: dict, reason: str) -> dict | None:
    if harness == "codex":
        pid = _codex_pid(m)
        if pid:
            try:
                os.kill(pid, signal.SIGINT)
            except OSError:
                pass
        return None
    if harness == "agy":
        return {"terminationBehavior": "terminate"}
    return {"continue": False, "stopReason": reason}


# ================================================================ workers
def worker_step(sw: Swarm, name: str, harness: str, inp: dict) -> dict | None:
    with sw.locked():
        data = sw.load()
        m = data["members"].get(name)
        if m is None or not B.is_live(m) or m.get("attached"):
            return None
        if m.get("turn_kind") == "compact":
            if harness == "agy" and not m.get("compact_step"):  # its hook runs before the compaction itself
                m["compact_step"] = True
                sw.save(data)
                return None
            # a further step: "/compact" reached the model as text, and it must not go on working
            return _end_turn(harness, m, texts.COMPACT_ONLY)
        if m.get("self_switch"):
            return _end_turn(harness, m, texts.SELF_SWITCH_ENDED)
        if m.get("wait_ended") == WAIT_PENDING and m.get("wake_mode") in wake.PARKED:
            m["wait_ended"] = WAIT_CONSUMED
            sw.save(data)
            return _end_turn(harness, m, texts.WAIT_ENDED)
        if m.get("quota_stop"):  # the supervisor's: the plan is down to its reserve
            m["quota_stop"]["done"] = True
            sw.save(data)
            return _end_turn(harness, m, texts.RESERVE_ENDED)
        msgs = sw.messages()
        head = sw.head()
        hit = wake.nudge(name, m, msgs, head, B.registry(msgs))
        sw.save(data)
        if hit:
            return _context("PostToolUse", texts.head_line(head, int(m.get("last_read_seq") or 0)), harness)
    return None


def deliver(name: str, m: dict, msgs: list[dict], head: int, reg: dict, seqs: list[int]) -> str:
    """A ring delivered into the running conversation: agy's ring text per
    ring, then what the head hook says at the new execution's start."""
    lines = [texts.ring(s) for s in sorted(set(seqs))]
    if wake.nudge(name, m, msgs, head, reg):
        lines.append(texts.head_line(head, int(m.get("last_read_seq") or 0)))
    return "\n".join(lines)


def worker_stop(sw: Swarm, name: str, harness: str, inp: dict) -> dict | None:
    with sw.locked():
        data = sw.load()
        m = data["members"].get(name)
        if m is None or not B.is_live(m) or m.get("self_switch") or m.get("attached") or \
                m.get("turn_kind") == "compact" or (m.get("quota_stop") or {}).get("done"):
            return None  # calledSelfModelSwitch: no park, the supervisor resumes it on the new model
        msgs = sw.messages()
        head = sw.head()
        reg = B.registry(msgs)
        if m.get("wait_ended"):
            # the turn ended on swarm_wait: CheckStop with canBlock
            text = wake.check_stop(name, m, msgs, head, reg, can_block=True)
            if text:
                m["wait_ended"] = 0
                sw.save(data)
                return {"decision": "block", "reason": text}
            sw.save(data)
            return None
        rings, _ = wake.take_rings(m)  # a nudge never interrupts a turn; ParkOnStop covers it
        pos = wake.park_on_stop(name, m, msgs, head, reg)
        seqs = rings + ([pos] if pos else [])
        if not seqs:
            sw.save(data)
            return None
        reason = deliver(name, m, msgs, head, reg, seqs)
        sw.save(data)
    return {"decision": "block", "reason": reason}


# ================================================================ coordinator
def coordinator_swarm(session_id: str) -> Swarm | None:
    if not session_id:
        return None
    for sw in all_swarms():
        try:
            d = sw.load()
        except (OSError, ValueError):
            continue
        c = d["members"].get("coordinator") or {}
        if c.get("conversation_id") == session_id and not d.get("ended"):
            return sw
    return None


def _is_wait(cmd: str) -> bool:
    """Whether a shell command runs swarm_wait: a word of its first line (a
    heredoc body is text, not commands; quoted text is one word)."""
    line = (cmd or "").split("\n", 1)[0]
    try:
        lex = shlex.shlex(line, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        words = list(lex)
    except ValueError:
        words = line.split()
    return any(w == "swarm_wait" for w in words)


def _transcript_tail(path: str, nbytes: int = 2_000_000) -> list[dict]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - nbytes))
            raw = f.read().decode(errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for ln in raw:
        try:
            j = json.loads(ln)
        except ValueError:
            continue
        if isinstance(j, dict) and j.get("type") in ("user", "assistant"):
            out.append(j)
    return out


def silent_user_wait(transcript_path: str) -> str:
    """needsSilentUserWaitReminder over a Claude Code
    transcript: the id of the user prompt this turn answers when everything the
    coordinator did since is swarm_wait calls and no visible text; else ""."""
    entries = _transcript_tail(transcript_path)
    calls = 0
    for j in reversed(entries):
        msg = j.get("message") or {}
        content = msg.get("content")
        if j["type"] == "assistant":
            for c in content if isinstance(content, list) else []:
                if c.get("type") == "text" and (c.get("text") or "").strip():
                    return ""
                if c.get("type") == "tool_use":
                    if c.get("name") != "Bash" or not _is_wait((c.get("input") or {}).get("command", "")):
                        return ""
                    calls += 1
            continue
        if j.get("isMeta"):
            continue
        if isinstance(content, list) and any(c.get("type") == "tool_result" for c in content):
            continue
        origin = j.get("origin") or {}
        text = content if isinstance(content, str) else \
            "".join(c.get("text", "") for c in content or [] if isinstance(c, dict))
        if origin.get("kind") or text.lstrip().startswith("<task-notification>"):
            return ""  # a notification turn, not the user
        return str(j.get("uuid") or j.get("promptId") or "?") if calls else ""
    return ""


def coordinator_step(inp: dict) -> dict | None:
    sw = coordinator_swarm(inp.get("session_id") or "")
    if sw is None:
        return None
    cmd = ((inp.get("tool_input") or {}).get("command") or "") if inp.get("tool_name") == "Bash" else ""
    if _is_wait(cmd):
        prompt = silent_user_wait(inp.get("transcript_path") or "")
        if not prompt:
            return None
        with sw.edit() as d:
            c = d["members"]["coordinator"]
            if c.get("silent_reminded") == prompt:
                return None
            c["silent_reminded"] = prompt
        return _context("PostToolUse", texts.SILENT_WAIT_REMINDER)
    with sw.locked():
        data = sw.load()
        c = data["members"]["coordinator"]
        if c.get("wake_mode") in wake.PARKED:
            return None  # its background swarm_wait is the park; the wait delivers
        msgs = sw.messages()
        head = sw.head()
        hit = wake.nudge("coordinator", c, msgs, head, B.registry(msgs))
        sw.save(data)
    if hit:
        return _context("PostToolUse", texts.head_line(head, int(c.get("last_read_seq") or 0)))
    return None


def coordinator_stop(inp: dict) -> dict | None:
    sw = coordinator_swarm(inp.get("session_id") or "")
    if sw is None:
        return None
    waiting = any(t.get("status") == "running" and _is_wait(t.get("command") or "")
                  for t in inp.get("background_tasks") or [] if isinstance(t, dict))
    with sw.locked():
        data = sw.load()
        c = data["members"]["coordinator"]
        msgs = sw.messages()
        head = sw.head()
        reg = B.registry(msgs)
        if waiting:
            pos = wake.park_on_stop("coordinator", c, msgs, head, reg)
            if pos:
                wake.record_ring(c, wake.Ring("coordinator", c.get("conversation_id") or "", pos, False))
            sw.save(data)
            return None
        rings, nudges = wake.take_rings(c)
        pos = wake.park_on_stop("coordinator", c, msgs, head, reg)
        seqs = rings + nudges + ([pos] if pos else [])
        if seqs:
            reason = deliver("coordinator", c, msgs, head, reg, seqs)
            sw.save(data)
            return {"decision": "block", "reason": reason}
        live = [n for n, m in data["members"].items() if n != "coordinator" and B.is_live(m)]
        if live and int(c.get("no_wait_reminded") or 0) < head + 1 and not inp.get("stop_hook_active"):
            c["no_wait_reminded"] = head + 1
            sw.save(data)
            return {"decision": "block", "reason": texts.NO_WAIT_RUNNING}
        sw.save(data)
    return None


# ================================================================ entry
def main(argv: list[str]) -> int:
    event = argv[0] if argv else ""
    harness = "claude"
    if "--harness" in argv:
        i = argv.index("--harness")
        harness = argv[i + 1] if i + 1 < len(argv) else harness
    try:
        raw = sys.stdin.read()
        inp = json.loads(raw) if raw.strip() else {}
    except ValueError:
        inp = {}
    sw = None
    try:
        if event in ("step", "stop"):
            d = os.environ.get("SWARM_DIR")
            name = os.environ.get("SWARM_MEMBER")
            if not d or not name or not (Path(d) / "members.json").exists():
                return 0
            sw = Swarm(Path(d))
            if harness == "agy" and event == "stop" and inp.get("terminationReason") in AGY_STOP_SKIP:
                return 0
            fn = worker_step if event == "step" else worker_stop
            res = fn(sw, name, harness, inp)
            if harness == "agy" and res and res.get("decision") == "block":
                res = {"decision": "continue", "reason": res["reason"]}
            _out(res)
        elif event == "coordinator-step":
            _out(coordinator_step(inp))
        elif event == "coordinator-stop":
            _out(coordinator_stop(inp))
    except Exception:  # noqa: BLE001 — a hook must never break the harness's turn
        try:
            logs = sw.logs if sw else None
            if logs:
                with open(logs / "hooks.log", "a") as f:
                    f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + event + "\n" + traceback.format_exc())
        except OSError:
            pass
    return 0
