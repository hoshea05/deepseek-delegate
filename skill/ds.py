#!/usr/bin/env python3
"""ds.py - run DeepSeek as an isolated worker sub-agent for Claude Code.

Claude (the lead) writes a task spec; DeepSeek runs its own tool loop inside a
throwaway git worktree; Claude gets back a short summary plus a diff, reviews
it, and then accepts, retries with feedback, or discards.

Standard library only. Python 3.9+. macOS / Linux.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import secrets
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HOME_DIR = Path(os.environ.get("DS_DELEGATE_HOME", "~/.claude/deepseek-delegate")).expanduser()
CONFIG_PATH = HOME_DIR / "config.json"
RUNS_DIR = HOME_DIR / "runs"
WORKTREES_DIR = HOME_DIR / "worktrees"
USAGE_LOG = HOME_DIR / "usage.jsonl"
KEYCHAIN_SERVICE = "deepseek-api-key"

DEFAULT_CONFIG = {
    "enabled": True,
    "auto_delegate": False,
    "base_url": "https://api.deepseek.com",
    "models": {"flash": "deepseek-flash", "pro": "deepseek-v4-pro"},
    "default_model": "flash",
    "reasoning_effort": "high",
    "max_turns": 40,
    "max_retries": 2,
    "max_cost_per_run": 0.5,
    "currency": "USD",
    "prices_peak_per_1m": {
        "deepseek-flash": {"cache_hit": 0.006, "cache_miss": 0.30, "output": 1.20},
        "deepseek-v4-pro": {"cache_hit": 0.044, "cache_miss": 1.32, "output": 3.96},
    },
    "offpeak_multiplier": 0.5,
    "peak_hours_utc": [[1, 4], [6, 10]],
    "blocked_paths": [],
    "test_timeout_sec": 300,
    "max_diff_lines": 400,
    "request_timeout_sec": 600,
}

# Files DeepSeek may never read or write, whatever the task says.
DENY_NAME_PATTERNS = [
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore", "*.jks",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", ".netrc", ".npmrc", ".pypirc",
    "*.mobileprovision", "credentials", "credentials.json", "service-account*.json",
]
DENY_NAME_ALLOW = {".env.example", ".env.sample", ".env.template"}
DENY_DIRS = {".git", ".ssh", ".aws", ".gnupg", ".kube", ".docker"}
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".build", "build",
             "dist", "DerivedData", ".next", "target", ".gradle", "Pods", ".idea"}
# Never copied into the worktree and never part of a diff.
JUNK_GLOBS = ["__pycache__", "*.pyc", "*.pyo", ".DS_Store", "node_modules", ".pytest_cache",
              ".mypy_cache", ".ruff_cache", "*.egg-info", ".coverage", "htmlcov", "DerivedData", ".build"]
SECRET_ENV_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH)", re.I)

MAX_READ_LINES = 400
MAX_TOOL_OUTPUT = 12000


class DSError(Exception):
    pass


# ---------------------------------------------------------------- config ----

def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG_PATH.exists():
        try:
            user = json.loads(CONFIG_PATH.read_text())
        except json.JSONDecodeError as e:
            raise DSError(f"config.json is not valid JSON: {e}")
        cfg.update({k: v for k, v in user.items() if not k.startswith("_")})
    return cfg


def save_config_field(key: str, value) -> None:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    data = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
    data[key] = value
    CONFIG_PATH.write_text(json.dumps(data, indent=2) + "\n")


def is_enabled(cfg: dict) -> bool:
    return os.environ.get("DS_DELEGATE", "").lower() not in ("off", "0", "false") and bool(cfg["enabled"])


def blocked_reason(cfg: dict, *paths: Path) -> str | None:
    for p in paths:
        rp = Path(os.path.realpath(p))
        for b in cfg.get("blocked_paths", []):
            rb = Path(os.path.realpath(Path(b).expanduser()))
            if rp == rb or rb in rp.parents:
                return f"{rp} is inside blocked path {b}"
    return None


def get_api_key() -> str:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key and sys.platform == "darwin":
        try:
            key = subprocess.run(
                ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                capture_output=True, text=True, timeout=10,
            ).stdout.strip()
        except Exception:
            key = ""
    if not key:
        raise DSError("No API key: set DEEPSEEK_API_KEY or store it in the macOS Keychain "
                      f"(service '{KEYCHAIN_SERVICE}'). See README.")
    return key


# ------------------------------------------------------------------ cost ----

def is_peak(when: dt.datetime, cfg: dict) -> bool:
    if when.weekday() >= 5:  # UTC Sat/Sun (DeepSeek peak is Mon-Fri Beijing time = Mon-Fri UTC for these hours)
        return False
    return any(lo <= when.hour < hi for lo, hi in cfg["peak_hours_utc"])


def call_cost(usage: dict, model: str, cfg: dict, when: dt.datetime) -> float:
    prices = cfg["prices_peak_per_1m"].get(model)
    if not prices:
        return 0.0
    hit = usage.get("prompt_cache_hit_tokens", 0)
    miss = usage.get("prompt_cache_miss_tokens", usage.get("prompt_tokens", 0) - hit)
    out = usage.get("completion_tokens", 0)
    cost = (hit * prices["cache_hit"] + miss * prices["cache_miss"] + out * prices["output"]) / 1e6
    return cost if is_peak(when, cfg) else cost * cfg["offpeak_multiplier"]


# ------------------------------------------------------------------- api ----

_SSL_CTX = None


def ssl_context() -> ssl.SSLContext:
    """Default verified context. python.org builds on macOS ship without CA roots,
    so fall back to the macOS system roots (exported once, cached) instead of
    requiring certifi."""
    global _SSL_CTX
    if _SSL_CTX is not None:
        return _SSL_CTX
    ctx = ssl.create_default_context()
    if ctx.cert_store_stats().get("x509_ca", 0) == 0 and sys.platform == "darwin" \
            and not os.environ.get("SSL_CERT_FILE"):
        pem = HOME_DIR / "macos-roots.pem"
        if not pem.exists() or time.time() - pem.stat().st_mtime > 30 * 86400:
            out = subprocess.run(["security", "find-certificate", "-a", "-p",
                                  "/System/Library/Keychains/SystemRootCertificates.keychain"],
                                 capture_output=True, text=True, timeout=30).stdout
            if "BEGIN CERTIFICATE" in out:
                HOME_DIR.mkdir(parents=True, exist_ok=True)
                pem.write_text(out)
        if pem.exists():
            ctx.load_verify_locations(cafile=str(pem))
    _SSL_CTX = ctx
    return ctx


def chat(cfg: dict, key: str, payload: dict) -> dict:
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    body = json.dumps(payload).encode()
    last = None
    for attempt in range(4):
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        try:
            with urllib.request.urlopen(req, timeout=cfg["request_timeout_sec"], context=ssl_context()) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500].replace(key, "***")
            last = f"HTTP {e.code}: {detail}"
            if e.code not in (429, 500, 502, 503, 504):
                break
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = f"network error: {e}"
            if isinstance(getattr(e, "reason", None), ssl.SSLError):
                break  # certificate problems don't fix themselves
        time.sleep(2 ** attempt * 2)
    raise DSError(f"DeepSeek API call failed: {last}")


# ----------------------------------------------------------------- tools ----

def is_denied(rel: Path) -> bool:
    # macOS file systems ignore case, so compare in lower case (.ENV is .env).
    parts = [p.lower() for p in rel.parts]
    if any(p in DENY_DIRS for p in parts[:-1]) or (parts and parts[0] in DENY_DIRS):
        return True
    name = rel.name.lower()
    if name in DENY_NAME_ALLOW:
        return False
    return any(fnmatch.fnmatch(name, pat) for pat in DENY_NAME_PATTERNS)


def safe_path(root: Path, rel: str, must_exist: bool = False) -> Path:
    if not rel or os.path.isabs(rel):
        raise DSError("path must be relative to the repository root")
    p = (root / rel)
    real = Path(os.path.realpath(p))
    if real != root and root not in real.parents:
        raise DSError(f"path escapes the workspace: {rel}")
    if is_denied(real.relative_to(root)):
        raise DSError(f"access to {rel} is not allowed (secret or VCS file)")
    if must_exist and not real.exists():
        raise DSError(f"no such file: {rel}")
    return real


def iter_files(root: Path, base: Path):
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and d not in DENY_DIRS
                             and not os.path.islink(os.path.join(dirpath, d)))
        for f in sorted(filenames):
            full = Path(dirpath) / f
            rel = full.relative_to(root)
            if not is_denied(rel) and not full.is_symlink():
                yield rel, full


def tool_list_files(root, args):
    pattern = args.get("pattern") or "*"
    base = safe_path(root, args.get("path") or ".", must_exist=True) if args.get("path") not in (None, "", ".") else root
    out = []
    for rel, _ in iter_files(root, base):
        if fnmatch.fnmatch(str(rel), pattern) or fnmatch.fnmatch(rel.name, pattern):
            out.append(str(rel))
            if len(out) >= 500:
                out.append("... (truncated at 500 entries; narrow the pattern)")
                break
    return "\n".join(out) or "(no files)"


def tool_read_file(root, args):
    p = safe_path(root, args["path"], must_exist=True)
    if p.is_dir():
        raise DSError("that is a directory; use list_files")
    if p.stat().st_size > 2_000_000:
        raise DSError("file too large (>2 MB)")
    lines = p.read_text(errors="replace").splitlines()
    start = max(1, int(args.get("offset") or 1))
    limit = min(MAX_READ_LINES, int(args.get("limit") or MAX_READ_LINES))
    chunk = lines[start - 1:start - 1 + limit]
    body = "\n".join(f"{i:>5}\t{l}" for i, l in enumerate(chunk, start))
    end = start + len(chunk) - 1
    if end < len(lines):
        body += f"\n... ({len(lines)} lines total; continue with offset={end + 1})"
    return body or "(empty file)"


def tool_grep(root, args):
    try:
        rx = re.compile(args["pattern"])
    except re.error as e:
        raise DSError(f"bad regex: {e}")
    base = safe_path(root, args["path"], must_exist=True) if args.get("path") not in (None, "", ".") else root
    glob = args.get("glob")
    hits = []
    files = [(base.relative_to(root), base)] if base.is_file() else iter_files(root, base)
    for rel, full in files:
        if glob and not fnmatch.fnmatch(rel.name, glob) and not fnmatch.fnmatch(str(rel), glob):
            continue
        try:
            if full.stat().st_size > 1_000_000:
                continue
            text = full.read_text(errors="strict")
        except (UnicodeDecodeError, OSError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                hits.append(f"{rel}:{n}: {line[:300]}")
                if len(hits) >= 200:
                    return "\n".join(hits) + "\n... (truncated at 200 matches)"
    return "\n".join(hits) or "(no matches)"


def tool_write_file(root, args):
    p = safe_path(root, args["path"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(args["content"])
    return f"wrote {args['path']} ({len(args['content'].splitlines())} lines)"


def tool_edit_file(root, args):
    p = safe_path(root, args["path"], must_exist=True)
    text = p.read_text()
    old, new = args["old_string"], args["new_string"]
    count = text.count(old)
    if count == 0:
        raise DSError("old_string not found; read the file again and copy the exact text")
    if count > 1 and not args.get("replace_all"):
        raise DSError(f"old_string occurs {count} times; add more context or set replace_all")
    p.write_text(text.replace(old, new) if args.get("replace_all") else text.replace(old, new, 1))
    return f"edited {args['path']} ({count if args.get('replace_all') else 1} replacement(s))"


def scrubbed_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not SECRET_ENV_RE.search(k)}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def is_junk(rel: str) -> bool:
    return any(fnmatch.fnmatch(part, g) for part in Path(rel).parts for g in JUNK_GLOBS)


def run_test_cmd(root: Path, cmd: str, timeout: int) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, shell=True, cwd=root, env=scrubbed_env(), capture_output=True,
                           text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        out = (r.stdout + r.stderr)
        return r.returncode, out
    except subprocess.TimeoutExpired:
        return 124, f"test command timed out after {timeout}s"


TOOL_SCHEMAS = {
    "list_files": ("List files in the repository (skips VCS, dependency and build dirs). "
                   "pattern is a glob matched against the relative path or file name.",
                   {"pattern": {"type": "string", "description": "e.g. '*.py' or 'src/*'"},
                    "path": {"type": "string", "description": "subdirectory to list, default '.'"}}, []),
    "read_file": (f"Read a text file with line numbers, at most {MAX_READ_LINES} lines per call.",
                  {"path": {"type": "string"}, "offset": {"type": "integer", "description": "1-based start line"},
                   "limit": {"type": "integer"}}, ["path"]),
    "grep": ("Search file contents with a Python regular expression. Returns path:line: text.",
             {"pattern": {"type": "string"}, "path": {"type": "string"},
              "glob": {"type": "string", "description": "only files matching this glob, e.g. '*.ts'"}}, ["pattern"]),
    "write_file": ("Create or overwrite a file with the full content.",
                   {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    "edit_file": ("Replace an exact string in a file. old_string must match exactly and be unique "
                  "unless replace_all is true. Prefer this over write_file for existing files.",
                  {"path": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"},
                   "replace_all": {"type": "boolean"}}, ["path", "old_string", "new_string"]),
    "run_tests": ("Run the project's test command chosen by the lead engineer. Takes no arguments; "
                  "you cannot change the command.", {}, []),
    "finish": ("Call exactly once when you are done (or stuck). The summary is all the lead engineer will read.",
               {"summary": {"type": "string", "description": "What you changed and why, at most 15 short lines."},
                "tests": {"type": "string", "description": "Last test result you observed, or 'not run'."},
                "concerns": {"type": "string", "description": "Open questions, risks, anything you skipped. 'none' if none."}},
               ["summary", "tests", "concerns"]),
}
READ_TOOLS = ["list_files", "read_file", "grep", "finish"]
WRITE_TOOLS = ["list_files", "read_file", "grep", "write_file", "edit_file", "run_tests", "finish"]


def tool_specs(names):
    specs = []
    for n in names:
        desc, props, req = TOOL_SCHEMAS[n]
        specs.append({"type": "function", "function": {
            "name": n, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": req}}})
    return specs


SYSTEM_WRITE = """You are a careful software engineer working as a sub-agent for a lead engineer.
You work inside an isolated copy of a git repository. Your changes are reviewed as a diff before anyone uses them.

