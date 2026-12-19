"""Plain-text rendering of posts for humans (the terminal board).
The tools themselves return agy's JSON."""

from __future__ import annotations

import time

from ..clock import parse_board_time


def fmt_time(t) -> str:
    return time.strftime("%H:%M", time.localtime(parse_board_time(t)))


def fmt_msg(msg: dict) -> str:
    ch = msg.get("channel")
    head = f"#{msg['seq']} {fmt_time(msg.get('time', 0))} {msg.get('agent', '?')}"
    if ch:
        head += f" [#{ch}]"
    text = str(msg.get("text", "")).rstrip()
    if "\n" in text:
        return head + ":\n" + "\n".join("  " + ln for ln in text.splitlines())
    return f"{head}: {text}"
