from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest


SCRIPT_PATH = Path(__file__).parents[1] / "scripts" / "run_advisor.py"
SPEC = importlib.util.spec_from_file_location("ask_run_advisor", SCRIPT_PATH)
assert SPEC and SPEC.loader
run_advisor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(run_advisor)


def test_classifies_success_empty_protocol_permission_and_failure() -> None:
    assert (
        run_advisor.classify_result(0, "Finding: missing timeout handling.", "", False)
        == "ok"
    )
    assert run_advisor.classify_result(0, "  \n", "", False) == "empty"
    assert (
        run_advisor.classify_result(
            0,
            "",
            'a tool required the "command" permission that headless mode cannot prompt for',
            False,
        )
        == "permission"
    )
    assert (
        run_advisor.classify_result(0, "I can review this. Shall I proceed?", "", False)
        == "protocol"
    )
    assert run_advisor.classify_result(2, "partial output", "", False) == "failed"
    assert run_advisor.classify_result(0, "partial output", "", True) == "timeout"


def test_builds_read_only_provider_commands() -> None:
    claude = run_advisor.build_command("claude", "/bin/claude", 600, "Review this")
    assert claude == [
        "/bin/claude",
        "-p",
        "--permission-mode",
        "plan",
        "--output-format",
        "json",
    ]
    resumed = run_advisor.build_command("claude", "/bin/claude", 600, "Next", "abc-123")
    assert resumed[-2:] == ["--resume", "abc-123"]
    with pytest.raises(run_advisor.AdvisorError, match="only for the claude"):
        run_advisor.build_command("gemini", "/bin/agy", 600, "Next", "abc-123")

    gemini = run_advisor.build_command("gemini", "/bin/agy", 600, "Review this")
    assert gemini == [
        "/bin/agy",
        "--mode",
        "plan",
        "--sandbox",
        "--print-timeout",
        "600s",
        "--output-format",
        "text",
        "-p=Review this",
    ]

    codex = run_advisor.build_command("codex", "/bin/codex", 600, "Review this")
    assert codex == [
        "/bin/codex",
        "exec",
        "--sandbox",
        "read-only",
        "--ephemeral",
        "-",
    ]
    with pytest.raises(run_advisor.AdvisorError, match="only for the claude"):
        run_advisor.build_command("codex", "/bin/codex", 600, "Next", "abc-123")


def test_display_command_preserves_attached_gemini_prompt_flag() -> None:
    command = run_advisor.build_command("gemini", "/bin/agy", 600, "Review this")

    assert run_advisor._display_command(command).endswith("'-p=<final prompt>'")
    codex = run_advisor.build_command("codex", "/bin/codex", 600, "Review this")
    assert run_advisor._display_command(codex).endswith(" -")


def test_artifact_path_is_repo_local_and_stable() -> None:
    timestamp = datetime(2026, 8, 25, 14, 30, tzinfo=UTC)
    path = run_advisor.artifact_path(
        Path("/repo"), "claude", "Review auth flow", timestamp
    )
    assert path == Path(
        "/repo/.second-opinion/second-opinion-claude-review-auth-flow-20260825T143000Z.md"
    )


