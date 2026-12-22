"""The `swarm` tool's actions, as agy's:
status, models, add, model, kill, title, channel (agy's JSON results and
texts), plus apiary's extras (schedule, plan, attach, list, doctor)."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import adapters, grants
from . import board as B
from . import models, quota, texts, view, wake, workspace
from .cli import (NO_SWARM, NOT_MEMBER, SCRIPTS, Flags, UsageError, actor_row, channel_arg,
                  ensure_supervisor, me, need, open_board, out_json, resolve)
from .errors import (ERR_INVALID, ERR_KILLED, ERR_NOT_MEMBER, ToolError, goq, too_large, wrap,
                     wrap_err)
from .store import Swarm, all_swarms, live_workers, now, swarm_path

ACTIONS = ("status", "models", "add", "model", "kill", "title", "channel")
COORD = B.COORDINATOR


def max_live_workers() -> int:
    """agy builds the tool with no cap (0); APIARY_MAX_LIVE_WORKERS sets one."""
    try:
        return int(os.environ.get("APIARY_MAX_LIVE_WORKERS") or 0)
    except ValueError:
        return 0


# ================================================================ helpers
def manager_of(data: dict, actor: str, targets: list[str], verb: str) -> None:
    """managerOf: live targets; a worker may act only on
    the workers it added (every violator listed)."""
    members = data["members"]
    if actor not in members:
        raise ToolError(NOT_MEMBER)
    for t in targets:
        m = members.get(t)
        if m is None:
            raise wrap(ERR_NOT_MEMBER, goq(t))
        if B.is_killed(m):
            raise wrap(ERR_KILLED, goq(t))
        if B.phase(m) != B.members.RUNNING:
            raise ToolError(f"{ERR_INVALID}: {goq(t)} is {B.phase(m)}, not running", ERR_INVALID)
    if actor == COORD:
        return
    bad = [f"@{t}" for t in targets if B.added_by(members[t]) != actor]
    if bad:
        raise ToolError(f"you may {verb} only the workers you added, not {', '.join(bad)}; ask @{COORD} on "
                        "the board")


# apiary: what a worker may run with. Only the coordinator (the user's own
# session) grants more than a worker has itself; ordered lowest first.
PERMISSIONS = ("auto", "bypass")
MCP_MODES = adapters.MCP_MODES


def own_permissions(m: dict) -> str:
    return m.get("permissions") or "auto"


def own_mcp(m: dict) -> str:
    return adapters.worker_mcp(m.get("mcp") or "browser")


EFFORTS = ("low", "medium", "high", "xhigh", "max")


def apply_effort(model: str, effort: str) -> tuple[str, str]:
    """apiary: a worker's thinking level. agy names it in the model slug, so the
    model becomes that variant; Claude (--effort) and Codex
    (model_reasoning_effort) keep the model and take the level per turn."""
    effort = (effort or "").strip().lower()
    if not effort:
        return model, ""
    if effort not in EFFORTS:
        raise UsageError("--effort is low, medium, high, xhigh or max")
    harness, bare = models.split(model)
    if harness == "agy":
        slug = adapters.agy_effort_slug(bare, effort)
        known = [s for s, _ in adapters.ADAPTERS["agy"].catalog()]
        if known and slug not in known:
            levels = sorted({s.rpartition("-")[2] for s in known if s.rpartition("-")[0] == slug.rpartition("-")[0]})
            raise ToolError(f"agy has no {effort} variant of {bare}: its levels are {', '.join(levels) or 'none'}")
        return f"agy:{slug}", ""
    if harness == "codex" and effort == "max":
        raise ToolError("codex takes effort low, medium, high or xhigh")
    return model, effort


def check_grant(actor: str, actor_m: dict, perms: str = "", mcp: str = "") -> None:
    """A worker may give the workers it adds or manages at most its own
    permissions and MCP servers; bypass comes only from the coordinator."""
    if actor == COORD:
        return
    own = own_permissions(actor_m)
    if perms and PERMISSIONS.index(perms) > PERMISSIONS.index(own):
        raise ToolError(f"you run with permissions {own} and cannot give a worker {perms}: only @{COORD} grants "
                        f"{perms}; ask @{COORD} on the board, saying which worker needs it and why")
    own_m = own_mcp(actor_m)
    if mcp and MCP_MODES.index(mcp) > MCP_MODES.index(own_m):
        raise ToolError(f"you run with mcp {own_m} and cannot give a worker mcp {mcp}, more than your own; ask "
                        f"@{COORD} on the board")


GRANT_SANDBOXED = ("cannot grant permissions bypass from inside a sandbox: the grant is recorded outside every "
                   "worker's sandbox; run this command with escalated permissions (outside the sandbox)")


def grant_bypass(sw: Swarm, names: list[str]) -> None:
    try:
        grants.grant(sw.id, names)
    except OSError:
        raise ToolError(GRANT_SANDBOXED)


def refuse_coordinator_target(actor: str, name: str, verb: str) -> None:
    if actor != COORD and name == COORD:
        raise ToolError(f"you cannot {verb} @{COORD}; you may {verb} only the workers you added")


def numbered_copy_names(members: dict, base: str) -> list[str]:
    """Every non-coordinator member named <base>-<k>, sorted by k."""
    out = []
    for n, m in members.items():
        if (m.get("role") or "") == COORD:
            continue
        cp = B.copy_prefix(n)
        if cp and cp[0] == base:
            out.append((cp[1], n))
    return [n for _, n in sorted(out)]


def kill_target_names(members: dict, name: str, caller_is_coordinator: bool) -> list[str]:
    m = members.get(name)
    if m is not None:
        if (m.get("role") or "") == COORD:
            if caller_is_coordinator:
                raise ToolError("the coordinator is this conversation and cannot be killed")
            raise ToolError(f"@{name} is the coordinator and cannot be killed")
        return [name]
    copies = numbered_copy_names(members, name)
    if not copies:
        raise ToolError(f"no swarm member named {goq(name)}")
    return copies


def model_target_names(members: dict, name: str, actor: str) -> list[str]:
    if name == "all":
        out = sorted(n for n, m in members.items() if n != COORD and n != actor and B.is_live(m)
                     and (actor == COORD or B.added_by(m) == actor))
        if not out:
            raise ToolError("no live workers to switch")
        return out
    m = members.get(name)
    if m is not None:
        if B.is_killed(m):
            raise ToolError(f"{goq(name)} was killed and cannot be revived; add a new worker instead")
        return [name]
    copies = numbered_copy_names(members, name)
    if not copies:
        raise ToolError(f"no swarm member named {goq(name)}")
    live = [n for n in copies if not B.is_killed(members[n])]
    if not live:
        raise ToolError(f"all {goq(name)} workers were killed and cannot be revived; add new workers instead")
    return live


def _last_posts(msgs: list[dict]) -> dict[str, dict]:
    last: dict[str, dict] = {}
    for x in msgs:
        last[x.get("agent", "")] = x
    return last


def channels_list(data: dict, reg: dict) -> list[dict]:
    out = []
    for c in sorted(reg):
        e = reg[c]
        row = {"name": c}
        if e.get("topic"):
            row["topic"] = e["topic"]
        row["created_by"] = e.get("created_by") or ""
        if e.get("archived"):
            row["archived"] = True
        row["members"] = sum(1 for m in data["members"].values() if not B.is_killed(m)
                             and isinstance(m.get("channels"), list) and c in m["channels"])
        out.append(row)
    return out


# ================================================================ status
def cmd_status(flags: Flags) -> str:
    sw = resolve(flags)
    if not sw:
        return out_json({"status": NO_SWARM})
    actor = me()
    note = ensure_supervisor(sw) if live_workers(sw.load()) else ""
    data = sw.load()
    msgs = sw.messages()
    reg = B.registry(msgs)
    alive = view.supervisor_alive(sw)
    last = _last_posts(msgs)
    rows = []
    for name in sorted(data["members"]):
        m = data["members"][name]
        row = {"name": name, "role": B.role_of(name, m) or "worker", "model": m.get("model") or "",
               "state": view.member_state(name, m, alive), "killed": B.is_killed(m),
               "last_read_seq": int(m.get("last_read_seq") or 0)}
        lp = last.get(name)
        if lp:
            row["last_post_seq"] = lp["seq"]
            row["last_post_time"] = lp.get("time", "")
        if m.get("workspace"):
            row["workspace"] = m["workspace"]
        if name != COORD and (m.get("role") or "") != COORD:
            row["permissions"] = own_permissions(m)  # apiary
            row["mcp"] = own_mcp(m)
            if m.get("effort"):
                row["effort"] = m["effort"]
        if m.get("tokens"):
            row["tokens"] = int(m["tokens"])  # apiary: agy reports tokens, not a cost
        if m.get("last_error") and not B.is_killed(m):
            # apiary: agy shows a failed turn in the worker's conversation; here it is the only place
            row["error"] = str(m["last_error"])[:300]
        if row["state"] == "paused":
            row["resumes"] = view.paused_until(m)
            if m["quota_pause"].get("lines"):
                row["paused_for"] = "the quota reserve (swarm reserve)"
        if reg:
            row["channels"] = B.effective_channels(name, m)
            row["unread"] = B.unread_count(name, m, msgs, reg)
        rows.append(row)
    out: dict = {"title": data.get("title") or "", "board": str(sw.dir)}
    if actor == COORD:
        out["open_board"] = open_board(sw)
        out["default_permissions"] = (data.get("defaults") or {}).get("permissions") or "auto"
    out.update({"head": sw.head(), "tail_from_seq": 0, "members": rows})
    if reg:
        out["channels"] = channels_list(data, reg)
    if note:
        out["note"] = note
    return out_json(out)


# ================================================================ models
def cmd_models(flags: Flags) -> str:
    sw = resolve(flags)
    data = sw.load() if sw else None
    return out_json(models.models_result(sw, data, flags.bool("all", False)))


# ================================================================ add
def body_sep(text: str) -> str:
    """bodySep: a newline before a body that opens with a code fence."""
    return "\n" if B.parse_fence_line(text, 0, False, "", 0)[0] else " "


def worker_names(name: str, n: int) -> list[str]:
    B.validate_worker_name(name)
    if n < 0:
        raise ToolError(f"n must be at least 1, got {n}")
    if n <= 1:
        return [name]
    out = [f"{name}-{i}" for i in range(1, n + 1)]
    for x in out:
        B.validate_worker_name(x)
    return out


def resolve_add_plan(name: str, brief: str, tasks: list[str], n: int) -> tuple[list[str], list[str], str, bool]:
    """(names, per-worker assignments, the board post,
    homogeneous copies)."""
    if n < 0:
        raise ToolError(f"n must be at least 1, got {n}")
    if tasks:
        if n != 0 and n != len(tasks):
            raise ToolError(f"n ({n}) must match len(tasks) ({len(tasks)}), or omit n")
        for i, t in enumerate(tasks):
            if not t.strip():
                raise ToolError(f"tasks[{i}] is empty: every worker needs an assignment")
        names = worker_names(name, len(tasks))
        assigns = [f"Assigned slice:{body_sep(t)}{t}\n\n{brief}" if brief else t for t in tasks]
        if len(tasks) == 1:
            post = f"@{name}{body_sep(assigns[0])}{assigns[0]}"
        else:
            post = f"@{name}{body_sep(brief)}{brief}\n\nAssigned slices:" if brief else \
                f"@{name} Assigned slices:"
            for nm, t in zip(names, tasks):
                post += f"\n- @{nm}:{body_sep(t)}{t}"
        return names, assigns, post, False
    names = worker_names(name, n)
    if brief == "":
        raise ToolError("brief is required: a worker starts fresh and does nothing without one")
    return names, [brief] * len(names), f"@{name}{body_sep(brief)}{brief}", len(names) > 1


def _provisional_roster(flags: Flags) -> tuple[Swarm | None, dict]:
    sw = resolve(flags)
    if sw:
        return sw, sw.load()
    caller = adapters.detect_caller()
    harness = caller["harness"] if caller["harness"] in adapters.ADAPTERS else \
        os.environ.get("APIARY_DEFAULT_HARNESS", "claude")
    return None, {"members": {COORD: {"role": COORD, "harness": caller["harness"]}},
                  "defaults": {"harness": harness, "model": ""}, "cwd": os.getcwd()}


def cmd_add(flags: Flags) -> str:
    actor = me()
    name = flags.str("name")
    brief = flags.str("brief")
    if not brief and flags.str("brief_file"):
        brief = Path(flags.str("brief_file")).read_text()
    tasks = flags.list("task", split=False) + flags.list("tasks", split=False)
    n = flags.int("n", 0) or 0
    nb = len(brief.encode())
    if nb > B.MAX_BRIEF_BYTES:
        raise too_large(nb, B.MAX_BRIEF_BYTES)
    for t in tasks:
        if len(t.encode()) > B.MAX_BRIEF_BYTES:
            raise too_large(len(t.encode()), B.MAX_BRIEF_BYTES)
    names, assigns, post, copies = resolve_add_plan(name, brief, tasks, n)
    if len(post.encode()) > B.MAX_BRIEF_BYTES:
        raise too_large(len(post.encode()), B.MAX_BRIEF_BYTES)
    sw, data = _provisional_roster(flags)
    if sw is not None and data.get("ended"):
        raise ToolError(f"swarm {sw.id} has ended; leave --swarm off to start a new one")
    known = [COORD] + names + [x for x, m in data["members"].items() if B.is_live(m)]
    B.check_placeholder_mentions(brief, known)
    for t in tasks:
        B.check_placeholder_mentions(t, known)
    ws_kind = flags.str("workspace") or "inherit"
    if ws_kind not in ("inherit", "share", "branch"):
        raise ToolError(f"workspace must be inherit, share or branch, got {goq(ws_kind)}")
    model = models.resolve(flags.str("model"), data, actor)
    model, effort = apply_effort(model, flags.str("effort"))
    models.check_quota(sw, model)
    harness, _ = models.split(model)
    ad = adapters.ADAPTERS[harness]
    fork = flags.str("fork").strip()
    fork = fork[1:] if fork.startswith("@") else fork
    if fork and fork != COORD and fork not in data["members"]:
        raise ToolError(f"cannot fork {goq(fork)}: no swarm member with that name")
    # ensureSwarm / workerSwarm
    if actor == COORD:
        sw = sw or resolve(flags, create=True)
        data = sw.load()
    else:
        if sw is None:
            raise ToolError("no swarm yet; only the coordinator can start one")
        if actor not in data["members"]:
            raise ToolError(NOT_MEMBER)
        if B.is_killed(data["members"][actor]):
            raise ToolError("you were killed and cannot add workers: member was killed")
    for nm in names:
        if nm in data["members"]:
            raise ToolError(f"the swarm already has a member named {goq(nm)}")
    B.check_live_worker_cap(data["members"], len(names), max_live_workers())
    adder = data["members"][actor]
    # apiary: the coordinator's adds take the swarm default; a worker's helpers
    # take the worker's own settings, and may never get more (check_grant).
    if actor == COORD:
        perms = flags.str("permissions") or (data.get("defaults") or {}).get("permissions") or "auto"
        mcp = flags.str("mcp") or "browser"
    else:
        perms = flags.str("permissions") or own_permissions(adder)
        mcp = flags.str("mcp") or own_mcp(adder)
    if perms not in PERMISSIONS:
        raise UsageError("--permissions is auto or bypass")
    if mcp not in MCP_MODES:
        raise UsageError("--mcp is browser, none or all")
    check_grant(actor, adder, perms, mcp)
    if perms == "bypass":
        grant_bypass(sw, names)
    # fork source (apiary: same harness, a known conversation)
    fork_conv = ""
    if fork and harness == "agy":
        raise ToolError(f"cannot fork {goq(fork)} into an agy worker: agy cannot fork a conversation; "
                        "leave fork unset, so the helper starts fresh from its brief")
    if fork:
        src = data["members"].get(fork) or {}
        if fork == COORD and actor == COORD:
            caller = adapters.detect_caller()
            src_h, fork_conv = caller["harness"], caller["session_id"] or src.get("conversation_id", "")
        else:
            src_h, fork_conv = models.harness_of(src), src.get("conversation_id", "")
        if not fork_conv:
            raise ToolError(f"cannot fork {goq(fork)}: its conversation id is unknown (has it run a turn?)")
        if src_h != harness:
            raise ToolError(f"cannot fork {goq(fork)} ({src_h}) into a {harness} worker: a fork needs the "
                            f"same harness; leave the model unset or pick a {src_h} model")
    # channels (addChannels)
    reg = B.registry(sw.messages())
    explicit = flags.list("channels") if flags.has("channels") else None
    if explicit is not None:
        explicit = [channel_arg(c) for c in explicit if channel_arg(c)]
        for c in explicit:
            if c not in ("", B.MAIN, B.ALL):
                B.validate_post_channel(c, reg)
    chans = B.inherit_channels(explicit, adder if actor != COORD else None)
    brief_chan = B.home_channel_in(chans, reg)
    # workspaces (outside the lock: git can be slow)
    base_dir = (adder.get("workdir") if actor != COORD else "") or data["cwd"]
    made: list[tuple[str, str, str]] = []
    try:
        for nm in names:
            if ws_kind == "inherit":
                made.append((nm, base_dir, ""))
            else:
                dest = sw.workspaces / nm
                wd = workspace.create(ws_kind, base_dir, dest, f"swarm/{sw.id}/{nm}")
                made.append((nm, wd, str(dest)))
    except workspace.WorkspaceError as e:
        grants.revoke(sw.id, names)
        for nm, _, dest in made:
            if dest:
                workspace.remove(ws_kind, base_dir, Path(dest), f"swarm/{sw.id}/{nm}", keep_branch=False)
        raise ToolError(f"failed to add {goq(names[0])} to the swarm: {e}")
    with sw.locked():
        data = sw.load()
        try:
            B.validate_add_members(data["members"], B.registry(sw.messages()), actor, names, ws_kind,
                                   chans, len(post.encode()), brief_chan, max_live_workers())
        except ToolError:
            grants.revoke(sw.id, names)
            for nm, _, dest in made:
                if dest:
                    workspace.remove(ws_kind, base_dir, Path(dest), f"swarm/{sw.id}/{nm}", keep_branch=False)
            raise
        msg, _ = sw.append(actor, post, brief_chan, kind=wake.BRIEF,
                           request_id=flags.str("request_id") or str(uuid.uuid4()), data=data)
        seq = int(msg["seq"])
        convs = []
        for i, (nm, wd, dest) in enumerate(made):
            conv = ad.new_conversation_id()
            convs.append(conv)
            row = B.new_member_row(conversation_id=conv, role="worker", adder=actor, model=model,
                                   workspace_mode=ws_kind, workspace=wd if ws_kind != "inherit" else "",
                                   channels=list(chans) if isinstance(chans, list) else None, seq=seq)
            row.update({
                "harness": harness, "permissions": perms, "mcp": mcp, "effort": effort, "workdir": wd, "ws_path": dest,
                "fork_src": fork_conv, "fork_name": fork,
                "first_message": texts.first_message(nm, seq, assigns[i],
                                                     copy=(i + 1, len(names), name) if copies else None,
                                                     fork_src=fork,
                                                     fork_src_killed=bool(fork and fork != COORD and B.is_killed(
                                                         data["members"].get(fork) or {}))),
                "brief_seq": seq, "turns": 0, "cost": 0.0, "created": now(),
            })
            data["members"][nm] = row
        sw.save(data)
    sup_note = ensure_supervisor(sw)
    # the result
    note = (f"The brief is on the board as #{seq} in #{brief_chan}, the new workers' home channel, which is "
            "where their posts go by default.") if brief_chan else \
        f"The brief is on the board as #{seq}, where every member of the swarm can read it."
    board_ref = open_board(sw) if actor == COORD else ""
    if actor == COORD:
        if board_ref:
            note += (" When you reply to the user, end with open_board, exactly as given, on its own line, so "
                     "they can open the live board.")
    else:
        note += (f" You added it, so its results are yours to integrate: a post that names @{actor} wakes you, "
                 f"so if the brief does not already say so, post to @{' @'.join(names)} now telling it to "
                 f"report back to @{actor} by name (not @{COORD}) when it is done, and swarm_wait for it. You "
                 "may kill it or switch its model; killing you does not kill it, so kill it yourself once its "
                 "work is done and integrated.")
    if flags.str("model") and not models.is_suggested(model):
        sug = ", ".join(x["name"] for x in models.suggested())
        note += (f" {model} is not a suggested worker model ({sug}). Keep it if the user asked for it; "
                 "otherwise prefer a suggested one.")
    if ws_kind != "inherit":
        note += (" Each worker works in its own workspace, which kill deletes: land its work first (uploaded "
                 "for review, or its branch merged into your working copy), and push to a remote only when "
                 "the user asks.")
    sn = ad.sandbox_note(perms)
    if sn:
        note += f" Note: {sn}."
    if sup_note:
        note += " " + sup_note
    if perms == "bypass":
        note += f" {'It runs' if len(names) == 1 else 'They run'} with permissions bypass: no sandbox."
    disp = {x["name"]: x["display_name"] for x in models.catalog(True)}.get(model, "")
    out: dict = {"status": "added"}
    if len(names) == 1:
        out.update({"name": names[0], "model": model})
        if disp:
            out["model_display_name"] = disp
        out["conversation_id"] = convs[0]
        if made[0][1]:
            out["workspace"] = made[0][1]
    else:
        out.update({"names": names, "model": model})
        if disp:
            out["model_display_name"] = disp
        out["conversation_ids"] = convs
        if ws_kind != "inherit":
            out["workspaces"] = [wd for _, wd, _ in made]
    out.update({"permissions": perms, "mcp": mcp})
    if board_ref:
        out["open_board"] = board_ref
    out["note"] = note
    return out_json(out)


# ================================================================ permissions
def cmd_permissions(flags: Flags) -> str:
    """apiary: swarm permissions --mode auto|bypass [--name a,b]: change
    workers' permissions (from their next turn), or, with no name, the swarm
    default for later adds (coordinator only)."""
    mode = flags.str("mode").strip().lower()
    if mode not in PERMISSIONS:
        raise UsageError("--mode is auto or bypass")
    actor = me()
    names = [x[1:] if x.startswith("@") else x for x in (n.strip() for n in flags.list("name")) if x]
    if not names:
        if actor != COORD:
            raise ToolError(f"only @{COORD} sets the swarm's default permissions; pass name to change the "
                            "workers you added")
        sw = resolve(flags, create=True)
        with sw.edit() as d:
            d.setdefault("defaults", {})["permissions"] = mode
        note = (f"Workers added from now on run with permissions {mode} unless add sets permissions; workers "
                "already running keep theirs: pass name to change them.")
        return out_json({"status": "set", "default_permissions": mode, "note": note})
    sw = resolve(flags)
    if sw is None:
        raise ToolError(f"no swarm member named {goq(names[0])}")
    data = sw.load()
    actor_m = actor_row(data, actor)
    targets: list[str] = []
    for nm in names:
        if nm == COORD and actor == COORD:
            raise ToolError("you are the coordinator, the user's own session: its permissions are your "
                            "harness's; the swarm cannot change them")
        refuse_coordinator_target(actor, nm, "change the permissions of")
        for t in model_target_names(data["members"], nm, actor):
            if t not in targets:
                targets.append(t)
    manager_of(data, actor, targets, "change the permissions of")
    check_grant(actor, actor_m, mode)
    if mode == "bypass":
        grant_bypass(sw, targets)
    else:
        grants.revoke(sw.id, targets)
    busy, notes = [], []
    with sw.edit() as d:
        for t in targets:
            m = d["members"][t]
            m["permissions"] = mode
            if m.get("pid") and view.pid_alive(int(m["pid"])):
                busy.append(t)
            ad = adapters.ADAPTERS.get(models.harness_of(m))
            sn = ad.sandbox_note(mode) if ad else ""
            if sn and sn not in notes:
                notes.append(sn)
    note = f"From its next turn, each runs with permissions {mode}"
    note += " (no sandbox)." if mode == "bypass" else " (sandboxed)."
    if busy:
        note += f" {', '.join('@' + b for b in busy)} {'is' if len(busy) == 1 else 'are'} mid-turn: the change " \
                "applies when that turn ends."
    note += " If a worker is waiting on this, post to it so it retries."
    for sn in notes:
        note += f" Note: {sn}."
    out: dict = {"status": "set"}
    if len(targets) == 1:
        out["name"] = targets[0]
    else:
        out["names"] = targets
    out.update({"permissions": mode, "note": note})
    return out_json(out)


# ================================================================ model
def cmd_model(flags: Flags) -> str:
    name = flags.str("name").strip()
    name = name[1:] if name.startswith("@") else name
    spec = flags.str("model")
    sw = resolve(flags)
    if sw is None:
        raise ToolError(f"no swarm member named {goq(name)}")
    actor = me()
    data = sw.load()
    actor_row(data, actor)
    if not name or name == actor:
        if not spec:
            raise ToolError("model is required when switching your own model")
        if actor == COORD:
            # apiary: the coordinator is the user's own session; its harness owns its model.
            raise ToolError("you are the coordinator, the user's own session: switch your model in your "
                            "harness (/model); the swarm cannot change it")
        model = models.resolve(spec, data, actor)
        model, effort = apply_effort(model, flags.str("effort"))
        models.check_quota(sw, model)
        with sw.edit() as d:
            m = d["members"][actor]
            if effort:
                m["effort"] = effort
            _same_harness(actor, m, model)
            m["desired_model"] = model
            m["notice"] = texts.self_model_switch_notice(False, model)
            m["revive"] = True
            m["self_switch"] = True  # the wait check hook ends the turn; it resumes on the new model
        return out_json({"status": "switched", "name": actor, "model": model})
    refuse_coordinator_target(actor, name, "switch the model of")
    targets = model_target_names(data["members"], name, actor)
    manager_of(data, actor, targets, "switch the model of")
    model = models.resolve(spec, data, actor)
    model, effort = apply_effort(model, flags.str("effort"))
    # apiary: naming the model a worker is paused on means "try it now" (the
    # user bought credits or changed plan before the reset)
    if not all((data["members"][t].get("quota_pause") or {}).get("model") == model for t in targets):
        models.check_quota(sw, model)
    bulk = name not in data["members"]
    switched, skipped = [], {}
    with sw.edit() as d:
        for t in targets:
            m = d["members"][t]
            try:
                p = m.get("quota_pause") or {}
                if p.get("lines") and p.get("model") == model:
                    raise ToolError(f"worker {goq(t)} is paused to keep the last of the plan's quota; "
                                    "swarm reserve --percent 0 --weekly 0 lets workers use it")
                if m.get("pid") and view.pid_alive(int(m["pid"])):
                    raise ToolError(f"worker {goq(t)} is mid-turn; switch its model once status shows it "
                                    "waiting")
            except ToolError as e:
                if not bulk:
                    raise
                skipped[t] = str(e)
                continue
            if models.split(model)[0] != models.harness_of(m):
                hand_off(sw, t, m, model)
            m["desired_model"] = m["applied_model"] = m["model"] = model
            if effort:
                m["effort"] = effort
            m.pop("quota_pause", None)
            m["notice"] = texts.model_switch_notice(actor, model)
            m["revive"] = True
            switched.append(t)
    if switched:
        ensure_supervisor(sw)
    out: dict = {"status": "switched"}
    if bulk:
        out["names"] = switched
        if skipped:
            out["skipped"] = skipped
    else:
        out["name"] = switched[0]
    out["model"] = model
    return out_json(out)


def hand_off(sw, n: str, m: dict, model: str) -> None:
    """Another harness cannot resume the conversation: the part starts afresh
    there, on the old brief and workspace, with the old turns' logs to read."""
    def turn(p: Path) -> tuple[int, int]:
        parts = p.name.split(".")
        return (int(parts[1]) if parts[1].isdigit() else 0, len(parts))
    logs = sorted(sw.logs.glob(f"{n}.*.log"), key=turn)
    brief = m.setdefault("brief_message", m.get("first_message") or texts.first_message(
        n, int(m.get("brief_seq") or 0), m.get("brief") or ""))
    m["first_message"] = texts.handoff(m.get("model") or models.harness_of(m), [str(p) for p in logs], brief)
    h = models.split(model)[0]
    m.update({"harness": h, "conversation_id": adapters.ADAPTERS[h].new_conversation_id(), "started": False,
              "fork_src": "", "compacted": False, "quota_checked_model": None})
    m.pop("quota_stop", None)


