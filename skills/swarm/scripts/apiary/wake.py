"""agy's wake engine rules, as pure functions
over a member record (members.json) and the board's messages.

Cursor state per member (agy's MemberState): wake_mode ("working" /
"mentions" / "anything"), wait_since, last_read_seq, last_nudged_seq,
last_park_blocked_seq.

Every post is evaluated once, when it is appended (`evaluate`, called by
store.Swarm.append under the swarm lock):
- the poster's cursors follow its own post (Advance);
- a brief (kind "brief") or control post wakes nobody; every other live member
  is advanced over it;
- a member that does not see the post (another channel) is advanced over it;
- a parked member the post concerns (`concerned_by`) is set to "working" and
  rung: a Ring is recorded on its row (`rings`) for the supervisor to deliver
  as "[swarm] new board message #N";
- a "working" member the post calls on gets a nudge ring (`nudges`), which
  the supervisor delivers only if the member is idle (agy's idle probe).

Turn-boundary rules, used by the supervisor and the harness hooks (hooks.py):
`nudge` (the head hook, at a turn start and after every step), `park_on_stop`
(a turn ended), `check_stop` (a turn ended by an error or a forced stop) and
`quota_hold`.
"""

from __future__ import annotations

from typing import NamedTuple

from . import board as B
from . import quota
from .texts import PARK_GUARD_PARKED, PARK_GUARD_WORKING

WORKING = "working"
MENTIONS = "mentions"
ANYTHING = "anything"
PARKED = (MENTIONS, ANYTHING)
BRIEF = "brief"
MAX_PENDING_RINGS = 50


def _i(m: dict, k: str) -> int:
    return int(m.get(k) or 0)


def floor(m: dict) -> int:
    """max(last_read_seq, wait_since)."""
    return max(_i(m, "last_read_seq"), _i(m, "wait_since"))


def is_parked(m: dict) -> bool:
    return m.get("wake_mode") in PARKED


def advance(m: dict, seq: int) -> None:
    """board.MemberState.FastForwardAuthor (Advance): a caught-up member's
    cursors follow seq."""
    if seq <= 0:
        return
    if _i(m, "last_read_seq") == seq - 1:
        m["last_read_seq"] = seq
        m["last_nudged_seq"] = max(_i(m, "last_nudged_seq"), seq)
    if _i(m, "wait_since") == seq - 1:
        m["wait_since"] = seq


# ---------------------------------------------------------------- evaluate
class Ring(NamedTuple):
    name: str
    conversation_id: str
    seq: int
    nudge: bool


def concerned_by(name: str, m: dict, msg: dict, reg: dict) -> bool:
    """whether msg wakes the parked member."""
    if B.is_control(msg):
        return False
    seq = int(msg["seq"])
    mode = m.get("wake_mode")
    if mode == ANYTHING:
        return seq > _i(m, "wait_since") and B.sees(name, m, msg, reg)
    if mode == MENTIONS:
        return seq > _i(m, "wait_since") and B.mentions_in(
            msg.get("text") or "", name, B.effective_channels(name, m), reg, seq)
    return False


def evaluate(members: dict, msg: dict, reg: dict) -> list[Ring]:
    """evaluateLocked: apply msg to every member's cursors and
    return the rings it causes. Mutates members."""
    seq = int(msg["seq"])
    poster = msg.get("agent")
    pm = members.get(poster)
    if pm is not None and B.is_live(pm):
        advance(pm, seq)
    rings: list[Ring] = []
    quiet = B.is_control(msg) or msg.get("kind") == BRIEF
    for name, m in members.items():
        if name == poster or not B.is_live(m):
            continue
        if quiet or not B.sees(name, m, msg, reg):
            advance(m, seq)
            continue
        if concerned_by(name, m, msg, reg):
            m["wake_mode"] = WORKING
            rings.append(Ring(name, m.get("conversation_id") or "", seq, False))
        elif m.get("wake_mode") == WORKING and B.mentions_in(
                msg.get("text") or "", name, B.effective_channels(name, m), reg, seq):
            rings.append(Ring(name, m.get("conversation_id") or "", seq, True))
    return rings


