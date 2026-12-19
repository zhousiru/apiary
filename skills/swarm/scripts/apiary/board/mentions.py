"""Member mentions, following agy's rules.

Routing (`mentions`) is a plain scan: "@name" at a word start, followed by a
non-name rune or the end, calls on name; "@prefix" calls on every
"<prefix>-<n>" copy; "@all" on everyone. It ignores code spans, so a
backticked "@bob" still calls bob.

Validation (`scan_member_mentions`) is code-aware: fenced blocks (``` / ~~~,
an unclosed fence runs to the end), inline spans of n backticks closed by
exactly n, and suffixes that make an "@" an address rather than a mention
(@scope/pkg, @example.com, @fn(...), @x//).
"""

from __future__ import annotations

import unicodedata
from typing import NamedTuple

from ..errors import ERR_INVALID, ToolError

ALL_TOKEN = "all"
PLACEHOLDER_NAMES = ("mention", "name")

# member status in the roster index
LIVE, KILLED, INACTIVE = 1, 2, 3
_RANK = {LIVE: 3, INACTIVE: 2, KILLED: 1}


def is_name_rune(c: str) -> bool:
    """unicode.IsLetter || unicode.IsDigit || '-' || '_'."""
    return c.isalpha() or c in "-_" or unicodedata.category(c) == "Nd"


def copy_prefix(name: str) -> tuple[str, int] | None:
    """"w-3" -> ("w", 3). The suffix is ASCII digits not starting with 0."""
    i = name.rfind("-")
    if i <= 0 or i == len(name) - 1:
        return None
    suf = name[i + 1:]
    if not all("0" <= c <= "9" for c in suf) or suf[0] == "0":
        return None
    return name[:i], int(suf)


def _named(lower_text: str, lower_name: str) -> bool:
    if not lower_name:
        return False
    i = lower_text.find("@")
    while i >= 0:
        if not (i > 0 and is_name_rune(lower_text[i - 1])):
            if lower_text.startswith(lower_name, i + 1):
                j = i + 1 + len(lower_name)
                if j >= len(lower_text) or not is_name_rune(lower_text[j]):
                    return True
        i = lower_text.find("@", i + 1)
    return False


def mentions(text: str, name: str) -> bool:
    """board.Mentions: text calls on name by name, by copy prefix, or @all."""
    lt, ln = (text or "").lower(), (name or "").lower()
    if _named(lt, ln) or _named(lt, ALL_TOKEN):
        return True
    cp = copy_prefix(ln)
    return bool(cp and _named(lt, cp[0]))


# ---------------------------------------------------------------- scanning
class Mention(NamedTuple):
    token: str        # as written after "@" ("<name>" for the placeholder)
    name: str         # lowercased
    placeholder: bool  # "@<name>" / "@<mention>"


def next_line_start(text: str, i: int) -> int:
    k = text.find("\n", i)
    return len(text) if k < 0 else k + 1


def _run(text: str, i: int, c: str) -> int:
    j = i
    while j < len(text) and text[j] == c:
        j += 1
    return j - i


def parse_fence_line(text: str, i: int, in_fence: bool, fence_char: str,
                     fence_len: int) -> tuple[bool, str, int]:
    """A fence line at i: up to 3 spaces, then >= 3 ` or ~.
    An opener's info string may not hold a backtick (for ` fences); a closer
    must repeat the opener's char at least as long, followed by blanks only."""
    j = i
    while True:
        if j >= len(text):
            return False, "", 0
        if j - i >= 3 or text[j] != " ":
            break
        j += 1
    c = text[j]
    if c not in "`~":
        return False, "", 0
    run = _run(text, j, c)
    if run < 3:
        return False, "", 0
    k = j + run
    if in_fence:
        if fence_char != c or fence_len > run:
            return False, "", 0
        for ch in text[k:]:
            if ch == "\n":
                break
            if ch not in " \t\r":
                return False, "", 0
        return True, c, run
    end = text.find("\n", k)
    info = text[k:] if end < 0 else text[k:end]
    if c == "`" and "`" in info:
        return False, "", 0
    return True, c, run


def has_closing_backticks(rest: str, n: int) -> bool:
    """a later run of exactly n backticks before a blank line
    or a fence line."""
    j = 0
    while j < len(rest):
        c = rest[j]
        if c == "\n":
            k = j + 1
            while k < len(rest) and rest[k] in " \t\r":
                k += 1
            if k < len(rest) and rest[k] == "\n":
                return False
            if parse_fence_line(rest, j + 1, False, "", 0)[0]:
                return False
            j += 1
            continue
        if c == "`":
            run = _run(rest, j, "`")
            if run == n:
                return True
            j += run
            continue
        j += 1
    return False