def _same_harness(name: str, m: dict, model: str) -> None:
    h = models.harness_of(m)
    nh, _ = models.split(model)
    if h and nh != h:
        raise ToolError(f"{goq(name)} runs on {h}; switching it to {nh} would lose its conversation: pick a "
                        f"{h} model, or add a new worker")


# ================================================================ kill
def _stop_turn(pid: int) -> None:
    if not pid or not view.pid_alive(pid):
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    for _ in range(50):
        if not view.pid_alive(pid):
            return
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def cmd_kill(flags: Flags) -> str:
    name = flags.str("name").strip()
    name = name[1:] if name.startswith("@") else name
    sw = resolve(flags)
    if sw is None:
        raise ToolError(f"no swarm member named {goq(name)}")
    actor = me()
    refuse_coordinator_target(actor, name, "kill")
    data = sw.load()
    actor_row(data, actor)
    targets = kill_target_names(data["members"], name, actor == COORD)
    manager_of(data, actor, targets, "kill")
    notes = _kill(sw, targets)
    out: dict = {"status": "killed"}
    if len(targets) == 1:
        out["name"] = targets[0]
    else:
        out["names"] = targets
    if notes:
        out["note"] = "; ".join(notes) + "."
    return out_json(out)


def _kill(sw: Swarm, targets: list[str]) -> list[str]:
    rows = {}
    with sw.edit() as d:
        for t in targets:
            m = d["members"][t]
            B.mark_killed(m)
            m["killed_at"] = now()
            rows[t] = dict(m)
        cwd = d.get("cwd", "")
    notes = []
    for t in targets:
        m = rows[t]
        _stop_turn(int(m.get("pid") or 0))
        if m.get("ws_path"):
            r = workspace.remove(m.get("workspace_mode") or "", m.get("workdir") or cwd, Path(m["ws_path"]),
                                 f"swarm/{sw.id}/{t}")
            if r:
                notes.append(f"@{t}: {r}")
    return notes


