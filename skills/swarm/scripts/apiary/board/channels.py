"""Channels and visibility, following agy's rules
(and kept equal to skills/swarm/web/channels.mjs, agy's
JS mirror of the same rules).

A message's channel is "" / absent for main. A member's stored channel set is
null (its role's default: coordinator, narrator and monitor see every channel,
"*"; everyone else main only) or a list ([] = main only). A channel change is
a control message {op, channel, topic, members, prev, next}; ChannelsAt replays
those so visibility and calls use the member's set *as of each message*.
"""

from __future__ import annotations

import re
from typing import Callable

from ..errors import (ERR_ARCHIVED, ERR_INVALID, ERR_KILLED, ERR_MAIN_CHANNEL, ERR_NAME_TAKEN,
                      ERR_NO_CHANNEL, ERR_NOT_COORDINATOR, ERR_NOT_MEMBER, ToolError, goq, wrap)
from .members import COORDINATOR, is_killed
from .mentions import is_name_rune, mentions

MAIN = "main"
ALL = "*"
ROLE_ALL = {"coordinator", "narrator", "monitor"}
_ROLE_NAME = re.compile(r"^(narrator|monitor)(?:-\d+)?$")
_CHANNEL_NAME = re.compile(r"^[a-z][a-z0-9-]*$")
RESERVED_CHANNELS = ("all", "here", "main")
MAX_CHANNEL_NAME = 24
MAX_TOPIC_BYTES = 1024


# ---------------------------------------------------------------- roles, sets
def role_of(name: str, m: dict) -> str:
    """board.RoleOf: the stored role unless empty or "worker"; then a member
    named narrator/monitor(-N) has that role."""
    r = m.get("role") or ""
    if r and r != "worker":
        return r
    mm = _ROLE_NAME.match(name or "")
    return mm.group(1) if mm else r


def default_channels(role: str) -> list[str]:
    return [ALL] if role in ROLE_ALL else []


def effective_of(name: str, m: dict, stored) -> list[str]:
    """board.EffectiveChannels for a stored set (None = role default)."""
    if isinstance(stored, list):
        return stored
    return default_channels(role_of(name, m))


def effective_channels(name: str, m: dict) -> list[str]:
    return effective_of(name, m, m.get("channels"))


def normalize_channels(chans) -> list[str]:
    """Drop main (and ""), deduplicate, keep order."""
    out: list[str] = []
    for c in chans or []:
        if c in ("", MAIN) or c in out:
            continue
        out.append(c)
    return out


def channel_of(msg: dict) -> str:
    return msg.get("channel") or MAIN


def control_of(msg: dict) -> dict | None:
    c = msg.get("control")
    return c if isinstance(c, dict) else None


def is_control(msg: dict) -> bool:
    return control_of(msg) is not None


# ---------------------------------------------------------------- registry
def registry(msgs: list[dict]) -> dict[str, dict]:
    """The channels rebuilt from the log's controls (board.ApplyControl):
    name -> {name, topic, created_by, archived, created_seq, archived_seq},
    in creation order."""
    reg: dict[str, dict] = {}
    for x in msgs:
        c = control_of(x)
        if not c or not isinstance(c.get("channel"), str) or not c.get("channel"):
            continue
        ch = c["channel"]
        if c.get("op") == "create" and ch not in reg:
            reg[ch] = {"name": ch, "topic": c.get("topic") or "", "created_by": str(x.get("agent") or ""),
                       "archived": False, "created_seq": int(x.get("seq") or 0)}
        elif c.get("op") == "archive":
            e = reg.setdefault(ch, {"name": ch, "topic": "", "created_by": "", "archived": False,
                                    "created_seq": 0})
            if not e["archived"]:
                e["archived"] = True
                e["archived_seq"] = int(x.get("seq") or 0)
    return reg


def channel_active(reg: dict, c: str, seq: int) -> bool:
    """ActiveAt's closure: c is in the registry, created by seq, and (if
    archived) archived after seq."""
    ch = reg.get(c)
    if not ch:
        return False
    if ch.get("created_seq") and seq < ch["created_seq"]:
        return False
    if ch.get("archived"):
        return bool(ch.get("archived_seq")) and seq < ch["archived_seq"]
    return True


def active_names(reg: dict) -> list[str]:
    return sorted(c for c, e in reg.items() if not e.get("archived"))


def active_channels_text(reg: dict) -> str:
    """"#main, #a, #b": main then the sorted active channels."""
    return ", ".join(["#main"] + [f"#{c}" for c in active_names(reg)])


