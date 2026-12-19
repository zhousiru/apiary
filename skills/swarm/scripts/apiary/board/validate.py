"""Store-level validation, following agy's rules, plus
the worker name rules (validateWorkerName)."""

from __future__ import annotations

import re

from ..errors import (ERR_INVALID, ERR_KILLED, ERR_NOT_COORDINATOR, ERR_NOT_MEMBER, ERR_WORKER_CAP,
                      ToolError, goq, too_large, wrap)
from .channels import validate_post_channel
from .members import COORDINATOR, RUNNING, added_by, is_killed, is_live, phase

MAX_POST_BYTES = 65536
MAX_BRIEF_BYTES = 262144
MAX_WORKER_NAME = 24
MAX_MEMBER_NAME = 32
_WORKER_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def validate_live_member(members: dict, name: str) -> dict:
    """validateLiveMember: exists, not killed, running."""
    m = members.get(name)
    if m is None:
        raise wrap(ERR_NOT_MEMBER, goq(name))
    if is_killed(m):
        raise wrap(ERR_KILLED, goq(name))
    if phase(m) != RUNNING:
        raise ToolError(f"{ERR_INVALID}: {goq(name)} is {phase(m)}, not running", ERR_INVALID)
    return m


def validate_author(members: dict, name: str, conversation_id: str | None = None) -> dict:
    """validateAuthor."""
    m = validate_live_member(members, name)
    if conversation_id and m.get("conversation_id") and m["conversation_id"] != conversation_id:
        raise wrap(ERR_NOT_MEMBER, f"conversation {goq(conversation_id)} is not {goq(name)}")
    return m


def validate_post(members: dict, reg: dict, author: str, text: str, channel: str,
                  kind: str = "") -> None:
    """board.ValidatePost: kind, author, size, channel (in that order)."""
    if kind:
        raise ToolError(f"{ERR_INVALID}: kind {goq(kind)} may only be posted by AddMembers", ERR_INVALID)
    validate_author(members, author)
    n = len(text.encode())
    if n > MAX_POST_BYTES:
        raise too_large(n, MAX_POST_BYTES)
    validate_post_channel(channel, reg)


def validate_coordinator(members: dict, name: str) -> None:
    validate_live_member(members, name)
    if (members[name].get("role") or "") != COORDINATOR:
        raise wrap(ERR_NOT_COORDINATOR, f"{goq(name)} is not the coordinator")


def validate_kill(members: dict, actor: str, targets: list[str]) -> None:
    """board.ValidateKill: a live actor; each target exists; a worker may
    act only on the members it added."""
    validate_live_member(members, actor)
    for t in targets:
        if t not in members:
            raise wrap(ERR_NOT_MEMBER, goq(t))
    if actor == COORDINATOR:
        return
    for t in targets:
        if added_by(members[t]) != actor:
            raise wrap(ERR_NOT_COORDINATOR, f"{goq(t)} was not added by {goq(actor)}")


def validate_name(name: str) -> None:
    """board.ValidateName (store level)."""
    if not name:
        raise ToolError(f"{ERR_INVALID}: empty member name", ERR_INVALID)
    if len(name) > MAX_MEMBER_NAME:
        raise ToolError(f"{ERR_INVALID}: member name {goq(name)} is longer than {MAX_MEMBER_NAME}",
                        ERR_INVALID)
    if name == "all":
        raise ToolError(f"{ERR_INVALID}: member name \"all\" is reserved", ERR_INVALID)


def validate_worker_name(name: str) -> None:
    """manage_swarm validateWorkerName: no lowercasing."""
    if not name:
        raise ToolError("name is required")
    if name == "all":
        raise ToolError(f"{goq(name)} is the broadcast token: a worker named it would be woken by every "
                        "post and could never be addressed alone")
    if name == COORDINATOR:
        raise ToolError(f"{goq(name)} is the root conversation's roster name and cannot be given to a worker")
    if name.startswith("coordinator-"):
        raise ToolError(f"names starting with {goq('coordinator-')} are reserved for coordinators; name a "
                        "worker after its job")
    if len(name) > MAX_WORKER_NAME:
        raise ToolError(f"name {goq(name)} is longer than {MAX_WORKER_NAME} characters; name a worker "
                        "after its job")
    if not _WORKER_NAME.match(name):
        raise ToolError(f"name {goq(name)} must be lowercase letters, digits, - or _, starting with a letter "
                        f"or digit, so that @{name} addresses it")


def check_live_worker_cap(members: dict, adding: int, limit: int) -> None:
    """board.CheckLiveWorkerCap (agy's default limit is 0: no cap)."""
    if limit <= 0 or adding <= 0:
        return
    if adding > limit:
        raise wrap(ERR_WORKER_CAP, f"cannot add {adding} worker(s): limit is {limit}")
    live = sum(1 for n, m in members.items() if n != COORDINATOR and is_live(m))
    if live + adding > limit:
        raise wrap(ERR_WORKER_CAP, f"cannot add {adding} worker(s): swarm already has {live} live "
                                   f"worker(s) (limit {limit}); kill a finished worker to free a slot")


def validate_add_members(members: dict, reg: dict, adder: str, names: list[str], workspace_mode: str,
                         channels: list[str] | None, brief_bytes: int, brief_chan: str,
                         cap: int = 0) -> None:
    """board.ValidateAddMembers."""
    from ..errors import ERR_NAME_TAKEN
    from .channels import ALL, MAIN, validate_active_channel
    validate_live_member(members, adder)
    if not names:
        raise ToolError(f"{ERR_INVALID}: no members to add", ERR_INVALID)
    for n in names:
        validate_name(n)
        if workspace_mode not in ("", "share", "branch", "inherit"):
            raise ToolError(f"{ERR_INVALID}: member {goq(n)} has workspace mode {goq(workspace_mode)}",
                            ERR_INVALID)
    for c in channels or []:
        if c in ("", MAIN, ALL):
            continue
        validate_active_channel(c, reg)
    seen = set()
    for n in names:
        if n in seen:
            raise wrap(ERR_NAME_TAKEN, f"{goq(n)} appears twice")
        seen.add(n)
        if n in members:
            raise wrap(ERR_NAME_TAKEN, goq(n))
    if brief_bytes > MAX_BRIEF_BYTES:
        raise too_large(brief_bytes, MAX_BRIEF_BYTES)
    check_live_worker_cap(members, len(names), cap)
    validate_post_channel(brief_chan, reg)