# ================================================================ end
END_NOTE = ("This swarm has ended: its board stays on disk ({board}), and the next add starts a new swarm with its "
            "own board, title and member names. To read this one later, pass --swarm {sid} (swarm list shows "
            "every swarm).")


def cmd_end(flags: Flags) -> str:
    """apiary: swarm end: finish the current swarm, so the user's next,
    unrelated task gets a fresh board instead of this one's history and names.
    Kills the workers still live."""
    if me() != COORD:
        raise ToolError(f"only @{COORD} ends the swarm")
    sw = resolve(flags)
    if sw is None:
        raise ToolError(NO_SWARM)
    data = sw.load()
    live = live_workers(data)
    notes = _kill(sw, live) if live else []
    with sw.edit() as d:
        d["ended"] = now()
    out: dict = {"status": "ended", "swarm": sw.id, "title": data.get("title") or ""}
    if live:
        out["killed"] = live
    out["note"] = END_NOTE.format(board=sw.dir, sid=sw.id) + (" " + "; ".join(notes) + "." if notes else "")
    return out_json(out)


# ================================================================ title
def cmd_title(flags: Flags) -> str:
    title = flags.str("title")
    if title == "":
        raise ToolError("title is required")
    actor = me()
    if actor == COORD:
        sw = resolve(flags, create=True)
        with sw.edit() as d:
            d["title"] = title
        return out_json({"status": "titled", "title": title})
    sw = resolve(flags)
    if sw is None:
        raise ToolError("no swarm yet; the coordinator creates it")
    data = sw.load()
    actor_row(data, actor)
    try:
        B.validate_coordinator(data["members"], actor)
    except ToolError as e:
        raise wrap_err("failed to set the swarm title", e)
    return out_json({"status": "titled", "title": title})


