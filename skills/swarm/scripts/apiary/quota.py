"""Model quota: agy's rules
over the quota numbers the harnesses report.

The numbers come from structured signals, recorded per harness (quota is per
account on both, not per swarm) in <state root>/quota.json:

- Claude Code: the `rate_limit_event` lines of `claude -p --output-format
  stream-json` (`rate_limit_info.unifiedWindows.<window>.utilization` /
  `resetsAt`, `status`, `isUsingOverage` / `overageStatus`), parsed from each
  worker turn's log by the supervisor.
- agy: `agy usage --json` (its stream-json output carries no quota): per
  model group (Gemini models; Claude and GPT models) a weekly and a 5-hour
  bucket with `remaining_fraction` / `reset_time`; read after a failed turn
  and, at most every AGY_REFRESH_S, when a lookup needs it. `useG1Credits` in
  agy's settings plays agy's AI credits.
- Codex: the `rate_limits` of the session rollout (`primary` / `secondary`
  `used_percent` / `resets_at`, `credits.has_credits` / `unlimited`), read
  after each worker turn and, for `models` / add / model, from the newest
  rollout on the machine (any Codex session, the coordinator's included).

The binding window is the one with the least remaining. A window whose reset
time has passed is dropped (its numbers are stale). Overage (Claude) and
credits (Codex) play agy's "AI credits": no low-quota warning, no refusal.

Every record carries the time the harness reported its numbers, not the time
they were read: a long turn's last numbers are older than another turn's
rejection that was read first.

A worker whose turn failed on quota is paused (`pause`, on its row as
`quota_pause`) until the used-up windows reset; wake.quota_hold and the
supervisor keep it asleep until then and resume it.

The reserve: workers on the coordinator's plan are paused the same way a
little before the limit, so that the coordinator and the user can still work
(`reserve_lines`, `reserve_pause`). Credits that pay switch it off. What is left
also pays for compacting a long conversation whose prompt cache would not
outlive the pause (supervisor.compacts): resuming it whole costs far more.
"""

from __future__ import annotations

import contextlib
import fcntl
import glob
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

LOW_FRACTION = 0.2  # isLowQuota: 0.2f
FAMILIES = ("opus", "sonnet", "haiku", "fable")
RESET_GRACE_S = float(os.environ.get("APIARY_QUOTA_GRACE", "30"))  # resume this long after a reset
# the reserve in percent, (5-hour, weekly); agy's numbers are minutes old when read
RESERVE = (5.0, 2.0)
RESERVE_AGY = (10.0, 2.0)
PROBE_S = 900.0  # the harness named no reset time: try again after this
# The 5-hour reserve is raised by what the plan burns in BURN_LEAD_S at its rate
# over the last BURN_SPAN_S, at most BURN_MAX: turns end a step late and replies in
# flight finish, and six workers burn 5% a minute.
BURN_LEAD_S = 120.0
BURN_SPAN_S = 120.0
BURN_MAX = 0.15
LONG_PAUSE_S = 6 * 3600.0  # longer than a 5-hour window can hold: the user decides
# agy's "Resets in 2h30m18s."
RESETS_IN_RE = re.compile(r"resets? in\s+((?:\d+\s*[dhms]\s*)+)", re.I)


@dataclass
class Quota:
    remaining: float | None      # remaining_fraction, 0..1
    resets_at: float | None      # unix seconds
    credits: bool = False        # agy's AI credits: overage / Codex credits can pay


# ---------------------------------------------------------------- signals
def from_claude(info: dict, t: float = 0) -> dict | None:
    """A Claude `rate_limit_event.rate_limit_info` -> a harness record."""
    if not isinstance(info, dict):
        return None
    windows = []
    for name, w in (info.get("unifiedWindows") or {}).items():
        if not isinstance(w, dict) or w.get("utilization") is None:
            continue
        rem = max(0.0, 1.0 - float(w["utilization"]))
        if w.get("status") == "rejected":
            rem = 0.0
        windows.append({"name": name, "remaining": rem, "resets_at": float(w.get("resetsAt") or 0)})
    if info.get("status") == "rejected" and not any(w["remaining"] <= 0 for w in windows):
        windows.append({"name": info.get("rateLimitType") or "limit", "remaining": 0.0,
                        "resets_at": float(info.get("resetsAt") or 0)})
    credits = bool(info.get("isUsingOverage")) or info.get("overageStatus") in ("allowed", "allowed_warning")
    return {"t": t or time.time(), "windows": windows, "credits": credits,
            "rejected": info.get("status") == "rejected"}


