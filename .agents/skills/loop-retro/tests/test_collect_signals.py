from __future__ import annotations

import importlib.util
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "collect_signals.py"
SPEC = importlib.util.spec_from_file_location("collect_signals", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MOD)


class CollectSignalsTests(unittest.TestCase):
    def test_collects_delegation_reviews_and_permission_denials(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            task = root / "task"
            (repo / ".delegate-code" / "feat.review").mkdir(parents=True)
            (repo / ".second-opinion").mkdir(parents=True)
            task.mkdir()

            (repo / ".delegate-code" / "feat.run").write_text(
                f"worker=claude\naccess=restricted\nstatus=timeout\ntimeout_seconds=900\nresumes=0\ntimeout_resumes=1\ntask={task}\n",
                encoding="utf-8",
            )
            (repo / ".delegate-code" / "feat.review" / "manifest.json").write_text(
                json.dumps({
                    "out_of_scope_files": [],
                    "touched_check_files": ["tests/test_a.py"],
                    "delta_author": "caller",
                }),
                encoding="utf-8",
            )
            (repo / ".second-opinion" / "second-opinion-codex-review-20261222T100000Z.md").write_text(
                "Provider: `codex`\nStatus: `ok`\nAttempts: `1`\nFinal exit status: `0`\nWall seconds: `61.3`\nTurns: `1`\nTokens: `453343`\n",
                encoding="utf-8",
            )
            (task / "result.json").write_text(
                json.dumps({
                    "is_error": False,
                    "subtype": "success",
                    "stop_reason": "end_turn",
                    "num_turns": 12,
                    "permission_denials": [
                        {"tool_name": "Read", "tool_input": {"file_path": "/tmp/x/brief.md"}},
                        {"tool_name": "Bash", "tool_input": {"command": "cat brief.md"}},
                        {"tool_name": "Bash", "tool_input": {"command": "sed -n 1p a.py"}},
                    ],
                }),
                encoding="utf-8",
            )
            (task / "events.jsonl").write_text("{}\n{}\n", encoding="utf-8")

            report = MOD.collect(repo, [], limit_reviews=5)
            self.assertEqual(len(report["delegations"]), 1)
            d = report["delegations"][0]
            self.assertEqual(d["slug"], "feat")
            self.assertEqual(d["status"], "timeout")
            self.assertEqual(d["timeout_resumes"], "1")
            self.assertEqual(d["delta_author"], "caller")
            self.assertEqual(len(report["recent_reviews"]), 1)
            self.assertEqual(report["recent_reviews"][0]["wall_seconds"], 61.3)
            self.assertEqual(len(report["tasks"]), 1)
            res = report["tasks"][0]["result"]
            self.assertEqual(res["permission_denials_total"], 3)
            self.assertEqual(res["permission_denials_by_tool"], {"Bash": 2, "Read": 1})
            self.assertEqual(report["tasks"][0]["events_count"], 2)


if __name__ == "__main__":
    unittest.main()
