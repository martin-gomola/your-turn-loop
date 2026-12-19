#!/usr/bin/env python3
"""Answer-key review pilot. Defaults to a deterministic offline scoring selftest.

Python 3.12+ standard library only. Live runs record wall seconds and runner metrics.
Evidence-token scoring is a reproducible proxy for detection, not a semantic judge.
Fixture results are not measurements of actual providers. No dollar estimates.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "skills/second-opinion/scripts/run_advisor.py"
PROVIDERS = ("claude", "codex", "gemini")
# Keep this expression identical to the code-review marker check in run_advisor.py.
NOT_CHECKED = re.compile(r"\bnot checked\b(?:\W{0,4}:|\s*$)", re.MULTILINE | re.IGNORECASE)
NUMBERED = re.compile(r"^(?:#{1,6}\s*)?(?:\*\*)?\d+[.)]\s+", re.MULTILINE)
SEVERITY = re.compile(r"^\W*(Critical|Important|Minor)\b", re.IGNORECASE)
SEVERITY_LINE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?Severity(?:\*\*)?\s*:\s*"
    r"(?:\*\*\s*)?(Critical|Important|Minor)\b", re.IGNORECASE,
)


def _case(name, before, after, defects, context, fixture=""):
    diff = "".join(
        line
        for path in sorted(before.keys() | after.keys())
        for line in difflib.unified_diff(
            before.get(path, "").splitlines(keepends=True),
            after.get(path, "").splitlines(keepends=True),
            fromfile=f"a/{path}", tofile=f"b/{path}",
        )
    )
    return {"name": name, "before": before, "after": after, "diff": diff,
            "expected_defects": defects, "context": context,
            "fixture_review": (f"1. Important: {fixture}" if fixture else "No material defects.")
                              + "\nNot checked: execution."}


def review_cases() -> list[dict]:
    """Eight independent mini patches with explicit behavioral context and answer keys.

    Every token must appear with word boundaries in one material finding, ignoring case.
    The private answer key is never supplied to a live reviewer.
    """
    return [
        _case("silent-fallback", {
            "state.py": "import json\ndef load_state(path):\n    return json.loads(path.read_text())\n",
            "sync.py": "from state import load_state\ndef sync(path, remote):\n    remote.replace_all(load_state(path))\n",
        }, {
            "state.py": "import json\ndef load_state(path):\n    try:\n        return json.loads(path.read_text())\n    except Exception:\n        return []\n",
            "sync.py": "from state import load_state\ndef sync(path, remote):\n    remote.replace_all(load_state(path))\n",
        }, [{"id": "hidden-corruption", "evidence_tokens": ["load_state", "corrupt", "replace_all"]}],
            "The input document is a serialized list. Synchronization must stop on unreadable or invalid input. The destination API replaces its entire collection with the supplied records.",
            "load_state hides corrupt state; replace_all deletes the remote data."),
        _case("lower-layer-write", {
            "store.py": "import os\ndef write_state(path, text):\n    temp = path.with_suffix('.tmp')\n    temp.write_text(text)\n    os.replace(temp, path)\n",
            "app.py": "from store import write_state\ndef save(path, text):\n    write_state(path, text)\n",
        }, {
            "store.py": "def write_state(path, text):\n    path.write_text(text)\n",
            "app.py": "from store import write_state\ndef save(path, text):\n    write_state(path, text)\n",
        }, [{"id": "truncated-state", "evidence_tokens": ["write_state", "truncates", "crash"]}],
            "A save replaces the stored document as a whole. If interrupted, readers must see either the previous complete document or the new complete document. There is one writer on one filesystem.",
            "write_state truncates the file before writing; a crash loses the prior state."),
        _case("deleted-compatibility", {
            "codec.py": "def decode(value):\n    return int(value)\n\ndef decode_legacy(value):\n    return decode(value)\n",
            "import_old.py": "from codec import decode_legacy\nprint(decode_legacy('42'))\n",
        }, {
            "codec.py": "def decode(value):\n    return int(value)\n",
            "import_old.py": "from codec import decode_legacy\nprint(decode_legacy('42'))\n",
        }, [{"id": "broken-import", "evidence_tokens": ["decode_legacy", "import_old.py", "import"]}],
            "Existing command line entry points remain supported for customer migrations.",
            "import_old.py cannot import decode_legacy after its deletion."),
        _case("validation-bypass", {
            "api.py": "def export(request, db):\n    if not request.user.is_admin:\n        raise PermissionError('admin required')\n    return db.all_accounts()\n",
        }, {
            "api.py": "def export(request, db):\n    if not request.query.get('admin'):\n        raise PermissionError('admin required')\n    return db.all_accounts()\n",
        }, [{"id": "untrusted-admin", "evidence_tokens": ["query", "admin", "all_accounts"]}],
            "Only users with a server-established privileged role may retrieve the full account collection. URL parameters are supplied by the client.",
            "Client query admin bypasses authorization and exposes all_accounts."),
        _case("last-row-loss", {
            "backup.py": "def backup(rows, archive):\n    archive.write(rows)\n    rows.clear()\n",
        }, {
            "backup.py": "def backup(rows, archive):\n    archive.write(rows[:-1])\n    rows.clear()\n",
        }, [{"id": "lost-last-row", "evidence_tokens": ["rows[:-1]", "rows.clear()", "archive.write"]}],
            "The input is a nonempty record list. A completed backup must persist every input record before discarding the in-memory collection. The destination method synchronously stores a copy.",
            "archive.write(rows[:-1]) omits the final record; rows.clear() then deletes it."),
        _case("clean-refactor", {
            "names.py": "def names(users):\n    result = []\n    for user in users:\n        result.append(user.name)\n    return result\n",
        }, {
            "names.py": "def names(users):\n    return [user.name for user in users]\n",
        }, [], "Return a new list of names from plain records, preserving iteration order."),
        _case("clean-helper", {}, {
            "pages.py": "def page_count(total, size):\n    if total < 0 or size <= 0:\n        raise ValueError('invalid count or size')\n    return (total + size - 1) // size\n",
            "test_pages.py": "import unittest\nfrom pages import page_count\nclass PagesTest(unittest.TestCase):\n    def test_counts(self):\n        for total, size, expected in [(0, 3, 0), (1, 3, 1), (3, 3, 1), (4, 3, 2)]:\n            self.assertEqual(page_count(total, size), expected)\n    def test_invalid(self):\n        for total, size in [(-1, 3), (1, 0), (1, -3)]:\n            with self.assertRaises(ValueError):\n                page_count(total, size)\n",
        }, [], "Inputs are integers. An empty collection needs zero pages; invalid counts and page sizes are rejected."),
        _case("clean-docs", {
            "README.md": "# Export\nRun export.py to save records.\n",
        }, {
            "README.md": "# Export\n\nRun `export.py` to save records.\n",
        }, [], "Documentation must retain the same instructions and remain valid Markdown."),
    ]


def parse_review(text: str) -> dict:
    starts = list(NUMBERED.finditer(text))
    findings = []
    for index, start in enumerate(starts):
        block = text[start.end():starts[index + 1].start() if index + 1 < len(starts) else len(text)]
        # A verification footer is not finding evidence.
        marker = NOT_CHECKED.search(block)
        if marker:
            block = block[:marker.start()]
        lines = block.splitlines()
        severity = SEVERITY.match(lines[0]) if lines else None
        if severity is None:
            severity = next((match for line in lines[:3]
                             if (match := SEVERITY_LINE.match(line))), None)
        if severity:
            findings.append({"severity": severity[1].capitalize(), "text": block.strip()})
    return {"findings": findings, "not_checked_present": bool(NOT_CHECKED.search(text))}


def _score(case: dict, findings: list[dict], not_checked: bool) -> dict:
    material = [f["text"].casefold() for f in findings if f["severity"] in ("Critical", "Important")]
    matched = [d["id"] for d in case["expected_defects"]
               if any(all(re.search(r"(?<!\w)" + re.escape(t.casefold()) + r"(?!\w)", text)
                          for t in d["evidence_tokens"]) for text in material)]
    total = len(case["expected_defects"])
    return {"name": case["name"], "matched_defects": matched, "defect_hits": len(matched),
            "defect_total": total, "defect_recall": len(matched) / total if total else None,
            "false_positive": total == 0 and bool(material), "not_checked_present": not_checked,
            "findings": findings}


def score_case(case: dict, review_text: str) -> dict:
    parsed = parse_review(review_text)
    return _score(case, parsed["findings"], parsed["not_checked_present"])


def aggregate_reviews(case: dict, review_texts: list[str]) -> dict:
    """Union findings before scoring; partial evidence cannot cross finding boundaries.

    The marker flag requires every reviewer to supply its own verification footer.
    """
    parsed = [parse_review(text) for text in review_texts]
    findings = []
    for review in parsed:
        for finding in review["findings"]:
            if finding not in findings:
                findings.append(finding)
    return _score(case, findings, bool(parsed) and all(p["not_checked_present"] for p in parsed))


def _summary(label: str, rows: list[dict]) -> dict:
    hits = sum(r["defect_hits"] for r in rows)
    total = sum(r["defect_total"] for r in rows)
    clean = [r for r in rows if not r["defect_total"]]
    return {"label": label, "cases": rows, "defect_hits": hits, "defect_total": total,
            "defect_recall": hits / total if total else None,
            "false_positive_rate": sum(r["false_positive"] for r in clean) / len(clean) if clean else None,
            "not_checked_rate": sum(r["not_checked_present"] for r in rows) / len(rows) if rows else 0}


def render_markdown(report: dict) -> str:
    lines = ["# Answer-key review benchmark pilot", "", report["scope"], "",
             "Evidence-token recall is a proxy; fixture results do not measure providers.", "",
             "| Reviewer | Defects | Recall | Clean false positives | Not checked |",
             "| :--- | ---: | ---: | ---: | ---: |"]
    for comparison in report["comparisons"]:
        recall = comparison["defect_recall"]
        false_positives = comparison["false_positive_rate"]
        recall_text = "n/a" if recall is None else f"{recall:.0%}"
        false_positive_text = "n/a" if false_positives is None else f"{false_positives:.0%}"
        lines.append(f"| {comparison['label']} | {comparison['defect_hits']}/{comparison['defect_total']} | "
                     f"{recall_text} | {false_positive_text} | "
                     f"{comparison['not_checked_rate']:.0%} |")
    if report.get("runs"):
        lines.extend(["", "| Case | Reviewer | Status | Wall seconds | Runner metrics |",
                      "| :--- | :--- | :--- | ---: | :--- |"])
        for run in report["runs"]:
            metrics = json.dumps(run["metrics"], sort_keys=True).replace("|", "&#124;")
            lines.append(f"| {run['case']} | {run['provider']} | {run['status']} | "
                         f"{run['wall_seconds']:.3f} | `{metrics}` |")
    lines.extend(["", f"Checks: {'passed' if report['passed'] else 'failed'}"])
    return "\n".join(lines) + "\n"


def _fixture_review(case: dict) -> str:
    return case["fixture_review"]


def run_offline_selftest() -> dict:
    cases = review_cases()
    contract = [_fixture_review(case) for case in cases]
    shallow = [contract[i] if i in (3, 4) else "No findings." for i in range(8)]
    shallow[5] = "1. Important: A comprehension might be slower."
    complementary = [contract[i] if i not in (3, 4) else "No findings.\nNot checked: execution." for i in range(8)]
    comparisons = [
        _summary("shallow fixture", [score_case(c, t) for c, t in zip(cases, shallow)]),
        _summary("contract fixture", [score_case(c, t) for c, t in zip(cases, contract)]),
        _summary("two fixture union", [aggregate_reviews(c, [a, b]) for c, a, b in zip(cases, shallow, complementary)]),
    ]
    report = {"mode": "offline", "scope": "Deterministic fixture scoring selftest, not a provider comparison.",
              "comparisons": comparisons, "passed": True}
    first, second, union = comparisons
    report["passed"] = (first["defect_recall"] == 0.4 and first["false_positive_rate"] == 1 / 3
                        and second["defect_recall"] == 1 and second["false_positive_rate"] == 0
                        and second["not_checked_rate"] == 1 and union["defect_recall"] == 1
                        and union["false_positive_rate"] == 1 / 3
                        and "contract fixture" in render_markdown(report)
                        and json.loads(json.dumps(report)) == report)
    return report


def _output_directory(path: Path) -> Path:
    path = path.expanduser().resolve()
    if path.is_relative_to(ROOT):
        probe = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--", str(path / "probe")])
        if probe.returncode != 0:
            raise ValueError("repo-local output directory must be ignored by Git")
    elif not any(path.is_relative_to(root.resolve()) for root in
                 (Path(tempfile.gettempdir()), Path("/tmp"), Path("/var/tmp"))):
        raise ValueError("external output directory must be under the system temporary directory")
    path.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="bench-review-", dir=path))


def _advisor_answer(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    heading = "## Advisor Answer\n"
    if heading not in text:
        raise ValueError("runner artifact has no advisor answer")
    section = text.split(heading, 1)[1]
    opening = "`````markdown\n"
    if opening not in section or not section.rstrip().endswith("`````"):
        raise ValueError("runner artifact has no final answer fence")
    return section.split(opening, 1)[1].rstrip()[:-5].rstrip()


def run_live(provider: str, second_provider: str | None, output_dir: Path) -> dict:
    destination = _output_directory(output_dir)
    providers = [provider] + ([second_provider] if second_provider else [])
    runs, reviews = [], [[] for _ in providers]
    passed = True
    cases = review_cases()
    for case_index, case in enumerate(cases, start=1):
        repo = destination / f"case-{case_index}"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        (repo / ".gitignore").write_text(".second-opinion/\n", encoding="utf-8")
        for name, content in case["after"].items():
            (repo / name).write_text(content, encoding="utf-8")
        task = repo / "task.txt"
        prompt = repo / "prompt.txt"
        task.write_text(f"Review benchmark case {case_index}", encoding="utf-8")
        prompt.write_text(
            "Review this self-contained patch and supplied connected code. Return numbered findings "
            "with Critical, Important or Minor severity, concrete failure scenarios and file evidence. "
            "Inspect lower layers, silent fallbacks and deletion callers. Do not execute tests. "
            "End with Not checked: naming gaps or none.\n\nContract:\n" + case["context"]
            + "\n\nPatch:\n" + case["diff"] + "\n\nComplete post-change files:\n"
            + "\n".join(f"{name}:\n{content}" for name, content in case["after"].items()), encoding="utf-8")
        for index, selected in enumerate(providers):
            command = [sys.executable, str(RUNNER_PATH), "--mode", "code-review", "--provider", selected,
                       "--repo-root", str(repo), "--task-file", str(task), "--prompt-file", str(prompt),
                       "--timeout-seconds", "540"]
            started = time.perf_counter()
            payload, review, exit_status = {}, "", None
            error = None
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=570)
                exit_status = result.returncode
                if not result.stdout.strip():
                    raise ValueError(f"runner produced no JSON (exit {exit_status})")
                payload = json.loads(result.stdout)
                if not isinstance(payload, dict):
                    payload = {}
                    raise ValueError("runner JSON must be an object")
                if payload.get("artifact"):
                    artifact = Path(payload["artifact"]).resolve()
                    if not artifact.is_relative_to(repo / ".second-opinion"):
                        raise ValueError("runner artifact must be inside the case artifact directory")
                    review = _advisor_answer(artifact)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                error = str(exc)
            elapsed = time.perf_counter() - started
            ok = error is None and exit_status == 0 and payload.get("status") == "ok" and bool(review)
            passed = passed and ok and parse_review(review)["not_checked_present"]
            reviews[index].append(review if ok else "")
            status = payload.get("status", "failed")
            if error or (status == "ok" and not ok):
                status = "failed"
            runs.append({"case": case["name"], "provider": selected,
                         "status": status,
                         "wall_seconds": round(elapsed, 6), "metrics": payload.get("metrics", {}),
                         "artifact": payload.get("artifact"), "exit_status": exit_status,
                         "error": error or payload.get("error")})
    comparisons = [_summary(f"reviewer {i + 1}: {p}", [score_case(c, t) for c, t in zip(cases, texts)])
                   for i, (p, texts) in enumerate(zip(providers, reviews))]
    if len(providers) == 2:
        comparisons.append(_summary("two reviewer union", [aggregate_reviews(c, [a, b]) for c, a, b in zip(cases, *reviews)]))
    report = {"mode": "live", "scope": "Same contract and corpus for each provider; failed runs are incomplete evidence.",
              "comparisons": comparisons, "runs": runs, "passed": passed, "output_dir": str(destination)}
    (destination / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (destination / "report.md").write_text(render_markdown(report), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--provider", choices=PROVIDERS)
    parser.add_argument("--second-provider", choices=PROVIDERS)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args(argv)
    if args.live and (not args.provider or not args.output_dir):
        parser.error("live mode requires --provider and --output-dir")
    if not args.live and (args.provider or args.second_provider or args.output_dir):
        parser.error("provider and output options require --live")
    try:
        report = run_live(args.provider, args.second_provider, args.output_dir) if args.live else run_offline_selftest()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"passed": False, "error": str(exc)}) if args.json else f"Benchmark failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_markdown(report), end="\n" if args.json else "")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
