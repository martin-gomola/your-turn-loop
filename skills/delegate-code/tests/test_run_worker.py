from __future__ import annotations

import errno
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest


SCRIPT_PATH = Path(__file__).parents[1] / "scripts" / "run_worker.py"
SPEC = importlib.util.spec_from_file_location("delegate_run_worker", SCRIPT_PATH)
assert SPEC and SPEC.loader
rw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rw)

# One fake CLI for all three workers; it dispatches on its own file name and FAKE_MODE.
FAKE_WORKER = r'''
import json, os, sys, time
from pathlib import Path

name = Path(sys.argv[0]).name
args = sys.argv[1:]
mode = os.environ.get("FAKE_MODE", "ok")
log = os.environ.get("FAKE_ARGV_LOG")
if log:
    with open(log, "a") as handle:
        handle.write(json.dumps([name, *args]) + "\n")
stdin_log = os.environ.get("FAKE_STDIN_LOG")
if stdin_log:
    Path(stdin_log).write_text(sys.stdin.read())
resumed = "resume" in args or "--resume" in args or "--conversation" in args
if mode == "denylog":
    sys.stderr.write('a tool required the "command" permission that headless mode cannot prompt for\n')
if mode == "hang":
    if os.fork() == 0:
        os.setsid()  # escapes the process group and keeps stdout/stderr open
        Path(os.environ["FAKE_GRANDCHILD_PID"]).write_text(str(os.getpid()))
        time.sleep(60)
        os._exit(0)
    time.sleep(60)
Path("feature.txt").write_text("resumed\n" if resumed else "first\n")
message = "" if mode == "empty" or (name == "agy" and mode == "denylog") else (
    "Did the work.\n\n**Status:** DONE\n\n**Outcome:** Added feature.txt; check passed.\n\n**Next step:** none\n"
)
if name == "codex":
    print(json.dumps({"type": "thread.started", "thread_id": "thread-1"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "pytest -q"}}))
    if os.environ.get("FAKE_USAGE"):
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 10}}))
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "cached_input_tokens": 20, "output_tokens": "bad"}}))
    Path(args[args.index("-o") + 1]).write_text(message)
    sys.exit(3 if mode == "fail" else 0)
if name == "claude":
    sys.stdin.read()
    if mode == "malformed":
        print("not json")
        sys.exit(0)
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "sess-1"}))
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Edit", "input": {"file_path": "feature.txt"}}]}}))
    print(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}))
    if os.environ.get("FAKE_USAGE") == "huge":
        # 1e309 parses as float inf; json.dumps cannot write it, so splice it in raw.
        print(json.dumps({"type": "result", "result": message, "session_id": "sess-1", "subtype": "success",
                          "num_turns": 2.5, "total_cost_usd": "HUGE",
                          "usage": {"input_tokens": "HUGE", "output_tokens": 5}})
              .replace('"HUGE"', "1e309"))
        sys.exit(0)
    print(json.dumps({
        "type": "result",
        "result": message,
        "session_id": "sess-1",
        "is_error": mode == "budget",
        "subtype": "error_max_budget_usd" if mode == "budget" else "success",
        "stop_reason": "refusal" if mode == "refusal" else "end_turn",
        **({"num_turns": 7, "total_cost_usd": 0.42, "usage": {
            "input_tokens": 12, "cache_creation_input_tokens": 300, "cache_read_input_tokens": 4000, "output_tokens": 900,
        }} if os.environ.get("FAKE_USAGE") else {}),
    }))
    sys.exit(0)
if name == "agy":
    assert any(a.startswith("-p=") for a in args)
    denied = [{"action": "command(npm)"}] if mode == "denied" else []
    print(json.dumps({
        "response": "" if denied else message,
        "conversation_id": "conv-2" if resumed else "conv-1",
        "denied_actions": denied,
    }))
'''


def run_git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    root = tmp_path.resolve()
    repo = root / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("hello\n")
    run_git(repo, "add", "README.md")
    run_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")  # pii:allow
    (repo / ".git" / "info" / "exclude").write_text(".delegate-code/\n")
    task = root / "task"
    task.mkdir()
    (task / "brief.md").write_text("Add feature.txt.\n")
    (task / "fix.md").write_text("Also say resumed.\n")
    bin_dir = root / "bin"
    bin_dir.mkdir()
    for name in rw.WORKERS:
        fake = bin_dir / name
        fake.write_text(f"#!{sys.executable}\n{FAKE_WORKER}")
        fake.chmod(0o755)
    monkeypatch.setenv("FAKE_ARGV_LOG", str(root / "argv.log"))
    monkeypatch.setattr(rw, "TERM_GRACE_SECONDS", 0.5)
    return {"root": root, "repo": repo, "task": task, "bin": bin_dir}


def call(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, dict]:
    code = rw.main(list(argv))
    out = capsys.readouterr().out.strip().splitlines()
    return code, json.loads(out[-1])


def start(env: dict[str, Path], capsys, worker: str = "codex", slug: str = "feat", *extra: str) -> tuple[int, dict]:
    return call(
        capsys,
        "start",
        "--slug", slug,
        "--worker", worker,
        "--brief-file", str(env["task"] / "brief.md"),
        "--task-dir", str(env["task"]),
        "--repo-root", str(env["repo"]),
        "--binary", str(env["bin"] / worker),
        *extra,
    )


# ---------------------------------------------------------------- command building


def test_codex_commands_restricted_full_and_resume(tmp_path: Path) -> None:
    task = tmp_path
    last = str(task.resolve() / "last.md")
    assert rw.build_command("codex", "/bin/codex", full_access=False, task=task) == [
        "/bin/codex", "exec", "--sandbox", "workspace-write", "--json", "-o", last, "-",
    ]
    full = rw.build_command("codex", "/bin/codex", full_access=True, task=task, model="gpt-5", effort="high")
    assert full == [
        "/bin/codex", "exec", "--dangerously-bypass-approvals-and-sandbox", "--json", "-o", last,
        "--model", "gpt-5", "-c", 'model_reasoning_effort="high"', "-",
    ]
    resumed = rw.build_command("codex", "/bin/codex", full_access=False, task=task, resume_id="thread-1")
    assert resumed == [
        "/bin/codex", "exec", "resume", "-c", 'sandbox_mode="workspace-write"', "--json", "-o", last, "thread-1", "-",
    ]
    assert "--dangerously-bypass-approvals-and-sandbox" in rw.build_command(
        "codex", "/bin/codex", full_access=True, task=task, resume_id="thread-1"
    )
    with pytest.raises(rw.RunnerError, match="only for claude"):
        rw.build_command("codex", "/bin/codex", full_access=False, task=task, max_budget_usd=2)
    with pytest.raises(rw.RunnerError, match="not supported for codex"):
        rw.build_command("codex", "/bin/codex", full_access=False, task=task, allow_tools=["Bash(npm test)"])


def test_claude_commands_restricted_full_budget_and_resume(tmp_path: Path) -> None:
    restricted = rw.build_command(
        "claude", "/bin/claude", full_access=False, task=tmp_path,
        allow_tools=["Bash(npm test)", "Bash(npm run lint)"], model="opus", effort="medium", max_budget_usd=2,
    )
    assert restricted == [
        "/bin/claude", "-p", "--permission-mode", "acceptEdits",
        "--allowedTools", "Bash(npm test)", "--allowedTools", "Bash(npm run lint)",
        "--output-format", "stream-json", "--verbose", "--model", "opus", "--effort", "medium", "--max-budget-usd", "2",
    ]
    full = rw.build_command("claude", "/bin/claude", full_access=True, task=tmp_path, resume_id="sess-1")
    assert full == [
        "/bin/claude", "-p", "--permission-mode", "bypassPermissions", "--output-format", "stream-json", "--verbose",
        "--resume", "sess-1",
    ]
    with pytest.raises(rw.RunnerError, match="restricted mode"):
        rw.build_command("claude", "/bin/claude", full_access=True, task=tmp_path, allow_tools=["Bash(ls)"])


def test_agy_commands_restricted_full_and_resume(tmp_path: Path) -> None:
    restricted = rw.build_command(
        "agy", "/bin/agy", full_access=False, task=tmp_path, timeout_seconds=900,
        prompt="Do it", allow_tools=["npm", "command(pytest)"], effort="low",
    )
    assert restricted == [
        "/bin/agy", "--mode", "accept-edits", "--sandbox",
        "--settings", '{"permissions":{"allow":["command(npm)","command(pytest)"]}}',
        "--print-timeout", "900s", "--output-format", "json", "--effort", "low", "-p=Do it",
    ]
    full = rw.build_command("agy", "/bin/agy", full_access=True, task=tmp_path, prompt="Fix", resume_id="conv-1")
    assert full == [
        "/bin/agy", "--conversation", "conv-1", "--dangerously-skip-permissions",
        "--print-timeout", "1800s", "--output-format", "json", "-p=Fix",
    ]
    with pytest.raises(rw.RunnerError, match="only for claude"):
        rw.build_command("agy", "/bin/agy", full_access=False, task=tmp_path, max_budget_usd=1)
    with pytest.raises(rw.RunnerError, match="program name"):
        rw.build_command("agy", "/bin/agy", full_access=False, task=tmp_path, allow_tools=["npm test; rm"])


def test_rejects_invalid_model_effort_slug_and_session() -> None:
    with pytest.raises(rw.RunnerError, match="--model"):
        rw.build_command("claude", "/bin/claude", full_access=False, task=Path("."), model="bad model")
    with pytest.raises(rw.RunnerError, match="--effort"):
        rw.build_command("claude", "/bin/claude", full_access=False, task=Path("."), effort="huge")
    with pytest.raises(rw.RunnerError, match="session id"):
        rw.build_command("claude", "/bin/claude", full_access=False, task=Path("."), resume_id="-rm")
    for slug in ("../x", "a..b", "-x", "a/b", "", "x" * 65, "foo.review", "foo.run", "foo.lock"):
        with pytest.raises(rw.RunnerError, match="--slug"):
            rw.check_slug(slug)


# ---------------------------------------------------------------- start preconditions


def test_start_rejects_unignored_delegate_dir(env, capsys) -> None:
    (env["repo"] / ".git" / "info" / "exclude").write_text("")
    code, out = start(env, capsys)
    assert code == rw.ERROR_EXIT_CODE and "not ignored" in out["error"]
    assert not (env["repo"] / ".delegate-code").exists()


def test_start_rejects_invalid_slug_and_task_inside_repo(env, capsys) -> None:
    code, out = start(env, capsys, "codex", "../escape")
    assert code == rw.ERROR_EXIT_CODE and "--slug" in out["error"]
    inner = env["repo"] / "tmp-task"
    inner.mkdir()
    code, out = call(
        capsys, "start", "--slug", "feat", "--worker", "codex",
        "--brief-file", str(env["task"] / "brief.md"), "--task-dir", str(inner),
        "--repo-root", str(env["repo"]), "--binary", str(env["bin"] / "codex"),
    )
    assert code == rw.ERROR_EXIT_CODE and "outside the repository" in out["error"]
    assert run_git(env["repo"], "branch", "--list", "delegate-code/*") == ""


