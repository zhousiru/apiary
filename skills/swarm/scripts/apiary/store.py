"""On-disk swarm state, in agy's file-board format, guarded by flock.

One swarm directory (agy: <appData>/brain/<coordinator conv>/.system_generated/swarm):

    board.jsonl    one message per line, compact JSON in agy's field order:
                   {"seq","agent","text","time"[,"kind"][,"request_id"][,"channel"][,"control"]}
                   seq = the number of non-blank lines before it + 1 (agy's Head()).
    members.json   {"title", "members": {name: member}} (2-space indent, agy's member
                   field order, see board/members.py), then apiary's own top-level keys.
    plan.json      optional, written by the coordinator for the Overview
    logs/          one log per worker turn, plus supervisor.log
    workspaces/    share/branch working copies

Every append evaluates the post against the roster (wake.evaluate) under the
lock, so cursors and rings are always consistent with the board.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import time
from pathlib import Path

from . import board as B
from . import wake
from .clock import board_time, now, parse_board_time  # noqa: F401  (re-exported)
from .errors import ERR_RATE_LIMITED, ToolError

REQUEST_LOOKBACK = 64
RATE_PER_SEC = 10.0
RATE_BURST = 600.0


def state_root() -> Path:
    env = os.environ.get("APIARY_HOME")
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(xdg).expanduser() / "apiary"


def brain_dir() -> Path:
    """agy-compatible app data layout: <root>/brain/<id>/.system_generated/swarm/."""
    return state_root() / "brain"


def swarm_path(sid: str) -> Path:
    return brain_dir() / sid / ".system_generated" / "swarm"


def encode_message(msg: dict) -> str:
    """agy's board line: compact, raw UTF-8, no HTML escaping, field order."""
    out = {}
    for k in ("seq", "agent", "text", "time", "kind", "request_id", "channel", "control"):
        v = msg.get(k)
        if k in ("seq", "agent", "text", "time") or v not in (None, "", {}, []):
            out[k] = v
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def encode_roster(data: dict) -> str:
    """encoding/json.MarshalIndent(v, "", "  "): agy's order, HTML-escaped."""
    doc = {"title": data.get("title") or "",
           "members": {n: B.ordered(m) for n, m in data.get("members", {}).items()}}
    for k, v in data.items():
        if k not in doc:
            doc[k] = v
    s = json.dumps(doc, ensure_ascii=False, indent=2)
    return (s.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def coordinator_row(conversation_id: str, harness: str, model: str) -> dict:
    """backend.Create's coordinator row."""
    return {
        "conversation_id": conversation_id or "",
        "role": "coordinator",
        "desired_state": B.members.RUNNING,
        "desired_model": model,
        "applied_model": model,
        "workspace_mode": "inherit",
        "phase": B.members.RUNNING,
        "wake_mode": "working",
        "wait_since": 0,
        "last_read_seq": 0,
        "last_nudged_seq": 0,
        "last_park_blocked_seq": 0,
        "killed": False,
        "model": model,
        "harness": harness,
        "created": now(),
    }


class Swarm:
    def __init__(self, path: Path):
        self.dir = Path(path)
        self.id = self.dir.parent.parent.name
        self.board_path = self.dir / "board.jsonl"
        self.members_path = self.dir / "members.json"
        self.plan_path = self.dir / "plan.json"
        self.logs = self.dir / "logs"
        self.workspaces = self.dir / "workspaces"
        self._lock_path = self.dir / ".lock"
        self._lock_depth = 0
        self._cache_off = 0
        self._cache: list[dict] = []
        self._lines = 0

    # ---------------------------------------------------------------- create
    @classmethod
    def create(cls, cwd: str, coordinator: dict, defaults: dict) -> "Swarm":
        brain_dir().mkdir(parents=True, exist_ok=True)
        while True:
            sid = secrets.token_hex(4)
            path = swarm_path(sid)
            if path.parent.parent.exists():
                continue
            path.mkdir(parents=True)
            break
        sw = cls(path)
        sw.logs.mkdir()
        sw.workspaces.mkdir()
        sw.board_path.touch()
        data = {
            "title": "",
            "members": {"coordinator": coordinator_row(coordinator.get("session_id") or "",
                                                       coordinator.get("harness", "other"),
                                                       coordinator.get("model") or "")},
            "swarm_id": sid,
            "created": now(),
            "cwd": cwd,
            "defaults": defaults,
            "board_url": "",
        }
        with sw.locked():
            sw.save(data)
        return sw

    # ---------------------------------------------------------------- locking
    @contextlib.contextmanager
    def locked(self):
        if self._lock_depth:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return
        fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self._lock_depth = 1
        try:
            yield
        finally:
            self._lock_depth = 0
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    # ---------------------------------------------------------------- roster
    def load(self) -> dict:
        for _ in range(20):
            try:
                with open(self.members_path) as f:
                    return json.load(f)
            except json.JSONDecodeError:
                time.sleep(0.05)  # writer is mid-rename on an odd filesystem
        with open(self.members_path) as f:
            return json.load(f)

    def save(self, data: dict) -> None:
        tmp = self.members_path.with_suffix(".json.tmp")
        with open(tmp, "w") as f:
            f.write(encode_roster(data))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.members_path)

    _write_members = save  # older name

    @contextlib.contextmanager
    def edit(self):
        """Read-modify-write the roster under the lock."""
        with self.locked():
            data = self.load()
            yield data
            self.save(data)

    # ---------------------------------------------------------------- board
    def messages(self) -> list[dict]:
        """All board messages, read incrementally (a torn last line waits)."""
        try:
            size = self.board_path.stat().st_size
        except FileNotFoundError:
            return []
        if size < self._cache_off:  # truncated: start over
            self._cache_off, self._cache, self._lines = 0, [], 0
        if size > self._cache_off:
            with open(self.board_path, "rb") as f:
                f.seek(self._cache_off)
                chunk = f.read(size - self._cache_off)
            end = chunk.rfind(b"\n")
            if end >= 0:
                for line in chunk[: end + 1].split(b"\n"):
                    line = line.strip()
                    if not line:
                        continue
                    self._lines += 1
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(msg, dict) and isinstance(msg.get("seq"), int):
                        self._cache.append(msg)
                self._cache_off += end + 1
        return self._cache

    def _torn_tail(self) -> bytes:
        try:
            with open(self.board_path, "rb") as f:
                f.seek(self._cache_off)
                return f.read()
        except FileNotFoundError:
            return b""

    def head(self) -> int:
        """agy's Head(): the number of non-blank lines in board.jsonl."""
        self.messages()
        return self._lines + (1 if self._torn_tail().strip() else 0)

    def find_request(self, request_id: str) -> dict | None:
        """findRequest: the post carrying request_id among the last 64 lines."""
        if not request_id:
            return None
        for msg in reversed(self.messages()[-REQUEST_LOOKBACK:]):
            if msg.get("request_id") == request_id:
                return msg
        return None

    def append(self, agent: str, text: str, channel: str = "", *, kind: str = "",
               request_id: str = "", control: dict | None = None,
               data: dict | None = None) -> tuple[dict, list[wake.Ring]]:
        """Append one message and evaluate it (wake.evaluate): cursors advance,
        rings are recorded on the rung members' rows. Returns (msg, rings).
        With data (a roster already loaded under this lock), the roster is
        updated in place and saved."""
        with self.locked():
            old = self.find_request(request_id)
            if old is not None:
                return old, []
            msgs = self.messages()
            tail = self._torn_tail()
            seq = self._lines + (1 if tail.strip() else 0) + 1
            msg = {"seq": seq, "agent": agent, "text": text, "time": board_time()}
            if kind:
                msg["kind"] = kind
            if request_id:
                msg["request_id"] = request_id
            if channel and channel != B.MAIN:
                msg["channel"] = channel
            if control is not None:
                msg["control"] = control
            line = encode_message(msg) + "\n"
            if tail and not tail.endswith(b"\n"):
                line = "\n" + line
            with open(self.board_path, "a") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            msgs = self.messages()
            if data is None:
                data = self.load()
            members = data["members"]
            if control is not None:
                B.apply_control(members, control)
            rings = wake.evaluate(members, msg, B.registry(msgs))
            for r in rings:
                wake.record_ring(members[r.name], r)
            self.save(data)
        return msg, rings

    def post(self, author: str, text: str, channel: str = "", *, request_id: str = "") -> tuple[dict, list]:
        """board Store.Post for post_message: ValidatePost, the rate limiter,
        then append (all under the lock)."""
        with self.locked():
            old = self.find_request(request_id)
            if old is not None:
                return old, []
            data = self.load()
            B.validate_post(data["members"], B.registry(self.messages()), author, text, channel)
            _rate_limit(data)
            return self.append(author, text, channel, request_id=request_id, data=data)

    # ---------------------------------------------------------------- misc
    def write_plan(self, plan: dict) -> None:
        tmp = self.plan_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=1))
        os.replace(tmp, self.plan_path)

    def read_plan(self) -> dict | None:
        try:
            return json.loads(self.plan_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return None


def _rate_limit(data: dict) -> None:
    """board.RateLimiter: 10 tokens/s, burst 600, one per post."""
    t = now()
    st = data.get("rate_limit") or {}
    tokens = float(st.get("tokens", RATE_BURST))
    last = float(st.get("t", t))
    tokens = min(RATE_BURST, tokens + max(0.0, t - last) * RATE_PER_SEC)
    if tokens < 1:
        data["rate_limit"] = {"tokens": tokens, "t": t}
        raise ToolError(f"{ERR_RATE_LIMITED} (limit 600 posts a minute)", ERR_RATE_LIMITED)
    data["rate_limit"] = {"tokens": tokens - 1, "t": t}


def all_swarms() -> list[Swarm]:
    root = brain_dir()
    if not root.is_dir():
        return []
    paths = [p.parent for p in root.glob("*/.system_generated/swarm/members.json")]
    paths.sort(key=lambda p: (p / "members.json").stat().st_mtime, reverse=True)
    return [Swarm(p) for p in paths]


def live_workers(data: dict) -> list[str]:
    return [n for n, m in data["members"].items()
            if n != "coordinator" and not B.is_killed(m)]
