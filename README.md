# DeepSeek Delegate

Claude Code leads, DeepSeek works. Claude splits the task, writes a spec, reviews the result, and accepts or rejects it. DeepSeek reads and writes code inside a throwaway git worktree and returns a short summary plus a diff. Nothing reaches your working tree until Claude accepts, and nothing is ever committed.

## Install

Both ways give you the same setup.

**Recommended: let Claude Code do it.** Paste this into Claude Code:

```text
Install https://github.com/hoshea05/deepseek-delegate for me.
Clone it to ~/.deepseek-delegate (if it already exists, stop and tell me).
Read install.sh and AGENT_INSTALL.md, tell me in a few lines what
will change on my machine, wait for my OK, then follow AGENT_INSTALL.md.
Never ask me to paste my API key in chat.
```

**Or use the command line:**

```zsh
git clone https://github.com/hoshea05/deepseek-delegate.git ~/.deepseek-delegate && \
~/.deepseek-delegate/install.sh
```

**Then add your API key** in your own terminal. It asks for the key without showing it:

```zsh
security add-generic-password -a "$USER" -s deepseek-api-key -w
```

`ds.py` uses `DEEPSEEK_API_KEY` if it is set, otherwise this Keychain entry. Restart Claude Code and try `/ds analyze summarize this repository`.

### Requirements

