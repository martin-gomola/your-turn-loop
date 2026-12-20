from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/check_install.py"
SPEC = importlib.util.spec_from_file_location("check_install", SCRIPT)
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)


class CheckInstallTest(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name).resolve()
        self.catalog = self.root / "catalog.json"
        self.catalog.write_text(json.dumps({"skills": [{"id": "example", "version": "1.2.3"}]}))

    def skill(self, directory, name="example", version="1.2.3"):
        directory.mkdir(parents=True, exist_ok=True)
        text = f"---\nname: {name}\ndescription: A skill.\nmetadata:\n  version: '{version}'\n---\n# Skill\n"
        (directory / "SKILL.md").write_text(text)
        return directory

    def report(self, roots):
        return checker.check_install(roots, self.catalog)

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", "-S", str(SCRIPT), "--catalog", str(self.catalog), *args],
                              capture_output=True, text=True, timeout=10)

    def snapshot(self):
        entries = {}
        for directory, dirs, files in os.walk(self.root, followlinks=False):
            for name in dirs + files:
                path = Path(directory) / name
                stat = path.lstat()
                contents = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
                entries[str(path.relative_to(self.root))] = (stat.st_mode, stat.st_mtime_ns, contents)
        return entries

    def test_frontmatter_scalars_comments_and_boundaries(self):
        examples = [
            ("---\nname: example # comment\nmetadata:\n  version: 1.2.3 # current\n---\n", "example", "1.2.3"),
            ('\ufeff---\r\nname: "example"\r\nmetadata:\r\n    version: "1.2.3" # comment\r\n---\r\n', "example", "1.2.3"),
            ("---\nname: 'it''s-a-skill'\nmetadata: {version: '1.2.3', owner: team}\n---\n", "it's-a-skill", "1.2.3"),
            ('---\nname: example\nmetadata: {"version": "1.2.3"}\n...\n', "example", "1.2.3"),
            ("---\nname: example\nversion: wrong\nmetadata:\n  owner:\n    version: wrong\n  version: 1.2.3\nother:\n  version: wrong\n---\nmetadata:\n  version: wrong\n", "example", "1.2.3"),
            ("---\nname: example\ndescription: |\n  metadata:\n    version: wrong\nmetadata:\n  owner: team\n---\n", "example", None),
            ("---\nname: example\nmetadata:\n  owner:\n    version: wrong\n---\n", "example", None),
            ("name: example\nmetadata:\n  version: 1.2.3\n", None, None),
            ("---\nname: example\nmetadata:\n  version: 1.2.3\n", None, None),
        ]
        for text, name, version in examples:
            with self.subTest(text=text):
                self.assertEqual(checker.parse_frontmatter(text), {"name": name, "version": version})

    def test_symlink_aliases_are_one_install_with_all_references(self):
        agents = self.root / "agents"
        target = self.skill(agents / "example")
        claude = self.root / "claude"
        claude.mkdir()
        (claude / "example").symlink_to(target, target_is_directory=True)
        (agents / "alias").symlink_to(target, target_is_directory=True)
        roots = {"agents": agents, "claude": claude}
        report = self.report(roots)
        self.assertEqual(report["duplicates"], [])
        self.assertEqual(report["version_mismatches"], [])
        self.assertEqual(len(report["installs"]), 1)
        install = report["installs"][0]
        self.assertEqual(install["canonical_path"], str(target.resolve()))
        self.assertEqual(install["root_labels"], ["agents", "claude"])
        self.assertEqual({ref["path"] for ref in install["references"]},
                         {str(target), str(agents / "alias"), str(claude / "example")})
        self.assertEqual(report, self.report(dict(reversed(list(roots.items())))))

    def test_duplicates_across_and_within_roots_include_provenance(self):
        first = self.skill(self.root / "agents" / "one")
        second = self.skill(self.root / "agents" / "nested" / "two")
        third = self.skill(self.root / "codex" / "three")
        report = self.report({"agents": self.root / "agents", "codex": self.root / "codex"})
        self.assertEqual(len(report["installs"]), 3)
        self.assertEqual(len(report["duplicates"]), 1)
        duplicate = report["duplicates"][0]
        self.assertEqual(duplicate["name"], "example")
        self.assertEqual({install["canonical_path"] for install in duplicate["installs"]},
                         {str(path) for path in (first, second, third)})
        self.assertEqual({install["root_label"] for install in duplicate["installs"]}, {"agents", "codex"})
        for install in duplicate["installs"]:
            self.assertEqual(install["path"], install["canonical_path"])
            self.assertEqual(install["version"], "1.2.3")
        self.assertFalse(report["version_mismatches"])

    def test_version_mismatch_is_once_per_canonical_install_and_unknown_skills_are_listed(self):
        target = self.skill(self.root / "agents" / "example", version="1.0.0")
        self.skill(self.root / "agents" / "third-party", name="third-party", version="0.0.1")
        alias = self.root / "claude"
        alias.symlink_to(target.parent, target_is_directory=True)
        report = self.report({"agents": target.parent, "claude": alias})
        self.assertFalse(report["duplicates"])
        self.assertEqual(len(report["installs"]), 2)
        self.assertEqual(len(report["version_mismatches"]), 1)
        mismatch = report["version_mismatches"][0]
        self.assertEqual(mismatch["name"], "example")
        self.assertEqual(mismatch["version"], "1.0.0")
        self.assertEqual(mismatch["catalog_version"], "1.2.3")
        self.assertEqual(mismatch["root_labels"], ["agents", "claude"])

    def test_missing_metadata_is_visible_and_known_missing_version_is_a_mismatch(self):
        directory = self.skill(self.root / "skills" / "example")
        (directory / "SKILL.md").write_text("# No frontmatter\n")
        report = self.report({"custom": directory.parent})
        self.assertEqual(report["installs"][0]["name"], "example")
        self.assertIsNone(report["installs"][0]["version"])
        self.assertEqual(len(report["version_mismatches"]), 1)

    def test_recursive_scan_skips_git_missing_roots_broken_links_and_cycles(self):
        root = self.root / "skills"
        target = self.skill(root / "nested" / "example")
        self.skill(root / ".git" / "hidden", name="hidden")
        (root / "git-alias").symlink_to(root / ".git", target_is_directory=True)
        (target / "back").symlink_to(root, target_is_directory=True)
        (root / "cycle").symlink_to(root, target_is_directory=True)
        (root / "broken").symlink_to(self.root / "missing", target_is_directory=True)
        (root / "self-loop").symlink_to(root / "self-loop", target_is_directory=True)
        report = self.report({"custom": root, "missing": self.root / "missing"})
        self.assertEqual(len(report["installs"]), 1)
        self.assertEqual(report["installs"][0]["canonical_path"], str(target))
        self.assertFalse(report["duplicates"])

    def test_scan_stops_at_skill_directory_before_vendored_templates_or_links(self):
        root = self.root / "skills"
        target = self.skill(root / "example")
        self.skill(target / "vendor" / "example", version="0.0.1")
        self.skill(target / "templates" / "template", name="template")
        external = self.skill(self.root / "external" / "other", name="other")
        (target / "linked").symlink_to(external.parent, target_is_directory=True)
        original_iterdir = Path.iterdir

        def guarded_iterdir(directory):
            self.assertNotEqual(directory, target, "must not descend into an installed skill")
            return original_iterdir(directory)

        before = self.snapshot()
        with patch.object(Path, "iterdir", guarded_iterdir):
            report = self.report({"custom": root})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(report["installs"]), 1)
        self.assertEqual(report["installs"][0]["canonical_path"], str(target))
        self.assertFalse(report["duplicates"])
        self.assertFalse(report["version_mismatches"])

    def test_default_and_project_roots(self):
        home, project = self.root / "home", self.root / "project"
        for agent in checker.AGENTS:
            self.skill(home / f".{agent}/skills/example")
            self.skill(project / f".{agent}/skills/example")
        with patch.object(checker.Path, "home", return_value=home), patch("sys.stdout", new_callable=io.StringIO) as out:
            code = checker.main(["--project", str(project), "--catalog", str(self.catalog), "--json"])
        self.assertEqual(code, 1)
        report = json.loads(out.getvalue())
        self.assertEqual(len(report["installs"]), 8)
        labels = {label for install in report["installs"] for label in install["root_labels"]}
        self.assertEqual(labels, set(checker.AGENTS) | {f"project:{agent}" for agent in checker.AGENTS})

    def test_scan_dir_overrides_global_defaults_and_allows_project_roots(self):
        home, project = self.root / "home", self.root / "project"
        self.skill(home / ".agents/skills/ignored", name="ignored")
        self.skill(self.root / "custom" / "example")
        self.skill(project / ".codex/skills/project-only", name="project-only")
        with patch.object(checker.Path, "home", return_value=home), patch("sys.stdout", new_callable=io.StringIO) as out:
            code = checker.main(["--scan-dir", f"custom={self.root / 'custom'}", "--project", str(project),
                                 "--catalog", str(self.catalog), "--json"])
        self.assertEqual(code, 0)
        self.assertEqual({i["name"] for i in json.loads(out.getvalue())["installs"]}, {"example", "project-only"})

    def test_cli_json_markdown_exit_codes_and_read_only(self):
        target = self.skill(self.root / "agents" / "example")
        alias = self.root / "claude"
        alias.symlink_to(target.parent, target_is_directory=True)
        arguments = ["--scan-dir", f"agents={target.parent}", "--scan-dir", f"claude={alias}"]
        before = self.snapshot()
        for json_output in (False, True):
            result = self.cli(*arguments, *(["--json"] if json_output else []))
            self.assertEqual(result.returncode, 0, result.stderr)
            if json_output:
                self.assertEqual(len(json.loads(result.stdout)["installs"]), 1)
            else:
                self.assertIn("Read-only scan", result.stdout)
                self.assertIn("## Duplicates\n\nNone.", result.stdout)
                self.assertIn("roots: agents, claude", result.stdout)
        self.assertEqual(self.snapshot(), before)
        other = self.skill(target.parent / "second-copy")
        result = self.cli(*arguments, "--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(len(json.loads(result.stdout)["duplicates"]), 1)
        # A mismatched version alone must also fail the check.
        (other / "SKILL.md").unlink()
        self.skill(target, version="0.1.0")
        result = self.cli(*arguments, "--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertFalse(report["duplicates"])
        self.assertEqual(report["version_mismatches"][0]["version"], "0.1.0")
        markdown = checker.render_markdown(report)
        self.assertIn("catalog 1.2.3", markdown)
        self.assertIn(str(target), markdown)

    def test_empty_scan_and_invalid_cli_or_catalog_exit_codes(self):
        result = self.cli("--scan-dir", f"empty={self.root / 'missing'}", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"duplicates": [], "version_mismatches": [], "installs": []})
        for value in ("no-equals", "=path", "label="):
            result = self.cli("--scan-dir", value)
            self.assertEqual(result.returncode, 2)
            self.assertIn("<label>=<path>", result.stderr)
        for contents in ("not json", "[]", '{"skills": [{}]}'):
            self.catalog.write_text(contents)
            result = self.cli("--scan-dir", f"empty={self.root / 'missing'}", "--json")
            self.assertEqual(result.returncode, 2)
            self.assertIn("error", json.loads(result.stderr))
        result = self.cli("--catalog", str(self.root / "absent.json"), "--json")
        self.assertEqual(result.returncode, 2)
        self.assertIn("error", json.loads(result.stderr))


if __name__ == "__main__":
    unittest.main()
