"""post_message, read_board and swarm_wait, as agy's tools: agy's arguments, JSON results and texts."""

from __future__ import annotations

import os
import re
import signal
import time
import uuid

from . import board as B
from . import adapters, models, quota, texts, view, wake
from .cli import Flags, actor_row, channel_arg, ensure_supervisor, me, need, out_json
from .errors import ERR_NO_CHANNEL, ToolError, goq, too_large, wrap_err

DEFAULT_LIMIT = 20
# agy sizes read_board's output from the tool-output budget (a server setting
# apiary cannot see); this is that budget. max = budget - reserve - 256.
READ_BOARD_BUDGET = int(os.environ.get("APIARY_READ_BOARD_BYTES") or 16384)
MISSED_NOTE_RESERVE = 160  # len(missedNote(-1, -2)) + 11

MISSED_NOTE = ("Unread #{seq} calls on you and is not on this page; more after it may too. Read on from it "
               "with since={prev} until you reach the head before you swarm_wait.")
WAIT_MENTIONS = "a message that calls on you by name, or on @all"
# A Codex coordinator is the user's own session: no hook ends its turn after
# swarm_wait (agy's wait check), so the tool says it.
END_TURN_QUEUED = ("swarm_wait ends your turn: stop here. A post that concerns you is queued into this "
                   "conversation and wakes you.")
WAIT_SUPERSEDED = ("[superseded] a newer swarm_wait took over this one; it carries the wake. Do not start "
                   "another wait for this one.")
WAIT_SWARM_ENDED = "[swarm] this swarm has ended; there is nothing left to wait for."
WAIT_TIMEOUT = ("[timeout] nothing for you after #{since} in {secs}s; you are still parked. Call swarm_wait "
                "--since {since} again to keep waiting.")


def _blen(s: str) -> int:
    return len(s.encode())


# The web board's SHOT_RE (web/main.mjs): `Screenshot: /abs/path.png | caption`.
SHOT_RE = re.compile(r"^\s*(?:[-*]\s*)?screenshot:\s*`?(/[^\s`|]+\.(?:png|jpe?g|webp))`?\s*(?:\|\s*(.+?))?\s*$",
                     re.I | re.M)
MAX_FRAME_BYTES = 8 * 1024 * 1024  # web/main.mjs MAX_FRAME_BYTES


def check_screenshots(sw, actor: str, text: str) -> list[str]:
    """Warns about flagged screenshots the web board cannot show: /api/frame
    serves only image files under <appData>/brain/ up to MAX_FRAME_BYTES."""
    paths = list(dict.fromkeys(g[1] for g in SHOT_RE.finditer(text)))
    if not paths:
        return []
    brain = sw.dir.parent.parent.parent
    shots = sw.dir.parent.parent / "screenshots" / actor
    try:
        root = os.path.realpath(brain) + os.sep
    except OSError:
        return []
    warns = []
    for p in paths:
        why = ""
        try:
            real = os.path.realpath(p)
            if not real.startswith(root):
                why = "it is outside the swarm's brain folder"
            elif not os.path.isfile(real):
                why = "no such file"
            elif os.path.getsize(real) > MAX_FRAME_BYTES:
                why = "it is larger than 8 MiB"
        except OSError:
            why = "no such file"
        if why:
            warns.append(f"`Screenshot: {p}` will not show on the board ({why}); copy it under {shots}/ "
                         f"and flag the copy's path in a new post")
    return warns