# ---------------------------------------------------------------- @#channel
def channel_mentions(text: str) -> list[str]:
    """board.ChannelMentions: the channels "@#name" addresses, lowercased, in
    order of first appearance, main included; not code-aware."""
    if "@#" not in (text or ""):
        return []
    lower = text.lower()
    out: list[str] = []
    i = lower.find("@#")
    while i >= 0:
        if not (i > 0 and is_name_rune(lower[i - 1])):
            j = i + 2
            while j < len(lower) and is_name_rune(lower[j]):
                j += 1
            name = lower[i + 2:j]
            if (name == MAIN or valid_channel_name(name)) and name not in out:
                out.append(name)
        i = lower.find("@#", i + 1)
    return out


def check_channel_mentions(text: str, reg: dict) -> list[str]:
    """board.CheckChannelMentions: "@#main" is refused (even in code); unknown
    and archived channels draw warnings."""
    warns = []
    for c in channel_mentions(text):
        if c == MAIN:
            raise ToolError(f"{ERR_INVALID}: `@#main` is everyone; write `@all`", ERR_INVALID)
        ch = reg.get(c)
        if ch is None:
            warns.append(f"`@#{c}` addressed nobody (unknown channel)")
        elif ch.get("archived"):
            warns.append(f"`@#{c}` addressed nobody (archived channel)")
    return warns


def mentions_in(text: str, name: str, chans: list[str], reg: dict | None, seq: int) -> bool:
    """board.MentionsIn: a mention, or "@#c" for a channel c in the set (or
    "*") that is active as of seq. No registry: no channel calls anyone."""
    if mentions(text, name):
        return True
    if not reg:
        return False
    every = ALL in chans
    return any(c != MAIN and (every or c in chans) and channel_active(reg, c, seq)
               for c in channel_mentions(text))


# ---------------------------------------------------------------- as-of sets
def _touches(msg: dict, name: str) -> bool:
    c = control_of(msg)
    return bool(c) and c.get("op") in ("subscribe", "unsubscribe") \
        and isinstance(c.get("members"), list) and name in c["members"]


def _stored(mp, name):
    v = mp.get(name) if isinstance(mp, dict) else None
    return v if isinstance(v, list) else None


def channels_at(name: str, current, msgs: list[dict]) -> list:
    """board.ChannelsAt: the member's stored set (None = role default) in
    force at each of msgs (ascending, ending at the head)."""
    cur = current if isinstance(current, list) else None
    first = next((x for x in msgs if _touches(x, name)), None)
    if first is not None:
        cur = _stored(control_of(first).get("prev"), name)
    out = []
    for x in msgs:
        if _touches(x, name):
            cur = _stored(control_of(x).get("next"), name)
        out.append(cur)
    return out


def current_channels(name: str, stored, msgs: list[dict]):
    """The member's set now: the next of the last control touching it, else
    the stored (members.json) set."""
    for x in reversed(msgs):
        if _touches(x, name):
            return _stored(control_of(x).get("next"), name)
    return stored if isinstance(stored, list) else None


def sees_in(name: str, chans: list[str], msg: dict, reg: dict | None) -> bool:
    """board.SeesIn: main, own posts, a channel in the set (or "*"), or a post
    that calls on the member."""
    ch = channel_of(msg)
    if ch == MAIN or msg.get("agent") == name:
        return True
    if ALL in chans or ch in chans:
        return True
    return mentions_in(msg.get("text") or "", name, chans, reg, int(msg.get("seq") or 0))


def sees(name: str, m: dict, msg: dict, reg: dict | None) -> bool:
    """Member.Sees with the current set."""
    return sees_in(name, effective_channels(name, m), msg, reg)


def member_sets(name: str, m: dict, msgs: list[dict]) -> list[list[str]]:
    """The member's effective set as of each message."""
    return [effective_of(name, m, s) for s in channels_at(name, m.get("channels"), msgs)]


def member_visible(name: str, m: dict, msgs: list[dict], reg: dict) -> list[bool]:
    """View{Member}.Visible: SeesIn with ChannelsAt and ActiveAt."""
    sets = member_sets(name, m, msgs)
    return [sees_in(name, sets[i], x, reg) for i, x in enumerate(msgs)]


def called_on_in(name: str, m: dict, msgs: list[dict], after: int, reg: dict) -> bool:
    """board.CalledOnIn: a message after `after`, not the member's own, that
    calls on it (by name, prefix, @all, or @#channel of its set then)."""
    sets = None
    for i, x in enumerate(msgs):
        if int(x.get("seq") or 0) <= after or x.get("agent") == name:
            continue
        text = x.get("text") or ""
        if mentions(text, name):
            return True
        if reg and "@#" in text:
            if sets is None:
                sets = member_sets(name, m, msgs)
            if mentions_in(text, name, sets[i], reg, int(x["seq"])):
                return True
    return False