def test_start_rejects_symlinked_delegate_dir_and_task_file(env, capsys, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (env["task"] / "last.md").symlink_to(outside / "stolen.md")
    code, out = start(env, capsys)
    assert code == rw.ERROR_EXIT_CODE and "escapes" in out["error"]
    (env["task"] / "last.md").unlink()
    (env["repo"] / ".delegate-code").symlink_to(outside)
    code, out = start(env, capsys)
    assert code == rw.ERROR_EXIT_CODE and "escapes" in out["error"]


def test_start_rejects_existing_branch_and_budget_for_codex(env, capsys) -> None:
    code, out = start(env, capsys, "codex", "feat", "--max-budget-usd", "2")
    assert code == rw.ERROR_EXIT_CODE and "only for claude" in out["error"]
    run_git(env["repo"], "branch", "delegate-code/feat")
    code, out = start(env, capsys)
    assert code == rw.ERROR_EXIT_CODE and "already exists" in out["error"]


# ---------------------------------------------------------------- end to end


def test_codex_start_resume_bundle_apply_cleanup(env, capsys) -> None:
    repo = env["repo"]
    code, out = start(env, capsys)
    assert code == 0, out
    assert out["status"] == "ok" and out["session_id"] == "thread-1"
    assert (out["worker_status"], out["next_step"]) == ("DONE", "none")
    assert out["outcome"].startswith("Added feature.txt")
    worktree = repo / ".delegate-code" / "feat"
    assert out["worktree"] == str(worktree) and out["branch"] == "delegate-code/feat"
    note = rw.read_note(rw.Layout(repo, "feat"))
    assert note["worker"] == "codex" and note["access"] == "restricted" and note["status"] == "ok"
    assert note["task"] == str(env["task"]) and note["pid"].isdigit() and note["timeout_seconds"] == "1800"
    argv = json.loads((env["root"] / "argv.log").read_text().splitlines()[0])
    assert argv[1:4] == ["exec", "--sandbox", "workspace-write"]

    code, out = call(capsys, "resume", "--slug", "feat", "--fix-file", str(env["task"] / "fix.md"),
                     "--repo-root", str(repo), "--binary", str(env["bin"] / "codex"), "--effort", "high")
    assert code == 0 and out["status"] == "ok"
    argv = json.loads((env["root"] / "argv.log").read_text().splitlines()[1])
    assert argv[1:5] == ["exec", "resume", "-c", 'sandbox_mode="workspace-write"']
    assert argv[-2:] == ["thread-1", "-"] and 'model_reasoning_effort="high"' in argv

    code, status = call(capsys, "status", "--repo-root", str(repo))
    entry = status["delegations"][0]
    assert entry["state"] == "finished" and entry["changed_files"] == ["feature.txt"]
    assert entry["last_event"] == {"type": "item.completed", "summary": "pytest -q"}

    code, bundle = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == 0 and bundle["changed_files"] == ["feature.txt"] and bundle["main_checkout_dirty"] is False
    review = repo / ".delegate-code" / "feat.review"
    assert (review / "brief.md").read_text() == "Add feature.txt.\n"
    assert "**Status:** DONE" in (review / "final.md").read_text()
    assert "+resumed" in (review / "diff.patch").read_text()

    code, out = call(capsys, "apply", "--slug", "feat", "--expected-fingerprint", bundle["fingerprint"],
                     "--repo-root", str(repo))
    assert code == rw.ERROR_EXIT_CODE and "--confirm" in out["error"]

    (worktree / "feature.txt").write_text("changed after review\n")
    code, out = call(capsys, "apply", "--slug", "feat", "--expected-fingerprint", bundle["fingerprint"],
                     "--confirm", "--repo-root", str(repo))
    assert code == rw.ERROR_EXIT_CODE and "fingerprint mismatch" in out["error"]
    assert not (repo / "feature.txt").exists()

    code, bundle = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    code, out = call(capsys, "apply", "--slug", "feat", "--expected-fingerprint", bundle["fingerprint"],
                     "--confirm", "--repo-root", str(repo))
    assert code == 0 and out["status"] == "applied"
    assert (repo / "feature.txt").read_text() == "changed after review\n"
    assert worktree.is_dir()  # apply never removes the worktree

    code, out = call(capsys, "cleanup", "--slug", "feat", "--repo-root", str(repo))
    assert code == rw.ERROR_EXIT_CODE and "--confirm" in out["error"]
    code, out = call(capsys, "cleanup", "--slug", "feat", "--confirm", "--repo-root", str(repo))
    assert code == 0 and out["status"] == "cleaned"
    assert not worktree.exists() and not review.exists()
    assert not (repo / ".delegate-code" / "feat.run").exists()
    assert run_git(repo, "branch", "--list", "delegate-code/feat") == ""


@pytest.mark.parametrize("existing", [False, True])
def test_start_records_exact_worktree_base_commit(env, capsys, existing) -> None:
    repo = env["repo"]
    layout = rw.Layout(repo, "feat")
    base = run_git(repo, "rev-parse", "HEAD").strip()
    extra = []
    if existing:
        run_git(repo, "worktree", "add", "-q", "-b", layout.branch, str(layout.worktree), "HEAD")
        run_git(layout.worktree, "-c", "user.name=t", "-c", "user.email=t@example.invalid",  # pii:allow
                "commit", "--allow-empty", "-qm", "worktree baseline")
        base = run_git(layout.worktree, "rev-parse", "HEAD").strip()
        assert base != run_git(repo, "rev-parse", "HEAD").strip()
        extra = ["--existing-worktree"]
    assert start(env, capsys, "codex", "feat", *extra)[0] == 0
    assert rw.read_note(layout)["base_commit"] == base
    assert rw.FINGERPRINT.fullmatch(base)


@pytest.mark.parametrize("command", ["bundle", "apply"])
def test_moved_head_with_identical_fingerprint_is_rejected(env, capsys, command) -> None:
    repo = env["repo"]
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(repo, "feat")
    (layout.worktree / "README.md").write_text("reviewed change\n")
    code, bundle = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == 0
    base = rw.read_note(layout)["base_commit"]
    run_git(layout.worktree, "add", "README.md")
    run_git(layout.worktree, "-c", "user.name=t", "-c", "user.email=t@example.invalid",  # pii:allow
            "commit", "-qm", "move HEAD without changing working tree")
    head = run_git(layout.worktree, "rev-parse", "HEAD").strip()
    assert head != base
    assert rw.fingerprint(layout) == bundle["fingerprint"]
    extra = ["--confirm", "--expected-fingerprint", bundle["fingerprint"]] if command == "apply" else []
    code, out = call(capsys, command, "--slug", "feat", "--repo-root", str(repo), *extra)
    assert code == rw.ERROR_EXIT_CODE and "worktree HEAD moved since start" in out["error"]
    assert f"base_commit {base}" in out["error"] and f"current HEAD {head}" in out["error"]
    assert "Main checkout not modified" in out["error"]
    assert run_git(repo, "rev-parse", "HEAD").strip() == base
    assert run_git(repo, "status", "--porcelain") == ""
    assert (repo / "README.md").read_text() == "hello\n"
    assert not (repo / "feature.txt").exists()


@pytest.mark.parametrize("bad", ["", "HEAD", "abc123", "--help", "g" * 40, "a" * 41])
def test_invalid_recorded_base_commit_is_rejected(env, capsys, bad) -> None:
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    note = rw.read_note(layout)
    note["base_commit"] = bad
    rw.write_note(layout, note)
    for command in ("bundle", "apply"):
        extra = ["--confirm", "--expected-fingerprint", rw.fingerprint(layout)] if command == "apply" else []
        code, out = call(capsys, command, "--slug", "feat", "--repo-root", str(env["repo"]), *extra)
        assert code == rw.ERROR_EXIT_CODE and "invalid base_commit" in out["error"]
    assert not (env["repo"] / "feature.txt").exists()


def test_legacy_note_without_base_commit_can_bundle_and_apply(env, capsys) -> None:
    repo = env["repo"]
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(repo, "feat")
    note = rw.read_note(layout)
    note.pop("base_commit")
    rw.write_note(layout, note)
    assert rw.resolve_base_commit(layout, note) == "HEAD"
    code, bundle = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == 0 and bundle["changed_files"] == ["feature.txt"]
    code, out = call(capsys, "apply", "--slug", "feat", "--repo-root", str(repo),
                     "--confirm", "--expected-fingerprint", bundle["fingerprint"])
    assert code == 0 and out["status"] == "applied"
    assert (repo / "feature.txt").read_text() == "first\n"


@pytest.mark.parametrize("remove_note", [False, True])
@pytest.mark.parametrize("remove_task", [False, True])
def test_apply_succeeds_after_task_directory_is_deleted(env, capsys, remove_note, remove_task) -> None:
    repo = env["repo"]
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(repo, "feat")
    code, bundle = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == 0
    if remove_task:
        shutil.rmtree(env["task"])
    if remove_note:
        layout.note.unlink()
    code, out = call(capsys, "apply", "--slug", "feat", "--repo-root", str(repo),
                     "--confirm", "--expected-fingerprint", bundle["fingerprint"])
    assert code == 0 and out["status"] == "applied"
    assert out["fingerprint"] == bundle["fingerprint"]
    assert (repo / "feature.txt").read_text() == "first\n"
    if remove_note:
        assert not layout.note.exists()
    else:
        assert rw.read_note(layout)["applied_fingerprint"] == bundle["fingerprint"]
        assert rw.inspect(layout)["state"] == "finished"
        code, out = call(capsys, "cleanup", "--slug", "feat", "--repo-root", str(repo), "--confirm")
        assert code == 0 and out["previous_state"] == "finished"


@pytest.mark.parametrize("final", ["missing", "empty"])
def test_apply_records_finished_state_after_timeout_without_final(env, capsys, final) -> None:
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    note = rw.read_note(layout)
    note.update(pid="", started="2020-01-01T00:00:00Z", timeout_seconds="1")
    rw.write_note(layout, note)
    last = env["task"] / "last.md"
    last.unlink()
    if final == "empty":
        last.touch()
    assert rw.inspect(layout)["state"] == "abandoned"
    tree = rw.fingerprint(layout)
    code, out = call(capsys, "apply", "--slug", "feat", "--repo-root", str(env["repo"]),
                     "--confirm", "--expected-fingerprint", tree)
    assert code == 0 and out["status"] == "applied"
    assert rw.read_note(layout)["applied_fingerprint"] == tree
    assert rw.inspect(layout)["state"] == "finished"


def test_failed_apply_does_not_record_fingerprint(env, capsys) -> None:
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    (env["repo"] / "feature.txt").write_text("conflict\n")
    code, out = call(capsys, "apply", "--slug", "feat", "--repo-root", str(env["repo"]),
                     "--confirm", "--expected-fingerprint", rw.fingerprint(layout))
    assert code == rw.ERROR_EXIT_CODE and "git apply" in out["error"]
    assert "applied_fingerprint" not in rw.read_note(layout)


def test_apply_note_write_error_does_not_fail_successful_apply(env, capsys, monkeypatch) -> None:
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    tree = rw.fingerprint(layout)

    def fail_note(*args):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(rw, "write_note", fail_note)
    code, out = call(capsys, "apply", "--slug", "feat", "--repo-root", str(env["repo"]),
                     "--confirm", "--expected-fingerprint", tree)
    assert code == 0 and out["status"] == "applied" and out["fingerprint"] == tree
    assert (env["repo"] / "feature.txt").read_text() == "first\n"


def test_apply_rereads_note_under_lock(env, capsys, monkeypatch) -> None:
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    tree = rw.fingerprint(layout)
    lock = rw.delegation_lock

    @rw.contextlib.contextmanager
    def concurrent_update(layout):
        with lock(layout):
            current = rw.read_note(layout)
            current["last_check"] = '{"passed":true}'
            rw.write_note(layout, current)
            yield

    monkeypatch.setattr(rw, "delegation_lock", concurrent_update)
    code, out = call(capsys, "apply", "--slug", "feat", "--repo-root", str(env["repo"]),
                     "--confirm", "--expected-fingerprint", tree)
    assert code == 0 and out["status"] == "applied"
    current = rw.read_note(layout)
    assert current["applied_fingerprint"] == tree
    assert current["last_check"] == '{"passed":true}'


@pytest.mark.parametrize("worker,mode,status", [("codex", "empty", "empty"), ("claude", "malformed", "failed")])
def test_failed_resume_after_apply_clears_applied_state(env, capsys, monkeypatch, worker, mode, status) -> None:
    assert start(env, capsys, worker)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    tree = rw.fingerprint(layout)
    code, out = call(capsys, "apply", "--slug", "feat", "--repo-root", str(env["repo"]),
                     "--confirm", "--expected-fingerprint", tree)
    assert code == 0 and rw.read_note(layout)["applied_fingerprint"] == tree
    monkeypatch.setenv("FAKE_MODE", mode)
    code, out = resume(env, capsys, "feat", worker)
    assert code == rw.STATUS_EXIT_CODES[status] and out["status"] == status
    assert "applied_fingerprint" not in rw.read_note(layout)
    assert rw.inspect(layout)["state"] == "unknown"


@pytest.mark.parametrize("applied,live,expected", [
    ("a" * 40, False, "finished"), ("b" * 64, False, "finished"),
    ("bad", False, "abandoned"), ("a" * 40, True, "running"),
])
def test_applied_state_requires_valid_fingerprint_and_idle_process(env, applied, live, expected) -> None:
    write_note(env["repo"], "feat", env["task"], applied_fingerprint=applied,
               pid=str(os.getpid()) if live else "", started="2020-01-01T00:00:00Z", timeout_seconds="1")
    assert rw.inspect(rw.Layout(env["repo"], "feat"))["state"] == expected


@pytest.mark.parametrize("source", ["config", "env", "textconv"])
def test_bundle_delta_and_apply_disable_external_diff_helpers(env, capsys, monkeypatch, source) -> None:
    repo = env["repo"]
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(repo, "feat")
    marker = env["root"] / "helper-ran"
    helper = env["bin"] / "hostile-diff"
    helper.write_text(f"#!{sys.executable}\nfrom pathlib import Path\n"
                      f"Path({str(marker)!r}).touch()\nprint('corrupted diff')\n")
    helper.chmod(0o755)
    if source == "config":
        run_git(layout.worktree, "config", "diff.external", str(helper))
    elif source == "env":
        monkeypatch.setenv("GIT_EXTERNAL_DIFF", str(helper))
    else:
        (repo / ".git" / "info" / "attributes").write_text("* diff=hostile\n")
        run_git(layout.worktree, "config", "diff.hostile.textconv", str(helper))
    (layout.worktree / "README.md").write_text("first edit\n")
    code, first = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == 0
    (layout.worktree / "README.md").write_text("second edit\n")
    code, second = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo),
                        "--since-fingerprint", first["fingerprint"])
    assert code == 0 and second["delta_files"] == ["README.md"]
    assert second["changed_files"] == ["README.md", "feature.txt"]
    assert second["diff_stats"]["totals"] == {"files": 2, "insertions": 2, "deletions": 1, "binary_files": 0}
    assert b"+second edit" in (layout.review / "diff.patch").read_bytes()
    assert b"-first edit\n+second edit" in (layout.review / "delta.patch").read_bytes()
    code, out = call(capsys, "apply", "--slug", "feat", "--repo-root", str(repo),
                     "--confirm", "--expected-fingerprint", second["fingerprint"])
    assert code == 0 and out["changed_files"] == ["README.md", "feature.txt"]
    assert (repo / "README.md").read_text() == "second edit\n"
    assert (repo / "feature.txt").read_text() == "first\n"
    assert not marker.exists()


def test_agy_resume_updates_conversation_and_denied_is_permission(env, capsys, monkeypatch) -> None:
    code, out = start(env, capsys, "agy", "agy-task", "--allow-tool", "npm")
    assert code == 0 and out["session_id"] == "conv-1"
    argv = json.loads((env["root"] / "argv.log").read_text().splitlines()[0])
    assert "--sandbox" in argv and '{"permissions":{"allow":["command(npm)"]}}' in argv
    assert argv[-1].startswith("-p=Add feature.txt.\n\nTime limit: 1800s")

    monkeypatch.setenv("FAKE_MODE", "denied")
    code, out = call(capsys, "resume", "--slug", "agy-task", "--fix-file", str(env["task"] / "fix.md"),
                     "--repo-root", str(env["repo"]), "--binary", str(env["bin"] / "agy"), "--allow-tool", "pytest")
    assert code == rw.STATUS_EXIT_CODES["permission"] and out["status"] == "permission"
    assert out["session_id"] == "conv-2" and out["denied_actions"]
    argv = json.loads((env["root"] / "argv.log").read_text().splitlines()[1])
    assert argv[1:3] == ["--conversation", "conv-1"]
    assert '{"permissions":{"allow":["command(npm)","command(pytest)"]}}' in argv
    note = rw.read_note(rw.Layout(env["repo"], "agy-task"))
    assert note["session_id"] == "conv-2" and note["status"] == "permission"


def test_resume_requires_run_note_and_session(env, capsys) -> None:
    code, out = call(capsys, "resume", "--slug", "nope", "--fix-file", str(env["task"] / "fix.md"),
                     "--repo-root", str(env["repo"]))
    assert code == rw.ERROR_EXIT_CODE and "run note missing" in out["error"]


@pytest.mark.parametrize(
    ("worker", "mode", "expected"),
    [
        ("claude", "ok", "ok"),
        ("claude", "empty", "empty"),
        ("claude", "refusal", "refusal"),
        ("claude", "budget", "failed"),
        ("claude", "malformed", "failed"),
        ("codex", "fail", "failed"),
        ("codex", "empty", "empty"),
        ("agy", "denied", "permission"),
        ("agy", "denylog", "permission"),
        ("codex", "denylog", "ok"),
        ("claude", "denylog", "ok"),
    ],
)
def test_start_classifies_run_status(env, capsys, monkeypatch, worker, mode, expected) -> None:
    monkeypatch.setenv("FAKE_MODE", mode)
    code, out = start(env, capsys, worker)
    assert out["status"] == expected
    assert code == rw.STATUS_EXIT_CODES[expected]
    if mode == "denylog":
        log = (env["task"] / "worker.log").read_text()
        assert all(marker in log for marker in rw.PERMISSION_DENIAL_MARKERS)
    if expected != "ok":
        assert code != 0
    if mode == "empty":
        assert out["worker_status"] is None and out["outcome"] is None and out["next_step"] is None


