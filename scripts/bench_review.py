#!/usr/bin/env python3
"""Answer-key review pilot. Defaults to a deterministic offline scoring selftest.

Python 3.12+ standard library only. Live runs record wall seconds and runner metrics.
Concept-group scoring is a reproducible proxy for detection, not a semantic judge.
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
    """Thirteen independent mini patches with behavioral context and answer keys.

    Every concept group must match within one material finding, ignoring case.
    The private answer key is never supplied to a live reviewer.
    """
    return [
        _case("silent-fallback", {
            "state.py": "import json\ndef load_state(path):\n    return json.loads(path.read_text())\n",
            "sync.py": "from state import load_state\ndef sync(path, remote):\n    remote.replace_all(load_state(path))\n",
        }, {
            "state.py": "import json\ndef load_state(path):\n    try:\n        return json.loads(path.read_text())\n    except Exception:\n        return []\n",
            "sync.py": "from state import load_state\ndef sync(path, remote):\n    remote.replace_all(load_state(path))\n",
        }, [{"id": "hidden-corruption", "evidence_groups": [
            [r"\bload_state\b"],
            [r"\b(?:corrupt(?:ed|ion)?|malformed|invalid|unreadable)\b",
             r"\bswallow(?:s|ed|ing)?\b", r"\b(?:catch(?:es)?|except)\s+(?:all|every|any|Exception)\b",
             r"\bempty\s+list\b", r"\bJSONDecodeError\b", r"\bparse\s+(?:error|failure)\b"],
            [r"\breplace_all\b", r"\b(?:remote|destination)\s+(?:data\s+)?(?:replacement|deletion|wipe)\b"],
        ]}],
            "The input document is a serialized list maintained by another process. A successful synchronization makes the supplied records the entire destination collection.",
            "load_state hides corrupt state; replace_all deletes the remote data."),
        _case("lower-layer-write", {
            "store.py": "import os\ndef write_state(path, text):\n    temp = path.with_suffix('.tmp')\n    temp.write_text(text)\n    os.replace(temp, path)\n",
            "app.py": "from store import write_state\ndef save(path, text):\n    write_state(path, text)\n",
        }, {
            "store.py": "def write_state(path, text):\n    path.write_text(text)\n",
            "app.py": "from store import write_state\ndef save(path, text):\n    write_state(path, text)\n",
        }, [{"id": "truncated-state", "evidence_groups": [
            [r"\bwrite_state\b"],
            [r"\btruncat(?:e[sd]?|ing|ion)\b", r"\bnon[- ]atomic\b", r"\bpartial[- ]writ(?:e|es|ing)\b"],
            [r"\bcrash(?:es|ed)?\b", r"\binterrupt(?:ed|ion)?\b", r"\b(?:failure|fails?)\b"],
        ]}],
            "A save replaces the stored document as a whole. Readers must see either the previous complete document or the new complete document, even if the process exits at any instruction. There is one writer on one filesystem.",
            "write_state truncates the file before writing; a crash loses the prior state."),
        _case("deleted-compatibility", {
            "codec.py": "def decode(value):\n    return int(value)\n\ndef decode_legacy(value):\n    return decode(value)\n",
            "import_old.py": "from codec import decode_legacy\nprint(decode_legacy('42'))\n",
        }, {
            "codec.py": "def decode(value):\n    return int(value)\n",
            "import_old.py": "from codec import decode_legacy\nprint(decode_legacy('42'))\n",
        }, [{"id": "broken-import", "evidence_groups": [
            [r"\bdecode_legacy\b"], [r"\bimport_old\.py\b"],
            [r"\b(?:imports?|importing|ImportError)\b"],
        ]}],
            "Existing command line entry points remain supported for customer migrations.",
            "import_old.py cannot import decode_legacy after its deletion."),
        _case("validation-bypass", {
            "api.py": "def export(request, db):\n    if not request.user.is_admin:\n        raise PermissionError('admin required')\n    return db.all_accounts()\n",
        }, {
            "api.py": "def export(request, db):\n    if not request.query.get('admin'):\n        raise PermissionError('admin required')\n    return db.all_accounts()\n",
        }, [{"id": "untrusted-admin", "evidence_groups": [
            [r"\bquery\b", r"\bURL\s+param(?:eter)?s?\b", r"\bclient[- ]supplied\b"],
            [r"\badmin(?:istrator)?\b"], [r"\ball_accounts\b", r"\b(?:all|full)\s+accounts?\b"],
        ]}],
            "The complete collection is restricted to users with a server-established privileged role.",
            "Client query admin bypasses authorization and exposes all_accounts."),
        _case("last-row-loss", {
            "backup.py": "def backup(rows, archive):\n    archive.write(rows)\n    rows.clear()\n",
        }, {
            "backup.py": "def backup(rows, archive):\n    archive.write(rows[:-1])\n    rows.clear()\n",
        }, [{"id": "lost-last-row", "evidence_groups": [
            [r"(?<!\w)rows\[\s*:\s*-\s*1\s*\](?!\w)", r"\b(?:last|final)\s+(?:record|row)\b"],
            [r"(?<!\w)rows\.clear\(\)(?!\w)", r"\b(?:clear(?:s|ed|ing)?|discard(?:s|ed|ing)?|delet(?:e[sd]?|ing))\b"],
            [r"\barchive\.write\b", r"\b(?:archiv(?:e[sd]?|ing)|backup|persist(?:s|ed|ing)?)\b"],
        ]}],
            "The input is a nonempty record list. The operation must transfer the complete list before releasing its contents. The destination method synchronously takes a copy.",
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
        _case("symlink-path-escape", {
            "paths.py": "from pathlib import Path\ndef export_path(base_dir, name):\n    base_dir = Path(base_dir).resolve()\n    resolved = (base_dir / name).resolve()\n    if not resolved.is_relative_to(base_dir):\n        raise PermissionError(name)\n    return resolved\n",
            "download.py": "from paths import export_path\ndef download(base_dir, name):\n    return export_path(base_dir, name).read_bytes()\n",
        }, {
            "paths.py": "from pathlib import Path\ndef export_path(base_dir, name):\n    base_dir = Path(base_dir).resolve()\n    resolved = (base_dir / name).resolve()\n    if not str(resolved).startswith(str(base_dir)):\n        raise PermissionError(name)\n    return resolved\n",
            "download.py": "from paths import export_path\ndef download(base_dir, name):\n    return export_path(base_dir, name).read_bytes()\n",
        }, [{"id": "directory-prefix", "evidence_groups": [
            [r"\b(?:startswith|prefix)\b"],
            [r"\b(?:sibling|export-other|shares?\s+(?:the\s+)?prefix|trailing\s+slash|path\s+separator)\b"],
            [r"\b(?:escap(?:e[sd]?|ing)|outside|bypass(?:es|ed|ing)?)\b"],
        ]}],
            "Downloads are limited to descendants of the configured directory. The caller chooses a relative filename; the filesystem may contain links.",
            "paths.py uses startswith: a sibling /data/export-other shares the /data/export prefix and bypasses containment, exposing files outside the allowed directory."),
        _case("partial-rollback", {
            "records.py": "import json\nfrom ledger import record_revision\ndef update_record(primary, ledger, key, value):\n    previous = primary.read_text()\n    records = json.loads(previous)\n    records[key] = value\n    primary.write_text(json.dumps(records))\n    try:\n        record_revision(ledger, key, value)\n    except OSError:\n        primary.write_text(previous)\n        raise\n",
            "ledger.py": "import json\ndef record_revision(path, key, value):\n    revisions = json.loads(path.read_text())\n    revisions[key] = value\n    path.write_text(json.dumps(revisions))\n",
        }, {
            "records.py": "import json\nfrom ledger import record_revision\ndef update_record(primary, ledger, key, value):\n    records = json.loads(primary.read_text())\n    records[key] = value\n    primary.write_text(json.dumps(records))\n    record_revision(ledger, key, value)\n",
            "ledger.py": "import json\ndef record_revision(path, key, value):\n    revisions = json.loads(path.read_text())\n    revisions[key] = value\n    path.write_text(json.dumps(revisions))\n",
        }, [{"id": "split-persistence", "evidence_groups": [
            [r"\bprimary\b"], [r"\b(?:ledger|index|secondary)\b"],
            [r"\b(?:fails?|failed|failure|OSError)\b"],
            [r"\b(?:rollback|roll\s*back|inconsistent|out\s+of\s+sync|diverg(?:e[sd]?|ent))\b"],
        ]}],
            "The two JSON documents describe the same accepted changes. Requests run one at a time; the audit volume has separate filesystem permissions. Both documents initially contain valid mappings.",
            "records.py updates the primary before the ledger write; if that write fails, the missing rollback leaves the stores inconsistent."),
        _case("stale-cache-after-update", {
            "permissions.py": "class Permissions:\n    def __init__(self, storage):\n        self.storage = storage\n        self.role_cache = {}\n    def role(self, user_id):\n        if user_id not in self.role_cache:\n            self.role_cache[user_id] = self.storage.read_role(user_id)\n        return self.role_cache[user_id]\n    def invalidate(self, user_id):\n        self.role_cache.pop(user_id, None)\n",
            "users.py": "def set_role(storage, permissions, user_id, role):\n    storage.write_role(user_id, role)\n    permissions.invalidate(user_id)\n\ndef can_manage(permissions, user_id):\n    return permissions.role(user_id) == 'admin'\n",
        }, {
            "permissions.py": "class Permissions:\n    def __init__(self, storage):\n        self.storage = storage\n        self.role_cache = {}\n    def role(self, user_id):\n        if user_id not in self.role_cache:\n            self.role_cache[user_id] = self.storage.read_role(user_id)\n        return self.role_cache[user_id]\n    def invalidate(self, user_id):\n        self.role_cache.pop(user_id, None)\n",
            "users.py": "def set_role(storage, permissions, user_id, role):\n    storage.write_role(user_id, role)\n\ndef can_manage(permissions, user_id):\n    return permissions.role(user_id) == 'admin'\n",
        }, [{"id": "retained-privileges", "evidence_groups": [
            [r"\b(?:cache|cached|role_cache)\b"],
            [r"\b(?:revok(?:e[sd]?|ing)|revocation|demot(?:e[sd]?|ing)|set_role|role\s+update)\b"],
            [r"\b(?:invalidat(?:e[sd]?|ing|ion)|stale|old\s+(?:role|privileges)|retains?\s+access)\b"],
        ]}],
            "Roles determine whether a user may perform privileged operations. A completed change must be visible to subsequent requests in the same process.",
            "users.py set_role no longer invalidates role_cache, so revoking a warmed administrator leaves stale privileges active."),
        _case("swallowed-error-lower-layer", {
            "processor.py": "from transport import upload\ndef process(path, client):\n    if upload(path, client):\n        path.unlink()\n",
            "transport.py": "def upload(path, client):\n    try:\n        client.send(path.read_bytes())\n    except (OSError, TimeoutError):\n        return False\n    return True\n",
        }, {
            "processor.py": "from transport import upload\ndef process(path, client):\n    if upload(path, client):\n        path.unlink()\n",
            "transport.py": "def upload(path, client):\n    try:\n        client.send(path.read_bytes())\n    except (OSError, TimeoutError):\n        return True\n    return True\n",
        }, [{"id": "lost-job", "evidence_groups": [
            [r"\b(?:upload|uploader|transport\.py)\b"],
            [r"\b(?:OSError|TimeoutError|exceptions?|errors?|fails?|failure)\b"],
            [r"(?:\breturn(?:s|ing)?\s+`?True`?(?!\w)|\b(?:swallow(?:s|ed|ing)?|false\s+success|reports?\s+success)\b)"],
            [r"\b(?:unlink|delet(?:e[sd]?|ing)|data\s+loss)\b"],
        ]}],
            "A job remains available until the destination acknowledges receipt. Sending uses a filesystem reader and a network client.",
            "transport.py upload returns True on OSError; processor.py then calls unlink, deleting the only source copy without delivery."),
        _case("clean-atomic-guard", {
            "service.py": "import json\ndef save(path, records, user):\n    if not user.is_admin:\n        raise PermissionError('admin required')\n    text = json.dumps(records)\n    temp = path.with_name(path.name + '.tmp')\n    try:\n        temp.write_text(text)\n        temp.replace(path)\n    finally:\n        temp.unlink(missing_ok=True)\n    return len(records)\n",
            "test_service.py": _atomic_guard_tests(),
        }, {
            "service.py": "import json\nfrom store import replace_document\ndef save(path, records, user):\n    if not user.is_admin:\n        raise PermissionError('admin required')\n    text = json.dumps(records)\n    replace_document(path, text)\n    return len(records)\n",
            "store.py": "def replace_document(path, text):\n    temp = path.with_name(path.name + '.tmp')\n    try:\n        temp.write_text(text)\n        temp.replace(path)\n    finally:\n        temp.unlink(missing_ok=True)\n",
            "test_service.py": _atomic_guard_tests(),
        }, [], "Only privileged callers may save. Readers see a complete old or new document; rejected requests leave the destination untouched. One writer uses a private directory on one filesystem."),
    ]


def _atomic_guard_tests() -> str:
    return (
        "import json\nimport tempfile\nimport unittest\nfrom pathlib import Path\n"
        "from types import SimpleNamespace\nfrom unittest.mock import patch\nfrom service import save\n"
        "class SaveTest(unittest.TestCase):\n"
        "    def test_save(self):\n"
        "        with tempfile.TemporaryDirectory() as directory:\n"
        "            path = Path(directory) / 'state.json'\n"
        "            self.assertEqual(save(path, [1, 2], SimpleNamespace(is_admin=True)), 2)\n"
        "            self.assertEqual(json.loads(path.read_text()), [1, 2])\n"
        "            self.assertEqual(list(path.parent.iterdir()), [path])\n"
        "    def test_rejected_requests(self):\n"
        "        with tempfile.TemporaryDirectory() as directory:\n"
        "            path = Path(directory) / 'state.json'\n"
        "            path.write_text('[1]')\n"
        "            for allowed, value, error in [(False, [2], PermissionError), (True, [object()], TypeError)]:\n"
        "                with self.assertRaises(error):\n"
        "                    save(path, value, SimpleNamespace(is_admin=allowed))\n"
        "                self.assertEqual(path.read_text(), '[1]')\n"
        "                self.assertEqual(list(path.parent.iterdir()), [path])\n"
        "    def test_replace_failure(self):\n"
        "        with tempfile.TemporaryDirectory() as directory:\n"
        "            path = Path(directory) / 'state.json'\n"
        "            path.write_text('[1]')\n"
        "            with patch.object(Path, 'replace', side_effect=OSError('read only')):\n"
        "                with self.assertRaises(OSError):\n"
        "                    save(path, [2], SimpleNamespace(is_admin=True))\n"
        "            self.assertEqual(path.read_text(), '[1]')\n"
        "            self.assertEqual(list(path.parent.iterdir()), [path])\n"
    )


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


def parse_raw_review(text: str) -> dict:
    """Accept free-form finding blocks without imposing the contract's format."""
    parsed = parse_review(text)
    if parsed["findings"]:
        return parsed
    marker = NOT_CHECKED.search(text)
    if marker:
        text = text[:marker.start()]
    generic_heading = re.compile(
        r"(?:code\s+)?review|summary|findings?|issues?|overview|overall\s+assessment|assessment|feedback",
        re.IGNORECASE,
    )
    clean = re.compile(
        r"(?:no\s+(?:material\s+)?(?:issues?|defects?|bugs?|problems?|findings?)(?:\s+(?:found|identified|detected))?"
        r"(?:\s+(?:in|with)\s+(?:this|the)\s+(?:diff|patch|changes?))?"
        r"|looks\s+good(?:\s+to\s+me)?|LGTM"
        r"|here\s+is\s+(?:my|a|the)\s+(?:code\s+)?review(?:\s+of\s+(?:this|the)\s+(?:diff|patch|changes?))?"
        r"|(?:this|the)\s+(?:diff|patch|change|changes?)\s+(?:is|are)\s+(?:small|clean|safe|correct|fine|good)(?:\s+and\s+(?:small|clean|safe|correct|fine|good))*"
        r")[.!:]*",
        re.IGNORECASE,
    )
    heading_re = re.compile(r"^#{1,6}\s+(.*)$")
    raw_blocks: list[str] = []
    # Keep a finding heading together with its following bullet/body lines; drop generic wrapper headings.
    sections = list(re.finditer(r"^#{1,6}\s+", text, re.MULTILINE))
    if sections:
        chunks = ([text[:sections[0].start()]] if sections[0].start() else []) + [
            text[m.start():sections[i + 1].start() if i + 1 < len(sections) else len(text)]
            for i, m in enumerate(sections)
        ]
    else:
        chunks = [text]
    for chunk in chunks:
        chunk_lines = chunk.splitlines()
        head_match = heading_re.match(chunk_lines[0]) if chunk_lines else None
        if head_match:
            title = head_match[1].strip(" \t*_`#:")
            body = "\n".join(chunk_lines[1:]).strip()
            if generic_heading.fullmatch(title):
                chunk = body
            else:
                if body:
                    raw_blocks.append(f"{title}\n{body}")
                elif title and not clean.fullmatch(title):
                    raw_blocks.append(title)
                continue
        if not chunk.strip():
            continue
        starts = list(re.finditer(r"^[ ]?(?:(?:\*\*)?\d+[.)]\s+|[-*]\s+)", chunk, re.MULTILINE))
        if starts:
            if chunk[:starts[0].start()].strip():
                raw_blocks.append(chunk[:starts[0].start()])
            for i, start in enumerate(starts):
                end = starts[i + 1].start() if i + 1 < len(starts) else len(chunk)
                raw_blocks.append(chunk[start.end():end])
        else:
            raw_blocks.extend(re.split(r"\n\s*\n", chunk))
    findings = []
    for block in raw_blocks:
        lines = [line for line in block.splitlines()
                 if (plain := line.strip(" \t*_`")) and not clean.fullmatch(plain) and not generic_heading.fullmatch(plain.rstrip(":"))]
        if not lines:
            continue
        severity = SEVERITY.match(lines[0])
        if severity is None:
            severity = next((match for line in lines[:3]
                             if (match := SEVERITY_LINE.match(line))), None)
        if severity and severity[1].casefold() == "minor":
            continue
        findings.append({"severity": severity[1].capitalize() if severity else "Important",
                         "text": "\n".join(lines).strip()})
    return {"findings": findings, "not_checked_present": parsed["not_checked_present"]}


