# apiary

A `/swarm` skill for coding agents: your Claude Code or Codex session becomes the coordinator, and workers on Claude Code, Codex or agy (mixed freely) work in parallel and talk through a shared message board.

## Install

```bash
./install.sh   # links skills/swarm into ~/.claude/skills and ~/.codex/skills
```

Requires `python3` and `git`. Optional: `node` for the web board, and `claude` / `codex` / `agy` as worker harnesses.

## Usage

- Claude Code: `/swarm <task>`
- Codex: `$swarm <task>`

The reply includes an `open_board:` link to the web board. For a terminal view, run `skills/swarm/scripts/board --tail`.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```
