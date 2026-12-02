---
description: Delegate a task to the DeepSeek worker (isolated worktree, Claude reviews). Usage /ds <task>  or  /ds analyze <question>
argument-hint: [analyze] <task description>
---

The user explicitly asked to delegate this to DeepSeek. Follow the `deepseek-delegate` skill. The skill's "keep for yourself" rules become advice here, not a veto: if the task is a poor fit (security-sensitive, tiny, or architecture), say so in one line and ask whether to proceed. Otherwise don't ask for confirmation.

Request: $ARGUMENTS

Steps:
1. Run `python3 ~/.claude/skills/deepseek-delegate/ds.py status`. If delegation is off, this directory is blocked, or the key is missing, say so and stop.
2. If the request starts with `analyze`, or is clearly a question about the code with no changes wanted, use read-only mode (`ds analyze`). Otherwise use write mode (`ds run`).
3. Size the task with cheap commands only (ls, git status, find, wc -l). Do not read source files first.
4. Write the task spec to `/tmp/ds-task-<slug>.md` using the template in the skill, and pick a fast `--test-cmd` if the project has tests.
5. Run it, review the diff, run the tests yourself in the worktree, then accept, retry with concrete feedback, or discard, as the skill describes.
6. Report briefly: outcome, retries, anything you fixed yourself, and the cost line.
