"""Worker models, as agy's: resolution, validation, the default
(the caller's own current model) and the `models` action.

apiary names a model "<harness>:<model>" ("claude:opus", "codex:gpt-6-luna",
"agy:gemini-4-neon-high");
a bare harness ("claude") means that harness's configured default. A member's
row keeps the name in `model` (agy: applied || desired), `desired_model`
(what the next turn runs on) and `applied_model` (what it last ran on).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from . import adapters, quota
from .errors import ToolError, goq

SUGGESTIONS_NOTE = ("Suggestions only. Any served model is accepted by add; use exactly the model the user "
                    "asks for. Pass all:true to list every model.")
CREDITS_NOTE = ("AI credits are on, so a model whose quota is used up may keep running on credits while the "
                "balance lasts. Credits do not always pay (agy can still stop with \"Individual quota "
                "reached\"): when a worker's status shows a quota error, switch its model or wait for the reset.")
PAIR_NOTE = ("this conversation runs on two user-chosen models, so instead of keeping every worker on one "
             "model, choose each worker's `model` between execution model `{exe}` (default when omitted on "
             "`add`; use for well-scoped work, exploration, and support roles) and planning model `{plan}` "
             "(use for verifiers, architecture, and ambiguous work), and no other unless the user asks or "
             "quota runs out")
OWN_MODEL_NOTE = ("with no model, a worker runs on your own model, which is what to use unless the user asks "
                  "for another")


# ---------------------------------------------------------------- names
def join(harness: str, bare: str) -> str:
    return f"{harness}:{bare}" if bare else harness


def split(model: str, default_harness: str = "") -> tuple[str, str]:
    """"claude:opus" -> (claude, opus); "claude" -> (claude, "")."""
    model = (model or "").strip()
    if not model:
        return default_harness, ""
    if ":" in model:
        h, b = model.split(":", 1)
        return h.strip().lower(), b.strip()
    if model.lower() in adapters.ADAPTERS:
        return model.lower(), ""
    return default_harness, model


def run_model(m: dict) -> tuple[str, str]:
    """(harness, bare model) a member's next turn runs on."""
    name = m.get("desired_model") or m.get("model") or ""
    return split(name, m.get("harness") or "")


def harness_of(m: dict) -> str:
    return m.get("harness") or split(m.get("model") or "")[0]


# ---------------------------------------------------------------- catalog
def catalog(include_all: bool) -> list[dict]:
    """[{name, display_name, notes}] over the installed harnesses."""
    out = []
    for h, ad in adapters.ADAPTERS.items():
        if not ad.available():
            continue
        for x in ad.models(include_all):
            out.append({"name": x["model"], "display_name": x.get("display_name") or "",
                        "notes": x.get("notes") or ""})
    return out


def suggested() -> list[dict]:
    return catalog(False)


def valid_models_hint() -> str:
    """validModelsHint."""
    sug = [x["name"] for x in suggested()]
    if sug:
        return ("name one of the suggested models " + ", ".join(sug)
                + ', or any model listed by swarm{action:"models", all:true}')
    every = [x["name"] for x in catalog(True)]
    if every:
        return "name one of " + ", ".join(every)
    return "no model in the user's model dropdown can run a worker"


# ---------------------------------------------------------------- pair (opusplan)
def _claude_settings_model(cwd: str) -> str:
    if os.environ.get("ANTHROPIC_MODEL"):
        return os.environ["ANTHROPIC_MODEL"]
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    for p in (Path(cwd) / ".claude" / "settings.local.json", Path(cwd) / ".claude" / "settings.json",
              Path(base) / "settings.json"):
        try:
            v = json.loads(p.read_text()).get("model")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(v, str) and v:
            return v
    return ""


def configured_pair(data: dict | None) -> tuple[str, str] | None:
    """agy's execution/planning model pair: Claude Code's `opusplan` runs
    sonnet to execute and opus to plan. Only for a Claude coordinator."""
    c = ((data or {}).get("members") or {}).get("coordinator") or {}
    caller = adapters.detect_caller()
    harness = caller["harness"] if caller["harness"] != "other" else c.get("harness")
    if harness != "claude":
        return None
    cwd = (data or {}).get("cwd") or os.getcwd()
    if _claude_settings_model(cwd).lower() == "opusplan":
        return "claude:sonnet", "claude:opus"
    return None


def model_choice_note(data: dict | None) -> str:
    pair = configured_pair(data)
    return PAIR_NOTE.format(exe=pair[0], plan=pair[1]) if pair else OWN_MODEL_NOTE


# ---------------------------------------------------------------- resolution
def own_model(data: dict, actor: str) -> str:
    """The caller's own current model (agy reads it live at each call)."""
    if actor != "coordinator":
        m = data["members"].get(actor) or {}
        h, b = run_model(m)
        return join(h or "claude", b)
    pair = configured_pair(data)
    if pair:
        return pair[0]
    caller = adapters.detect_caller()
    if caller["harness"] in adapters.ADAPTERS:
        detected = adapters.detect_model(caller["harness"], caller["session_id"])
        if detected:
            return join(caller["harness"], detected)
    d = data.get("defaults") or {}
    return join(d.get("harness") or os.environ.get("APIARY_DEFAULT_HARNESS", "claude"), d.get("model") or "")