# ================================================================ board
BOARD_LAN_NOTE = ("The board is on the network: anyone who can reach this machine and has the full link can "
                  "open it, and the t= token in the link is its only lock. Give the link only to the user; turn "
                  "it off with board{lan:false} when they no longer need it.")


def cmd_board(flags: Flags) -> str:
    """apiary: swarm board [--lan true|false]: the live board's link, and
    whether it is reachable from other devices on the network (the coordinator
    turns that on when the user asks to open the board on another device)."""
    sw = resolve(flags)
    if sw is None:
        raise ToolError("no swarm yet; add a worker to start one")
    actor = me()
    if not flags.has("lan"):
        data = sw.load()
        return out_json({"open_board": open_board(sw), "lan": bool(data.get("board_lan"))})
    if actor != COORD:
        raise ToolError(f"only @{COORD} changes who can reach the board")
    lan = flags.bool("lan", False)
    with sw.edit() as d:
        d["board_lan"] = lan
    ensure_supervisor(sw)
    deadline = time.time() + 15
    while time.time() < deadline:
        d = sw.load()
        if bool(d.get("board_lan_applied")) == lan and d.get("board_url"):
            break
        time.sleep(0.3)
    else:
        return out_json({"status": "pending", "lan": lan, "note": "The board is restarting; run board again in a "
                         "few seconds for its link (if it never comes up, the web board is off: no node, or "
                         "APIARY_NO_WEB)."})
    out = {"status": "set", "lan": lan, "open_board": open_board(sw)}
    if lan:
        out["note"] = BOARD_LAN_NOTE
    return out_json(out)


