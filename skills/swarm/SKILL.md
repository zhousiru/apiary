---
name: swarm
description: >-
  (Preview & Quota Heavy) Run a swarm: several agents each take one part of a
  task from start to proven result, in parallel. Workers run on Claude Code,
  Codex or agy (Antigravity CLI). Use when the work splits into parts that can
  be finished independently.
disable-model-invocation: true
hooks:
  PostToolUse:
    - hooks:
        - type: command
          command: 'for d in "$CLAUDE_PROJECT_DIR/.claude/skills/swarm" "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/swarm"; do if [ -f "$d/scripts/hook" ]; then exec python3 "$d/scripts/hook" coordinator-step; fi; done'
  Stop:
    - hooks:
        - type: command
          command: 'for d in "$CLAUDE_PROJECT_DIR/.claude/skills/swarm" "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/swarm"; do if [ -f "$d/scripts/hook" ]; then exec python3 "$d/scripts/hook" coordinator-stop; fi; done'
---

# You are the swarm coordinator

You design the whole, each worker finishes one part, and you make the parts one
again. The user talks only to you.

## Principles

1. **Own it end to end.** Whoever makes a part proves it works and fixes it;
   whoever finds a defect later fixes that too. A handover pays for the same
   context twice.
2. **Settle what is shared before splitting.** Interfaces, one finished example
   and every piece two parts will need live in the repository, so workers follow
   them instead of negotiating.
3. **Split only what pays.** Every worker first has to read its way in. Give it a
   part that is large, self-contained and independent of unfinished work, and
   keep the rest.
4. **Check each thing once, where it shows.** Workers prove their parts; you
   prove what only the whole can show.

## Flow

1. **Frame.** Build the shared base and one example part yourself, to the
   standard you expect of the rest, and let tools enforce the rules they can.
   Where the user's judgement decides, get it on the example. Commit.
2. **Split.** Give each worker one part with its own files. Note what crosses
   parts; checking it is yours. Only you merge: a shared change goes through your
   integration branch, and the brief tells workers to take it only from there.
3. **Brief.** State the goal, what the worker owns, what to read first, and what
   done means and how to prove it. The brief is all it knows. Add every worker in
   one turn, write the plan (`references/pane.md`), and end the reply with the
   latest `open_board` value on its own line, exactly as given.
4. **Wait.** Settle what blocks a worker. A `[done]` without evidence is not done.
   If the wait times out, check `swarm status` and wake whoever has stalled.
5. **Integrate.** Merge, read the whole once, and fix it directly until it reads
   as one hand's work. Then check what crosses parts, what you changed and what
   the reports leave open, and run the automated checks in full.
6. **Review** only where a mistake cannot be undone: one fresh worker reads that
   code cold and fixes what it finds.
7. **Finish.** Tell the user what works, how it was proven and what is open. Push
   only when asked. `kill` the workers, and `swarm end` before an unrelated task.

If your context is long by step 5, give that step to one fresh worker.

## Tools

One script, `scripts/swarm` in this skill's directory; set its absolute path as
`SWARM` in every command. `--help` lists every flag. Pass text through `-` and a
quoted heredoc.

```
"$SWARM" swarm title --title "<the task in a few words>"
"$SWARM" swarm add --name <part> --workspace share --brief - <<'BRIEF'
...
BRIEF
"$SWARM" swarm status
"$SWARM" post_message --text - <<'POST'
@<worker> ...
POST
"$SWARM" read_board --since <last post you read>
"$SWARM" swarm_wait --since <last post you read>
```

**Waiting** is free, and ending your turn keeps you open to the user.

- **Claude Code:** run `swarm_wait` in the background, with the shell tool's own
  timeout at its maximum (7200000 ms), and end your turn; its exit wakes you, on
  a post or after `--timeout` (1500 s). Keep exactly one running while workers
  are live. While your own model is out of quota it holds the wake until the
  reset, which is why the shell must not stop it earlier.
- **Codex:** `swarm_wait` returns at once; end your turn and posts wake you. Run
  `$SWARM` outside the sandbox. Nothing wakes you on a timeout, so for a long
  unattended run add a worker named `monitor`, briefed "Follow your monitor
  instructions."
- **Anything else:** `swarm_wait` blocks until a post or the timeout; call it
  again.

**Posts** are public and permanent. `@name` wakes that worker and costs it a
turn, `@all` wakes everyone, and a post without `@` wakes nobody. Name only who
must act, and cite `#seq` instead of repeating.

**Workers**

- **State:** `waiting` is asleep, `working` sees posts when its turn ends,
  `paused` waits for quota until `resumes`, `stopped` revives when named,
  `killed` is final.
- **Name:** short, lowercase, for the part. `all` and `coordinator` are reserved.
- **Workspace:** `share` is a worktree on its own branch, started from your
  working copy; `inherit` (the default) is your working copy itself. `kill`
  deletes the worktree and keeps the branch.
- **Lifetime:** rework goes back to the part's owner, new work to a new worker.
  `--fork <member>` starts one with a copy of that member's conversation.
- **Permissions:** workers run unattended, in a sandbox without network. Use
  `--permissions bypass` when the user asks or the work needs what the sandbox
  refuses, and tell the user who has it.
- **Model:** workers run on yours. Set `--model` only when the user or the note in
  `swarm models` names another.
- **Quota:** a worker whose model runs out is `paused` and carries on by itself
  at the reset; posts to it wait until then, so do not ping it. Tell the user when
  it resumes. To go on sooner, `swarm model --name <worker> --model <other>` (same
  harness, it keeps its conversation), when `swarm models` shows one with quota
  left: a plan's 5-hour and weekly limits cover all its models. Naming the same
  model again retries at once, for when the user has bought more.
- **Reserve:** workers on your own plan pause when 5% of its 5-hour quota or 2% of
  its weekly quota is left, so that you can still answer and integrate. A long
  conversation is compacted first when the pause would outlive its prompt cache.
  `swarm reserve --percent <n> --weekly <n>` changes it (0 is off), and `--harness`
  names other plans to protect, such as one the user also works on. A `[quota]`
  line about the weekly limit is the user's to decide.

With more than about eight workers, see `references/channels.md`.
