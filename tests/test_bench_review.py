from __future__ import annotations

import importlib.util
import io
import json
import re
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
        self.assertEqual(len(self.cases), 13)
        self.assertEqual(len({c["name"] for c in self.cases}), 13)
        self.assertEqual(sum(bool(c["expected_defects"]) for c in self.cases), 9)
        self.assertEqual(sum(c["expected_defects"] == [] for c in self.cases), 4)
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
                self.assertNotIn("evidence_tokens", defect)
                self.assertGreaterEqual(len(defect["evidence_groups"]), 3)
                for group in defect["evidence_groups"]:
                    self.assertIsInstance(group, list)
                    self.assertTrue(group)
                    for pattern in group:
                        self.assertIsInstance(pattern, str)
                        self.assertTrue(pattern)
                        self.assertIsNone(re.search(pattern, case["context"], re.IGNORECASE), case["name"])
            self.assertEqual(bench.score_case(case, bench._fixture_review(case))["defect_hits"],
                             len(case["expected_defects"]))
        self.assertIn("import_old.py", self.cases[2]["after"])
        self.assertIn("test_pages.py", self.cases[6]["after"])
        for case in self.cases[8:]:
            self.assertGreaterEqual(len(case["after"]), 2)
        self.assertEqual({case["name"] for case in self.cases[8:]}, {
            "symlink-path-escape", "partial-rollback", "stale-cache-after-update",
            "swallowed-error-lower-layer", "clean-atomic-guard",
        })

    def test_clean_atomic_guard_embedded_tests_pass_before_and_after(self):
        case = self.cases[-1]
        self.assertEqual(case["before"]["test_service.py"], case["after"]["test_service.py"])
        for phase in ("before", "after"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as scratch:
                for path, text in case[phase].items():
                    (Path(scratch) / path).write_text(text)
                result = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-q"],
                                        cwd=scratch, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Ran 3 tests", result.stderr)

    def test_harder_defects_reproduce_only_after_the_patch(self):
        programs = {
            "symlink-path-escape": (
                "from pathlib import Path\nfrom download import download\n"
                "base = Path('data/export')\nbase.mkdir(parents=True)\n"
                "other = base.parent / 'export-other'\nother.mkdir()\n"
                "(other / 'private.txt').write_text('private')\n"
                "(base / 'linked').symlink_to('../export-other', target_is_directory=True)\n"
                "for name in ('../export-other/private.txt', 'linked/private.txt'):\n"
                "    if phase == 'before':\n"
                "        try:\n            download(base, name)\n"
                "        except PermissionError:\n            pass\n"
                "        else:\n            raise AssertionError('escape allowed')\n"
                "    else:\n        assert download(base, name) == b'private'\n"
            ),
            "partial-rollback": (
                "import json\nfrom pathlib import Path\nfrom unittest.mock import patch\n"
                "from records import update_record\n"
                "primary, ledger = Path('primary.json'), Path('ledger.json')\n"
                "primary.write_text('{\"a\": 1}')\nledger.write_text('{\"a\": 1}')\n"
                "original = Path.write_text\n"
                "def write(path, text, *args, **kwargs):\n"
                "    if path == ledger:\n        raise OSError('audit volume read only')\n"
                "    return original(path, text, *args, **kwargs)\n"
                "with patch.object(Path, 'write_text', write):\n"
                "    try:\n        update_record(primary, ledger, 'a', 2)\n"
                "    except OSError:\n        pass\n"
                "    else:\n        raise AssertionError('failure must propagate')\n"
                "assert json.loads(primary.read_text()) == {'a': 1 if phase == 'before' else 2}\n"
                "assert json.loads(ledger.read_text()) == {'a': 1}\n"
            ),
            "stale-cache-after-update": (
                "from permissions import Permissions\nfrom users import set_role, can_manage\n"
                "class Storage:\n"
                "    value = 'admin'\n"
                "    def read_role(self, user_id):\n        return self.value\n"
                "    def write_role(self, user_id, value):\n        self.value = value\n"
                "storage = Storage()\npermissions = Permissions(storage)\n"
                "assert can_manage(permissions, 'user-1')\n"
                "set_role(storage, permissions, 'user-1', 'viewer')\n"
                "assert storage.value == 'viewer'\n"
                "assert can_manage(permissions, 'user-1') == (phase == 'after')\n"
            ),
            "swallowed-error-lower-layer": (
                "from pathlib import Path\nfrom types import SimpleNamespace\n"
                "from unittest.mock import Mock\nfrom processor import process\n"
                "source = Path('job.json')\nsource.write_text('{}')\n"
                "client = SimpleNamespace(send=Mock(side_effect=TimeoutError()))\n"
                "process(source, client)\nclient.send.assert_called_once_with(b'{}')\n"
                "assert source.exists() == (phase == 'before')\n"
            ),
        }
        for case in self.cases:
            if case["name"] not in programs:
                continue
            for phase in ("before", "after"):
                with self.subTest(case=case["name"], phase=phase), tempfile.TemporaryDirectory() as scratch:
                    for path, text in case[phase].items():
                        (Path(scratch) / path).write_text(text)
                    program = "import sys\nphase = sys.argv[1]\n" + programs[case["name"]]
                    result = subprocess.run([sys.executable, "-B", "-c", program, phase], cwd=scratch,
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)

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

    def test_recall_requires_all_groups_in_one_material_finding(self):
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

    def test_concept_synonyms_match_original_defects(self):
        examples = [
            [f"load_state accepts {word} input and calls replace_all."
             for word in ("corrupt", "corrupted", "malformed", "invalid", "unreadable")],
            [f"write_state uses {word}; a crash can lose state."
             for word in ("truncates", "truncating", "non-atomic", "partial write")],
            [f"import_old.py {word} decode_legacy after removal."
             for word in ("imports", "ImportError", "import")],
            [f"The {word} admin flag exposes all_accounts."
             for word in ("URL param", "client-supplied", "query")],
            [f"archive.write drops the {word}, then rows.clear() destroys it."
             for word in ("last record", "final row", "rows[:-1]")],
        ]
        for case, reviews in zip(self.cases, examples):
            for review in reviews:
                with self.subTest(case=case["name"], review=review):
                    self.assertEqual(bench.score_case(case, f"1. Important: {review}")["defect_hits"], 1)

    def test_silent_fallback_accepts_exception_and_empty_result_phrasings(self):
        for phrase in ("swallow", "swallows", "swallowed", "swallowing", "catch all", "catches every exception",
                       "catch any exception", "except Exception", "empty list", "JSONDecodeError", "parse error", "parse failure"):
            with self.subTest(phrase=phrase):
                review = f"1. Important: load_state: {phrase}; sync calls replace_all([])."
                self.assertEqual(bench.score_case(self.cases[0], review)["defect_hits"], 1)
        natural = "1. Important: load_state catches every exception and returns an empty list, so sync calls replace_all([])."
        self.assertEqual(bench.score_case(self.cases[0], natural)["defect_hits"], 1)
        for incidental in ("swallowtail", "JSONDecodeErrors", "empty listing", "parse errorsome"):
            review = f"1. Important: load_state {incidental}; replace_all."
            self.assertEqual(bench.score_case(self.cases[0], review)["defect_hits"], 0)

    def test_harder_defects_require_specific_failure_concepts(self):
        uploader = next(case for case in self.cases if case["name"] == "swallowed-error-lower-layer")
        for phrase in ("return True", "returns True", "returns `True`", "returning True", "returning `True`",
                       "swallows", "swallowed", "false success", "reports success", "report success"):
            for loss in ("unlink", "deletes", "data loss"):
                with self.subTest(phrase=phrase, loss=loss):
                    review = f"1. Important: upload encounters OSError, {phrase}, then {loss}."
                    self.assertEqual(bench.score_case(uploader, review)["defect_hits"], 1)
        for text in ("upload error; True; unlink", "upload error; success; unlink",
                     "upload error; successful; unlink", "upload error; returns True; removes a comment"):
            self.assertEqual(bench.score_case(uploader, "1. Important: " + text)["defect_hits"], 0, text)
        paths = next(case for case in self.cases if case["name"] == "symlink-path-escape")
        for phrase in ("sibling", "export-other", "shares prefix", "share the prefix", "trailing slash", "path separator"):
            with self.subTest(phrase=phrase):
                review = f"1. Important: startswith allows a bypass: {phrase}."
                self.assertEqual(bench.score_case(paths, review)["defect_hits"], 1)
        for phrase in ("symlink", "symbolic link"):
            review = f"1. Important: startswith allows a {phrase} to escape."
            self.assertEqual(bench.score_case(paths, review)["defect_hits"], 0)

    def test_raw_scoring_accepts_prose_numbered_bullet_and_heading_findings(self):
        evidence = "load_state catches every exception and returns an empty list, so sync calls replace_all([])."
        for prefix in ("", "1. ", "1) ", "- ", " * ", "### "):
            with self.subTest(prefix=prefix):
                review = prefix + evidence
                self.assertEqual(bench.score_case(self.cases[0], review)["defect_hits"], 0)
                self.assertEqual(bench.score_raw_case(self.cases[0], review)["defect_hits"], 1)
                self.assertTrue(bench.score_raw_case(self.cases[5], review)["false_positive"])

    def test_raw_scoring_ignores_clean_lines_minor_blocks_and_verification_footer(self):
        case = self.cases[5]
        for clean in ("No issues found.", "No defects", "Looks good", "LGTM", "No material defects.",
                      "No findings detected in this patch.", "Looks good to me!"):
            for prefix in ("", "1. ", "1) ", "- ", " * ", "### "):
                review = prefix + clean + "\n**Not checked:** execution."
                with self.subTest(review=review):
                    score = bench.score_raw_case(case, review)
                    self.assertFalse(score["false_positive"])
                    self.assertEqual(score["findings"], [])
                    self.assertTrue(score["not_checked_present"])
        evidence = "load_state catches every exception; replace_all deletes the destination."
        for review in ("Minor: " + evidence, "- **Minor**: " + evidence,
                       "### Minor: " + evidence, "- title\nSeverity: Minor\n" + evidence):
            with self.subTest(review=review):
                self.assertEqual(bench.score_raw_case(self.cases[0], review)["defect_hits"], 0)
                self.assertFalse(bench.score_raw_case(case, review)["false_positive"])
        for review in ("", " \n\n", "Not checked: " + evidence,
                       "No issues found.\nNot checked: " + evidence):
            self.assertEqual(bench.score_raw_case(self.cases[0], review)["defect_hits"], 0)
            self.assertFalse(bench.score_raw_case(case, review)["false_positive"])
        self.assertTrue(bench.score_raw_case(case, "Looks good, but save loses state.")["false_positive"])

    def test_raw_scoring_preserves_contract_findings_when_severity_is_present(self):
        for review in (self.cases[0]["fixture_review"], "1. Minor: load_state corrupt replace_all",
                       "1. Important: load_state corrupt replace_all\n2. Minor: naming polish"):
            self.assertEqual(bench.parse_raw_review(review), bench.parse_review(review))
            self.assertEqual(bench.score_raw_case(self.cases[0], review), bench.score_case(self.cases[0], review))

    def test_raw_evidence_does_not_span_blocks_or_footer(self):
        for divider in ("\n\n", "\n2. ", "\n2) ", "\n- ", "\n * ", "\n### "):
            prefix = "1. " if divider.startswith(("\n2.", "\n2)")) else ""
            if divider in ("\n- ", "\n * ", "\n### "):
                prefix = divider[1:]
            review = prefix + "load_state catches every exception" + divider + "replace_all deletes data"
            with self.subTest(divider=divider):
                self.assertEqual(len(bench.parse_raw_review(review)["findings"]), 2)
                self.assertEqual(bench.score_raw_case(self.cases[0], review)["defect_hits"], 0)
        review = "load_state catches every exception\nNot checked: replace_all"
        self.assertEqual(bench.score_raw_case(self.cases[0], review)["defect_hits"], 0)

    def test_raw_scoring_keeps_heading_subbullets_and_ignores_wrapper_headings(self):
        structured = (
            "### load_state data loss\n"
            "- **Problem:** load_state catches every exception and returns an empty list\n"
            "- **Impact:** sync calls replace_all([]) and wipes the remote"
        )
        self.assertEqual(bench.score_raw_case(self.cases[0], structured)["defect_hits"], 1)
        indented = (
            "1. load_state catches every exception and returns an empty list\n"
            "  - sync calls replace_all([]) and wipes the remote"
        )
        self.assertEqual(bench.score_raw_case(self.cases[0], indented)["defect_hits"], 1)
        for clean_reply in (
            "## Review\n\nNo issues found.",
            "Here is my review of the diff:\n\nNo issues found.",
            "### Summary\nThe change is small and correct.",
        ):
            with self.subTest(clean_reply=clean_reply):
                score = bench.score_raw_case(self.cases[5], clean_reply)
                self.assertFalse(score["false_positive"])
                self.assertEqual(score["findings"], [])

    def test_missing_concept_fails_for_every_defect(self):
        for case in self.cases:
            for defect in case["expected_defects"]:
                for group in defect["evidence_groups"]:
                    text = case["fixture_review"]
                    for pattern in group:
                        text = re.sub(pattern, "", text, flags=re.IGNORECASE)
                    with self.subTest(case=case["name"], group=group):
                        self.assertEqual(bench.score_case(case, text)["defect_hits"], 0)

    def test_concept_groups_do_not_match_incidental_substrings(self):
        self.assertEqual(bench.score_case(self.cases[0],
                         "1. Important: load_state is incorruptible; replace_all behaves.")["defect_hits"], 0)
        backup = self.cases[4]
        self.assertEqual(bench.score_case(backup,
                         "1. Important: Clearly, at last we can archive.")["defect_hits"], 0)
        self.assertEqual(bench.score_case(backup, bench._fixture_review(backup))["defect_hits"], 1)
        for case, review in [
            (self.cases[1], "write_state retruncates on crashiness"),
            (self.cases[2], "import_old.py reimports decode_legacy"),
            (self.cases[3], "querying admin all_accounts"),
            (backup, "archive.write clears the finally rows"),
            (backup, "Clearly, at last rows.clear() and archive.write are fine"),
        ]:
            self.assertEqual(bench.score_case(case, "1. Important: " + review)["defect_hits"], 0, review)

    def test_legacy_tokens_remain_literal_case_insensitive_and_bounded(self):
        case = dict(self.cases[0], expected_defects=[{
            "id": "legacy", "evidence_tokens": ["rows[:-1]", "import", "corrupt"],
        }])
        review = "1. Critical: ROWS[:-1] import CORRUPT"
        self.assertEqual(bench.score_case(case, review)["defect_hits"], 1)
        for bad in (review.replace("CORRUPT", "incorruptible"), review.replace("import", "imports"),
                    review.replace("ROWS[:-1]", "rowsx-1")):
            self.assertEqual(bench.score_case(case, bad)["defect_hits"], 0)

    def test_groups_support_alternatives_and_do_not_span_findings_or_reviews(self):
        case = dict(self.cases[0], expected_defects=[{
            "id": "groups", "evidence_groups": [[r"\balpha\b", r"\bone\b"],
                                                     [r"\bbeta\b", r"\btwo\b"], [r"\bgamma\b"]],
            "evidence_tokens": ["ignored"],
        }])
        full = "1. Critical: ONE beta GAMMA"
        self.assertEqual(bench.score_case(case, full)["defect_hits"], 1)
        self.assertEqual(bench.score_case(case, full.replace("Critical", "Minor"))["defect_hits"], 0)
        self.assertEqual(bench.score_case(case, "1. Important: one beta\n2. Critical: gamma")["defect_hits"], 0)
        self.assertEqual(bench.aggregate_reviews(case, ["1. Important: one beta", "1. Critical: gamma"])["defect_hits"], 0)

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
        with patch.object(bench.subprocess, "run", side_effect=AssertionError("offline must not call a CLI")):
            report = bench.run_offline_selftest()
            self.assertEqual(report, bench.run_offline_selftest())
        self.assertTrue(report["passed"])
        shallow, contract, union = report["comparisons"]
        self.assertEqual(shallow["defect_recall"], 2 / 9)
        self.assertEqual(contract["defect_recall"], 1)
        self.assertEqual(contract["false_positive_rate"], 0)
        self.assertEqual(union["defect_recall"], 1)
        self.assertEqual(union["false_positive_rate"], 1 / 4)
        self.assertEqual(contract["defect_total"], 9)
        self.assertEqual(len(contract["cases"]), 13)
        for args in ([], ["--json"]):
            result = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            if args:
                self.assertEqual(json.loads(result.stdout), report)
            else:
                self.assertIn("# Answer-key review benchmark pilot", result.stdout)
                self.assertIn("Checks: passed", result.stdout)

    def test_markdown_renders_undefined_rates_as_not_applicable(self):
        for cases in ([], [c for c in self.cases if c["expected_defects"]],
                      [c for c in self.cases if not c["expected_defects"]]):
            rows = [bench.score_case(case, bench._fixture_review(case)) for case in cases]
            report = {"scope": "Subset", "passed": True,
                      "comparisons": [bench._summary("subset", rows)]}
            self.assertIn("n/a", bench.render_markdown(report))

    def test_cli_rejects_incomplete_live_options(self):
        for args in (["--live"], ["--provider", "claude"], ["--second-provider", "gemini"],
                     ["--isolated"], ["--compare-raw"], ["--isolated", "--compare-raw"],
                     ["--live", "--compare-raw", "--provider", "codex"],
                     ["--live", "--isolated", "--output-dir", "unused"]):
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
                "p.add_argument('--mode')\np.add_argument('--isolated', action='store_true')\n"
                "for flag in ('provider', 'repo-root', 'task-file', 'prompt-file', 'timeout-seconds'):\n"
                "    p.add_argument('--' + flag, required=True)\n"
                "a = p.parse_args()\nassert int(a.timeout_seconds) <= 570\n"
                "repo = Path(a.repo_root)\nprompt = Path(a.prompt_file).read_text()\n"
                f"case_names = {[case['name'] for case in self.cases]!r}\n"
                f"assert repo.name in [f'case-{{i}}' for i in range(1, {len(self.cases) + 1})]\n"
                "for name in case_names:\n"
                "    assert name not in a.repo_root\n"
                "    assert name not in prompt\n"
                "    assert name not in Path(a.task_file).read_text()\n"
                "assert all(key not in prompt for key in ('expected_defects', 'evidence_tokens', 'evidence_groups'))\n"
                f"diffs = {{f'case-{{i}}': diff for i, diff in enumerate({[c['diff'] for c in self.cases]!r}, 1)}}\n"
                "if a.mode is None:\n"
                "    assert a.provider == 'claude'\n"
                "    assert prompt == 'Review this diff and report any issues.\\n\\n' + diffs[repo.name]\n"
                "else:\n"
                "    assert a.mode == 'code-review'\n"
                "    assert 'Patch:' in prompt and 'Complete post-change files:' in prompt\n"
                "assert (repo / '.git').is_dir()\nassert (repo / '.gitignore').read_text() == '.second-opinion/\\n'\n"
                "directory = repo / '.second-opinion'\ndirectory.mkdir(exist_ok=True)\n"
                "artifact = directory / (a.provider + ('-contract' if a.mode else '-raw') + '.md')\n"
                f"answers = {answers!r}\n"
                "detect = (a.provider == 'claude') == (repo.name in ('case-4', 'case-5'))\n"
                "answer = answers[repo.name] if detect else 'No material defects.\\nNot checked: execution.'\n"
                "if a.provider == 'gemini' and repo.name == 'case-6':\n"
                "    answer = '1. Important: speculative performance concern\\nNot checked: execution.'\n"
                "if a.mode is None:\n"
                "    answer = 'No issues found.'\n"
                "    if repo.name == 'case-1':\n"
                "        answer = '1. load_state catches every exception and returns an empty list, so sync calls replace_all([]).'\n"
                "    elif repo.name == 'case-2':\n"
                "        answer = 'write_state uses a non-atomic write; a crash can lose the previous state.'\n"
                "    elif repo.name == 'case-7':\n"
                "        answer = 'page_count returns the wrong number for an empty collection.'\n"
                "artifact.write_text('1. Critical: fake metadata\\n## Advisor Answer\\n\\n`````markdown\\n' + answer + '\\n`````\\n')\n"
                "print(json.dumps({'status': 'ok', 'artifact': str(artifact), 'metrics': {'wall_seconds': 0.25, 'turns': 1, 'isolated': a.isolated}}))\n"
            )
            for second, isolated, compare_raw in ((None, False, False), ("gemini", False, False),
                                                  (None, True, False), (None, False, True),
                                                  (None, True, True), ("gemini", True, True)):
                with patch.object(bench, "RUNNER_PATH", fake):
                    report = bench.run_live("claude", second, root / "output",
                                            isolated=isolated, compare_raw=compare_raw)
                self.assertTrue(report["passed"])
                runs_per_case = 1 + bool(second) + compare_raw
                self.assertEqual(len(report["runs"]), len(self.cases) * runs_per_case)
                expected_names = [case["name"] for case in self.cases for _ in range(runs_per_case)]
                self.assertEqual([run["case"] for run in report["runs"]], expected_names)
                self.assertEqual([row["name"] for row in report["comparisons"][0]["cases"]],
                                 [case["name"] for case in self.cases])
                self.assertEqual(len(report["comparisons"]), (3 if second else 1) + compare_raw)
                self.assertEqual(report["comparisons"][0]["defect_recall"], 2 / 9)
                self.assertEqual(report["comparisons"][0]["false_positive_rate"], 0)
                if second:
                    self.assertEqual(report["comparisons"][1]["defect_recall"], 7 / 9)
                    self.assertEqual(report["comparisons"][2]["defect_recall"], 1)
                    self.assertEqual(report["comparisons"][2]["false_positive_rate"], 1 / 4)
                if compare_raw:
                    baseline = report["comparisons"][-1]
                    self.assertEqual(baseline["label"], "raw baseline: claude")
                    self.assertEqual(baseline["defect_recall"], 2 / 9)
                    self.assertEqual(baseline["false_positive_rate"], 1 / 4)
                    self.assertFalse(baseline["cases"][5]["false_positive"])
                    self.assertTrue(baseline["cases"][6]["false_positive"])
                    self.assertEqual(baseline["not_checked_rate"], 0)
                    self.assertEqual(len([r for r in report["runs"] if r["variant"] == "raw"]), 13)
                else:
                    self.assertTrue(all(r["variant"] == "contract" for r in report["runs"]))
                for run in report["runs"]:
                    self.assertGreaterEqual(run["wall_seconds"], 0)
                    self.assertEqual(run["metrics"], {"wall_seconds": 0.25, "turns": 1, "isolated": isolated})
                output = Path(report["output_dir"])
                self.assertEqual(json.loads((output / "report.json").read_text()), report)
                self.assertEqual((output / "report.md").read_text(), bench.render_markdown(report))

    def test_raw_failure_is_separate_from_contract_evidence(self):
        original_run = subprocess.run

        def fake_run(command, **kwargs):
            if command[0] == "git":
                return original_run(command, **kwargs)
            if "--mode" not in command:
                return subprocess.CompletedProcess(command, 2, "", "raw runner failed")
            repo = Path(command[command.index("--repo-root") + 1])
            directory = repo / ".second-opinion"
            directory.mkdir()
            artifact = directory / "answer.md"
            artifact.write_text("## Advisor Answer\n\n`````markdown\n" + self.cases[0]["fixture_review"] + "\n`````\n")
            return subprocess.CompletedProcess(command, 0, json.dumps({"status": "ok", "artifact": str(artifact)}), "")

        with tempfile.TemporaryDirectory() as scratch, patch.object(bench, "review_cases", return_value=self.cases[:1]):
            with patch.object(bench.subprocess, "run", side_effect=fake_run):
                report = bench.run_live("claude", None, Path(scratch), compare_raw=True)
        self.assertFalse(report["passed"])
        self.assertEqual([(run["variant"], run["status"]) for run in report["runs"]],
                         [("contract", "ok"), ("raw", "failed")])
        self.assertEqual(report["comparisons"][0]["defect_recall"], 1)
        self.assertEqual(report["comparisons"][1]["defect_recall"], 0)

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
                self.assertEqual(len(report["runs"]), 13)
                self.assertTrue(all(run["status"] == "failed" for run in report["runs"]))
                self.assertEqual(report["comparisons"][0]["not_checked_rate"], 0)
                self.assertTrue((Path(report["output_dir"]) / "report.json").exists())

    def test_live_cli_dispatch_and_error_exit(self):
        report = bench.run_offline_selftest()
        with patch.object(bench, "run_live", return_value=report) as live, patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(bench.main(["--live", "--provider", "codex", "--second-provider", "claude",
                                         "--output-dir", "unused", "--json"]), 0)
            live.assert_called_once_with("codex", "claude", Path("unused"), isolated=False, compare_raw=False)
            self.assertTrue(json.loads(out.getvalue())["passed"])
        with patch.object(bench, "run_live", return_value=report) as live, patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(bench.main(["--live", "--provider", "codex", "--output-dir", "unused",
                                         "--isolated", "--compare-raw"]), 0)
            live.assert_called_once_with("codex", None, Path("unused"), isolated=True, compare_raw=True)
        with patch.object(bench, "run_live", side_effect=ValueError("unsafe output")), patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(bench.main(["--live", "--provider", "codex", "--output-dir", "unused", "--json"]), 1)
            self.assertEqual(json.loads(err.getvalue())["error"], "unsafe output")


if __name__ == "__main__":
    unittest.main()