def test_timeout_kills_group_and_never_hangs_on_detached_child(env, capsys, monkeypatch) -> None:
    grandchild = env["root"] / "grandchild.pid"
    monkeypatch.setenv("FAKE_MODE", "hang")
    monkeypatch.setenv("FAKE_GRANDCHILD_PID", str(grandchild))
    began = time.monotonic()
    try:
        code, out = start(env, capsys, "claude", "slow", "--timeout-seconds", "1")
    finally:
        for _ in range(50):
            if grandchild.exists() and grandchild.read_text():
                try:
                    os.kill(int(grandchild.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass
                break
            time.sleep(0.1)
    assert time.monotonic() - began < 15
    assert out["status"] == "timeout" and code == 124 and out["exit_code"] == 124


@pytest.mark.parametrize("ignore_term", [False, True])
def test_normal_exit_kills_background_child(env, ignore_term) -> None:
    child_pid = env["root"] / "child.pid"
    finished = env["root"] / "child.finished"
    handler = "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignore_term else (
        "def stop(signum, frame):\n"
        "    time.sleep(0.05)\n"
        f"    Path({str(finished)!r}).write_text('graceful exit')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
    )
    child_code = (
        "import os, signal, sys, time; from pathlib import Path\n"
        f"{handler}"
        "os.write(1, b'alive\\n'); "
        f"Path({str(child_pid)!r}).write_text(str(os.getpid()))\n"
        "while True: os.write(1, b'alive\\n'); time.sleep(0.01)\n"
    )
    worker_code = (
        "import subprocess, sys, time; from pathlib import Path\n"
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}])\n"
        f"ready = Path({str(child_pid)!r})\n"
        "deadline = time.monotonic() + 5\n"
        "while not (ready.exists() and ready.read_text()) and time.monotonic() < deadline: time.sleep(0.01)\n"
        "assert ready.read_text()\n"
    )
    try:
        assert rw.run_watched([sys.executable, "-c", worker_code], env["root"], None,
                              env["root"] / "stdout", env["root"] / "stderr", 10) == (0, False)
        # A SIGTERM-ignoring live child would keep writing after the worker exited.
        time.sleep(0.05)  # Allow delivery of SIGKILL before observing the heartbeat.
        before = (env["root"] / "stdout").read_bytes()
        assert before.startswith(b"alive\n")
        time.sleep(0.2)
        assert (env["root"] / "stdout").read_bytes() == before
        assert finished.exists() is not ignore_term
    finally:
        if child_pid.exists():
            try:
                os.kill(int(child_pid.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_normal_exit_with_no_descendants_does_not_wait(monkeypatch) -> None:
    process = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    assert process.wait(timeout=5) == 0

    def unexpected_sleep(seconds):
        pytest.fail("an empty process group must not wait for cleanup grace")

    monkeypatch.setattr(rw.time, "sleep", unexpected_sleep)
    rw.stop_group(process)


def test_classify_precedence() -> None:
    assert rw.classify(0, True, {"message": "done"}) == "timeout"
    assert rw.classify(124, False, {"message": "done"}) == "timeout"
    assert rw.classify(0, False, {"message": "", "denied": [1]}) == "permission"
    log = 'tool required the "command" permission that headless mode cannot prompt for'
    assert rw.classify(0, False, {"message": ""}, log) == "permission"
    assert rw.classify(0, False, {"message": "no", "refused": True}) == "refusal"
    assert rw.classify(2, False, {"message": "done"}) == "failed"
    assert rw.classify(0, False, {"message": "  \n"}) == "empty"
    assert rw.classify(0, False, {"message": "done"}) == "ok"


@pytest.mark.parametrize("worker", ["", "agy", "codex", "claude"])
def test_classify_denial_markers_are_provider_and_result_specific(worker) -> None:
    log = " ".join(rw.PERMISSION_DENIAL_MARKERS)
    assert rw.classify(0, False, {"message": "done"}, log, worker) == "ok"
    expected = "permission" if worker in ("", "agy") else "empty"
    assert rw.classify(0, False, {"message": " \n"}, log, worker) == expected
    expected = "permission" if worker in ("", "agy") else "failed"
    assert rw.classify(1, False, {"message": "done"}, log, worker) == expected
    assert rw.classify(0, False, {"message": "done", "denied": [1]}, "", worker) == "permission"


def test_handoff_fields_absent_and_present() -> None:
    assert rw.handoff_fields("no ending") == {"worker_status": None, "outcome": None, "next_step": None}
    fields = rw.handoff_fields("**Status:** BLOCKED\n\n**Outcome:** x.\n\n**Next step:** answer: y")
    assert fields == {"worker_status": "BLOCKED", "outcome": "x.", "next_step": "answer: y"}


# ---------------------------------------------------------------- status and cleanup states


def write_note(repo: Path, slug: str, task: Path, **values: str) -> None:
    base = repo / ".delegate-code"
    base.mkdir(exist_ok=True)
    note = {"worker": "codex", "task": str(task), "access": "restricted", "session_id": "",
            "started": rw.now_utc(), "pid": "", "status": "running", "timeout_seconds": "1800", **values}
    (base / f"{slug}.run").write_text("".join(f"{k}={v}\n" for k, v in note.items()))


def test_status_states_and_cleanup_refusals(env, capsys, tmp_path: Path) -> None:
    repo = env["repo"]
    sleeper = subprocess.Popen(["sleep", "30"])
    dead = subprocess.Popen(["true"])
    dead.wait()
    finished_task = tmp_path / "finished"
    finished_task.mkdir()
    (finished_task / "last.md").write_text("**Status:** DONE\n")
    empty_task = tmp_path / "empty"
    empty_task.mkdir()
    try:
        write_note(repo, "live", empty_task, pid=str(sleeper.pid))
        write_note(repo, "done", finished_task, pid=str(dead.pid))
        write_note(repo, "old", empty_task, pid=str(dead.pid), started="2020-01-01T00:00:00Z", timeout_seconds="1")
        write_note(repo, "young", empty_task, pid=str(dead.pid))
        write_note(repo, "failed", empty_task, pid=str(dead.pid), status="failed")
        (repo / ".delegate-code" / "orphan").mkdir()
        before = sorted(p.name for p in (repo / ".delegate-code").iterdir())

        code, out = call(capsys, "status", "--repo-root", str(repo))
        states = {d["slug"]: d["state"] for d in out["delegations"]}
        assert states == {"live": "running", "done": "finished", "old": "abandoned",
                          "young": "unknown", "failed": "unknown", "orphan": "unknown"}
        failed = next(d for d in out["delegations"] if d["slug"] == "failed")
        assert failed["run_status"] == "failed"  # recorded status never promotes the state
        assert sorted(p.name for p in (repo / ".delegate-code").iterdir()) == before  # read-only

        code, out = call(capsys, "status", "--slug", "done", "--repo-root", str(repo))
        assert [d["slug"] for d in out["delegations"]] == ["done"]

        for slug, state in (("live", "running"), ("orphan", "unknown"), ("young", "unknown"), ("failed", "unknown")):
            code, out = call(capsys, "cleanup", "--slug", slug, "--confirm", "--repo-root", str(repo))
            assert code == rw.ERROR_EXIT_CODE and f"state is {state}" in out["error"]
        assert (repo / ".delegate-code" / "orphan").is_dir()
        assert (repo / ".delegate-code" / "live.run").is_file()

        code, out = call(capsys, "cleanup", "--slug", "old", "--confirm", "--repo-root", str(repo))
        assert code == 0 and out["previous_state"] == "abandoned"
        assert not (repo / ".delegate-code" / "old.run").exists()
    finally:
        sleeper.kill()
        sleeper.wait()


# ---------------------------------------------------------------- QA regressions


def test_review_slug_rejected_on_cli(env, capsys) -> None:
    code, out = start(env, capsys, "codex", "foo.review")
    assert code == rw.ERROR_EXIT_CODE and "--slug" in out["error"]


def test_symlinked_slug_cannot_clean_up_another_worktree(env, capsys) -> None:
    repo = env["repo"]
    assert start(env, capsys, "codex", "beta")[0] == 0
    base = repo / ".delegate-code"
    (base / "alpha").symlink_to(base / "beta")
    (base / "alpha.run").write_text((base / "beta.run").read_text())
    code, out = call(capsys, "cleanup", "--slug", "alpha", "--confirm", "--repo-root", str(repo))
    assert code == rw.ERROR_EXIT_CODE and "symlink" in out["error"]
    assert (base / "beta").is_dir() and run_git(repo, "branch", "--list", "delegate-code/beta").strip()


def test_plain_directory_cannot_apply_or_stage_main_checkout(env, capsys) -> None:
    repo = env["repo"]
    (repo / ".delegate-code" / "foo").mkdir(parents=True)
    (repo / "README.md").write_text("main checkout edit\n")
    code, out = call(capsys, "apply", "--slug", "foo", "--expected-fingerprint", "0" * 40,
                     "--confirm", "--repo-root", str(repo))
    assert code == rw.ERROR_EXIT_CODE and "not a registered git worktree" in out["error"]
    assert run_git(repo, "diff", "--cached", "--name-only") == ""


def test_patch_comes_from_verified_tree_not_the_index(env, capsys) -> None:
    repo = env["repo"]
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(repo, "feat")
    tree = rw.fingerprint(layout)
    before = rw.tree_patch(layout, tree)
    (layout.worktree / "sneaky.txt").write_text("added after review\n")
    run_git(layout.worktree, "add", "-A")
    assert rw.tree_patch(layout, tree) == before and b"sneaky" not in before
    assert rw.tree_files(layout, tree) == ["feature.txt"]


def test_capped_claude_resume_requires_explicit_budget(env, capsys) -> None:
    repo = env["repo"]
    assert start(env, capsys, "claude", "capped", "--max-budget-usd", "2")[0] == 0
    assert rw.read_note(rw.Layout(repo, "capped"))["max_budget_usd"] == "2"
    resume = ["resume", "--slug", "capped", "--fix-file", str(env["task"] / "fix.md"),
              "--repo-root", str(repo), "--binary", str(env["bin"] / "claude")]
    code, out = call(capsys, *resume)
    assert code == rw.ERROR_EXIT_CODE and "remaining budget" in out["error"]
    code, out = call(capsys, *resume, "--max-budget-usd", "0.5")
    assert code == 0 and out["status"] == "ok"
    argv = json.loads((env["root"] / "argv.log").read_text().splitlines()[-1])
    assert argv[argv.index("--max-budget-usd") + 1] == "0.5"


def test_hard_linked_outputs_never_truncate_external_files(env, capsys) -> None:
    external_log = env["root"] / "external.log"
    external_events = env["root"] / "external.jsonl"
    external_log.write_text("keep me\n")
    external_events.write_text("keep me too\n")
    os.link(external_log, env["task"] / "worker.log")
    os.link(external_events, env["task"] / "events.jsonl")
    code, out = start(env, capsys)
    assert code == 0, out
    assert external_log.read_text() == "keep me\n"
    assert external_events.read_text() == "keep me too\n"


def test_resume_ignores_earlier_permission_denial_in_log(env, capsys, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_MODE", "denylog")
    code, out = start(env, capsys, "agy")
    assert out["status"] == "permission"
    monkeypatch.setenv("FAKE_MODE", "ok")
    code, out = call(capsys, "resume", "--slug", "feat", "--fix-file", str(env["task"] / "fix.md"),
                     "--repo-root", str(env["repo"]), "--binary", str(env["bin"] / "agy"))
    assert code == 0 and out["status"] == "ok"
    assert "headless mode cannot prompt" in (env["task"] / "worker.log").read_text()  # kept, not reclassified


def test_invalid_cli_arguments_return_json_error(capsys) -> None:
    code = rw.main(["start", "--slug", "x", "--worker", "codex", "--brief-file", "b",
                    "--task-dir", "t", "--effort", "huge"])
    out = json.loads(capsys.readouterr().out.strip())
    assert code == rw.ERROR_EXIT_CODE and out["status"] == "error" and "--effort" in out["error"]


def test_empty_handoff_field_does_not_swallow_next_line() -> None:
    fields = rw.handoff_fields("**Status:** DONE\n**Outcome:**\n**Next step:** none\n")
    assert fields == {"worker_status": "DONE", "outcome": None, "next_step": "none"}


def test_claude_metrics_returned_persisted_and_in_status(env, capsys, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_USAGE", "1")
    code, out = start(env, capsys, "claude")
    assert code == 0, out
    metrics = out["metrics"]
    assert isinstance(metrics["wall_seconds"], float) and metrics["wall_seconds"] >= 0
    assert {k: v for k, v in metrics.items() if k != "wall_seconds"} == {
        "turns": 7, "cost_usd": 0.42, "input_tokens": 12, "cache_write_tokens": 300,
        "cache_read_tokens": 4000, "output_tokens": 900,
    }
    note = rw.read_note(rw.Layout(env["repo"], "feat"))
    assert json.loads(note["metrics"]) == {
        "wall_seconds": metrics["wall_seconds"], "turns": 7, "cost_usd": 0.42, "tokens": 5212,
    }
    code, status = call(capsys, "status", "--slug", "feat", "--repo-root", str(env["repo"]))
    assert status["delegations"][0]["metrics"]["tokens"] == 5212
    code, out = call(capsys, "resume", "--slug", "feat", "--fix-file", str(env["task"] / "fix.md"),
                     "--repo-root", str(env["repo"]), "--binary", str(env["bin"] / "claude"))
    assert code == 0 and out["metrics"]["turns"] == 7


def test_codex_metrics_sum_turn_completed_events(env, capsys, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_USAGE", "1")
    code, out = start(env, capsys, "codex")
    assert code == 0, out
    metrics = out["metrics"]
    assert isinstance(metrics["wall_seconds"], float)
    assert (metrics["turns"], metrics["input_tokens"], metrics["cache_read_tokens"], metrics["output_tokens"]) == (2, 150, 60, 10)
    assert metrics["cost_usd"] is None and metrics["cache_write_tokens"] is None
    # Codex input_tokens already include cached input: 150 input + 10 output, not + 60 cached.
    code, status = call(capsys, "status", "--slug", "feat", "--repo-root", str(env["repo"]))
    assert status["delegations"][0]["metrics"]["tokens"] == 160


def test_non_finite_usage_becomes_none_and_run_note_finalizes(env, capsys, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_USAGE", "huge")
    code = rw.main(["start", "--slug", "feat", "--worker", "claude", "--brief-file", str(env["task"] / "brief.md"),
                    "--task-dir", str(env["task"]), "--repo-root", str(env["repo"]), "--binary", str(env["bin"] / "claude")])
    raw = capsys.readouterr().out.strip().splitlines()[-1]
    assert "Infinity" not in raw and "NaN" not in raw
    out = json.loads(raw)
    assert code == 0 and out["status"] == "ok"
    metrics = out["metrics"]
    assert metrics["cost_usd"] is None and metrics["input_tokens"] is None and metrics["turns"] is None
    assert metrics["output_tokens"] == 5
    note = rw.read_note(rw.Layout(env["repo"], "feat"))
    assert note["status"] == "ok" and json.loads(note["metrics"])["tokens"] == 5


def test_number_rejects_non_finite_fractional_and_oversized_counts() -> None:
    for bad in (float("inf"), float("nan"), -1, True, "3", 2.5, float(2**60), 2**60):
        assert rw.number(bad, int) is None, bad
    assert rw.number(3.0, int) == 3 and rw.number(7, int) == 7
    assert rw.number(float("inf"), float) is None and rw.number(0.42, float) == 0.42


def test_agy_without_usage_reports_only_wall_seconds(env, capsys) -> None:
    code, out = start(env, capsys, "agy")
    assert code == 0, out
    metrics = out["metrics"]
    assert isinstance(metrics["wall_seconds"], float)
    assert all(metrics[k] is None for k in ("turns", "cost_usd", *rw.TOKEN_FIELDS))
    note = rw.read_note(rw.Layout(env["repo"], "feat"))
    assert json.loads(note["metrics"])["tokens"] is None


def test_metrics_tolerate_malformed_output(tmp_path: Path) -> None:
    (tmp_path / "result.json").write_text("not json")
    assert rw.read_metrics("claude", tmp_path, 1.0)["turns"] is None
    (tmp_path / "result.json").write_text(json.dumps({"num_turns": True, "usage": "x", "total_cost_usd": -1}))
    metrics = rw.read_metrics("claude", tmp_path, 1.0)
    assert metrics["turns"] is None and metrics["cost_usd"] is None and metrics["input_tokens"] is None
    (tmp_path / "result.json").write_text(json.dumps({"stats": {"turns": 3, "input_tokens": 5, "output_tokens": 2}}))
    metrics = rw.read_metrics("agy", tmp_path, 2.5)
    assert (metrics["wall_seconds"], metrics["turns"], metrics["input_tokens"], metrics["output_tokens"]) == (2.5, 3, 5, 2)
    assert rw.read_metrics("codex", tmp_path, 0.0)["turns"] is None  # no events.jsonl


def test_start_existing_worktree_after_baseline(env, capsys) -> None:
    repo = env["repo"]
    run_git(repo, "worktree", "add", "-q", "-b", "delegate-code/feat", ".delegate-code/feat", "HEAD")
    code, out = start(env, capsys)
    assert code == rw.ERROR_EXIT_CODE and "--existing-worktree" in out["error"]
    code, out = start(env, capsys, "codex", "feat", "--existing-worktree")
    assert code == 0 and out["status"] == "ok"
    assert (repo / ".delegate-code" / "feat" / "feature.txt").is_file()
    code, out = start(env, capsys, "codex", "feat", "--existing-worktree")
    assert code == rw.ERROR_EXIT_CODE and "run note already exists" in out["error"]


def test_existing_worktree_must_be_registered_on_its_branch(env, capsys) -> None:
    repo = env["repo"]
    (repo / ".delegate-code" / "plain").mkdir(parents=True)
    code, out = start(env, capsys, "codex", "plain", "--existing-worktree")
    assert code == rw.ERROR_EXIT_CODE and "not a registered git worktree" in out["error"]
    run_git(repo, "worktree", "add", "-q", "-b", "other", ".delegate-code/wrong", "HEAD")
    code, out = start(env, capsys, "codex", "wrong", "--existing-worktree")
    assert code == rw.ERROR_EXIT_CODE and "not on delegate-code/wrong" in out["error"]
    assert not (repo / ".delegate-code" / "wrong.run").exists()


# ---------------------------------------------------------------- resume --fresh and per-run history


def resume(env: dict[str, Path], capsys, slug: str, worker: str, *extra: str) -> tuple[int, dict]:
    return call(capsys, "resume", "--slug", slug, "--fix-file", str(env["task"] / "fix.md"),
                "--repo-root", str(env["repo"]), "--binary", str(env["bin"] / worker), *extra)


def last_argv(env: dict[str, Path]) -> list[str]:
    return json.loads((env["root"] / "argv.log").read_text().splitlines()[-1])


@pytest.mark.parametrize(
    ("worker", "start_extra", "resume_extra", "session"),
    [
        ("codex", ("--model", "gpt-5", "--effort", "high"), (), "thread-1"),  # stored effort reused
        ("claude", ("--allow-tool", "Bash(npm test)", "--max-budget-usd", "2"),
         ("--allow-tool", "Bash(ls)", "--max-budget-usd", "0.5"), "sess-1"),
        ("agy", ("--allow-tool", "npm"), ("--allow-tool", "pytest"), "conv-1"),
    ],
)
def test_resume_fresh_starts_new_session_without_session_id(env, capsys, worker, start_extra, resume_extra, session) -> None:
    repo = env["repo"]
    assert start(env, capsys, worker, "feat", *start_extra)[0] == 0
    layout = rw.Layout(repo, "feat")
    note = rw.read_note(layout)
    note.update(session_id="", pid="")
    rw.write_note(layout, note)
    code, out = resume(env, capsys, "feat", worker, *resume_extra)
    assert code == rw.ERROR_EXIT_CODE and "no session_id" in out["error"]
    if worker == "claude":  # the explicit budget rule still applies to a fresh correction
        code, out = resume(env, capsys, "feat", worker, "--fresh")
        assert code == rw.ERROR_EXIT_CODE and "remaining budget" in out["error"]
    code, out = resume(env, capsys, "feat", worker, "--fresh", *resume_extra)
    assert code == 0 and out["status"] == "ok", out
    argv = last_argv(env)
    assert "resume" not in argv and "--resume" not in argv and "--conversation" not in argv
    if worker == "codex":
        assert argv[1:4] == ["exec", "--sandbox", "workspace-write"]
        assert "gpt-5" in argv and 'model_reasoning_effort="high"' in argv
    elif worker == "claude":
        assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
        assert [argv[i + 1] for i, a in enumerate(argv) if a == "--allowedTools"] == ["Bash(npm test)", "Bash(ls)"]
        assert argv[argv.index("--max-budget-usd") + 1] == "0.5"
    else:
        assert "--sandbox" in argv and '{"permissions":{"allow":["command(npm)","command(pytest)"]}}' in argv
    assert out["session_id"] == session and rw.read_note(layout)["session_id"] == session


@pytest.mark.parametrize(("slug", "resume_extra", "tokens"), [("same", (), 5212), ("fresh", ("--fresh",), None)])
def test_runs_accumulate_across_start_resume_and_fresh(env, capsys, monkeypatch, slug, resume_extra, tokens) -> None:
    monkeypatch.setenv("FAKE_USAGE", "1")
    code, out = start(env, capsys, "claude", slug)
    assert code == 0 and len(out["runs"]) == 1 and out["runs"][0]["tokens"] == 5212
    if tokens is None:
        monkeypatch.delenv("FAKE_USAGE")  # the fresh run reports no usage, so its summary differs
    code, out = resume(env, capsys, slug, "claude", *resume_extra)
    assert code == 0 and (out["metrics"]["turns"] is None) == (tokens is None)
    runs = out["runs"]
    assert len(runs) == 2 and all(set(r) == {"wall_seconds", "turns", "cost_usd", "tokens"} for r in runs)
    assert [r["tokens"] for r in runs] == [5212, tokens]
    note = rw.read_note(rw.Layout(env["repo"], slug))
    assert json.loads(note["runs"]) == runs and json.loads(note["metrics"]) == runs[-1]
    code, status = call(capsys, "status", "--slug", slug, "--repo-root", str(env["repo"]))
    entry = status["delegations"][0]
    assert entry["runs"] == runs and entry["metrics"] == runs[-1]


# ---------------------------------------------------------------- one-correction cap


@pytest.mark.parametrize("first", [(), ("--fresh",)])
def test_second_resume_and_second_fresh_are_rejected(env, capsys, first) -> None:
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    assert rw.read_note(layout)["resumes"] == "0"
    assert resume(env, capsys, "feat", "codex", *first)[0] == 0
    assert rw.read_note(layout)["resumes"] == "1"
    runs_before = rw.read_note(layout)["runs"]
    for extra in ((), ("--fresh",)):
        code, out = resume(env, capsys, "feat", "codex", *extra)
        assert code == rw.ERROR_EXIT_CODE and "at most one correction resume" in out["error"]
        assert "report" in out["error"]
    note = rw.read_note(layout)
    assert note["resumes"] == "1" and note["runs"] == runs_before  # nothing ran
    with pytest.raises(rw.RunnerError, match="at most one correction"):
        rw.cmd_resume(rw.parse_args(["resume", "--slug", "feat", "--fix-file", str(env["task"] / "fix.md"),
                                     "--repo-root", str(env["repo"]), "--binary", str(env["bin"] / "codex")]))


@pytest.mark.parametrize(("resumes", "ok"), [(None, True), ("", True), ("x1", False), ("-1", False), ("²", False)])
def test_legacy_or_malformed_resume_count(env, capsys, resumes, ok) -> None:
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    note = rw.read_note(layout)
    note.pop("resumes")
    if resumes is not None:
        note["resumes"] = resumes
    rw.write_note(layout, note)
    code, out = resume(env, capsys, "feat", "codex")
    if ok:
        assert code == 0 and rw.read_note(layout)["resumes"] == "1"
    else:
        assert code == rw.ERROR_EXIT_CODE and "resumes is not a whole number" in out["error"]


# ---------------------------------------------------------------- finished-work check


def check(env: dict[str, Path], capsys, slug: str = "feat", *extra: str) -> tuple[int, dict]:
    return call(capsys, "check", "--slug", slug, "--repo-root", str(env["repo"]), *extra)


def test_start_records_check_cmd_but_never_runs_it(env, capsys) -> None:
    marker = env["root"] / "ran"
    code, out = start(env, capsys, "codex", "feat", "--check-cmd", f"touch {marker}")
    assert code == 0 and "check" not in out
    assert not marker.exists() and not (env["task"] / "check.log").exists()
    assert resume(env, capsys, "feat", "codex")[0] == 0
    assert not marker.exists()  # resume never runs it either: the worker may have edited the check's files
    note = rw.read_note(rw.Layout(env["repo"], "feat"))
    assert note["check_cmd"] == f"touch {marker}" and "last_check" not in note


def test_check_passes_and_is_persisted_and_shown_in_status(env, capsys) -> None:
    assert start(env, capsys, "codex", "feat", "--check-cmd", "cat feature.txt; echo oops >&2")[0] == 0
    code, out = check(env, capsys)
    log = env["task"] / "check.log"
    assert code == 0 and out["status"] == "ok" and out["slug"] == "feat"
    assert out["check"] == {"command": "cat feature.txt; echo oops >&2", "passed": True, "exit_code": 0,
                            "timed_out": False, "log_path": str(log)}
    assert log.read_text() == "first\noops\n"  # stdout and stderr combined
    note = rw.read_note(rw.Layout(env["repo"], "feat"))
    assert json.loads(note["last_check"]) == {"passed": True, "exit_code": 0, "timed_out": False}
    assert note["status"] == "ok" and note["pid"] == ""  # restored after the check
    code, status = call(capsys, "status", "--slug", "feat", "--repo-root", str(env["repo"]))
    entry = status["delegations"][0]
    assert entry["last_check"] == {"passed": True, "exit_code": 0, "timed_out": False}
    assert entry["state"] == "finished"
    assert resume(env, capsys, "feat", "codex")[0] == 0
    assert "last_check" not in rw.read_note(rw.Layout(env["repo"], "feat"))  # a new run clears it


def test_check_failure_is_reported_without_resuming(env, capsys) -> None:
    assert start(env, capsys, "codex", "feat", "--check-cmd", "echo failing; exit 3")[0] == 0
    code, out = check(env, capsys)
    assert code == rw.STATUS_EXIT_CODES["failed"] and out["status"] == "failed"
    assert out["check"]["passed"] is False and out["check"]["exit_code"] == 3 and out["check"]["timed_out"] is False
    assert (env["task"] / "check.log").read_text() == "failing\n"
    assert len((env["root"] / "argv.log").read_text().splitlines()) == 1  # never auto-resumed
    note = rw.read_note(rw.Layout(env["repo"], "feat"))
    assert note["resumes"] == "0" and json.loads(note["last_check"])["passed"] is False


def test_check_timeout_kills_its_process_group(env, capsys) -> None:
    child = env["root"] / "child.pid"
    assert start(env, capsys)[0] == 0
    began = time.monotonic()
    code, out = check(env, capsys, "feat", "--timeout-seconds", "2", "--check-cmd", f"sleep 30 & echo $! > {child}; wait")
    assert time.monotonic() - began < 15
    assert code == 124 and out["status"] == "timeout" and out["check"]["timed_out"] is True
    assert out["check"]["exit_code"] == 124 and out["check"]["passed"] is False
    assert "failure_excerpt" in out["check"]
    pid = int(child.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(pid, signal.SIGKILL)
        pytest.fail("check child survived the timeout")


def test_check_needs_a_command_and_accepts_an_override(env, capsys) -> None:
    assert start(env, capsys)[0] == 0
    code, out = check(env, capsys)
    assert code == rw.ERROR_EXIT_CODE and "no check command" in out["error"]
    code, out = check(env, capsys, "feat", "--check-cmd", "make\ttest")
    assert code == rw.ERROR_EXIT_CODE and "--check-cmd" in out["error"]
    code, out = check(env, capsys, "feat", "--check-cmd", "cat feature.txt")
    assert code == 0 and out["check"]["command"] == "cat feature.txt"


def test_check_refused_while_worker_runs(env, capsys) -> None:
    assert start(env, capsys, "codex", "feat", "--check-cmd", "true")[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    sleeper = subprocess.Popen(["sleep", "30"])
    try:
        note = rw.read_note(layout)
        note["pid"] = str(sleeper.pid)
        rw.write_note(layout, note)
        code, out = check(env, capsys)
        assert code == rw.ERROR_EXIT_CODE and "still running" in out["error"]
        assert not (env["task"] / "check.log").exists()
    finally:
        sleeper.kill()
        sleeper.wait()


def test_check_never_writes_through_hard_link_or_symlink(env, capsys) -> None:
    assert start(env, capsys, "codex", "feat", "--check-cmd", "cat feature.txt")[0] == 0
    external = env["root"] / "external.log"
    external.write_text("keep me\n")
    log = env["task"] / "check.log"
    os.link(external, log)
    assert check(env, capsys)[0] == 0
    assert log.read_text() == "first\n" and external.read_text() == "keep me\n"
    log.unlink()
    log.symlink_to(env["task"] / "brief.md")
    assert check(env, capsys)[0] == 0
    assert (env["task"] / "brief.md").read_text() == "Add feature.txt.\n"
    assert not log.is_symlink() and log.read_text() == "first\n"


def test_active_check_reports_running_and_blocks_cleanup_and_resume(env, capsys) -> None:
    repo = env["repo"]
    assert start(env, capsys)[0] == 0
    ready, release = env["root"] / "ready", env["root"] / "release"
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT_PATH), "check", "--slug", "feat", "--repo-root", str(repo),
         "--check-cmd", f"touch {ready}; while [ ! -e {release} ]; do sleep 0.1; done"],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        for _ in range(100):
            if ready.exists():
                break
            time.sleep(0.1)
        assert ready.exists()
        code, status = call(capsys, "status", "--slug", "feat", "--repo-root", str(repo))
        entry = status["delegations"][0]
        assert entry["state"] == "running" and entry["run_status"] == "checking"
        code, out = call(capsys, "cleanup", "--slug", "feat", "--confirm", "--repo-root", str(repo))
        assert code == rw.ERROR_EXIT_CODE and "state is running" in out["error"]
        code, out = resume(env, capsys, "feat", "codex")
        assert code == rw.ERROR_EXIT_CODE and "still running" in out["error"]
        code, out = check(env, capsys, "feat", "--check-cmd", "true")
        assert code == rw.ERROR_EXIT_CODE and "still running" in out["error"]
    finally:
        release.touch()
        stdout, _ = proc.communicate(timeout=30)
    assert proc.returncode == 0 and json.loads(stdout)["status"] == "ok"
    note = rw.read_note(rw.Layout(repo, "feat"))
    assert note["status"] == "ok" and note["pid"] == "" and note["resumes"] == "0"
    assert (repo / ".delegate-code" / "feat.lock").exists()
    assert call(capsys, "cleanup", "--slug", "feat", "--confirm", "--repo-root", str(repo))[0] == 0
    assert not (repo / ".delegate-code" / "feat.lock").exists()


def test_overlapping_resumes_send_only_one_correction(env, capsys) -> None:
    import threading

    assert start(env, capsys)[0] == 0
    argv = ["resume", "--slug", "feat", "--fix-file", str(env["task"] / "fix.md"),
            "--repo-root", str(env["repo"]), "--binary", str(env["bin"] / "codex")]
    barrier = threading.Barrier(2)
    results: list[object] = []

    def run() -> None:
        args = rw.parse_args(argv)
        barrier.wait()
        try:
            results.append(rw.cmd_resume(args))
        except rw.RunnerError as exc:
            results.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    errors = [r for r in results if isinstance(r, rw.RunnerError)]
    assert len(results) == 2 and len(errors) == 1, results
    assert "at most one correction" in str(errors[0]) or "still running" in str(errors[0])
    assert len((env["root"] / "argv.log").read_text().splitlines()) == 2  # start plus one resume
    assert rw.read_note(rw.Layout(env["repo"], "feat"))["resumes"] == "1"


def test_resume_output_prep_error_does_not_spend_correction_slot(env, capsys) -> None:
    assert start(env, capsys)[0] == 0
    log = env["task"] / "worker.log"
    log.unlink()
    log.symlink_to(env["task"] / "missing-target")
    code, out = resume(env, capsys, "feat", "codex")
    assert code == rw.ERROR_EXIT_CODE and "linked or special file" in out["error"]
    assert rw.read_note(rw.Layout(env["repo"], "feat"))["resumes"] == "0"
    log.unlink()
    code, out = resume(env, capsys, "feat", "codex")
    assert code == 0 and rw.read_note(rw.Layout(env["repo"], "feat"))["resumes"] == "1"


@pytest.mark.parametrize("failure", ["note", "launch"])
@pytest.mark.parametrize("worker", rw.WORKERS)
def test_execute_prelaunch_error_preserves_previous_outputs(env, capsys, monkeypatch, failure, worker) -> None:
    assert start(env, capsys, worker)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    previous = {"last.md": b"prior last\r\n\xff", "result.json": b"prior result\r\n\xfe"}
    for name, data in previous.items():
        (env["task"] / name).write_bytes(data)
    argv = (env["root"] / "argv.log").read_bytes()

    def fail(*args, **kwargs):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(rw, "write_note" if failure == "note" else "run_watched", fail)
    error = OSError if failure == "note" else rw.RunnerError
    with pytest.raises(error):
        rw.execute(layout, rw.read_note(layout), [str(env["bin"] / worker)], None, 10, "ab")
    assert (env["root"] / "argv.log").read_bytes() == argv
    for name, data in previous.items():
        assert (env["task"] / name).read_bytes() == data


def test_execute_error_after_worker_started_does_not_restore_stale_outputs(env, capsys, monkeypatch) -> None:
    assert start(env, capsys, "claude")[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    (env["task"] / "last.md").write_text("old last\n")

    def fail_after_start(command, cwd, stdin, stdout, stderr, timeout, on_start, log_mode):
        on_start(123)
        raise OSError(errno.EIO, "wait failed")

    monkeypatch.setattr(rw, "run_watched", fail_after_start)
    with pytest.raises(rw.RunnerError, match="could not run claude"):
        rw.execute(layout, rw.read_note(layout), [], None, 10, "ab")
    assert not (env["task"] / "last.md").exists()
    assert not (env["task"] / "result.json").exists()


def test_run_watched_stops_worker_if_start_note_fails(env) -> None:
    pids = []

    def fail_note(pid):
        pids.append(pid)
        raise OSError(errno.ENOSPC, "disk full")

    with pytest.raises(OSError, match="disk full"):
        rw.run_watched([sys.executable, "-c", "import time; time.sleep(30)"], env["root"], None,
                       env["task"] / "events.jsonl", None, 10, fail_note)
    assert len(pids) == 1 and not rw.pid_alive(str(pids[0]))


@pytest.mark.parametrize("worker", rw.WORKERS)
@pytest.mark.parametrize("mode,status", [("ok", "ok"), ("empty", "empty")])
def test_execute_final_note_error_names_status_and_final_message(env, capsys, monkeypatch, worker, mode, status) -> None:
    assert start(env, capsys, worker)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    write = rw.write_note

    def fail_final(layout, note):
        if note["status"] in ("starting", "running"):
            return write(layout, note)
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setenv("FAKE_MODE", mode)
    monkeypatch.setattr(rw, "write_note", fail_final)
    with pytest.raises(rw.RunnerError) as error:
        rw.execute(layout, rw.read_note(layout),
                   rw.build_command(worker, str(env["bin"] / worker), full_access=False, task=env["task"]),
                   None, 10, "ab")
    message = str(error.value)
    assert f"status={status}" in message
    assert f"final_message_path={rw.final_message_path(worker, env['task'])}" in message
    assert "disk full" in message


@pytest.mark.parametrize("bad", ["", "   ", "make test\nrm -rf x", "make\ttest", "a\x7fb", "echo 'a b'"])
def test_invalid_check_cmd_rejected_before_touching_repo(env, capsys, bad) -> None:
    code, out = start(env, capsys, "codex", "feat", f"--check-cmd={bad}")
    assert code == rw.ERROR_EXIT_CODE and "--check-cmd" in out["error"]
    assert not (env["repo"] / ".delegate-code").exists()
    assert run_git(env["repo"], "branch", "--list", "delegate-code/*") == ""


def test_write_note_rejects_every_line_break() -> None:
    for value in ("a\nb", "a\rb", "a\x85b", "a b", "a b", "a\x0bb", "tail "):
        assert not rw.one_line(value), repr(value)
    assert rw.one_line("") and rw.one_line("plain value")


# ---------------------------------------------------------------- timeout line in the runtime prompt


@pytest.mark.parametrize("worker", rw.WORKERS)
def test_timeout_line_reaches_worker_but_not_brief_or_bundle(env, capsys, monkeypatch, worker) -> None:
    stdin_log = env["root"] / "stdin.txt"
    monkeypatch.setenv("FAKE_STDIN_LOG", str(stdin_log))
    code, out = start(env, capsys, worker, "feat", "--timeout-seconds", "900")
    assert code == 0, out
    expected = "Add feature.txt.\n\nTime limit: 900s (the runner stops the process when this limit expires).\n"
    if worker == "claude":
        expected = expected + rw.CLAUDE_RESTRICTED_HINT + "\n"
    if worker == "agy":
        assert last_argv(env)[-1] == f"-p={expected}" and stdin_log.read_text() == ""
        assert not (env["task"] / "runtime-brief.md").exists()
    else:
        assert stdin_log.read_text() == expected
        assert (env["task"] / "runtime-brief.md").read_text() == expected
    assert (env["task"] / "brief.md").read_text() == "Add feature.txt.\n"
    assert call(capsys, "bundle", "--slug", "feat", "--repo-root", str(env["repo"]))[0] == 0
    assert (env["repo"] / ".delegate-code" / "feat.review" / "brief.md").read_text() == "Add feature.txt.\n"
    assert resume(env, capsys, "feat", worker)[0] == 0
    resumed = last_argv(env)[-1] if worker == "agy" else stdin_log.read_text()
    assert "Time limit" not in resumed  # passed once, on start


def test_failed_fresh_resume_drops_previous_session_id(env, capsys, monkeypatch) -> None:
    assert start(env, capsys, "claude")[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    assert rw.read_note(layout)["session_id"] == "sess-1"
    monkeypatch.setenv("FAKE_MODE", "malformed")  # fails without returning a session id
    code, out = resume(env, capsys, "feat", "claude", "--fresh")
    assert out["status"] == "failed" and out["session_id"] is None
    assert rw.read_note(layout)["session_id"] == ""


@pytest.mark.parametrize(
    "runs", [None, "not json", '{"a":1}', "[1,2]", "[]", '[{"tokens":NaN}]', '[{"cost_usd":1e999}]'],
)
def test_status_and_resume_tolerate_legacy_or_malformed_runs(env, capsys, runs) -> None:
    repo = env["repo"]
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(repo, "feat")
    note = rw.read_note(layout)
    note.pop("runs")
    if runs is not None:
        note["runs"] = runs
    rw.write_note(layout, note)
    code, status = call(capsys, "status", "--slug", "feat", "--repo-root", str(repo))
    entry = status["delegations"][0]
    assert code == 0 and "runs" not in entry and "metrics" in entry
    code, out = resume(env, capsys, "feat", "codex")
    assert code == 0 and len(out["runs"]) == 1


# ---------------------------------------------------------------- index, presets, streaming and delta bundles


def test_bundle_and_apply_never_stage_the_worktree_index(env, capsys) -> None:
    repo = env["repo"]
    assert start(env, capsys)[0] == 0
    worktree = repo / ".delegate-code" / "feat"
    code, bundle = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == 0 and bundle["changed_files"] == ["feature.txt"]
    assert run_git(worktree, "diff", "--cached", "--name-only") == ""
    assert run_git(worktree, "status", "--short") == "?? feature.txt\n"
    code, out = call(capsys, "apply", "--slug", "feat", "--expected-fingerprint", bundle["fingerprint"],
                     "--confirm", "--repo-root", str(repo))
    assert code == 0 and out["fingerprint"] == bundle["fingerprint"]
    assert run_git(worktree, "diff", "--cached", "--name-only") == ""


def test_fingerprint_matches_full_staging_and_keeps_staged_changes(env, capsys) -> None:
    repo = env["repo"]
    assert start(env, capsys)[0] == 0
    worktree = repo / ".delegate-code" / "feat"
    (worktree / "README.md").write_text("staged\n")
    run_git(worktree, "add", "README.md")
    (worktree / "README.md").write_text("staged then edited\n")
    tree = rw.fingerprint(rw.Layout(repo, "feat"))
    assert run_git(worktree, "diff", "--cached", "--name-only") == "README.md\n"
    run_git(worktree, "add", "-A")
    assert tree == run_git(worktree, "write-tree").strip()


@pytest.mark.parametrize(
    ("worker", "expected"),
    [
        ("claude", [f"Bash({name}:*)" for name in (*rw.READ_ONLY_PROGRAMS, *rw.READ_ONLY_GIT)]),
        ("agy", list(rw.READ_ONLY_PROGRAMS)),
        ("codex", []),
    ],
)
def test_read_only_preset_expands_per_worker_and_persists(env, capsys, worker, expected) -> None:
    extra = ("--allow-tool", "Bash(make test)") if worker == "claude" else ()
    code, out = start(env, capsys, worker, "feat", "--allow-preset", "read-only", *extra)
    assert code == 0, out
    stored = json.loads(rw.read_note(rw.Layout(env["repo"], "feat"))["allow_tools"])
    assert stored == [*([extra[1]] if extra else []), *expected]
    assert resume(env, capsys, "feat", worker, "--allow-preset", "read-only")[0] == 0
    assert json.loads(rw.read_note(rw.Layout(env["repo"], "feat"))["allow_tools"]) == stored
    if worker == "claude":
        argv = last_argv(env)
        assert [argv[i + 1] for i, a in enumerate(argv) if a == "--allowedTools"] == stored
    assert "git" not in rw.ALLOW_PRESETS["read-only"]["agy"]


def test_start_reads_brief_from_task_dir_by_default(env, capsys) -> None:
    code, out = call(capsys, "start", "--slug", "feat", "--worker", "codex", "--task-dir", str(env["task"]),
                     "--repo-root", str(env["repo"]), "--binary", str(env["bin"] / "codex"))
    assert code == 0 and out["status"] == "ok"
    (env["task"] / "brief.md").write_text("  \n")
    code, out = call(capsys, "start", "--slug", "other", "--worker", "codex", "--task-dir", str(env["task"]),
                     "--repo-root", str(env["repo"]), "--binary", str(env["bin"] / "codex"))
    assert code == rw.ERROR_EXIT_CODE and "brief is empty" in out["error"]


def test_claude_stream_writes_result_json_and_status_shows_last_tool(env, capsys) -> None:
    code, out = start(env, capsys, "claude")
    assert code == 0 and out["session_id"] == "sess-1" and out["worker_status"] == "DONE"
    result = json.loads((env["task"] / "result.json").read_text())
    assert result["type"] == "result" and result["session_id"] == "sess-1"
    assert len((env["task"] / "events.jsonl").read_text().splitlines()) == 4
    code, status = call(capsys, "status", "--slug", "feat", "--repo-root", str(env["repo"]))
    entry = status["delegations"][0]
    assert entry["state"] == "finished" and entry["steps"] == 1
    assert entry["last_event"] == {"type": "assistant", "summary": "Edit: feature.txt"}


def test_stream_progress_counts_messages_and_survives_long_tool_results(tmp_path: Path) -> None:
    def assistant(message_id: str, block: dict) -> str:
        return json.dumps({"type": "assistant", "message": {"id": message_id, "content": [block]}})

    events = tmp_path / "events.jsonl"
    events.write_text("\n".join([
        assistant("m1", {"type": "text", "text": "Reading the parser."}),
        assistant("m1", {"type": "tool_use", "name": "Read", "input": {"file_path": "src/parse.py"}}),
        assistant("m2", {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}}),
        json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "content": "x" * 200_000}]}}),
        "not json",
    ]) + "\n")
    assert rw.stream_progress("claude", events) == (2, {"type": "assistant", "summary": "Bash: pytest -q"})
    assert rw.stream_progress("claude", tmp_path / "missing.jsonl") == (0, None)
    codex = tmp_path / "codex.jsonl"
    codex.write_text("\n".join(json.dumps(e) for e in [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.started", "item": {"type": "command_execution", "command": "make test"}},
        {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "a.py"}]}},
        {"type": "turn.completed", "usage": {}},
    ]) + "\n")
    assert rw.stream_progress("codex", codex) == (1, {"type": "item.completed", "summary": "a.py"})


