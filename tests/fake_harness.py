#!/usr/bin/env python3
"""A scripted stand-in for `claude -p` / `codex exec` used by the tests.

argv: kind conv fork_src model [hook]; the prompt arrives on stdin.

Like a real worker, each turn reads the board itself (read_board --since <its
read cursor>), so it works with agy's pointer wakes. With a hook command
(the supervisor passes scripts/hook) it runs the swarm's hooks the way Claude
Code does: `step` after every command (a `continue: false` answer ends the
turn; an additionalContext line is shown to the "model", which reads the
board and acts on it), `stop` when the turn would end (a `block` answer is a
new message in the same turn).

Rules come from $APIARY_FAKE_RULES (JSON list); a rule whose `member` matches
$SWARM_MEMBER (or "*") and whose `when` substring is in the prompt, a hook
message or what it read fires (at most once per turn, except pure waits):
  {"member": "a", "when": "assignment", "post": "@coordinator [done] x"}
  {"member": "a", "when": "...", "wait": true}             # swarm_wait --since <head it read>
  {"member": "a", "when": "...", "wait": true, "then_post": "x"}  # a command after swarm_wait
  {"member": "q", "when": "...", "error": "usage limit"}    # fail the turn
  {"member": "q", "when": "...", "rate_limit": {...}}       # report quota (Claude rate_limit_info)
  {"member": "a", "when": "...", "add": ["helper", "brief text"]}
  {"member": "a", "when": "...", "sh": "git commit ..."}    # run a shell command in its cwd
  {"member": "a", "when": "...", "self_model": "fake:b"}    # switch its own model
  {"member": "a", "when": "...", "model": "b", ...}         # only on that (bare) model
Each turn is appended to $APIARY_FAKE_LOG as JSON for assertions (prompt =
what the harness was given, seen = the board texts it read, hooks = the hook
messages it got, ended = how the turn ended).
"""

import json
import os
import subprocess
import sys
import uuid

kind, conv, fork_src, model = sys.argv[1:5]
hook = sys.argv[5] if len(sys.argv) > 5 else ""
prompt = sys.stdin.read()
name = os.environ["SWARM_MEMBER"]
bin_ = os.environ["SWARM_BIN"]
session = conv if (kind == "resume" or (conv and conv != "-")) else str(uuid.uuid4())
if kind in ("start", "fork") and (not conv or conv == "-"):
    session = str(uuid.uuid4())
print(f"SESSION {session}", flush=True)


class EndTurn(Exception):
    pass


def call_hook(event, payload):
    if not hook:
        return {}
    p = subprocess.run(f"{hook} {event} --harness fake", shell=True, input=json.dumps(payload),
                       capture_output=True, text=True)
    out = p.stdout.strip()
    print(f"HOOK {event} -> {out}", flush=True)
    try:
        return json.loads(out) if out else {}
    except json.JSONDecodeError:
        return {}


state = {"head": 0, "hooks": [], "seen": [], "ended": "stop"}


def run(*args, stdin=None):
    p = subprocess.run([sys.executable, bin_, *args], input=stdin, capture_output=True, text=True)
    print(f"$ swarm {' '.join(args)} -> {p.returncode} {p.stdout.strip()} {p.stderr.strip()}", flush=True)
    res = call_hook("step", {"tool_name": "Bash", "tool_input": {"command": "swarm " + " ".join(args)},
                             "tool_response": p.stdout})
    if res.get("continue") is False:
        state["ended"] = "hook: " + str(res.get("stopReason"))
        raise EndTurn()
    ctx = (res.get("hookSpecificOutput") or {}).get("additionalContext")
    if ctx:
        state["hooks"].append(ctx)
        state["pending"] = state.get("pending", "") + "\n" + ctx
    return p.stdout


def read_cursor() -> int:
    with open(os.path.join(os.environ["SWARM_DIR"], "members.json")) as f:
        return int(json.load(f)["members"][name].get("last_read_seq") or 0)


def read_new() -> str:
    """read_board --since <cursor>: the texts of what it had not read."""
    out = run("read_board", "--since", str(read_cursor()), "--limit", "50")
    try:
        page = json.loads(out)
    except json.JSONDecodeError:
        return ""
    state["head"] = max(state["head"], int(page.get("head") or 0))
    texts = [m.get("text", "") for m in page.get("messages", [])]
    state["seen"] += texts
    return "\n".join(texts)


rules = json.load(open(os.environ["APIARY_FAKE_RULES"]))
fired = set()


def act(text, depth=0):
    for i, r in enumerate(rules):
        if r.get("member") not in (name, "*") or r.get("when", "") not in text:
            continue
        if r.get("model") and r["model"] != model:
            continue
        only_wait = set(r) <= {"member", "when", "wait", "model"}
        if i in fired and not only_wait:
            continue
        fired.add(i)
        if "rate_limit" in r:
            print("RATE_LIMIT " + json.dumps(r["rate_limit"]), flush=True)
        if "error" in r:
            print(f"ERROR {r['error']}", flush=True)
            state["ended"] = "error"
            raise SystemExit(1)
        if "sh" in r:
            subprocess.run(r["sh"], shell=True, cwd=os.getcwd(), capture_output=True)
        if "post" in r:
            run("post_message", "--text", "-", stdin=r["post"])
        if "add" in r:
            run("swarm", "add", "--name", r["add"][0], "--brief", "-", stdin=r["add"][1])
        if r.get("touch"):
            open(r["touch"], "w").write(name)
        if "self_model" in r:
            run("swarm", "model", "--model", r["self_model"])
        if r.get("wait"):
            out = run("swarm_wait", "--since", str(state["head"]))
            if "[board] new messages" in out and depth < 3:
                act(read_new(), depth + 1)  # a real agent reads the board and acts on it
            if r.get("then_post"):
                run("post_message", "--text", "-", stdin=r["then_post"])
        pending = state.pop("pending", "")
        if pending and depth < 3:
            act(pending + "\n" + read_new(), depth + 1)


try:
    act(prompt + "\n" + read_new())
    active = False
    for _ in range(5):
        res = call_hook("stop", {"stop_hook_active": active})
        if res.get("decision") != "block":
            break
        active = True
        state["hooks"].append(res.get("reason", ""))
        state["ended"] = "blocked"
        act(res.get("reason", "") + "\n" + read_new())
        state["ended"] = "stop"
except EndTurn:
    pass
finally:
    with open(os.environ["APIARY_FAKE_LOG"], "a") as f:
        f.write(json.dumps({"member": name, "kind": kind, "conv": session, "fork_src": fork_src,
                            "model": model, "prompt": prompt, "seen": "\n".join(state["seen"]),
                            "hooks": state["hooks"], "ended": state["ended"], "cwd": os.getcwd()}) + "\n")
print("RESULT ok", flush=True)
