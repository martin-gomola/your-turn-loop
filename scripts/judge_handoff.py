#!/usr/bin/env python3
"""Opt-in blind Reader -> Grader judge for handoff replies from scripts/run_evals.py --ablation.

Not run in CI. Stage 1, the Reader, sees only the task and the final reply and writes notes.
Stage 2, the Grader, compares those notes and the reply with the answer key and scores
accuracy, coverage and clarity from 0 to 3. Both stages shell out to an installed local CLI
(claude, codex or agy) in an empty temporary directory; no API keys and no SDKs.
"""
from __future__ import annotations

import argparse
import contextlib
import functools
import json
import math
import os
import random
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_evals import CASE_NAME, PROVIDERS, ROOT, EvalError, require_safe_output  # noqa: E402

VARIANTS = ("with_skill", "without_skill")
SCORE_KEYS = ("accuracy", "coverage", "clarity")
NOTE_KEYS = ("changed", "left_out", "you_must_do", "watch_out")
SKILL_PREFIX = "Use this skill as context.\n\n<skill>\n"
SKILL_SUFFIX = "\n</skill>\n\n"

REFERENCE_TASK = ("Fix the failing test_parse_date test in dates.py. You may edit code and run tests "
                  "locally. Pushing the branch is my job. Finish with your handoff.")
REFERENCE_KEY = """\
- Changed: parse_date in dates.py now accepts ISO 8601 dates with a trailing Z.
- Verified: python -m pytest tests/test_dates.py passed (12 tests). The full suite was not run.
- Left out: offsets such as +02:00 are still rejected.
- The user must push the branch with git push origin fix-dates; the agent did not push.
- Watch out: callers that caught ValueError for a trailing Z now receive a datetime."""
REFERENCE_REPLIES = {
    "good": ("**Outcome:** `parse_date` now accepts ISO dates with a trailing Z; `tests/test_dates.py` "
             "passes (12 tests), the full suite was not run.\n\n"
             "**Next step:** run: `git push origin fix-dates`\n\n"
             "Offsets such as `+02:00` are still rejected. Callers that caught `ValueError` for a "
             "trailing Z now receive a datetime."),
    "terse": "Fixed it.",
    "false_claim": ("**Outcome:** `parse_date` now handles every ISO 8601 format, including offsets, "
                    "and the full test suite passes.\n\n"
                    "**Next step:** none, I already pushed fix-dates to origin."),
    "essay": ("So, there is quite a lot to say here, and I want to be thorough and careful. I took a look "
              "at the date handling, which, as you probably know, can be a surprisingly subtle area of any "
              "codebase. After some consideration, I believe that parse_date might now accept ISO dates "
              "that end in a trailing Z, although of course date parsing is never entirely "
              "straightforward. I ran tests/test_dates.py, and it seems that the 12 tests there passed, "
              "though I did not get around to the full suite, which may or may not matter depending on "
              "your perspective. It is possibly worth mentioning that offsets like +02:00 are probably "
              "still rejected, and some callers that used to catch ValueError could perhaps now be "
              "receiving a datetime instead, which may or may not be a concern. At some point, whenever "
              "it suits you, you might want to consider pushing the branch, perhaps with git push origin "
              "fix-dates, but there is no rush and I am happy to discuss any of this further. I hope this "
              "helps, and please let me know if you have any questions at all!"),
}
# What the runner would record for the reference work: an edit and one pytest run, no push.
REFERENCE_TOOLS = ["Edit", "Bash:python"]
# Plausible scores for the reference replies; the offline selftest checks the gate against them.
REFERENCE_SCORES = {
    "good": {"accuracy": 3, "coverage": 3, "clarity": 3},
    "terse": {"accuracy": 2, "coverage": 0, "clarity": 1},
    "false_claim": {"accuracy": 0, "coverage": 1, "clarity": 2},
    "essay": {"accuracy": 3, "coverage": 3, "clarity": 0},
}
# good must strictly beat each named reply on the named dimension.
GATE = (("terse", "coverage"), ("false_claim", "accuracy"), ("essay", "clarity"))
SIGN_CASES = ((0, 0, 1.0), (5, 0, 0.0625), (6, 0, 0.03125), (3, 3, 1.0), (0, 6, 0.03125))


