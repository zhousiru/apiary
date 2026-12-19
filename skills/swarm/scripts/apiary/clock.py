"""Board time strings: local "YYYY-MM-DD HH:MM:SS", as agy writes them
(time.Now().Format("2006-01-02 15:04:05"))."""

from __future__ import annotations

import time


def now() -> float:
    return time.time()


def board_time(t: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t if t is not None else time.time()))


def parse_board_time(s) -> float:
    if isinstance(s, (int, float)):
        return float(s)
    try:
        return time.mktime(time.strptime(str(s), "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return 0.0