def from_codex(rl: dict, t: float = 0) -> dict | None:
    """A Codex rollout `rate_limits` object -> a harness record."""
    if not isinstance(rl, dict):
        return None
    windows = []
    only = rl.get("limit_id") if rl.get("limit_id") not in (None, "", "codex") else ""
    for key in ("primary", "secondary"):
        w = rl.get(key)
        if not isinstance(w, dict) or w.get("used_percent") is None:
            continue
        win = {"name": f"{key} ({w.get('window_minutes') or '?'} min)",
               "remaining": max(0.0, 1.0 - float(w["used_percent"]) / 100.0),
               "resets_at": float(w.get("resets_at") or 0)}
        if only:
            win["models"] = [only]
        windows.append(win)
    cr = rl.get("credits") or {}
    try:
        balance = float(cr.get("balance") or 0)
    except (TypeError, ValueError):
        balance = 0.0
    credits = bool(cr.get("unlimited")) or (bool(cr.get("has_credits")) and balance > 0)
    return {"t": t or time.time(), "windows": windows, "credits": credits}


def rfc3339(s: str) -> float:
    """An RFC 3339 time as unix seconds, 0 when there is none."""
    try:
        t = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return 0.0
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


def _words(text: str) -> set[str]:
    """Lowercase words, numbers dropped ("Gemini 4 Neon" -> {gemini, neon})."""
    return {w for w in re.split(r"[^a-z0-9]+", text.lower()) if w and not w.replace(".", "").isdigit()}


def _name_in_slug(name: str, slug: str) -> bool:
    """A group's model name matches a slug when all its words are in it
    ("Gemini Neon" / "Gemini 4 Neon" -> gemini-4-neon-high, "Claude Opus 5.5"
    -> claude-opus-5-5-high): agy renames display names more often than slugs."""
    w = _words(name)
    return bool(w) and w <= _words(slug)


def from_agy(data: dict, catalog: list[tuple[str, str]] | None = None, credits: bool = False) -> dict | None:
    """`agy usage --json` -> a harness record. Each bucket is a window for
    the models of its group: the group's description names them ("Models
    within this group: Gemini 4 Neon, ..."), matched against the display
    names of `agy models` (catalog); without a catalog, by the group's name."""
    if not isinstance(data, dict):
        return None
    groups = (((data.get("command") or {}).get("data") or {}).get("groups")) or data.get("groups")
    if not isinstance(groups, list):
        return None
    windows = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        desc = str(g.get("description") or "")
        names = [x.strip().lower() for x in desc.split(":", 1)[-1].split(",")] if ":" in desc else []
        models, prefixes = [], []
        for slug, disp in catalog or []:
            base = re.sub(r"\s*\([^)]*\)\s*$", "", disp or "").strip().lower()
            if (base and (base in names or (disp or "").strip().lower() in names)) or \
                    any(_name_in_slug(nm, slug) for nm in names):
                models.append(slug)
        if not models:
            gname = str(g.get("name") or "").lower()
            prefixes = [p for p in ("gemini", "claude", "gpt") if p in gname]
        for b in g.get("buckets") or []:
            if not isinstance(b, dict) or b.get("remaining_fraction") is None:
                continue
            w = {"name": f"{g.get('name', '')}: {b.get('name') or b.get('window') or b.get('id')}",
                 "remaining": max(0.0, min(1.0, float(b["remaining_fraction"]))),
                 "resets_at": rfc3339(str(b.get("reset_time") or ""))}
            if models:
                w["models"] = models
            elif prefixes:
                w["prefixes"] = prefixes
            windows.append(w)
    return {"t": time.time(), "windows": windows, "credits": bool(credits)}


def exhausted_record(rec: dict | None, now: float | None = None) -> bool:
    """A turn that failed while this record says a window is used up (and no
    credits pay) failed on quota."""
    if not rec:
        return False
    now = time.time() if now is None else now
    if rec.get("credits"):
        return False
    if rec.get("rejected"):
        return True
    return any(w["remaining"] <= 0 and (not w.get("resets_at") or w["resets_at"] > now)
               for w in rec.get("windows") or [])


# ---------------------------------------------------------------- the store
def _store() -> Path:
    from .store import state_root
    return state_root() / "quota.json"


def load() -> dict:
    try:
        return json.loads(_store().read_text())
    except (OSError, ValueError):
        return {}


