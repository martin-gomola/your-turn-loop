#!/usr/bin/env python3
"""Read-only skill installation inventory. Python 3.12+ standard library only."""
from __future__ import annotations

import argparse
import errno
import json
import re
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AGENTS = ("agents", "claude", "codex", "cursor")


def _scalar(value: str) -> str | None:
    value = value.strip()
    if value.startswith(("'", '"')):
        match = re.fullmatch(r"'((?:[^']|'')*)'\s*(?:#.*)?", value)
        if match:
            return match[1].replace("''", "'")
        match = re.fullmatch(r'("(?:[^"\\]|\\.)*")\s*(?:#.*)?', value)
        return json.loads(match[1]) if match else None
    value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
    return value if value and not value.startswith(("#", "|", ">", "{", "[")) else None


def parse_frontmatter(text: str) -> dict:
    """Read scalar name and metadata.version, without interpreting the rest of YAML."""
    result = {"name": None, "version": None}
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return result
    end = next((i for i in range(1, len(lines)) if lines[i].strip() in ("---", "...")), None)
    if end is None:
        return result
    metadata = False
    child_indent = None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        top = re.match(r"^([\w-]+):\s*(.*)$", line)
        if top:
            metadata = top[1] == "metadata"
            child_indent = None
            if top[1] == "name":
                result["name"] = _scalar(top[2])
            if metadata:
                inline = re.search(r'''(?:\{|,)\s*(?:version|'version'|"version")\s*:\s*("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^,}]+)''', top[2])
                if inline:
                    result["version"] = _scalar(inline[1])
        elif metadata:
            child = re.match(r"^( +)([\w-]+):\s*(.*)$", line)
            if child:
                if child_indent is None:
                    child_indent = len(child[1])
                if len(child[1]) == child_indent and child[2] == "version":
                    result["version"] = _scalar(child[3])
    return result


def skill_directories(root: Path):
    """Follow directory aliases, pruning ancestor cycles while preserving references."""
    if not root.exists():
        return
    if not root.is_dir():
        raise ValueError(f"scan root is not a directory: {root}")
    pending = [(root, frozenset())]
    while pending:
        directory, ancestors = pending.pop()
        try:
            canonical = directory.resolve()
        except RuntimeError:  # Python 3.12 reports symlink loops this way.
            continue
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                continue
            raise
        if canonical in ancestors or canonical.name == ".git":
            continue
        if (directory / "SKILL.md").is_file():
            yield directory, canonical
            continue
        ancestors = ancestors | {canonical}
        for child in sorted(directory.iterdir(), reverse=True):
            if child.name != ".git" and child.is_dir():
                pending.append((child, ancestors))


def check_install(roots: dict[str, Path], catalog_path: Path) -> dict:
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    if not isinstance(catalog, dict) or not isinstance(catalog.get("skills"), list):
        raise ValueError("catalog must contain a skills list")
    versions = {}
    for skill in catalog["skills"]:
        if not isinstance(skill, dict) or not all(isinstance(skill.get(key), str) for key in ("id", "version")):
            raise ValueError("catalog skills need string id and version fields")
        versions[skill["id"]] = skill["version"]
    installs = {}
    for label, root in roots.items():
        for directory, canonical in skill_directories(root.expanduser().absolute()):
            key = str(canonical)
            if key not in installs:
                metadata = parse_frontmatter((directory / "SKILL.md").read_text(encoding="utf-8"))
                installs[key] = {"name": metadata["name"] or canonical.name,
                                 "version": metadata["version"], "canonical_path": key,
                                 "root_labels": [], "references": []}
            install = installs[key]
            if label not in install["root_labels"]:
                install["root_labels"].append(label)
            reference = {"root_label": label, "path": str(directory)}
            if reference not in install["references"]:
                install["references"].append(reference)
    by_name = {}
    ordered = sorted(installs.values(), key=lambda item: (item["name"], item["canonical_path"]))
    for install in ordered:
        install["root_labels"].sort()
        install["references"].sort(key=lambda ref: (ref["root_label"], ref["path"]))
        by_name.setdefault(install["name"], []).append(install)
    duplicates = [
        {"name": name, "installs": [
            {**ref, "canonical_path": install["canonical_path"], "version": install["version"]}
            for install in group for ref in install["references"]
        ]}
        for name, group in sorted(by_name.items()) if len(group) >= 2
    ]
    mismatches = [{**install, "catalog_version": versions[install["name"]]}
                  for install in ordered
                  if install["name"] in versions and install["version"] != versions[install["name"]]]
    return {"duplicates": duplicates, "version_mismatches": mismatches, "installs": ordered}


def render_markdown(report: dict) -> str:
    lines = ["# Skill installation check", "", "Read-only scan.", "", "## Duplicates", ""]
    for duplicate in report["duplicates"]:
        lines.append(f"- {duplicate['name']}")
        for install in duplicate["installs"]:
            lines.append(f"  - {install['root_label']}: {install['path']} "
                         f"(canonical: {install['canonical_path']}, version: {install['version'] or 'unknown'})")
    if not report["duplicates"]:
        lines.append("None.")
    lines.extend(["", "## Version mismatches", ""])
    for install in report["version_mismatches"]:
        lines.append(f"- {install['name']}: installed {install['version'] or 'unknown'}, "
                     f"catalog {install['catalog_version']} at {install['canonical_path']}")
    if not report["version_mismatches"]:
        lines.append("None.")
    lines.extend(["", "## Installs", ""])
    for install in report["installs"]:
        lines.append(f"- {install['name']} {install['version'] or 'unknown'}: {install['canonical_path']} "
                     f"(roots: {', '.join(install['root_labels'])})")
    if not report["installs"]:
        lines.append("None.")
    return "\n".join(lines) + "\n"


def _scan_dir(value: str) -> tuple[str, Path]:
    label, separator, path = value.partition("=")
    if not separator or not label.strip() or not path.strip():
        raise argparse.ArgumentTypeError("scan directory must be <label>=<path>")
    return label.strip(), Path(path).expanduser()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, help="also scan this project's four agent skill roots")
    parser.add_argument("--scan-dir", action="append", type=_scan_dir, default=[], metavar="LABEL=PATH",
                        help="replace default global roots with these roots; repeat for multiple roots")
    parser.add_argument("--catalog", type=Path, default=ROOT / "site/catalog.json")
    parser.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    args = parser.parse_args(argv)
    roots = dict(args.scan_dir) if args.scan_dir else {agent: Path.home() / f".{agent}/skills" for agent in AGENTS}
    if args.project:
        roots.update({f"project:{agent}": args.project.expanduser() / f".{agent}/skills" for agent in AGENTS})
    try:
        report = check_install(roots, args.catalog.expanduser())
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}) if args.json else f"Installation check failed: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_markdown(report),
          end="\n" if args.json else "")
    return 1 if report["duplicates"] or report["version_mismatches"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
