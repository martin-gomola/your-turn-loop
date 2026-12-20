#!/usr/bin/env python3
"""Run one bounded, read-only external-model review and preserve an audit artifact."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path


COMPLETION_AUTHORITY = (
    "This read-only review is already authorized. Begin immediately; do not "
    "present a plan and do not ask for confirmation. Return the completed "
    "review in this response. Do not modify files or external systems."
)
PROTOCOL_MARKERS = (
    "shall i proceed",
    "should i proceed",
    "would you like me to proceed",
    "would you like me to continue",
    "do you want me to proceed",
    "please confirm",
    "once you confirm",
    "waiting for confirmation",
)
BLOCKING_PROTOCOL_MARKERS = tuple(
    marker for marker in PROTOCOL_MARKERS if marker not in ("please confirm", "once you confirm")
)
PERMISSION_DENIAL_MARKERS = (
    'required the "command" permission',
    "headless mode cannot prompt",
)
BINARIES = {"claude": "claude", "gemini": "agy", "codex": "codex"}
SESSION_ID = re.compile(r"[0-9a-fA-F-]{8,64}")
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
STATUS_EXIT_CODES = {
    "ok": 0,
    "empty": 65,
    "protocol": 66,
    "permission": 77,
    "refusal": 78,
    "failed": 1,
    "timeout": 124,
}


class AdvisorError(RuntimeError):
    """Raised when the advisor cannot be run without violating the contract."""


# Headless Antigravity auto-denies terminal commands, so asking for file tools up front saves the wasted first attempt.
GEMINI_READ_ONLY = (
    "Read files with your native read-only file tools and use the supplied context; do not run "
    "terminal commands. Where evidence would need a command, state the uncertainty instead."
)


# Without a scope an advisor reviewing a diff tends to run the test suite or read the whole repository and time out.
CODE_REVIEW_FOCUS = (
    "Review scope: the diff and the code it directly touches. Read connected callers, tests or "
    "config only where a signature, return value or behavior changes. Do not run tests, builds, "
    "linters or installs; the caller reports its own check results. Return your findings once "
    "the diff is covered. End with a Not checked: line naming relevant verification gaps, "
    "or Not checked: none."
)
MODES = ("opinion", "code-review")


def with_completion_authority(prompt: str, provider: str = "", mode: str = "opinion") -> str:
    prefix = f"{COMPLETION_AUTHORITY} {GEMINI_READ_ONLY}" if provider == "gemini" else COMPLETION_AUTHORITY
    if mode == "code-review":
        prefix = f"{prefix}\n\n{CODE_REVIEW_FOCUS}"
    return f"{prefix}\n\n{prompt.strip()}"


def classify_result(
    returncode: int, stdout: str, stderr: str, timed_out: bool,
    provider: str = "", mode: str = "opinion",
) -> str:
    if timed_out:
        return "timeout"
    lowered_stderr = stderr.lower()
    if (provider in ("", "gemini") and (returncode != 0 or not stdout.strip())
            and all(marker in lowered_stderr for marker in PERMISSION_DENIAL_MARKERS)):
        return "permission"
    if returncode != 0:
        return "failed"
    normalized = stdout.strip()
    if not normalized:
        return "empty"
    lowered = normalized.lower()
    confirmation_text = lowered if len(normalized) <= 2_000 else lowered[-600:]
    markers = PROTOCOL_MARKERS if len(normalized) <= 2_000 else BLOCKING_PROTOCOL_MARKERS
    if any(marker in confirmation_text for marker in markers):
        return "protocol"
    opening_plan = re.match(
        r"[\s#*>_`-]*(i will inspect|i'll inspect|i will review|i'll review|here is my plan)\b",
        lowered[:120],
    )
    numbered_steps = re.search(r"(?:^|\s)(?:\d+[.)]\s+\S|step\s+\d+\b)", lowered)
    plan_only = len(normalized) < 1_000 and opening_plan and (
        opening_plan.group(1) != "here is my plan" or mode == "code-review" or not numbered_steps
    )
    assessment = re.search(
        r"\b(finding[s]?\s*:|assessment\s*:|no (?:material )?(?:issues|defects|findings)|"
        r"(?:critical|important|minor)\s*:)|\b[\w./-]+\.[a-z]+:\d+", lowered,
    )
    if plan_only and not assessment:
        return "protocol"
    if mode == "code-review" and not re.search(
        r"\bnot checked\b(?:\W{0,4}:|\s*$)", lowered, re.MULTILINE,
    ):
        return "protocol"
    return "ok"


def build_command(
    provider: str,
    binary: str,
    timeout_seconds: int,
    prompt: str,
    resume: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    isolated: bool = False,
) -> list[str]:
    if provider == "claude":
        # The session is saved so a later call can continue it with --resume <session_id>.
        # Prompt goes on stdin to avoid argv size limits and process-list exposure.
        return [
            binary,
            "-p",
            "--permission-mode",
            "plan",
            "--output-format",
            "json",
            *(["--strict-mcp-config", "--setting-sources", "project,local"] if isolated else []),
            *(["--model", model] if model else []),
            *(["--effort", effort] if effort else []),
            *(["--resume", resume] if resume else []),
        ]
    if resume:
        raise AdvisorError("--resume is supported only for the claude provider")
    if provider == "gemini":
        return [
            binary,
            "--mode",
            "plan",
            "--sandbox",
            "--print-timeout",
            f"{timeout_seconds}s",
            "--output-format",
            "text",
            *(["--model", model] if model else []),
            *(["--effort", effort] if effort else []),
            f"-p={prompt}",
        ]
    if provider == "codex":
        # JSONL reports the final message and usage; `-` reads the prompt from stdin.
        return [
            binary,
            "exec",
            "--sandbox",
            "read-only",
            "--ephemeral",
            "--json",
            *(["--model", model] if model else []),
            *(["-c", f'model_reasoning_effort="{effort}"'] if effort else []),
            "-",
        ]
    raise AdvisorError(f"unsupported provider: {provider}")


def build_env(provider: str, isolated: bool = False) -> dict[str, str] | None:
    if provider != "claude" or not isolated:
        return None
    env = os.environ.copy()
    env.pop("CLAUDE_CODE_PLUGIN_DIRS", None)
    env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


def artifact_path(repo_root: Path, provider: str, task: str, now: datetime) -> Path:
    words = re.findall(r"[a-z0-9]+", task.lower())[:8]
    slug = "-".join(words)[:64].strip("-") or "review"
    timestamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return repo_root / ".second-opinion" / f"second-opinion-{provider}-{slug}-{timestamp}.md"


def require_repo_root(repo_root: Path) -> Path:
    resolved = repo_root.expanduser().resolve()
    result = subprocess.run(
        ["git", "-C", str(resolved), "rev-parse", "--show-toplevel"],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise AdvisorError(f"not a Git repository: {resolved}")
    actual = Path(result.stdout.strip()).resolve()
    if actual != resolved:
        raise AdvisorError(f"repo root must be {actual}, got {resolved}")
    return resolved


def require_ignored_artifact(repo_root: Path, candidate: Path) -> None:
    if (repo_root / ".second-opinion").is_symlink() or candidate.is_symlink():
        raise AdvisorError(f"symlink artifact path refused: {candidate}")
    try:
        relative = candidate.resolve().relative_to(repo_root.resolve())
    except ValueError as exc:
        raise AdvisorError(f"artifact escapes repository root: {candidate}") from exc
    result = subprocess.run(
        ["git", "-C", str(repo_root), "check-ignore", "--quiet", "--", str(relative)],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise AdvisorError(
            f"artifact path is not ignored by Git: {relative}; refusing to write review output. "
            "Add .second-opinion/ to .gitignore or .git/info/exclude with the user's approval"
        )


def _text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


METRIC_FIELDS = (
    "turns",
    "cost_usd",
    "input_tokens",
    "cache_write_tokens",
    "cache_read_tokens",
    "output_tokens",
)


def _number(value: object, kind: type[int] | type[float]) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    if kind is int:
        if isinstance(value, float) and not value.is_integer():
            return None
        return int(value) if value <= 10**12 else None
    return float(value)


def parse_claude_json(stdout: str) -> tuple[str, str | None, bool, bool, dict[str, int | float | None]]:
    """Return (answer text, session id, is_error, refused, usage metrics) from `claude -p --output-format json`."""
    empty_usage: dict[str, int | float | None] = {key: None for key in METRIC_FIELDS}
    try:
        data = json.loads(stdout)
    except ValueError:
        return stdout, None, False, False, empty_usage
    if not isinstance(data, dict):
        return stdout, None, False, False, empty_usage
    refused = data.get("stop_reason") == "refusal" or data.get("subtype") == "refusal"
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    turns = data.get("num_turns", usage.get("num_turns", usage.get("turns")))
    cost = data.get("total_cost_usd", usage.get("total_cost_usd", usage.get("cost_usd")))
    parsed_usage: dict[str, int | float | None] = {
        "turns": _number(turns, int),
        "cost_usd": _number(cost, float),
        "input_tokens": _number(usage.get("input_tokens"), int),
        "cache_write_tokens": _number(usage.get("cache_creation_input_tokens"), int),
        "cache_read_tokens": _number(
            usage.get("cache_read_input_tokens", usage.get("cached_input_tokens")), int
        ),
        "output_tokens": _number(usage.get("output_tokens"), int),
    }
    return str(data.get("result") or ""), data.get("session_id"), data.get("is_error") is True, refused, parsed_usage


def parse_codex_json(stdout: str) -> tuple[str, bool, dict[str, int | float | None]]:
    """Extract the latest agent message, error state and reported usage from Codex JSONL."""
    usage: dict[str, int | float | None] = {key: None for key in METRIC_FIELDS}
    answer = ""
    recognized = failed = pending_error = recovery_message = False
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if not isinstance(kind, str) or not (kind.startswith(("thread.", "turn.", "item.")) or kind == "error"):
            continue
        recognized = True
        if kind == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                answer = str(item.get("text") or "")
                recovery_message = True
        elif kind == "turn.completed":
            usage["turns"] = int(usage["turns"] or 0) + 1
            reported = event.get("usage") if isinstance(event.get("usage"), dict) else {}
            for key, source in (("input_tokens", "input_tokens"),
                                ("cache_read_tokens", "cached_input_tokens"),
                                ("output_tokens", "output_tokens")):
                value = _number(reported.get(source), int)
                if value is not None:
                    usage[key] = int(usage[key] or 0) + value
            if recovery_message:
                pending_error = False
        elif kind == "turn.failed":
            failed = True
        elif kind == "error":
            pending_error = True
            recovery_message = False
    return (answer, failed or pending_error, usage) if recognized else (stdout, False, usage)


def _stop_process_group(pid: int, grace_seconds: float = 0.2) -> None:
    """Terminate remaining group members, including children of an exited CLI."""
    try:
        os.killpg(pid, signal.SIGTERM)
        deadline = time.monotonic() + grace_seconds
        while time.monotonic() < deadline:
            os.killpg(pid, 0)
            time.sleep(0.02)
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_once(
    command: list[str],
    repo_root: Path,
    timeout_seconds: float | int,
    provider: str = "",
    prompt_stdin: str | None = None,
    mode: str = "opinion",
    env: dict[str, str] | None = None,
) -> dict[str, object]:
    # Own process group and bounded stdin: a timeout kills the CLI and every child it
    # started, and the CLI can never block waiting for terminal input.
    started_at = time.monotonic()
    process = subprocess.Popen(
        command,
        cwd=repo_root,
        stdin=subprocess.PIPE if prompt_stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        env=env,
    )
    try:
        stdout, stderr = process.communicate(input=prompt_stdin, timeout=timeout_seconds)
        timed_out = False
        returncode = process.returncode
        _stop_process_group(process.pid)
    except subprocess.TimeoutExpired as initial:
        _stop_process_group(process.pid, grace_seconds=1.5)
        try:
            stdout, stderr = process.communicate(timeout=2)
        except subprocess.TimeoutExpired as drain:
            stdout, stderr = drain.output or initial.output, drain.stderr or initial.stderr
            # An escaped descendant may still own a pipe; never wait for its EOF.
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        stdout, stderr = _text(stdout), _text(stderr)
        timed_out = True
        returncode = 124
    wall_seconds = round(time.monotonic() - started_at, 1)
    session_id = None
    is_error = refused = False
    usage: dict[str, int | float | None] = {key: None for key in METRIC_FIELDS}
    raw_stdout = stdout
    if provider == "claude":
        stdout, session_id, is_error, refused, usage = parse_claude_json(stdout)
    elif provider == "codex":
        stdout, is_error, usage = parse_codex_json(stdout)
    status = classify_result(returncode, stdout, stderr, timed_out, provider, mode)
    if refused and status != "timeout":
        status = "refusal"
    elif is_error and status != "timeout":
        status = "failed"
    return {
        "status": status,
        "returncode": returncode,
        "stdout": stdout,
        "raw_stdout": raw_stdout,
        "stderr": stderr,
        "session_id": session_id,
        "wall_seconds": wall_seconds,
        "usage": usage,
    }


def aggregate_metrics(attempts: list[dict[str, object]]) -> dict[str, int | float | None]:
    """Sum wall time and any CLI-reported usage across attempts; keep missing fields null."""
    metrics: dict[str, int | float | None] = {
        "wall_seconds": round(sum(float(a.get("wall_seconds") or 0.0) for a in attempts), 1)
    }
    for key in METRIC_FIELDS:
        values = [
            usage[key]
            for attempt in attempts
            for usage in (attempt.get("usage"),)
            if isinstance(usage, dict) and usage.get(key) is not None
        ]
        if not values:
            metrics[key] = None
        elif key == "cost_usd":
            metrics[key] = round(sum(float(v) for v in values), 6)
        else:
            metrics[key] = sum(int(v) for v in values)
    return metrics


def raw_log_path(artifact: Path) -> Path:
    return artifact.with_suffix(".log")


def _verify_directory(candidate: Path, directory_fd: int) -> None:
    parent = candidate.parent
    current = parent.stat(follow_symlinks=False)
    opened = os.fstat(directory_fd)
    if (parent.name != ".second-opinion" or parent.is_symlink()
            or parent.resolve().parent != parent.parent.resolve()
            or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)):
        raise AdvisorError(f"unsafe artifact directory: {parent}")


@contextmanager
def _artifact_directory(candidate: Path):
    parent = candidate.parent
    if parent.is_symlink():
        raise AdvisorError(f"symlink artifact directory refused: {parent}")
    parent.mkdir(exist_ok=True)
    directory_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _verify_directory(candidate, directory_fd)
        yield directory_fd
    finally:
        os.close(directory_fd)


def _same_file(directory_fd: int, name: str, identity: os.stat_result) -> bool:
    try:
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino)


def _reserve_artifact(candidate: Path, directory_fd: int) -> tuple[Path, dict[str, os.stat_result]]:
    for suffix in range(1, 1_000):
        alternate = candidate if suffix == 1 else candidate.with_name(f"{candidate.stem}-{suffix}{candidate.suffix}")
        reserved: dict[str, os.stat_result] = {}
        try:
            for member in (alternate, raw_log_path(alternate)):
                try:
                    fd = os.open(
                        member.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600, dir_fd=directory_fd,
                    )
                except FileExistsError:
                    try:
                        if stat.S_ISLNK(os.stat(member.name, dir_fd=directory_fd, follow_symlinks=False).st_mode):
                            raise AdvisorError(f"symlink artifact path refused: {member}")
                    except FileNotFoundError:
                        pass  # Another allocator rolled back a partial reservation.
                    break
                try:
                    reserved[member.name] = os.fstat(fd)
                finally:
                    os.close(fd)
            else:
                return alternate, reserved
        finally:
            if len(reserved) != 2:
                for name, identity in reserved.items():
                    if _same_file(directory_fd, name, identity):
                        os.unlink(name, dir_fd=directory_fd)
    raise AdvisorError(f"could not allocate unique artifact path beside {candidate}")


def _unique_artifact(candidate: Path) -> Path:
    """Reserve both names exclusively; retain the historical Path return value."""
    with _artifact_directory(candidate) as directory_fd:
        return _reserve_artifact(candidate, directory_fd)[0]


def _atomic_write(path: Path, content: str, directory_fd: int, identity: os.stat_result) -> None:
    _verify_directory(path, directory_fd)
    for _ in range(1_000):
        temporary_name = f".advisor-{secrets.token_hex(8)}"
        try:
            fd = os.open(
                temporary_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600, dir_fd=directory_fd,
            )
            break
        except FileExistsError:
            continue
    else:
        raise AdvisorError(f"could not allocate artifact temporary file beside {path}")
    temporary_identity = None
    try:
        temporary_identity = os.fstat(fd)
        output = os.fdopen(fd, "w", encoding="utf-8")
        fd = None  # The file object now owns the descriptor.
        with output:
            _verify_directory(path, directory_fd)
            if not _same_file(directory_fd, temporary_name, temporary_identity):
                raise AdvisorError(f"artifact temporary file changed: {path}")
            output.write(content)
        _verify_directory(path, directory_fd)
        if (not _same_file(directory_fd, path.name, identity)
                or not _same_file(directory_fd, temporary_name, temporary_identity)):
            raise AdvisorError(f"artifact reservation changed: {path}")
        os.replace(temporary_name, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
    finally:
        try:
            if fd is not None:
                os.close(fd)
        finally:
            if temporary_identity is None or _same_file(directory_fd, temporary_name, temporary_identity):
                try:
                    os.unlink(temporary_name, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass


def _display_command(command: list[str]) -> str:
    if command and command[-1].startswith("-p="):
        return shlex.join([*command[:-1], "-p=<final prompt>"])
    return shlex.join(command)


def write_artifact(
    candidate: Path,
    task: str,
    provider: str,
    prompt: str,
    command: list[str],
    attempts: list[dict[str, object]],
    metrics: dict[str, int | float | None] | None = None,
) -> tuple[Path, Path]:
    """Write the readable review (.md) and the raw prompt, command and attempt output (.log) beside it."""
    with _artifact_directory(candidate) as directory_fd:
        path, reserved = _reserve_artifact(candidate, directory_fd)
        try:
            return _write_reserved_artifact(
                path, task, provider, prompt, command, attempts, metrics, directory_fd, reserved,
            )
        finally:
            for name, identity in reserved.items():
                if _same_file(directory_fd, name, identity):
                    os.unlink(name, dir_fd=directory_fd)


def _write_reserved_artifact(
    path: Path, task: str, provider: str, prompt: str, command: list[str],
    attempts: list[dict[str, object]], metrics: dict[str, int | float | None] | None,
    directory_fd: int, reserved: dict[str, os.stat_result],
) -> tuple[Path, Path]:
    log_path = raw_log_path(path)
    final = attempts[-1]
    summary_metrics = metrics if metrics is not None else aggregate_metrics(attempts)
    # Codex input tokens already include cached input; other providers report it separately.
    token_fields = ("input_tokens", "output_tokens") if provider == "codex" else (
        "input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens"
    )
    token_parts = [
        summary_metrics[key]
        for key in token_fields
        if summary_metrics.get(key) is not None
    ]
    action = {
        "ok": "Verify material advisor claims before acting on them.",
        "timeout": "Review partial output or rerun explicitly with a larger timeout.",
        "empty": "Inspect stderr and CLI authentication; no completed opinion was returned.",
        "protocol": "The bounded protocol retry did not produce a completed opinion.",
        "permission": (
            "A headless command permission blocked the completed opinion. Inspect stderr and run "
            "interactively to identify the exact command; change permissions only with explicit "
            "user authorization. Do not add a broad allow rule or use a dangerous bypass."
        ),
        "failed": "Inspect stderr and resolve the reported CLI failure before rerunning.",
        "refusal": (
            "The provider's safety classifier declined the request. Check the prompt for "
            "requests to write out internal reasoning; do not retry the same prompt unchanged."
        ),
    }[str(final["status"])]
    answer = str(final["stdout"]).strip()
    review = [
        "# External Advisor Review",
        "",
        "## Original User Task",
        "",
        task,
        "",
        "## Execution Summary",
        "",
        f"Provider: `{provider}`",
        f"Status: `{final['status']}`",
        f"Attempts: `{len(attempts)}`",
        f"Final exit status: `{final['returncode']}`",
        f"Wall seconds: `{summary_metrics['wall_seconds']}`",
        *([f"Turns: `{summary_metrics['turns']}`"] if summary_metrics.get("turns") is not None else []),
        *([f"Tokens: `{sum(int(v) for v in token_parts)}`"] if token_parts else []),
        *([f"Cost (USD): `{summary_metrics['cost_usd']}`"] if summary_metrics.get("cost_usd") is not None else []),
        *([f"Session: `{final['session_id']}`"] if final.get("session_id") else []),
        f"Raw log: `{log_path.name}`",
        "",
        "## Action Items",
        "",
        action,
        "",
        "## Advisor Answer",
        "",
        "Verbatim output of the final attempt; the caller's synthesis is not part of it.",
        "",
        "`````markdown",
        answer or "(no output)",
        "`````",
    ]
    sections = [
        "# External Advisor Raw Log",
        "",
        f"Review: `{path.name}`",
        "",
        "## Provider and Final Prompt",
        "",
        f"Provider: `{provider}`",
        "",
        prompt,
        "",
        "## Command Shape",
        "",
        f"`{_display_command(command)}`",
    ]
    for index, attempt in enumerate(attempts, start=1):
        sections.extend(
            [
                "",
                f"## Attempt {index}",
                "",
                f"Status: `{attempt['status']}`",
                f"Exit status: `{attempt['returncode']}`",
                f"Wall seconds: `{attempt.get('wall_seconds', 0.0)}`",
                "",
                "### Raw stdout",
                "",
                "`````text",
                str(attempt.get("raw_stdout", attempt["stdout"])),
                "`````",
                "",
                "### Raw stderr",
                "",
                "`````text",
                str(attempt["stderr"]),
                "`````",
            ]
        )
    _atomic_write(path, "\n".join(review).rstrip() + "\n", directory_fd, reserved[path.name])
    _atomic_write(log_path, "\n".join(sections).rstrip() + "\n", directory_fd, reserved[log_path.name])
    return path, log_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=tuple(BINARIES), required=True)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--task-file", type=Path, required=True)
    parser.add_argument("--prompt-file", type=Path, required=True)
    parser.add_argument("--timeout-seconds", type=int, default=600)
    parser.add_argument("--protocol-retries", type=int, choices=(0, 1), default=1)
    parser.add_argument("--resume", help="continue an earlier claude session by its session_id")
    parser.add_argument("--model", help="optional provider model name or alias")
    parser.add_argument("--effort", choices=EFFORT_LEVELS, help="optional provider reasoning effort level")
    parser.add_argument("--isolated", action="store_true", help="isolate Claude from user configuration and memory")
    parser.add_argument(
        "--mode",
        choices=MODES,
        default="opinion",
        help="code-review scopes the advisor to the diff and the code it touches, with no test runs",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.timeout_seconds <= 0:
            raise AdvisorError("timeout must be greater than zero")
        repo_root = require_repo_root(args.repo_root)
        task = args.task_file.read_text(encoding="utf-8").strip()
        requested_prompt = args.prompt_file.read_text(encoding="utf-8").strip()
        if not task or not requested_prompt:
            raise AdvisorError("task and prompt files must not be empty")
        if args.resume and not SESSION_ID.fullmatch(args.resume):
            raise AdvisorError("--resume must be a session_id from an earlier second-opinion result")
        if args.model and not MODEL_NAME.fullmatch(args.model):
            raise AdvisorError("--model must be a simple model name or alias")
        binary_name = BINARIES[args.provider]
        binary = shutil.which(binary_name)
        if binary is None:
            raise AdvisorError(f"required provider binary is missing: {binary_name}")

        candidate = artifact_path(repo_root, args.provider, task, datetime.now(UTC))
        require_ignored_artifact(repo_root, candidate)
        require_ignored_artifact(repo_root, raw_log_path(candidate))
        final_prompt = with_completion_authority(requested_prompt, args.provider, args.mode)
        command = build_command(
            args.provider,
            binary,
            args.timeout_seconds,
            final_prompt,
            args.resume,
            args.model,
            args.effort,
            isolated=args.isolated,
        )
        prompt_stdin = None if args.provider == "gemini" else final_prompt
        deadline = time.monotonic() + args.timeout_seconds
        attempts = [
            run_once(command, repo_root, args.timeout_seconds, args.provider, prompt_stdin, args.mode,
                     env=build_env(args.provider, isolated=args.isolated))
        ]
        # A retry continues the same conversation, so the caller ends up with one session id.
        session = attempts[-1]["session_id"] or args.resume
        # A resumed Claude session already holds the original prompt; stateless retries need it again.
        original = "" if args.provider == "claude" and session else "\n\n" + final_prompt
        retry_prompt = None
        if attempts[-1]["status"] == "protocol" and args.protocol_retries == 1:
            retry_prompt = (
                "Protocol correction: return the completed read-only review now. "
                "Do not ask questions or request confirmation."
                + (" End with a Not checked: line naming verification gaps, or Not checked: none."
                   if args.mode == "code-review" else "")
                + original
            )
        elif attempts[-1]["status"] == "permission":
            retry_prompt = (
                "Permission recovery: return the completed read-only review now without running "
                "terminal commands or requesting new permissions. Use native read-only file tools "
                "and the supplied context only. If evidence is unavailable, state the uncertainty "
                "instead of invoking a command. Do not modify permission settings and do not use "
                "a dangerous permission bypass." + original
            )
        remaining = deadline - time.monotonic()
        if retry_prompt is not None and remaining >= 5:
            command = build_command(
                args.provider,
                binary,
                max(1, int(math.ceil(remaining))),
                retry_prompt,
                session,
                args.model,
                args.effort,
                isolated=args.isolated,
            )
            retry_stdin = None if args.provider == "gemini" else retry_prompt
            attempts.append(
                run_once(command, repo_root, remaining, args.provider, retry_stdin, args.mode,
                         env=build_env(args.provider, isolated=args.isolated))
            )

        metrics = aggregate_metrics(attempts)
        path, log_path = write_artifact(
            candidate, task, args.provider, final_prompt, command, attempts, metrics
        )
        final = attempts[-1]
        print(
            json.dumps(
                {
                    "status": final["status"],
                    "provider": args.provider,
                    "artifact": str(path),
                    "raw_log": str(log_path),
                    "attempts": len(attempts),
                    "exit_status": final["returncode"],
                    "session_id": final["session_id"] or session,
                    "metrics": metrics,
                },
                sort_keys=True,
                allow_nan=False,
            )
        )
        return STATUS_EXIT_CODES[str(final["status"])]
    except (AdvisorError, OSError, UnicodeError) as exc:
        print(
            json.dumps({"status": "failed", "error": str(exc)}, sort_keys=True),
            file=sys.stderr,
        )
        return STATUS_EXIT_CODES["failed"]


if __name__ == "__main__":
    raise SystemExit(main())
