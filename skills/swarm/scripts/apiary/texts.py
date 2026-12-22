"""agy's texts for what the swarm tells a member (as of agy
1.6.0). The supervisor sends these; the tools
store the per-member ones (first message, model-switch notice) on the row."""

from __future__ import annotations

# ---- the first message a worker gets
RECORDED = "recorded on the board as #{seq} for @{name}"
FIRST_MESSAGE = "You have just started. Your assignment ({recorded}):\n\n{assignment}"
COPY_FIRST_MESSAGE = (
    "You have just started. You are @{name} (copy {i} of {n} in the @{base} group; when sharding a "
    "directory, list, or stream of @{base} posts without per-worker assignments, take items where "
    "0-based index mod {n} == {i0} unless directed otherwise). Your assignment ({recorded}):\n\n{assignment}")
FORK_STEP = (
    "You are @{name}. Everything before this turn is @{src}'s memory, copied when you were started, and "
    "@{src} is still working with its own copy — so the plans in it are not assignments to you, and "
    "anything it was part-way through it is still doing. Follow your assignment in this turn, "
    "coordinate on the board, and do not repeat @{src}'s work.")
# agy 1.6.0 forkNotice: a fork of a member that has been killed
FORK_STEP_KILLED = (
    "You are @{name}. Everything before this turn is @{src}'s memory, copied when you were started. "
    "@{src} has been killed and is no longer running, so plans in that history are not automatic "
    "assignments to you, and anything @{src} was part-way through stopped when it was killed. Follow "
    "your assignment in this turn and coordinate on the board.")

# ---- model switches
MODEL_SWITCH_NOTICE = ("{who} switched you to the model {model}. If your assignment is unfinished, carry "
                       "on with it where you left off; otherwise call swarm_wait.")
SELF_SWITCH_COORDINATOR = ("You switched to the model {model}. Continue coordinating the swarm from where "
                           "you left off.")
SELF_SWITCH_WORKER = ("You switched to the model {model}. If your assignment is unfinished, carry on with "
                      "it where you left off; otherwise call swarm_wait.")

# ---- waking
RING = "[swarm] new board message #{seq}"
HEAD_LATEST = ("[board] the latest message is #{head} (you have read up to #{read}). Read anything you "
               "have missed, and wait for messages when you have nothing left to do.")
HEAD_NOTHING = "[board] nothing has been posted yet. Wait for messages rather than looping."
QUOTA_LOW = ("[quota] model {model} is low on quota ({remaining} remaining, resets at {resets}) — check "
             "swarm{{action:\"models\"}} or switch models with swarm{{action:\"model\"}}.")
QUOTA_LOW_NO_RESET = ("[quota] model {model} is low on quota ({remaining} remaining) — check "
                      "swarm{{action:\"models\"}} or switch models with swarm{{action:\"model\"}}.")

# apiary: a pause that ran out resumes the member (wake.quota_hold)
QUOTA_RESUMED = ("[quota] The pause is over: {model} has quota again. Go on with your part where you left off; if it is "
                 "finished, call swarm_wait.")
# apiary: its conversation was compacted before a pause (supervisor.compacts) or a model switch (switch.compacts)
COMPACTED = ("[swarm] Your conversation was compacted. Read your brief again{brief} and check what "
             "your working copy holds before you go on.")
# apiary: the first message of a part taken to another harness (switch.py): this, its brief, the summary
HANDOFF = ("[swarm] You take this part over from a worker on {old}. Its work is in your workspace, commits and "
           "uncommitted changes.{transcript}")
HANDOFF_TRANSCRIPT = " Its transcript, to look things up in: {path}"
HANDOFF_SUMMARY = "[swarm] Its own summary, from its last compaction:"
QUOTA_PAUSED = "[quota] paused for quota: {members}. They resume by themselves then."
# a pause past a 5-hour window (supervisor.tell_long): days, so the user decides
QUOTA_LONG = ("[quota] The {harness} plan is out until {resets}{left}: its workers are paused until then. Ask the "
              "user whether to wait{rest} or to hand their parts to another plan: swarm model --name <worker> "
              "--model <model> starts it afresh there on the same brief and workspace. {others}")

# ---- stop hook and wait check hook
PARK_GUARD_WORKING = "[board] new messages call on you; read_board before ending your turn"
PARK_GUARD_PARKED = "[board] new messages arrived; read_board before waiting again"
SILENT_WAIT_REMINDER = (
    "[swarm] swarm_wait ends the turn without sending a visible reply to the user. Answer the user "
    "directly and end your turn without calling swarm_wait — ending your turn already parks you on the "
    "board.")


