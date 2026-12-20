from __future__ import annotations

import errno
import importlib.util
import itertools
import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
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
        "--json",
        "-",
    ]
    with pytest.raises(run_advisor.AdvisorError, match="only for the claude"):
        run_advisor.build_command("codex", "/bin/codex", 600, "Next", "abc-123")


def test_display_command_preserves_attached_gemini_prompt_flag() -> None:
    command = run_advisor.build_command("gemini", "/bin/agy", 600, "Review this")

    assert run_advisor._display_command(command).endswith("'-p=<final prompt>'")
    codex = run_advisor.build_command("codex", "/bin/codex", 600, "Review this")
    assert run_advisor._display_command(codex).endswith(" -")


def test_isolated_claude_preserves_model_effort_resume_and_read_only_flags() -> None:
    options = {"resume": "aaaa1111", "model": "sonnet", "effort": "high"}
    normal = run_advisor.build_command("claude", "/bin/claude", 600, "Review", **options)
    isolated = run_advisor.build_command("claude", "/bin/claude", 600, "Review", isolated=True, **options)

    assert isolated == normal[:6] + ["--strict-mcp-config", "--setting-sources", "project,local"] + normal[6:]
    assert "--bare" not in isolated
    assert run_advisor.build_command("claude", "/bin/claude", 600, "Review", isolated=False, **options) == normal


@pytest.mark.parametrize("provider", ["codex", "gemini"])
def test_isolation_does_not_change_other_provider_commands(provider) -> None:
    options = {"model": "test-model", "effort": "high"}
    assert run_advisor.build_command(provider, "/bin/cli", 600, "Review", isolated=True, **options) == (
        run_advisor.build_command(provider, "/bin/cli", 600, "Review", **options)
    )


@pytest.mark.parametrize("provider", ["claude", "codex", "gemini"])
@pytest.mark.parametrize("isolated", [False, True])
def test_build_env_and_child_environment(tmp_path, monkeypatch, provider, isolated) -> None:
    monkeypatch.setenv("CLAUDE_CODE_PLUGIN_DIRS", "/test/plugins")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_CLAUDE_MDS", "0")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "0")
    monkeypatch.setenv("ADVISOR_TEST_INHERITED", "preserved")
    before = dict(os.environ)
    env = run_advisor.build_env(provider, isolated=isolated)
    expected = before.copy()
    if provider == "claude" and isolated:
        expected.pop("CLAUDE_CODE_PLUGIN_DIRS")
        expected["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] = "1"
        expected["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
        assert env == expected
    else:
        assert env is None
    assert dict(os.environ) == before

    keys = ["CLAUDE_CODE_PLUGIN_DIRS", "CLAUDE_CODE_DISABLE_CLAUDE_MDS",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY", "ADVISOR_TEST_INHERITED"]
    script = f"import json, os; print(json.dumps({{key: os.environ.get(key) for key in {keys!r}}}))"
    result = run_advisor.run_once([sys.executable, "-c", script], tmp_path, 10, env=env)
    assert result["status"] == "ok"
    assert json.loads(result["stdout"]) == {key: expected.get(key) for key in keys}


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
        "--json",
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
        'echo "Not checked: none."\n'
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


@pytest.mark.parametrize("isolated", [False, True])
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
    isolated: bool,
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

    def fake_run_once(command, repo_root, timeout_seconds, provider="", prompt_stdin=None, mode="opinion", env=None):
        expected_env = run_advisor.build_env(provider, isolated=isolated)
        assert env == expected_env
        assert ("--strict-mcp-config" in command) is (provider == "claude" and isolated)
        assert ("--setting-sources" in command) is (provider == "claude" and isolated)
        if provider == "claude" and isolated:
            assert command[command.index("--setting-sources") + 1] == "project,local"
        assert "--bare" not in command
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
         "--prompt-file", str(prompt_file), "--timeout-seconds", "10", *(["--isolated"] if isolated else [])]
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


def test_parse_codex_single_turn_usage_and_answer() -> None:
    events = [
        {"type": "thread.started", "thread_id": "thread-1"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Finding: solid."}},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 20}},
    ]
    answer, error, usage = run_advisor.parse_codex_json("\n".join(map(json.dumps, events)))
    assert answer == "Finding: solid." and error is False
    assert usage == {"turns": 1, "input_tokens": 100, "cache_read_tokens": 80, "output_tokens": 20,
                     "cache_write_tokens": None, "cost_usd": None}


def test_parse_codex_multiple_turns_uses_latest_agent_message_and_sums_usage() -> None:
    events = [
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Earlier answer"}},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 20}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Finding: final."}},
        {"type": "item.completed", "item": {"type": "command_execution", "text": "tool output"}},
        {"type": "item.started", "item": {"type": "agent_message", "text": "incomplete"}},
        {"type": "turn.completed", "usage": {"input_tokens": 50.0, "cached_input_tokens": 30, "output_tokens": 10}},
    ]
    answer, error, usage = run_advisor.parse_codex_json("\n".join(map(json.dumps, events)))
    assert answer == "Finding: final." and error is False
    assert usage == {"turns": 2, "input_tokens": 150, "cache_read_tokens": 110, "output_tokens": 30,
                     "cache_write_tokens": None, "cost_usd": None}


@pytest.mark.parametrize("stdout", [
    "Finding: none.\n", "", '{"result": "ordinary JSON answer"}\n',
    'Answer:\n{"type": "example", "text": "not an event"}\n',
    '[]\nnull\n42\n"error"\n{"type": 123}\n{"type": ["turn.completed"]}',
])
def test_parse_codex_plain_text_and_unrelated_json_fall_back_unchanged(stdout) -> None:
    assert run_advisor.parse_codex_json(stdout) == (
        stdout, False, dict.fromkeys(run_advisor.METRIC_FIELDS)
    )


@pytest.mark.parametrize("invalid", [None, True, -1, 0.5, "12", float("nan"), float("inf"), 10**13])
def test_parse_codex_ignores_invalid_metrics_and_malformed_events(invalid) -> None:
    events = [
        {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 2}},
        {"type": "turn.completed", "usage": {"input_tokens": invalid, "cached_input_tokens": invalid, "output_tokens": invalid}},
        {"type": "turn.completed", "usage": []},
        {"type": "item.completed", "item": []},
        {"type": "item.completed", "item": {"type": "agent_message", "text": 123}},
    ]
    stdout = "noise\n{bad JSON\n[]\n" + "\n".join(map(json.dumps, events))
    answer, error, usage = run_advisor.parse_codex_json(stdout)
    assert answer == "123" and error is False
    assert usage == {"turns": 3, "input_tokens": 10, "cache_read_tokens": 0, "output_tokens": 2,
                     "cache_write_tokens": None, "cost_usd": None}


