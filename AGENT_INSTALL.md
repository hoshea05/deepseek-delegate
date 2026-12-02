# Install steps for Claude Code

1. Check for macOS, `git`, and Python 3.9+. Stop and report if one is missing.
2. Read `install.sh`. Tell the user what it changes and wait for their OK.
3. Run `~/.deepseek-delegate/install.sh`. If it refuses to overwrite a file, stop and report. Do not force it.
4. If the key is MISSING, ask the user to run this in their own terminal. Never ask for, read, print or store the key:
   `security add-generic-password -a "$USER" -s deepseek-api-key -w`
5. Ask which private or work folders to block. Add them to `blocked_paths` in `~/.claude/deepseek-delegate/config.json`.
6. Run `python3 ~/.claude/skills/deepseek-delegate/ds.py status` and report the result. Ask the user to restart Claude Code.

Do not edit shell files or Claude settings. Do not make a paid API call without asking.
