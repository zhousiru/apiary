"""Derived views shared by the CLI, the web board and the terminal board."""

from __future__ import annotations

import fcntl
import os
import time

from . import adapters, quota
from . import board as B
from .store import Swarm


def pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie is not alive
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


def supervisor_alive(sw: Swarm) -> bool:
    path = sw.dir / ".supervisor.lock"
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return True
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)
    return False


def member_state(name: str, m: dict, sup_alive: bool) -> str:
    """agy's states: killed / waiting (asleep on the board) / working (in a
    turn) / stopped (not loaded: here, the supervisor is down); plus apiary's
    attached (the user is in the member's conversation) and paused (out of
    quota; the supervisor resumes it)."""
    if B.is_killed(m):
        return "killed"
    if name == "coordinator":
        if m.get("harness") == "codex" and m.get("conversation_id"):
            idle = adapters.codex_idle(m["conversation_id"])
            if idle is True:
                return "waiting"
            if idle is False:
                return "working"
        return "waiting" if m.get("wake_mode") in ("mentions", "anything") else "working"
    if m.get("attached"):
        return "attached"
    if m.get("pid") and pid_alive(int(m["pid"])):
        return "paused" if paused_until(m) else "working"  # paused: being compacted
    if not sup_alive:
        return "stopped"
    if paused_until(m):
        return "paused"
    if not m.get("turns"):
        return "working"  # added, its first turn about to start
    return "waiting"


def paused_until(m: dict) -> str:
    """When a member out of quota is resumed (RFC 3339), "" when it is not."""
    p = m.get("quota_pause")
    if not isinstance(p, dict) or p.get("model") != m.get("model") or B.is_killed(m):
        return ""
    return quota.format_time(float(p.get("until") or 0))


def model_label(m: dict) -> str:
    return m.get("model") or m.get("harness") or "?"


def snapshot(sw: Swarm, since: int = 0) -> dict:
    data = sw.load()
    msgs = sw.messages()
    alive = supervisor_alive(sw)
    members = []
    for name, m in data["members"].items():
        members.append({
            "name": name,
            "state": member_state(name, m, alive),
            "role": m.get("role", "worker"),
            "harness": m.get("harness", ""),
            "model": model_label(m),
            "added_by": B.added_by(m),
            "channels": B.effective_channels(name, m),
            "workspace_mode": m.get("workspace_mode", "inherit"),
            "workspace": m.get("workspace", ""),
            "workdir": m.get("workdir", ""),
            "wake_mode": m.get("wake_mode", ""),
            "wait_since": m.get("wait_since", 0),
            "last_read_seq": m.get("last_read_seq", 0),
            "turns": m.get("turns", 0),
            "cost": round(float(m.get("cost") or 0), 4),
            "tokens": int(m.get("tokens") or 0),
            "last_error": m.get("last_error", ""),
            "quota_paused": bool(paused_until(m)),
            "conversation_id": m.get("conversation_id", ""),
            "killed": B.is_killed(m),
            "created": m.get("created", 0),
        })
    return {
        "swarm_id": data.get("swarm_id", sw.id),
        "title": data.get("title") or "",
        "cwd": data.get("cwd", ""),
        "created": data.get("created", 0),
        "head": sw.head(),
        "supervisor": alive,
        "channels": list(B.registry(msgs).values()),
        "members": members,
        "messages": [x for x in msgs if x["seq"] > since],
        "plan": sw.read_plan(),
        "now": time.time(),
    }