@pytest.mark.parametrize("text", [None, "", False])
def test_parse_codex_latest_empty_message_replaces_earlier_answer(text) -> None:
    events = [
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Earlier"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
    ]
    answer, error, usage = run_advisor.parse_codex_json("\n".join(map(json.dumps, events)))
    assert answer == "" and error is False
    assert usage == dict.fromkeys(run_advisor.METRIC_FIELDS)


@pytest.mark.parametrize(("kinds", "expected_error"), [
    (["thread.started"], False),
    (["turn.failed"], True),
    (["turn.failed", "agent_message", "turn.completed"], True),
    (["error"], True),
    (["error", "agent_message"], True),
    (["error", "turn.completed"], True),
    (["agent_message", "error", "turn.completed"], True),
    (["agent_message", "turn.completed", "error"], True),
    (["error", "turn.completed", "agent_message"], True),
    (["error", "command_execution", "turn.completed"], True),
    (["error", "agent_message", "turn.completed"], False),
    (["error", "agent_message", "error", "turn.completed"], True),
])
def test_parse_codex_failure_and_transient_error_recovery(kinds, expected_error) -> None:
    events = [
        {"type": "item.completed", "item": {"type": kind, "text": "Finding: done."}}
        if kind in ("agent_message", "command_execution") else {"type": kind}
        for kind in kinds
    ]
    _, error, usage = run_advisor.parse_codex_json("\n".join(map(json.dumps, events)))
    assert error is expected_error
    assert usage["turns"] == (kinds.count("turn.completed") or None)


@pytest.mark.parametrize("kind", ["turn.failed", "error"])
@pytest.mark.parametrize("timed_out", [False, True])
def test_run_once_codex_error_overrides_success_but_not_timeout(tmp_path, kind, timed_out) -> None:
    stdout = json.dumps({"type": kind})
    script = f"import time; print({stdout!r}, flush=True)" + ("; time.sleep(10)" if timed_out else "")
    result = run_advisor.run_once([sys.executable, "-c", script], tmp_path, 0.5, provider="codex")
    assert result["returncode"] == (124 if timed_out else 0)
    assert result["status"] == ("timeout" if timed_out else "failed")


