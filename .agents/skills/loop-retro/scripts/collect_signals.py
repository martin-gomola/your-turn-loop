#!/usr/bin/env python3
"""Read-only collector of Your Turn Loop session friction signals (stdlib only)."""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path


def parse_kv_note(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip():
            data[key.strip()] = value.strip()
    return data


def parse_advisor_artifact(path: Path) -> dict[str, object]:
    text = path.read_text(encoding="utf-8", errors="replace")
    def field(label: str) -> str | None:
        m = re.search(rf"(?m)^{re.escape(label)}:\s*`([^`]*)`", text)
        return m.group(1) if m else None
    return {
        "file": path.name,
        "provider": field("Provider"),
        "status": field("Status"),
        "attempts": int(field("Attempts")) if (field("Attempts") or "").isdigit() else None,
        "exit_status": int(field("Final exit status")) if (field("Final exit status") or "").lstrip("-").isdigit() else None,
        "wall_seconds": float(field("Wall seconds")) if re.fullmatch(r"\d+(?:\.\d+)?", field("Wall seconds") or "") else None,
        "turns": int(field("Turns")) if (field("Turns") or "").isdigit() else None,
        "tokens": int(field("Tokens")) if (field("Tokens") or "").isdigit() else None,
    }


def inspect_task_dir(task_dir: Path) -> dict[str, object]:
    info: dict[str, object] = {"task_dir": str(task_dir), "exists": task_dir.is_dir()}
    if not task_dir.is_dir():
        return info
    result_path = task_dir / "result.json"
    if result_path.is_file():
        try:
            payload = json.loads(result_path.read_text(encoding="utf-8", errors="replace"))
        except ValueError:
            payload = {}
        if isinstance(payload, dict):
            denials = payload.get("permission_denials")
            denial_counts = Counter()
            samples: list[dict[str, str]] = []
            if isinstance(denials, list):
                for item in denials:
                    if not isinstance(item, dict):
                        continue
                    tool = str(item.get("tool_name") or "unknown")
                    denial_counts[tool] += 1
                    tool_input = item.get("tool_input") if isinstance(item.get("tool_input"), dict) else {}
                    target = str(tool_input.get("command") or tool_input.get("file_path") or "")[:120]
                    if len(samples) < 8:
                        samples.append({"tool": tool, "target": target})
            info["result"] = {
                "is_error": bool(payload.get("is_error")),
                "subtype": payload.get("subtype"),
                "stop_reason": payload.get("stop_reason"),
                "num_turns": payload.get("num_turns"),
                "permission_denials_total": sum(denial_counts.values()),
                "permission_denials_by_tool": dict(sorted(denial_counts.items())),
                "permission_denial_samples": samples,
            }
    events_path = task_dir / "events.jsonl"
    if events_path.is_file():
        lines = events_path.read_text(encoding="utf-8", errors="replace").splitlines()
        info["events_count"] = len(lines)
    worker_log = task_dir / "worker.log"
    if worker_log.is_file():
        log_lines = [line for line in worker_log.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
        info["worker_log_lines"] = len(log_lines)
        if log_lines:
            info["worker_log_tail"] = log_lines[-5:]
    return info


def collect(repo_root: Path, task_dirs: list[Path], limit_reviews: int = 10) -> dict[str, object]:
    delegations: list[dict[str, object]] = []
    discovered_tasks: list[Path] = []
    delegate_dir = repo_root / ".delegate-code"
    if delegate_dir.is_dir():
        for note_path in sorted(delegate_dir.glob("*.run")):
            note = parse_kv_note(note_path)
            slug = note_path.stem
            if note.get("task"):
                discovered_tasks.append(Path(note["task"]))
            manifest_path = delegate_dir / f"{slug}.review" / "manifest.json"
            manifest = None
            if manifest_path.is_file():
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8", errors="replace"))
                except ValueError:
                    manifest = None
            delegations.append({
                "slug": slug,
                "worker": note.get("worker"),
                "access": note.get("access"),
                "status": note.get("status"),
                "timeout_seconds": note.get("timeout_seconds"),
                "resumes": note.get("resumes"),
                "timeout_resumes": note.get("timeout_resumes"),
                "out_of_scope_files": manifest.get("out_of_scope_files", []) if isinstance(manifest, dict) else [],
                "touched_check_files": manifest.get("touched_check_files", []) if isinstance(manifest, dict) else [],
                "delta_author": manifest.get("delta_author") if isinstance(manifest, dict) else None,
            })

    reviews: list[dict[str, object]] = []
    so_dir = repo_root / ".second-opinion"
    if so_dir.is_dir():
        md_files = sorted(so_dir.glob("second-opinion-*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        for path in md_files[:limit_reviews]:
            reviews.append(parse_advisor_artifact(path))

    seen: set[str] = set()
    tasks: list[dict[str, object]] = []
    for raw in [*task_dirs, *discovered_tasks]:
        resolved = str(raw.expanduser().resolve())
        if resolved in seen:
            continue
        seen.add(resolved)
        tasks.append(inspect_task_dir(Path(resolved)))

    return {
        "repo_root": str(repo_root.resolve()),
        "delegations": delegations,
        "recent_reviews": reviews,
        "tasks": tasks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--task-dir", type=Path, action="append", default=[])
    parser.add_argument("--limit-reviews", type=int, default=10)
    args = parser.parse_args(argv)
    report = collect(args.repo_root.expanduser(), args.task_dir, limit_reviews=max(1, args.limit_reviews))
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
