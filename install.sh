#!/usr/bin/env bash
# Link the swarm skill into Claude Code and Codex. Re-run after moving the repo.
set -euo pipefail
src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/skills/swarm"
for dir in "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills" "${CODEX_HOME:-$HOME/.codex}/skills"; do
  mkdir -p "$dir"
  dest="$dir/swarm"
  if [ -L "$dest" ]; then
    ln -sfn "$src" "$dest"
  elif [ -e "$dest" ]; then
    echo "skip $dest: exists and is not a symlink (move it away first)" >&2
    continue
  else
    ln -s "$src" "$dest"
  fi
  echo "linked $dest -> $src"
done
python3 "$src/scripts/swarm" swarm doctor