@pytest.mark.parametrize("event", [
    {"type": "error", "message": "Codex request failed: service unavailable"},
    {"type": "turn.failed", "error": {"message": "Codex request failed: service unavailable"}},
])
def test_failed_codex_preserves_jsonl_error_in_raw_log(tmp_path, event) -> None:
    raw_stdout = json.dumps({"type": "thread.started", "thread_id": "thread-1"}) + "\n" + json.dumps(event) + "\n"
    command = [sys.executable, "-c", f"print({raw_stdout!r}, end='')"]
    result = run_advisor.run_once(command, tmp_path, 10, provider="codex")

    assert result["status"] == "failed"
    assert result["stdout"] == ""
    assert result["raw_stdout"] == raw_stdout
    artifact, log_path = run_advisor.write_artifact(
        tmp_path / ".second-opinion" / "failure.md", "Review target", "codex", "Review", command, [result],
    )
    log = log_path.read_text(encoding="utf-8")
    review = artifact.read_text(encoding="utf-8")
    assert f"### Raw stdout\n\n`````text\n{raw_stdout}" in log
    assert "Codex request failed: service unavailable" in log
    assert "Codex request failed: service unavailable" not in review
    assert "## Advisor Answer\n" in review and "(no output)" in review


def _main_test_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider="codex", script=""):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(".second-opinion/\n", encoding="utf-8")
    source = tmp_path / "task.txt"
    source.write_text("Review target.py", encoding="utf-8")
    binary = tmp_path / "fake-advisor"
    binary.write_text(f"#!{sys.executable}\n" + script, encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setattr(run_advisor.shutil, "which", lambda _: str(binary))
    return ["--provider", provider, "--repo-root", str(tmp_path), "--task-file", str(source),
            "--prompt-file", str(source), "--timeout-seconds", "10"]


@pytest.mark.parametrize("isolated", [False, True])
def test_main_codex_jsonl_reports_metrics_without_counting_cached_tokens_twice(tmp_path, monkeypatch, capsys, isolated):
    events = [
        {"type": "thread.started", "thread_id": "thread-1"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Earlier answer"}},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 20}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Finding: final."}},
        {"type": "turn.completed", "usage": {"input_tokens": 50, "cached_input_tokens": 30, "output_tokens": 10}},
    ]
    stdout = "\n".join(map(json.dumps, events))
    args = _main_test_args(tmp_path, monkeypatch, "codex", (
        "import sys\n"
        'assert sys.argv[1:] == ["exec", "--sandbox", "read-only", "--ephemeral", "--json", "-"]\n'
        'assert "already authorized" in sys.stdin.read()\n'
        f"print({stdout!r})\n"
    ))
    assert run_advisor.main(args + (["--isolated"] if isolated else [])) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok" and payload["attempts"] == 1
    assert payload["session_id"] is None
    metrics = payload["metrics"]
    assert metrics["turns"] == 2 and metrics["input_tokens"] == 150
    assert metrics["cache_read_tokens"] == 110 and metrics["output_tokens"] == 30
    assert metrics["cost_usd"] is None and metrics["cache_write_tokens"] is None
    review = Path(payload["artifact"]).read_text()
    assert "Turns: `2`" in review and "Tokens: `180`" in review
    assert "Cost (USD):" not in review
    assert "Finding: final." in review and "Earlier answer" not in review and "item.completed" not in review