# ================================================================ post_message
def cmd_post(flags: Flags) -> str:
    sw = need(flags)
    actor = me()
    text = flags.str("text")
    if text == "":
        raise ToolError("text is required")
    n = _blen(text)
    if n > B.MAX_POST_BYTES:
        raise too_large(n, B.MAX_POST_BYTES)
    data = sw.load()
    members = data["members"]
    msgs = sw.messages()
    reg = B.registry(msgs)
    chan = channel_arg(flags.str("channel"))
    if chan:
        chan = "" if chan == B.MAIN else chan
    else:
        m = members.get(actor)
        chan = B.home_channel_in(m.get("channels"), reg) if m else ""
    warns: list[str] = []
    if B.channel_mentions(text) and reg:
        warns += B.check_channel_mentions(text, reg)
    warns += B.check_member_mentions(text, members)
    if B.role_of(actor, members.get(actor) or {}) in ("", "worker"):  # whose frames the board shows
        warns += check_screenshots(sw, actor, text)
    try:
        msg, _ = sw.post(actor, text, chan, request_id=flags.str("request_id") or str(uuid.uuid4()))
    except ToolError as e:
        raise wrap_err("failed to post to the board", e)
    out: dict = {"status": "posted", "seq": msg["seq"]}
    if msg.get("channel"):
        out["channel"] = msg["channel"]
    if warns:
        out["warnings"] = warns
    return out_json(out)


# ================================================================ read_board
def read_board_max_bytes() -> int:
    if READ_BOARD_BUDGET <= 0:
        return 0
    return max(1, READ_BOARD_BUDGET - MISSED_NOTE_RESERVE - 256)


def message_out(x: dict) -> dict:
    """A message as read_board returns it: the control payload dropped."""
    out = {"seq": x["seq"], "agent": x.get("agent", ""), "text": x.get("text", ""), "time": x.get("time", "")}
    for k in ("kind", "request_id", "channel"):
        if x.get(k):
            out[k] = x[k]
    return out


def cut_note(mode: str, kept: int, total: int, last: int, channel: str | None) -> str:
    """cutNote."""
    if mode == "seqs":
        return f"Only {kept} of the {total} messages asked for fit in the output; ask for the rest by seqs."
    if mode == "latest":
        note = f"Only the newest {kept} of {total} messages fit in the output; read older ones with since."
    else:
        note = f"Only the oldest {kept} of {total} messages fit in the output; read on with since={last}."
    if channel:
        note += f" Pass channel {goq(channel)} again."
    return note


def fit(msgs: list[dict], head: int, mode: str, channel: str | None,
        max_bytes: int | None = None) -> tuple[list[dict], str]:
    """drop whole messages (the oldest in latest mode, else
    the newest) until the JSON fits; a single message is never cut."""
    max_bytes = read_board_max_bytes() if max_bytes is None else max_bytes
    n = len(msgs)
    if max_bytes <= 0 or n <= 1:
        return msgs, ""
    sizes = [_blen(out_json(message_out(x))) for x in msgs]
    base = _blen(out_json({"messages": [], "head": head}))
    if sum(sizes) + base + n - 1 <= max_bytes:
        return msgs, ""
    lo, hi = 0, n  # kept = msgs[lo:hi]

    def note_of() -> str:
        return cut_note(mode, hi - lo, n, int(msgs[hi - 1]["seq"]), channel)

    def size(note: str) -> int:
        k = hi - lo
        s = sum(sizes[lo:hi]) + base + k - 1
        return s + _blen(out_json(note)) + 8 if note else s

    while hi - lo > 1 and size(note_of()) > max_bytes:
        if mode == "latest":
            lo += 1
        else:
            hi -= 1
    note = note_of()
    if size(note) > max_bytes and size("") <= max_bytes:
        note = ""
    return msgs[lo:hi], note


def _channel_names(reg: dict) -> str:
    """#main, then every channel (archived marked)."""
    return ", ".join(["#main"] + [f"#{c}" + (" (archived)" if reg[c].get("archived") else "")
                                  for c in sorted(reg)])


