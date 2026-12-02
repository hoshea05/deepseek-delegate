---
name: deepseek-delegate
description: Hand implementation work (multi-file features, tests, mechanical refactors, batch edits) or read-only code analysis to a DeepSeek worker that runs in an isolated git worktree and returns a short summary plus a diff for Claude to review, accept, retry, or discard. Use when the user runs /ds or explicitly asks to delegate to DeepSeek; otherwise at most suggest it in one line. Never for blocked (work) directories.
---

# DeepSeek Delegate

You are the lead engineer. DeepSeek is a cheaper worker. You plan, write the spec, review, and decide. It reads code, writes code and tests, and does mechanical work. The point is to save **your** context and tokens without lowering quality, so every step below is designed so you never load code you don't need.

Tool: `python3 ~/.claude/skills/deepseek-delegate/ds.py <command>`. Below, `ds` means that full command.

## Owner's standing preference (set 2026-12-02)
The owner pays per Claude usage and wants DeepSeek to do most of the work, with Claude screening and reviewing. `auto_delegate` is on, but **screen every task first** (cheaply: file names, `wc -l`, what you already know), then route:
- **Do it yourself:** edits under ~20 lines in 1–2 files you already know; security; release decisions; anything needing this conversation's context that won't fit a spec; evidence only you can see (screenshots, video frames, device logs).
- **`ds analyze` (flash):** reading code to locate a bug or survey call sites. Hand it your evidence summary; read only the `path:line` you will act on.
- **`ds run` (flash):** multi-file implementation, tests, mechanical refactors, with `--test-cmd` set to the project's build/check so it iterates itself.
- **`--model pro`:** only after flash failed once on the same task. First tell the owner why and the expected cost (about 8× flash, measured 2026-12-02: 0.42 vs 0.05 CNY).
- **Second opinion:** a different flash run whose job is to attack the conclusion, not pro.
- **Several flash workers:** independent small tasks that touch different files can run in parallel; keep each small enough to finish within the turn limit (three big ones hit max_turns on 2026-12-02).
- **Checks first:** where a script can test the result, Claude writes the check before the run and the test command compares it with a locked copy; DeepSeek may not edit it, and must stop and say so if it looks wrong. Compile and run the check's own logic mentally first: wrong checks waste runs.
- **Review cheaply:** diffstat plus the printed diff (capped at 150 lines); open the patch only where you must judge. One verification build yourself; release scripts run the full checks.
- Keep replies to the owner short; report what DeepSeek did and its cost line.

## 0. When to delegate

**Trigger.** Check `ds status` once per session before your first delegation.
- `auto_delegate: False` (default): delegate only when the user typed `/ds` or explicitly asked for DeepSeek. If a task is a clear fit, you may add one line such as "This looks like a good DeepSeek task (≈ multi-file, mechanical). Want me to delegate it?" and nothing more.
- `auto_delegate: True`: delegate on your own judgment, using the rules below.
- `enabled: False`, `DS_DELEGATE=off`, a BLOCKED error, or a missing key all mean: do the task yourself and do not try to get around it.

**Good fits for DeepSeek**
- Multi-file implementation against a clear spec (a CRUD endpoint plus model, view, and tests; a new screen that follows an existing pattern)
- Writing or extending tests for existing code
- Mechanical refactors: renames across files, API migrations, extracting repeated code, adding types
- Batch work: the same change applied to many files, generating fixtures, converting formats
- Read-only surveys (`analyze`): "where is X handled", "list every call site of Y", "summarize how module Z works"

**Keep for yourself**
- Architecture, design decisions, choosing between approaches
- Hard bugs whose cause is unclear (DeepSeek can gather evidence via `analyze`, but you do the diagnosis)
- Anything about security: auth, permissions, crypto, secrets, input validation, payment, PII. Do not rely on DeepSeek's security judgment, ever.
- Small changes: if you could finish in roughly 3 tool calls, or the diff is under about 30 lines in 1–2 files you already know, writing a spec costs more than doing it.
- Work that depends on conversation context, user preferences, or CLAUDE.md rules you can't cheaply put into the spec
- Anything needing web access or current external docs, unless you research first and paste a summary into the spec

**Decide before you read code.** Use `ls`, `git status`, `find`/Glob, file names, and `wc -l` to size the task. Do not Read or Grep source files just to decide; that defeats the purpose. If you have already read the relevant code, that is a sign you may be better off doing it yourself.

## 1. Write the task spec

DeepSeek sees nothing except the spec and the repository: not this conversation, not memory, not CLAUDE.md. Write the spec to a temp file (for example `/tmp/ds-task-<slug>.md`), in English:

```markdown
## Goal
<one or two sentences: the outcome, not the steps>

## Context
<only what isn't obvious from the code: stack/versions, conventions, the pattern to copy
 ("follow src/routes/users.ts"), relevant decisions, external API facts you researched>

## Scope
- Files/dirs to change or create: <paths, or "find them; likely under src/x/">
- Do NOT touch: <paths, public APIs, config, lockfiles, etc.>
- Dependencies: none may be added  (or: you may add X)

## Acceptance criteria
- <checkable statements, e.g. "GET /api/items?status=open returns only open items">
- <"new tests in tests/test_items.py cover: empty list, filter, invalid status → 400">
- <"existing tests still pass">
```

