"""Moving a worker to another model (`swarm model`).

The other model has no prompt cache of the conversation, so a long one is
compacted first, on the old model, while its cache still serves it. Within a
harness the conversation goes along. Another harness cannot resume it: the part
starts afresh there, on its brief, the summary of that compaction and the path of
the old transcript. Codex keeps its summaries encrypted, so its parts go with the
transcript alone.

A row's `switch` {model, effort, notice} is a switch asked for. `swarm model`
applies it at once when nothing has to run first; else the supervisor does: the
turn ends after its step (the step hook), the conversation is compacted, once
(`tried`), and the member is revived.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from . import adapters, models, quota
from .store import now

# A conversation is compacted before it goes cold from this size on. It pays for
# itself from about 90k; the margin is for the details a summary loses.
COMPACT_MIN_TOKENS = int(os.environ.get("APIARY_COMPACT_MIN", "200000"))


def leaves(m: dict, model: str) -> bool:
    """Whether `model` is on another harness than the member."""
    return models.split(model)[0] != models.harness_of(m)


def compacts(m: dict, floor: list[float] | None) -> bool:
    """Whether to compact the member's conversation before its switch. floor: the
    reserve of the plan it is on."""
    model, old = m["switch"]["model"], m.get("model") or ""
    ad = adapters.ADAPTERS.get(models.harness_of(m))
    if ad is None or not ad.compacted_mark or model == old or m["switch"].get("tried") or \
            not m.get("started") or not m.get("conversation_id") or m.get("compacted"):
        return False
    pause = m.get("quota_pause") or {}
    if pause and not pause.get("lines") and float(pause.get("until") or 0) > now():
        return False  # it ran out
    if not quota.can_compact(old, floor, now()):
        return False
    if leaves(m, model):
        return ad.readable_summary
    return now() - float(m.get("turn_ended") or 0) < ad.cache_s and \
        ad.context_tokens(Path(m.get("turn_log") or ""), m["conversation_id"]) >= COMPACT_MIN_TOKENS


def apply(sw, n: str, m: dict) -> None:
    """Put the member on its new model; the supervisor revives it."""
    s = m.pop("switch")
    if leaves(m, s["model"]):
        _hand_over(sw, n, m, models.split(s["model"])[0])
    m["desired_model"] = m["applied_model"] = m["model"] = s["model"]
    if s.get("effort"):
        m["effort"] = s["effort"]
    m.update({"notice": s["notice"], "revive": True, "failures": 0, "last_error": ""})
    m.pop("quota_pause", None)
    m.pop("quota_stop", None)


def _hand_over(sw, n: str, m: dict, harness: str) -> None:
    conv = m.get("conversation_id") or ""
    if m.get("started") and conv:
        old = adapters.ADAPTERS.get(models.harness_of(m))
        stem = f"{n}.{int(m.get('turns') or 0)}"
        path, summary = old.transcript(conv) if old else "", old.summary(conv) if old else ""
        # in the swarm's directory: a worker's sandbox may not read another harness's files
        copy, note = sw.logs / f"{stem}.transcript.jsonl", sw.logs / f"{stem}.summary.md"
        if path:
            shutil.copyfile(path, copy)
        if summary:
            note.write_text(summary)
        m["handoff"] = {"from": m.get("model") or "", "transcript": str(copy) if path else "",
                        "summary": str(note) if summary else ""}
    m.update({"harness": harness, "conversation_id": adapters.ADAPTERS[harness].new_conversation_id(),
              "started": False, "fork_src": "", "compacted": False})