def test_allow_preset_with_full_access_names_both_flags(env, capsys) -> None:
    code, out = start(env, capsys, "claude", "feat", "--allow-preset", "read-only", "--full-access")
    assert code == rw.ERROR_EXIT_CODE and "--allow-preset apply only to restricted mode" in out["error"]
    assert "tail" not in rw.READ_ONLY_PROGRAMS


def test_claude_stream_without_result_event_is_failed_and_drops_stale_result(env, capsys, monkeypatch) -> None:
    (env["task"] / "result.json").write_text(json.dumps({"type": "result", "result": "old answer"}))
    monkeypatch.setenv("FAKE_MODE", "malformed")
    code, out = start(env, capsys, "claude")
    assert out["status"] == "failed" and out["worker_status"] is None
    assert not (env["task"] / "result.json").exists()


def test_bundle_task_dir_must_match_and_since_fingerprint_writes_delta(env, capsys, tmp_path: Path) -> None:
    repo = env["repo"]
    assert start(env, capsys)[0] == 0
    code, first = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo), "--task-dir", str(env["task"]))
    assert code == 0 and "delta_files" not in first
    code, out = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo), "--task-dir", str(tmp_path))
    assert code == rw.ERROR_EXIT_CODE and "task directory" in out["error"]
    worktree = repo / ".delegate-code" / "feat"
    (worktree / "fix.txt").write_text("correction\n")
    code, second = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo),
                        "--since-fingerprint", first["fingerprint"])
    assert code == 0 and second["delta_files"] == ["fix.txt"]
    assert second["changed_files"] == ["feature.txt", "fix.txt"]
    review = repo / ".delegate-code" / "feat.review"
    delta = (review / "delta.patch").read_text()
    assert "+correction" in delta and "feature.txt" not in delta
    for bad in ("0" * 40, "not-a-hash", run_git(repo, "rev-parse", "HEAD").strip()):
        code, out = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo), "--since-fingerprint", bad)
        assert code == rw.ERROR_EXIT_CODE and "--since-fingerprint" in out["error"]
    assert call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))[0] == 0
    assert not (review / "delta.patch").exists()


