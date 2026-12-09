import importlib.util
import json
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("bench_delegate", ROOT / "scripts" / "bench_delegate.py")
assert SPEC and SPEC.loader
bench_delegate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench_delegate)


class BenchDelegateTests(unittest.TestCase):
    def test_offline_answer_key_benchmark_passes_with_full_recall_and_reduction(self):
        report = bench_delegate.run_benchmark()
        self.assertTrue(report["passed"])
        distiller = report["distiller"]
        self.assertGreater(distiller["aggregate_byte_reduction_pct"], 50.0)
        for row in distiller["cases"]:
            self.assertEqual(row["answer_key_hits"], row["answer_key_total"])
            self.assertTrue(row["pointers_valid"])
            self.assertLess(row["excerpt_bytes"], row["raw_bytes"])
        loops = report["loops"]
        self.assertEqual(loops["exact_matches"], loops["total_cases"])

    def test_markdown_and_json_rendering(self):
        report = bench_delegate.run_benchmark()
        md = bench_delegate.render_markdown(report)
        self.assertIn("Check-log distiller vs raw check.log", md)
        self.assertIn("events.jsonl loop telemetry", md)
        parsed = json.loads(json.dumps(report))
        self.assertTrue(parsed["passed"])


if __name__ == "__main__":
    unittest.main()
