#!/usr/bin/env python3
"""Run and manage one delegate-code worker in its own git worktree (Code Mode runner)."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import fnmatch
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from functools import cache
from pathlib import Path, PurePosixPath


WORKERS = ("codex", "claude", "agy")
SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._:-]{0,127}$")
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
PROGRAM_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._+-]{0,63}$")
FINGERPRINT = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_TIMEOUT_SECONDS = 1800
TERM_GRACE_SECONDS = 2
STATUS_EXIT_CODES = {
    "ok": 0,
    "failed": 1,
    "empty": 65,
    "permission": 77,
    "refusal": 78,
    "timeout": 124,
}
ERROR_EXIT_CODE = 2
PERMISSION_DENIAL_MARKERS = ('required the "command" permission', "headless mode cannot prompt")
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# Read-only inspection commands a restricted worker otherwise gets denied; none writes outside the worktree.
# tail stays out: `tail -f` never exits, so one call would hold the worker until the watchdog.
READ_ONLY_PROGRAMS = ("ls", "wc", "head", "grep", "rg")
READ_ONLY_GIT = ("git status", "git diff", "git log", "git show")
ALLOW_PRESETS = {
    "read-only": {
        "claude": tuple(f"Bash({name}:*)" for name in (*READ_ONLY_PROGRAMS, *READ_ONLY_GIT)),
        "agy": READ_ONLY_PROGRAMS,  # agy rules match a whole program, so git (commit, push) stays out
        "codex": (),  # workspace-write already runs commands inside the worktree
    },
}
# Restricted Claude rejects compound Bash lines (;, &&, <(...)) and cat/sed/grep outside allowedTools.
CLAUDE_RESTRICTED_HINT = (
    "Restricted mode: use Read, Grep, Glob, Edit and Write instead of Bash cat, sed or grep; "
    "run each allowed Bash command alone without ';', '&&' or '<(...)'."
)


class RunnerError(RuntimeError):
    """Raised when a command would break the delegate-code contract."""


# ---------------------------------------------------------------- validation


def check_slug(slug: str) -> str:
    # A slug ending in .run, .review or .lock would collide with another slug's note, review folder or lock.
    if not SLUG.fullmatch(slug) or ".." in slug or slug.endswith((".run", ".review", ".lock")):
        raise RunnerError(
            f"invalid --slug {slug!r}: use letters, digits, '.', '_' or '-' (max 64, no '..', "
            "not ending in .run, .review or .lock)"
        )
    return slug


def whole(value: str) -> bool:
    """ASCII digits only: str.isdigit() also accepts '²', which int() rejects."""
    return value.isascii() and value.isdigit()


def one_line(value: str) -> bool:
    """No line break of any kind str.splitlines() (and so read_note) would split on, trailing included."""
    return len(f"{value}x".splitlines()) == 1


def check_token(value: str, label: str) -> str:
    if not SAFE_TOKEN.fullmatch(value):
        raise RunnerError(f"invalid {label} {value!r}")
    return value


def check_allow_tool(entry: str) -> str:
    if not entry or len(entry) > 256 or entry.startswith("-") or any(ord(c) < 32 or ord(c) == 127 for c in entry):
        raise RunnerError(f"invalid --allow-tool entry {entry!r}")
    return entry


def check_check_cmd(command: str) -> str:
    if not command.strip() or not one_line(command) or any(ord(c) < 32 or ord(c) == 127 for c in command):
        raise RunnerError(f"invalid --check-cmd {command!r}: use one non-empty line without control characters")
    return command.strip()


def normalize_allowed_paths(patterns: list[str]) -> list[str]:
    normalized = []
    for pattern in patterns:
        if (
            not isinstance(pattern, str) or not pattern.strip() or not one_line(pattern)
            or pattern.startswith("/") or "\\" in pattern
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in pattern)
            or ".." in pattern.split("/")
        ):
            raise RunnerError(f"invalid --allowed-path {pattern!r}: use a relative POSIX path or glob without control characters or '..'")
        pattern = "/".join(part for part in pattern.split("/") if part not in ("", "."))
        if not pattern:
            raise RunnerError("invalid --allowed-path: empty path after normalization")
        normalized.append(pattern)
    return list(dict.fromkeys(normalized))


def note_allowed_paths(note: dict[str, str]) -> list[str]:
    try:
        patterns = json.loads(note.get("allowed_paths") or "[]")
    except ValueError as exc:
        raise RunnerError("run note allowed_paths is not valid JSON") from exc
    if not isinstance(patterns, list):
        raise RunnerError("run note allowed_paths is not a list of strings")
    return normalize_allowed_paths(patterns)


def path_matches_allowed(path: str, patterns: list[str]) -> bool:
    """POSIX segment globs, with a whole ** segment matching zero or more segments."""
    parts = path.split("/")
    for pattern in patterns:
        glob = pattern.split("/")

        @cache
        def matches(i: int, j: int) -> bool:
            if j == len(glob):
                return i == len(parts)
            if glob[j] == "**":
                return matches(i, j + 1) or (i < len(parts) and matches(i + 1, j))
            return i < len(parts) and fnmatch.fnmatchcase(parts[i], glob[j]) and matches(i + 1, j + 1)

        if matches(0, 0):
            return True
    return False


def allowed_paths_overlap(left: str, right: str) -> bool:
    if left == right or path_matches_allowed(left, [right]) or path_matches_allowed(right, [left]):
        return True
    # Conservatively reserve the fixed directory prefix of a wildcard pattern.
    prefixes = []
    for pattern in (left, right):
        prefix = []
        for part in pattern.split("/"):
            if any(char in part for char in "*?["):
                break
            prefix.append(part)
        prefixes.append(prefix)
    if prefixes == [left.split("/"), right.split("/")]:
        return False
    common = min(len(prefixes[0]), len(prefixes[1]))
    return prefixes[0][:common] == prefixes[1][:common]


def require_no_scope_overlap(layout: Layout, patterns: list[str]) -> None:
    if not patterns or not layout.base.is_dir():
        return
    for path in sorted(layout.base.glob("*.run")):
        if path == layout.note:
            continue
        other_layout = Layout(layout.repo, path.stem)
        other = read_note(other_layout)
        if not other or not pid_alive(other.get("pid", "")):
            continue
        for left in patterns:
            for right in note_allowed_paths(other):
                if allowed_paths_overlap(left, right):
                    raise RunnerError(f"scope overlaps running delegation {path.stem!r}: {left!r} overlaps {right!r}")


def allow_list(worker: str, preset: str | None, *groups: list[str]) -> list[str]:
    """Stored and new --allow-tool entries, then the preset's, validated and deduplicated in order."""
    entries = [entry for group in groups for entry in group]
    entries += ALLOW_PRESETS[preset][worker] if preset else ()
    return list(dict.fromkeys(check_allow_tool(entry) for entry in entries))


def inside(path: Path, base: Path) -> Path:
    """Return the resolved path, or fail if it (or a symlink in it) escapes base."""
    resolved = path.resolve()
    if not resolved.is_relative_to(base.resolve()):
        raise RunnerError(f"path escapes {base}: {path}")
    return resolved


def require_repo_root(repo_root: Path) -> Path:
    resolved = repo_root.expanduser().resolve()
    result = git(resolved, "rev-parse", "--show-toplevel", check=False)
    if result.returncode != 0:
        raise RunnerError(f"not a Git repository: {resolved}")
    if Path(result.stdout.strip()).resolve() != resolved:
        raise RunnerError(f"--repo-root must be the repository top level, got {resolved}")
    return resolved


def resolve_binary(worker: str, binary: str | None) -> str:
    # shutil.which never sees shell aliases or functions, so a wrapper cannot widen access.
    found = shutil.which(binary or worker)
    if found is None:
        raise RunnerError(f"worker binary not found: {binary or worker}")
    return found


# ---------------------------------------------------------------- git and files


def git(
    cwd: Path,
    *args: str,
    check: bool = True,
    input: bytes | None = None,
    text: bool = True,
    env: dict[str, str] | None = None,
):
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        check=False,
        input=input,
        text=text and input is None,
        env={**os.environ, **env} if env else None,
    )
    if check and result.returncode != 0:
        stderr = result.stderr if isinstance(result.stderr, str) else result.stderr.decode(errors="replace")
        raise RunnerError(f"git {' '.join(args)} failed: {stderr.strip()}")
    return result


class Layout:
    """Paths for one slug under the repository's ignored .delegate-code/ folder."""

    def __init__(self, repo_root: Path, slug: str) -> None:
        self.repo = repo_root
        self.base = inside(repo_root / ".delegate-code", repo_root)
        self.slug = check_slug(slug)
        # Keep the unresolved path so a symlinked worktree entry is still visible as a symlink.
        self.worktree = self.base / slug
        inside(self.worktree, self.base)
        self.note = self.base / f"{slug}.run"
        self.review = self.base / f"{slug}.review"
        self.branch = f"delegate-code/{slug}"

    def branch_exists(self) -> bool:
        return git(self.repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{self.branch}", check=False).returncode == 0


def require_registered_worktree(layout: Layout) -> None:
    """Fail unless the slug's path is a real linked worktree on delegate-code/<slug>."""
    if layout.worktree.is_symlink():
        raise RunnerError(f"worktree path is a symlink: {layout.worktree}")
    if not layout.worktree.is_dir():
        raise RunnerError(f"worktree missing: {layout.worktree}")
    target = layout.worktree.resolve()
    if target == layout.repo:
        raise RunnerError(f"worktree path is the repository root: {layout.worktree}")
    listing = git(layout.repo, "worktree", "list", "--porcelain").stdout
    for block in listing.split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in block.splitlines() if line)
        if fields.get("worktree") and Path(fields["worktree"]).resolve() == target:
            if fields.get("branch") != f"refs/heads/{layout.branch}":
                raise RunnerError(f"worktree {layout.worktree} is not on {layout.branch}")
            return
    raise RunnerError(f"not a registered git worktree: {layout.worktree}")