@pytest.mark.parametrize("path,expected", [
    ("AGENTS.md", True), ("src/AGENTS.md", True), ("CLAUDE.md", True), ("src/deep/CLAUDE.md", True),
    (".cursorrules", True), (".github/copilot-instructions.md", True),
    (".cursor/rules/foo.mdc", True), (".cursor/rules/nested/foo.mdc", True),
    ("web/.cursor/rules/foo.mdc", True), ("web/.cursor/rules/nested/foo.mdc", True),
    ("NOT_AGENTS.md", False), ("AGENTS.md.bak", False), ("src/.cursorrules", False),
    (".cursor/rules-old/foo.mdc", False), (".cursor/rules", False),
])
def test_is_rules_file(path, expected) -> None:
    assert rw.is_rules_file(path) is expected


@pytest.mark.parametrize("deleted", [False, True])
def test_bundle_exports_original_rules_and_removes_stale_snapshot(env, capsys, deleted) -> None:
    repo = env["repo"]
    originals = {"AGENTS.md": b"original agents\r\n\xff", ".cursor/rules/foo.mdc": b"original cursor\n",
                 "src/CLAUDE.md": b"original claude\n", "\u017elt\u00fd/AGENTS.md": b"original nested agents\n",
                 "web/.cursor/rules/foo.mdc": b"original nested cursor\n"}
    for name, data in originals.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    run_git(repo, "add", ".")
    run_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "rules")  # pii:allow
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(repo, "feat")
    for name in originals:
        path = layout.worktree / name
        if deleted:
            path.unlink()
        else:
            path.write_bytes(b"worker rules\n")
    code, out = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == 0 and out["base_rules_files"] == sorted(originals)
    snapshot = layout.review / "base-rules"
    for name, data in originals.items():
        assert (snapshot / name).read_bytes() == data
    run_git(layout.worktree, "restore", ".")
    code, out = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == 0 and "base_rules_files" not in out
    assert not snapshot.exists()


@pytest.mark.parametrize("destination", ["notes.md", "docs/AGENTS.md"])
def test_bundle_exports_source_rules_after_rename(env, capsys, destination) -> None:
    repo = env["repo"]
    original = b"Pre-worker repository rules.\nKeep all supported compatibility paths.\n"
    (repo / "AGENTS.md").write_bytes(original)
    run_git(repo, "add", "AGENTS.md")
    run_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "rules")  # pii:allow
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(repo, "feat")
    target = layout.worktree / destination
    target.parent.mkdir(parents=True, exist_ok=True)
    (layout.worktree / "AGENTS.md").rename(target)
    code, out = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == 0 and out["base_rules_files"] == ["AGENTS.md"]
    assert out["changed_files"] == sorted([destination, "feature.txt"])
    assert (layout.review / "base-rules" / "AGENTS.md").read_bytes() == original


@pytest.mark.parametrize("kind", ["tree", "gitlink"])
def test_bundle_skips_non_blob_base_rules(env, capsys, kind) -> None:
    repo = env["repo"]
    name = "AGENTS.md" if kind == "tree" else ".cursor/rules/entry"
    if kind == "tree":
        directory = repo / name
        directory.mkdir()
        (directory / "ordinary.txt").write_text("not a rules file\n")
        run_git(repo, "add", name)
    else:
        commit = run_git(repo, "rev-parse", "HEAD").strip()
        run_git(repo, "update-index", "--add", "--cacheinfo", f"160000,{commit},{name}")
    run_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "non-blob")  # pii:allow
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(repo, "feat")
    target = layout.worktree / name
    if target.is_dir():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("new rules\n")
    code, out = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == 0 and "base_rules_files" not in out
    assert not (layout.review / "base-rules").exists()


@pytest.mark.parametrize("failure", ["result", "write"])
def test_bundle_preserves_snapshot_if_result_or_bundle_write_fails(env, capsys, monkeypatch, failure) -> None:
    repo = env["repo"]
    original = b"original rules\n"
    (repo / "AGENTS.md").write_bytes(original)
    run_git(repo, "add", "AGENTS.md")
    run_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "rules")  # pii:allow
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(repo, "feat")
    (layout.worktree / "AGENTS.md").write_text("worker rules\n")
    assert call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))[0] == 0
    run_git(layout.worktree, "restore", "AGENTS.md")
    write = rw.atomic_write

    def fail_result(*args):
        raise OSError(errno.EIO, "result unreadable")

    def fail_write(directory, name, data):
        if name == "diff.patch":
            raise OSError(errno.ENOSPC, "disk full")
        return write(directory, name, data)

    monkeypatch.setattr(rw, "read_result" if failure == "result" else "atomic_write",
                        fail_result if failure == "result" else fail_write)
    code, out = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == rw.ERROR_EXIT_CODE and out["status"] == "error"
    assert (layout.review / "base-rules" / "AGENTS.md").read_bytes() == original