def cmd_read(flags: Flags) -> str:
    sw = need(flags)
    actor = me()
    data = sw.load()
    actor_row(data, actor)
    msgs = sw.messages()
    head = sw.head()
    reg = B.registry(msgs)
    if flags.bool("status", False):
        return status_text(sw, data, msgs, head, reg)
    limit = flags.int("limit", None)
    if limit is None or limit <= 0:
        limit = DEFAULT_LIMIT
    seqs = [int(s.strip().lstrip("#")) for s in flags.list("seqs") if s.strip()]
    since = flags.int("since", None)
    channel = channel_arg(flags.str("channel"))
    members = data["members"]
    own = True
    through = 0
    if seqs:
        want = set(seqs)
        page = [x for x in msgs if int(x["seq"]) in want]
        kept, note = fit(page, head, "seqs", None)
    elif reg or channel:
        if not channel:
            sel = B.View(member=actor)
        elif channel == B.ALL:
            sel = B.View(all=True)
        else:
            c = "" if channel == B.MAIN else channel
            if c and c not in reg:
                raise ToolError(f"{ERR_NO_CHANNEL}: #{c} (channels: {_channel_names(reg)})", ERR_NO_CHANNEL)
            sel = B.View(channels=[c])
            own = False
        if since is not None:
            page = sel.since(members, msgs, reg, since, limit)
            kept, note = fit(page, head, "since", channel or None)
            if len(kept) == len(page) and len(page) < limit and since < head:
                through = head
        else:
            page = sel.latest(members, msgs, reg, limit)
            kept, note = fit(page, head, "latest", channel or None)
            through = head
    else:
        if since is not None:
            page = [x for x in msgs if int(x["seq"]) > since][:limit]
            kept, note = fit(page, head, "since", None)
        else:
            page = msgs[-limit:]
            kept, note = fit(page, head, "latest", None)
    if own:
        missed = 0
        shown = [int(x["seq"]) for x in kept]
        with sw.edit() as d:
            m = d["members"].get(actor)
            if m is not None:
                missed = wake.mark_seen(actor, m, sw.messages(), shown, through, sw.head(),
                                        B.registry(sw.messages()))
        if missed:
            note = (note + " " if note else "") + MISSED_NOTE.format(seq=missed, prev=missed - 1)
    out: dict = {"messages": [message_out(x) for x in kept], "head": head}
    if note:
        out["note"] = note
    return out_json(out)


# ---------------------------------------------------------------- status view
def _last_posts(msgs: list[dict]) -> dict[str, dict]:
    last: dict[str, dict] = {}
    for x in msgs:
        last[x.get("agent", "")] = x
    return last


def status_text(sw, data: dict, msgs: list[dict], head: int, reg: dict) -> str:
    """read_board{status:true}: formatMonitorStatus."""
    alive = view.supervisor_alive(sw)
    members = data["members"]
    last = _last_posts(msgs)
    rows = []
    killed = 0
    for name in sorted(members):
        m = members[name]
        st = view.member_state(name, m, alive)
        if B.is_killed(m) or st == "killed":
            killed += 1
            continue
        rows.append((name, m, st))
    out = f"head: #{head}"
    extras = []
    if killed:
        extras.append(f"{killed} killed omitted")
    if extras:
        out += f" ({', '.join(extras)})"
    out += "\n"
    if reg:
        parts = []
        for c in sorted(reg):
            cnt = sum(1 for n, m in members.items() if not B.is_killed(m)
                      and isinstance(m.get("channels"), list) and c in m["channels"])
            parts.append(f"#{c} ({cnt}, archived)" if reg[c].get("archived") else f"#{c} ({cnt})")
        out += f"channels: {', '.join(parts)}\n"
    if not rows:
        return out + "no live members\n"
    blocked_col = any(int(m.get("last_park_blocked_seq") or 0) > int(m.get("last_read_seq") or 0)
                      for _, m, _ in rows)
    cols = ["member", "state", "parked on", "read", "last post"]
    if blocked_col:
        cols.append("park blocked")
    if reg:
        cols += ["channels", "unread"]
    out += "| %s |\n|%s\n" % (" | ".join(cols), "---|" * len(cols))
    for name, m, st in rows:
        parked = "—"
        if st in ("waiting", "paused", "stopped") and m.get("wake_mode") in wake.PARKED:
            parked = f"{m['wake_mode']} after #{int(m.get('wait_since') or 0)}"
        if st == "paused":
            st = f"paused until {view.paused_until(m)}"
        lp = last.get(name)
        last_post = f"#{lp['seq']} {lp.get('time', '')}" if lp else "—"
        row = "| %s | %s | %s | #%d | %s |" % (name, st, parked, int(m.get("last_read_seq") or 0), last_post)
        if blocked_col:
            pb = int(m.get("last_park_blocked_seq") or 0)
            row += " %s |" % (f"#{pb}" if int(m.get("last_read_seq") or 0) < pb else "—")
        if reg:
            chans = B.effective_channels(name, m)
            row += " %s | %s |" % (",".join(chans) or "—", B.unread_count(name, m, msgs, reg))
        out += row + "\n"
    return out