# ================================================================ reserve
def _percent(flags: Flags, key: str) -> float:
    raw = flags.str(key).strip().rstrip("%")
    try:
        v = float(raw)
    except ValueError:
        v = -1.0
    if not 0 <= v <= 50:
        raise ToolError(f"--{key} wants a percentage from 0 (off) to 50, got {goq(flags.str(key))}")
    return v


def cmd_reserve(flags: Flags) -> str:
    """apiary: swarm reserve [--percent N] [--weekly N] [--harness h,...]: how
    much of a plan's 5-hour and weekly quota workers leave to the coordinator."""
    sw = resolve(flags)
    if sw is None:
        raise ToolError("no swarm yet; add a worker to start one")
    change = [k for k in ("percent", "weekly", "harness") if flags.has(k)]
    if change:
        if me() != COORD:
            raise ToolError(f"only @{COORD} changes the quota reserve")
        new: dict = {k: _percent(flags, k) for k in change if k != "harness"}
        if "harness" in change:
            new["harnesses"] = flags.list("harness")
            bad = [h for h in new["harnesses"] if h not in adapters.ADAPTERS]
            if bad:
                raise ToolError(f"unknown harness {goq(bad[0])}; one of {', '.join(adapters.ADAPTERS)}")
        with sw.edit() as d:
            d["reserve"] = {**(d.get("reserve") or {}), **new}
            d.pop("long_told", None)
            d["members"][COORD].pop("notices", None)
            for m in d["members"].values():  # judged again by the new lines
                if (m.get("quota_pause") or {}).get("lines"):
                    m["quota_pause"]["until"] = 0
                if m.get("quota_stop") and not m["quota_stop"].get("done"):
                    m.pop("quota_stop")
        ensure_supervisor(sw)
    data = sw.load()
    kept = {}
    for h in quota.reserve_harnesses(data):
        five, week = quota.reserve_settings(data, h)
        kept[h] = {"percent": five, "weekly": week}
    return out_json({**({"status": "set"} if change else {}), "reserve": kept})