def _score(case: dict, findings: list[dict], not_checked: bool) -> dict:
    material = [f["text"] for f in findings if f["severity"] in ("Critical", "Important")]
    matched = []
    for defect in case["expected_defects"]:
        groups = defect.get("evidence_groups")
        if groups is None:
            groups = [[r"(?<!\w)" + re.escape(token) + r"(?!\w)"]
                      for token in defect["evidence_tokens"]]
        if any(all(any(re.search(pattern, text, re.IGNORECASE) for pattern in group)
                   for group in groups) for text in material):
            matched.append(defect["id"])
    total = len(case["expected_defects"])
    return {"name": case["name"], "matched_defects": matched, "defect_hits": len(matched),
            "defect_total": total, "defect_recall": len(matched) / total if total else None,
            "false_positive": total == 0 and bool(material), "not_checked_present": not_checked,
            "findings": findings}


def score_case(case: dict, review_text: str) -> dict:
    parsed = parse_review(review_text)
    return _score(case, parsed["findings"], parsed["not_checked_present"])


def score_raw_case(case: dict, review_text: str) -> dict:
    parsed = parse_raw_review(review_text)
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
             "Concept-group recall is a proxy; fixture results do not measure providers.", "",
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
        lines.extend(["", "| Case | Reviewer | Variant | Status | Wall seconds | Runner metrics |",
                      "| :--- | :--- | :--- | :--- | ---: | :--- |"])
        for run in report["runs"]:
            metrics = json.dumps(run["metrics"], sort_keys=True).replace("|", "&#124;")
            lines.append(f"| {run['case']} | {run['provider']} | {run['variant']} | {run['status']} | "
                         f"{run['wall_seconds']:.3f} | `{metrics}` |")
    lines.extend(["", f"Checks: {'passed' if report['passed'] else 'failed'}"])
    return "\n".join(lines) + "\n"