# ================================================================ swarm_wait
def waiting_for(data: dict, actor: str, mode: str, reg: dict) -> str:
    """anythingIn."""
    if mode == wake.MENTIONS:
        return WAIT_MENTIONS
    m = data["members"].get(actor)
    if not reg or m is None:
        return "any message"
    chans = B.effective_channels(actor, m)
    if B.ALL in chans:
        return "any message"
    return "any message in " + "".join(["#main"] + [f", #{c}" for c in chans]) + ", or that names you"


def _blocking(actor: str, m: dict, flags: Flags) -> bool:
    if flags.bool("block", False):
        return True
    if actor != "coordinator" or flags.bool("no_block", False):
        return False
    return not (m.get("harness") == "codex" and m.get("conversation_id"))


def coordinator_quota_line(sw, c: dict) -> str:
    """quotaWarning for the coordinator: once, and again after its
    model changed (apiary: in what wakes it)."""
    model = c.get("model") or ""
    if not model or c.get("quota_checked_model") == model:
        return ""
    c["quota_checked_model"] = model
    return quota.low_warning(sw, model)


# A wait returns within this, so that waking the coordinator finds its prompt cache
# (an hour) and costs a tenth of a cold start.
WAIT_MAX_S = float(os.environ.get("APIARY_WAIT_MAX", "3300"))


def coordinator_out_until(c: dict) -> float:
    """When the coordinator's session can run again (0 = now): waking it while
    its own model is out of quota fails the turn and loses the wake. The model
    is the one its session is on now; the user may have switched it."""
    harness = c.get("harness") or ""
    bare = adapters.detect_model(harness, c.get("conversation_id") or "")
    return quota.out_until(models.join(harness, bare) if bare else c.get("model") or "")


def paused_line(data: dict) -> str:
    """The workers out of quota, for a coordinator whose wait ran out."""
    paused = {n: view.paused_until(m) for n, m in data["members"].items() if view.paused_until(m)}
    return "\n" + texts.quota_paused(paused) if paused else ""


def only_paused(data: dict) -> str:
    """The last reset when every live worker is asleep and some are out of
    quota: nothing changes before a reset, so nothing is worth a turn."""
    live = {n: view.member_state(n, m, True) for n, m in data["members"].items()
            if n != "coordinator" and not B.is_killed(m)}
    if "paused" not in live.values() or set(live.values()) - {"paused", "waiting"}:
        return ""
    return max(view.paused_until(data["members"][n]) for n, st in live.items() if st == "paused")