def check_output_path(path: Path, append: bool = False) -> None:
    """Validate replacement or append safety without changing prior task artifacts."""
    if os.path.lexists(path):
        info = path.lstat()
        if append and (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1):
            raise RunnerError(f"refusing to append to a linked or special file: {path}")
        if stat.S_ISDIR(info.st_mode):
            raise RunnerError(f"output path is a directory: {path}")


def prepare_output(path: Path, append: bool = False) -> None:
    """Never write through a pre-existing hard link or special file in $TASK."""
    check_output_path(path, append=append)
    if not append:
        path.unlink(missing_ok=True)


def atomic_write(directory: Path, name: str, data: str | bytes) -> Path:
    """Write directory/name via rename so a planted symlink is replaced, never followed."""
    target = directory / name
    if target.parent.resolve() != directory.resolve():
        raise RunnerError(f"refusing to write outside {directory}: {name}")
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=f".{name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data.encode("utf-8") if isinstance(data, str) else data)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target


def task_file(task: Path, name: str) -> Path:
    """$TASK/name without following a final-component symlink, so writers unlink the link, not its target."""
    path = task.resolve() / name
    if path.parent.resolve() != task.resolve():
        raise RunnerError(f"path escapes {task}: {name}")
    if path.is_symlink():
        inside(path, task)  # a link out of $TASK is refused; one inside is unlinked before any write
    return path


def check_task_dir(task: Path, repo_root: Path) -> Path:
    resolved = task.expanduser().resolve()
    if not resolved.is_dir():
        raise RunnerError(f"--task-dir is not a directory: {task}")
    if resolved.is_relative_to(repo_root):
        raise RunnerError(f"--task-dir must be outside the repository: {resolved}")
    return resolved


def write_note(layout: Layout, note: dict[str, str]) -> None:
    lines = []
    for key, value in note.items():
        if not one_line(value):
            raise RunnerError(f"run note value for {key} contains a line break")
        lines.append(f"{key}={value}")
    atomic_write(layout.base, layout.note.name, "\n".join(lines) + "\n")