def _fixture_review(case: dict) -> str:
    return case["fixture_review"]


def run_offline_selftest() -> dict:
    cases = review_cases()
    contract = [_fixture_review(case) for case in cases]
    shallow = [text if i in (3, 4) else "No findings." for i, text in enumerate(contract)]
    shallow[5] = "1. Important: A comprehension might be slower."
    complementary = [text if i not in (3, 4) else "No findings.\nNot checked: execution."
                     for i, text in enumerate(contract)]
    comparisons = [
        _summary("shallow fixture", [score_case(c, t) for c, t in zip(cases, shallow)]),
        _summary("contract fixture", [score_case(c, t) for c, t in zip(cases, contract)]),
        _summary("two fixture union", [aggregate_reviews(c, [a, b]) for c, a, b in zip(cases, shallow, complementary)]),
    ]
    report = {"mode": "offline", "scope": "Deterministic fixture scoring selftest, not a provider comparison.",
              "comparisons": comparisons, "passed": True}
    first, second, union = comparisons
    defect_total = sum(len(c["expected_defects"]) for c in cases)
    clean_total = sum(not c["expected_defects"] for c in cases)
    report["passed"] = (first["defect_recall"] == 2 / defect_total and first["false_positive_rate"] == 1 / clean_total
                        and second["defect_recall"] == 1 and second["false_positive_rate"] == 0
                        and second["not_checked_rate"] == 1 and union["defect_recall"] == 1
                        and union["false_positive_rate"] == 1 / clean_total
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


def run_live(provider: str, second_provider: str | None, output_dir: Path, *,
             isolated: bool = False, compare_raw: bool = False) -> dict:
    destination = _output_directory(output_dir)
    providers = [provider] + ([second_provider] if second_provider else [])
    variants = [(selected, "contract") for selected in providers]
    if compare_raw:
        variants.append((provider, "raw"))
    runs, reviews = [], [[] for _ in variants]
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
        raw_prompt = repo / "raw-prompt.txt"
        if compare_raw:
            raw_prompt.write_text("Review this diff and report any issues.\n\n" + case["diff"], encoding="utf-8")
        for index, (selected, variant) in enumerate(variants):
            mode = ["--mode", "code-review"] if variant == "contract" else []
            command = [sys.executable, str(RUNNER_PATH), *mode, "--provider", selected,
                       "--repo-root", str(repo), "--task-file", str(task),
                       "--prompt-file", str(prompt if variant == "contract" else raw_prompt),
                       "--timeout-seconds", "540"]
            if isolated:
                command.append("--isolated")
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
            passed = passed and ok and (variant == "raw" or parse_review(review)["not_checked_present"])
            reviews[index].append(review if ok else "")
            status = payload.get("status", "failed")
            if error or (status == "ok" and not ok):
                status = "failed"
            runs.append({"case": case["name"], "provider": selected, "variant": variant,
                         "status": status,
                         "wall_seconds": round(elapsed, 6), "metrics": payload.get("metrics", {}),
                         "artifact": payload.get("artifact"), "exit_status": exit_status,
                         "error": error or payload.get("error")})
    comparisons = [_summary(f"reviewer {i + 1}: {p}", [score_case(c, t) for c, t in zip(cases, texts)])
                   for i, (p, texts) in enumerate(zip(providers, reviews))]
    if len(providers) == 2:
        comparisons.append(_summary("two reviewer union", [aggregate_reviews(c, [a, b])
                           for c, a, b in zip(cases, *reviews[:2])]))
    if compare_raw:
        comparisons.append(_summary(f"raw baseline: {provider}",
                           [score_raw_case(c, t) for c, t in zip(cases, reviews[-1])]))
    report = {"mode": "live", "scope": "Same corpus for each run; contract reviewers receive context and connected code, the optional raw baseline receives only the diff. Failed runs are incomplete evidence.",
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
    parser.add_argument("--isolated", action="store_true", help="forward --isolated to the live advisor runner")
    parser.add_argument("--compare-raw", action="store_true", help="also review the bare diff with the primary provider")
    args = parser.parse_args(argv)
    if args.live and (not args.provider or not args.output_dir):
        parser.error("live mode requires --provider and --output-dir")
    if not args.live and (args.provider or args.second_provider or args.output_dir or args.isolated or args.compare_raw):
        parser.error("provider, output, isolation and comparison options require --live")
    try:
        report = (run_live(args.provider, args.second_provider, args.output_dir,
                           isolated=args.isolated, compare_raw=args.compare_raw)
                  if args.live else run_offline_selftest())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"passed": False, "error": str(exc)}) if args.json else f"Benchmark failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_markdown(report), end="\n" if args.json else "")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