def test_bundle_new_rules_have_no_base_snapshot(env, capsys) -> None:
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    (layout.worktree / "AGENTS.md").write_text("new rules\n")
    code, out = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(env["repo"]))
    assert code == 0 and "AGENTS.md" in out["changed_files"]
    assert "base_rules_files" not in out
    assert not (layout.review / "base-rules").exists()


@pytest.mark.parametrize("outside", [False, True])
def test_bundle_refuses_symlinked_base_rules(env, capsys, outside) -> None:
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    layout.review.mkdir()
    target = env["root"] / "rules" if outside else layout.review / "rules"
    target.mkdir()
    marker = target / "AGENTS.md"
    marker.write_bytes(b"keep me\n")
    (layout.review / "base-rules").symlink_to(target, target_is_directory=True)
    code, out = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(env["repo"]))
    assert code == rw.ERROR_EXIT_CODE and "base-rules" in out["error"]
    assert marker.read_bytes() == b"keep me\n"
    assert (layout.review / "base-rules").is_symlink()


# ---------------------------------------------------------------- check-log distiller

POINTER = re.compile(r"^\[(\d+) lines omitted; read (.+):L(\d+)-L(\d+)\]$")


def distill_file(tmp_path: Path, lines: list[str] | None = None, raw: bytes | None = None) -> tuple[str, Path]:
    log = tmp_path / "check.log"
    log.write_bytes(raw if raw is not None else ("\n".join(lines) + "\n").encode())
    return rw.distill_log(log.read_bytes().decode(), str(log)), log


def verify_excerpt(excerpt: str, log: Path) -> int:
    """Walk the excerpt against the file: every kept line and every pointer maps to exact 1-indexed lines."""
    raw = log.read_bytes()
    original = rw.normalize_log(raw.decode())
    cursor = pointers = 0
    for line in excerpt.split("\n"):
        match = POINTER.match(line)
        if match:
            count, path, first, last = int(match[1]), match[2], int(match[3]), int(match[4])
            assert path == str(log) and first == cursor + 1 and last - first + 1 == count
            cursor, pointers = last, pointers + 1
        else:
            assert line == original[cursor] or (line.endswith(" [...]") and original[cursor].startswith(line[:-6]))
            cursor += 1
    assert cursor == len(original) == raw.count(b"\n")
    assert len(excerpt.split("\n")) <= 100 and len(excerpt) <= 8000
    return pointers


def test_distill_short_log_passes_through_normalized(tmp_path: Path) -> None:
    excerpt, _ = distill_file(tmp_path, ["collecting", "FAILED tests/test_a.py::test_x - assert 1 == 2"])
    assert excerpt == "collecting\nFAILED tests/test_a.py::test_x - assert 1 == 2"


def test_distill_strips_ansi_and_resolves_carriage_return_spinners(tmp_path: Path) -> None:
    raw = (b"\x1b[32mok\x1b[0m build\r\n"
           b"Downloading 10%\rDownloading 50%\rDownloading 100%\r\n"
           b"\x1b]0;title\x07\x1b[1;31mERROR\x1b[0m: build failed\n")
    excerpt, _ = distill_file(tmp_path, raw=raw)
    assert excerpt == "ok build\nDownloading 100%\nERROR: build failed"
    # The same noise in a long log keeps the original numbering.
    filler = b"".join(b"\x1b[2mstep %03d\x1b[0m compiled successfully\r\n" % i for i in range(200))
    excerpt, log = distill_file(tmp_path, raw=filler + b"fetch 1%\rfetch 99%\r\n" + b"\x1b[31mERROR\x1b[0m: link failed\r\n")
    assert "fetch 99%\nERROR: link failed" in excerpt and "\x1b" not in excerpt and "\r" not in excerpt
    assert verify_excerpt(excerpt, log) == 1 and f"[199 lines omitted; read {log}:L1-L199]" in excerpt


def test_distill_pytest_failure(tmp_path: Path) -> None:
    lines = ["============================= test session starts =============================="]
    lines += [f"tests/test_module_{i:03d}.py::test_handles_input PASSED" for i in range(150)]
    lines += [
        "=================================== FAILURES ===================================",
        "_________________________________ test_parse __________________________________",
        "    def test_parse():",
        ">       assert parse('x') == 2",
        "E       assert 1 == 2",
        "",
        "tests/test_parse.py:12: AssertionError",
        "=========================== short test summary info ============================",
        "FAILED tests/test_parse.py::test_parse - assert 1 == 2",
        "========================= 1 failed, 150 passed in 2.31s =========================",
    ]
    excerpt, log = distill_file(tmp_path, lines)
    for kept in ("_ test_parse _", "E       assert 1 == 2", "tests/test_parse.py:12: AssertionError",
                 "FAILED tests/test_parse.py::test_parse", "1 failed, 150 passed in 2.31s"):
        assert kept in excerpt
    assert excerpt.count("PASSED") < 5 and verify_excerpt(excerpt, log) >= 1


def test_distill_jest_failure(tmp_path: Path) -> None:
    lines = [f"PASS src/components/module_{i:03d}/index.test.js (0.{i:03d} s)" for i in range(150)]
    lines += [
        "FAIL src/parse.test.js",
        "  ● parse › handles empty input",
        "",
        "    expect(received).toBe(expected) // Object.is equality",
        "",
        "    Expected: 2",
        "    Received: 1",
        "",
        "      at Object.<anonymous> (src/parse.test.js:5:23)",
        "",
        "Tests:       1 failed, 150 passed, 151 total",
    ]
    excerpt, log = distill_file(tmp_path, lines)
    for kept in ("FAIL src/parse.test.js", "● parse › handles empty input", "Tests:       1 failed, 150 passed",
                 "Expected: 2", "Received: 1", "src/parse.test.js:5:23"):
        assert kept in excerpt
    assert excerpt.count("PASS src/") < 5 and verify_excerpt(excerpt, log) >= 1


def test_distill_cap_holds_with_a_long_log_path(tmp_path: Path) -> None:
    folder = tmp_path
    while len(str(folder / "check.log")) < 400:
        folder = folder / ("d" * 100)
    folder.mkdir(parents=True)
    lines = [f"ERROR {i:04d} " + "x" * 389 for i in range(300)]
    assert all(len(line) == 400 for line in lines)
    excerpt, log = distill_file(folder, lines)
    assert len(str(log)) >= 400 and len(excerpt) <= 8000
    assert verify_excerpt(excerpt, log) == 1  # exact pointer lines and the 8,000-character cap


def test_distill_cargo_failure(tmp_path: Path) -> None:
    lines = [f"   Compiling crate_number_{i:03d} v0.1.{i} (registry index)" for i in range(150)]
    lines += [
        "error[E0308]: mismatched types",
        " --> src/main.rs:4:18",
        "  |",
        "4 |     let x: u32 = \"a\";",
        "  |                  ^^^ expected `u32`, found `&str`",
        "",
        "error: could not compile `app` (bin \"app\") due to 1 previous error",
    ]
    lines += [f"test integration::module_{i:03d}::case_handles_input ... ok" for i in range(100)]
    lines += ["---- tests::adds stdout ----", "thread 'tests::adds' panicked at src/lib.rs:10:5:",
              "test result: FAILED. 41 passed; 1 failed; 0 ignored"]
    excerpt, log = distill_file(tmp_path, lines)
    for kept in ("error[E0308]: mismatched types", " --> src/main.rs:4:18", "could not compile `app`",
                 "---- tests::adds stdout ----", "panicked at src/lib.rs:10:5", "test result: FAILED."):
        assert kept in excerpt
    assert "Compiling crate_number_050" not in excerpt and verify_excerpt(excerpt, log) >= 2


def test_distill_tsc_failure(tmp_path: Path) -> None:
    lines = [f"[{i:03d}] Checking src/components/widget_{i:03d}.tsx for type information" for i in range(150)]
    lines += ["src/app.ts(12,5): error TS2322: Type 'string' is not assignable to type 'number'.",
              "Found 1 error in src/app.ts:12"]
    excerpt, log = distill_file(tmp_path, lines)
    assert "src/app.ts(12,5): error TS2322" in excerpt and "Found 1 error in src/app.ts:12" in excerpt
    assert "widget_050" not in excerpt and verify_excerpt(excerpt, log) == 1


def test_distill_keeps_whole_chained_traceback(tmp_path: Path) -> None:
    block = [
        "Traceback (most recent call last):",
        '  File "app.py", line 3, in load',
        "    return int(value)",
        "ValueError: invalid literal for int() with base 10: 'x'",
        "",
        "During handling of the above exception, another exception occurred:",
        "",
        "Traceback (most recent call last):",
        '  File "app.py", line 9, in main',
        '    load("x")',
        "RuntimeError: config is broken",
    ]
    lines = [f"collecting module_{i:03d} with fixture setup complete" for i in range(150)] + block
    lines += [f"teardown module_{i:03d} completed cleanly" for i in range(50)]
    excerpt, log = distill_file(tmp_path, lines)
    assert "\n".join(block) in excerpt and verify_excerpt(excerpt, log) == 2


def test_distill_scrubs_zero_result_lines_and_falls_back_to_head_and_tail(tmp_path: Path) -> None:
    lines = [f"module_{i:03d}: checked, 0 errors; Failed: 0; 0 failures; ERRORS: 0; 0 FAILED" for i in range(200)]
    excerpt, log = distill_file(tmp_path, lines)
    assert verify_excerpt(excerpt, log) == 1
    assert f"[140 lines omitted; read {log}:L21-L160]" in excerpt  # no false anchor: plain head + tail


def test_distill_long_timeout_log_without_errors_keeps_head_and_tail(tmp_path: Path) -> None:
    lines = [f"processing batch {i:04d} of 9999 rows, elapsed {i}s" for i in range(300)]
    excerpt, log = distill_file(tmp_path, lines)
    out = excerpt.split("\n")
    assert out[:20] == lines[:20] and out[-40:] == lines[-40:]
    assert out[20] == f"[240 lines omitted; read {log}:L21-L260]" and verify_excerpt(excerpt, log) == 1


def test_distill_collapses_repeated_warnings(tmp_path: Path) -> None:
    lines = [f"collecting module_{i:03d} with fixture setup complete" for i in range(150)]
    lines += ["src/a.py:10: DeprecationWarning: pkg_resources is deprecated"] * 100
    lines += ["ERROR: tests failed", "see above"] + [f"teardown {i:03d} completed cleanly" for i in range(50)]
    excerpt, log = distill_file(tmp_path, lines)
    assert excerpt.count("DeprecationWarning") == 1
    assert f"src/a.py:10: DeprecationWarning: pkg_resources is deprecated\n[99 lines omitted; read {log}:L152-L250]" in excerpt
    assert "ERROR: tests failed" in excerpt and verify_excerpt(excerpt, log) >= 2
    # Different text after the first separator is not a repeat.
    assert rw.warning_key("a.py:1: Warning: x") != rw.warning_key("a.py:1: Warning: y")


def test_distill_caps_size_and_truncates_huge_lines(tmp_path: Path) -> None:
    lines = [f"error: thing {i} broke at src/file_{i}.rs" for i in range(2000)]
    lines[1000] = "error: " + "x" * 20_000
    excerpt, log = distill_file(tmp_path, lines)
    assert verify_excerpt(excerpt, log) >= 1  # also checks the 100-line and 8,000-character caps
    assert excerpt.endswith(lines[-1])  # the tail (summary and last error) wins
    long_lines = ["error: " + "y" * 900 for _ in range(30)] + [f"step {i} ok" for i in range(100)]
    excerpt, log = distill_file(tmp_path, long_lines)
    assert " [...]" in excerpt and verify_excerpt(excerpt, log) >= 1


def test_distill_returns_log_when_distilling_saves_nothing(tmp_path: Path) -> None:
    lines = [f"error: {i:03d} " + "z" * 50 for i in range(90)]
    excerpt, _ = distill_file(tmp_path, lines)
    assert excerpt == "\n".join(lines)


def test_failed_check_returns_excerpt_and_leaves_log_and_note_untouched(env, capsys) -> None:
    source = env["root"] / "source.log"
    body = b"".join(b"\x1b[2mstep %03d\x1b[0m compiled successfully\r\n" % i for i in range(200))
    source.write_bytes(body + b"\x1b[31mERROR\x1b[0m: link failed\r\n" + b"done\n")
    assert start(env, capsys, "codex", "feat", "--check-cmd", f"cat {source}; exit 1")[0] == 0
    code, out = check(env, capsys)
    log = env["task"] / "check.log"
    assert code == rw.STATUS_EXIT_CODES["failed"] and log.read_bytes() == source.read_bytes()
    excerpt = out["check"]["failure_excerpt"]
    assert "ERROR: link failed" in excerpt and verify_excerpt(excerpt, log) == 1
    note = rw.read_note(rw.Layout(env["repo"], "feat"))
    assert json.loads(note["last_check"]) == {"passed": False, "exit_code": 1, "timed_out": False}
    code, out = check(env, capsys, "feat", "--check-cmd", "true")
    assert code == 0 and "failure_excerpt" not in out["check"]


# ---------------------------------------------------------------- tool-loop telemetry


def claude_events(path: Path, calls: list[tuple]) -> Path:
    """calls: (tool_use id, name, input); one assistant event per call."""
    path.write_text("\n".join(
        json.dumps({"type": "assistant", "message": {"id": f"m-{block_id}", "content": [
            {"type": "tool_use", "id": block_id, "name": name, "input": tool_input}]}})
        for block_id, name, tool_input in calls
    ) + "\n")
    return path


def codex_events(path: Path, items: list[dict]) -> Path:
    lines = []
    for item in items:
        lines.append(json.dumps({"type": "item.started", "item": item}))
        lines.append(json.dumps({"type": "item.completed", "item": item}))
    path.write_text("\n".join(lines) + "\n")
    return path


def loops_of(worker: str, path: Path) -> list[dict]:
    found: list[dict] = []
    rw.stream_progress(worker, path, found)
    return found


def test_loops_flag_repeated_failing_command(tmp_path: Path) -> None:
    run = {"type": "command_execution", "command": "pytest tests/test_a.py -x"}
    events = codex_events(tmp_path / "codex.jsonl", [run] * 4 + [{"type": "agent_message", "text": "hm"}])
    assert loops_of("codex", events) == [{"tool": "command", "sample": "pytest tests/test_a.py -x", "count": 4}]
    events = claude_events(tmp_path / "claude.jsonl", [(f"t{i}", "Bash", {"command": "make test"}) for i in range(3)])
    assert loops_of("claude", events) == [{"tool": "Bash", "sample": "make test", "count": 3}]
    assert loops_of("claude", claude_events(tmp_path / "two.jsonl", [("a", "Bash", {"command": "ls"})] * 1)) == []


def test_loops_merge_paginated_refetches(tmp_path: Path) -> None:
    calls = [("t1", "Bash", {"command": "grep -n TODO big.log | head -n 50"}),
             ("t2", "Bash", {"command": "grep -n TODO big.log | head -n 100"}),
             ("t3", "Bash", {"command": "grep -n TODO big.log | tail -20"}),
             ("t4", "Bash", {"command": "grep -n TODO big.log | head -200 | tail -n 100"})]
    loops = loops_of("claude", claude_events(tmp_path / "claude.jsonl", calls))
    assert loops == [{"tool": "Bash", "sample": "grep -n TODO big.log | head -n 50", "count": 4}]
    items = [{"type": "command_execution", "command": f"/bin/zsh -lc 'cat log.txt | head -n {i}'"} for i in (40, 80, 120)]
    assert loops_of("codex", codex_events(tmp_path / "codex.jsonl", items)) == [
        {"tool": "command", "sample": "/bin/zsh -lc 'cat log.txt | head -n 40'", "count": 3}]
    assert rw.canonical_shell("cat a.txt | head -n 5") == "cat a.txt"
    assert rw.canonical_shell("git log -5 file2.py") == "git log -N file2.py"