def cmd_wait(flags: Flags) -> str:
    from .hooks import WAIT_PENDING
    sw = need(flags)
    actor = me()
    since = flags.int("since", 0) or 0
    mode = wake.ANYTHING if (flags.has("mentions_only") and not flags.bool("mentions_only", True)) \
        else wake.MENTIONS
    blocked = False
    with sw.edit() as d:
        m = actor_row(d, actor)
        eff = wake.park(m, since, mode)
        msgs = sw.messages()
        head = sw.head()
        reg = B.registry(msgs)
        # agy's park guard right after swarm_wait (CheckStop, parked): posts that
        # concern the member are already there, so it is not left asleep.
        if eff < head and int(m.get("last_park_blocked_seq") or 0) < head \
                and wake.hit(actor, m, msgs, eff, mode, reg):
            m["last_park_blocked_seq"] = head
            m["wake_mode"] = wake.WORKING
            blocked = True
        elif actor != "coordinator":
            m["wait_ended"] = WAIT_PENDING  # the wait check hook ends the turn
        data = d
    line = f"Waiting for {waiting_for(data, actor, mode, reg)} posted after #{eff}."
    if blocked:
        return line + "\n" + texts.PARK_GUARD_PARKED
    m = data["members"][actor]
    if not _blocking(actor, m, flags):
        return line + ("\n" + END_TURN_QUEUED if actor == "coordinator" else "")
    # The coordinator's harness runs this in the background and is woken when
    # it returns: block until a post rings it.
    print(line, flush=True)
    ensure_supervisor(sw)
    timeout = min(flags.int("timeout", 1500) or 1500, int(WAIT_MAX_S))
    deadline = time.time() + timeout
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__("flag", True))
    # apiary: one wait per member. The newest owns it; an older one (the
    # coordinator started another without waiting for the first) takes no rings
    # and ends with the owner, so the harness reports both at once instead of
    # waking the coordinator again for a stale wait or its timeout.
    mine = os.getpid()
    with sw.edit() as d:
        d["members"][actor]["wait_pid"] = mine
    try:
        return _block(sw, actor, eff, timeout, deadline, stop, mine)
    finally:
        with sw.edit() as d:
            c = d["members"].get(actor) or {}
            if c.get("wait_pid") == mine:
                c.pop("wait_pid", None)


def _block(sw, actor: str, eff: int, timeout: int, deadline: float, stop: dict, mine: int) -> str:
    superseded = False
    out_until = checked = 0.0
    while not stop["flag"]:
        data = sw.load()
        if data.get("ended"):
            return WAIT_SWARM_ENDED
        mm = data["members"].get(actor) or {}
        owner = int(mm.get("wait_pid") or 0)
        if superseded or (owner and owner != mine):
            superseded = True
            if not owner or owner == mine or not view.pid_alive(owner):
                return WAIT_SUPERSEDED  # the owner returned (or died): end with it
            time.sleep(0.5)
            continue
        rung = mm.get("wake_mode") not in wake.PARKED or mm.get("rings") or mm.get("notices")
        if rung or time.time() >= deadline:
            if actor == "coordinator" and time.time() - checked >= 10:
                out_until, checked = coordinator_out_until(mm), time.time()
            if out_until > time.time():
                time.sleep(0.5)
                continue
        if rung:
            time.sleep(1.0)  # let a burst of posts land together
            with sw.edit() as d:
                c = d["members"][actor]
                rings, nudges = wake.take_rings(c)
                msgs = sw.messages()
                head = sw.head()
                lines = [texts.ring(s) for s in sorted(set(rings + nudges))] + c.pop("notices", [])
                q = coordinator_quota_line(sw, c)
                if q:
                    lines.append(q)
                if wake.nudge(actor, c, msgs, head, B.registry(msgs)) or not lines:
                    lines.append(texts.head_line(head, int(c.get("last_read_seq") or 0)))
            return "\n".join(lines)
        if time.time() >= deadline:
            paused = only_paused(data) if actor == "coordinator" else ""
            if not paused or mm.get("paused_told") != paused or time.time() >= deadline - timeout + WAIT_MAX_S:
                if paused:  # said once; then it holds until a worker resumes, or its cache would go cold
                    with sw.edit() as d:
                        d["members"][actor]["paused_told"] = paused
                break
        time.sleep(0.5)
    return WAIT_TIMEOUT.format(since=eff, secs=timeout) + (paused_line(sw.load()) if actor == "coordinator" else "")


TOOLS = {"post_message": cmd_post, "read_board": cmd_read, "swarm_wait": cmd_wait}