def test_requires_artifact_path_to_be_gitignored(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    candidate = tmp_path / ".second-opinion" / "result.md"

    with pytest.raises(run_advisor.AdvisorError, match="not ignored"):
        run_advisor.require_ignored_artifact(tmp_path, candidate)

    (tmp_path / ".gitignore").write_text(".second-opinion/\n", encoding="utf-8")
    run_advisor.require_ignored_artifact(tmp_path, candidate)


def test_completion_prefix_requires_immediate_read_only_result() -> None:
    prompt = run_advisor.with_completion_authority("Review PLAN.md")
    assert "already authorized" in prompt
    assert "Begin immediately" in prompt
    assert "do not ask for confirmation" in prompt
    assert prompt.endswith("Review PLAN.md")
    assert "terminal commands" not in prompt


def test_gemini_prompt_asks_for_file_tools_on_the_first_attempt() -> None:
    prompt = run_advisor.with_completion_authority("Review PLAN.md", "gemini")
    assert "native read-only file tools" in prompt
    assert "do not run terminal commands" in prompt
    assert prompt.endswith("Review PLAN.md")


def test_main_retries_protocol_once_and_writes_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(".second-opinion/\n", encoding="utf-8")
    task_file = tmp_path / "task.txt"
    prompt_file = tmp_path / "prompt.txt"
    task_file.write_text("Review auth flow", encoding="utf-8")
    prompt_file.write_text("Inspect auth.py and return findings.", encoding="utf-8")

    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    fake_counter = tmp_path.parent / f"{tmp_path.name}-counter"
    fake_claude = binary_dir / "claude"
    fake_claude.write_text(
        "#!/bin/sh\n"
        'if [ ! -f "$ASK_FAKE_COUNTER" ]; then\n'
        '  touch "$ASK_FAKE_COUNTER"\n'
        '  echo \'{"result": "I can inspect this. Shall I proceed?", "session_id": "aaaa1111"}\'\n'
        "else\n"
        '  case "$*" in *"--resume aaaa1111"*) ;; *) exit 3 ;; esac\n'
        '  echo \'{"result": "Finding: auth.py needs a timeout.", "session_id": "aaaa1111"}\'\n'
        "fi\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    monkeypatch.setenv("ASK_FAKE_COUNTER", str(fake_counter))
    monkeypatch.setenv("PATH", f"{binary_dir}{os.pathsep}{os.environ['PATH']}")

    exit_status = run_advisor.main(
        [
            "--provider",
            "claude",
            "--repo-root",
            str(tmp_path),
            "--task-file",
            str(task_file),
            "--prompt-file",
            str(prompt_file),
            "--timeout-seconds",
            "10",
        ]
    )

    assert exit_status == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["attempts"] == 2
    assert payload["session_id"] == "aaaa1111"
    artifact = Path(payload["artifact"])
    content = artifact.read_text(encoding="utf-8")
    raw = Path(payload["raw_log"]).read_text(encoding="utf-8")
    assert Path(payload["raw_log"]) == artifact.with_suffix(".log")
    assert "Session: `aaaa1111`" in content and "Status: `ok`" in content
    assert "Finding: auth.py needs a timeout." in content
    # The readable review holds only the final answer; earlier attempts and the prompt live in the raw log.
    assert "Shall I proceed?" not in content and "Inspect auth.py" not in content
    assert "Status: `protocol`" in raw and "Shall I proceed?" in raw and "Inspect auth.py" in raw


def test_main_retries_headless_permission_once_without_changing_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(".second-opinion/\n", encoding="utf-8")
    task_file = tmp_path / "task.txt"
    prompt_file = tmp_path / "prompt.txt"
    task_file.write_text("Review auth flow", encoding="utf-8")
    prompt_file.write_text("Inspect auth.py and return findings.", encoding="utf-8")

    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    fake_counter = tmp_path.parent / f"{tmp_path.name}-permission-counter"
    fake_agy = binary_dir / "agy"
    fake_agy.write_text(
        "#!/bin/sh\n"
        'if [ ! -f "$ASK_FAKE_COUNTER" ]; then\n'
        '  touch "$ASK_FAKE_COUNTER"\n'
        '  echo \'jetski: no output produced - a tool required the "command" permission '
        "that headless mode cannot prompt for, so it was auto-denied.' >&2\n"
        "else\n"
        '  case "$*" in\n'
        '    *"Permission recovery: return the completed read-only review now without running '
        'terminal commands"*) echo "Finding: use a bounded timeout." ;;\n'
        '    *) echo "missing permission recovery prompt" >&2; exit 2 ;;\n'
        "  esac\n"
        "fi\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    monkeypatch.setenv("ASK_FAKE_COUNTER", str(fake_counter))
    monkeypatch.setenv("PATH", f"{binary_dir}{os.pathsep}{os.environ['PATH']}")

    exit_status = run_advisor.main(
        [
            "--provider",
            "gemini",
            "--repo-root",
            str(tmp_path),
            "--task-file",
            str(task_file),
            "--prompt-file",
            str(prompt_file),
            "--timeout-seconds",
            "10",
        ]
    )

    assert exit_status == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["attempts"] == 2
    artifact = Path(payload["artifact"])
    content = artifact.read_text(encoding="utf-8")
    raw = Path(payload["raw_log"]).read_text(encoding="utf-8")
    assert "Status: `ok`" in content and "Finding: use a bounded timeout." in content
    assert "Status: `permission`" in raw and "auto-denied" in raw and "auto-denied" not in content
    assert not (tmp_path / ".gemini").exists()


def test_main_stops_after_second_permission_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(".second-opinion/\n", encoding="utf-8")
    task_file = tmp_path / "task.txt"
    prompt_file = tmp_path / "prompt.txt"
    task_file.write_text("Review auth flow", encoding="utf-8")
    prompt_file.write_text("Inspect auth.py and return findings.", encoding="utf-8")

    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    fake_agy = binary_dir / "agy"
    fake_agy.write_text(
        "#!/bin/sh\n"
        "echo 'a tool required the \"command\" permission that headless mode cannot prompt for' "
        ">&2\n",
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary_dir}{os.pathsep}{os.environ['PATH']}")

    exit_status = run_advisor.main(
        [
            "--provider",
            "gemini",
            "--repo-root",
            str(tmp_path),
            "--task-file",
            str(task_file),
            "--prompt-file",
            str(prompt_file),
            "--timeout-seconds",
            "10",
        ]
    )

    assert exit_status == 77
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "permission"
    assert payload["attempts"] == 2
    artifact = Path(payload["artifact"])
    content = artifact.read_text(encoding="utf-8")
    assert content.count("Status: `permission`") == 1
    assert Path(payload["raw_log"]).read_text(encoding="utf-8").count("Status: `permission`") == 2
    assert "explicit user authorization" in content
    assert "Do not add a broad allow rule" in content
    assert not (tmp_path / ".gemini").exists()


def test_timeout_kills_child_processes_and_closes_stdin(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "slow-cli"
    script.write_text(
        "#!/bin/sh\n"
        f'sleep 30 & echo $! > "{pid_file}"\n'
        "read line && echo got-stdin\n"
        "echo partial\n"
        "wait\n",
        encoding="utf-8",
    )
    script.chmod(0o755)

    result = run_advisor.run_once([str(script)], tmp_path, 2)

    assert result["status"] == "timeout"
    assert "got-stdin" not in result["stdout"]
    assert "partial" in result["stdout"]
    child = int(pid_file.read_text(encoding="utf-8"))
    deadline = datetime.now(UTC).timestamp() + 5
    while datetime.now(UTC).timestamp() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            return
    pytest.fail("child process survived the timeout")


def test_non_claude_command_with_json_argument_is_not_parsed(tmp_path: Path) -> None:
    script = tmp_path / "fake-cli"
    script.write_text('#!/bin/sh\necho \'{"result": "parsed", "session_id": "aaaa1111"}\'\n', encoding="utf-8")
    script.chmod(0o755)

    result = run_advisor.run_once([str(script), "--format", "json"], tmp_path, 10, "codex")

    assert result["status"] == "ok"
    assert '"result": "parsed"' in result["stdout"]
    assert result["session_id"] is None


def test_claude_json_is_error_with_zero_exit_is_failed(tmp_path: Path) -> None:
    script = tmp_path / "fake-claude"
    script.write_text(
        '#!/bin/sh\necho \'{"is_error": true, "subtype": "error_max_budget_usd", '
        '"result": "Budget exceeded", "session_id": "bbbb2222"}\'\n',
        encoding="utf-8",
    )
    script.chmod(0o755)

    result = run_advisor.run_once([str(script)], tmp_path, 10, "claude")

    assert result["returncode"] == 0
    assert result["status"] == "failed"
    assert result["stdout"] == "Budget exceeded"
    assert result["session_id"] == "bbbb2222"


def test_claude_safeguard_refusal_is_its_own_status(tmp_path: Path) -> None:
    script = tmp_path / "fake-claude"
    script.write_text(
        '#!/bin/sh\necho \'{"stop_reason": "refusal", "result": "", "session_id": "cccc3333"}\'\n',
        encoding="utf-8",
    )
    script.chmod(0o755)

    result = run_advisor.run_once([str(script)], tmp_path, 10, "claude")

    assert result["status"] == "refusal"
    assert run_advisor.STATUS_EXIT_CODES["refusal"] == 78


def test_main_rejects_malformed_resume_id(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "t.txt").write_text("x", encoding="utf-8")
    args = ["--provider", "claude", "--repo-root", str(tmp_path), "--task-file", str(tmp_path / "t.txt"),
            "--prompt-file", str(tmp_path / "t.txt"), "--resume", "x; rm -rf"]
    assert run_advisor.main(args) == 1


def test_builds_provider_commands_with_optional_model_and_effort() -> None:
    claude = run_advisor.build_command(
        "claude", "/bin/claude", 600, "Review this", model="sonnet", effort="high"
    )
    assert claude == [
        "/bin/claude",
        "-p",
        "--permission-mode",
        "plan",
        "--output-format",
        "json",
        "--model",
        "sonnet",
        "--effort",
        "high",
    ]

    gemini = run_advisor.build_command(
        "gemini", "/bin/agy", 600, "Review this", model="gemini-2.5-pro", effort="medium"
    )
    assert gemini == [
        "/bin/agy",
        "--mode",
        "plan",
        "--sandbox",
        "--print-timeout",
        "600s",
        "--output-format",
        "text",
        "--model",
        "gemini-2.5-pro",
        "--effort",
        "medium",
        "-p=Review this",
    ]

    codex = run_advisor.build_command(
        "codex", "/bin/codex", 600, "Review this", model="o3", effort="high"
    )
    assert codex == [
        "/bin/codex",
        "exec",
        "--sandbox",
        "read-only",
        "--ephemeral",
        "--model",
        "o3",
        "-c",
        'model_reasoning_effort="high"',
        "-",
    ]


def test_main_rejects_malformed_model_name(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "t.txt").write_text("x", encoding="utf-8")
    args = [
        "--provider",
        "claude",
        "--repo-root",
        str(tmp_path),
        "--task-file",
        str(tmp_path / "t.txt"),
        "--prompt-file",
        str(tmp_path / "t.txt"),
        "--model",
        "sonnet; whoami",
    ]
    assert run_advisor.main(args) == 1


def test_code_review_mode_scopes_the_prompt_and_opinion_mode_does_not() -> None:
    review = run_advisor.with_completion_authority("Review diff.patch", "codex", "code-review")
    assert review.startswith(run_advisor.COMPLETION_AUTHORITY)
    assert "Do not run tests, builds" in review and review.endswith("Review diff.patch")
    assert run_advisor.CODE_REVIEW_FOCUS not in run_advisor.with_completion_authority("Review diff.patch", "codex")
    gemini = run_advisor.with_completion_authority("Review", "gemini", "code-review")
    assert "native read-only file tools" in gemini and run_advisor.CODE_REVIEW_FOCUS in gemini


def test_main_code_review_mode_sends_focus_and_writes_review_and_raw_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(".second-opinion/\n", encoding="utf-8")
    (tmp_path / "task.txt").write_text("Review the parser diff", encoding="utf-8")
    (tmp_path / "prompt.txt").write_text("Review .delegate-code/p.review/diff.patch.", encoding="utf-8")
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    fake_codex = binary_dir / "codex"
    fake_codex.write_text(
        "#!/bin/sh\n"
        'prompt=$(cat)\n'
        'case "$prompt" in *"Do not run tests, builds"*) ;; *) exit 4 ;; esac\n'
        'echo "1. Minor: parser.py:3 rename."\n'
        'echo "progress noise" >&2\n',
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary_dir}{os.pathsep}{os.environ['PATH']}")
    args = [
        "--provider", "codex", "--repo-root", str(tmp_path), "--task-file", str(tmp_path / "task.txt"),
        "--prompt-file", str(tmp_path / "prompt.txt"), "--timeout-seconds", "10", "--mode", "code-review",
    ]

    assert run_advisor.main(args) == 0
    first = json.loads(capsys.readouterr().out)
    review = Path(first["artifact"]).read_text(encoding="utf-8")
    raw = Path(first["raw_log"]).read_text(encoding="utf-8")
    assert "1. Minor: parser.py:3 rename." in review and f"Raw log: `{Path(first['raw_log']).name}`" in review
    assert "progress noise" not in review and "Do not run tests" not in review
    assert "progress noise" in raw and run_advisor.CODE_REVIEW_FOCUS in raw

    # A leftover raw log alone still claims its name, so the pair never mixes runs.
    (tmp_path / ".second-opinion" / "x.log").write_text("old", encoding="utf-8")
    assert run_advisor._unique_artifact(tmp_path / ".second-opinion" / "x.md").name == "x-2.md"


@pytest.mark.parametrize(
    ("provider", "first_status", "session_id", "binary_name", "prefix", "repeats_prompt"),
    [
        ("claude", "protocol", "aaaa1111", "claude", "Protocol correction:", False),
        ("claude", "permission", "aaaa1111", "claude", "Permission recovery:", False),
        ("claude", "protocol", None, "claude", "Protocol correction:", True),
        ("codex", "protocol", None, "codex", "Protocol correction:", True),
        ("gemini", "protocol", None, "agy", "Protocol correction:", True),
        ("gemini", "permission", None, "agy", "Permission recovery:", True),
    ],
)
def test_retry_repeats_prompt_only_when_the_session_is_stateless(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    provider: str,
    first_status: str,
    session_id: str | None,
    binary_name: str,
    prefix: str,
    repeats_prompt: bool,
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(".second-opinion/\n", encoding="utf-8")
    task_file = tmp_path / "task.txt"
    prompt_file = tmp_path / "prompt.txt"
    task_file.write_text("Review auth flow", encoding="utf-8")
    prompt_file.write_text("Inspect auth.py and return findings.", encoding="utf-8")
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    (binary_dir / binary_name).write_text("#!/bin/sh\n", encoding="utf-8")
    (binary_dir / binary_name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary_dir}{os.pathsep}{os.environ['PATH']}")
    calls: list[tuple[list[str], str | None]] = []

    def fake_run_once(command, repo_root, timeout_seconds, provider="", prompt_stdin=None):
        calls.append((command, prompt_stdin))
        status = first_status if len(calls) == 1 else "ok"
        return {
            "status": status,
            "returncode": 0,
            "stdout": "Finding: ok.",
            "stderr": "",
            "session_id": session_id,
            "wall_seconds": 0.5,
            "usage": {},
        }

    monkeypatch.setattr(run_advisor, "run_once", fake_run_once)
    exit_status = run_advisor.main(
        ["--provider", provider, "--repo-root", str(tmp_path), "--task-file", str(task_file),
         "--prompt-file", str(prompt_file), "--timeout-seconds", "10"]
    )
    assert exit_status == 0 and json.loads(capsys.readouterr().out)["attempts"] == 2
    retry, retry_stdin = calls[1]
    retry_prompt = retry[-1].removeprefix("-p=") if provider == "gemini" else str(retry_stdin)
    assert (retry_stdin is None) is (provider == "gemini")
    assert retry_prompt.startswith(prefix)
    assert ("Inspect auth.py and return findings." in retry_prompt) is repeats_prompt
    if repeats_prompt:
        final_prompt = run_advisor.with_completion_authority("Inspect auth.py and return findings.", provider)
        assert retry_prompt.endswith("\n\n" + final_prompt)
        assert "--resume" not in retry
    else:
        assert retry[-2:] == ["--resume", session_id] and "\n\n" not in retry_prompt


def test_metrics_records_wall_seconds_and_sums_claude_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(".second-opinion/\n", encoding="utf-8")
    (tmp_path / "task.txt").write_text("Review metrics", encoding="utf-8")
    (tmp_path / "prompt.txt").write_text("Inspect metrics.py.", encoding="utf-8")
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    counter = tmp_path.parent / f"{tmp_path.name}-metrics-counter"
    fake_claude = binary_dir / "claude"
    fake_claude.write_text(
        "#!/bin/sh\n"
        'prompt=$(cat)\n'
        'test -n "$prompt" || exit 9\n'
        'if [ ! -f "$ASK_FAKE_COUNTER" ]; then\n'
        '  touch "$ASK_FAKE_COUNTER"\n'
        '  echo \'{"result": "Shall I proceed?", "session_id": "aaaa1111", "num_turns": 1, '
        '"total_cost_usd": 0.12, "usage": {"input_tokens": 100, "cache_creation_input_tokens": 50, '
        '"cache_read_input_tokens": 200, "output_tokens": 20}}\'\n'
        "else\n"
        '  echo \'{"result": "Finding: solid.", "session_id": "aaaa1111", "num_turns": 2, '
        '"total_cost_usd": 0.08, "usage": {"input_tokens": 40, "cache_creation_input_tokens": 0, '
        '"cache_read_input_tokens": 300, "output_tokens": 30}}\'\n'
        "fi\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)
    monkeypatch.setenv("ASK_FAKE_COUNTER", str(counter))
    monkeypatch.setenv("PATH", f"{binary_dir}{os.pathsep}{os.environ['PATH']}")

    code = run_advisor.main(
        ["--provider", "claude", "--repo-root", str(tmp_path), "--task-file", str(tmp_path / "task.txt"),
         "--prompt-file", str(tmp_path / "prompt.txt"), "--timeout-seconds", "10"]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    metrics = payload["metrics"]
    assert isinstance(metrics["wall_seconds"], float) and metrics["wall_seconds"] >= 0.0
    assert metrics["turns"] == 3
    assert metrics["cost_usd"] == 0.2
    assert metrics["input_tokens"] == 140
    assert metrics["cache_write_tokens"] == 50
    assert metrics["cache_read_tokens"] == 500
    assert metrics["output_tokens"] == 50
    review = Path(payload["artifact"]).read_text(encoding="utf-8")
    assert f"Wall seconds: `{metrics['wall_seconds']}`" in review
    assert "Turns: `3`" in review and "Tokens: `740`" in review and "Cost (USD): `0.2`" in review


def test_codex_metrics_reports_wall_seconds_and_null_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(".second-opinion/\n", encoding="utf-8")
    (tmp_path / "task.txt").write_text("Review codex metrics", encoding="utf-8")
    (tmp_path / "prompt.txt").write_text("Check file.py", encoding="utf-8")
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    fake_codex = binary_dir / "codex"
    fake_codex.write_text('#!/bin/sh\ncat >/dev/null\necho "Finding: none."\n', encoding="utf-8")
    fake_codex.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary_dir}{os.pathsep}{os.environ['PATH']}")

    code = run_advisor.main(
        ["--provider", "codex", "--repo-root", str(tmp_path), "--task-file", str(tmp_path / "task.txt"),
         "--prompt-file", str(tmp_path / "prompt.txt"), "--timeout-seconds", "10"]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    metrics = payload["metrics"]
    assert isinstance(metrics["wall_seconds"], float) and metrics["wall_seconds"] >= 0.0
    assert all(metrics[k] is None for k in run_advisor.METRIC_FIELDS)
    review = Path(payload["artifact"]).read_text(encoding="utf-8")
    assert "Wall seconds:" in review and "Cost (USD):" not in review and "Tokens:" not in review