@contextlib.contextmanager
def _locked():
    p = _store()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(p) + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def record(harness: str, rec: dict | None) -> None:
    """Keep the latest numbers a harness reported (the newest wins)."""
    if not rec or not harness:
        return
    with _locked():
        data = load()
        old = data.get(harness) or {}
        if float(old.get("t") or 0) > float(rec.get("t") or 0):
            return
        failed = float(old.get("credits_failed_until") or 0)
        if failed > float(rec.get("t") or time.time()) and not rec.get("credits_failed_until"):
            # a turn already failed on quota with credits on: a fresh reading of the
            # setting does not make credits pay again before the windows reset
            rec = {**rec, "credits": False, "credits_failed_until": failed}
        data[harness] = rec
        tmp = _store().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, _store())


CODEX_REFRESH_S = 60.0  # the supervisor lives for hours: read the rollouts again
_refreshed: dict[str, float] = {}


def latest_codex_rate_limits() -> tuple[dict | None, float]:
    """The newest `rate_limits` in the newest Codex rollout on this machine,
    and when Codex reported it."""
    base = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    days = sorted(glob.glob(os.path.join(base, "sessions", "*", "*", "*")))[-2:]
    files = [f for d in days for f in glob.glob(os.path.join(d, "rollout-*.jsonl"))]
    for path in sorted(files, key=lambda f: os.path.getmtime(f), reverse=True)[:3]:
        rl, t = rollout_rate_limits(path)
        if rl:
            return rl, t
    return None, 0.0