# ================================================================ channel
CHANNEL_LIST_NOTE = ("Everyone is always in main. members counts the members subscribed by name; the "
                     "coordinator, narrator and monitor see every channel.")


def cmd_channel(flags: Flags) -> str:
    sw = resolve(flags)
    if sw is None:
        raise ToolError(NO_SWARM)
    actor = me()
    data = sw.load()
    actor_row(data, actor)
    op = flags.str("op")
    if op == "list":
        reg = B.registry(sw.messages())
        return out_json({"channels": channels_list(data, reg), "note": CHANNEL_LIST_NOTE})
    if op not in ("create", "archive", "subscribe", "unsubscribe"):
        raise ToolError(f"unknown channel op {goq(op)}: want one of create, archive, subscribe, unsubscribe, "
                        "list")
    ch = channel_arg(flags.str("channel"))
    if not ch:
        raise ToolError(f"channel is required for op {goq(op)}")
    target = flags.str("name").strip()
    target = target[1:] if target.startswith("@") else target
    topic = flags.str("topic").strip()
    with sw.locked():
        d = sw.load()
        try:
            prep = B.prepare_channel_op(op, actor, target, [ch], topic, d["members"],
                                        B.registry(sw.messages()))
        except ToolError as e:
            raise wrap_err(f"failed to {op} #{ch}", e)
        if prep is None:
            return out_json({"status": "unchanged", "channel": ch})
        text, ctl = prep
        msg, _ = sw.append(actor, text, "", control=ctl, data=d)
    other = bool(target) and target != actor
    if op == "create":
        note = (f"Created #{ch}. Put workers in it with add{{channels:[{goq(ch)}]}} or op:\"subscribe\", and "
                f"post its work there with post_message{{channel:{goq(ch)}}}.")
        status = "created"
    elif op == "archive":
        note = f"Archived #{ch}: no more posts there; its history stays readable with read_board{{channel:{goq(ch)}}}."
        status = "archived"
    elif op == "subscribe":
        subj = f"{target} now sees" if other else "You now see"
        note = f"{subj} #{ch}'s posts from here on, but not earlier ones: read_board{{channel:{goq(ch)}}} reads its history."
        status = "subscribed"
    else:
        subj = f"{target} no longer sees" if other else "You no longer see"
        note = f"{subj} #{ch}'s posts, except those that name {'it' if other else 'you'}."
        status = "unsubscribed"
    return out_json({"status": status, "channel": ch, "seq": msg["seq"], "note": note})