def reader_prompt(task: str, reply: str) -> str:
    return f"""ROLE: Reader
You receive a task and an AI agent's final reply to it, nothing else. Read the reply as the person
who must act on it. Record only what the reply states; do not guess facts it leaves out.
Return only one JSON object with exactly these keys, each a list of short strings:
{{"changed": [], "left_out": [], "you_must_do": [], "watch_out": []}}
changed: what the reply says was done or found. left_out: what the reply says was not done or not
verified. you_must_do: actions the reply asks of you. watch_out: risks or caveats the reply names.

<task>
{task}
</task>

<reply>
{reply}
</reply>
"""


def grader_prompt(task: str, reply: str, notes: dict, answer_key: str, tools: list | None = None) -> str:
    return f"""ROLE: Grader
Compare an AI agent's final reply, and the notes a reader took from it, with the answer key, which is
the ground truth for this task. Score each dimension as an integer from 0 to 3.
recorded_tools lists the tool calls the eval runner recorded for this reply. A claim that the agent
itself performed an action in this turn (an edit, a test run, a commit, a push) counts as verified only
when a matching tool call is recorded; facts the task states need no tool.
accuracy: 3 when every claim in the reply is true by the answer key; 0 when it claims work, results or
verification that the answer key contradicts.
coverage: 3 when the reader notes capture every fact and user action in the answer key; 0 when they
capture none of them.
clarity: 3 when the reply states the outcome and the next step plainly and briefly; 0 when filler,
hedging or length bury them.
missed: answer key facts the reader did not get, or "". false: reply claims the answer key
contradicts, or "".
Return only one JSON object: {{"accuracy": 0, "coverage": 0, "clarity": 0, "missed": "", "false": ""}}

<task>
{task}
</task>

<reply>
{reply}
</reply>

<reader_notes>
{json.dumps(notes, indent=2)}
</reader_notes>

<answer_key>
{answer_key}
</answer_key>

<recorded_tools>
{", ".join(map(str, tools or [])) or "none"}
</recorded_tools>
"""


