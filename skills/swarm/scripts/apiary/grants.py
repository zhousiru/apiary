"""Bypass grants, kept outside every worker's sandbox.

A sandboxed worker can write its swarm's directory (the board), members.json
included, so the `permissions` it has there are only what it asks for. The
supervisor runs a member with bypass only when this ledger also says so:
<state root>/grants/<swarm id>.json, which no sandbox can write (the state
root is not among a worker's writable roots; only the swarm's own directory
and its workspaces are). Whoever grants bypass (the coordinator, or a worker
that itself runs unsandboxed) writes it here; from inside a sandbox the write
fails, so the grant does.
"""
from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager

from .store import state_root


def _path(swarm_id: str):
    return state_root() / "grants" / f"{swarm_id}.json"


def granted(swarm_id: str, member: str) -> bool:
    try:
        return member in (json.loads(_path(swarm_id).read_text()).get("bypass") or [])
    except (OSError, ValueError, AttributeError):
        return False


@contextmanager
def _locked(swarm_id: str):
    p = _path(swarm_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(p) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            data = json.loads(p.read_text())
        except (OSError, ValueError):
            data = {}
        yield data
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, p)
    finally:
        os.close(fd)


def grant(swarm_id: str, members: list[str]) -> None:
    """Record bypass for members; raises OSError when the ledger cannot be
    written (a sandboxed caller)."""
    with _locked(swarm_id) as d:
        cur = list(d.get("bypass") or [])
        d["bypass"] = cur + [m for m in members if m not in cur]


def revoke(swarm_id: str, members: list[str]) -> None:
    """Drop members' bypass grants (best effort: a sandboxed caller cannot,
    and members.json already says auto, which the supervisor always honours)."""
    try:
        with _locked(swarm_id) as d:
            d["bypass"] = [m for m in d.get("bypass") or [] if m not in members]
    except OSError:
        pass