def calls(name: str, m: dict, msg: dict, reg: dict, msgs: list[dict] | None = None) -> bool:
    """Whether msg (not a control, not the member's own) calls on member name,
    with its current set."""
    if is_control(msg) or msg.get("agent") == name:
        return False
    return mentions_in(msg.get("text") or "", name, effective_channels(name, m), reg,
                       int(msg.get("seq") or 0))


# ---------------------------------------------------------------- views
class View:
    """board.View: exactly one of member (its own view), channels, or all."""

    def __init__(self, member: str | None = None, channels: list[str] | None = None,
                 all: bool = False):
        self.member = member
        self.channels = ["" if c == MAIN else c for c in (channels or [])]
        self.all = all

    def selects_main(self) -> bool:
        return self.all or bool(self.member) or "" in self.channels

    def validate(self, members: dict) -> None:
        if self.all or self.channels:
            return
        if self.member:
            if self.member not in members:
                raise wrap(ERR_NOT_MEMBER, goq(self.member))
            return
        raise ToolError(f"{ERR_INVALID}: empty view", ERR_INVALID)

    def visible(self, members: dict, msgs: list[dict], reg: dict) -> list[bool]:
        self.validate(members)
        if self.all:
            return [True] * len(msgs)
        if self.channels:
            return [(x.get("channel") or "") in self.channels for x in msgs]
        return member_visible(self.member, members[self.member], msgs, reg)

    def since(self, members, msgs, reg, after: int, limit: int) -> list[dict]:
        vis = self.visible(members, msgs, reg)
        out = [x for i, x in enumerate(msgs) if vis[i] and int(x["seq"]) > after]
        return out[:limit] if limit > 0 else out

    def latest(self, members, msgs, reg, limit: int) -> list[dict]:
        vis = self.visible(members, msgs, reg)
        out = [x for i, x in enumerate(msgs) if vis[i]]
        return out[-limit:] if limit > 0 else out

    def unread(self, members, msgs, reg, after: int, upto: int | None = None) -> list[dict]:
        """View.Unread: visible, not a control, after < seq <= upto."""
        vis = self.visible(members, msgs, reg)
        return [x for i, x in enumerate(msgs) if vis[i] and not is_control(x)
                and int(x["seq"]) > after and (upto is None or int(x["seq"]) <= upto)]


def unread_count(name: str, m: dict, msgs: list[dict], reg: dict) -> int:
    """Visible non-control posts after the member's read cursor."""
    after = int(m.get("last_read_seq") or 0)
    vis = member_visible(name, m, msgs, reg)
    return sum(1 for i, x in enumerate(msgs) if vis[i] and not is_control(x) and int(x["seq"]) > after)


# ---------------------------------------------------------------- defaults
def home_channel_in(stored, reg: dict) -> str:
    """Member.HomeChannelIn: the first active channel of the stored set; "*"
    or none gives main ("")."""
    if not isinstance(stored, list):
        return ""
    for c in stored:
        if c == ALL:
            return ""
        e = reg.get(c)
        if e and not e.get("archived"):
            return c
    return ""


def inherit_channels(explicit: list[str] | None, adder: dict | None) -> list[str] | None:
    """board.InheritChannels: explicit channels (normalized; ["main"] gives
    [] = main only), else the adder's stored set when the adder's role is
    exactly "worker", else None (role default)."""
    if explicit is not None:
        return normalize_channels(explicit)
    if adder and adder.get("role") == "worker" and isinstance(adder.get("channels"), list):
        return list(adder["channels"])
    return None


def brief_channel(explicit: str | None, first_set, reg: dict) -> str:
    """board.BriefChannel: an explicit channel as given (main -> ""), else the
    new workers' home channel."""
    if explicit:
        return "" if explicit == MAIN else explicit
    return home_channel_in(first_set, reg)


# ---------------------------------------------------------------- channel ops
def valid_channel_name(name: str) -> bool:
    return 1 <= len(name.encode()) <= MAX_CHANNEL_NAME and bool(_CHANNEL_NAME.match(name)) \
        and name not in RESERVED_CHANNELS


def validate_channel_name(name: str) -> None:
    """board.ValidateChannelName (no lowercasing)."""
    if name in RESERVED_CHANNELS:
        raise ToolError(f"{ERR_INVALID}: channel name {goq(name)} is reserved", ERR_INVALID)
    if not valid_channel_name(name):
        raise ToolError(f"{ERR_INVALID}: channel name {goq(name)} must be 1-{MAX_CHANNEL_NAME} lowercase "
                        "letters, digits or '-', starting with a letter", ERR_INVALID)


def validate_active_channel(c: str, reg: dict) -> None:
    """validateActiveChannel: exists and is not archived."""
    e = reg.get(c)
    if e is None:
        raise ToolError(f"{ERR_NO_CHANNEL}: #{c} (active channels: {active_channels_text(reg)})",
                        ERR_NO_CHANNEL)
    if e.get("archived"):
        raise ToolError(f"{ERR_ARCHIVED}: #{c} (active channels: {active_channels_text(reg)})",
                        ERR_ARCHIVED)