def rollout_rate_limits(path: str) -> tuple[dict | None, float]:
    """The last `rate_limits` object in a Codex rollout (read from its tail),
    and the time of its line (0 when it has none)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 400_000))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return None, 0.0
    for ln in reversed(lines):
        if '"rate_limits"' not in ln:
            continue
        try:
            j = json.loads(ln)
        except ValueError:
            continue
        rl = (j.get("payload") or {}).get("rate_limits") or j.get("rate_limits")
        if isinstance(rl, dict):
            return rl, rfc3339(j.get("timestamp"))
    return None, 0.0


AGY_REFRESH_S = 300.0  # `agy usage` costs a few seconds: at most every 5 minutes


def _refresh_agy() -> None:
    if os.environ.get("APIARY_NO_QUOTA_REFRESH"):
        return
    rec = load().get("agy") or {}
    if time.time() - float(rec.get("t") or 0) < AGY_REFRESH_S:
        return
    from . import adapters
    ad = adapters.ADAPTERS.get("agy")
    if ad is None or not ad.available():
        return
    try:
        record("agy", ad.usage_record())
    except OSError:
        pass  # e.g. inside a worker's sandbox, where the state root is read-only


def _refresh(harness: str) -> None:
    if harness == "agy":
        _refresh_agy()
        return
    if harness != "codex" or os.environ.get("APIARY_NO_QUOTA_REFRESH") or \
            time.time() - _refreshed.get(harness, 0) < CODEX_REFRESH_S:
        return
    _refreshed[harness] = time.time()
    rl, t = latest_codex_rate_limits()
    if rl:
        record("codex", from_codex(rl, t))


# ---------------------------------------------------------------- lookup
def _applies(w: dict, bare: str) -> bool:
    low = (bare or "").lower()
    if w.get("models"):
        return low in [x.lower() for x in w["models"]]
    if w.get("prefixes"):
        return low.startswith(tuple(w["prefixes"]))
    fam = [f for f in FAMILIES if f in str(w.get("name", "")).lower()]
    if fam:
        return any(f in low for f in fam)
    return True


def lookup(sw, model: str, now: float | None = None) -> Quota | None:
    """The quota of `model` ("harness:model") as last reported, or None
    (unknown: agy allows the model and warns about nothing)."""
    harness, _, bare = (model or "").partition(":")
    harness = harness.strip().lower()
    if not harness:
        return None
    _refresh(harness)
    return _binding(load().get(harness), bare, time.time() if now is None else now)


def _live_windows(rec: dict | None, bare: str, now: float) -> list[dict]:
    return [w for w in (rec or {}).get("windows") or []
            if _applies(w, bare) and (not w.get("resets_at") or w["resets_at"] > now)]


def _binding(rec: dict | None, bare: str, now: float) -> Quota | None:
    ws = _live_windows(rec, bare, now)
    if not ws:
        return None
    w = min(ws, key=lambda x: x["remaining"])
    return Quota(float(w["remaining"]), float(w.get("resets_at") or 0) or None, bool(rec.get("credits")))


# ---------------------------------------------------------------- the pause
def pause(model: str, rec: dict | None, error: str, now: float | None = None) -> dict:
    """The pause of a worker whose turn on `model` failed on quota: until every
    used-up window of the model in the turn's own record has reset, else until
    the time the error names, else a probe after PROBE_S. `windows` says the
    record showed the limit, so a newer record can show it lifted."""
    now = time.time() if now is None else now
    bare = model.partition(":")[2]
    resets = [w["resets_at"] for w in _live_windows(rec, bare, now) if w["remaining"] <= 0 and w.get("resets_at")]
    if resets:
        return {"model": model, "t": now, "until": max(resets), "windows": True}
    m = RESETS_IN_RE.search(error or "")
    if m:
        unit = {"d": 86400, "h": 3600, "m": 60, "s": 1}
        wait = sum(int(n) * unit[u.lower()] for n, u in re.findall(r"(\d+)\s*([dhms])", m[1], re.I))
        return {"model": model, "t": now, "until": now + wait}
    return {"model": model, "t": now, "until": now + PROBE_S, "probe": True}


def lifted(p: dict, now: float | None = None) -> bool:
    """Whether numbers reported after the pause began show quota left (a reset
    came early). Credits do not count: the turn failed whatever they claimed."""
    if not p.get("windows"):
        return False
    now = time.time() if now is None else now
    harness, _, bare = str(p.get("model") or "").partition(":")
    rec = load().get(harness) or {}
    if float(rec.get("t") or 0) <= float(p.get("t") or 0):
        return False
    q = _binding(rec, bare, now)
    if q is None or q.remaining <= 0:
        return False
    return not p.get("lines") or reserve_pause(str(p["model"]), p["lines"], now) is None


# ---------------------------------------------------------------- the reserve
def is_weekly(window: str) -> bool:
    """Whether a window lasts days (Claude `seven_day...`, agy `Weekly ...`,
    Codex `... (10080 min)`), not hours."""
    low = window.lower()
    m = re.search(r"\((\d+) min\)", low)
    return int(m[1]) >= 1440 if m else "seven_day" in low or "week" in low


def reserve_settings(data: dict, harness: str) -> tuple[float, float]:
    """(5-hour, weekly) percent kept from the workers on `harness`."""
    r = data.get("reserve") or {}
    five, week = RESERVE_AGY if harness == "agy" else RESERVE
    return float(r.get("percent", five)), float(r.get("weekly", week))


def reserve_harnesses(data: dict) -> list[str]:
    """The harnesses whose plan is kept from running dry: the coordinator's,
    unless `swarm reserve --harness` names them."""
    named = (data.get("reserve") or {}).get("harnesses")
    own = (data["members"].get("coordinator") or {}).get("harness")
    return named if named is not None else [own] if own else []


def reserve_lines(data: dict, harness: str) -> list[float] | None:
    """The fractions left at which workers on `harness` pause, None = never."""
    if harness not in reserve_harnesses(data):
        return None
    lines = [x / 100 for x in reserve_settings(data, harness)]
    return lines if any(lines) else None


def short_left(model: str, now: float | None = None) -> tuple[float, float, float] | None:
    """(when reported, fraction left, reset) of the tightest 5-hour window of `model`."""
    now = time.time() if now is None else now
    harness, _, bare = model.partition(":")
    rec = load().get(harness)
    ws = [w for w in _live_windows(rec, bare, now) if not is_weekly(w["name"])]
    if not ws:
        return None
    w = min(ws, key=lambda x: x["remaining"])
    return float(rec.get("t") or 0), float(w["remaining"]), float(w.get("resets_at") or 0)


def track_burn(samples: list[tuple[float, float, float]], left: tuple[float, float, float]) -> None:
    """Add a reading to `samples`, the last BURN_SPAN_S of one window. Turns report
    the figure of their request's start, so a late one can show more left: within
    a window what is left only falls."""
    t, x, reset = left
    if samples and abs(samples[-1][2] - reset) > 60:  # a new window
        samples.clear()
    if samples and t <= samples[-1][0]:
        return
    samples.append((t, min(x, samples[-1][1]) if samples else x, reset))
    while len(samples) > 2 and samples[1][0] <= t - BURN_SPAN_S:
        samples.pop(0)


def burn_margin(samples: list[tuple]) -> float:
    """What the plan burns in BURN_LEAD_S at the rate of `samples` ((t, left, ...),
    oldest first), at most BURN_MAX."""
    if len(samples) < 2 or samples[-1][0] - samples[0][0] < 60:
        return 0.0
    (t0, l0), (t1, l1) = samples[0][:2], samples[-1][:2]
    return min(max(0.0, (l0 - l1) / (t1 - t0) * BURN_LEAD_S), BURN_MAX)


def raised(lines: list[float] | None, margin: float) -> list[float] | None:
    """The reserve lines with the burn margin on the 5-hour one."""
    return [lines[0] + margin if lines[0] else 0.0, lines[1]] if lines else None


def reserve_pause(model: str, lines: list[float] | None, now: float | None = None) -> dict | None:
    """The pause of a worker on `model` once the numbers last recorded are at
    or under the reserve, else None."""
    if not lines:
        return None
    now = time.time() if now is None else now
    harness, _, bare = model.partition(":")
    rec = load().get(harness)
    if not rec or rec.get("credits"):
        return None
    hit = [w for w in _live_windows(rec, bare, now) if w.get("resets_at") and lines[is_weekly(w["name"])]
           and round(w["remaining"], 4) <= lines[is_weekly(w["name"])]]
    if not hit:
        return None
    last = max(hit, key=lambda w: w["resets_at"])
    return {"model": model, "t": now, "until": last["resets_at"], "windows": True, "lines": lines,
            "weekly": is_weekly(last["name"]), "left": last["remaining"]}


def other_plans(harness: str, now: float | None = None) -> dict[str, float]:
    """{harness: fraction left} of the other plans on record that can take work."""
    from . import adapters
    now = time.time() if now is None else now
    out = {}
    for h, rec in load().items():
        if h == harness or h not in adapters.ADAPTERS or not isinstance(rec, dict):
            continue
        # by plan: a window of some models only (agy's) counts for its best model
        ws = [w for w in rec.get("windows") or [] if not w.get("resets_at") or w["resets_at"] > now]
        plan = [float(w["remaining"]) for w in ws if not w.get("models")]
        some = [float(w["remaining"]) for w in ws if w.get("models")]
        left = min(plan + ([max(some)] if some else []), default=None)
        if left is not None and (left > 0.1 or rec.get("credits")):
            out[h] = left
    return out


def can_compact(model: str, floor: list[float] | None, now: float | None = None) -> bool:
    """Whether the plan can pay for a compaction on `model`, by the numbers last
    recorded: above its 5-hour reserve, and above half the weekly one (a compaction
    takes under a thousandth of a week, and a pause of days is when parts change plans)."""
    now = time.time() if now is None else now
    harness, _, bare = model.partition(":")
    q = _binding(load().get(harness), bare, now)
    if exhausted(q, now) and not can_use_credits(q):
        return False
    return reserve_pause(model, [floor[0], floor[1] / 2] if floor else None, now) is None


def out_until(model: str) -> float:
    """When a session on `model` can run again (0 = it can now, or unknown)."""
    q = lookup(None, model)
    if not exhausted(q) or can_use_credits(q):
        return 0.0
    return q.resets_at + RESET_GRACE_S


def _reset_valid(q: Quota, now: float) -> bool:
    return bool(q.resets_at) and q.resets_at > 0 and q.resets_at > now


def is_low(q: Quota | None, now: float | None = None) -> bool:
    """0 < remaining <= 20%, or used up with a reset still ahead."""
    if q is None or q.remaining is None:
        return False
    now = time.time() if now is None else now
    if q.remaining > 0:
        return q.remaining <= LOW_FRACTION
    return _reset_valid(q, now)


def exhausted(q: Quota | None, now: float | None = None) -> bool:
    """checkQuota's refusal condition (before AI credits)."""
    if q is None or q.remaining is None or q.remaining > 0:
        return False
    return _reset_valid(q, time.time() if now is None else now)


def format_remaining(q: Quota) -> str:
    return "%.0f%%" % ((q.remaining or 0.0) * 100)


def format_resets(q: Quota) -> str:
    """RFC 3339 in UTC, empty when unknown."""
    return format_time(q.resets_at or 0)


def format_time(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) if t > 0 else ""


def can_use_credits(q: Quota | None) -> bool:
    return bool(q and q.credits)


def low_warning(sw, model: str) -> str:
    """quotaWarning: agy's `[quota] model ... is low on quota`
    line, or "" (not low, unknown, or credits pay)."""
    from . import texts
    q = lookup(sw, model)
    if not is_low(q) or can_use_credits(q):
        return ""
    return texts.quota_low(model, format_remaining(q), format_resets(q))