@contextlib.contextmanager
def delegation_lock(layout: Layout):
    """Serialize read-check-reserve steps on one delegation's run note across processes."""
    fd = os.open(layout.base / f"{layout.slug}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing releases the lock


@contextlib.contextmanager
def start_lock(layout: Layout):
    """Serialize overlap checks through note reservation, without holding the lock during a run."""
    layout.base.mkdir(exist_ok=True)
    fd = os.open(layout.base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read_note(layout: Layout) -> dict[str, str] | None:
    if not layout.note.is_file():
        return None
    note = {}
    for line in layout.note.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            note[key.strip()] = value.strip()
    return note


def now_utc() -> str:
    return datetime.now(UTC).strftime(TIME_FORMAT)


# ---------------------------------------------------------------- commands


def build_command(
    worker: str,
    binary: str,
    *,
    full_access: bool,
    task: Path,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    prompt: str = "",
    allow_tools: list[str] | tuple[str, ...] = (),
    model: str | None = None,
    effort: str | None = None,
    max_budget_usd: float | None = None,
    resume_id: str | None = None,
) -> list[str]:
    if model and not MODEL_NAME.fullmatch(model):
        raise RunnerError(f"invalid --model {model!r}")
    if effort and effort not in EFFORT_LEVELS:
        raise RunnerError(f"invalid --effort {effort!r}")
    if max_budget_usd is not None and worker != "claude":
        raise RunnerError(f"--max-budget-usd is supported only for claude; {worker} has no spend flag, the timeout is its only cap")
    if max_budget_usd is not None and max_budget_usd <= 0:
        raise RunnerError("--max-budget-usd must be greater than zero")
    if allow_tools and full_access:
        raise RunnerError("--allow-tool and --allow-preset apply only to restricted mode; full access already allows every command")
    if allow_tools and worker == "codex":
        raise RunnerError("--allow-tool is not supported for codex; workspace-write already allows commands in the worktree")
    if resume_id:
        check_token(resume_id, "session id")
    model_args = ["--model", model] if model else []

    if worker == "codex":
        if resume_id:
            access = ["--dangerously-bypass-approvals-and-sandbox"] if full_access else ["-c", 'sandbox_mode="workspace-write"']
            head = ["exec", "resume", *access]
        else:
            access = ["--dangerously-bypass-approvals-and-sandbox"] if full_access else ["--sandbox", "workspace-write"]
            head = ["exec", *access]
        return [
            binary,
            *head,
            "--json",
            "-o",
            str(task_file(task, "last.md")),
            *model_args,
            *(["-c", f'model_reasoning_effort="{effort}"'] if effort else []),
            *([resume_id] if resume_id else []),
            "-",
        ]
    if worker == "claude":
        if full_access:
            access = ["--permission-mode", "bypassPermissions"]
        else:
            access = ["--permission-mode", "acceptEdits"]
            for entry in allow_tools:
                access += ["--allowedTools", check_allow_tool(entry)]
        # stream-json (which requires --verbose) shows progress in events.jsonl while the run is going.
        return [
            binary,
            "-p",
            *access,
            "--output-format",
            "stream-json",
            "--verbose",
            *model_args,
            *(["--effort", effort] if effort else []),
            *(["--max-budget-usd", f"{max_budget_usd:g}"] if max_budget_usd is not None else []),
            *(["--resume", resume_id] if resume_id else []),
        ]
    if worker == "agy":
        if full_access:
            access = ["--dangerously-skip-permissions"]
        else:
            access = ["--mode", "accept-edits", "--sandbox"]
            if allow_tools:
                rules = [agy_rule(entry) for entry in allow_tools]
                access += ["--settings", json.dumps({"permissions": {"allow": rules}}, separators=(",", ":"))]
        return [
            binary,
            *(["--conversation", resume_id] if resume_id else []),
            *access,
            "--print-timeout",
            f"{timeout_seconds}s",
            "--output-format",
            "json",
            *model_args,
            *(["--effort", effort] if effort else []),
            f"-p={prompt}",
        ]
    raise RunnerError(f"unsupported worker: {worker}")


def agy_rule(entry: str) -> str:
    match = re.fullmatch(r"command\((.*)\)", check_allow_tool(entry))
    program = match.group(1) if match else entry
    if not PROGRAM_NAME.fullmatch(program):
        raise RunnerError(f"--allow-tool for agy must be a program name or command(<program>): {entry!r}")
    return f"command({program})"


def stop_group(process: subprocess.Popen) -> None:
    """SIGTERM the worker's process group, then SIGKILL, then a bounded reap."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        if sig == signal.SIGTERM:
            if process.poll() is not None:
                # Bound the process-group reuse race while giving descendants 0.2 s to exit.
                deadline = time.monotonic() + 0.2
                while time.monotonic() < deadline:
                    try:
                        os.killpg(process.pid, 0)
                    except (ProcessLookupError, PermissionError):
                        break
                    time.sleep(0.01)
            else:
                try:
                    process.wait(timeout=TERM_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
    try:
        process.communicate(timeout=2)
    except subprocess.TimeoutExpired:
        # A detached child may still hold pipes; close ours so the runner can never hang.
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe:
                pipe.close()


def run_watched(
    command: list[str],
    cwd: Path,
    stdin_path: Path | None,
    stdout_path: Path,
    stderr_path: Path | None,
    timeout_seconds: int,
    on_start=None,
    log_mode: str = "wb",
) -> tuple[int, bool]:
    """Run with output in files (visible while running); return (exit code, timed_out).

    Without stderr_path, stderr goes to the stdout file.
    """
    stdin = open(stdin_path, "rb") if stdin_path else subprocess.DEVNULL
    try:
        err_file = open(stderr_path, log_mode) if stderr_path else contextlib.nullcontext(subprocess.STDOUT)
        with err_file as err, open(stdout_path, "wb") as out:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                stdin=stdin,
                stdout=out,
                stderr=err,
                start_new_session=True,
                shell=False,
            )
    finally:
        if stdin_path:
            stdin.close()
    try:
        if on_start:
            on_start(process.pid)
    except BaseException:
        stop_group(process)
        raise
    try:
        returncode = process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        stop_group(process)
        return 124, True
    stop_group(process)  # A successful worker can still leave descendants in its group.
    return returncode, False


# ---------------------------------------------------------------- results


def final_message_path(worker: str, task: Path) -> Path:
    return task_file(task, "last.md" if worker == "codex" else "result.json")


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def stdout_name(worker: str) -> str:
    return "result.json" if worker == "agy" else "events.jsonl"


def claude_result_line(events: str) -> str | None:
    """The final `result` event of a Claude stream, kept as the raw line."""
    for line in reversed(events.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            return line
    return None


def codex_thread_id(events: str) -> str | None:
    for line in events.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "thread.started" and event.get("thread_id"):
            return str(event["thread_id"])
    return None


def read_result(worker: str, task: Path) -> dict[str, object]:
    """Extract the final message, session id and error signals from the worker's output files."""
    result = {"message": "", "session_id": None, "malformed": False, "error": False, "refused": False, "denied": []}
    if worker == "codex":
        result["message"] = read_text(task_file(task, "last.md"))
        result["session_id"] = codex_thread_id(read_text(task_file(task, "events.jsonl")))
        return result
    raw = read_text(task_file(task, "result.json"))
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        result["malformed"] = True
        return result
    if worker == "claude":
        subtype = str(data.get("subtype") or "")
        result.update(
            message=str(data.get("result") or ""),
            session_id=data.get("session_id"),
            error=data.get("is_error") is True or subtype.startswith("error"),
            refused=data.get("stop_reason") == "refusal",
        )
    else:
        denied = data.get("denied_actions")
        result.update(
            message=str(data.get("response") or ""),
            session_id=data.get("conversation_id"),
            denied=denied if isinstance(denied, list) else [],
        )
    if result["session_id"] is not None:
        result["session_id"] = str(result["session_id"])
    return result


TOKEN_FIELDS = ("input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens")


MAX_COUNT = 2**53  # largest whole number a float (and a JSON reader) holds exactly


def number(value: object, kind: type) -> int | float | None:
    """A finite, non-negative usage value (whole for int fields), or None if missing or malformed."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 0:
        return None
    if kind is int:
        if isinstance(value, float) and not value.is_integer():
            return None
        if value > MAX_COUNT:
            return None
    return kind(value)


def read_metrics(worker: str, task: Path, wall_seconds: float) -> dict[str, object]:
    """Usage the worker reported (turns, cost, tokens); None where it reported nothing usable."""
    metrics: dict[str, object] = {"wall_seconds": wall_seconds, "turns": None, "cost_usd": None}
    metrics.update(dict.fromkeys(TOKEN_FIELDS))
    if worker == "codex":
        totals: dict[str, int] = {}
        turns = 0
        for line in read_text(task_file(task, "events.jsonl")).splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("type") != "turn.completed":
                continue
            turns += 1
            usage = event.get("usage") if isinstance(event.get("usage"), dict) else {}
            for key, source in (("input_tokens", "input_tokens"), ("cache_read_tokens", "cached_input_tokens"), ("output_tokens", "output_tokens")):
                value = number(usage.get(source), int)
                if value is not None:
                    totals[key] = totals.get(key, 0) + value
        metrics.update(turns=turns or None, **totals)
        return metrics
    try:
        data = json.loads(read_text(task_file(task, "result.json")))
    except ValueError:
        return metrics
    if not isinstance(data, dict):
        return metrics
    usage = data.get("usage")
    if worker == "agy" and not isinstance(usage, dict):
        usage = data.get("stats")
    usage = usage if isinstance(usage, dict) else {}
    turns = data.get("num_turns", usage.get("num_turns", usage.get("turns")))
    cost = data.get("total_cost_usd", usage.get("total_cost_usd", usage.get("cost_usd")))
    metrics.update(
        turns=number(turns, int),
        cost_usd=number(cost, float),
        input_tokens=number(usage.get("input_tokens"), int),
        cache_write_tokens=number(usage.get("cache_creation_input_tokens"), int),
        cache_read_tokens=number(usage.get("cache_read_input_tokens", usage.get("cached_input_tokens")), int),
        output_tokens=number(usage.get("output_tokens"), int),
    )
    return metrics


def compact_metrics(metrics: dict[str, object], worker: str) -> dict[str, object]:
    """Summary for the run note: wall time, turns, cost and total tokens."""
    # Codex input_tokens already include cached_input_tokens; Claude reports cache tokens separately.
    fields = ("input_tokens", "output_tokens") if worker == "codex" else TOKEN_FIELDS
    tokens = [metrics[key] for key in fields if metrics.get(key) is not None]
    summary = {
        "wall_seconds": metrics["wall_seconds"],
        "turns": metrics["turns"],
        "cost_usd": metrics["cost_usd"],
        "tokens": sum(tokens) if tokens else None,
    }
    return summary


def note_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)


def note_runs(note: dict[str, str]) -> list[dict[str, object]]:
    """Per-run summaries from the run note; [] for a legacy note or malformed runs."""
    try:
        runs = json.loads(note.get("runs") or "[]")
        note_json(runs)  # json.loads accepts NaN and 1e999; strict output does not
    except (ValueError, TypeError):
        return []
    return runs if isinstance(runs, list) and all(isinstance(run, dict) for run in runs) else []


def classify(returncode: int, timed_out: bool, result: dict[str, object], log: str = "", worker: str = "") -> str:
    if timed_out or returncode == 124:
        return "timeout"
    lowered = log.lower()
    if result.get("denied") or (
        worker in ("", "agy")
        and (returncode != 0 or not str(result.get("message") or "").strip())
        and all(marker in lowered for marker in PERMISSION_DENIAL_MARKERS)
    ):
        return "permission"
    if result.get("refused"):
        return "refusal"
    if returncode != 0 or result.get("malformed") or result.get("error"):
        return "failed"
    if not str(result.get("message") or "").strip():
        return "empty"
    return "ok"


def handoff_fields(message: str) -> dict[str, str | None]:
    """The worker's Status, Outcome and Next step lines; None when absent (unverified)."""
    fields = {}
    for key, label in (("worker_status", "Status"), ("outcome", "Outcome"), ("next_step", "Next step")):
        # [ \t]* (not \s*) so an empty field cannot swallow the next line.
        matches = re.findall(rf"^[ \t]*\*\*{label}:\*\*[ \t]*(.+?)[ \t]*$", message, re.MULTILINE)
        fields[key] = matches[-1] if matches else None
    return fields


# ---------------------------------------------------------------- run / resume


def execute(layout: Layout, note: dict[str, str], command: list[str], stdin_path: Path | None, timeout: int, log_mode: str, on_start=None) -> dict[str, object]:
    worker, task = note["worker"], Path(note["task"])
    stdout_path = task_file(task, stdout_name(worker))
    log_path = task_file(task, "worker.log")
    append = log_mode == "ab"
    previous = {}
    for name in ("last.md", "result.json"):
        path = task_file(task, name)
        if not path.is_symlink() and path.is_file():
            previous[name] = path.read_bytes()
    # The runner's own pid until the worker's replaces it, so check, resume and cleanup never see an idle gap.
    note.update(started=now_utc(), pid=str(os.getpid()), status="starting", timeout_seconds=str(timeout))
    write_note(layout, note)
    worker_started = False

    def started(pid: int) -> None:
        nonlocal worker_started
        worker_started = True
        if on_start is not None:
            on_start(pid)
        note.update(pid=str(pid), status="running")
        write_note(layout, note)

    started_at = time.monotonic()
    try:
        # Once the worker starts, an old message must never pass as this run's answer.
        for name in dict.fromkeys(("last.md", "result.json", stdout_path.name)):
            prepare_output(task_file(task, name))
        prepare_output(log_path, append=append)
        log_offset = log_path.stat().st_size if append and log_path.exists() else 0
        returncode, timed_out = run_watched(
            command,
            layout.worktree,
            stdin_path,
            stdout_path,
            log_path,
            timeout,
            started,
            log_mode,
        )
    except OSError as exc:
        if not worker_started:
            for name, data in previous.items():
                atomic_write(task, name, data)
        note.update(pid="", status="failed")
        with contextlib.suppress(OSError):
            write_note(layout, note)
        raise RunnerError(f"could not {'run' if worker_started else 'start'} {worker}: {exc}") from exc
    if worker == "claude":
        line = claude_result_line(read_text(stdout_path))
        if line is not None:
            atomic_write(task, "result.json", line + "\n")
    metrics = read_metrics(worker, task, round(time.monotonic() - started_at, 1))
    result = read_result(worker, task)
    with open(log_path, "rb") as handle:  # only this invocation's stderr, not an earlier run's denial
        handle.seek(log_offset)
        log = handle.read().decode("utf-8", errors="replace")
    status = classify(returncode, timed_out, result, log, worker)
    if result["session_id"]:
        note["session_id"] = check_token(str(result["session_id"]), "session id from worker output")
    note["status"] = status
    summary = compact_metrics(metrics, worker)
    runs = [*note_runs(note), summary]
    note["metrics"] = note_json(summary)  # latest run only
    note["runs"] = note_json(runs)
    note.pop("last_check", None)  # a stale result must not pass as this run's; `check` records a new one
    note.pop("applied_fingerprint", None)
    try:
        write_note(layout, note)
    except OSError as exc:
        raise RunnerError(
            f"{worker} status={status}; could not save run note; "
            f"final_message_path={final_message_path(worker, task)}: {exc}"
        ) from exc
    return {
        "status": status,
        "exit_code": returncode,
        "metrics": metrics,
        "runs": runs,
        "worker": worker,
        "access": note["access"],
        "slug": layout.slug,
        "session_id": note.get("session_id") or None,
        "worktree": str(layout.worktree),
        "branch": layout.branch,
        "final_message_path": str(final_message_path(worker, task)),
        "worker_log_path": str(log_path),
        **({"denied_actions": result["denied"]} if result["denied"] else {}),
        **handoff_fields(str(result["message"])),
    }


def require_idle(layout: Layout, note: dict[str, str]) -> None:
    if pid_alive(note.get("pid", "")):
        raise RunnerError(f"a worker or check for {layout.slug} is still running (pid {note['pid']})")


def cmd_check(args: argparse.Namespace) -> dict[str, object]:
    """Run the finished-work check once in the worktree, only when the caller asks after reviewing the diff.

    The worker may have edited the check's own files, so this never runs on its own after start or resume.
    """
    repo = require_repo_root(args.repo_root)
    layout = Layout(repo, args.slug)
    if args.timeout_seconds <= 0:
        raise RunnerError("--timeout-seconds must be greater than zero")
    note, task = load_note(layout)
    raw = args.check_cmd if args.check_cmd is not None else note.get("check_cmd")
    if not raw:
        raise RunnerError("no check command: pass --check-cmd, or record one with start --check-cmd")
    command = check_check_cmd(raw)  # also guards a hand-edited run note
    require_registered_worktree(layout)
    log_path = task_file(task, "check.log")
    with delegation_lock(layout):
        note, _ = load_note(layout)
        require_idle(layout, note)
        prev_status = note.get("status", "")
        note.update(pid=str(os.getpid()), status="checking")
        write_note(layout, note)

    check, log_bytes = None, b""
    try:
        prepare_output(log_path)
        exit_code, timed_out = run_watched(
            ["/bin/sh", "-c", command], layout.worktree, None, log_path, None, args.timeout_seconds
        )
        check = {"passed": exit_code == 0 and not timed_out, "exit_code": exit_code, "timed_out": timed_out}
        if not check["passed"]:
            # Read before the reservation drops, so a concurrent check cannot replace the log first.
            # Bytes, not read_text: universal newlines would split `\r` overwrites and shift line numbers.
            log_bytes = log_path.read_bytes() if log_path.is_file() else b""
    finally:
        with delegation_lock(layout):
            note.update(pid="", status=prev_status)
            if check:
                note["last_check"] = note_json(check)
            else:
                note.pop("last_check", None)
            write_note(layout, note)
    status = "ok" if check["passed"] else "timeout" if check["timed_out"] else "failed"
    result = {"command": command, **check, "log_path": str(log_path)}
    if not check["passed"]:
        result["failure_excerpt"] = distill_log(log_bytes.decode("utf-8", errors="replace"), str(log_path))
    return {"status": status, "slug": layout.slug, "check": result}


# Check-log distiller: a bounded excerpt of a failed check, pointing at exact lines of the untouched log.
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
ZERO_RESULT = re.compile(r"\b0 (?:errors?|failed|failures?)\b|\b(?:errors?|failed|failures?):\s*0\b", re.I)
ERROR_LINE = re.compile(
    r"\b(?:errors?|failed|failures?|fail|fatal|panic(?:ked)?|assert\w*|exceptions?|traceback)\b|^E\s|[✕✗×]", re.I
)
ERROR_NAME = re.compile(r"\w(?:Error|Exception)\b")
TEST_HEADER = re.compile(r"^_{3,} .+ _{3,}$|^\s*●|^-{4} .+ -{4}$|^\s*FAIL(?:ED)?\b")
# Jest, Vitest and Node assertion values and stack frames such as `at fn (src/a.test.js:5:23)`.
JS_ASSERTION = re.compile(r"^\s*(?:Expected|Received|Actual)\b[^:]*:|^\s*expect\(|^\s+at .*:\d+:\d+\)?\s*$")
SUMMARY_LINE = re.compile(
    r"^=+ .* =+$|^\s*(?:Tests|Test Suites|Snapshots|Time):|^test result:|\b\d+ (?:passed|failed|errors?|failures?)\b"
    r"|^Found \d+ errors?",
    re.I,
)
TRACEBACK_START = "Traceback (most recent call last):"
TRACEBACK_CHAIN = ("During handling of the above exception", "The above exception was the direct cause")
WARNING_LINE = re.compile(r"warn", re.I)
EXCERPT_PASS_LINES, EXCERPT_PASS_CHARS = 80, 4000
EXCERPT_MAX_LINES, EXCERPT_MAX_CHARS = 100, 8000
EXCERPT_CONTEXT, EXCERPT_LINE_CHARS, EXCERPT_HEAD, EXCERPT_TAIL = 2, 400, 20, 40


def normalize_log(text: str) -> list[str]:
    """Lines without ANSI codes, each reduced to its last `\\r` overwrite; numbering matches the file."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [ANSI.sub("", line).rstrip("\r").rsplit("\r", 1)[-1] for line in lines]


def traceback_spans(lines: list[str]) -> set[int]:
    """Every line of each Python traceback, chained ones and the blank lines joining them included."""
    keep, i, n = set(), 0, len(lines)
    while i < n:
        if not lines[i].lstrip().startswith(TRACEBACK_START):
            i += 1
            continue
        start = i
        i += 1
        while i < n:
            stripped = lines[i].strip()
            if stripped.startswith((TRACEBACK_START, *TRACEBACK_CHAIN)) or (stripped and lines[i][:1] in " \t"):
                i += 1
                continue
            i += bool(stripped)  # the exception line closes this traceback ...
            j = i
            while j < n and not lines[j].strip():
                j += 1
            if j < n and lines[j].strip().startswith((TRACEBACK_START, *TRACEBACK_CHAIN)):
                i = j  # ... unless blank lines lead to a chained one
                continue
            break
        keep.update(range(start, i))
    return keep


def warning_key(line: str) -> str:
    cut = min((i for i in (line.find(":"), line.find("=")) if i >= 0), default=-1)
    return line[cut + 1:].strip()


def render_excerpt(lines: list[str], keep: list[int]) -> list[tuple[int, int, str | None]]:
    """(first, last, text) entries; text None is an omitted span of 0-indexed lines first..last."""
    entries: list[tuple[int, int, str | None]] = []
    previous = -1
    for index in keep + [len(lines)]:
        if index > previous + 1:
            entries.append((previous + 1, index - 1, None))
        if index < len(lines):
            line = lines[index]
            entries.append((index, index, line if len(line) <= EXCERPT_LINE_CHARS else line[:EXCERPT_LINE_CHARS] + " [...]"))
        previous = index
    return entries


def entry_text(entry: tuple[int, int, str | None], log_path: str) -> str:
    first, last, text = entry
    if text is not None:
        return text
    return f"[{last - first + 1} lines omitted; read {log_path}:L{first + 1}-L{last + 1}]"


def cap_entries(entries: list[tuple[int, int, str | None]], log_path: str) -> list[tuple[int, int, str | None]]:
    """Head and tail entries within the excerpt caps, the middle folded into one pointer."""
    def size(chosen: list) -> tuple[int, int]:
        return len(chosen), sum(len(entry_text(e, log_path)) + 1 for e in chosen)

    lines, chars = size(entries)
    if lines <= EXCERPT_MAX_LINES and chars <= EXCERPT_MAX_CHARS:
        return entries
    # Room for the middle pointer at its widest: every count and line number as long as the last line's.
    last_line = entries[-1][1] + 1
    reserve = len(entry_text((last_line - 1, last_line - 1, None), log_path)) + len(str(last_line))
    head, tail, used_lines, used_chars = 0, 0, 1, reserve
    while head + tail < len(entries):
        entry = entries[-1 - tail] if tail <= head else entries[head]
        cost = len(entry_text(entry, log_path)) + 1
        if used_lines + 1 > EXCERPT_MAX_LINES or used_chars + cost > EXCERPT_MAX_CHARS:
            break
        used_lines, used_chars = used_lines + 1, used_chars + cost
        if tail <= head:
            tail += 1
        else:
            head += 1
    first_part, last_part = entries[:head], entries[len(entries) - tail:]
    first = entries[head][0]
    last = entries[len(entries) - tail - 1][1]
    if first_part and first_part[-1][2] is None:
        first = first_part.pop()[0]
    if last_part and last_part[0][2] is None:
        last = last_part.pop(0)[1]
    return first_part + [(first, last, None)] + last_part


def distill_log(text: str, log_path: str) -> str:
    """A bounded excerpt of a failed check log; the log itself is never changed."""
    lines = normalize_log(text)
    normalized = "\n".join(lines)
    fits = len(lines) <= EXCERPT_MAX_LINES and len(normalized) <= EXCERPT_MAX_CHARS
    if fits and (len(lines) <= EXCERPT_PASS_LINES or len(normalized) <= EXCERPT_PASS_CHARS):
        return normalized
    anchors, keep, repeats, seen_warnings = set(), set(), set(), set()
    for index, line in enumerate(lines):
        scrubbed = ZERO_RESULT.sub("", line)
        if (ERROR_LINE.search(scrubbed) or ERROR_NAME.search(scrubbed) or TEST_HEADER.search(line)
                or JS_ASSERTION.search(line)):
            anchors.add(index)
        elif WARNING_LINE.search(line):
            # ponytail: exact-suffix dedupe only; near-duplicate warnings stay, erring toward detail
            key = warning_key(line)
            (repeats if key in seen_warnings else keep).add(index)
            seen_warnings.add(key)
        elif SUMMARY_LINE.search(scrubbed):
            keep.add(index)
    anchors |= traceback_spans(lines)
    if anchors:
        for index in anchors:
            keep.update(range(max(0, index - EXCERPT_CONTEXT), min(len(lines), index + EXCERPT_CONTEXT + 1)))
        keep -= repeats - anchors  # a repeated warning run folds into one pointer with its line count
    else:
        keep = set(range(min(EXCERPT_HEAD, len(lines)))) | set(range(max(0, len(lines) - EXCERPT_TAIL), len(lines)))
    entries = cap_entries(render_excerpt(lines, sorted(keep)), log_path)
    excerpt = "\n".join(entry_text(entry, log_path) for entry in entries)
    return normalized if fits and len(excerpt) >= len(normalized) else excerpt


def read_input(path: Path, label: str) -> str:
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise RunnerError(f"{label} is empty: {path}")
    return text


def build_runtime_prompt(body: str, *, worker: str, full_access: bool, timeout_seconds: int) -> str:
    """Append the runtime time limit and, for restricted Claude, a concise tool-usage hint."""
    lines = [
        body.rstrip("\n"),
        "",
        f"Time limit: {timeout_seconds}s (the runner stops the process when this limit expires).",
    ]
    if worker == "claude" and not full_access:
        lines.append(CLAUDE_RESTRICTED_HINT)
    return "\n".join(lines) + "\n"


def build_fresh_resume_prompt(
    task: Path,
    fix: str,
    *,
    allowed_paths: list[str],
    worker: str,
    full_access: bool,
    timeout_seconds: int,
) -> str:
    """Provide the original brief, allowed paths and fix on stdin so a fresh restricted session needs no outside reads."""
    parts = []
    brief = read_text(task_file(task, "brief.md")).strip()
    if brief:
        parts.append("## Original Brief\n\n" + brief)
    if allowed_paths:
        parts.append("## Allowed Paths\n\n" + "\n".join(f"- `{pattern}`" for pattern in allowed_paths))
    parts.append("## Correction / Continuation\n\n" + fix.strip())
    return build_runtime_prompt("\n\n".join(parts), worker=worker, full_access=full_access, timeout_seconds=timeout_seconds)


def cmd_start(args: argparse.Namespace) -> dict[str, object]:
    repo = require_repo_root(args.repo_root)
    layout = Layout(repo, args.slug)
    if args.timeout_seconds <= 0:
        raise RunnerError("--timeout-seconds must be greater than zero")
    allow_tools = allow_list(args.worker, args.allow_preset, args.allow_tool)
    allowed_paths = normalize_allowed_paths(args.allowed_path)
    check_cmd = check_check_cmd(args.check_cmd) if args.check_cmd is not None else ""
    task = check_task_dir(args.task_dir, repo)
    brief_file = args.brief_file or task / "brief.md"
    brief = read_input(brief_file, "brief")
    # Only the worker sees the limit and restricted-mode hint; brief.md and the review bundle keep the clean brief.
    runtime_brief = build_runtime_prompt(
        brief,
        worker=args.worker,
        full_access=args.full_access,
        timeout_seconds=args.timeout_seconds,
    )
    binary = resolve_binary(args.worker, args.binary)
    # Validate every flag before touching the repository.
    command = build_command(
        args.worker,
        binary,
        full_access=args.full_access,
        task=task,
        timeout_seconds=args.timeout_seconds,
        prompt=runtime_brief,
        allow_tools=allow_tools,
        model=args.model,
        effort=args.effort,
        max_budget_usd=args.max_budget_usd,
    )
    if git(repo, "check-ignore", "-q", ".delegate-code/x", check=False).returncode != 0:
        raise RunnerError(".delegate-code/ is not ignored by Git; add it to .git/info/exclude or .gitignore with the user's approval")
    for name in dict.fromkeys((stdout_name(args.worker), "worker.log", "last.md", "result.json")):
        check_output_path(task_file(task, name))
    with start_lock(layout):
        if layout.note.exists() or layout.note.is_symlink():
            raise RunnerError(f"run note already exists: {layout.note}")
        require_no_scope_overlap(layout, allowed_paths)
        if args.existing_worktree:
            # The caller created the worktree in step 4 and ran the baseline check in it.
            require_registered_worktree(layout)
        else:
            if os.path.lexists(layout.worktree):
                raise RunnerError(f"{layout.worktree} already exists; pass --existing-worktree to use a fresh worktree you created")
            if layout.branch_exists():
                raise RunnerError(f"branch {layout.branch} already exists")
        brief_path = task_file(task, "brief.md")
        if brief_file.resolve() != brief_path:
            atomic_write(task, "brief.md", brief)
        if not args.existing_worktree:
            git(repo, "worktree", "add", "-b", layout.branch, str(layout.worktree), "HEAD")
        base_commit = git(layout.worktree, "rev-parse", "HEAD").stdout.strip()
        if not FINGERPRINT.fullmatch(base_commit):
            raise RunnerError(f"invalid starting commit SHA: {base_commit!r}")
        note = {
            "base_commit": base_commit,
            "worker": args.worker,
            "task": str(task),
            "access": "full" if args.full_access else "restricted",
            "session_id": "",
            "model": args.model or "",
            "effort": args.effort or "",
            "allow_tools": json.dumps(allow_tools),
            "allowed_paths": json.dumps(allowed_paths),
            "max_budget_usd": "" if args.max_budget_usd is None else f"{args.max_budget_usd:g}",
            "check_cmd": check_cmd,
            "resumes": "0",
            "timeout_resumes": "0",
        }
        stdin_path = None if args.worker == "agy" else atomic_write(task, "runtime-brief.md", runtime_brief)
        # Reserve scope with the runner's live pid before another start can inspect the notes.
        note.update(started=now_utc(), pid=str(os.getpid()), status="starting", timeout_seconds=str(args.timeout_seconds))
        write_note(layout, note)
    worker_started = False

    def started(pid: int) -> None:
        nonlocal worker_started
        worker_started = True

    try:
        return execute(layout, note, command, stdin_path, args.timeout_seconds, "wb", started)
    except BaseException:
        if not worker_started:
            with start_lock(layout):
                current = read_note(layout) or {}
                if current == note or (current.get("status") == "starting" and current.get("pid") == str(os.getpid())):
                    layout.note.unlink(missing_ok=True)
        raise


def load_note(layout: Layout) -> tuple[dict[str, str], Path]:
    note = read_note(layout)
    if note is None:
        raise RunnerError(f"run note missing: {layout.note}")
    if note.get("worker") not in WORKERS or note.get("access") not in ("restricted", "full") or not note.get("task"):
        raise RunnerError(f"run note is incomplete or invalid: {layout.note}")
    return note, check_task_dir(Path(note["task"]), layout.repo)


def require_resume_slot(note: dict[str, str]) -> str:
    """Return which resume counter to spend: timeout_resumes after a timeout, otherwise resumes."""
    resumes = note.get("resumes") or "0"  # a legacy note has no count yet
    if not whole(resumes):
        raise RunnerError(f"run note resumes is not a whole number: {resumes!r}")
    timeout_resumes = note.get("timeout_resumes") or "0"
    if not whole(timeout_resumes):
        raise RunnerError(f"run note timeout_resumes is not a whole number: {timeout_resumes!r}")
    if note.get("status") == "timeout":
        if int(timeout_resumes) >= 1:
            raise RunnerError(
                "at most one timeout continuation resume is allowed per delegation, and it was already sent; "
                "stop and report what is left to the user"
            )
        return "timeout_resumes"
    if int(resumes) >= 1:
        raise RunnerError(
            "at most one correction resume is allowed per delegation, and it was already sent; "
            "stop and report what is left to the user"
        )
    return "resumes"


def cmd_resume(args: argparse.Namespace) -> dict[str, object]:
    repo = require_repo_root(args.repo_root)
    layout = Layout(repo, args.slug)
    if args.timeout_seconds <= 0:
        raise RunnerError("--timeout-seconds must be greater than zero")
    note, task = load_note(layout)
    require_resume_slot(note)
    # --fresh starts a new session in the same worktree instead of replaying the old history.
    session = None if args.fresh else note.get("session_id")
    if not args.fresh:
        if not session:
            raise RunnerError(f"run note has no session_id to resume: {layout.note}")
        check_token(session, "session id in run note")
    require_registered_worktree(layout)
    if note.get("max_budget_usd") and args.max_budget_usd is None:
        raise RunnerError(
            f"this task was started with --max-budget-usd {note['max_budget_usd']}; "
            "pass --max-budget-usd with the remaining budget for the correction"
        )
    require_idle(layout, note)
    fix = read_input(args.fix_file, "--fix-file")
    try:
        stored = json.loads(note.get("allow_tools") or "[]")
    except ValueError as exc:
        raise RunnerError("run note allow_tools is not valid JSON") from exc
    if not isinstance(stored, list) or not all(isinstance(entry, str) for entry in stored):
        raise RunnerError("run note allow_tools is not a list of strings")
    allow_tools = allow_list(note["worker"], args.allow_preset, stored, args.allow_tool)
    allowed_paths = note_allowed_paths(note)
    model = args.model or note.get("model") or None
    effort = args.effort or note.get("effort") or None
    prompt = (
        build_fresh_resume_prompt(
            task,
            fix,
            allowed_paths=allowed_paths,
            worker=note["worker"],
            full_access=note["access"] == "full",
            timeout_seconds=args.timeout_seconds,
        )
        if args.fresh
        else fix
    )
    command = build_command(
        note["worker"],
        resolve_binary(note["worker"], args.binary),
        full_access=note["access"] == "full",
        task=task,
        timeout_seconds=args.timeout_seconds,
        prompt=prompt,
        allow_tools=allow_tools,
        model=model,
        effort=effort,
        max_budget_usd=args.max_budget_usd,
        resume_id=session,
    )
    # Re-read under the lock so two overlapping resumes cannot both pass the cap.
    with delegation_lock(layout):
        note, task = load_note(layout)
        slot = require_resume_slot(note)
        require_idle(layout, note)
        # Validate output paths before spending the resume slot.
        outputs = ["last.md", "result.json", stdout_name(note["worker"])]
        if args.fresh and note["worker"] != "agy":
            outputs.append("runtime-fix.md")
        for name in dict.fromkeys(outputs):
            check_output_path(task_file(task, name))
        prepare_output(task_file(task, "worker.log"), append=True)
        stdin_path = (
            None
            if note["worker"] == "agy"
            else (atomic_write(task, "runtime-fix.md", prompt) if args.fresh else args.fix_file.resolve())
        )
        note.update(model=model or "", effort=effort or "", allow_tools=json.dumps(allow_tools))
        note[slot] = "1"
        note.pop("applied_fingerprint", None)
        if args.max_budget_usd is not None:
            note["max_budget_usd"] = f"{args.max_budget_usd:g}"
        if args.fresh:
            note["session_id"] = ""  # a fresh run that returns no id must not report the old one
        note.update(pid=str(os.getpid()), status="starting")
        write_note(layout, note)
    return execute(layout, note, command, stdin_path, args.timeout_seconds, "ab")


# ---------------------------------------------------------------- status


def pid_alive(pid: str) -> bool:
    if not whole(pid) or int(pid) <= 0:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def codex_event_summary(event: dict) -> str:
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    changes = item.get("changes") if isinstance(item.get("changes"), list) else []
    return str(
        item.get("command")
        or ", ".join(str(c.get("path")) for c in changes if isinstance(c, dict))
        or str(item.get("text") or "")[:160]
        or item.get("type")
        or ""
    )


def claude_event_summary(event: dict) -> str:
    """The last tool call (with its file, command or pattern) or text in a Claude stream event."""
    message = event.get("message") if isinstance(event.get("message"), dict) else {}
    content = message.get("content") if isinstance(message.get("content"), list) else []
    for item in reversed(content):
        if not isinstance(item, dict):
            continue
        if item.get("type") == "tool_use":
            tool_input = item.get("input") if isinstance(item.get("input"), dict) else {}
            target = next((tool_input[k] for k in ("file_path", "command", "pattern") if tool_input.get(k)), "")
            return f"{item.get('name') or 'tool'}: {str(target)[:160]}".rstrip(": ")
        if item.get("type") == "text" and item.get("text"):
            return str(item["text"])[:160]
    return str(event.get("subtype") or "")


MUTATING_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
PAGINATION_PIPE = re.compile(r"\s*\|\s*(?:head|tail)\s+(?:-n\s*\d+|-\d+)\s*(?=['\"]?\s*$)")
BARE_INTEGER = re.compile(r"(?<![\w./])\d+(?![\w./])")  # counts and flags, never path segments
LOOP_MIN_COUNT = 3


def canonical_shell(command: str) -> str:
    """A shell command without trailing head/tail pagination and with bare integers collapsed."""
    previous = None
    while previous != command:
        previous, command = command, PAGINATION_PIPE.sub("", command)
    return BARE_INTEGER.sub("N", command.strip())


def tool_call_key(name: str, tool_input: dict) -> tuple[tuple, str]:
    """(canonical key, sample) of one tool call, for counting repeats."""
    if name == "Bash":
        command = str(tool_input.get("command") or "")
        return (name, canonical_shell(command)), command
    if name in ("Grep", "Glob"):
        pattern, path = str(tool_input.get("pattern") or ""), str(tool_input.get("path") or "")
        return (name, pattern, path), f"{pattern} in {path}" if path else pattern
    if name == "Read":
        path = str(tool_input.get("file_path") or "")
        return (name, path), path
    return (name, json.dumps(tool_input, sort_keys=True)), json.dumps(tool_input, sort_keys=True)


class LoopCounter:
    """Repeats of one canonical tool call since the last file change; an edit-test-fix cycle never counts."""

    def __init__(self) -> None:
        self.active: dict[tuple, int] = {}
        self.samples: dict[tuple, str] = {}  # the first call of each key in the current streak
        self.found: dict[tuple, tuple[str, str, int]] = {}

    def mutation(self) -> None:
        self.active.clear()
        self.samples.clear()

    def call(self, tool: str, key: tuple, sample: str) -> None:
        count = self.active.get(key, 0) + 1
        self.active[key] = count
        self.samples.setdefault(key, sample[:160])
        if count >= LOOP_MIN_COUNT and count > self.found.get(key, ("", "", 0))[2]:
            self.found[key] = (tool, self.samples[key], count)

    def report(self) -> list[dict[str, object]]:
        rows = sorted(self.found.values(), key=lambda row: (-row[2], row[0], row[1]))
        return [{"tool": tool, "sample": sample, "count": count} for tool, sample, count in rows]


def stream_progress(
    worker: str, events_path: Path, loops: list[dict[str, object]] | None = None
) -> tuple[int, dict[str, str] | None]:
    """Steps so far and the latest summarized event of a Codex or Claude stream.

    A step is a Codex `item.completed` event or one Claude assistant message. Only lines that can
    be such events are parsed, so a long tool_result line neither costs a parse nor hides the
    event before it. A `loops` list, when given, receives repeated tool calls observed in the same pass.
    """
    marker = b'"assistant"' if worker == "claude" else b'"item.'
    steps, messages, last = 0, set(), None
    counter, tool_ids = LoopCounter(), set()
    try:
        handle = open(events_path, "rb")
    except FileNotFoundError:
        return 0, None
    with handle:
        for raw in handle:
            if marker not in raw:
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if worker == "claude" and kind == "assistant":
                message = event.get("message") if isinstance(event.get("message"), dict) else {}
                # Claude streams each content block of one message as its own event with the same id.
                message_id = message.get("id")
                if not message_id or message_id not in messages:
                    steps += 1
                    if message_id:
                        messages.add(message_id)
                summary = claude_event_summary(event)
                content = message.get("content") if isinstance(message.get("content"), list) else []
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    block_id = block.get("id")
                    if block_id:
                        if block_id in tool_ids:
                            continue  # the same block streamed again
                        tool_ids.add(block_id)
                    name = str(block.get("name") or "tool")
                    if name in MUTATING_TOOLS:
                        counter.mutation()
                    else:
                        tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                        counter.call(name, *tool_call_key(name, tool_input))
            elif worker == "codex" and isinstance(kind, str) and kind.startswith("item."):
                steps += kind == "item.completed"
                summary = codex_event_summary(event)
                item = event.get("item") if isinstance(event.get("item"), dict) else {}
                if item.get("type") == "file_change":
                    counter.mutation()
                elif kind == "item.completed" and isinstance(item.get("command"), str):
                    counter.call("command", ("command", canonical_shell(item["command"])), item["command"])
            else:
                continue
            if summary:
                last = {"type": str(kind), "summary": summary}
    if loops is not None:
        loops.extend(counter.report())
    return steps, last


def inspect(layout: Layout) -> dict[str, object]:
    """Read-only state of one delegation: running, finished, abandoned or unknown."""
    note = read_note(layout)
    worktree_exists = layout.worktree.is_dir()
    try:
        require_registered_worktree(layout)
        registered = True
    except RunnerError:
        registered = False
    entry: dict[str, object] = {
        "slug": layout.slug,
        "worktree_exists": worktree_exists,
        "registered_worktree": registered,
        "note": note is not None,
    }
    if registered:
        changed = git(
            layout.worktree, "--no-optional-locks", "diff", "--no-ext-diff", "--no-textconv",
            "--no-renames", "--name-only", "-z", "HEAD", text=False, check=False,
        ).stdout
        untracked = git(
            layout.worktree, "--no-optional-locks", "ls-files", "--others", "--exclude-standard", "-z", text=False, check=False,
        ).stdout
        paths = sorted({os.fsdecode(path) for path in (changed + untracked).split(b"\0") if path})
        entry["changed_files"] = paths
        touched_checks = sorted(path for path in paths if is_check_or_rules_file(path))
        if touched_checks:
            entry["touched_check_files"] = touched_checks
    try:
        patterns = note_allowed_paths(note or {})
    except RunnerError:
        patterns = []
    if patterns:
        entry["allowed_paths"] = patterns
        entry["out_of_scope_files"] = sorted(path for path in entry.get("changed_files", []) if not path_matches_allowed(path, patterns))
    if note is None:
        entry["state"] = "unknown"
        return entry
    worker = note.get("worker", "")
    entry.update(worker=worker, run_status=note.get("status") or None, session_id=note.get("session_id") or None)
    elapsed = None
    try:
        started = datetime.strptime(note.get("started", ""), TIME_FORMAT).replace(tzinfo=UTC)
        elapsed = int((datetime.now(UTC) - started).total_seconds())
    except ValueError:
        pass
    entry["elapsed_seconds"] = elapsed
    try:
        metrics = json.loads(note.get("metrics") or "null")
    except ValueError:
        metrics = None
    if isinstance(metrics, dict):
        entry["metrics"] = metrics
    runs = note_runs(note)
    if runs:
        entry["runs"] = runs
    try:
        last_check = json.loads(note.get("last_check") or "null")
    except ValueError:
        last_check = None
    if isinstance(last_check, dict):
        entry["last_check"] = last_check
    has_final = False
    if worker in WORKERS and note.get("task"):
        try:
            task = Path(note["task"]).resolve()
            final = final_message_path(worker, task)
            has_final = final.is_file() and final.stat().st_size > 0
            if worker in ("codex", "claude"):
                loops: list[dict[str, object]] = []
                entry["steps"], entry["last_event"] = stream_progress(worker, task_file(task, "events.jsonl"), loops)
                if loops:
                    entry["loops"] = loops
        except (RunnerError, OSError):
            pass
    timeout = int(note["timeout_seconds"]) if whole(note.get("timeout_seconds", "")) else DEFAULT_TIMEOUT_SECONDS
    if pid_alive(note.get("pid", "")):
        state = "running"
    elif has_final or FINGERPRINT.fullmatch(note.get("applied_fingerprint", "")):
        state = "finished"
    elif elapsed is not None and elapsed > timeout:
        state = "abandoned"
    else:
        state = "unknown"
    entry["state"] = state
    return entry


def cmd_status(args: argparse.Namespace) -> dict[str, object]:
    repo = require_repo_root(args.repo_root)
    base = inside(repo / ".delegate-code", repo)
    if args.slug:
        slugs = [check_slug(args.slug)]
    else:
        names = set()
        if base.is_dir():
            for child in base.iterdir():
                if child.name.endswith(".run") and child.is_file():
                    names.add(child.name[:-4])
                elif child.is_dir() and not child.name.endswith(".review"):
                    names.add(child.name)
        slugs = sorted(name for name in names if SLUG.fullmatch(name) and ".." not in name)
    return {"status": "ok", "delegations": [inspect(Layout(repo, slug)) for slug in slugs]}


# ---------------------------------------------------------------- bundle / apply / cleanup


def fingerprint(layout: Layout) -> str:
    """Tree hash of the whole worktree, untracked files included, without touching its index."""
    # Verified first, so `git add -A` can never run in the main checkout.
    require_registered_worktree(layout)
    index = git(layout.worktree, "rev-parse", "--path-format=absolute", "--git-path", "index").stdout.strip()
    with tempfile.TemporaryDirectory(prefix="delegate-code-index.") as scratch:
        # A copy keeps the stat cache, so unchanged files are not rehashed.
        scratch_index = Path(scratch) / "index"
        if Path(index).is_file():
            shutil.copyfile(index, scratch_index)
        env = {"GIT_INDEX_FILE": str(scratch_index)}
        git(layout.worktree, "add", "-A", env=env)
        return git(layout.worktree, "write-tree", env=env).stdout.strip()


def resolve_base_commit(layout: Layout, note: dict[str, str]) -> str:
    """Bind new runs to their starting commit; legacy notes retain the HEAD base."""
    if "base_commit" not in note:
        return "HEAD"
    base = note["base_commit"]
    if not FINGERPRINT.fullmatch(base):
        raise RunnerError(f"invalid base_commit in run note: {base!r}; expected a full commit SHA")
    head = git(layout.worktree, "rev-parse", "HEAD").stdout.strip()
    if head != base:
        raise RunnerError(
            f"worktree HEAD moved since start; base_commit {base}, current HEAD {head}. Main checkout not modified"
        )
    return base


def tree_patch(layout: Layout, tree: str, base: str = "HEAD") -> bytes:
    """Patch from immutable objects: later index edits cannot change what the hash covers."""
    return git(layout.worktree, "diff", "--no-ext-diff", "--no-textconv", "--binary", base, tree, text=False).stdout


def tree_files(layout: Layout, tree: str, base: str = "HEAD") -> list[str]:
    return [os.fsdecode(path) for path in git(
        layout.worktree, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", base, tree, text=False,
    ).stdout.split(b"\0") if path]


def diff_stats(layout: Layout, tree: str, base: str = "HEAD") -> dict[str, object]:
    """Per-file line counts of the bundled diff; binary files have no line counts."""
    # Bytes: text mode would turn `\r` in a path into `\n` and fail on non-UTF-8 names.
    # Default rename detection, as tree_patch and tree_files use.
    fields = iter(git(layout.worktree, "diff", "--no-ext-diff", "--no-textconv", "--numstat", "-z", base, tree, text=False).stdout.split(b"\0"))
    files = []
    for record in fields:
        if not record:
            continue
        added, deleted, path = record.decode("utf-8", errors="replace").split("\t", 2)
        if not path:  # a rename: `added\tdeleted\t\0old\0new\0`, reported under the new path
            next(fields)
            path = next(fields).decode("utf-8", errors="replace")
        binary = added == "-" and deleted == "-"
        files.append({
            "path": path,
            "insertions": None if binary else int(added),
            "deletions": None if binary else int(deleted),
            "binary": binary,
        })
    files.sort(key=lambda entry: entry["path"])
    return {
        "files": files,
        "totals": {
            "files": len(files),
            "insertions": sum(entry["insertions"] or 0 for entry in files),
            "deletions": sum(entry["deletions"] or 0 for entry in files),
            "binary_files": sum(entry["binary"] for entry in files),
        },
    }


def is_rules_file(path: str) -> bool:
    rule = PurePosixPath(path)
    return (
        rule.name in ("AGENTS.md", "CLAUDE.md")
        or rule in (PurePosixPath(".cursorrules"), PurePosixPath(".github/copilot-instructions.md"))
        or any(parent.name == "rules" and parent.parent.name == ".cursor" for parent in rule.parents)
    )


def is_check_or_rules_file(path: str) -> bool:
    file = PurePosixPath(path)
    return (
        is_rules_file(path)
        or file.name in (
            "Makefile", "GNUmakefile", "pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini",
            "package.json", "Cargo.toml", "go.mod", "conftest.py",
        )
        or any(part in ("tests", "test") for part in file.parts[:-1])
        or any(fnmatch.fnmatchcase(file.name, pattern) for pattern in ("test_*.py", "*_test.py", "*.test.*", "*.spec.*"))
    )


def cmd_bundle(args: argparse.Namespace) -> dict[str, object]:
    repo = require_repo_root(args.repo_root)
    layout = Layout(repo, args.slug)
    note, task = load_note(layout)
    allowed_paths = note_allowed_paths(note)
    if args.task_dir and args.task_dir.expanduser().resolve() != task:
        raise RunnerError(f"--task-dir {args.task_dir} is not this delegation's task directory {task}")
    since = args.since_fingerprint
    delta_author = args.delta_author
    if delta_author and not since:
        raise RunnerError("--delta-author requires --since-fingerprint")
    if since and not (
        FINGERPRINT.fullmatch(since) and git(repo, "cat-file", "-t", since, check=False).stdout.strip() == "tree"
    ):
        raise RunnerError("--since-fingerprint must be a fingerprint returned by an earlier bundle")
    brief = read_text(args.brief_file) if args.brief_file else read_text(task_file(task, "brief.md"))
    if not brief.strip():
        raise RunnerError("brief is missing or empty; pass --brief-file")
    tree = fingerprint(layout)
    base_commit = resolve_base_commit(layout, note)
    diff = tree_patch(layout, tree, base_commit)
    if layout.review.is_symlink() or (layout.review.exists() and not layout.review.is_dir()):
        raise RunnerError(f"review path is not a plain directory: {layout.review}")
    layout.review.mkdir(exist_ok=True)
    review = inside(layout.review, layout.base)
    result = read_result(note["worker"], task)
    written = [
        atomic_write(review, "brief.md", brief),
        atomic_write(review, "final.md", str(result["message"])),
        atomic_write(review, "diff.patch", diff),
    ]
    changed_files = tree_files(layout, tree, base_commit)
    out_of_scope_files = sorted(path for path in changed_files if allowed_paths and not path_matches_allowed(path, allowed_paths))
    touched_check_files = sorted(path for path in changed_files if is_check_or_rules_file(path))
    rules_paths = [
        path.decode("utf-8") for path in git(
            layout.worktree, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z",
            base_commit, tree, text=False,
        ).stdout.split(b"\0") if path
    ]
    base_rules = review / "base-rules"
    if base_rules.is_symlink() or (base_rules.exists() and not base_rules.is_dir()):
        raise RunnerError(f"base-rules path is not a plain directory: {base_rules}")
    if base_rules.exists():
        shutil.rmtree(inside(base_rules, review))
    base_rules_files = []
    for path in sorted(rules_paths):
        if not is_rules_file(path):
            continue
        if git(layout.worktree, "cat-file", "-t", f"{base_commit}:{path}", check=False).stdout.strip() != "blob":
            continue
        original = git(layout.worktree, "show", f"{base_commit}:{path}", check=False, text=False)
        if original.returncode != 0:
            continue
        target = base_rules / path
        for component in (target, *target.parents):
            if component == review:
                break
            if component.is_symlink():
                raise RunnerError(f"base-rules path is a symlink: {component}")
        inside(target, base_rules)
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target.parent, target.name, original.stdout)
        base_rules_files.append(path)
    delta: dict[str, object] = {}
    if since:
        # Only what the correction changed, for a bounded review of the delta.
        written.append(
            atomic_write(review, "delta.patch", git(layout.worktree, "diff", "--no-ext-diff", "--no-textconv", "--binary", since, tree, text=False).stdout)
        )
        delta = {"delta_files": tree_files(layout, tree, since), **({"delta_author": delta_author} if delta_author else {})}
    else:
        (review / "delta.patch").unlink(missing_ok=True)  # a stale delta must not pass as this bundle's
    stats = diff_stats(layout, tree, base_commit)
    try:
        last_check = json.loads(note.get("last_check") or "null")
    except ValueError:
        last_check = None
    manifest = {
        "slug": layout.slug,
        "worker": note["worker"],
        "fingerprint": tree,
        "base_commit": base_commit,
        "since_fingerprint": since or None,
        "changed_files": changed_files,
        "diff_stats": stats,
        "allowed_paths": allowed_paths,
        "out_of_scope_files": out_of_scope_files,
        "touched_check_files": touched_check_files,
        "base_rules_files": base_rules_files,
        "last_check": last_check if isinstance(last_check, dict) else None,
        "bundle_files": sorted(path.name for path in written),
        **({"delta_author": delta_author} if delta_author else {}),
    }
    written.append(atomic_write(review, "manifest.json", json.dumps(manifest, indent=2, sort_keys=True) + "\n"))
    dirty = git(repo, "status", "--porcelain").stdout.strip() != ""
    return {
        "status": "ok",
        "slug": layout.slug,
        "fingerprint": tree,
        "review_dir": str(review),
        "changed_files": changed_files,
        "diff_stats": stats,
        "bundle_bytes": {path.name: path.stat().st_size for path in written},
        "main_checkout_dirty": dirty,
        **({"base_rules_files": base_rules_files} if base_rules_files else {}),
        **({"allowed_paths": allowed_paths, "out_of_scope_files": out_of_scope_files} if allowed_paths else {}),
        **({"touched_check_files": touched_check_files} if touched_check_files else {}),
        **delta,
    }


def cmd_apply(args: argparse.Namespace) -> dict[str, object]:
    if not args.confirm:
        raise RunnerError("apply changes the main checkout; rerun with --confirm after the user approves")
    if not FINGERPRINT.fullmatch(args.expected_fingerprint):
        raise RunnerError("--expected-fingerprint must be a git tree hash")
    repo = require_repo_root(args.repo_root)
    layout = Layout(repo, args.slug)
    actual = fingerprint(layout)
    note = read_note(layout) or {}
    base_commit = resolve_base_commit(layout, note)
    if actual != args.expected_fingerprint:
        raise RunnerError(
            f"fingerprint mismatch: expected {args.expected_fingerprint}, worktree is {actual}; "
            "review the new changes before applying. Main checkout not modified"
        )
    patch = tree_patch(layout, actual, base_commit)
    if not patch.strip():
        raise RunnerError("worktree has no changes to apply")
    git(repo, "apply", "--check", input=patch)
    git(repo, "apply", input=patch)
    with contextlib.suppress(OSError), delegation_lock(layout):
        current = read_note(layout)
        if not layout.note.is_symlink() and layout.note.is_file() and current is not None:
            current["applied_fingerprint"] = actual
            write_note(layout, current)
    return {"status": "applied", "slug": layout.slug, "fingerprint": actual, "changed_files": tree_files(layout, actual, base_commit)}


def cmd_cleanup(args: argparse.Namespace) -> dict[str, object]:
    if not args.confirm:
        raise RunnerError("cleanup removes the worktree and branch; rerun with --confirm after the user approves")
    repo = require_repo_root(args.repo_root)
    layout = Layout(repo, args.slug)
    lock = delegation_lock(layout) if layout.base.is_dir() else contextlib.nullcontext()
    with lock:
        state = inspect(layout)["state"]
        if state not in ("finished", "abandoned"):
            raise RunnerError(f"refusing to clean up {layout.slug}: state is {state}")
        removed = []
        if os.path.lexists(layout.worktree):
            require_registered_worktree(layout)
            git(repo, "worktree", "remove", "--force", str(layout.worktree))
            removed.append(str(layout.worktree))
        for path in (layout.note, layout.base / f"{layout.slug}.lock"):
            if path.is_file() or path.is_symlink():
                path.unlink()
                removed.append(str(path))
        if layout.review.is_symlink():
            layout.review.unlink()
            removed.append(str(layout.review))
        elif layout.review.is_dir():
            shutil.rmtree(inside(layout.review, layout.base))
            removed.append(str(layout.review))
        if layout.branch_exists():
            git(repo, "branch", "-D", layout.branch)
            removed.append(layout.branch)
    return {"status": "cleaned", "slug": layout.slug, "previous_state": state, "removed": removed}


# ---------------------------------------------------------------- CLI


class JsonArgumentParser(argparse.ArgumentParser):
    """Route invalid arguments through the JSON error reply instead of argparse's exit."""

    def error(self, message: str):
        raise RunnerError(message)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = JsonArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser, slug_required: bool = True) -> None:
        p.add_argument("--slug", required=slug_required)
        p.add_argument("--repo-root", type=Path, default=Path.cwd())

    def worker_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--allow-tool", action="append", default=[], help="restricted-mode Claude --allowedTools entry or agy program")
        p.add_argument(
            "--allow-preset",
            choices=tuple(ALLOW_PRESETS),
            help="add read-only inspection commands (ls, wc, head, grep, rg; git status/diff/log/show for claude)",
        )
        p.add_argument("--model")
        p.add_argument("--effort", choices=EFFORT_LEVELS)
        p.add_argument("--max-budget-usd", type=float, help="claude only")
        p.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)
        p.add_argument("--binary", help="explicit worker binary path (default: resolved on PATH)")

    start = sub.add_parser("start", help="create the worktree and run the worker")
    common(start)
    start.add_argument("--worker", choices=WORKERS, required=True)
    start.add_argument("--task-dir", type=Path, required=True)
    start.add_argument("--brief-file", type=Path, help="default: <task-dir>/brief.md")
    start.add_argument("--full-access", action="store_true")
    start.add_argument("--allowed-path", action="append", default=[], help="relative POSIX path or glob to reserve and check against changes (repeatable)")
    start.add_argument(
        "--existing-worktree",
        action="store_true",
        help="use the registered worktree already created on delegate-code/<slug> (after the baseline check)",
    )
    start.add_argument(
        "--check-cmd",
        help="finished-work check to record in the run note; it runs only through `check`, after the diff review",
    )
    worker_flags(start)

    check = sub.add_parser("check", help="run the recorded check once in the worktree, after reviewing the diff")
    common(check)
    check.add_argument("--check-cmd", help="default: the check command recorded by start --check-cmd")
    check.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)

    resume = sub.add_parser("resume", help="send one correction to the same or a fresh session")
    common(resume)
    resume.add_argument("--fix-file", type=Path, required=True)
    resume.add_argument("--fresh", action="store_true", help="start a new session in the same worktree")
    worker_flags(resume)

    status = sub.add_parser("status", help="read-only state of delegations")
    common(status, slug_required=False)

    bundle = sub.add_parser("bundle", help="write the review bundle and fingerprint")
    common(bundle)
    bundle.add_argument("--brief-file", type=Path)
    bundle.add_argument("--task-dir", type=Path, help="optional; must match the run note's task directory")
    bundle.add_argument("--since-fingerprint", help="also write delta.patch: changes since this earlier fingerprint")
    bundle.add_argument("--delta-author", choices=("worker", "caller"), help="record who authored delta.patch (requires --since-fingerprint)")

    apply = sub.add_parser("apply", help="apply the reviewed diff to the main checkout")
    common(apply)
    apply.add_argument("--expected-fingerprint", required=True)
    apply.add_argument("--confirm", action="store_true")

    cleanup = sub.add_parser("cleanup", help="remove the worktree, run note, review bundle and branch")
    common(cleanup)
    cleanup.add_argument("--confirm", action="store_true")
    return parser.parse_args(argv)


COMMANDS = {
    "start": cmd_start,
    "resume": cmd_resume,
    "check": cmd_check,
    "status": cmd_status,
    "bundle": cmd_bundle,
    "apply": cmd_apply,
    "cleanup": cmd_cleanup,
}


def main(argv: list[str] | None = None) -> int:
    command = "args"
    try:
        args = parse_args(argv)
        command = args.command
        output = COMMANDS[command](args)
    except (RunnerError, OSError, UnicodeError) as exc:
        print(f"run_worker {command}: {exc}", file=sys.stderr)
        print(json.dumps({"status": "error", "error": str(exc)}, sort_keys=True))
        return ERROR_EXIT_CODE
    print(json.dumps(output, sort_keys=True, allow_nan=False))
    return STATUS_EXIT_CODES.get(str(output["status"]), 0)


if __name__ == "__main__":
    raise SystemExit(main())