@pytest.mark.parametrize("isolated", [False, True])
def test_main_claude_isolation_reaches_child_and_protocol_retry(tmp_path, monkeypatch, capsys, isolated):
    monkeypatch.setenv("CLAUDE_CODE_PLUGIN_DIRS", "/test/plugins")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_CLAUDE_MDS", "0")
    monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "0")
    monkeypatch.setenv("ADVISOR_TEST_INHERITED", "preserved")
    script = (
        "import json, os, sys\nfrom pathlib import Path\n"
        "counter = Path('calls')\nretry = counter.exists()\n"
        'expected = ["-p", "--permission-mode", "plan", "--output-format", "json"]\n'
        f"isolated = {isolated!r}\n"
        "if isolated:\n"
        '    expected += ["--strict-mcp-config", "--setting-sources", "project,local"]\n'
        '    assert "CLAUDE_CODE_PLUGIN_DIRS" not in os.environ\n'
        "else:\n"
        '    assert os.environ["CLAUDE_CODE_PLUGIN_DIRS"] == "/test/plugins"\n'
        'assert os.environ["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == ("1" if isolated else "0")\n'
        'assert os.environ["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == ("1" if isolated else "0")\n'
        'assert os.environ["ADVISOR_TEST_INHERITED"] == "preserved"\n'
        'expected += ["--model", "sonnet", "--effort", "high"]\n'
        'if retry: expected += ["--resume", "aaaa1111"]\n'
        "assert sys.argv[1:] == expected\n"
        "prompt = sys.stdin.read()\n"
        'assert ("Protocol correction:" if retry else "already authorized") in prompt\n'
        "counter.write_text('called')\n"
        'print(json.dumps({"result": "Finding: solid." if retry else "Shall I proceed?", "session_id": "aaaa1111"}))\n'
    )
    args = _main_test_args(tmp_path, monkeypatch, "claude", script)
    args += ["--model", "sonnet", "--effort", "high"] + (["--isolated"] if isolated else [])
    assert run_advisor.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok" and payload["attempts"] == 2
    assert payload["session_id"] == "aaaa1111"
    assert "Finding: solid." in Path(payload["artifact"]).read_text()
    assert "Status: `protocol`" in Path(payload["raw_log"]).read_text()
    assert os.environ["CLAUDE_CODE_PLUGIN_DIRS"] == "/test/plugins"
    assert os.environ["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "0"
    assert os.environ["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "0"


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_successful_other_provider_denial_text_does_not_retry(tmp_path, monkeypatch, capsys, provider):
    stderr = " ".join(run_advisor.PERMISSION_DENIAL_MARKERS)
    answer = "Assessment: no defects."
    output = json.dumps({"result": answer}) if provider == "claude" else answer
    args = _main_test_args(
        tmp_path, monkeypatch, provider,
        f"import sys\nsys.stdin.read()\nprint({output!r})\nprint({stderr!r}, file=sys.stderr)\n",
    )
    assert run_advisor.classify_result(0, answer, stderr, False, provider) == "ok"
    assert run_advisor.main(args) == 0
    assert json.loads(capsys.readouterr().out)["attempts"] == 1


@pytest.mark.parametrize(
    ("provider", "returncode", "stdout", "expected"),
    [("gemini", 0, "", "permission"), ("gemini", 1, "partial", "permission"),
     ("gemini", 0, "completed", "ok"), ("codex", 1, "", "failed"),
     ("claude", 0, "", "empty")],
)
def test_permission_detection_is_scoped(provider, returncode, stdout, expected):
    assert run_advisor.classify_result(
        returncode, stdout, " ".join(run_advisor.PERMISSION_DENIAL_MARKERS), False, provider,
    ) == expected


@pytest.mark.parametrize(
    ("answer", "mode"),
    [("Review context. " * 160 + "Shall I proceed?", "opinion"),
     ("I will inspect the target files and report findings next.", "opinion"),
     ("Finding: target.py:7 drops the last row.", "code-review")],
)
def test_incomplete_review_triggers_only_one_protocol_retry(tmp_path, monkeypatch, capsys, answer, mode):
    prompts = tmp_path / "prompts.jsonl"
    args = _main_test_args(
        tmp_path, monkeypatch,
        script=(f"import sys, json\nwith open({str(prompts)!r}, 'a') as log:\n"
                "    log.write(json.dumps(sys.stdin.read()) + '\\n')\n"
                f"print({answer!r})\n"),
    ) + ["--mode", mode]
    assert run_advisor.classify_result(0, answer, "", False, "codex", mode) == "protocol"
    assert run_advisor.main(args) == 66
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "protocol" and payload["attempts"] == 2
    sent = [json.loads(line) for line in prompts.read_text().splitlines()]
    assert len(sent) == 2 and sent[1].startswith("Protocol correction:")
    if mode == "code-review":
        assert "Not checked:" in sent[1].split("\n\n")[0]
    raw = Path(payload["raw_log"]).read_text()
    assert raw.count("Status: `protocol`") == 2


@pytest.mark.parametrize("answer", [
    "I will review context later. Finding: target.py:7 drops a row.",
    "I will inspect more context later. Assessment: no defects.",
    "No findings. NOT CHECKED: none.",
])
def test_completed_assessment_is_not_a_plan_only_preamble(answer):
    assert run_advisor.classify_result(0, answer, "", False) == "ok"
    assert run_advisor.classify_result(0, "No defects. NOT CHECKED: none.", "", False,
                                       "codex", "code-review") == "ok"


@pytest.mark.parametrize("ending", ["**Not checked**: none", "## Not checked"])
def test_code_review_accepts_markdown_verification_gaps(ending):
    assert run_advisor.classify_result(
        0, f"Assessment: no defects.\n\n{ending}", "", False, "codex", "code-review",
    ) == "ok"


@pytest.mark.parametrize("answer", [
    "Here is my plan: 1. split the parser 2. cache results",
    "Here is my plan:\nStep 1: split the parser\nStep 2: cache results",
    "Use option A; I'll review B if you share its config",
    "Assessment: use option A.\n" + "Context. " * 20 + "I'll review B later.",
])
def test_opinion_accepts_concrete_plans_and_follow_up_offers(answer):
    assert run_advisor.classify_result(0, answer, "", False, "codex", "opinion") == "ok"


@pytest.mark.parametrize("answer", [
    "Here is my plan: I will inspect the target files and report findings next.",
    "# I'll inspect the target files and report findings next.",
])
def test_opening_plan_without_assessment_remains_protocol(answer):
    assert run_advisor.classify_result(0, answer, "", False, "codex", "opinion") == "protocol"


def test_code_review_numbered_plan_still_requires_completed_review():
    assert run_advisor.classify_result(
        0, "Here is my plan: 1. inspect parser 2. review callers\nNot checked: none.",
        "", False, "codex", "code-review",
    ) == "protocol"


@pytest.mark.parametrize("ending", [
    "Please confirm the macOS behavior before merging.",
    "Once you confirm the platform version, rerun the integration test.",
])
def test_long_review_accepts_verification_advice(ending):
    answer = "Finding: parser.py:7 drops the last row. " * 60 + ending
    assert len(answer) > 2_000
    assert run_advisor.classify_result(0, answer, "", False, "codex") == "ok"


@pytest.mark.parametrize("ending", run_advisor.PROTOCOL_MARKERS)
def test_short_confirmation_markers_still_require_protocol_correction(ending):
    assert run_advisor.classify_result(0, ending, "", False) == "protocol"


@pytest.mark.parametrize("status", ["protocol", "permission"])
@pytest.mark.parametrize("elapsed", [3.4, 5.0, 5.1, 9.8, 10.0, 10.1])
def test_retry_shares_monotonic_deadline(tmp_path, monkeypatch, capsys, status, elapsed):
    args = _main_test_args(tmp_path, monkeypatch, "gemini")
    clock = itertools.chain([100.0], itertools.repeat(100.0 + elapsed))
    monkeypatch.setattr(run_advisor.time, "monotonic", lambda: next(clock))
    calls = []

    def fake_run(command, repo_root, timeout_seconds, provider="", prompt_stdin=None, mode="opinion", env=None):
        calls.append((command, timeout_seconds))
        return {"status": status if len(calls) == 1 else "ok", "returncode": 0,
                "stdout": "Review", "stderr": "", "session_id": None,
                "wall_seconds": 0.25 if len(calls) == 1 else 0.75, "usage": {}}

    monkeypatch.setattr(run_advisor, "run_once", fake_run)
    retry_expected = elapsed <= 5
    expected = 0 if retry_expected else run_advisor.STATUS_EXIT_CODES[status]
    assert run_advisor.main(args) == expected
    payload = json.loads(capsys.readouterr().out)
    assert calls[0][1] == 10
    assert len(calls) == payload["attempts"] == (2 if retry_expected else 1)
    raw = Path(payload["raw_log"]).read_text()
    assert "## Attempt 1\n\nStatus:" in raw and "Wall seconds: `0.25`" in raw
    if retry_expected:
        command, timeout = calls[1]
        assert timeout == pytest.approx(10 - elapsed)
        assert command[command.index("--print-timeout") + 1] == f"{run_advisor.math.ceil(10 - elapsed)}s"
        assert "## Attempt 2\n\nStatus:" in raw and "Wall seconds: `0.75`" in raw


def _wait_for_stopped(pid):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        # Linux containers may leave an orphan zombie until their init reaps it.
        status = Path(f"/proc/{pid}/stat")
        try:
            if status.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return
        except FileNotFoundError:
            pass
        time.sleep(0.02)
    pytest.fail(f"descendant {pid} survived group cleanup")


@pytest.mark.parametrize("escape_group", [False, True])
def test_timeout_with_grandchild_holding_pipes_is_bounded(tmp_path, escape_group):
    pid_file = tmp_path / "grandchild.pid"
    child_code = (
        "import os, signal, time\n"
        + ("os.setsid()\n" if escape_group else "")
        + "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        + f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        + "print('grandchild output', flush=True)\ntime.sleep(30)\n"
    )
    script = ("import subprocess, sys, time\n"
              f"subprocess.Popen([sys.executable, '-c', {child_code!r}])\n"
              "time.sleep(30)\n")
    started = time.monotonic()
    try:
        result = run_advisor.run_once([sys.executable, "-c", script], tmp_path, 0.5)
        assert result["status"] == "timeout" and result["returncode"] == 124
        assert time.monotonic() - started < 5.5  # Includes the 1.5 s timeout grace and 2 s drain.
        assert "grandchild output" in result["stdout"]
        if not escape_group:
            _wait_for_stopped(int(pid_file.read_text()))
    finally:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_timeout_allows_graceful_shutdown_before_killing_group(tmp_path):
    script = (
        "import signal, time\n"
        "def shutdown(*args):\n"
        "    time.sleep(0.6)\n"
        "    print('graceful cleanup completed', flush=True)\n"
        "    raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM, shutdown)\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    result = run_advisor.run_once([sys.executable, "-c", script], tmp_path, 0.5)
    assert result["status"] == "timeout"
    assert "graceful cleanup completed" in result["stdout"]


def test_normal_group_cleanup_uses_short_grace_and_skips_absent_group(monkeypatch):
    now = [0.0]
    signals = []
    monkeypatch.setattr(run_advisor.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(run_advisor.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(run_advisor.os, "killpg", lambda pid, sig: signals.append(sig))
    run_advisor._stop_process_group(1234)
    assert signals[0] == signal.SIGTERM and signals[-1] == signal.SIGKILL
    assert 0.2 <= now[0] < 0.25

    def absent_group(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(run_advisor.os, "killpg", absent_group)
    before = now[0]
    run_advisor._stop_process_group(1234)
    assert now[0] == before


def test_normal_exit_cleans_background_descendant(tmp_path):
    pid_file = tmp_path / "background.pid"
    child_code = (
        "import os, signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)\n"
    )
    script = (
        "import subprocess, sys, time\nfrom pathlib import Path\n"
        f"child = subprocess.Popen([sys.executable, '-c', {child_code!r}], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"while not Path({str(pid_file)!r}).exists(): time.sleep(0.01)\n"
        "print('Assessment: done.', flush=True)\n"
    )
    try:
        result = run_advisor.run_once([sys.executable, "-c", script], tmp_path, 3)
        assert result["status"] == "ok"
        _wait_for_stopped(int(pid_file.read_text()))
    finally:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def _write_review(candidate, answer="Assessment: done."):
    return run_advisor.write_artifact(
        candidate, "Task", "codex", "Prompt", ["codex"],
        [{"status": "ok", "returncode": 0, "stdout": answer, "stderr": "",
          "session_id": None, "wall_seconds": 1.25, "usage": {}}],
    )


@pytest.mark.parametrize("member", ["directory", "review", "log"])
def test_artifact_symlinks_are_refused(tmp_path, member):
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_text("untouched")
    directory = tmp_path / ".second-opinion"
    if member == "directory":
        directory.symlink_to(outside, target_is_directory=True)
    else:
        directory.mkdir()
        (directory / ("review.md" if member == "review" else "review.log")).symlink_to(sentinel)
    with pytest.raises(run_advisor.AdvisorError, match="symlink"):
        _write_review(directory / "review.md")
    assert sentinel.read_text() == "untouched"
    assert sorted(p.name for p in outside.iterdir()) == ["sentinel"]
    if member == "log":
        assert not (directory / "review.md").exists()


def test_concurrent_artifact_pairs_preserve_existing_files(tmp_path):
    directory = tmp_path / ".second-opinion"
    directory.mkdir()
    (directory / "review.md").write_text("existing review")
    (directory / "review-2.log").write_text("existing log")
    candidate = directory / "review.md"
    with ThreadPoolExecutor(max_workers=8) as pool:
        pairs = list(pool.map(lambda i: _write_review(candidate, f"Answer {i}"), range(16)))
    assert len({path for path, _ in pairs}) == 16
    for i, (path, log) in enumerate(pairs):
        assert f"Answer {i}" in path.read_text() and f"Answer {i}" in log.read_text()
        assert path.with_suffix(".log") == log
        assert "Wall seconds: `1.25`" in log.read_text()
    assert (directory / "review.md").read_text() == "existing review"
    assert (directory / "review-2.log").read_text() == "existing log"
    assert not list(directory.glob(".advisor-*"))


@pytest.mark.parametrize("member", ["review.md", "review.log"])
def test_publishing_refuses_replaced_reservation(tmp_path, monkeypatch, member):
    original = run_advisor.os.open
    target = tmp_path / "target"
    target.write_text("untouched")

    def replace_reservation(*args, **kwargs):
        result = original(*args, **kwargs)
        if str(args[0]).startswith(".advisor-"):
            destination = tmp_path / ".second-opinion" / member
            destination.unlink()
            destination.symlink_to(target)
        return result

    monkeypatch.setattr(run_advisor.os, "open", replace_reservation)
    with pytest.raises(run_advisor.AdvisorError, match="reservation changed"):
        _write_review(tmp_path / ".second-opinion" / "review.md")
    assert target.read_text() == "untouched"
    assert not list((tmp_path / ".second-opinion").glob(".advisor-*"))


def test_atomic_temp_creation_uses_directory_fd_and_retries_collision(tmp_path, monkeypatch):
    candidate = tmp_path / ".second-opinion" / "review.md"
    original = run_advisor.os.open
    names = iter(["collision", "unique", "log"])
    monkeypatch.setattr(run_advisor.secrets, "token_hex", lambda size: next(names) if size == 8 else None)
    with run_advisor._artifact_directory(candidate) as directory_fd:
        collision = candidate.parent / ".advisor-collision"
        collision.write_text("existing")
        calls = []

        def capture(name, flags, mode=0o777, *, dir_fd=None):
            if str(name).startswith(".advisor-"):
                calls.append(name)
                assert dir_fd == directory_fd
                assert flags == os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                assert mode == 0o600
            return original(name, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(run_advisor.os, "open", capture)
        path, reserved = run_advisor._reserve_artifact(candidate, directory_fd)
        run_advisor._atomic_write(path, "review", directory_fd, reserved[path.name])
        assert calls == [".advisor-collision", ".advisor-unique"]
        assert collision.read_text() == "existing"
        assert path.read_text() == "review"
        assert path.stat().st_mode & 0o777 == 0o600
        assert sorted(p.name for p in path.parent.glob(".advisor-*")) == [collision.name]


def test_atomic_temp_collisions_are_bounded(tmp_path, monkeypatch):
    candidate = tmp_path / ".second-opinion" / "review.md"
    with run_advisor._artifact_directory(candidate) as directory_fd:
        path, reserved = run_advisor._reserve_artifact(candidate, directory_fd)
        collision = candidate.parent / ".advisor-collision"
        collision.write_text("existing")
        attempts = []

        def colliding_name(size):
            assert size == 8
            attempts.append(size)
            return "collision"

        monkeypatch.setattr(run_advisor.secrets, "token_hex", colliding_name)
        with pytest.raises(run_advisor.AdvisorError, match="could not allocate artifact temporary file"):
            run_advisor._atomic_write(path, "review", directory_fd, reserved[path.name])
        assert len(attempts) == 1_000
        assert collision.read_text() == "existing"
        assert list(path.parent.glob(".advisor-*")) == [collision]


@pytest.mark.parametrize("failure", ["fstat", "fdopen"])
def test_atomic_temp_setup_failure_closes_fd_and_unlinks_file(tmp_path, monkeypatch, failure):
    candidate = tmp_path / ".second-opinion" / "review.md"
    original_open = run_advisor.os.open
    original_fstat = run_advisor.os.fstat
    temporary_fds = []
    with run_advisor._artifact_directory(candidate) as directory_fd:
        path, reserved = run_advisor._reserve_artifact(candidate, directory_fd)

        def capture_open(name, *args, **kwargs):
            fd = original_open(name, *args, **kwargs)
            if str(name).startswith(".advisor-"):
                temporary_fds.append(fd)
            return fd

        def fail_fstat(fd):
            if fd in temporary_fds:
                raise OSError("fstat failed")
            return original_fstat(fd)

        def fail_fdopen(fd, *args, **kwargs):
            assert fd in temporary_fds
            raise OSError("fdopen failed")

        monkeypatch.setattr(run_advisor.os, "open", capture_open)
        monkeypatch.setattr(run_advisor.os, failure, fail_fstat if failure == "fstat" else fail_fdopen)
        with pytest.raises(OSError, match=f"{failure} failed"):
            run_advisor._atomic_write(path, "review", directory_fd, reserved[path.name])
        assert len(temporary_fds) == 1
        with pytest.raises(OSError) as exc:
            original_fstat(temporary_fds[0])
        assert exc.value.errno == errno.EBADF
        assert not list(path.parent.glob(".advisor-*"))
        assert path.read_text() == ""


@pytest.mark.parametrize("failure", ["write", "replace", "directory_swap"])
def test_atomic_temp_failure_cleanup(tmp_path, monkeypatch, failure):
    candidate = tmp_path / ".second-opinion" / "review.md"
    with run_advisor._artifact_directory(candidate) as directory_fd:
        path, reserved = run_advisor._reserve_artifact(candidate, directory_fd)
        original_verify = run_advisor._verify_directory
        calls = []

        def verify(path, fd):
            calls.append(path)
            if len(calls) == 2:
                if failure == "directory_swap":
                    path.parent.rename(tmp_path / "moved")
                    path.parent.mkdir()
                elif failure == "write":
                    raise OSError("write failed")
            original_verify(path, fd)

        def fail_replace(*args, **kwargs):
            raise OSError("replace failed")

        monkeypatch.setattr(run_advisor, "_verify_directory", verify)
        if failure == "replace":
            monkeypatch.setattr(run_advisor.os, "replace", fail_replace)
        with pytest.raises((OSError, run_advisor.AdvisorError)):
            run_advisor._atomic_write(path, "review", directory_fd, reserved[path.name])
        assert not list(tmp_path.rglob(".advisor-*"))


def test_temp_creation_stays_in_open_directory_during_path_swap(tmp_path, monkeypatch):
    candidate = tmp_path / ".second-opinion" / "review.md"
    original = run_advisor.os.open
    with run_advisor._artifact_directory(candidate) as directory_fd:
        path, reserved = run_advisor._reserve_artifact(candidate, directory_fd)

        def swap_before_creation(name, flags, mode=0o777, *, dir_fd=None):
            assert str(name).startswith(".advisor-")
            candidate.parent.rename(tmp_path / "moved")
            candidate.parent.mkdir()
            fd = original(name, flags, mode, dir_fd=dir_fd)
            assert (tmp_path / "moved" / name).exists()
            assert list(candidate.parent.iterdir()) == []
            return fd

        monkeypatch.setattr(run_advisor.os, "open", swap_before_creation)
        with pytest.raises(run_advisor.AdvisorError, match="unsafe artifact directory"):
            run_advisor._atomic_write(path, "review", directory_fd, reserved[path.name])
        assert not list(tmp_path.rglob(".advisor-*"))


def test_review_published_before_log(tmp_path, monkeypatch):
    original = run_advisor._atomic_write
    calls = []

    def capture(path, *args):
        calls.append(path.suffix)
        return original(path, *args)

    monkeypatch.setattr(run_advisor, "_atomic_write", capture)
    _write_review(tmp_path / ".second-opinion" / "review.md")
    assert calls == [".md", ".log"]


def test_failed_review_publish_leaves_no_log(tmp_path, monkeypatch):
    directory = tmp_path / ".second-opinion"
    original = run_advisor.os.replace

    def fail_review(source, destination, **kwargs):
        if destination.endswith(".md"):
            raise OSError("review publish failed")
        return original(source, destination, **kwargs)

    monkeypatch.setattr(run_advisor.os, "replace", fail_review)
    with pytest.raises(OSError, match="review publish failed"):
        _write_review(directory / "review.md")
    assert list(directory.iterdir()) == []
