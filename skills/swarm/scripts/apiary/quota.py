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
"""

from __future__ import annotations

import contextlib
import fcntl
import glob
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

LOW_FRACTION = 0.2  # isLowQuota: 0.2f
FAMILIES = ("opus", "sonnet", "haiku", "fable")


@dataclass
class Quota:
    remaining: float | None      # remaining_fraction, 0..1
    resets_at: float | None      # unix seconds
    credits: bool = False        # agy's AI credits: overage / Codex credits can pay


# ---------------------------------------------------------------- signals
def from_claude(info: dict) -> dict | None:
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
    return {"t": time.time(), "windows": windows, "credits": credits,
            "rejected": info.get("status") == "rejected"}


def from_codex(rl: dict) -> dict | None:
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
    return {"t": time.time(), "windows": windows, "credits": credits}


def _rfc3339(s: str) -> float:
    if not s:
        return 0.0
    try:
        import calendar
        return float(calendar.timegm(time.strptime(s.rstrip("Z").split(".")[0], "%Y-%m-%dT%H:%M:%S")))
    except ValueError:
        return 0.0


def _words(text: str) -> set[str]:
    """Lowercase words, numbers dropped ("Gemini 4 Neon" -> {gemini, neon})."""
    import re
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
    import re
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
                 "resets_at": _rfc3339(str(b.get("reset_time") or ""))}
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


_refreshed: set[str] = set()


def latest_codex_rate_limits() -> dict | None:
    """The newest `rate_limits` in the newest Codex rollout on this machine."""
    base = os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")
    days = sorted(glob.glob(os.path.join(base, "sessions", "*", "*", "*")))[-2:]
    files = [f for d in days for f in glob.glob(os.path.join(d, "rollout-*.jsonl"))]
    for path in sorted(files, key=lambda f: os.path.getmtime(f), reverse=True)[:3]:
        rl = rollout_rate_limits(path)
        if rl:
            return rl
    return None


def rollout_rate_limits(path: str) -> dict | None:
    """The last `rate_limits` object in a Codex rollout (read from its tail)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 400_000))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return None
    for ln in reversed(lines):
        if '"rate_limits"' not in ln:
            continue
        try:
            j = json.loads(ln)
        except ValueError:
            continue
        rl = (j.get("payload") or {}).get("rate_limits") or j.get("rate_limits")
        if isinstance(rl, dict):
            return rl
    return None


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
    if harness in _refreshed:
        return
    _refreshed.add(harness)
    if harness == "codex" and not os.environ.get("APIARY_NO_QUOTA_REFRESH"):
        rl = latest_codex_rate_limits()
        if rl:
            rec = from_codex(rl)
            # the rollout's own time is unknown; it is at least as new as a worker's last turn
            record("codex", rec)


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
    rec = load().get(harness)
    if not rec:
        return None
    now = time.time() if now is None else now
    ws = [w for w in rec.get("windows") or []
          if _applies(w, bare) and (not w.get("resets_at") or w["resets_at"] > now)]
    if not ws:
        return None
    w = min(ws, key=lambda x: x["remaining"])
    return Quota(float(w["remaining"]), float(w.get("resets_at") or 0) or None, bool(rec.get("credits")))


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
    if not q.resets_at or q.resets_at <= 0:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(q.resets_at))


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