- macOS (Linux works if you use an environment variable for the key)
- Python 3.9 or later, git 2.20 or later
- Claude Code
- A DeepSeek API key with a positive balance ([platform.deepseek.com](https://platform.deepseek.com))

### What gets installed

This creates two symlinks and one data directory, and nothing else (it does not touch shell files or Claude settings):

| Path | What it is |
|---|---|
| `~/.claude/skills/deepseek-delegate` | Symlink to `skill/` (`SKILL.md` and `ds.py`) |
| `~/.claude/commands/ds.md` | Symlink to the `/ds` command |
| `~/.claude/deepseek-delegate/` | `config.json`, `preferences.md` (after setup), `usage.jsonl`, `runs/`, `worktrees/` |

To update: `git -C ~/.deepseek-delegate pull`. Keep the folder where it is; the links point to it.

## Features

- One Python file, standard library only. No MCP server, no pip install.
- Two modes: `run` (write, isolated worktree) and `analyze` (read-only).
- Review loop: accept, retry with feedback (configurable limit), or discard.
- Local token and cost log, with peak and off-peak pricing.
- Directory blocklist, on/off switch, `/ds` slash command.

## How it works

```
You ──/ds──> Claude: sizes task (ls/git, no code reads) → writes spec
                 │
                 ▼
          ds.py run ──> git worktree (copy of your files, incl. uncommitted)
                 │        DeepSeek loop: list / read / grep / write / edit / run_tests
                 ▼
          summary + diffstat + diff + cost   (full transcript stays in local logs)
                 │
Claude: reads diff, runs tests itself ──> accept  → diff applied as uncommitted changes
                                     ├──> retry   → same worktree, with review feedback
                                     └──> discard → worktree deleted
```

What DeepSeek can and cannot do:
- It only sees files inside the worktree (or, for `analyze`, the current directory). Paths that escape, symlinks, `.git`, `.env*`, keys and certificates are refused.
- In write mode it can run one command: the `--test-cmd` Claude chose. That command runs with environment variables whose names look like secrets (`*KEY*`, `*TOKEN*`, `*SECRET*`, ...) removed, and with a timeout.
- Its tools give it no shell, network or git access. **Tests are the exception:** they run code DeepSeek wrote, with your user permissions. That code could use the network and read your files or Keychain, including the API key. This is not a sandbox. Leave out `--test-cmd` to stop DeepSeek from running tests, and review the diff before running them yourself.
- Files it reads are sent to the DeepSeek API. Put private or work folders in `blocked_paths`.

## Configure

**Your preferences.** Claude asks for them during setup, or the first time you use the skill, and saves them to `~/.claude/deepseek-delegate/preferences.md`. They cover things like when to delegate, which work to send, and how to report. Change them any time by editing the file or telling Claude. They stay on your machine, and updates never overwrite them. See [preferences.example.md](preferences.example.md).

**Settings.** Edit `~/.claude/deepseek-delegate/config.json`:

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Master switch. You can also use `ds.py off` / `ds.py on`, or `DS_DELEGATE=off` for one shell. |
| `auto_delegate` | `false` | `false`: Claude delegates only on `/ds` or when you ask, and may suggest in one line. `true`: Claude decides by itself. |
| `blocked_paths` | `[]` | Delegation is refused anywhere inside these paths (symlinks are resolved). |
| `default_model` | `flash` | `flash` → `deepseek-flash`, `pro` → `deepseek-v4-pro` (see `models`). |
| `reasoning_effort` | `high` | `none` (thinking off), `low`, `high`, or `max`. |
| `max_retries` | `2` | How many review rounds Claude can send back per run. |
| `max_cost_per_run` | `0.5` | A run stops once its estimated cost reaches this amount (in `currency`). |
| `max_turns` | `40` | Maximum model calls per attempt. |
| `currency`, `prices_peak_per_1m` | USD table | Match your account's billing currency (`ds.py balance`). Update when DeepSeek changes prices. |
| `peak_hours_utc`, `offpeak_multiplier` | `[[1,4],[6,10]]`, `0.5` | Off-peak runs cost half. |
| `max_diff_lines` | `400` | How much of the diff is printed for Claude; the full patch is always saved. |

### Choosing a model (checked 2026-12-01)

| | `deepseek-flash` | `deepseek-v4-pro` |
|---|---|---|
| Version | DeepSeek-V4.1-Flash-1017 | DeepSeek-V4-Pro-0813 |
| Price per 1M tokens, USD, peak (cache hit / miss / output) | 0.006 / 0.30 / 1.20 | 0.044 / 1.32 / 3.96 |
| Context / max output | 1M / 384K | 1M / 384K |

**Use `flash`.** It is newer and 3–7× cheaper, and DeepSeek's own benchmarks put it ahead of V4-Pro on agentic coding. Those numbers are vendor-reported, not independently verified. Keep `pro` for a second opinion when flash fails. Peak hours are Mon–Fri 01:00–04:00 and 06:00–10:00 UTC, so normal daytime work in North America is mostly off-peak.

## Use

In Claude Code:

```
/ds add a status filter to GET /api/items with tests
/ds analyze where do we validate uploaded file types?
```

Or just ask ("delegate this to DeepSeek"). Claude follows the skill: it writes a spec, runs DeepSeek, reviews the diff, runs the tests, and then accepts, retries, or discards. Accepted changes appear in your working tree as uncommitted, unstaged edits; you commit them yourself.

The CLI can also be used by hand:

```zsh
DS=~/.claude/skills/deepseek-delegate/ds.py
python3 $DS run --task-file spec.md --test-cmd "python3 -m pytest -q"   # write mode
python3 $DS analyze --task "list every caller of parse_date"            # read-only
python3 $DS retry <id> --feedback "handle empty input; test_empty fails"
python3 $DS accept <id>        # or: discard <id>
python3 $DS list               # recent runs
python3 $DS usage              # tokens and estimated cost: today / 7d / 30d / all
python3 $DS balance            # account balance from DeepSeek
python3 $DS status             # enabled? key? blocked here? peak now?
python3 $DS off                # disable everything (on to re-enable)
```

Logs (local, in a folder only you can open): `usage.jsonl` has one line per attempt (model, the model that actually served it, cache hit and miss tokens, output and reasoning tokens, estimated cost). `runs/<id>/` holds the task, the transcripts and the patches. `ds.py` does not write the API key to them.

## Uninstall

```zsh
cd ~/.deepseek-delegate
./uninstall.sh            # removes the two symlinks, keeps config and logs
./uninstall.sh --purge    # also removes ~/.claude/deepseek-delegate and leftover worktrees
security delete-generic-password -s deepseek-api-key   # optional: remove the key
```

## Development

```zsh
python3 -m unittest discover -s tests    # offline; uses a scripted fake API
```

## License

[MIT](LICENSE). Design inspired by PsChina/deepseek-as-subagent; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
