---
name: loop-retro
metadata:
  version: "0.1.0"
  scope: developer-only
description: Audits a completed Your Turn Loop session for concrete workflow friction (timeouts, permission denials, wasted resume slots, cross-branch review false alarms, runner gaps) and proposes minimal, evidence-backed patches to the your-turn-loop repository. Run after an orchestrated or delegated session for self-improvement. Not part of the distributed your-turn-loop user skills; avoid during active feature implementation.
---

# Loop Retro

Run this developer skill after a real `orchestrate`, `delegate-code`, or `second-opinion` session to turn observed friction into small, testable improvements in the `your-turn-loop` repository. Never invent speculative features; every proposal must point to an observed event from the session.

## Non-overlap Boundary

- **Developer-only:** lives under `.agents/skills/loop-retro/` (not in `skills/` or `site/catalog.json`) and is never shipped to end users as part of the loop.
- **Not a code reviewer or task runner:** use `second-opinion` for reviewing feature diffs and `orchestrate` / `delegate-code` for running tasks.

## Workflow

### 1. Collect concrete session signals (read-only)

Run the signal collector against the session's repository root (and any remaining `$TASK` or `$PLAN` folders still on disk):

```sh
python3 scripts/collect_signals.py --repo-root <session-repo> [--task-dir <task-dir> ...]
```

Combine its JSON output with events visible in the current chat:

- watchdog timeouts (`exit 124`), premature timeout caps, or burned resume slots;
- worker `permission_denials` (denied Bash commands, outside-worktree reads such as `$TASK/brief.md`);
- repeated tool loops (`loops`), failed checks, or `out_of_scope_files`;
- cross-branch false alarms in parallel reviews (coupled code + docs/skills tasks);
- unnecessary human pauses or misleading audit metadata in `manifest.json` / `.second-opinion/`.

If the session had no real loop friction, say so and stop. Do not manufacture changes.

### 2. Verify against the live `your-turn-loop` source

Locate the local `your-turn-loop` checkout (never hardcode personal home paths in repo files). Before proposing any fix, read the target file in `your-turn-loop` to confirm:

1. the gap is not already fixed on `HEAD`;
2. the fix fits `your-turn-loop`'s `AGENTS.md` principles (vendor-neutral, no daemon/API/MCP layer, keep `SKILL.md` <= 200 lines);
3. **script vs prose:** a procedure the model mishandles belongs in a runner script (`run_worker.py` or `run_advisor.py`) with a unit test; prose only routes and explains contracts.

Drop any signal that belongs to the session's target repository (flaky app test, broken local tool config) rather than `your-turn-loop`.

### 3. Present ranked proposals and stop for approval

Output at most 5 concrete proposals in one table:

| # | Observed signal | Evidence | Target in `your-turn-loop` | Fix (script or prose) |
| --- | --- | --- | --- | --- |

List anything that worked well and should stay unchanged in 2 to 3 bullets. Stop here and ask the user which proposals to apply before editing `your-turn-loop` or reinstalling local skills.

### 4. Apply, test, and sync (only after user approval)

For the approved items:

1. Edit only the needed files under `skills/<name>/` (and `tests/`).
2. Bump each changed skill's `metadata.version` and keep `site/catalog.json` (plus any version assertion tests) in sync.
3. Add a focused regression test for every runner script change.
4. Run `make test` in `your-turn-loop` and confirm `scripts/validate.py`, `unittest`, `pytest`, and `node --test` all pass.
5. Refresh the user's installed skill copies in `~/.agents/skills/` (if they are copies rather than symlinks) and verify with `python3 scripts/check_install.py`.
6. Do not commit or push unless the user asks.

## Guardrails

- Read-only until step 4 is explicitly approved.
- Never read, copy, or print credentials, API keys, or private user data into `your-turn-loop`.
- Never add personal paths (`/Users/...` or `/home/...`) to tracked files; `scripts/validate.py` rejects them.