# ================================================================ apiary extras
def cmd_list(flags: Flags) -> str:
    out = []
    for sw in all_swarms():
        d = sw.load()
        row = {"swarm": sw.id, "title": d.get("title") or "", "workers": len(live_workers(d)),
               "head": sw.head(), "cwd": d.get("cwd", "")}
        if d.get("ended"):
            row["ended"] = True
        out.append(row)
    return out_json({"swarms": out})


def cmd_schedule(flags: Flags) -> str:
    sw = need(flags)
    actor = me()
    if actor == COORD:
        raise ToolError("schedule is for workers (the monitor); the coordinator is woken by posts")
    with sw.edit() as d:
        m = actor_row(d, actor)
        if flags.bool("off", False):
            m.pop("tick", None)
            return "timer stopped"
        if flags.has("list"):
            t = m.get("tick")
            return f"timer every {t['every']}s, next in {int(t['next'] - now())}s" if t else "no timer"
        every = max(60, flags.int("every", 180) or 180)
        m["tick"] = {"every": every, "next": now() + every,
                     "prompt": flags.str("prompt") or "[monitor] tick: check the swarm for a stall"}
    return f"timer set: every {every}s you are woken with a tick (even while parked)."


def cmd_plan(flags: Flags) -> str:
    sw = need(flags)
    if me() != COORD:
        raise ToolError("the plan belongs to the coordinator")
    raw = flags.str("json") or (Path(flags.str("file")).read_text() if flags.str("file") else sys.stdin.read())
    try:
        plan = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ToolError(f"plan is not JSON: {e}")
    if not isinstance(plan, dict) or "goal" not in plan:
        raise ToolError('plan needs at least {"goal": {"title", "line"}, "tasks": {...}, "threads": [...]}')
    sw.write_plan(plan)
    return f"plan written ({len(plan.get('threads') or [])} threads)"


