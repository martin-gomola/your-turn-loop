#!/usr/bin/env python3
"""Offline deterministic benchmark + answer key for delegate-code cold-boundary tools.

Measures only directly recorded metrics (bytes, lines, answer-key recall, exact pointer
validity, loop precision/recall, and wall milliseconds). Never estimates dollar costs.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "skills" / "delegate-code" / "scripts" / "run_worker.py"
POINTER = re.compile(r"^\[(\d+) lines omitted; read (.+):L(\d+)-L(\d+)\]$")


def _load_runner():
    spec = importlib.util.spec_from_file_location("bench_delegate_run_worker", RUNNER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _log_cases() -> list[dict[str, object]]:
    """Deterministic build/test failure corpus paired with explicit answer keys."""
    return [
        {
            "name": "pytest-failure",
            "raw": (
                "============================= test session starts ==============================\n"
                + "".join(f"tests/test_mod_{i:03d}.py::test_case PASSED\n" for i in range(200))
                + "=================================== FAILURES ===================================\n"
                + "_________________________________ test_parse __________________________________\n"
                + "    def test_parse():\n"
                + ">       assert parse('x') == 2\n"
                + "E       assert 1 == 2\n\n"
                + "tests/test_parse.py:12: AssertionError\n"
                + "=========================== short test summary info ============================\n"
                + "FAILED tests/test_parse.py::test_parse - assert 1 == 2\n"
                + "========================= 1 failed, 200 passed in 2.31s =========================\n"
            ).encode(),
            "answer_key": [
                "test_parse",
                "E       assert 1 == 2",
                "tests/test_parse.py:12: AssertionError",
                "FAILED tests/test_parse.py::test_parse",
                "1 failed, 200 passed",
            ],
        },
        {
            "name": "jest-failure",
            "raw": (
                "".join(f"PASS src/components/mod_{i:03d}/index.test.js (0.{i:03d} s)\n" for i in range(180))
                + "FAIL src/parse.test.js\n"
                + "  ● parse › handles empty input\n\n"
                + "    expect(received).toBe(expected) // Object.is equality\n\n"
                + "    Expected: 2\n"
                + "    Received: 1\n\n"
                + "      at Object.<anonymous> (src/parse.test.js:5:23)\n\n"
                + "Tests:       1 failed, 180 passed, 181 total\n"
            ).encode(),
            "answer_key": [
                "FAIL src/parse.test.js",
                "Expected: 2",
                "Received: 1",
                "src/parse.test.js:5:23",
                "1 failed, 180 passed",
            ],
        },
        {
            "name": "cargo-compile-and-test",
            "raw": (
                "".join(f"   Compiling crate_{i:03d} v0.1.{i} (registry index)\n" for i in range(150))
                + "error[E0308]: mismatched types\n"
                + " --> src/main.rs:4:18\n"
                + "  |\n"
                + '4 |     let x: u32 = "a";\n'
                + "  |                  ^^^ expected `u32`, found `&str`\n\n"
                + 'error: could not compile `app` (bin "app") due to 1 previous error\n'
                + "".join(f"test integration::mod_{i:03d}::case ... ok\n" for i in range(100))
                + "---- tests::adds stdout ----\n"
                + "thread 'tests::adds' panicked at src/lib.rs:10:5:\n"
                + "test result: FAILED. 100 passed; 1 failed; 0 ignored\n"
            ).encode(),
            "answer_key": [
                "error[E0308]: mismatched types",
                "--> src/main.rs:4:18",
                "panicked at src/lib.rs:10:5",
                "test result: FAILED.",
            ],
        },
        {
            "name": "tsc-type-error",
            "raw": (
                "".join(f"[{i:03d}] Checking src/widgets/w_{i:03d}.tsx\n" for i in range(180))
                + "src/app.ts(12,5): error TS2322: Type 'string' is not assignable to type 'number'.\n"
                + "Found 1 error in src/app.ts:12\n"
            ).encode(),
            "answer_key": [
                "src/app.ts(12,5): error TS2322",
                "Found 1 error in src/app.ts:12",
            ],
        },
        {
            "name": "python-chained-traceback",
            "raw": (
                "".join(f"collecting fixture_{i:03d} ok\n" for i in range(150))
                + "Traceback (most recent call last):\n"
                + '  File "app.py", line 3, in load\n'
                + "    return int(value)\n"
                + "ValueError: invalid literal for int() with base 10: 'x'\n\n"
                + "During handling of the above exception, another exception occurred:\n\n"
                + "Traceback (most recent call last):\n"
                + '  File "app.py", line 9, in main\n'
                + '    load("x")\n'
                + "RuntimeError: config is broken\n"
                + "".join(f"teardown fixture_{i:03d} ok\n" for i in range(60))
            ).encode(),
            "answer_key": [
                'File "app.py", line 3, in load',
                "ValueError: invalid literal",
                "During handling of the above exception",
                'File "app.py", line 9, in main',
                "RuntimeError: config is broken",
            ],
        },
        {
            "name": "ansi-spinner-link-error",
            "raw": (
                b"".join(b"\x1b[2mstep %03d\x1b[0m ok\r\n" % i for i in range(200))
                + b"fetch 10%\rfetch 50%\rfetch 100%\r\n"
                + b"\x1b[1;31mERROR\x1b[0m: link failed\r\n"
            ),
            "answer_key": ["fetch 100%", "ERROR: link failed"],
        },
        {
            "name": "warning-storm-plus-failure",
            "raw": (
                "".join(f"setup step {i:03d} done\n" for i in range(150))
                + "src/a.py:10: DeprecationWarning: legacy API\n" * 100
                + "ERROR: integration suite failed\n"
                + "".join(f"cleanup step {i:03d} done\n" for i in range(50))
            ).encode(),
            "answer_key": [
                "DeprecationWarning: legacy API",
                "ERROR: integration suite failed",
            ],
        },
        {
            "name": "timeout-no-error-keywords",
            "raw": "".join(f"processing batch {i:04d} of 9999 rows\n" for i in range(300)).encode(),
            "answer_key": [
                "processing batch 0000 of 9999 rows",
                "processing batch 0299 of 9999 rows",
            ],
        },
    ]


def _verify_pointers(rw, excerpt: str, log_path: Path) -> bool:
    raw = log_path.read_bytes()
    original = rw.normalize_log(raw.decode("utf-8", errors="replace"))
    cursor = 0
    for line in excerpt.split("\n"):
        match = POINTER.match(line)
        if match:
            count, path, first, last = int(match[1]), match[2], int(match[3]), int(match[4])
            if path != str(log_path) or first != cursor + 1 or last - first + 1 != count:
                return False
            cursor = last
        else:
            if cursor >= len(original):
                return False
            if line != original[cursor] and not (
                line.endswith(" [...]") and original[cursor].startswith(line[:-6])
            ):
                return False
            cursor += 1
    return cursor == len(original) and len(excerpt.split("\n")) <= 100 and len(excerpt) <= 8000


def _write_claude_events(path: Path, calls: list[tuple[str, str, dict]]) -> Path:
    lines = [
        json.dumps({"type": "assistant", "message": {"id": f"m{i}", "content": [{"type": "tool_use", "id": cid, "name": name, "input": inp}]}})
        for i, (cid, name, inp) in enumerate(calls)
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_codex_events(path: Path, items: list[dict]) -> Path:
    lines = [json.dumps({"type": "item.completed", "item": item}) for item in items]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _loop_cases(tmp: Path) -> list[dict[str, object]]:
    """Deterministic Codex/Claude events.jsonl fixtures + exact loop answer keys."""
    return [
        {
            "name": "claude-repeat-fail",
            "worker": "claude",
            "path": _write_claude_events(tmp / "c1.jsonl", [(f"t{i}", "Bash", {"command": "pytest -q"}) for i in range(4)]),
            "expected": [{"tool": "Bash", "sample": "pytest -q", "count": 4}],
        },
        {
            "name": "codex-paginated-refetch",
            "worker": "codex",
            "path": _write_codex_events(
                tmp / "c2.jsonl",
                [{"type": "command_execution", "command": f"cat build.log | head -n {n}"} for n in (40, 80, 120)],
            ),
            "expected": [{"tool": "command", "sample": "cat build.log | head -n 40", "count": 3}],
        },
        {
            "name": "claude-replayed-id-and-loop",
            "worker": "claude",
            "path": _write_claude_events(
                tmp / "c3.jsonl",
                [("dup", "Bash", {"command": "make test"})] * 3
                + [("t2", "Bash", {"command": "make test"}), ("t3", "Bash", {"command": "make test"})],
            ),
            "expected": [{"tool": "Bash", "sample": "make test", "count": 3}],
        },
        {
            "name": "claude-post-edit-loop",
            "worker": "claude",
            "path": _write_claude_events(
                tmp / "c4.jsonl",
                [("h0", "Bash", {"command": "head -n 10 out.log"}), ("e1", "Edit", {"file_path": "a.py"})]
                + [(f"h{i}", "Bash", {"command": "head -n 50 out.log"}) for i in range(1, 4)],
            ),
            "expected": [{"tool": "Bash", "sample": "head -n 50 out.log", "count": 3}],
        },
        {
            "name": "control-claude-edit-test-fix",
            "worker": "claude",
            "path": _write_claude_events(
                tmp / "c5.jsonl",
                [
                    ("r1", "Bash", {"command": "pytest -q"}),
                    ("r2", "Bash", {"command": "pytest -q"}),
                    ("e1", "Edit", {"file_path": "src/a.py"}),
                    ("r3", "Bash", {"command": "pytest -q"}),
                    ("r4", "Bash", {"command": "pytest -q"}),
                    ("e2", "Write", {"file_path": "src/b.py"}),
                    ("r5", "Bash", {"command": "pytest -q"}),
                ],
            ),
            "expected": [],
        },
        {
            "name": "control-codex-file-change-cycle",
            "worker": "codex",
            "path": _write_codex_events(
                tmp / "c6.jsonl",
                [
                    {"type": "command_execution", "command": "cargo test"},
                    {"type": "command_execution", "command": "cargo test"},
                    {"type": "file_change", "changes": [{"path": "src/lib.rs"}]},
                    {"type": "command_execution", "command": "cargo test"},
                    {"type": "command_execution", "command": "cargo test"},
                ],
            ),
            "expected": [],
        },
        {
            "name": "control-distinct-searches-and-reads",
            "worker": "claude",
            "path": _write_claude_events(
                tmp / "c7.jsonl",
                [
                    ("g1", "Grep", {"pattern": "foo", "path": "src"}),
                    ("g2", "Grep", {"pattern": "foo", "path": "tests"}),
                    ("g3", "Grep", {"pattern": "bar", "path": "src"}),
                    ("r1", "Read", {"file_path": "a.py"}),
                    ("r2", "Read", {"file_path": "b.py"}),
                    ("r3", "Read", {"file_path": "c.py"}),
                ],
            ),
            "expected": [],
        },
        {
            "name": "control-numeric-path-segments",
            "worker": "claude",
            "path": _write_claude_events(
                tmp / "c8.jsonl",
                [(f"p{n}", "Bash", {"command": f"cat fixtures/{n}/input"}) for n in (10, 20, 30)],
            ),
            "expected": [],
        },
    ]


def run_benchmark() -> dict[str, object]:
    rw = _load_runner()
    distill_rows: list[dict[str, object]] = []
    loop_rows: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="bench-delegate.") as scratch:
        tmp = Path(scratch)
        for case in _log_cases():
            log_path = tmp / f"{case['name']}.log"
            raw: bytes = case["raw"]  # type: ignore[assignment]
            log_path.write_bytes(raw)
            started = time.perf_counter()
            excerpt = rw.distill_log(raw.decode("utf-8", errors="replace"), str(log_path))
            elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            answer_key: list[str] = case["answer_key"]  # type: ignore[assignment]
            hits = sum(1 for needle in answer_key if needle in excerpt)
            excerpt_bytes = len(excerpt.encode("utf-8"))
            raw_bytes = len(raw)
            distill_rows.append(
                {
                    "name": case["name"],
                    "raw_bytes": raw_bytes,
                    "excerpt_bytes": excerpt_bytes,
                    "byte_reduction_pct": round((1 - excerpt_bytes / raw_bytes) * 100, 1),
                    "raw_lines": raw.count(b"\n"),
                    "excerpt_lines": len(excerpt.split("\n")),
                    "answer_key_hits": hits,
                    "answer_key_total": len(answer_key),
                    "pointers_valid": _verify_pointers(rw, excerpt, log_path),
                    "elapsed_ms": elapsed_ms,
                }
            )
        for case in _loop_cases(tmp):
            loops: list[dict[str, object]] = []
            started = time.perf_counter()
            rw.stream_progress(case["worker"], case["path"], loops)
            elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            expected: list[dict[str, object]] = case["expected"]  # type: ignore[assignment]
            loop_rows.append(
                {
                    "name": case["name"],
                    "expected_count": len(expected),
                    "observed_count": len(loops),
                    "exact_match": loops == expected,
                    "elapsed_ms": elapsed_ms,
                }
            )
    total_raw = sum(int(r["raw_bytes"]) for r in distill_rows)
    total_excerpt = sum(int(r["excerpt_bytes"]) for r in distill_rows)
    passed = all(
        r["answer_key_hits"] == r["answer_key_total"] and r["pointers_valid"] for r in distill_rows
    ) and all(r["exact_match"] for r in loop_rows)
    return {
        "passed": passed,
        "distiller": {
            "cases": distill_rows,
            "total_raw_bytes": total_raw,
            "total_excerpt_bytes": total_excerpt,
            "aggregate_byte_reduction_pct": round((1 - total_excerpt / total_raw) * 100, 1),
        },
        "loops": {
            "cases": loop_rows,
            "exact_matches": sum(1 for r in loop_rows if r["exact_match"]),
            "total_cases": len(loop_rows),
        },
    }


def render_markdown(report: dict[str, object]) -> str:
    distiller = report["distiller"]
    loops = report["loops"]
    lines = [
        "# Offline delegate-code benchmark (recorded bytes, recall, pointers, loops)",
        "",
        "## Check-log distiller vs raw check.log",
        "",
        "| Case | Raw bytes | Excerpt bytes | Reduction | Answer key | Pointers | Time (ms) |",
        "| --- | ---: | ---: | ---: | --- | --- | ---: |",
    ]
    for row in distiller["cases"]:
        lines.append(
            f"| `{row['name']}` | {row['raw_bytes']} | {row['excerpt_bytes']} | "
            f"{row['byte_reduction_pct']}% | {row['answer_key_hits']}/{row['answer_key_total']} | "
            f"{'ok' if row['pointers_valid'] else 'FAIL'} | {row['elapsed_ms']} |"
        )
    lines.extend(
        [
            f"| **Total** | **{distiller['total_raw_bytes']}** | **{distiller['total_excerpt_bytes']}** | "
            f"**{distiller['aggregate_byte_reduction_pct']}%** | - | - | - |",
            "",
            "## events.jsonl loop telemetry",
            "",
            "| Case | Expected | Observed | Match | Time (ms) |",
            "| --- | ---: | ---: | --- | ---: |",
        ]
    )
    for row in loops["cases"]:
        lines.append(
            f"| `{row['name']}` | {row['expected_count']} | {row['observed_count']} | "
            f"{'ok' if row['exact_match'] else 'FAIL'} | {row['elapsed_ms']} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args(argv)
    report = run_benchmark()
    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(render_markdown(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