Rules:
- Do exactly the task. Do not refactor, rename, reformat or "improve" anything outside its scope.
- Read the relevant code before editing. Follow the existing style, naming, structure and test conventions.
- Prefer edit_file for existing files; use write_file for new files.
- Do not add dependencies unless the task explicitly allows it.
- Never put secrets, tokens or credentials in code. Secret files are blocked on purpose; do not try to work around it.
- If run_tests is available, run it after your changes and fix failures you caused. Do not weaken, skip or delete tests to make them pass.
- If the task is ambiguous or impossible as written, make the smallest reasonable choice and say so in concerns.
- Be economical: read only what you need, and stop as soon as the acceptance criteria are met.
- Finish by calling the finish tool. Keep the summary short and factual; the diff speaks for itself."""

SYSTEM_READ = """You are a careful software engineer doing read-only analysis for a lead engineer.
You can list, read and search files but cannot change anything or run commands.

Rules:
- Answer exactly the question in the task. Cite evidence as path:line.
- Distinguish facts you verified in the code from guesses. Say what you did not check.
- Be economical: read only what you need.
- Finish by calling the finish tool. Put the answer in summary (at most 40 lines; dense, no filler)."""


# ------------------------------------------------------------ agent loop ----

def agent_loop(cfg, key, root: Path, messages: list, tool_names: list, model: str,
               test_cmd: str | None, cost_so_far: float) -> dict:
    """Run until finish/budget/turn limit. Mutates messages. Returns stats + final."""
    tools = tool_specs(tool_names)
    handlers = {"list_files": tool_list_files, "read_file": tool_read_file, "grep": tool_grep,
                "write_file": tool_write_file, "edit_file": tool_edit_file}
    stats = {"calls": 0, "cache_hit": 0, "cache_miss": 0, "output": 0, "reasoning": 0,
             "cost": 0.0, "served_models": set(), "tool_calls": 0, "files_touched": set()}
    final, status, last_test = None, "max_turns", None
    for _ in range(cfg["max_turns"]):
        payload = {"model": model, "messages": messages, "tools": tools,
                   "reasoning_effort": cfg["reasoning_effort"], "max_tokens": 32000}
        now = dt.datetime.now(dt.timezone.utc)
        resp = chat(cfg, key, payload)
        u = resp.get("usage", {}) or {}
        stats["calls"] += 1
        stats["cache_hit"] += u.get("prompt_cache_hit_tokens", 0)
        stats["cache_miss"] += u.get("prompt_cache_miss_tokens", 0)
        stats["output"] += u.get("completion_tokens", 0)
        stats["reasoning"] += (u.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)
        stats["cost"] += call_cost(u, model, cfg, now)
        stats["served_models"].add(resp.get("model", "?"))
        msg = resp["choices"][0]["message"]
        keep = {"role": "assistant", "content": msg.get("content") or ""}
        if msg.get("reasoning_content"):
            keep["reasoning_content"] = msg["reasoning_content"]  # required by the API when tools are present
        if msg.get("tool_calls"):
            keep["tool_calls"] = msg["tool_calls"]
        messages.append(keep)

        if not msg.get("tool_calls"):
            final = {"summary": (msg.get("content") or "").strip() or "(no summary)",
                     "tests": last_test or "not run", "concerns": "model ended without calling finish"}
            status = "done"
            break
        for tc in msg["tool_calls"]:
            stats["tool_calls"] += 1
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args, result = None, "error: arguments were not valid JSON"
            if args is not None:
                try:
                    if name not in tool_names:
                        raise DSError(f"tool {name} is not available in this mode")
                    if name == "finish":
                        final = {k: str(args.get(k, "")) for k in ("summary", "tests", "concerns")}
                        result = "ok"
                    elif name == "run_tests":
                        if not test_cmd:
                            raise DSError("no test command was provided for this task")
                        code, out = run_test_cmd(root, test_cmd, cfg["test_timeout_sec"])
                        last_test = f"exit {code}"
                        result = f"exit code {code}\n{out[-MAX_TOOL_OUTPUT:]}"
                    else:
                        result = handlers[name](root, args)
                        if name in ("write_file", "edit_file"):
                            stats["files_touched"].add(args.get("path"))
                except DSError as e:
                    result = f"error: {e}"
                except (KeyError, TypeError, ValueError) as e:
                    result = f"error: bad arguments ({e})"
                except OSError as e:
                    result = f"error: {e.strerror or e}"
            if len(result) > MAX_TOOL_OUTPUT:
                result = result[:MAX_TOOL_OUTPUT] + "\n... (output truncated)"
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
        if final is not None:
            status = "done"
            break
        if cost_so_far + stats["cost"] >= cfg["max_cost_per_run"]:
            status = "budget_exceeded"
            break
    stats["served_models"] = sorted(stats["served_models"])
    stats["files_touched"] = sorted(stats["files_touched"])
    stats["status"] = status
    stats["final"] = final or {"summary": "(stopped before finishing)", "tests": last_test or "not run",
                               "concerns": f"stopped: {status}"}
    return stats


# ------------------------------------------------------------------- git ----

def git(cwd: Path, *args, check=True, input=None) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, input=input)
    if check and r.returncode != 0:
        raise DSError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def repo_root_of(path: Path) -> Path:
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=path, capture_output=True, text=True)
    if r.returncode != 0:
        raise DSError(f"{path} is not inside a git repository (write mode needs git for isolation)")
    return Path(os.path.realpath(r.stdout.strip()))


def snapshot_tree(wt: Path) -> str:
    git(wt, "add", "-A")
    return git(wt, "write-tree").strip()


def junk_pathspec() -> list:
    return ["--", "."] + [f":(exclude,glob)**/{g}" for g in JUNK_GLOBS] + \
           [f":(exclude,glob)**/{g}/**" for g in JUNK_GLOBS]


def worktree_diff(wt: Path, baseline_tree: str, binary: bool = True) -> str:
    """Patch from the baseline snapshot to the worktree, minus junk paths.
    binary=True gives an applicable patch; False is the human/Claude view
    ('Binary files differ' instead of base85)."""
    git(wt, "add", "-A")
    args = ["diff", "--cached"] + (["--binary"] if binary else []) + [baseline_tree] + junk_pathspec()
    return git(wt, *args)


# ------------------------------------------------------------------ runs ----

def new_run_id() -> str:
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)


def run_dir(run_id: str) -> Path:
    if not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}", run_id):
        raise DSError(f"bad run id: {run_id}")
    d = RUNS_DIR / run_id
    if not d.exists():
        raise DSError(f"no such run: {run_id}")
    return d


def load_meta(run_id: str) -> dict:
    return json.loads((run_dir(run_id) / "meta.json").read_text())


def save_meta(meta: dict) -> None:
    (RUNS_DIR / meta["id"] / "meta.json").write_text(json.dumps(meta, indent=2))


def log_usage(meta: dict, stats: dict, cfg: dict) -> None:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    rec = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "run": meta["id"],
           "attempt": meta["attempts"], "mode": meta["mode"], "repo": Path(meta["repo"]).name,
           "model": meta["model"], "served": stats["served_models"], "status": stats["status"],
           "calls": stats["calls"], "cache_hit": stats["cache_hit"], "cache_miss": stats["cache_miss"],
           "output": stats["output"], "reasoning": stats["reasoning"],
           "cost": round(stats["cost"], 5), "currency": cfg["currency"]}
    with USAGE_LOG.open("a") as f:
        f.write(json.dumps(rec) + "\n")


def print_report(meta: dict, stats: dict, cfg: dict, diff: str | None = None) -> None:
    f = stats["final"]
    cur = cfg["currency"]
    print(f"== DeepSeek run {meta['id']}  mode={meta['mode']}  attempt={meta['attempts']}  status={stats['status']}")
    print(f"model={meta['model']} (served by {', '.join(stats['served_models'])})  "
          f"calls={stats['calls']}  tokens: in {stats['cache_hit'] + stats['cache_miss']} "
          f"(cache hit {stats['cache_hit']}), out {stats['output']} (reasoning {stats['reasoning']})  "
          f"cost≈{stats['cost']:.4f} {cur}  run total≈{meta['cost_total']:.4f} {cur}")
    print("\n-- Summary (DeepSeek's own words; verify before trusting)")
    print(f["summary"].strip())
    print(f"\n-- Tests reported by DeepSeek (UNVERIFIED): {f['tests']}")
    print(f"-- Concerns: {f['concerns']}")
    if meta["mode"] == "write":
        print(f"\n-- Worktree: {meta['worktree']}")
        if diff is not None:
            stat = git(Path(meta["worktree"]), "diff", "--cached", "--stat", meta["baseline_tree"],
                       *junk_pathspec()).rstrip()
            print("-- Diffstat\n" + (stat or "(no changes)"))
            lines = diff.splitlines()
            limit = cfg["max_diff_lines"]
            print(f"-- Diff ({len(lines)} lines; full: {RUNS_DIR / meta['id'] / 'diff.patch'})")
            print("\n".join(lines[:limit]))
            if len(lines) > limit:
                print(f"... (truncated at {limit} lines)")
        retries_left = cfg["max_retries"] - (meta["attempts"] - 1)
        print(f"\n-- Next: review, run tests in the worktree, then one of:\n"
              f"   ds.py accept {meta['id']}\n"
              f"   ds.py retry {meta['id']} --feedback-file <file>   ({max(retries_left, 0)} retries left)\n"
              f"   ds.py discard {meta['id']}")


def preflight(cfg: dict, *paths: Path) -> str:
    if not is_enabled(cfg):
        raise DSError("DeepSeek delegation is OFF (config enabled=false or DS_DELEGATE=off). Do the task yourself.")
    reason = blocked_reason(cfg, *paths)
    if reason:
        raise DSError(f"BLOCKED: {reason}. Never delegate this project; do the task yourself.")
    return get_api_key()


def read_text_arg(text: str | None, path: str | None, what: str) -> str:
    if path:
        return Path(path).expanduser().read_text()
    if text:
        return text
    raise DSError(f"{what} is required (--{what} or --{what}-file)")


# -------------------------------------------------------------- commands ----

def cmd_run(a, cfg):
    cwd = Path(os.path.realpath(a.repo or os.getcwd()))
    task = read_text_arg(a.task, a.task_file, "task")
    model_key = a.model or cfg["default_model"]
    model = cfg["models"][model_key]
    mode = "read" if a.cmd == "analyze" else "write"

    if mode == "read":
        root = cwd
        key = preflight(cfg, root)
    else:
        root = repo_root_of(cwd)
        key = preflight(cfg, cwd, root)

    run_id = new_run_id()
    rd = RUNS_DIR / run_id
    rd.mkdir(parents=True)
    (rd / "task.md").write_text(task)
    meta = {"id": run_id, "mode": mode, "repo": str(root), "model": model, "model_key": model_key,
            "test_cmd": a.test_cmd if mode == "write" else None, "attempts": 1, "cost_total": 0.0,
            "status": "running", "created": dt.datetime.now().isoformat(timespec="seconds")}

    if mode == "write":
        wt = WORKTREES_DIR / f"{root.name}-{run_id}"
        WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
        base = git(root, "stash", "create").strip() or git(root, "rev-parse", "HEAD").strip()
        git(root, "worktree", "add", "--detach", str(wt), base)
        # carry over untracked (non-ignored) files so DeepSeek sees what you see
        untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
        for rel in filter(None, untracked):
            src = root / rel
            if src.is_file() and not src.is_symlink() and not is_junk(rel):
                (wt / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, wt / rel)
        meta.update(worktree=str(wt), base_commit=base, baseline_tree=snapshot_tree(wt))
        work_root = Path(os.path.realpath(wt))
        system, names = SYSTEM_WRITE, WRITE_TOOLS if a.test_cmd else [t for t in WRITE_TOOLS if t != "run_tests"]
    else:
        work_root = root
        system, names = SYSTEM_READ, READ_TOOLS

    user = f"Task:\n{task.strip()}"
    if mode == "write":
        user += ("\n\nA test command is available through run_tests." if a.test_cmd
                 else "\n\nNo test command is available; the lead engineer will run tests.")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    meta["tools"] = names
    save_meta(meta)

    try:
        stats = agent_loop(cfg, key, work_root, messages, names, model, meta["test_cmd"], 0.0)
    except (DSError, KeyboardInterrupt):
        if mode == "write":
            remove_worktree(meta)
        meta["status"] = "failed"
        save_meta(meta)
        raise
    finish_attempt(meta, stats, messages, cfg)


def finish_attempt(meta, stats, messages, cfg):
    rd = RUNS_DIR / meta["id"]
    (rd / f"transcript-{meta['attempts']}.json").write_text(json.dumps(messages, indent=1))
    meta["cost_total"] += stats["cost"]
    meta["status"] = "review" if meta["mode"] == "write" else "closed"
    meta["last_status"] = stats["status"]
    diff = None
    if meta["mode"] == "write":
        (rd / "diff.patch").write_text(worktree_diff(Path(meta["worktree"]), meta["baseline_tree"]))
        diff = worktree_diff(Path(meta["worktree"]), meta["baseline_tree"], binary=False)
    save_meta(meta)
    log_usage(meta, stats, cfg)
    print_report(meta, stats, cfg, diff)


def cmd_retry(a, cfg):
    meta = load_meta(a.run_id)
    if meta["mode"] != "write" or meta["status"] != "review":
        raise DSError(f"run {a.run_id} is not awaiting review (status={meta['status']})")
    if meta["attempts"] - 1 >= cfg["max_retries"]:
        raise DSError(f"retry limit reached ({cfg['max_retries']}). Fix it yourself or discard.")
    key = preflight(cfg, Path(meta["repo"]))
    feedback = read_text_arg(a.feedback, a.feedback_file, "feedback")
    rd = run_dir(a.run_id)
    messages = json.loads((rd / f"transcript-{meta['attempts']}.json").read_text())
    messages.append({"role": "user", "content":
                     "The lead engineer reviewed your diff and requests changes. Address every point, "
                     "keep everything else as is, then call finish again.\n\nReview feedback:\n" + feedback.strip()})
    meta["attempts"] += 1
    save_meta(meta)
    try:
        stats = agent_loop(cfg, key, Path(os.path.realpath(meta["worktree"])), messages, meta["tools"],
                           meta["model"], meta["test_cmd"], meta["cost_total"])
    except DSError:
        meta["attempts"] -= 1  # the failed call doesn't use up a retry; the worktree stays for review
        save_meta(meta)
        raise
    finish_attempt(meta, stats, messages, cfg)


def remove_worktree(meta):
    wt = Path(meta["worktree"])
    if wt.exists():
        git(Path(meta["repo"]), "worktree", "remove", "--force", str(wt), check=False)
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    git(Path(meta["repo"]), "worktree", "prune", check=False)


def cmd_accept(a, cfg):
    meta = load_meta(a.run_id)
    if meta["mode"] != "write" or meta["status"] != "review":
        raise DSError(f"run {a.run_id} is not awaiting review (status={meta['status']})")
    diff = worktree_diff(Path(meta["worktree"]), meta["baseline_tree"])
    repo = Path(meta["repo"])
    if not diff.strip():
        print("No changes to apply.")
    else:
        patch = run_dir(a.run_id) / "accepted.patch"
        patch.write_text(diff)
        r = subprocess.run(["git", "apply", "--check", str(patch)], cwd=repo, capture_output=True, text=True)
        if r.returncode != 0:
            raise DSError("patch does not apply cleanly to your working tree (it changed since the run?). "
                          f"Worktree kept at {meta['worktree']}.\n{r.stderr.strip()}")
        git(repo, "apply", str(patch))
        print(f"Applied to {repo} as UNCOMMITTED changes (nothing was committed or staged).")
        print(git(repo, "status", "--short").rstrip())
    remove_worktree(meta)
    meta["status"] = "accepted"
    save_meta(meta)


def cmd_discard(a, cfg):
    meta = load_meta(a.run_id)
    if meta["mode"] == "write":
        remove_worktree(meta)
    meta["status"] = "discarded"
    save_meta(meta)
    print(f"Discarded {a.run_id}; your working tree was never touched.")


def cmd_list(a, cfg):
    if not RUNS_DIR.exists():
        print("(no runs)")
        return
    for d in sorted(RUNS_DIR.iterdir())[-20:]:
        try:
            m = json.loads((d / "meta.json").read_text())
        except (OSError, json.JSONDecodeError):
            continue
        print(f"{m['id']}  {m['mode']:5}  {m['status']:9}  attempts={m['attempts']}  "
              f"{m['cost_total']:.4f} {cfg['currency']}  {Path(m['repo']).name}")


def cmd_usage(a, cfg):
    if not USAGE_LOG.exists():
        print("(no usage yet)")
        return
    now = dt.datetime.now(dt.timezone.utc)
    windows = {"today": dt.timedelta(days=1), "7 days": dt.timedelta(days=7),
               "30 days": dt.timedelta(days=30), "all": None}
    rows = [json.loads(l) for l in USAGE_LOG.read_text().splitlines() if l.strip()]
    print(f"{'window':8} {'runs':>5} {'in tok':>10} {'hit%':>5} {'out tok':>9} {'cost':>10}")
    for name, delta in windows.items():
        sel = [r for r in rows if delta is None or now - dt.datetime.fromisoformat(r["ts"]) <= delta]
        tin = sum(r["cache_hit"] + r["cache_miss"] for r in sel)
        hit = sum(r["cache_hit"] for r in sel)
        print(f"{name:8} {len(sel):>5} {tin:>10} {(100 * hit / tin if tin else 0):>4.0f}% "
              f"{sum(r['output'] for r in sel):>9} {sum(r['cost'] for r in sel):>9.4f} {cfg['currency']}")


def cmd_status(a, cfg):
    try:
        get_api_key()
        key_ok = "found"
    except DSError:
        key_ok = "MISSING"
    here = Path(os.getcwd())
    print(f"enabled: {is_enabled(cfg)}   auto_delegate: {cfg['auto_delegate']}   api key: {key_ok}")
    print(f"default model: {cfg['default_model']} -> {cfg['models'][cfg['default_model']]}   "
          f"effort: {cfg['reasoning_effort']}   max retries: {cfg['max_retries']}   "
          f"budget/run: {cfg['max_cost_per_run']} {cfg['currency']}")
    print(f"current dir blocked: {blocked_reason(cfg, here) or 'no'}")
    print(f"peak pricing now: {is_peak(dt.datetime.now(dt.timezone.utc), cfg)}")


def cmd_balance(a, cfg):
    key = get_api_key()
    req = urllib.request.Request(cfg["base_url"].rstrip("/") + "/user/balance",
                                 headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=30, context=ssl_context()) as r:
        data = json.loads(r.read())
    for b in data.get("balance_infos", []):
        print(f"{b['currency']}: {b['total_balance']}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="ds.py", description="DeepSeek worker sub-agent for Claude Code")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, hlp in (("run", "write mode: implement in an isolated worktree"),
                      ("analyze", "read-only analysis of the current directory")):
        s = sub.add_parser(name, help=hlp)
        s.add_argument("--task")
        s.add_argument("--task-file")
        s.add_argument("--model", choices=["flash", "pro"])
        s.add_argument("--repo", help="directory to work in (default: cwd)")
        if name == "run":
            s.add_argument("--test-cmd", help="test command DeepSeek may run inside the worktree")
    s = sub.add_parser("retry", help="send review feedback and let DeepSeek redo the work")
    s.add_argument("run_id")
    s.add_argument("--feedback")
    s.add_argument("--feedback-file")
    for name in ("accept", "discard"):
        sub.add_parser(name).add_argument("run_id")
    for name in ("list", "usage", "status", "balance", "on", "off"):
        sub.add_parser(name)
    a = p.parse_args(argv)
    cfg = load_config()
    try:
        if a.cmd in ("run", "analyze"):
            cmd_run(a, cfg)
        elif a.cmd in ("on", "off"):
            save_config_field("enabled", a.cmd == "on")
            print(f"DeepSeek delegation is now {a.cmd.upper()}.")
        else:
            globals()[f"cmd_{a.cmd}"](a, cfg)
    except DSError as e:
        print(f"ds.py: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