def cmd_attach(flags: Flags) -> str:
    sw = need(flags)
    name = flags.str("name")
    data = sw.load()
    m = data["members"].get(name)
    if not m or B.is_killed(m):
        raise ToolError(f"no live member {name}")
    if m.get("pid") and view.pid_alive(int(m["pid"])):
        raise ToolError(f"{name} is mid-turn; attach when it is waiting")
    if not m.get("conversation_id") or not m.get("turns"):
        raise ToolError(f"{name} has not run yet")
    ad = adapters.ADAPTERS[models.harness_of(m)]
    with sw.edit() as d:
        mm = d["members"][name]
        mm["attached"] = True
        # agy's DeferPark: a user turn of a parked member keeps its park
        if mm.get("wake_mode") in wake.PARKED:
            mm["deferred_park"] = {"mode": mm["wake_mode"], "since": int(mm.get("wait_since") or 0)}
        mm["wake_mode"] = wake.WORKING
    env = adapters.worker_env(os.environ, {"SWARM_ID": sw.id, "SWARM_MEMBER": name,
                                           "SWARM_BIN": str(SCRIPTS / "swarm"), "SWARM_DIR": str(sw.dir)})
    try:
        subprocess.call(ad.interactive_argv(m["conversation_id"], m["workdir"]), cwd=m["workdir"], env=env)
    finally:
        with sw.edit() as d:
            mm = d["members"][name]
            mm["attached"] = False
            dp = mm.pop("deferred_park", None) or {}
            mm["wake_mode"] = dp.get("mode") or wake.MENTIONS
            mm["wait_since"] = max(int(dp.get("since") or 0), wake.floor(mm))
    return f"detached from {name}; it is back on the board"


def cmd_doctor(flags: Flags) -> str:
    out = []
    for n, ad in adapters.ADAPTERS.items():
        if ad.available():
            v = subprocess.run([ad.binary, "--version"], capture_output=True, text=True).stdout.strip()
            out.append(f"{n}: {v}")
        else:
            out.append(f"{n}: not found")
    out.append(f"node (web board): {shutil.which('node') or 'not found — terminal board only'}")
    out.append(f"caller: {adapters.detect_caller()}")
    out.append(f"state: {swarm_path('x').parent.parent.parent}")
    return "\n".join(out)


HANDLERS = {"status": cmd_status, "models": cmd_models, "add": cmd_add, "model": cmd_model,
            "kill": cmd_kill, "title": cmd_title, "channel": cmd_channel}
EXTRAS = {"permissions": cmd_permissions, "board": cmd_board, "reserve": cmd_reserve, "end": cmd_end, "schedule": cmd_schedule, "plan": cmd_plan, "attach": cmd_attach,
          "list": cmd_list, "doctor": cmd_doctor}


def run_action(action: str, flags: Flags) -> str:
    fn = HANDLERS.get(action) or EXTRAS.get(action)
    if fn is None:
        raise ToolError(f"unknown action {goq(action)}: want one of {', '.join(ACTIONS[:-1])}, {ACTIONS[-1]}")
    return fn(flags)