def validate_post_channel(c: str, reg: dict) -> None:
    """board.ValidatePostChannel: main is fine, else an active channel."""
    if c in ("", MAIN):
        return
    validate_active_channel(c, reg)


def _same_set(a, b) -> bool:
    return list(a or []) == list(b or [])


def prepare_channel_op(op: str, actor: str, target: str, chans: list[str], topic: str,
                       members: dict, reg: dict) -> tuple[str, dict] | None:
    """board.ValidateChannelOp + PrepareChannelOp: the control post's
    (text, control), or None when there is nothing to change.

    op is create / archive (chans = [channel]) or subscribe / unsubscribe
    (target = the member to move, chans = the channels)."""
    from .validate import validate_kill, validate_live_member
    validate_live_member(members, actor)
    if op == "create":
        ch = chans[0] if chans else ""
        validate_channel_name(ch)
        if ch in reg:
            raise wrap(ERR_NAME_TAKEN, f"channel #{ch}")
        if len(topic.encode()) > MAX_TOPIC_BYTES:
            raise ToolError(f"{ERR_INVALID}: topic is longer than {MAX_TOPIC_BYTES} bytes", ERR_INVALID)
        if any(c in topic for c in "@\n\r"):
            raise ToolError(f"{ERR_INVALID}: a topic may not contain '@' or line breaks", ERR_INVALID)
        text = f"[channel] {actor} created #{ch}" + (f": {topic}" if topic else "")
        ctl = {"op": "create", "channel": ch}
        if topic:
            ctl["topic"] = topic
        return text, ctl
    if op == "archive":
        ch = chans[0] if chans else ""
        e = reg.get(ch)
        if e is None:
            raise wrap(ERR_NO_CHANNEL, f"#{ch}")
        if actor != COORDINATOR and e.get("created_by") != actor:
            raise wrap(ERR_NOT_COORDINATOR, f"#{ch} was created by {goq(e.get('created_by') or '')}")
        if e.get("archived"):
            return None
        return f"[channel] {actor} archived #{ch}", {"op": "archive", "channel": ch}
    if op not in ("subscribe", "unsubscribe"):
        raise ToolError(f"{ERR_INVALID}: channel op {goq(op)}", ERR_INVALID)
    target = target or actor
    if target != actor:
        validate_kill(members, actor, [target])
    tm = members.get(target)
    if tm is None:
        raise wrap(ERR_NOT_MEMBER, goq(target))
    if is_killed(tm):
        raise wrap(ERR_KILLED, goq(target))
    if not chans:
        raise ToolError(f"{ERR_INVALID}: no channels to {op}", ERR_INVALID)
    for c in chans:
        if c in ("", MAIN):
            if op == "unsubscribe":
                raise ToolError(f"{ERR_MAIN_CHANNEL}: it cannot be unsubscribed from", ERR_MAIN_CHANNEL)
            continue
        if c == ALL:
            continue
        if op == "unsubscribe":
            if c not in reg:
                raise wrap(ERR_NO_CHANNEL, f"#{c}")
        else:
            validate_active_channel(c, reg)
    wanted = normalize_channels(chans)
    if not wanted:
        return None
    stored = tm.get("channels") if isinstance(tm.get("channels"), list) else None
    cur = list(effective_channels(target, tm))
    if op == "subscribe":
        if ALL in cur:
            return None
        nxt = cur + [c for c in wanted if c not in cur]
    else:
        if ALL in cur and ALL not in wanted:
            raise ToolError(f"{ERR_INVALID}: {goq(target)} is subscribed to every channel (*); "
                            "unsubscribe it from * first", ERR_INVALID)
        nxt = [c for c in cur if c not in wanted]
    if _same_set(nxt, stored):
        return None
    listed = ", ".join("every channel" if c == ALL else f"#{c}" for c in wanted)
    verb = "subscribed to" if op == "subscribe" else "unsubscribed from"
    text = f"[channel] {target} {verb} {listed}" + (f" (by {actor})" if actor != target else "")
    first = wanted[0]
    ctl = {"op": op}
    if first != ALL:
        ctl["channel"] = first
    ctl.update({"members": [target], "prev": {target: stored}, "next": {target: nxt}})
    return text, ctl


def apply_control(members: dict, ctl: dict) -> None:
    """board.ApplyControl for member sets: each listed member takes next."""
    if ctl.get("op") in ("subscribe", "unsubscribe"):
        for n in ctl.get("members") or []:
            if n in members:
                v = (ctl.get("next") or {}).get(n)
                members[n]["channels"] = list(v) if isinstance(v, list) else None