def record_ring(m: dict, ring: Ring) -> None:
    """Keep a ring on the member's row until the supervisor delivers it
    (apiary: agy rings in-process; here the poster may be another process)."""
    key = "nudges" if ring.nudge else "rings"
    lst = [s for s in (m.get(key) or []) if s != ring.seq]
    lst.append(ring.seq)
    m[key] = lst[-MAX_PENDING_RINGS:]


def take_rings(m: dict) -> tuple[list[int], list[int]]:
    """Pending (rings, nudges), cleared from the row."""
    r, n = list(m.get("rings") or []), list(m.get("nudges") or [])
    m["rings"], m["nudges"] = [], []
    return r, n


# ---------------------------------------------------------------- queries
def called_on(name: str, m: dict, msgs: list[dict], after: int, reg: dict) -> bool:
    """Store.CalledOn: a post after `after` by someone else that calls on the
    member (with its channel set as of that post)."""
    return B.called_on_in(name, m, msgs, after, reg)


def visible_after(name: str, m: dict, msgs: list[dict], after: int, reg: dict) -> bool:
    """Store.VisibleAfter: a non-control post after `after` the member sees."""
    if not msgs or int(msgs[-1]["seq"]) <= after:
        return False
    return bool(B.View(member=name).unread({name: m}, msgs, reg, after))


def hit(name: str, m: dict, msgs: list[dict], since: int, mode: str, reg: dict) -> bool:
    """What would wake a member parked in `mode` after `since`."""
    if mode == ANYTHING:
        return visible_after(name, m, msgs, since, reg)
    return called_on(name, m, msgs, since, reg)


def has_concerning(name: str, m: dict, msgs: list[dict], reg: dict) -> bool:
    """HasConcerning: a parked member with a post that concerns
    it is set working."""
    mode = m.get("wake_mode")
    if mode not in PARKED:
        return False
    if hit(name, m, msgs, _i(m, "wait_since"), mode, reg):
        m["wake_mode"] = WORKING
        return True
    return False


# ---------------------------------------------------------------- cursors
def park(m: dict, since: int, mode: str) -> int:
    """Park: wait_since = max(since, last_read_seq); returns it."""
    eff = max(int(since), _i(m, "last_read_seq"))
    m["wake_mode"] = mode
    m["wait_since"] = eff
    m.pop("deferred_park", None)
    return eff


def mark_read(m: dict, seq: int) -> bool:
    """MarkRead: raise last_read_seq only."""
    if seq > _i(m, "last_read_seq"):
        m["last_read_seq"] = seq
        return True
    return False


def first_unseen_mention(name: str, m: dict, msgs: list[dict], seen: set[int], upto: int,
                         reg: dict) -> int:
    """the first post in (floor, upto] not seen, not own, not a
    control, that calls on the member (channels as of that post)."""
    lo = floor(m)
    if upto <= lo:
        return 0
    sets = None
    for i, x in enumerate(msgs):
        s = int(x["seq"])
        if s <= lo or s in seen or x.get("agent") == name or B.is_control(x):
            continue
        if s > upto:
            break
        text = x.get("text") or ""
        if B.mentions(text, name):
            return s
        if reg and B.channel_mentions(text):
            if sets is None:
                sets = B.member_sets(name, m, msgs)
            if B.mentions_in(text, name, sets[i], reg, s):
                return s
    return 0


def mark_seen(name: str, m: dict, msgs: list[dict], seen: list[int], through: int, head: int,
              reg: dict) -> int:
    """MarkSeen: advance last_read_seq over what read_board
    showed (and, with through, the rest of the view up to through), unless an
    unshown post calls on the member: then the cursor stays and that post's
    seq is returned (the "missed" note)."""
    if not seen and not through:
        return 0
    upto = max([int(through)] + [int(s) for s in seen])
    sset = {int(s) for s in seen}
    last = _i(m, "last_read_seq")
    if last >= upto:
        return 0
    if head >= upto and all(k in sset for k in range(floor(m) + 1, upto + 1)):
        m["last_read_seq"] = upto
        return 0
    missed = first_unseen_mention(name, m, msgs, sset, upto, reg)
    if missed:
        return missed
    if last < upto <= head:
        m["last_read_seq"] = upto
    return 0


# ---------------------------------------------------------------- turn rules
def _deferred(m: dict) -> dict | None:
    d = m.get("deferred_park")
    return d if isinstance(d, dict) and d.get("mode") in PARKED else None