def test_loops_keep_numeric_path_segments_and_report_post_edit_samples(tmp_path: Path) -> None:
    paths = [(f"c{n}", "Bash", {"command": f"cat fixtures/{n}/input"}) for n in (10, 20, 30)]
    assert loops_of("claude", claude_events(tmp_path / "paths.jsonl", paths)) == []
    calls = [("h0", "Bash", {"command": "head -n 10 big.log"}), ("e", "Edit", {"file_path": "a.py"})]
    calls += [(f"h{i}", "Bash", {"command": "head -n 50 big.log"}) for i in range(1, 4)]
    assert loops_of("claude", claude_events(tmp_path / "edit.jsonl", calls)) == [
        {"tool": "Bash", "sample": "head -n 50 big.log", "count": 3}]


def test_loops_count_replayed_claude_tool_use_once(tmp_path: Path) -> None:
    replayed = [("same", "Bash", {"command": "make test"})] * 3 + [("other", "Bash", {"command": "make test"})]
    assert loops_of("claude", claude_events(tmp_path / "replay.jsonl", replayed)) == []
    distinct = [(f"id{i}", "Bash", {"command": "make test"}) for i in range(3)] + [("id0", "Bash", {"command": "make test"})]
    assert loops_of("claude", claude_events(tmp_path / "distinct.jsonl", distinct))[0]["count"] == 3


def test_loops_ignore_edit_test_fix_cycles(tmp_path: Path) -> None:
    test = ("Bash", {"command": "pytest -q"})
    calls = []
    for i, editor in enumerate(("Edit", "Write", "MultiEdit", "NotebookEdit")):
        calls += [(f"r{i}a", *test), (f"r{i}b", *test), (f"e{i}", editor, {"file_path": "a.py"})]
    calls.append(("last", *test))
    assert loops_of("claude", claude_events(tmp_path / "claude.jsonl", calls)) == []
    run = {"type": "command_execution", "command": "cargo test"}
    change = {"type": "file_change", "changes": [{"path": "src/lib.rs"}]}
    assert loops_of("codex", codex_events(tmp_path / "codex.jsonl", [run, run, change, run, run, change, run])) == []


def test_loops_keep_distinct_searches_and_files_apart(tmp_path: Path) -> None:
    searches = [("g1", "Grep", {"pattern": "foo", "path": "src"}), ("g2", "Grep", {"pattern": "foo", "path": "tests"}),
                ("g3", "Grep", {"pattern": "bar", "path": "src"}), ("g4", "Grep", {"pattern": "foo", "path": "lib"}),
                ("g5", "Glob", {"pattern": "**/*.py"}), ("g6", "Glob", {"pattern": "**/*.ts"}),
                ("r1", "Read", {"file_path": "a.py"}), ("r2", "Read", {"file_path": "b.py"}),
                ("r3", "Read", {"file_path": "c.py"})]
    assert loops_of("claude", claude_events(tmp_path / "distinct.jsonl", searches)) == []
    rereads = [(f"r{i}", "Read", {"file_path": "big.py", "offset": i * 100, "limit": 100}) for i in range(3)]
    rereads += [(f"g{i}", "Grep", {"pattern": "foo", "path": "src"}) for i in range(3)]
    assert loops_of("claude", claude_events(tmp_path / "rereads.jsonl", rereads)) == [
        {"tool": "Grep", "sample": "foo in src", "count": 3},
        {"tool": "Read", "sample": "big.py", "count": 3},
    ]


def test_status_shows_loops_only_when_present(env, capsys) -> None:
    assert start(env, capsys, "claude")[0] == 0
    status = lambda: call(capsys, "status", "--slug", "feat", "--repo-root", str(env["repo"]))[1]["delegations"][0]
    assert "loops" not in status()
    events = env["task"] / "events.jsonl"
    claude_events(events, [(f"t{i}", "Bash", {"command": f"npm test 2>&1 | tail -n {i}"}) for i in range(5)])
    entry = status()
    assert entry["loops"] == [{"tool": "Bash", "sample": "npm test 2>&1 | tail -n 0", "count": 5}]
    assert entry["steps"] == 5 and not any("token" in key or "cost" in key for key in entry["loops"][0])


# ---------------------------------------------------------------- bundle metadata


def stats_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "stats"
    repo.mkdir()
    run_git(repo, "init", "-q", "-b", "main")
    (repo / "old.txt").write_text("".join(f"line {i}\n" for i in range(10)))
    run_git(repo, "add", "old.txt")
    run_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "init")  # pii:allow
    return repo


def test_diff_stats_follows_pure_renames_like_changed_files(tmp_path: Path) -> None:
    repo = stats_repo(tmp_path)
    run_git(repo, "mv", "old.txt", "new.txt")
    tree = run_git(repo, "write-tree").strip()
    layout = type("L", (), {"worktree": repo})()
    assert rw.diff_stats(layout, tree) == {
        "files": [{"path": "new.txt", "insertions": 0, "deletions": 0, "binary": False}],
        "totals": {"files": 1, "insertions": 0, "deletions": 0, "binary_files": 0},
    }
    assert rw.tree_files(layout, tree) == ["new.txt"]


def test_diff_stats_parses_special_and_non_utf8_paths_as_bytes(tmp_path: Path) -> None:
    repo = stats_repo(tmp_path)
    blob = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin"], input=b"a\nb\n",
                          check=True, capture_output=True).stdout.strip().decode()
    for name in (b"cr\rname.txt", b"caf\xe9.txt"):  # added through the index: no file system needs to allow them
        subprocess.run([b"git", b"-C", bytes(repo), b"update-index", b"--add", b"--cacheinfo",
                        b"100644," + blob.encode() + b"," + name], check=True, capture_output=True)
    tree = run_git(repo, "write-tree").strip()
    stats = rw.diff_stats(type("L", (), {"worktree": repo})(), tree)
    assert [entry["path"] for entry in stats["files"]] == ["caf�.txt", "cr\rname.txt"]
    assert stats["totals"] == {"files": 2, "insertions": 4, "deletions": 0, "binary_files": 0}


def test_bundle_reports_diff_stats_and_exact_bundle_bytes(env, capsys) -> None:
    repo = env["repo"]
    assert start(env, capsys)[0] == 0
    worktree = repo / ".delegate-code" / "feat"
    (worktree / "README.md").write_text("hello there\n")
    (worktree / "multi.txt").write_text("a\nb\nc\n")
    (worktree / "bin.dat").write_bytes(b"\x00\x01\x02binary\x00")
    code, out = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == 0
    assert out["diff_stats"] == {
        "files": [
            {"path": "README.md", "insertions": 1, "deletions": 1, "binary": False},
            {"path": "bin.dat", "insertions": None, "deletions": None, "binary": True},
            {"path": "feature.txt", "insertions": 1, "deletions": 0, "binary": False},
            {"path": "multi.txt", "insertions": 3, "deletions": 0, "binary": False},
        ],
        "totals": {"files": 4, "insertions": 5, "deletions": 1, "binary_files": 1},
    }
    review = repo / ".delegate-code" / "feat.review"
    assert out["bundle_bytes"] == {name: (review / name).stat().st_size for name in ("brief.md", "final.md", "diff.patch", "manifest.json")}
    expected = subprocess.run(["git", "-C", str(worktree), "diff", "--binary", "HEAD", out["fingerprint"]],
                              check=True, capture_output=True).stdout
    assert (review / "diff.patch").read_bytes() == expected  # verbatim

    (worktree / "later.txt").write_text("x\ny\n")
    code, second = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo),
                        "--since-fingerprint", out["fingerprint"])
    assert code == 0 and set(second["bundle_bytes"]) == {"brief.md", "final.md", "diff.patch", "delta.patch", "manifest.json"}
    assert all(size == (review / name).stat().st_size for name, size in second["bundle_bytes"].items())
    assert second["diff_stats"]["totals"] == {"files": 5, "insertions": 7, "deletions": 1, "binary_files": 1}
    expected = subprocess.run(["git", "-C", str(worktree), "diff", "--binary", "HEAD", second["fingerprint"]],
                              check=True, capture_output=True).stdout
    delta = subprocess.run(["git", "-C", str(worktree), "diff", "--binary", out["fingerprint"], second["fingerprint"]],
                           check=True, capture_output=True).stdout
    assert (review / "diff.patch").read_bytes() == expected and (review / "delta.patch").read_bytes() == delta


# ---------------------------------------------------------------- scope reservations and review manifests


@pytest.mark.parametrize("bad", [
    "", " ", "/abs", "..", "../src", "src/../file.py", "./../file.py", "\\abs", "src\\file.py",
    "src/\0bad", "src/\nbad", "src/\rbad", "src/\tbad", "src/\x1fbad", "src/\x7fbad", "src/\x9fbad",
    "src/\u2028bad", "src/\u2029bad", ".", "./", ".///./",
])
def test_allowed_path_validation_precedes_repo_changes(env, capsys, bad) -> None:
    code, out = start(env, capsys, "codex", "feat", "--allowed-path", bad)
    assert code == rw.ERROR_EXIT_CODE and "--allowed-path" in out["error"]
    assert not (env["repo"] / ".delegate-code").exists()
    assert run_git(env["repo"], "branch", "--list", "delegate-code/*") == ""


@pytest.mark.parametrize("bad", [None, 42, ["src"]])
def test_allowed_path_requires_strings(bad) -> None:
    with pytest.raises(rw.RunnerError, match="--allowed-path"):
        rw.normalize_allowed_paths([bad])


def test_allowed_paths_normalize_deduplicate_and_survive_resume(env, capsys) -> None:
    assert rw.parse_args(["start", "--slug", "feat", "--worker", "codex", "--task-dir", "/tmp"]).allowed_path == []
    assert start(env, capsys, "codex", "feat", "--allowed-path", "./src//**", "--allowed-path", "src/**",
                 "--allowed-path", "././tests///test_?.py", "--allowed-path", "feature.txt")[0] == 0
    expected = ["src/**", "tests/test_?.py", "feature.txt"]
    layout = rw.Layout(env["repo"], "feat")
    assert json.loads(rw.read_note(layout)["allowed_paths"]) == expected
    assert resume(env, capsys, "feat", "codex")[0] == 0
    assert json.loads(rw.read_note(layout)["allowed_paths"]) == expected


@pytest.mark.parametrize("path,pattern,expected", [
    ("skills/a.py", "skills/**", True), ("skills/a/b.py", "skills/**", True), ("skills", "skills/**", True),
    ("a.py", "**/*.py", True), ("x/y/a.py", "**/*.py", True), ("a.py", "*.py", True),
    ("x/a.py", "*.py", False), ("a/b.py", "*/*.py", True), ("a/b/c.py", "*/*.py", False),
    ("src/a.py", "src/?.py", True), ("src/ab.py", "src/?.py", False), ("a/b", "a?b", False),
    ("src/a/b.py", "src/**/b.py", True), ("src/b.py", "src/**/b.py", True),
    ("src/a/b.txt", "src/**/b.py", False), ("Src/a.py", "src/**", False),
    (".hidden.py", "*.py", True), ("src/a.py", "src/[ab].py", True),
    ("x/a/y/b.py", "**/a/**/b.py", True), ("a/b.py", "**/a/**/b.py", True),
])
def test_path_matches_allowed_posix_globs(path, pattern, expected) -> None:
    assert rw.path_matches_allowed(path, [pattern]) is expected
    assert rw.path_matches_allowed(path, []) is False
    assert rw.path_matches_allowed(path, ["unrelated", pattern]) is expected


@pytest.mark.parametrize("left,right", [
    ("src/a.py", "src/a.py"), ("src/**", "src/a.py"), ("src/**", "src/sub/**"),
    ("src/*.py", "src/foo.py"), ("src/?.py", "src/a.py"),
    ("src/*/a.py", "src/sub/*.py"), ("**/*.py", "lib/**"),
])
@pytest.mark.parametrize("reverse", [False, True])
def test_start_rejects_live_overlapping_scope(env, capsys, left, right, reverse) -> None:
    if reverse:
        left, right = right, left
    write_note(env["repo"], "other", env["task"], pid=str(os.getpid()), status="ok", allowed_paths=json.dumps([right]))
    code, out = start(env, capsys, "codex", "feat", "--allowed-path", left)
    assert code == rw.ERROR_EXIT_CODE
    assert all(value in out["error"] for value in ("other", left, right))
    assert not (env["repo"] / ".delegate-code" / "feat").exists()
    assert not (env["root"] / "argv.log").exists()


def test_simultaneous_starts_reserve_overlapping_scope_once(env, monkeypatch) -> None:
    import threading

    barrier = threading.Barrier(2)
    rejected = threading.Event()
    results: list[object] = []

    def execute_reserved(layout, note, *args):
        assert rw.read_note(layout)["allowed_paths"] == json.dumps(["src/**"])
        assert rw.pid_alive(rw.read_note(layout)["pid"])
        assert rejected.wait(10), "second start did not reject while the first held its scope"
        return {"status": "reserved", "slug": layout.slug}

    monkeypatch.setattr(rw, "execute", execute_reserved)

    def run(slug):
        task = env["root"] / slug
        task.mkdir()
        (task / "brief.md").write_text("Edit src.\n")
        args = rw.parse_args([
            "start", "--slug", slug, "--worker", "codex", "--task-dir", str(task),
            "--repo-root", str(env["repo"]), "--binary", str(env["bin"] / "codex"),
            "--allowed-path", "src/**",
        ])
        barrier.wait()
        try:
            results.append(rw.cmd_start(args))
        except Exception as exc:
            results.append(exc)
            rejected.set()

    threads = [threading.Thread(target=run, args=(slug,), daemon=True) for slug in ("one", "two")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert all(not thread.is_alive() for thread in threads)
    errors = [result for result in results if isinstance(result, rw.RunnerError)]
    assert len(results) == 2 and len(errors) == 1, results
    assert "scope overlaps running delegation" in str(errors[0])
    assert len(list((env["repo"] / ".delegate-code").glob("*.run"))) == 1
    assert len(run_git(env["repo"], "branch", "--list", "delegate-code/*").splitlines()) == 1


@pytest.mark.parametrize("state", ["finished", "abandoned"])
def test_start_allows_scope_overlap_with_idle_delegations(env, capsys, state, tmp_path) -> None:
    other_task = tmp_path / "other-task"
    other_task.mkdir()
    if state == "finished":
        (other_task / "last.md").write_text("done\n")
    write_note(env["repo"], "other", other_task, pid="", started="2020-01-01T00:00:00Z",
               allowed_paths=json.dumps(["src/**"]))
    assert rw.inspect(rw.Layout(env["repo"], "other"))["state"] == state
    assert start(env, capsys, "codex", "feat", "--allowed-path", "src/foo.py")[0] == 0


@pytest.mark.parametrize("other,new", [
    (["src/**"], ["tests/**"]), (["src/a.py"], ["src/b.py"]), (["src/**"], ["src2/**"]),
    ([], ["src/**"]), (["src/**"], []), (["src/*.py"], ["docs/*.py"]),
])
def test_start_allows_disjoint_or_unspecified_live_scope(env, capsys, other, new) -> None:
    write_note(env["repo"], "other", env["task"], pid=str(os.getpid()), allowed_paths=json.dumps(other))
    flags = [value for pattern in new for value in ("--allowed-path", pattern)]
    assert start(env, capsys, "codex", "feat", *flags)[0] == 0


@pytest.mark.parametrize("path", [
    "AGENTS.md", "sub/CLAUDE.md", ".cursor/rules/local.mdc", ".cursorrules", ".github/copilot-instructions.md",
    "Makefile", "nested/Makefile", "GNUmakefile", "pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini",
    "web/package.json", "rust/Cargo.toml", "server/go.mod", "tests/helper.txt", "src/test/data/file.json",
    "test_worker.py", "src/worker_test.py", "web/foo.test.tsx", "web/foo.spec.js", "sub/conftest.py",
])
def test_is_check_or_rules_file(path) -> None:
    assert rw.is_check_or_rules_file(path)


@pytest.mark.parametrize("path", [
    "src/main.py", "contest/data.json", "testdata/helper.txt", "tests.txt", "package.json.bak", "foo_test.js",
    "test_worker.txt", "myMakefile", "config.toml", "notes/AGENTS.md.bak",
])
def test_is_not_check_or_rules_file(path) -> None:
    assert not rw.is_check_or_rules_file(path)


@pytest.mark.parametrize("scoped", [False, True])
def test_bundle_status_scope_checks_and_manifest(env, capsys, scoped) -> None:
    repo = env["repo"]
    (repo / "AGENTS.md").write_text("original rules\n")
    run_git(repo, "add", "AGENTS.md")
    run_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "rules")  # pii:allow
    flags = ["--allowed-path", "src/**", "--allowed-path", "feature.txt"] if scoped else []
    assert start(env, capsys, "codex", "feat", *flags)[0] == 0
    layout = rw.Layout(repo, "feat")
    paths = ["AGENTS.md", "Makefile", "tests/helper.txt", "src/main.py", "docs/notes with spaces.md", "src/tab\tname.py", "src/new\nline.py"]
    for path in paths:
        file = layout.worktree / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("changed\n")
    # A staged deletion and staged addition must be reported along with unstaged and untracked paths.
    run_git(layout.worktree, "rm", "README.md")
    run_git(layout.worktree, "add", "Makefile")
    changed = sorted([*paths, "README.md", "feature.txt"])
    touched = ["AGENTS.md", "Makefile", "tests/helper.txt"]
    outside = ["AGENTS.md", "Makefile", "README.md", "docs/notes with spaces.md", "tests/helper.txt"] if scoped else []
    index = Path(run_git(layout.worktree, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
    before_index = index.read_bytes()
    before_files = sorted(file.relative_to(layout.worktree) for file in layout.worktree.rglob("*") if file.is_file())
    for command in ("status", "bundle"):
        code, result = call(capsys, command, "--slug", "feat", "--repo-root", str(repo))
        assert code == 0, result
        entry = result["delegations"][0] if command == "status" else result
        assert entry["changed_files"] == changed
        assert entry["touched_check_files"] == touched
        if scoped:
            assert entry["allowed_paths"] == ["src/**", "feature.txt"]
            assert entry["out_of_scope_files"] == outside
        else:
            assert "allowed_paths" not in entry and "out_of_scope_files" not in entry
        assert index.read_bytes() == before_index
        assert sorted(file.relative_to(layout.worktree) for file in layout.worktree.rglob("*") if file.is_file()) == before_files
    manifest_path = layout.review / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    assert manifest == {
        "slug": "feat", "worker": "codex", "fingerprint": result["fingerprint"],
        "base_commit": rw.read_note(layout)["base_commit"], "since_fingerprint": None,
        "changed_files": changed, "diff_stats": result["diff_stats"],
        "allowed_paths": ["src/**", "feature.txt"] if scoped else [], "out_of_scope_files": outside,
        "touched_check_files": touched, "base_rules_files": ["AGENTS.md"], "last_check": None,
        "bundle_files": ["brief.md", "diff.patch", "final.md"],
    }
    assert manifest_path.read_text() == json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    assert result["bundle_bytes"]["manifest.json"] == manifest_path.stat().st_size
    (layout.worktree / "feature.txt").write_text("corrected\n")
    assert check(env, capsys, "feat", "--check-cmd", "true")[0] == 0
    # A planted manifest link must be replaced without changing its target.
    target = env["root"] / "external-manifest"
    target.write_text("keep\n")
    manifest_path.unlink()
    manifest_path.symlink_to(target)
    code, delta = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo),
                       "--since-fingerprint", result["fingerprint"])
    assert code == 0 and delta["delta_files"] == ["feature.txt"]
    assert target.read_text() == "keep\n" and not manifest_path.is_symlink()
    second = json.loads(manifest_path.read_text())
    assert second == {
        **manifest, "fingerprint": delta["fingerprint"], "since_fingerprint": result["fingerprint"],
        "diff_stats": delta["diff_stats"], "bundle_files": ["brief.md", "delta.patch", "diff.patch", "final.md"],
        "last_check": json.loads(rw.read_note(layout)["last_check"]),
    }
    assert set(delta["bundle_bytes"]) == {*second["bundle_files"], "manifest.json"}
    assert all(size == (layout.review / name).stat().st_size for name, size in delta["bundle_bytes"].items())