def _known(harness: str, bare: str) -> tuple[bool, str]:
    """Whether bare is a model of harness; returns the canonical bare name
    (a display name maps to its slug)."""
    if harness == "claude":
        low = bare.lower()
        base = low[:-4] if low.endswith("[1m]") else low
        if base in adapters.CLAUDE_ALIASES or base.startswith("claude-"):
            return True, bare
        return False, bare
    ad = adapters.ADAPTERS[harness]
    listed = ad.models(True)
    if not listed:
        return True, bare  # cannot list: let the harness decide
    names = {x["model"].split(":", 1)[1]: x for x in listed}
    if bare in names:
        return True, bare
    hits = sorted(n for n, x in names.items() if (x.get("display_name") or "").lower() == bare.lower()
                  or n.lower() == bare.lower())
    if len(hits) > 1:
        raise ToolError(f"display name {goq(bare)} matches several models ({', '.join(join(harness, h) for h in hits)}); "
                        "name one by its model name")
    if hits:
        return True, hits[0]
    return False, bare


def _guess_harness(bare: str, default_harness: str) -> str:
    low = bare.lower()
    base = low[:-4] if low.endswith("[1m]") else low
    if base in adapters.CLAUDE_ALIASES or base.startswith("claude"):
        return "claude"
    if low.startswith(("gpt", "codex", "o1", "o3", "o4")):
        return "codex"
    if low.startswith("gemini") and "agy" in adapters.ADAPTERS:
        return "agy"
    # a display name of an installed harness's model?
    for h, ad in adapters.ADAPTERS.items():
        if h == "claude" or not ad.available():
            continue
        for x in ad.models(True):
            slug = x["model"].split(":", 1)[1]
            if low in (slug.lower(), (x.get("display_name") or "").lower()):
                return h
    return default_harness


def resolve(spec: str, data: dict, actor: str) -> str:
    """resolveModelOrDefault: "" -> the caller's own model; otherwise an exact
    model name, a harness, or a display name (case-insensitive)."""
    spec = (spec or "").strip()
    if not spec:
        own = own_model(data, actor)
        h, _ = split(own)
        if h not in adapters.ADAPTERS or not adapters.ADAPTERS[h].available():
            raise ToolError(f"your own model ({own}) cannot be given to a worker; {valid_models_hint()}")
        return own
    caller_m = data["members"].get(actor) or {}
    default_h = harness_of(caller_m) if harness_of(caller_m) in adapters.ADAPTERS else \
        ((data.get("defaults") or {}).get("harness") or "claude")
    if ":" in spec:
        h, bare = split(spec)
    elif spec.lower() in adapters.ADAPTERS:
        h, bare = spec.lower(), ""
    else:
        h, bare = _guess_harness(spec, default_h), spec
    if h not in adapters.ADAPTERS:
        raise ToolError(f"unknown model {goq(spec)}: {valid_models_hint()}")
    if not adapters.ADAPTERS[h].available():
        raise ToolError(f"model {goq(spec)} is not in the user's model dropdown: {valid_models_hint()}")
    if bare:
        ok, bare = _known(h, bare)
        if not ok:
            raise ToolError(f"unknown model {goq(spec)}: {valid_models_hint()}")
    return join(h, bare)


def check_quota(sw, model: str) -> None:
    """checkQuota: refuse a model out of quota until a future
    reset, unless credits can pay."""
    q = quota.lookup(sw, model)
    if quota.exhausted(q) and not quota.can_use_credits(q):
        raise ToolError(f"model {model} is out of quota until {quota.format_resets(q)}; pick another from "
                        'swarm{action:"models"}')


def is_suggested(model: str) -> bool:
    return model in {x["name"] for x in suggested()}


# ---------------------------------------------------------------- `models`
def models_result(sw, data: dict | None, include_all: bool) -> dict:
    """The `models` action."""
    sug = [] if include_all else suggested()
    credits = False
    if sug:
        rows = []
        for x in sug:
            row = {"name": x["name"]}
            if x["display_name"]:
                row["display_name"] = x["display_name"]
            q = quota.lookup(sw, x["name"])
            if q is not None and q.remaining is not None:
                row["quota_remaining"] = quota.format_remaining(q)
                if quota.format_resets(q):
                    row["quota_resets"] = quota.format_resets(q)
            credits = credits or quota.can_use_credits(q)
            if x["notes"]:
                row["notes"] = x["notes"]
            rows.append(row)
        out: dict = {"suggested": rows, "note": SUGGESTIONS_NOTE}
        pair = configured_pair(data)
        if pair:
            out["note"] += " " + PAIR_NOTE.format(exe=pair[0], plan=pair[1]) + "."
    else:
        every = catalog(True)
        out = {"models": [x["name"] for x in every]}
        names = {x["name"]: x["display_name"] for x in every if x["display_name"]}
        if names:
            out["display_names"] = names
        quotas = {}
        for x in every:
            q = quota.lookup(sw, x["name"])
            if q is not None and q.remaining is not None:
                e = {"quota_remaining": quota.format_remaining(q)}
                if quota.format_resets(q):
                    e["quota_resets"] = quota.format_resets(q)
                quotas[x["name"]] = e
            credits = credits or quota.can_use_credits(q)
        if quotas:
            out["quotas"] = quotas
    if credits:
        out["quota_note"] = CREDITS_NOTE
    return out