def is_non_mention_suffix(name: str, rest: str) -> bool:
    """what follows the name makes it an address, not a mention."""
    if rest.startswith("//"):
        return True
    if rest.startswith("(") and name not in PLACEHOLDER_NAMES:
        return True
    if len(rest) >= 2 and rest[0] == "/":
        r = rest[1]
        if is_name_rune(r) or r == ".":
            return True
    if len(rest) >= 2 and rest[0] == ".":
        r = rest[1]
        if r.isalpha() or unicodedata.category(r) == "Nd" or r == "_":
            return True
    return False


def scan_member_mentions(text: str) -> list[Mention]:
    """the member mentions outside code, deduplicated by
    lowercase name, in order of first appearance."""
    if "@" not in text:
        return []
    seen: set[str] = set()
    out: list[Mention] = []

    def add(token: str, name: str, ph: bool) -> None:
        if name not in seen:
            seen.add(name)
            out.append(Mention(token, name, ph))

    n = len(text)
    line_start, in_fence, fence_char, fence_len, span = True, False, "", 0, 0
    i = 0
    while i < n:
        if line_start and span == 0:
            ok, ch, run = parse_fence_line(text, i, in_fence, fence_char, fence_len)
            if ok:
                fence_char, fence_len = ("", 0) if in_fence else (ch, run)
                in_fence = not in_fence
                i = next_line_start(text, i)
                continue
            if in_fence:
                i = next_line_start(text, i)
                continue
        c = text[i]
        if c == "\n":
            i += 1
            line_start = True
            continue
        if c == "`":
            run = _run(text, i, "`")
            if span > 0:
                if run == span:
                    span = 0
            elif has_closing_backticks(text[i + run:], run):
                span = run
            i += run
            line_start = False
            continue
        line_start = False
        if span > 0 or c != "@":
            i += 1
            continue
        if i > 0 and is_name_rune(text[i - 1]):
            i += 1
            continue
        if i + 1 >= n:
            break
        if text[i + 1] == "<":
            rest = text[i + 2:]
            if len(rest) >= 5 and rest[4] == ">" and rest[:4].lower() == "name":
                add("<name>", "<name>", True)
                i += 7
                continue
            if len(rest) >= 8 and rest[7] == ">" and rest[:7].lower() == "mention":
                add("<mention>", "<mention>", True)
                i += 10
                continue
        j = i + 1
        while j < n and is_name_rune(text[j]):
            j += 1
        token = text[i + 1:j]
        if not token:
            i += 1
            continue
        name = token.lower()
        if not is_non_mention_suffix(name, text[j:]):
            add(token, name, False)
        i = j
    return out


# ---------------------------------------------------------------- checks
def placeholder_error(token: str) -> ToolError:
    return ToolError(f"{ERR_INVALID}: placeholder mention: `@{token}` addresses nobody; name a swarm "
                     "member or `@all` (wrap placeholders in backticks to quote them)", ERR_INVALID)


def member_status(m: dict) -> int:
    from .members import is_killed, is_live
    if is_live(m):
        return LIVE
    return KILLED if is_killed(m) else INACTIVE


def index_roster_mentions(members: dict) -> dict[str, int]:
    """Each member name and its copy prefix -> live / inactive / killed,
    live beating inactive beating killed."""
    idx: dict[str, int] = {}
    for name, m in members.items():
        st = member_status(m)
        lname = name.lower()
        keys = [lname]
        cp = copy_prefix(lname)
        if cp:
            keys.append(cp[0])
        for k in keys:
            if k not in idx or _RANK[st] > _RANK[idx[k]]:
                idx[k] = st
    return idx


def check_member_mentions(text: str, members: dict) -> list[str]:
    """board.CheckMemberMentions: refuses a placeholder, warns (in order of
    first appearance) about names that address nobody."""
    warns: list[str] = []
    idx = None
    for m in scan_member_mentions(text):
        if m.placeholder:
            raise placeholder_error(m.token)
        if m.name == ALL_TOKEN:
            continue
        if idx is None:
            idx = index_roster_mentions(members)
        st = idx.get(m.name)
        if st == LIVE:
            continue
        if st == KILLED:
            warns.append(f"`@{m.name}` addressed nobody (killed member)")
        elif st == INACTIVE:
            warns.append(f"`@{m.name}` addressed nobody (inactive member)")
        elif m.name in PLACEHOLDER_NAMES:
            raise placeholder_error(m.name)
        else:
            warns.append(f"`@{m.name}` addressed nobody (unknown member)")
    return warns


def check_placeholder_mentions(text: str, names: list[str]) -> None:
    """board.CheckPlaceholderMentions (add briefs and tasks): "@<name>" /
    "@<mention>" anywhere outside code, and a bare @name / @mention that is no
    member's name or copy prefix."""
    for m in scan_member_mentions(text):
        if m.placeholder:
            raise placeholder_error(m.token)
        if m.name in PLACEHOLDER_NAMES:
            known = False
            for n in names:
                ln = n.lower()
                cp = copy_prefix(ln)
                if ln == m.name or (cp and cp[0] == m.name):
                    known = True
                    break
            if not known:
                raise placeholder_error(m.name)
