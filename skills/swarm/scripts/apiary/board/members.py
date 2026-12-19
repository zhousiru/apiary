"""Member records, as agy's board.Member / filestore fileMember.

members.json member fields, in agy's order (fileMember = board.Member +
killed/model/host_instance_id):
  conversation_id, role, added_by (omitted for the coordinator), desired_state,
  desired_model, applied_model, workspace_mode, phase, workspace (a path,
  omitted when empty), channels (omitted when null), wake_mode, wait_since,
  last_read_seq, last_nudged_seq, last_park_blocked_seq, killed, model.
apiary keeps its own fields after these (harness, pid, turns, ...).
"""

from __future__ import annotations

RUNNING = "RUNNING"
KILLED_STATE = "KILLED"
COORDINATOR = "coordinator"

AGY_FIELDS = ("conversation_id", "role", "added_by", "desired_state", "desired_model",
              "applied_model", "workspace_mode", "phase", "workspace", "channels",
              "wake_mode", "wait_since", "last_read_seq", "last_nudged_seq",
              "last_park_blocked_seq", "killed", "model")
_OMIT_EMPTY = {"added_by", "desired_state", "desired_model", "applied_model",
               "workspace_mode", "phase", "workspace"}


def is_killed(m: dict) -> bool:
    return bool(m.get("killed")) or m.get("desired_state") == KILLED_STATE \
        or m.get("phase") == KILLED_STATE


def phase(m: dict) -> str:
    return m.get("phase") or RUNNING


def is_live(m: dict) -> bool:
    """Member.Live: not killed and its run state is RUNNING (or unset)."""
    return not is_killed(m) and phase(m) == RUNNING


def added_by(m: dict) -> str:
    """The adder; empty means the coordinator."""
    return m.get("added_by") or COORDINATOR


def mark_killed(m: dict) -> bool:
    """MarkKilled: False when the member was already fully killed."""
    if m.get("killed") and m.get("desired_state") == KILLED_STATE and m.get("phase") == KILLED_STATE:
        return False
    m["desired_state"] = KILLED_STATE
    m["phase"] = KILLED_STATE
    m["killed"] = True
    m["wake_mode"] = "working"
    return True


def ordered(m: dict) -> dict:
    """The record in agy's field order (empty omitempty fields dropped), then
    apiary's own fields."""
    out = {}
    for k in AGY_FIELDS:
        if k not in m:
            continue
        v = m[k]
        if k in _OMIT_EMPTY and v in (None, ""):
            continue
        if k == "channels" and v is None:
            continue
        out[k] = v
    for k, v in m.items():
        if k not in out and k not in AGY_FIELDS:
            out[k] = v
    return out


def new_member_row(*, conversation_id: str, role: str, adder: str, model: str,
                   workspace_mode: str, workspace: str, channels: list | None,
                   seq: int) -> dict:
    """board.NewMemberRow, with the cursors already advanced over the brief
    (agy evaluates the brief with the new rows present: Advance -> seq)."""
    return {
        "conversation_id": conversation_id,
        "role": role,
        "added_by": "" if adder == COORDINATOR else adder,
        "desired_state": RUNNING,
        "desired_model": model,
        "applied_model": model,
        "workspace_mode": workspace_mode or "inherit",
        "phase": RUNNING,
        "workspace": workspace,
        "channels": channels,
        "wake_mode": "working",
        "wait_since": seq,
        "last_read_seq": seq,
        "last_nudged_seq": seq,
        "last_park_blocked_seq": 0,
        "killed": False,
        "model": model,
    }