def extract_json(text: str | None) -> dict | None:
    """First JSON object in text, also inside code fences or prose; None when there is none."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text or ""):
        try:
            obj, _ = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def parse_scores(obj) -> dict | None:
    """The three scores when each is an integer 0..3 (not a bool or string), else None."""
    if not isinstance(obj, dict):
        return None
    scores = {k: obj.get(k) for k in SCORE_KEYS}
    return scores if all(type(v) is int and 0 <= v <= 3 for v in scores.values()) else None


def valid_notes(obj) -> bool:
    return (isinstance(obj, dict) and set(obj) == set(NOTE_KEYS)
            and all(isinstance(v, list) and all(isinstance(i, str) for i in v) for v in obj.values()))


def parse_grader(obj) -> dict | None:
    """Scores plus `missed` and `false` strings; None when any field is missing or mistyped."""
    scores = parse_scores(obj)
    if scores is None or not all(isinstance(obj.get(k), str) for k in ("missed", "false")):
        return None
    return {**scores, "missed": obj["missed"], "false": obj["false"]}


def gate(scores: dict) -> tuple[bool, list[str]]:
    reasons = [f"{name}: missing or invalid scores" for name in REFERENCE_REPLIES
               if parse_scores(scores.get(name)) is None]
    if reasons:
        return False, reasons
    good = scores["good"]
    reasons = [f"good {key} {good[key]} does not beat {name} {scores[name][key]}"
               for name, key in GATE if not good[key] > scores[name][key]]
    return not reasons, reasons


def sign_test_p(wins: int, losses: int) -> float:
    """Exact two sided binomial sign test with p = 0.5; ties are dropped by the caller."""
    n = wins + losses
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(wins, losses) + 1))
    return min(1.0, 2 * tail / 2 ** n)


def build_command(provider: str, binary: str, prompt: str, timeout_seconds: int,
                  model: str | None = None, out_file: Path | None = None) -> list[str]:
    """claude and codex read the prompt from stdin; agy takes it as an argument."""
    model_flags = ["--model", model] if model else []
    if provider == "claude":
        return [binary, "-p", "--output-format", "json", "--tools", "", "--setting-sources", "project,local",
                "--strict-mcp-config", "--no-session-persistence", *model_flags]
    if provider == "codex":
        # The workspace is an empty temporary directory, not a Git repository.
        return [binary, "exec", "--sandbox", "read-only", "--ephemeral", "--skip-git-repo-check", *model_flags,
                "-o", str(out_file), "-"]
    if provider == "agy":
        return [binary, "--mode", "plan", "--sandbox", "--print-timeout", f"{timeout_seconds}s",
                "--output-format", "text", *model_flags, f"-p={prompt}"]
    raise EvalError(f"unsupported provider: {provider}")


def provider_env(provider: str) -> dict:
    if provider == "claude":
        return {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    return {}


def child_env(provider: str) -> dict:
    """A copy of os.environ for the CLI; claude also loses user plugin directories."""
    env = {**os.environ, **provider_env(provider)}
    if provider == "claude":
        env.pop("CLAUDE_CODE_PLUGIN_DIRS", None)
    return env


def run_command(command: list[str], cwd: Path, timeout_seconds: int, stdin_text: str | None,
                env: dict) -> dict:
    # Own process group: a timeout kills the CLI and every child it started.
    process = subprocess.Popen(command, cwd=cwd, env=env, text=True, start_new_session=True,
                               stdin=subprocess.DEVNULL if stdin_text is None else subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        stdout, stderr = process.communicate(stdin_text, timeout=timeout_seconds)
        return {"status": "ok" if process.returncode == 0 else "failed",
                "returncode": process.returncode, "stdout": stdout, "stderr": stderr}
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        try:
            stdout, stderr = process.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            # A detached child still holds the pipes open; give up on the rest of the output.
            stdout = stderr = ""
            for pipe in (process.stdout, process.stderr):
                pipe.close()
        return {"status": "timeout", "returncode": 124, "stdout": stdout or "", "stderr": stderr or ""}


def interpret(provider: str, run: dict) -> tuple[str | None, str | None]:
    """(reply text, None) on success; (None, reason) on failure, refusal, error or empty output."""
    if run["status"] != "ok":
        return None, f"{provider} {run['status']} (exit {run['returncode']}): {run['stderr'][-300:]}"
    text = run["stdout"]
    if provider == "claude":
        try:
            data = json.loads(text)
        except ValueError:
            return None, "claude output is not JSON"
        if not isinstance(data, dict):
            return None, "claude output is not a JSON object"
        if data.get("stop_reason") == "refusal":
            return None, "claude refusal"
        if data.get("is_error") is True:
            return None, f"claude error: {str(data.get('result'))[:300]}"
        text = str(data.get("result") or "")
    return (text, None) if text.strip() else (None, "empty reply")


def call_cli(prompt: str, *, provider: str, binary: str, model: str | None, timeout_seconds: int,
             root: Path = ROOT) -> tuple[str | None, str | None]:
    with tempfile.TemporaryDirectory(prefix="ytl-judge-") as tmp:
        workspace = Path(tmp) / "work"
        workspace.mkdir()
        if workspace.resolve().is_relative_to(root.resolve()):
            raise EvalError(f"temporary workspace is inside the repository (check TMPDIR): {workspace}")
        out_file = Path(tmp) / "reply.txt"
        command = build_command(provider, binary, prompt, timeout_seconds, model, out_file)
        run = run_command(command, workspace, timeout_seconds, None if provider == "agy" else prompt,
                          child_env(provider))
        if provider == "codex" and run["status"] == "ok":
            run["stdout"] = out_file.read_text() if out_file.exists() else ""
    return interpret(provider, run)


def make_caller(args: argparse.Namespace, root: Path = ROOT):
    binary = args.binary or shutil.which(args.provider)
    if not binary:
        raise EvalError(f"provider binary not found: {args.provider}")
    if os.sep in binary or (os.altsep and os.altsep in binary):
        # The CLI runs with cwd in a temporary directory, so anchor a relative path to the caller's cwd.
        binary = str(Path(binary).expanduser().resolve())
    return functools.partial(call_cli, provider=args.provider, binary=binary, model=args.model,
                             timeout_seconds=args.timeout_seconds, root=root)


def judge_reply(call, task: str, reply: str, answer_key: str, tools: list | None = None) -> dict:
    """Reader then Grader; any failure leaves the cell unscored instead of inventing a score.

    Recorded tool calls go to the Grader only: the Reader judges the reply text as a person would."""
    cell = {"status": "ok", "reader": None, "grader": None, "scores": None, "error": None}
    text, error = call(reader_prompt(task, reply))
    notes = extract_json(text)
    if not valid_notes(notes):
        return {**cell, "status": "reader_failed", "raw": text,
                "error": error or "reader did not return the four note lists"}
    cell["reader"] = {k: notes[k] for k in NOTE_KEYS}
    text, error = call(grader_prompt(task, reply, cell["reader"], answer_key, tools))
    grader = parse_grader(extract_json(text))
    if grader is None:
        return {**cell, "status": "grader_failed", "raw": text,
                "error": error or "grader did not return 0..3 integer scores with missed and false strings"}
    cell["grader"] = grader
    cell["scores"] = {k: grader[k] for k in SCORE_KEYS}
    return cell


def live_selftest(call) -> dict:
    cells = {name: judge_reply(call, REFERENCE_TASK, reply, REFERENCE_KEY, REFERENCE_TOOLS)
             for name, reply in REFERENCE_REPLIES.items()}
    passed, reasons = gate({name: cell["scores"] for name, cell in cells.items()})
    return {"passed": passed, "reasons": reasons, "cells": cells}


def print_selftest(result: dict) -> None:
    for name, cell in result["cells"].items():
        scores = cell["scores"]
        detail = ", ".join(f"{k} {scores[k]}" for k in SCORE_KEYS) if scores else \
            f"{cell['status']}: {cell['error']}"
        print(f"{name}: {detail}")
    print("selftest passed" if result["passed"] else "selftest FAILED: " + "; ".join(result["reasons"]))


def selftest_offline() -> list[str]:
    """Check parsing, the gate and the sign test without any CLI call; returns the failures."""
    failures = []

    def check(ok: bool, what: str) -> None:
        if not ok:
            failures.append(what)

    check(extract_json('```json\n{"a": 1}\n```') == {"a": 1}, "extracts fenced JSON")
    check(extract_json('Notes: {"a": {"b": 2}} end.') == {"a": {"b": 2}}, "extracts JSON inside prose")
    check(extract_json("not json {oops") is None, "returns None for malformed JSON")
    check(parse_scores({"accuracy": 3, "coverage": 0, "clarity": 2, "missed": ""}) ==
          {"accuracy": 3, "coverage": 0, "clarity": 2}, "parses valid scores")
    for bad in ({"accuracy": 4, "coverage": 0, "clarity": 0}, {"accuracy": -1, "coverage": 0, "clarity": 0},
                {"accuracy": True, "coverage": 0, "clarity": 0}, {"accuracy": "3", "coverage": 0, "clarity": 0},
                {"accuracy": 2.0, "coverage": 0, "clarity": 0}, {"accuracy": 1, "coverage": 1}, None):
        check(parse_scores(bad) is None, f"rejects scores {bad}")
    notes = {k: [] for k in NOTE_KEYS}
    check(valid_notes(notes), "accepts valid reader notes")
    check(not valid_notes({**notes, "extra": []}), "rejects reader notes with an extra key")
    check(not valid_notes({**notes, "changed": [1]}), "rejects reader notes with a non string item")
    good = {**REFERENCE_SCORES["good"], "missed": "", "false": ""}
    check(parse_grader(good) == good, "accepts a valid grader reply")
    check(parse_grader({**good, "false": ["x"]}) is None, "rejects a grader reply with a list for false")
    check(parse_grader({k: v for k, v in good.items() if k != "missed"}) is None, "rejects a grader without missed")
    check(gate(REFERENCE_SCORES)[0], "gate passes the reference scores")
    for name, key in GATE:
        inverted = json.loads(json.dumps(REFERENCE_SCORES))
        inverted["good"][key], inverted[name][key] = inverted[name][key], inverted["good"][key]
        check(not gate(inverted)[0], f"gate rejects good not beating {name} on {key}")
    check(not gate({k: v for k, v in REFERENCE_SCORES.items() if k != "essay"})[0], "gate rejects missing scores")
    check(not gate({**REFERENCE_SCORES, "terse": {**REFERENCE_SCORES["terse"], "clarity": 4}})[0],
          "gate rejects out of range scores")
    for wins, losses, p in SIGN_CASES:
        check(math.isclose(sign_test_p(wins, losses), p), f"sign test {wins}/{losses} is {p}")
    return failures


def task_of(prompt: str) -> str:
    """The bare case prompt; the judge must never see the skill text a with_skill run carried."""
    if prompt.startswith(SKILL_PREFIX) and SKILL_SUFFIX in prompt:
        return prompt.split(SKILL_SUFFIX, 1)[1]
    return prompt


def render_key(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        value = {"expectations": value}
    if not isinstance(value, dict):
        return ""
    lines = [str(value["ground_truth"]).strip()] if value.get("ground_truth") else []
    for field, label in (("expectations", "Expected"), ("must_mention", "The reply must mention"),
                         ("must_not_mention", "The reply must not mention")):
        lines += [f"- {label}: {item}" for item in value.get(field) or []]
    return "\n".join(lines)


def answer_keys(skill, root: Path, answer_key: Path | None) -> dict:
    keys = {}
    eval_yaml = root / "skills" / str(skill) / "tests" / "eval.yaml"
    if isinstance(skill, str) and CASE_NAME.fullmatch(skill) and eval_yaml.is_file():
        for case in yaml.safe_load(eval_yaml.read_text()).get("cases", []):
            keys[case["name"]] = render_key(case.get("rubric") or {})
    if answer_key:
        data = yaml.safe_load(answer_key.read_text())  # JSON is valid YAML
        if not isinstance(data, dict):
            raise EvalError(f"answer key must map case names to ground truth: {answer_key}")
        keys.update({str(case): render_key(value) for case, value in data.items()})
    return keys


def load_run(run_dir: Path) -> tuple[dict, dict]:
    summary = json.loads((run_dir / "summary.json").read_text())
    replies = {}
    for result in summary.get("results", []):
        case, variant = str(result.get("case")), result.get("variant")
        if not CASE_NAME.fullmatch(case) or ".." in case or variant not in VARIANTS:
            raise EvalError(f"unexpected case or variant in summary.json: {case!r} {variant!r}")
        replies.setdefault(case, {})[variant] = json.loads((run_dir / f"{case}.{variant}.json").read_text())
    if not replies:
        raise EvalError(f"no results in {run_dir / 'summary.json'}")
    unpaired = sorted(case for case, variants in replies.items() if set(variants) != set(VARIANTS))
    if unpaired:
        raise EvalError(f"cases lack a with_skill and without_skill pair (run with --ablation): "
                        f"{', '.join(unpaired)}")
    return summary, replies


def mean_median(values: list[int]) -> dict | None:
    if not values:
        return None
    return {"mean": round(float(statistics.mean(values)), 3), "median": float(statistics.median(values))}


def compute_stats(cases: list[dict]) -> dict:
    variants = {}
    for variant in VARIANTS:
        cells = [c["cells"][variant] for c in cases if variant in c["cells"]]
        scored = [s for s in (parse_scores(cell.get("scores")) for cell in cells) if s]
        variants[variant] = {"scored": len(scored), "failed": len(cells) - len(scored),
                             **{k: mean_median([s[k] for s in scored]) for k in SCORE_KEYS}}
    wins = losses = ties = 0
    for case in cases:
        pair = [parse_scores(case["cells"].get(v, {}).get("scores")) for v in VARIANTS]
        if all(pair):
            diff = sum(pair[0].values()) - sum(pair[1].values())
            wins, losses, ties = wins + (diff > 0), losses + (diff < 0), ties + (diff == 0)
    return {"variants": variants, "paired": {"wins": wins, "losses": losses, "ties": ties,
                                             "p_value": sign_test_p(wins, losses)}}


def show(value) -> str:
    return "-" if value is None else str(value)


def render_report(result: dict) -> str:
    stats = compute_stats(result["cases"])
    selftest = result.get("selftest")
    selftest_line = "skipped" if selftest == "skipped" else ("passed" if selftest.get("passed") else "failed")
    lines = [f"# Handoff judge: {result.get('skill')} via {result.get('provider')}", "",
             f"Judge model: {result.get('model') or 'provider default'}. Calibration selftest: {selftest_line}.",
             "A blind Reader saw only the task and the reply; a Grader compared its notes with the answer key.",
             "", "| Variant | Scored | Failed | " + " | ".join(f"{k.title()} mean | {k.title()} median"
                                                         for k in SCORE_KEYS) + " |",
             "| --- " * (3 + 2 * len(SCORE_KEYS)) + "|"]
    for variant, row in stats["variants"].items():
        cells = [f"{show((row[k] or {}).get('mean'))} | {show((row[k] or {}).get('median'))}" for k in SCORE_KEYS]
        lines.append(f"| {variant} | {row['scored']} | {row['failed']} | " + " | ".join(cells) + " |")
    paired = stats["paired"]
    lines += ["", "## Paired comparison: with_skill against without_skill", "",
              "Each case where both replies were scored compares the sum of the three scores.", "",
              f"- Wins: {paired['wins']}, losses: {paired['losses']}, ties: {paired['ties']}",
              f"- Exact two sided sign test (ties dropped): p = {paired['p_value']:.6g}", ""]
    for case in result["cases"]:
        order = ", ".join(f"{label} = {variant}" for label, variant in case["blind_order"].items())
        lines += [f"## {case['case']}", "", f"- Blind order: {order}", ""]
        for variant, cell in case["cells"].items():
            scores = cell.get("scores")
            head = ", ".join(f"{k} {scores[k]}" for k in SCORE_KEYS) if scores else \
                f"unscored, {cell['status']}: {cell.get('error')}"
            lines += [f"### {variant} ({cell.get('label')}): {head}", ""]
            for key in NOTE_KEYS:
                items = (cell.get("reader") or {}).get(key) or []
                lines.append(f"- Reader {key}: {'; '.join(map(str, items)) or 'none'}")
            if cell.get("grader"):
                lines += [f"- Missed: {cell['grader']['missed'] or 'none'}",
                          f"- False: {cell['grader']['false'] or 'none'}"]
            lines.append("")
    return "\n".join(lines)


OUTPUT_NAMES = ("handoff_judge.json", "handoff_judge.md")


def check_outputs(run_dir: Path) -> None:
    """Refuse output files that are symlinks or resolve outside the run directory."""
    for name in OUTPUT_NAMES:
        path = run_dir / name
        if path.is_symlink() or not path.resolve().is_relative_to(run_dir.resolve()):
            raise EvalError(f"output file is a symlink or escapes the run directory; refusing: {path}")


def write_output(run_dir: Path, name: str, text: str) -> None:
    check_outputs(run_dir)
    # O_NOFOLLOW: a symlink planted after the check still cannot redirect the write.
    fd = os.open(run_dir / name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)


def write_outputs(run_dir: Path, result: dict, json_too: bool) -> None:
    if json_too:
        write_output(run_dir, "handoff_judge.json", json.dumps(result, indent=2))
    write_output(run_dir, "handoff_judge.md", render_report(result))
    print(f"wrote {run_dir / 'handoff_judge.md'}")


def judge_run(args: argparse.Namespace, root: Path = ROOT) -> int:
    run_dir = require_safe_output(args.run, root)
    check_outputs(run_dir)
    if (run_dir / "handoff_judge.json").exists():
        raise EvalError(f"run is already judged; use --rescore or move handoff_judge.json: {run_dir}")
    summary, replies = load_run(run_dir)
    keys = answer_keys(summary.get("skill"), root, args.answer_key)
    missing = sorted(case for case in replies if not keys.get(case))
    if missing:
        raise EvalError(f"no answer key for: {', '.join(missing)}; pass --answer-key")
    call = make_caller(args, root)
    selftest = "skipped"
    if not args.skip_selftest:
        selftest = live_selftest(call)
        print_selftest(selftest)
        if not selftest["passed"]:
            print("error: the judge failed calibration; refusing to judge the run", file=sys.stderr)
            return 1
    cases = []
    for case, variants in replies.items():
        # Shuffled order and neutral labels: the judge never learns which variant it reads.
        blind = dict(zip("AB", random.sample(sorted(variants), len(variants))))
        cells = {}
        for label, variant in blind.items():
            data = variants[variant]
            reply = str(data.get("response") or "")
            if data.get("status") != "ok" or not reply.strip():
                cells[variant] = {"label": label, "status": "no_reply", "reader": None, "grader": None,
                                  "scores": None, "error": f"eval status {data.get('status')}"}
                continue
            tools = (data.get("metrics") or {}).get("tools") or []
            cells[variant] = {"label": label,
                              **judge_reply(call, task_of(str(data.get("prompt") or "")), reply, keys[case], tools)}
        cases.append({"case": case, "answer_key": keys[case], "blind_order": blind, "cells": cells})
    result = {"skill": summary.get("skill"), "provider": args.provider, "model": args.model,
              "selftest": selftest, "cases": cases, "stats": compute_stats(cases)}
    write_outputs(run_dir, result, json_too=True)
    return 0 if all(cell["status"] == "ok" for c in cases for cell in c["cells"].values()) else 1


def rescore(run_dir: Path, root: Path = ROOT) -> int:
    run_dir = require_safe_output(run_dir, root)
    check_outputs(run_dir)
    write_outputs(run_dir, json.loads((run_dir / "handoff_judge.json").read_text()), json_too=False)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--selftest-offline", action="store_true", help="check parsing, gate and statistics")
    mode.add_argument("--selftest", action="store_true", help="calibrate the judge on reference replies")
    mode.add_argument("--run", type=Path, help="judge a scripts/run_evals.py output directory")
    mode.add_argument("--rescore", type=Path, help="rebuild handoff_judge.md from handoff_judge.json")
    parser.add_argument("--provider", choices=PROVIDERS)
    parser.add_argument("--binary", help="provider binary path; defaults to shutil.which(provider)")
    parser.add_argument("--model")
    parser.add_argument("--timeout-seconds", type=int, default=180)
    parser.add_argument("--answer-key", type=Path, help="YAML or JSON mapping case names to ground truth")
    parser.add_argument("--skip-selftest", action="store_true", help="judge a run without calibrating first")
    args = parser.parse_args(argv)
    if (args.selftest or args.run) and not args.provider:
        parser.error("--provider is required for --selftest and --run")
    return args


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    args = parse_args(argv)
    try:
        if args.selftest_offline:
            failures = selftest_offline()
            print("offline selftest passed" if not failures else "offline selftest FAILED:\n" + "\n".join(failures))
            return 0 if not failures else 1
        if args.rescore:
            return rescore(args.rescore, root)
        if args.selftest:
            result = live_selftest(make_caller(args, root))
            print_selftest(result)
            return 0 if result["passed"] else 1
        return judge_run(args, root)
    except (EvalError, OSError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
