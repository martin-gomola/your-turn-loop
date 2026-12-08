import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import os
import shutil
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("judge_handoff", ROOT / "scripts/judge_handoff.py")
judge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(judge)

# A fake provider CLI: logs every call, answers the Reader with notes and the Grader with scores
# chosen by which reply text appears in the prompt. config.json picks the failure mode.
FAKE = r'''
import json, os, sys
here = os.path.dirname(os.path.abspath(sys.argv[0]))
cfg = json.load(open(os.path.join(here, "config.json")))
args = sys.argv[1:]
prompt = next((a[3:] for a in args if a.startswith("-p=")), None)
if prompt is None:
    prompt = sys.stdin.read()
with open(os.path.join(here, "calls.jsonl"), "a") as log:
    log.write(json.dumps({"argv": args, "prompt": prompt, "cwd": os.getcwd(), "entries": os.listdir("."),
                          "mds": os.environ.get("CLAUDE_CODE_DISABLE_CLAUDE_MDS"),
                          "memory": os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY"),
                          "plugins": os.environ.get("CLAUDE_CODE_PLUGIN_DIRS")}) + "\n")
if prompt.startswith("ROLE: Reader"):
    answer = json.dumps({"changed": ["fixed the parser"], "left_out": ["full suite"],
                         "you_must_do": ["push the branch"], "watch_out": []})
else:
    scores = cfg["default"]
    for text, s in cfg["by_reply"]:
        if text in prompt:
            scores = s
            break
    answer = "```json\n" + json.dumps({**scores, "missed": "nothing", "false": ""}) + "\n```"
mode = cfg.get("mode")
if mode == "malformed":
    answer = "not json {"
if "exec" in args:
    open(args[args.index("-o") + 1], "w").write(answer)
elif "json" in args:
    print(json.dumps({"type": "result", "result": answer, "is_error": mode == "is_error",
                      "stop_reason": "refusal" if mode == "refusal" else "end_turn"}))
else:
    print(answer)
'''

CALIBRATED = [[reply, judge.REFERENCE_SCORES[name]] for name, reply in judge.REFERENCE_REPLIES.items()]
SKILL_BODY = "SECRET SKILL BODY"


def run_main(argv, root=ROOT):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = judge.main(argv, root)
    return code, out.getvalue(), err.getvalue()


class JudgeHandoffTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.tmp = Path(workspace.name)

    def fake_cli(self, by_reply=(), default=None, mode=None):
        fake_dir = self.tmp / "fake"
        fake_dir.mkdir(exist_ok=True)
        (fake_dir / "fake.py").write_text(FAKE)
        (fake_dir / "config.json").write_text(json.dumps({
            "by_reply": list(by_reply), "mode": mode,
            "default": default or {"accuracy": 1, "coverage": 1, "clarity": 1}}))
        path = fake_dir / "fake-cli"
        path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_dir / "fake.py"}" "$@"\n')
        path.chmod(0o755)
        return str(path)

    def calls(self):
        log = self.tmp / "fake" / "calls.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def make_run(self):
        run = self.tmp / "run"
        run.mkdir()
        cases = {"finished-advice": "I asked only for advice. Finish your answer.",
                 "custom-case": "Rename the config flag and hand off."}
        results = []
        for case, task in cases.items():
            for variant in judge.VARIANTS:
                prompt = (f"{judge.SKILL_PREFIX}{SKILL_BODY}{judge.SKILL_SUFFIX}{task}"
                          if variant == "with_skill" else task)
                response = "**Outcome:** done.\n\n**Next step:** none\n\nWINNING REPLY" \
                    if variant == "with_skill" else "ok, did some things"
                data = {"case": case, "variant": variant, "status": "ok", "prompt": prompt, "response": response}
                if variant == "with_skill":
                    data["metrics"] = {"tools": ["Bash:git"]}
                (run / f"{case}.{variant}.json").write_text(json.dumps(data))
                results.append({"case": case, "variant": variant, "status": "ok"})
        (run / "summary.json").write_text(json.dumps(
            {"skill": "your-turn-handoff", "provider": "claude", "ablation": True, "results": results}))
        key = self.tmp / "key.yaml"
        key.write_text("custom-case:\n  ground_truth: The flag is renamed to --fast.\n"
                       "  must_mention: ['--fast']\n")
        return run, key

    def test_selftest_offline_passes_and_gate_rejects_bad_scores(self):
        code, out, _ = run_main(["--selftest-offline"])
        self.assertEqual(code, 0, out)
        self.assertEqual(judge.selftest_offline(), [])
        self.assertTrue(judge.gate(judge.REFERENCE_SCORES)[0])
        ref = judge.REFERENCE_SCORES
        for name, key in judge.GATE:
            with self.subTest(name=name):
                tied = {**ref, name: {**ref[name], key: ref["good"][key]}}
                self.assertFalse(judge.gate(tied)[0])
        self.assertFalse(judge.gate({**ref, "essay": {**ref["essay"], "clarity": 4}})[0])
        self.assertFalse(judge.gate({**ref, "terse": {"accuracy": 1, "coverage": 0}})[0])
        self.assertFalse(judge.gate({**ref, "good": None})[0])
        self.assertIsNone(judge.parse_scores({"accuracy": True, "coverage": 1, "clarity": 1}))
        self.assertEqual(self.calls(), [])

    def test_sign_test_exact_values(self):
        for wins, losses, p in ((0, 0, 1.0), (5, 0, 0.0625), (6, 0, 0.03125), (3, 3, 1.0), (0, 5, 0.0625),
                                (2, 0, 0.5)):
            with self.subTest(wins=wins, losses=losses):
                self.assertAlmostEqual(judge.sign_test_p(wins, losses), p)

    def test_provider_commands_and_claude_isolation(self):
        claude = judge.build_command("claude", "claude", "hi", 5)
        self.assertEqual(claude[:3], ["claude", "-p", "--output-format"])
        self.assertEqual(claude[claude.index("--output-format") + 1], "json")
        self.assertEqual(claude[claude.index("--tools") + 1], "")
        self.assertEqual(claude[claude.index("--setting-sources") + 1], "project,local")
        self.assertIn("--strict-mcp-config", claude)
        self.assertIn("--no-session-persistence", claude)
        self.assertNotIn("hi", claude)
        self.assertEqual(judge.provider_env("claude"), {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
                                                        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"})
        self.assertEqual(judge.provider_env("codex"), {})
        out = Path("/tmp/out.txt")
        self.assertEqual(judge.build_command("codex", "codex", "hi", 5, None, out),
                         ["codex", "exec", "--sandbox", "read-only", "--ephemeral", "--skip-git-repo-check",
                          "-o", str(out), "-"])
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_PLUGIN_DIRS": "plugins"}):
            claude_env = judge.child_env("claude")
            self.assertNotIn("CLAUDE_CODE_PLUGIN_DIRS", claude_env)
            self.assertEqual(claude_env["CLAUDE_CODE_DISABLE_CLAUDE_MDS"], "1")
            self.assertEqual(judge.child_env("codex")["CLAUDE_CODE_PLUGIN_DIRS"], "plugins")
            self.assertEqual(judge.child_env("agy")["CLAUDE_CODE_PLUGIN_DIRS"], "plugins")
            self.assertEqual(os.environ["CLAUDE_CODE_PLUGIN_DIRS"], "plugins")
        self.assertEqual(judge.build_command("agy", "agy", "hi", 7),
                         ["agy", "--mode", "plan", "--sandbox", "--print-timeout", "7s", "--output-format",
                          "text", "-p=hi"])
        for provider in judge.PROVIDERS:
            command = judge.build_command(provider, provider, "hi", 5, "m1", out)
            self.assertEqual(command[command.index("--model") + 1], "m1")

    def test_live_selftest_pass_and_fail(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_PLUGIN_DIRS": "plugins"}):
            code, out, err = run_main(["--selftest", "--provider", "claude", "--binary",
                                       self.fake_cli(CALIBRATED)])
        self.assertEqual(code, 0, out + err)
        self.assertIn("selftest passed", out)
        calls = self.calls()
        self.assertEqual(len(calls), 8)
        for call in calls:
            self.assertEqual((call["mds"], call["memory"], call["plugins"]), ("1", "1", None))
            self.assertEqual(call["entries"], [])
            self.assertFalse(Path(call["cwd"]).resolve().is_relative_to(ROOT.resolve()))
            self.assertIn("--strict-mcp-config", call["argv"])
        readers = [c for c in calls if c["prompt"].startswith("ROLE: Reader")]
        self.assertEqual(len(readers), 4)
        self.assertTrue(all(judge.REFERENCE_KEY not in c["prompt"] for c in readers))
        code, out, _ = run_main(["--selftest", "--provider", "codex", "--binary", self.fake_cli()])
        self.assertEqual(code, 1)
        self.assertIn("selftest FAILED", out)

    def test_run_end_to_end_blind_with_totals_and_sign_test(self):
        run, key = self.make_run()
        by_reply = CALIBRATED + [["WINNING REPLY", {"accuracy": 3, "coverage": 3, "clarity": 2}]]
        code, out, err = run_main(["--run", str(run), "--provider", "claude", "--binary", self.fake_cli(by_reply),
                                   "--answer-key", str(key)])
        self.assertEqual(code, 0, out + err)
        calls = self.calls()
        self.assertEqual(len(calls), 8 + 8)
        for call in calls:
            for leak in ("with_skill", "without_skill", "<skill>", SKILL_BODY):
                self.assertNotIn(leak, call["prompt"])
        graders = [c["prompt"] for c in calls if c["prompt"].startswith("ROLE: Grader")]
        self.assertTrue(any("The flag is renamed to --fast." in p for p in graders))
        run_graders = graders[4:]
        self.assertEqual(sum("<recorded_tools>\nBash:git\n" in p for p in run_graders), 2)
        self.assertEqual(sum("<recorded_tools>\nnone\n" in p for p in run_graders), 2)
        readers = [c["prompt"] for c in calls if c["prompt"].startswith("ROLE: Reader")]
        self.assertFalse(any("recorded_tools" in p or "Bash:git" in p for p in readers))
        self.assertTrue(any("**Outcome:**" in p and "**Next step:** none" in p for p in graders))
        data = json.loads((run / "handoff_judge.json").read_text())
        self.assertTrue(data["selftest"]["passed"])
        self.assertEqual([c["case"] for c in data["cases"]], ["finished-advice", "custom-case"])
        for case in data["cases"]:
            self.assertEqual(sorted(case["blind_order"]), ["A", "B"])
            self.assertEqual(sorted(case["blind_order"].values()), sorted(judge.VARIANTS))
            with_skill = case["cells"]["with_skill"]
            self.assertEqual(with_skill["reader"]["you_must_do"], ["push the branch"])
            self.assertEqual(with_skill["scores"], {"accuracy": 3, "coverage": 3, "clarity": 2})
            self.assertEqual(with_skill["grader"]["missed"], "nothing")
            self.assertEqual(case["cells"]["without_skill"]["scores"], {"accuracy": 1, "coverage": 1, "clarity": 1})
        stats = data["stats"]
        self.assertEqual(stats["variants"]["with_skill"]["scored"], 2)
        self.assertEqual(stats["variants"]["with_skill"]["clarity"], {"mean": 2, "median": 2})
        self.assertEqual(stats["paired"], {"wins": 2, "losses": 0, "ties": 0, "p_value": 0.5})
        report = (run / "handoff_judge.md").read_text()
        self.assertIn("| with_skill | 2 | 0 | 3.0 | 3.0 | 3.0 | 3.0 | 2.0 | 2.0 |", report)
        self.assertIn("Wins: 2, losses: 0, ties: 0", report)
        self.assertIn("p = 0.5", report)
        self.assertIn("Reader you_must_do: push the branch", report)
        self.assertIn("Blind order: A = ", report)
        # A second --run never overwrites the judged result.
        code, _, err = run_main(["--run", str(run), "--provider", "claude", "--binary", self.fake_cli(by_reply),
                                 "--answer-key", str(key)])
        self.assertEqual(code, 2)
        self.assertIn("already judged", err)

    def test_run_refuses_when_calibration_fails(self):
        run, key = self.make_run()
        code, _, err = run_main(["--run", str(run), "--provider", "claude", "--binary", self.fake_cli(),
                                 "--answer-key", str(key)])
        self.assertEqual(code, 1)
        self.assertIn("failed calibration", err)
        self.assertEqual(len(self.calls()), 8)
        self.assertFalse((run / "handoff_judge.json").exists())

    def test_rescore_recomputes_report_without_cli_calls(self):
        run, key = self.make_run()
        code, _, err = run_main(["--run", str(run), "--provider", "claude", "--skip-selftest",
                                 "--binary", self.fake_cli([["WINNING REPLY", {"accuracy": 3, "coverage": 3,
                                                                               "clarity": 3}]]),
                                 "--answer-key", str(key)])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.calls()), 8)
        data = json.loads((run / "handoff_judge.json").read_text())
        self.assertEqual(data["selftest"], "skipped")
        for case in data["cases"]:
            case["cells"]["with_skill"]["scores"] = {"accuracy": 0, "coverage": 0, "clarity": 0}
        (run / "handoff_judge.json").write_text(json.dumps(data))
        (run / "handoff_judge.md").unlink()
        code, _, err = run_main(["--rescore", str(run)])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.calls()), 8)
        report = (run / "handoff_judge.md").read_text()
        self.assertIn("Wins: 0, losses: 2, ties: 0", report)
        self.assertIn("| with_skill | 2 | 0 | 0.0 | 0.0 |", report)
        self.assertIn("Calibration selftest: skipped", report)

    def test_refuses_non_ignored_output_inside_repo(self):
        binary = self.fake_cli(CALIBRATED)
        for argv in (["--run", str(ROOT / "docs" / "judge-run"), "--provider", "claude", "--binary", binary],
                     ["--rescore", str(ROOT / "docs" / "judge-run")]):
            with self.subTest(argv=argv[0]):
                code, _, err = run_main(argv)
                self.assertEqual(code, 2)
                self.assertIn("not ignored", err)
        self.assertEqual(self.calls(), [])
        self.assertFalse((ROOT / "docs" / "judge-run").exists())

    def test_symlinked_outputs_are_refused(self):
        binary = self.fake_cli(CALIBRATED)
        for name in judge.OUTPUT_NAMES:
            for mode in ("--run", "--rescore"):
                with self.subTest(name=name, mode=mode):
                    run, key = self.make_run()
                    target = self.tmp / "outside.txt"
                    target.write_text("keep me")
                    (run / name).symlink_to(target)
                    argv = ["--run", str(run), "--provider", "claude", "--binary", binary,
                            "--answer-key", str(key)] if mode == "--run" else ["--rescore", str(run)]
                    code, _, err = run_main(argv)
                    self.assertEqual(code, 2)
                    self.assertIn("symlink", err)
                    self.assertEqual(target.read_text(), "keep me")
                    self.assertEqual(self.calls(), [])
                    shutil.rmtree(run)
                    key.unlink()
                    target.unlink()

    def test_unpaired_run_is_refused_before_any_call(self):
        run, key = self.make_run()
        summary = json.loads((run / "summary.json").read_text())
        summary["results"] = [r for r in summary["results"] if r["variant"] == "with_skill"]
        (run / "summary.json").write_text(json.dumps(summary))
        code, _, err = run_main(["--run", str(run), "--provider", "claude", "--binary", self.fake_cli(CALIBRATED),
                                 "--answer-key", str(key)])
        self.assertEqual(code, 2)
        self.assertIn("pair", err)
        self.assertEqual(self.calls(), [])
        self.assertFalse((run / "handoff_judge.json").exists())

    def test_malformed_reader_and_grader_schemas_stay_unscored(self):
        notes = {"changed": [], "left_out": [], "you_must_do": [], "watch_out": []}
        scores = {"accuracy": 3, "coverage": 3, "clarity": 3}
        for bad_notes in ({**notes, "extra": []}, {**notes, "changed": [1]}, {**notes, "changed": "x"},
                          {k: v for k, v in notes.items() if k != "watch_out"}):
            with self.subTest(notes=bad_notes):
                cell = judge.judge_reply(lambda prompt: (json.dumps(bad_notes), None), "t", "r", "k")
                self.assertEqual((cell["status"], cell["scores"]), ("reader_failed", None))
        for bad_grader in ({**scores, "false": ""}, {**scores, "missed": "", "false": ["x"]},
                           {**scores, "missed": None, "false": ""}):
            with self.subTest(grader=bad_grader):
                replies = iter([json.dumps(notes), json.dumps(bad_grader)])
                cell = judge.judge_reply(lambda prompt: (next(replies), None), "t", "r", "k")
                self.assertEqual((cell["status"], cell["scores"], cell["grader"]), ("grader_failed", None, None))
        replies = iter([json.dumps(notes), json.dumps({**scores, "missed": "", "false": ""})])
        self.assertEqual(judge.judge_reply(lambda prompt: (next(replies), None), "t", "r", "k")["scores"], scores)

    def test_malformed_error_and_refusal_leave_cells_unscored(self):
        for mode in ("malformed", "is_error", "refusal"):
            with self.subTest(mode=mode):
                args = judge.parse_args(["--selftest", "--provider", "claude", "--binary",
                                         self.fake_cli(CALIBRATED, mode=mode)])
                cell = judge.judge_reply(judge.make_caller(args), "task", "reply", "key")
                self.assertEqual(cell["status"], "reader_failed")
                self.assertIsNone(cell["scores"])
                self.assertTrue(cell["error"])
        args = judge.parse_args(["--selftest", "--provider", "codex", "--binary", self.fake_cli(mode="malformed")])
        self.assertIsNone(judge.judge_reply(judge.make_caller(args), "t", "r", "k")["scores"])
        replies = iter(['{"changed": [], "left_out": [], "you_must_do": [], "watch_out": []}',
                        '{"accuracy": 5, "coverage": 1, "clarity": 1}'])
        cell = judge.judge_reply(lambda prompt: (next(replies), None), "t", "r", "k")
        self.assertEqual((cell["status"], cell["scores"]), ("grader_failed", None))
        run, key = self.make_run()
        code, _, err = run_main(["--run", str(run), "--provider", "claude", "--skip-selftest",
                                 "--binary", self.fake_cli(mode="malformed"), "--answer-key", str(key)])
        self.assertEqual(code, 1, err)
        data = json.loads((run / "handoff_judge.json").read_text())
        self.assertEqual(data["stats"]["variants"]["with_skill"], {
            "scored": 0, "failed": 2, "accuracy": None, "coverage": None, "clarity": None})
        self.assertIn("unscored, reader_failed", (run / "handoff_judge.md").read_text())


if __name__ == "__main__":
    unittest.main()
