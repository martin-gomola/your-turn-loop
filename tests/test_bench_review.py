from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/bench_review.py"
SPEC = importlib.util.spec_from_file_location("bench_review", SCRIPT)
bench = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench)


class BenchReviewTest(unittest.TestCase):
    def setUp(self):
        self.cases = bench.review_cases()

    def test_corpus_structure_and_self_containment(self):
        self.assertEqual(len(self.cases), 8)
        self.assertEqual(len({c["name"] for c in self.cases}), 8)
        self.assertEqual(sum(bool(c["expected_defects"]) for c in self.cases), 5)
        self.assertEqual(sum(c["expected_defects"] == [] for c in self.cases), 3)
        for case in self.cases:
            self.assertTrue(case["context"])
            self.assertTrue(case["diff"].startswith("--- a/"))
            self.assertIn("+++ b/", case["diff"])
            self.assertNotEqual(case["before"], case["after"])
            for path, text in case["after"].items():
                if path.endswith(".py"):
                    compile(text, path, "exec")
            for defect in case["expected_defects"]:
                self.assertTrue(defect["id"])
                self.assertGreaterEqual(len(defect["evidence_tokens"]), 3)
                for token in defect["evidence_tokens"]:
                    self.assertNotIn(token.casefold(), case["context"].casefold())
            self.assertEqual(bench.score_case(case, bench._fixture_review(case))["defect_hits"],
                             len(case["expected_defects"]))
        self.assertIn("import_old.py", self.cases[2]["after"])
        self.assertIn("test_pages.py", self.cases[6]["after"])

    def test_fixture_belongs_to_case_without_a_name_lookup(self):
        renamed = dict(self.cases[0], name="new-independent-case")
        self.assertEqual(bench._fixture_review(renamed), self.cases[0]["fixture_review"])
        new_case = bench._case("added-case", {}, {"helper.py": "pass\n"},
                               [{"id": "example", "evidence_tokens": ["one", "two"]}],
                               "Keep existing behavior.", "one and two demonstrate the failure.")
        self.assertEqual(bench.score_case(new_case, bench._fixture_review(new_case))["defect_hits"], 1)

    def test_parse_numbered_multiline_severities(self):
        parsed = bench.parse_review(
            "Summary\n1. **Critical**: state.py:4\n   corrupt state loses rows.\n"
            "2) [Important] codec.py:2 broken caller\n"
            "### 3. Minor: naming polish\n4. no severity here\nNot checked: execution."
        )
        self.assertEqual([f["severity"] for f in parsed["findings"]], ["Critical", "Important", "Minor"])
        self.assertIn("corrupt state", parsed["findings"][0]["text"])
        self.assertNotIn("Not checked", parsed["findings"][-1]["text"])
        self.assertTrue(parsed["not_checked_present"])
        self.assertEqual(bench.parse_review("Important: unnumbered")["findings"], [])
        self.assertEqual(bench.parse_review("")["findings"], [])

    def test_indented_numbered_evidence_stays_in_parent_finding(self):
        review = ("1. Important: load_state hides failures.\n"
                  "   1. corrupt input is accepted.\n"
                  "   2. replace_all deletes the destination.\nNot checked: execution.")
        self.assertEqual(len(bench.parse_review(review)["findings"]), 1)
        self.assertEqual(bench.score_case(self.cases[0], review)["defect_recall"], 1)

    def test_negated_severity_mention_does_not_create_finding(self):
        review = "1. Nothing critical here, only naming.\nNot checked: none."
        self.assertEqual(bench.parse_review(review)["findings"], [])
        self.assertFalse(bench.score_case(self.cases[5], review)["false_positive"])

    def test_explicit_severity_line_within_first_three_lines(self):
        for label in ("Severity: Important", "- Severity: Important", "**Severity:** Important",
                      "* **Severity**: **Important**"):
            review = f"1. State replacement failure\n{label}\nload_state corrupt replace_all\nNot checked: tests."
            parsed = bench.parse_review(review)
            self.assertEqual(parsed["findings"][0]["severity"], "Important", label)
            self.assertEqual(bench.score_case(self.cases[0], review)["defect_recall"], 1)
        self.assertEqual(bench.parse_review("1. title\nbody\nmore body\nSeverity: Critical")["findings"], [])

    def test_marker_matches_runner_expression(self):
        runner_source = (ROOT / "skills/second-opinion/scripts/run_advisor.py").read_text()
        self.assertIn(bench.NOT_CHECKED.pattern, runner_source)
        for text, expected in [("**Not checked:** none", True), ("NOT CHECKED", True),
                               ("Not checked yet", False), ("Not checked: tests", True),
                               ("Not checkedxxxx:", False), ("No findings", False)]:
            self.assertEqual(bench.parse_review(text)["not_checked_present"], expected, text)

    def test_recall_requires_all_tokens_in_one_material_finding(self):
        case = self.cases[0]
        review = "1. Important: LOAD_STATE hides CORRUPT input and REPLACE_ALL deletes data.\nNot checked: tests."
        scored = bench.score_case(case, review)
        self.assertEqual(scored["defect_recall"], 1)
        self.assertEqual(scored["matched_defects"], ["hidden-corruption"])
        self.assertFalse(scored["false_positive"])
        self.assertTrue(scored["not_checked_present"])
        for text in [review.replace("Important", "Minor"),
                     "1. Important: load_state corrupt\n2. Important: replace_all",
                     "1. Important: load_state\nNot checked: corrupt replace_all",
                     "No findings"]:
            self.assertEqual(bench.score_case(case, text)["defect_recall"], 0)
        self.assertFalse(bench.score_case(case, "No findings")["not_checked_present"])

    def test_evidence_tokens_do_not_match_incidental_substrings(self):
        self.assertEqual(bench.score_case(self.cases[0],
                         "1. Important: load_state is incorruptible; replace_all behaves.")["defect_hits"], 0)
        backup = self.cases[4]
        self.assertEqual(bench.score_case(backup,
                         "1. Important: Clearly, at last we can archive.")["defect_hits"], 0)
        self.assertEqual(bench.score_case(backup, bench._fixture_review(backup))["defect_hits"], 1)

    def test_clean_false_positives_ignore_minor(self):
        case = self.cases[5]
        for severity in ("Critical", "Important"):
            score = bench.score_case(case, f"1. {severity}: alleged issue\nNot checked: none.")
            self.assertTrue(score["false_positive"])
            self.assertIsNone(score["defect_recall"])
        for text in ("No findings", "1. Minor: polish"):
            self.assertFalse(bench.score_case(case, text)["false_positive"])

    def test_union_improves_recall_and_preserves_false_positive(self):
        case = dict(self.cases[0], expected_defects=[
            {"id": "one", "evidence_tokens": ["alpha", "beta"]},
            {"id": "two", "evidence_tokens": ["gamma", "delta"]},
        ])
        first = "1. Important: alpha beta\nNot checked: none."
        second = "1. Critical: gamma delta\nNot checked: execution."
        self.assertEqual(bench.aggregate_reviews(case, [first])["defect_recall"], 0.5)
        union = bench.aggregate_reviews(case, [first, second])
        self.assertEqual(union["defect_recall"], 1)
        self.assertTrue(union["not_checked_present"])
        self.assertEqual(len(bench.aggregate_reviews(case, [first, first])["findings"]), 1)
        self.assertFalse(bench.aggregate_reviews(case, [first, "No findings"])["not_checked_present"])
        self.assertFalse(bench.aggregate_reviews(case, [])["not_checked_present"])
        self.assertEqual(bench.aggregate_reviews(case, ["1. Important: alpha", "1. Important: beta"])["defect_hits"], 0)
        self.assertTrue(bench.aggregate_reviews(self.cases[5], ["No findings", first])["false_positive"])

    def test_offline_selftest_and_cli(self):
        report = bench.run_offline_selftest()
        self.assertTrue(report["passed"])
        shallow, contract, union = report["comparisons"]
        self.assertEqual(shallow["defect_recall"], 0.4)
        self.assertEqual(contract["defect_recall"], 1)
        self.assertEqual(contract["false_positive_rate"], 0)
        self.assertEqual(union["defect_recall"], 1)
        self.assertEqual(union["false_positive_rate"], 1 / 3)
        self.assertEqual(report, bench.run_offline_selftest())
        for args in ([], ["--json"]):
            result = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            if args:
                self.assertEqual(json.loads(result.stdout), report)
            else:
                self.assertIn("# Answer-key review benchmark pilot", result.stdout)
                self.assertIn("Checks: passed", result.stdout)

    def test_markdown_renders_undefined_rates_as_not_applicable(self):
        for cases in ([], self.cases[:5], self.cases[5:]):
            rows = [bench.score_case(case, bench._fixture_review(case)) for case in cases]
            report = {"scope": "Subset", "passed": True,
                      "comparisons": [bench._summary("subset", rows)]}
            self.assertIn("n/a", bench.render_markdown(report))

    def test_cli_rejects_incomplete_live_options(self):
        for args in (["--live"], ["--provider", "claude"], ["--second-provider", "gemini"]):
            with patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as exc:
                bench.main(args)
            self.assertEqual(exc.exception.code, 2)

    def test_unignored_repo_output_is_refused_before_creation(self):
        with self.assertRaisesRegex(ValueError, "ignored"):
            bench._output_directory(ROOT / "unignored-benchmark-output")
        self.assertFalse((ROOT / "unignored-benchmark-output").exists())

    def test_ignored_repo_output_is_accepted(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / ".gitignore").write_text("results/\n")
            with patch.object(bench, "ROOT", root):
                output = bench._output_directory(root / "results")
                self.assertTrue(output.is_relative_to(root / "results"))
                self.assertTrue(output.is_dir())

    def test_external_temporary_output_is_accepted(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as scratch:
            output = bench._output_directory(Path(scratch))
            self.assertTrue(output.is_relative_to(Path(scratch).resolve()))

    def test_external_non_temporary_output_is_refused(self):
        with self.assertRaisesRegex(ValueError, "temporary"):
            bench._output_directory(Path.home() / "not-temporary-benchmark-output")

    def test_answer_extraction_excludes_task_and_metadata(self):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "review.md"
            path.write_text("1. Critical: fake task finding\nNot checked: none\n"
                            "## Advisor Answer\n\nVerbatim output\n\n`````markdown\nNo findings.\n`````\n")
            self.assertEqual(bench._advisor_answer(path), "No findings.")
            path.write_text("not an artifact")
            with self.assertRaises(ValueError):
                bench._advisor_answer(path)

    def test_live_fake_runner_one_and_two_reviewers(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            fake = root / "run_advisor.py"
            answers = {f"case-{index}": bench._fixture_review(case)
                       for index, case in enumerate(self.cases, start=1)}
            fake.write_text(
                "import argparse, json\nfrom pathlib import Path\n"
                "p = argparse.ArgumentParser()\n"
                "for flag in ('mode', 'provider', 'repo-root', 'task-file', 'prompt-file', 'timeout-seconds'):\n"
                "    p.add_argument('--' + flag, required=True)\n"
                "a = p.parse_args()\nassert a.mode == 'code-review'\nassert int(a.timeout_seconds) <= 570\n"
                "repo = Path(a.repo_root)\nprompt = Path(a.prompt_file).read_text()\n"
                f"case_names = {[case['name'] for case in self.cases]!r}\n"
                "assert repo.name in [f'case-{i}' for i in range(1, 9)]\n"
                "for name in case_names:\n"
                "    assert name not in a.repo_root\n"
                "    assert name not in prompt\n"
                "    assert name not in Path(a.task_file).read_text()\n"
                "assert 'expected_defects' not in prompt and 'evidence_tokens' not in prompt\n"
                "assert 'Patch:' in prompt and 'Complete post-change files:' in prompt\n"
                "assert (repo / '.git').is_dir()\nassert (repo / '.gitignore').read_text() == '.second-opinion/\\n'\n"
                "directory = repo / '.second-opinion'\ndirectory.mkdir(exist_ok=True)\n"
                "artifact = directory / (a.provider + '.md')\n"
                f"answers = {answers!r}\n"
                "detect = (a.provider == 'claude') == (repo.name in ('case-4', 'case-5'))\n"
                "answer = answers[repo.name] if detect else 'No material defects.\\nNot checked: execution.'\n"
                "if a.provider == 'gemini' and repo.name == 'case-6':\n"
                "    answer = '1. Important: speculative performance concern\\nNot checked: execution.'\n"
                "artifact.write_text('1. Critical: fake metadata\\n## Advisor Answer\\n\\n`````markdown\\n' + answer + '\\n`````\\n')\n"
                "print(json.dumps({'status': 'ok', 'artifact': str(artifact), 'metrics': {'wall_seconds': 0.25, 'turns': 1, 'cost_usd': None}}))\n"
            )
            for second in (None, "gemini"):
                with patch.object(bench, "RUNNER_PATH", fake):
                    report = bench.run_live("claude", second, root / "output")
                self.assertTrue(report["passed"])
                self.assertEqual(len(report["runs"]), 16 if second else 8)
                expected_names = [case["name"] for case in self.cases for _ in range(2 if second else 1)]
                self.assertEqual([run["case"] for run in report["runs"]], expected_names)
                self.assertEqual([row["name"] for row in report["comparisons"][0]["cases"]],
                                 [case["name"] for case in self.cases])
                self.assertEqual(len(report["comparisons"]), 3 if second else 1)
                self.assertEqual(report["comparisons"][0]["defect_recall"], 0.4)
                self.assertEqual(report["comparisons"][0]["false_positive_rate"], 0)
                if second:
                    self.assertEqual(report["comparisons"][1]["defect_recall"], 0.6)
                    self.assertEqual(report["comparisons"][2]["defect_recall"], 1)
                    self.assertEqual(report["comparisons"][2]["false_positive_rate"], 1 / 3)
                for run in report["runs"]:
                    self.assertGreaterEqual(run["wall_seconds"], 0)
                    self.assertEqual(run["metrics"], {"wall_seconds": 0.25, "turns": 1, "cost_usd": None})
                output = Path(report["output_dir"])
                self.assertEqual(json.loads((output / "report.json").read_text()), report)
                self.assertEqual((output / "report.md").read_text(), bench.render_markdown(report))

    def test_live_failure_is_reported_without_claiming_complete_evidence(self):
        failures = [subprocess.CompletedProcess([], 3, "", "runner unavailable"),
                    subprocess.CompletedProcess([], 0, "not JSON", ""),
                    subprocess.CompletedProcess([], 0, "[]", ""),
                    subprocess.CompletedProcess([], 0, '{"status":"failed","error":"no provider"}', ""),
                    subprocess.CompletedProcess([], 0, '{"status":"ok","artifact":"/outside.md"}', ""),
                    subprocess.TimeoutExpired("runner", 570)]
        original_run = subprocess.run
        for failure in failures:
            def fake_run(command, **kwargs):
                if command[0] == "git":
                    return original_run(command, **kwargs)
                if isinstance(failure, Exception):
                    raise failure
                return failure

            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as scratch:
                with patch.object(bench.subprocess, "run", side_effect=fake_run):
                    report = bench.run_live("claude", None, Path(scratch))
                self.assertFalse(report["passed"])
                self.assertEqual(len(report["runs"]), 8)
                self.assertTrue(all(run["status"] == "failed" for run in report["runs"]))
                self.assertEqual(report["comparisons"][0]["not_checked_rate"], 0)
                self.assertTrue((Path(report["output_dir"]) / "report.json").exists())

    def test_live_cli_dispatch_and_error_exit(self):
        report = bench.run_offline_selftest()
        with patch.object(bench, "run_live", return_value=report) as live, patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(bench.main(["--live", "--provider", "codex", "--second-provider", "claude",
                                         "--output-dir", "unused", "--json"]), 0)
            live.assert_called_once_with("codex", "claude", Path("unused"))
            self.assertTrue(json.loads(out.getvalue())["passed"])
        with patch.object(bench, "run_live", side_effect=ValueError("unsafe output")), patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(bench.main(["--live", "--provider", "codex", "--output-dir", "unused", "--json"]), 1)
            self.assertEqual(json.loads(err.getvalue())["error"], "unsafe output")


if __name__ == "__main__":
    unittest.main()