def first_message(name: str, seq: int, assignment: str, *, copy: tuple[int, int, str] | None = None,
                  fork_src: str = "", fork_src_killed: bool = False) -> str:
    """workerBriefing (+ forkNotice before it for a fork). copy = (i, n, base)."""
    rec = RECORDED.format(seq=seq, name=name)
    if copy:
        i, n, base = copy
        text = COPY_FIRST_MESSAGE.format(name=name, i=i, n=n, base=base, i0=i - 1, recorded=rec,
                                         assignment=assignment)
    else:
        text = FIRST_MESSAGE.format(recorded=rec, assignment=assignment)
    if fork_src:
        notice = FORK_STEP_KILLED if fork_src_killed else FORK_STEP
        text = notice.format(name=name, src=fork_src) + "\n\n" + text
    return text


def model_switch_notice(actor: str, model: str) -> str:
    who = "The coordinator" if actor == "coordinator" else f"@{actor}"
    return MODEL_SWITCH_NOTICE.format(who=who, model=model)


def self_model_switch_notice(coordinator: bool, model: str) -> str:
    return (SELF_SWITCH_COORDINATOR if coordinator else SELF_SWITCH_WORKER).format(model=model)


def ring(seq: int) -> str:
    return RING.format(seq=seq)


def head_line(head: int, read: int) -> str:
    return HEAD_NOTHING if head == 0 else HEAD_LATEST.format(head=head, read=read)


def quota_low(model: str, remaining: str, resets: str) -> str:
    """quotaWarningText."""
    if resets:
        return QUOTA_LOW.format(model=model, remaining=remaining, resets=resets)
    return QUOTA_LOW_NO_RESET.format(model=model, remaining=remaining)


def quota_resumed(model: str) -> str:
    return QUOTA_RESUMED.format(model=model)


def handoff(old: str, transcript: str, summary: str, brief: str) -> str:
    head = HANDOFF.format(old=old, transcript=HANDOFF_TRANSCRIPT.format(path=transcript) if transcript else "")
    return "\n\n".join([head, brief] + ([HANDOFF_SUMMARY + "\n" + summary] if summary else []))


def compacted(brief_seq: int) -> str:
    return COMPACTED.format(brief=f" (#{brief_seq})" if brief_seq else "")


def quota_long(harness: str, resets: str, left: float | None, others: dict[str, float]) -> str:
    """left: the reserve's share of the plan, which the workers may still use."""
    return QUOTA_LONG.format(
        harness=harness, resets=resets, left=f" but for its {left:.0%} reserve" if left is not None else "",
        rest=", to let them use the reserve (swarm reserve --weekly 0)" if left is not None else "",
        others=("Quota left: " + ", ".join(f"{h} {x:.0%}" for h, x in others.items()) + "."
                if others else "No other plan has quota on record; swarm models lists them."))


def quota_paused(members: dict[str, str]) -> str:
    """members: name -> when its pause ends."""
    return QUOTA_PAUSED.format(members=", ".join(f"{n} until {t}" for n, t in members.items()))


# ---- the worker prompt's channels paragraph
WORKER_CHANNELS = """
Channels:

The board is split into channels, one per work area. You are in {chans} and
#main; you see their posts, and any post that names you. Post your area's work
in #{home} (post_message's default); use #main (post_message{{channel:"main"}})
only for what the whole swarm needs: results, decisions, asks of other areas.
@name reaches anyone, whatever channel it is posted in. read_board{{channel}}
reads another channel when you need it.
"""


def worker_channels_paragraph(channels) -> str:
    """"" for a member in every channel or only in main; else agy's paragraph
    naming its channels (the first is its home)."""
    chans = channels if isinstance(channels, list) else []
    if "*" in chans:
        return ""
    seen: list[str] = []
    for c in chans:
        if c and c != "main" and c not in seen:
            seen.append(c)
    if not seen:
        return ""
    return WORKER_CHANNELS.format(chans="#" + ", #".join(seen), home=seen[0])


# ---- apiary only
# The reason a harness hook gives when it ends a worker's turn (agy's wait
# check hook terminates the execution; nothing is shown to the model).
WAIT_ENDED = "swarm_wait ended the turn"
COMPACT_ONLY = "this run only compacts the conversation"
RESERVE_ENDED = "paused until the quota resets; you are told when to go on"
SWITCH_ENDED = "you go on, on another model, in a moment"
# A Claude Code coordinator is woken only by its background swarm_wait (agy
# rings the conversation itself): said once per head when it ends a turn with
# workers live and no wait running.
NO_WAIT_RUNNING = ("[swarm] no swarm_wait is running, so no post can wake you: start one in the background "
                   "(swarm_wait --since <the highest seq you have read>, run_in_background) before you end your "
                   "turn.")
