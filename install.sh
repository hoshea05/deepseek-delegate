#!/usr/bin/env bash
# Install deepseek-delegate for Claude Code (user scope). Safe to re-run.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
CLAUDE="$HOME/.claude"
DATA="$CLAUDE/deepseek-delegate"
SKILL_LINK="$CLAUDE/skills/deepseek-delegate"
CMD_LINK="$CLAUDE/commands/ds.md"

command -v python3 >/dev/null || { echo "python3 not found"; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "Python 3.9+ required"; exit 1; }
command -v git >/dev/null || { echo "git not found"; exit 1; }

link() {  # link <target> <linkpath>
  if [ -e "$2" ] && [ ! -L "$2" ]; then
    echo "Refusing to overwrite existing non-symlink: $2"; exit 1
  fi
  ln -sfn "$1" "$2"
  echo "linked $2 -> $1"
}

mkdir -p "$CLAUDE/skills" "$CLAUDE/commands" "$DATA"
link "$SRC/skill" "$SKILL_LINK"
link "$SRC/commands/ds.md" "$CMD_LINK"
chmod +x "$SRC/skill/ds.py"

if [ ! -f "$DATA/config.json" ]; then
  cp "$SRC/config.example.json" "$DATA/config.json"
  echo "created $DATA/config.json"
else
  echo "kept existing $DATA/config.json"
fi
chmod 700 "$DATA"

echo
python3 "$SRC/skill/ds.py" status || true
echo
cat <<'MSG'
If the API key is MISSING, run this in your own terminal (never paste a key into a chat):
  security add-generic-password -a "$USER" -s deepseek-api-key -w
MSG
echo "Done. Restart Claude Code, then try:  /ds analyze summarize this repository"