@pytest.mark.parametrize("last_check", [None, "not-json", "[]", "false"])
def test_legacy_scope_note_and_missing_or_invalid_check_manifest(env, capsys, last_check) -> None:
    assert start(env, capsys)[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    note = rw.read_note(layout)
    note.pop("allowed_paths")
    if last_check is not None:
        note["last_check"] = last_check
    rw.write_note(layout, note)
    code, status = call(capsys, "status", "--slug", "feat", "--repo-root", str(env["repo"]))
    assert code == 0 and "allowed_paths" not in status["delegations"][0]
    assert "touched_check_files" not in status["delegations"][0]
    code, bundle = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(env["repo"]))
    assert code == 0 and "allowed_paths" not in bundle and "touched_check_files" not in bundle
    manifest = json.loads((layout.review / "manifest.json").read_text())
    assert manifest["allowed_paths"] == manifest["out_of_scope_files"] == manifest["touched_check_files"] == []
    assert manifest["base_rules_files"] == [] and manifest["last_check"] is None


@pytest.mark.parametrize("worker,name", [
    ("codex", "worker.log"), ("claude", "worker.log"), ("agy", "worker.log"),
    ("codex", "events.jsonl"), ("codex", "last.md"), ("codex", "result.json"),
])
@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_start_preflights_output_paths_before_reserving_note(env, capsys, worker, name, kind) -> None:
    external = env["root"] / "external-output"
    external.write_bytes(b"preserve external bytes\n")
    output = env["task"] / name
    if kind == "symlink":
        output.symlink_to(external)
    else:
        output.mkdir()
    code, out = start(env, capsys, worker)
    assert code == rw.ERROR_EXIT_CODE and ("escapes" if kind == "symlink" else "directory") in out["error"]
    layout = rw.Layout(env["repo"], "feat")
    assert not layout.note.exists() and not layout.worktree.exists()
    assert not (env["root"] / "argv.log").exists()
    assert external.read_bytes() == b"preserve external bytes\n"
    output.unlink() if kind == "symlink" else output.rmdir()
    assert start(env, capsys, worker)[0] == 0


@pytest.mark.parametrize("failure", ["path", "read", "note", "launch"])
def test_start_releases_reserved_note_on_prelaunch_failure(env, capsys, monkeypatch, failure) -> None:
    execute = rw.execute
    previous = env["task"] / "last.md"
    previous.write_bytes(b"previous final\n")

    def fail(*args, **kwargs):
        raise OSError(errno.EIO, "prelaunch failure")

    def execute_with_failure(*args, **kwargs):
        if failure == "path":
            (env["task"] / "worker.log").symlink_to(env["root"] / "outside.log")
        elif failure == "read":
            read_bytes = Path.read_bytes

            def failing_read(path):
                if path == previous:
                    return fail()
                return read_bytes(path)

            patch.setattr(Path, "read_bytes", failing_read)
        else:
            patch.setattr(rw, "write_note" if failure == "note" else "run_watched", fail)
        return execute(*args, **kwargs)

    with monkeypatch.context() as patch:
        # Use the same context for the injected failures so the retry has a working runner.
        patch.setattr(rw, "execute", execute_with_failure)
        code, out = start(env, capsys)
    assert code == rw.ERROR_EXIT_CODE
    assert ("escapes" if failure == "path" else "prelaunch failure") in out["error"]
    layout = rw.Layout(env["repo"], "feat")
    assert layout.worktree.is_dir() and not layout.note.exists()
    assert previous.read_bytes() == b"previous final\n"
    assert not (env["root"] / "argv.log").exists()
    if failure == "path":
        (env["task"] / "worker.log").unlink()
    assert start(env, capsys, "codex", "feat", "--existing-worktree")[0] == 0


def test_start_preserves_note_after_worker_started_failure(env, capsys, monkeypatch) -> None:
    def fail_after_start(command, cwd, stdin, stdout, stderr, timeout, on_start, log_mode):
        on_start(os.getpid())
        raise OSError(errno.EIO, "after launch")

    monkeypatch.setattr(rw, "run_watched", fail_after_start)
    code, out = start(env, capsys)
    assert code == rw.ERROR_EXIT_CODE and "could not run" in out["error"]
    note = rw.read_note(rw.Layout(env["repo"], "feat"))
    assert note is not None and note["status"] == "failed"


@pytest.mark.parametrize("corrupt", ["not-json", "{}", '["../outside"]', '[42]'])
def test_corrupt_allowed_paths_do_not_break_status_or_cleanup(env, capsys, corrupt) -> None:
    repo = env["repo"]
    assert start(env, capsys, "codex", "feat", "--allowed-path", "feature.txt")[0] == 0
    layout = rw.Layout(repo, "feat")
    note = rw.read_note(layout)
    note["allowed_paths"] = corrupt
    rw.write_note(layout, note)
    write_note(repo, "other", env["task"], allowed_paths='["other/**"]')
    code, status = call(capsys, "status", "--repo-root", str(repo))
    assert code == 0 and len(status["delegations"]) == 2
    entry, other = status["delegations"]
    assert entry["slug"] == "feat" and entry["state"] == "finished"
    assert "allowed_paths" not in entry and "out_of_scope_files" not in entry
    assert other["allowed_paths"] == ["other/**"]
    code, bundle = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == rw.ERROR_EXIT_CODE and "allowed" in bundle["error"]
    note["pid"] = str(os.getpid())
    rw.write_note(layout, note)
    with pytest.raises(rw.RunnerError):
        rw.require_no_scope_overlap(rw.Layout(repo, "new"), ["feature.txt"])
    note["pid"] = ""
    rw.write_note(layout, note)
    code, cleaned = call(capsys, "cleanup", "--slug", "feat", "--repo-root", str(repo), "--confirm")
    assert code == 0 and cleaned["status"] == "cleaned"
    assert not layout.note.exists() and not layout.worktree.exists()


@pytest.mark.parametrize("failed_commands", [("diff",), ("ls-files",), ("diff", "ls-files")])
def test_status_tolerates_git_inspection_errors_in_one_worktree(env, capsys, monkeypatch, failed_commands) -> None:
    assert start(env, capsys)[0] == 0
    assert start(env, capsys, "codex", "other")[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    git = rw.git
    failures = []

    def failing_git(cwd, *args, **kwargs):
        if cwd == layout.worktree and any(command in args for command in failed_commands):
            assert kwargs.get("check") is False
            failures.append(args)
            return subprocess.CompletedProcess(args, 128, stdout=b"", stderr=b"inspection failed")
        return git(cwd, *args, **kwargs)

    monkeypatch.setattr(rw, "git", failing_git)
    code, status = call(capsys, "status", "--repo-root", str(env["repo"]))
    assert code == 0 and len(failures) == len(failed_commands)
    assert {entry["slug"]: entry["state"] for entry in status["delegations"]} == {"feat": "finished", "other": "finished"}
    assert status["delegations"][0]["changed_files"] == ([] if "ls-files" in failed_commands else ["feature.txt"])
    assert status["delegations"][1]["changed_files"] == ["feature.txt"]


def test_resume_preflights_directory_output_before_spending_slot(env, capsys) -> None:
    assert start(env, capsys, "codex", "feat")[0] == 0
    layout = rw.Layout(env["repo"], "feat")
    prior = (env["task"] / "last.md").read_bytes()
    (env["task"] / "result.json").mkdir()
    code, out = resume(env, capsys, "feat", "codex")
    assert code == rw.ERROR_EXIT_CODE and "directory" in out["error"]
    assert (env["task"] / "last.md").read_bytes() == prior
    assert rw.read_note(layout)["resumes"] == "0"
    (env["task"] / "result.json").rmdir()
    assert resume(env, capsys, "feat", "codex")[0] == 0


def test_timeout_resume_does_not_spend_post_review_correction_slot(env, capsys, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_MODE", "hang")
    monkeypatch.setattr(rw, "TERM_GRACE_SECONDS", 0.2)
    code, out = start(env, capsys, "claude", "feat", "--timeout-seconds", "1")
    assert code == 124 and out["status"] == "timeout"
    layout = rw.Layout(env["repo"], "feat")
    assert rw.read_note(layout)["resumes"] == "0" and rw.read_note(layout)["timeout_resumes"] == "0"
    # First continuation after timeout uses timeout_resumes, leaving resumes at 0.
    monkeypatch.delenv("FAKE_MODE")
    code, out = resume(env, capsys, "feat", "claude", "--fresh")
    assert code == 0 and out["status"] == "ok"
    note = rw.read_note(layout)
    assert note["timeout_resumes"] == "1" and note["resumes"] == "0"
    # A post-review correction still succeeds once and spends resumes.
    code, out = resume(env, capsys, "feat", "claude")
    assert code == 0 and out["status"] == "ok"
    assert rw.read_note(layout)["resumes"] == "1"
    # A further correction is rejected.
    code, out = resume(env, capsys, "feat", "claude")
    assert code == rw.ERROR_EXIT_CODE and "at most one correction resume" in out["error"]


def test_second_timeout_resume_and_malformed_timeout_resumes_are_rejected(env, capsys, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_MODE", "hang")
    monkeypatch.setattr(rw, "TERM_GRACE_SECONDS", 0.2)
    assert start(env, capsys, "codex", "feat", "--timeout-seconds", "1")[0] == 124
    # Continuation times out too: timeout_resumes becomes 1, second timeout continuation is refused.
    assert resume(env, capsys, "feat", "codex", "--fresh", "--timeout-seconds", "1")[0] == 124
    layout = rw.Layout(env["repo"], "feat")
    assert rw.read_note(layout)["timeout_resumes"] == "1" and rw.read_note(layout)["resumes"] == "0"
    code, out = resume(env, capsys, "feat", "codex", "--fresh")
    assert code == rw.ERROR_EXIT_CODE and "at most one timeout continuation resume" in out["error"]
    # Malformed timeout_resumes fails cleanly.
    note = rw.read_note(layout)
    note["timeout_resumes"] = "bad"
    rw.write_note(layout, note)
    code, out = resume(env, capsys, "feat", "codex", "--fresh")
    assert code == rw.ERROR_EXIT_CODE and "timeout_resumes is not a whole number" in out["error"]


def test_resume_fresh_includes_brief_allowed_paths_time_limit_and_restricted_hint(env, capsys, monkeypatch) -> None:
    stdin_log = env["root"] / "stdin.txt"
    monkeypatch.setenv("FAKE_STDIN_LOG", str(stdin_log))
    assert start(env, capsys, "claude", "feat", "--allowed-path", "src/**", "--allowed-path", "feature.txt")[0] == 0
    assert resume(env, capsys, "feat", "claude", "--fresh", "--timeout-seconds", "1200")[0] == 0
    sent = stdin_log.read_text()
    assert "## Original Brief" in sent and "Add feature.txt." in sent
    assert "## Allowed Paths" in sent and "- `src/**`" in sent and "- `feature.txt`" in sent
    assert "## Correction / Continuation" in sent and "Also say resumed." in sent
    assert "Time limit: 1200s" in sent and rw.CLAUDE_RESTRICTED_HINT in sent
    assert (env["task"] / "runtime-fix.md").read_text() == sent
    assert (env["task"] / "brief.md").read_text() == "Add feature.txt.\n"
    assert (env["task"] / "fix.md").read_text() == "Also say resumed.\n"
    # Full-access Claude omits the restricted-mode hint.
    assert start(env, capsys, "claude", "full", "--full-access", "--timeout-seconds", "600")[0] == 0
    assert rw.CLAUDE_RESTRICTED_HINT not in stdin_log.read_text()


def test_bundle_delta_author_requires_since_fingerprint_and_records_in_manifest(env, capsys) -> None:
    repo = env["repo"]
    assert start(env, capsys, "codex", "feat")[0] == 0
    code, err = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo), "--delta-author", "caller")
    assert code == rw.ERROR_EXIT_CODE and "--delta-author requires --since-fingerprint" in err["error"]
    code, first = call(capsys, "bundle", "--slug", "feat", "--repo-root", str(repo))
    assert code == 0
    (rw.Layout(repo, "feat").worktree / "feature.txt").write_text("caller fix\n")
    code, delta = call(
        capsys, "bundle", "--slug", "feat", "--repo-root", str(repo),
        "--since-fingerprint", first["fingerprint"], "--delta-author", "caller",
    )
    assert code == 0 and delta["delta_author"] == "caller"
    manifest = json.loads((rw.Layout(repo, "feat").review / "manifest.json").read_text())
    assert manifest["delta_author"] == "caller"

