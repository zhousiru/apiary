"""Terminal swarm board, shaped like agy's `/swarm board`.

Panes: Roster | Posts | Message.  Keys:
  tab / shift+tab  move between panes      j/k or arrows  move selection
  enter            show / hide the message  z              zoom the focused pane
  [ ]              previous / next post     p              filter posts to the selected member
  f                follow new posts         o              open the selected member's conversation
  r                refresh                  q / esc        back out / quit
`--tail` prints the board as plain text and follows it (for SSH and phones).
"""

from __future__ import annotations

import curses
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

from . import board as B
from . import view
from .cli import BIN, Flags, need, parse_flags
from .errors import ToolError

STATE_GLYPH = {"working": "●", "waiting": "○", "paused": "◌", "stopped": "◇", "attached": "◆", "killed": "✕"}


def tail(sw) -> int:
    seen = 0
    try:
        while True:
            for m in sw.messages():
                if m["seq"] > seen:
                    print(B.fmt_msg(m), flush=True)
                    seen = m["seq"]
            time.sleep(1)
    except KeyboardInterrupt:
        return 0


class Board:
    def __init__(self, sw):
        self.sw = sw
        self.focus = 1  # 0 roster, 1 posts, 2 message
        self.sel_member = 0
        self.sel_post = -1  # -1 = last
        self.follow = True
        self.show_msg = True
        self.zoom = False
        self.filter: str | None = None
        self.status = ""

    def data(self):
        snap = view.snapshot(self.sw)
        posts = [m for m in snap["messages"] if not m.get("control")]
        if self.filter:
            fm = self.sw.load()["members"].get(self.filter, {})
            reg = B.registry(snap["messages"])
            posts = [m for m in posts if m.get("agent") == self.filter or B.calls(self.filter, fm, m, reg)]
        return snap, posts

    def draw(self, scr):
        snap, posts = self.data()
        h, w = scr.getmaxyx()
        scr.erase()
        title = snap["title"] or "swarm"
        hdr = f" {title}  {snap['swarm_id']}   members {sum(1 for m in snap['members'] if not m['killed'])} · posts #{snap['head']}"
        if self.filter:
            hdr += f" · filter: {self.filter}"
        if self.follow:
            hdr += " · following"
        scr.addnstr(0, 0, hdr.ljust(w), w, curses.A_REVERSE)
        plan = snap.get("plan") or {}
        top = 1
        if plan.get("goal") and h >= 28 and not self.zoom:
            g = plan["goal"]
            scr.addnstr(top, 1, f"Overview  {g.get('title', '')} — {g.get('line', '')}", w - 2, curses.A_BOLD)
            top += 2
        members = snap["members"]
        self.sel_member = max(0, min(self.sel_member, len(members) - 1))
        if posts:
            if self.follow or self.sel_post < 0 or self.sel_post >= len(posts):
                self.sel_post = len(posts) - 1
        rw = 0 if (self.zoom and self.focus != 0) else (w if self.zoom else min(34, w // 3))
        body_h = h - top - 1
        msg_h = 0 if not self.show_msg or (self.zoom and self.focus != 2) else (body_h if self.zoom else body_h // 2)
        # roster
        if rw:
            for i, m in enumerate(members[: body_h]):
                g = STATE_GLYPH.get(m["state"], "?")
                line = f"{g} {m['name']:<16.16} {m['state']:<8} {m['model'][:16]}"
                attr = curses.A_REVERSE if (i == self.sel_member and self.focus == 0) else \
                    (curses.A_BOLD if i == self.sel_member else 0)
                if m["killed"]:
                    attr |= curses.A_DIM
                scr.addnstr(top + i, 0, line.ljust(rw - 1), rw - 1, attr)
            for y in range(top, top + body_h):
                if rw < w:
                    scr.addch(y, rw - 1, curses.ACS_VLINE)
        px = 0 if rw >= w else rw
        pw = w - px
        if pw > 0 and not (self.zoom and self.focus == 0):
            feed_h = body_h - msg_h
            if feed_h > 0:
                start = max(0, min(self.sel_post - feed_h // 2, len(posts) - feed_h))
                for i, m in enumerate(posts[start: start + feed_h]):
                    idx = start + i
                    first = m.get("text", "").strip().splitlines()[0] if m.get("text") else ""
                    ch = f"[#{m['channel']}] " if m.get("channel") else ""
                    line = f"#{m['seq']:<4} {B.fmt_time(m.get('time'))} {m.get('agent', ''):<14.14} {ch}{first}"
                    attr = curses.A_REVERSE if (idx == self.sel_post and self.focus == 1) else \
                        (curses.A_BOLD if idx == self.sel_post else 0)
                    scr.addnstr(top + i, px, line.ljust(pw), pw, attr)
            if msg_h and posts and 0 <= self.sel_post < len(posts):
                m = posts[self.sel_post]
                y0 = top + feed_h
                scr.addnstr(y0, px, ("─" * pw), pw)
                head = f"#{m['seq']} {m.get('agent')} · {m.get('time')}" + (f" · #{m['channel']}" if m.get("channel") else "")
                scr.addnstr(y0 + 1, px, head, pw, curses.A_BOLD)
                lines = []
                for para in str(m.get("text", "")).splitlines() or [""]:
                    lines.extend(textwrap.wrap(para, max(10, pw - 1)) or [""])
                for i, ln in enumerate(lines[: max(0, msg_h - 2)]):
                    scr.addnstr(y0 + 2 + i, px, ln, pw)
        foot = self.status or "tab pane · enter msg · z zoom · [ ] posts · p filter · f follow · o open · q quit"
        scr.addnstr(h - 1, 0, foot.ljust(w - 1), w - 1, curses.A_DIM)
        scr.refresh()
        return snap, posts

    def open_member(self, scr, snap):
        members = snap["members"]
        if not members:
            return
        name = members[self.sel_member]["name"]
        if name == "coordinator":
            self.status = "the coordinator is your own conversation"
            return
        curses.endwin()
        print(f"opening {name}'s conversation; exit it to return to the board…", flush=True)
        subprocess.call([sys.executable, str(BIN), "swarm", "attach", "--name", name, "--swarm", self.sw.id])
        scr.refresh()

    def loop(self, scr):
        curses.curs_set(0)
        scr.timeout(1000)
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        while True:
            try:
                snap, posts = self.draw(scr)
            except curses.error:
                snap, posts = view.snapshot(self.sw), []
            k = scr.getch()
            if k == -1:
                continue
            self.status = ""
            if k in (ord("q"), 27):
                if self.zoom:
                    self.zoom = False
                elif self.filter:
                    self.filter = None
                else:
                    return
            elif k == 9:
                self.focus = (self.focus + 1) % 3
            elif k == curses.KEY_BTAB:
                self.focus = (self.focus - 1) % 3
            elif k in (ord("j"), curses.KEY_DOWN):
                if self.focus == 0:
                    self.sel_member += 1
                else:
                    self.follow = False
                    self.sel_post = min(len(posts) - 1, self.sel_post + 1)
            elif k in (ord("k"), curses.KEY_UP):
                if self.focus == 0:
                    self.sel_member = max(0, self.sel_member - 1)
                else:
                    self.follow = False
                    self.sel_post = max(0, self.sel_post - 1)
            elif k == ord("["):
                self.follow = False
                self.sel_post = max(0, self.sel_post - 1)
            elif k == ord("]"):
                self.sel_post = min(len(posts) - 1, self.sel_post + 1)
            elif k in (10, 13, curses.KEY_ENTER):
                self.show_msg = not self.show_msg
            elif k == ord("z"):
                self.zoom = not self.zoom
            elif k == ord("f"):
                self.follow = not self.follow
            elif k == ord("p"):
                if snap["members"]:
                    n = snap["members"][self.sel_member]["name"]
                    self.filter = None if self.filter == n else n
                    self.sel_post = -1
            elif k == ord("o"):
                self.open_member(scr, snap)


def main(argv: list[str]) -> int:
    raw = parse_flags([a for a in argv if a != "--tail"])
    if argv and not argv[0].startswith("--"):
        raw = parse_flags(["--swarm", argv[0]] + [a for a in argv[1:] if a != "--tail"])
    try:
        sw = need(Flags(raw))
    except ToolError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if "--tail" in argv or not sys.stdout.isatty():
        return tail(sw)
    os.environ.setdefault("ESCDELAY", "25")
    curses.wrapper(Board(sw).loop)
    return 0
