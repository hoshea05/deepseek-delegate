#!/usr/bin/env bash
# Remove deepseek-delegate. Add --purge to also delete config, logs and leftover worktrees.
set -euo pipefail
CLAUDE="$HOME/.claude"
DATA="$CLAUDE/deepseek-delegate"

for l in "$CLAUDE/skills/deepseek-delegate" "$CLAUDE/commands/ds.md"; do
  if [ -L "$l" ]; then rm "$l"; echo "removed $l"; fi
done

if [ "${1:-}" = "--purge" ]; then
  if [ -d "$DATA/worktrees" ]; then
    for wt in "$DATA"/worktrees/*/; do
      [ -d "$wt" ] || continue
      repo="$(git -C "$wt" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || true)"
      if [ -n "$repo" ]; then git -C "$(dirname "$repo")" worktree remove --force "$wt" 2>/dev/null || true; fi
    done
  fi
  rm -rf "$DATA"
  echo "removed $DATA"
else
  echo "kept $DATA (config, usage log, runs). Use --purge to delete it."
fi
echo "The Keychain entry 'deepseek-api-key' is untouched. Remove it with:"
echo "  security delete-generic-password -s deepseek-api-key"