def nudge(name: str, m: dict, msgs: list[dict], head: int, reg: dict,
          keep_deferred: bool = False) -> bool:
    """Nudge (the head hook): marks a member that takes a step
    working and reports whether to tell it "[board] the latest message is
    #head (you have read up to #R)". At most once per head (last_nudged_seq).
    keep_deferred: a user turn of a parked member (its park is restored when
    the turn ends): nudge only for posts that call on it, write nothing else."""
    not_working = not keep_deferred and m.get("wake_mode") != WORKING
    if not keep_deferred:
        m.pop("deferred_park", None)
    last_nudged, last_read = _i(m, "last_nudged_seq"), _i(m, "last_read_seq")
    if head == 0 or head <= last_nudged:
        if not_working:
            m["wake_mode"] = WORKING
        return False
    out = False
    if head > last_read:
        fl = max(last_nudged, last_read)
        if keep_deferred:
            if not called_on(name, m, msgs, fl, reg):
                return False
            out = True
        else:
            out = visible_after(name, m, msgs, fl, reg)
    if not_working:
        m["wake_mode"] = WORKING
    m["last_nudged_seq"] = max(last_nudged, head)
    return out


def park_on_stop(name: str, m: dict, msgs: list[dict], head: int, reg: dict) -> int:
    """ParkOnStop (a turn ended without a forced stop): a member
    that did not park itself is parked on mentions (or on its deferred park)
    from what it has read. If posts that would wake it are already there, it is
    rung, once per head (last_park_blocked_seq): returns the ring's seq (the
    head), else 0."""
    lpb = _i(m, "last_park_blocked_seq")
    d = _deferred(m)
    m.pop("deferred_park", None)
    mode = m.get("wake_mode")
    if mode in PARKED:
        if hit(name, m, msgs, _i(m, "wait_since"), mode, reg) and lpb < head:
            m["last_park_blocked_seq"] = max(lpb, head)
            return head
        return 0
    mode = d["mode"] if d else MENTIONS
    since = max(int(d.get("since") or 0), floor(m)) if d else floor(m)
    m["wake_mode"], m["wait_since"] = mode, since
    if hit(name, m, msgs, since, mode, reg) and lpb < head:
        m["last_park_blocked_seq"] = max(lpb, head)
        return head
    return 0


def check_stop(name: str, m: dict, msgs: list[dict], head: int, reg: dict,
               can_block: bool) -> str:
    """CheckStop with budget 0 (park_guard_hook): returns the
    text that blocks the stop ("" = the turn may end). With can_block False
    (the turn ended on an error, or sat out) nothing blocks; a working member
    is parked where ParkOnStop would park it, but not rung."""
    lpb = _i(m, "last_park_blocked_seq")
    d = _deferred(m)
    m.pop("deferred_park", None)
    exhausted = not can_block
    mode = m.get("wake_mode")
    if mode in PARKED:
        ws = _i(m, "wait_since")
        if ws < head and lpb < head and hit(name, m, msgs, ws, mode, reg):
            if not exhausted:
                m["last_park_blocked_seq"] = head
                m["wake_mode"] = WORKING
                return PARK_GUARD_PARKED
            if can_block:
                m["wait_since"] = max(ws, _i(m, "last_read_seq"))
            elif ws < _i(m, "last_read_seq"):
                m["wait_since"] = max(ws, head)
        return ""
    mode = d["mode"] if d else MENTIONS
    since = max(int(d.get("since") or 0), floor(m)) if d else floor(m)
    text = PARK_GUARD_WORKING if mode == MENTIONS else PARK_GUARD_PARKED
    if not exhausted and lpb < head and hit(name, m, msgs, since, mode, reg):
        m["last_park_blocked_seq"] = head
        return text
    if not can_block:
        m["wake_mode"], m["wait_since"] = mode, since
    return ""


def quota_hold(m: dict, model: str, now: float) -> bool:
    """Whether a member paused on quota stays asleep: its model is unchanged
    and the pause has not run out. Its rings wait on its row meanwhile.

    agy's sitOutForQuota ends the pause when the board moves instead. Here that
    lost twice: each post reran every paused worker into the same limit, and a
    quiet board left them asleep after the reset."""
    p = m.get("quota_pause")
    return isinstance(p, dict) and (p.get("model") or "") == model and \
        now < float(p.get("until") or 0) + quota.RESET_GRACE_S and not quota.lifted(p, now)