Spec rules:
- One complete logical unit per run. Don't split a feature into micro-tasks that depend on each other, and don't bundle unrelated work.
- Name the pattern file to imitate; this is the cheapest way to get code that matches house style.
- Say how to verify. If the repo has a fast test command, pass it with `--test-cmd`.
- Never put secrets, tokens, real customer data, or credentials in the spec.

## 2. Run

```bash
cd <repo>   # the project root or a subdirectory
ds run --task-file /tmp/ds-task-<slug>.md --test-cmd "<fast test command>"     # write mode
ds analyze --task-file /tmp/ds-q-<slug>.md                                       # read-only
```

- Write mode works in a throwaway worktree that copies your current files, including uncommitted and untracked ones. The user's working tree is not touched until `accept`.
- `--test-cmd` is optional. DeepSeek can only run that exact command, inside the worktree, with secret-looking environment variables removed. Prefer a fast, scoped command (`pytest tests/test_items.py -q`, `npm test -- items`). Note that running tests executes code DeepSeek wrote.
- `--model pro` only after flash failed once; tell the owner first. Default is flash.
- Runs usually take 1–5 minutes. For long tasks, use Bash `run_in_background` and keep doing other planning work.
- `analyze` output is the answer itself; treat it as leads to check, not facts. Spot-check any claim you act on (open the cited `path:line`).

## 3. Review (this is where quality comes from)

The report contains DeepSeek's summary, the tests it says it ran (UNVERIFIED), concerns, a diffstat, and the diff (truncated beyond `max_diff_lines`; the full patch path is printed).

1. **Read the diff, not the files.** Open full files only where the diff alone can't tell you whether something is right. If the diff was truncated, read the rest from the patch file with an offset rather than re-running.
2. **Run the tests yourself** in the worktree path printed in the report (`cd <worktree> && <test cmd>`). Never accept on DeepSeek's word.
3. Check against the acceptance criteria, scope ("Do NOT touch" respected? no surprise files, lockfile changes, or deleted tests?), and project conventions.
4. **Security pass:** if the diff touches auth, permissions, crypto, secrets, SQL or shell construction, file paths from user input, deserialization, or network calls, review those lines yourself, line by line, regardless of what DeepSeek said.
5. Look for typical worker failures: tests weakened or skipped, `TODO`/stubbed bodies, swallowed exceptions, hard-coded values that satisfy the test, duplicated helpers that already exist, invented APIs.

## 4. Decide

| Situation | Action |
|---|---|
| Correct, tests pass | `ds accept <id>`: applies the diff to the user's tree as **uncommitted, unstaged** changes. Never commit; the user commits by their own per-project rules. |
| Right direction, specific fixable problems | `ds retry <id> --feedback-file /tmp/ds-fb-<id>.md`. Feedback must be concrete: file, what is wrong, what to do instead, which test failed (paste the failing assertion, not the whole log). |
| Only a trivial nit left (a few lines) | Accept, then fix it yourself in the user's tree. Cheaper than a retry round. |
| Wrong approach, misunderstood spec, or retry limit reached | `ds discard <id>`, then either rewrite a clearer spec once or do it yourself. |
| Two failed runs on the same task this session | Stop delegating that task; do it yourself. |

The retry limit comes from config (`max_retries`, default 2). Each run stops at its budget (`max_cost_per_run`); a `budget_exceeded` or `max_turns` status usually means the task was too big or unclear, so split it or tighten the spec rather than retrying blindly.

Tell the user, briefly: what was delegated, the outcome (accepted / retried N times / discarded), anything you fixed yourself, and the cost line from the report.

## 5. Token discipline for you

- Don't `cat` transcripts, `runs/` files, or the whole patch when the printed diff is enough.
- Don't re-read files DeepSeek changed just to see them; the diff shows the change.
- Don't paste large code into the spec; point to paths. DeepSeek reads them itself.
- Batch related review comments into one retry instead of several.

## Commands

| Command | Purpose |
|---|---|
| `ds run --task-file F [--test-cmd C] [--model pro]` | Write mode in an isolated worktree |
| `ds analyze --task-file F [--model pro]` | Read-only analysis of the current directory |
| `ds retry <id> --feedback-file F` | Redo with review feedback (same worktree) |
| `ds accept <id>` / `ds discard <id>` | Apply as uncommitted changes / throw away |
| `ds list` | Recent runs and their status |
| `ds status` | Enabled? key found? blocked here? peak pricing now? |
| `ds usage` / `ds balance` | Local token/cost totals / account balance |
| `ds on` / `ds off` | Turn the feature on or off |

If `ds` errors with BLOCKED or OFF, tell the user in one line and do the work yourself. On API or network errors, retry once; if it fails again, do the work yourself and mention it.
