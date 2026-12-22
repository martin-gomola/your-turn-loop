---
name: delegate-code
metadata:
  version: "0.21.0"
description: Delegates a scoped implementation task to a local Codex, Claude Code or Antigravity CLI in its own git worktree, then reviews the diff and the returned Outcome and Next step. Use when the user asks to hand coding work to Codex, Claude or Antigravity from another agent. Avoid for read-only opinions, image generation, or work the current agent should do itself.
---

# Delegate Code

Use this workflow to give a write task to another local agent while the calling agent keeps planning and review. The worker edits files in a separate git worktree. The caller checks the diff before anything reaches the user's branch. It needs a Git repository and an installed, already-authenticated worker CLI. It installs nothing and never reads or prints credentials. Instructions that name no actor are for the caller.

| Worker | Good for | Command |
| --- | --- | --- |
| `codex` | Routine implementation, tests, refactors; usually the largest quota | `codex exec` |
| `claude` | Hard design, tricky code, careful review fixes | `claude -p` |
| `agy` | Antigravity with Gemini models; a second opinion in code, or when the others are out of quota | `agy -p` |

Use the worker the user names. If the user names none, ask, or pick `codex` for routine work and `claude` for hard design. Never delegate to the agent you are running in. Any of these agents, or Cursor, can be the caller. Cursor is never a worker. Use `second-opinion` for a read-only second opinion and `codex-image` for images.

**Code Mode runner.** `scripts/run_worker.py` is the only execution path for steps 6, 7, 8 and 9: never hand-build worker pipelines, watchdogs, run notes, fingerprints, applies or cleanup. It needs Python 3.12+, uses only the standard library and lives in this skill's folder. Run it from the repository root as `python3 <skill-dir>/scripts/run_worker.py <subcommand>`. The runner resolves the worker binary on `PATH` (never a shell alias). It validates every slug, path, model, session id and check command, and prints one JSON object per call:

| Subcommand | Workflow step | What it does |
| --- | --- | --- |
| `start` | 6, 7 | Checks `.delegate-code/` is ignored, uses the step 4 worktree (`--existing-worktree`) or creates it, reads `$TASK/brief.md` unless `--brief-file` names another, writes the run note, runs the worker in restricted mode (unless `--full-access`) under a 1800 s watchdog (`--timeout-seconds`), and returns `status`, `session_id`, `worker_status`, `outcome`, `next_step` and `metrics` (`wall_seconds`, `turns`, `cost_usd`, tokens; `null` when the CLI reports none). The worker's prompt gets one appended `Time limit: <seconds>s` line (and for restricted Claude, a concise tool-use hint); `$TASK/brief.md` stays the clean brief. `--check-cmd '<check>'` only records the brief's check in the run note for `check`; `start` never runs it |
| `check` | 8 | After you inspect the diff, runs the recorded (or `--check-cmd`) check once in the worktree with `/bin/sh`, writes `$TASK/check.log`, records `last_check`, and returns `check` (`command`, `passed`, `exit_code`, `timed_out`, `log_path`, and on failure `failure_excerpt`: a bounded excerpt of the untouched log whose `[N lines omitted; read <log>:L<a>-L<b>]` pointers name exact lines); exit 0 only when it passes. It refuses while a worker or check runs, and `status` shows `running` while it runs |
| `resume` | 8 | Sends `--fix-file` to the same session (or, with `--fresh`, a new session in the same worktree that automatically receives the original `brief.md`, `allowed_paths`, `--fix-file` and `Time limit` on stdin) with the same access mode, clears `last_check`, and records the latest session id, `metrics` and every run's summary in `runs`; a capped Claude run needs the remaining `--max-budget-usd`. It allows one post-review correction (`resumes`) plus one separate timeout continuation (`timeout_resumes`) after a `timeout` exit; a second call in either slot exits 2 |
| `status` | checks | Read-only `running`, `finished`, `abandoned` or `unknown` per delegation, with the last run's `metrics` summary, `runs`, `last_check`, and, for Codex and Claude, `steps` so far and `last_event` (the latest command, edited file or message) from `events.jsonl`, plus `loops` (tool calls repeated 3+ times with no file edit between) only when any exist |
| `bundle` | 8 | Writes `.delegate-code/<slug>.review/` and returns the `fingerprint`, per-file `diff_stats` and each written file's `bundle_bytes` (the patches stay verbatim) without staging anything in the worktree; `--since-fingerprint <earlier>` also writes `delta.patch` with only the changes since that bundle, and optional `--delta-author worker|caller` records who wrote the delta in `manifest.json` |
| `apply` | 9 | With `--confirm`, refuses a `--expected-fingerprint` mismatch, then `git apply`s the fingerprinted tree's diff into the main checkout; keeps the worktree |
| `cleanup` | 9 | With `--confirm`, removes a `finished` or `abandoned` worktree, run note, review folder and branch |

The runner does not replace any rule below. The caller still writes the brief and reviews the diff. The runner never runs the check on its own: the worker may have edited the check's files (`Makefile`, tests, config), and the check runs with your permissions, so inspect those edits before `check`. The runner never retries on its own, even when `check` fails. The caller passes `--full-access`, `--confirm` or a spend cap only after the user approves it. A `null` `worker_status`, `outcome` or `next_step` means the run is unverified.

`start` records the worktree's exact `base_commit`; `bundle` and `apply` refuse if worktree `HEAD` moved. Legacy notes without it use `HEAD`. Patch, file-list and stats diffs use `--no-ext-diff --no-textconv`, including deltas, so external diff and textconv helpers cannot run or alter the review.

Pass the brief's file list as repeatable `start --allowed-path '<path or glob>'` entries. The runner normalizes and stores them, refuses overlap with another live scoped delegation, and keeps them on `resume`. `*` and `?` stay within a path segment; `**` spans zero or more segments. `status` and `bundle` report `allowed_paths` and `out_of_scope_files` for scoped runs, plus `touched_check_files` when tests, check configuration or rules changed. Review these flags before running the check; scope patterns record and report the boundary.

Each bundle atomically writes `manifest.json` beside `brief.md`, `final.md` and `diff.patch`. Pass it to the reviewer: it records the worker, fingerprint, base commit, prior fingerprint for delta review, changed files, diff stats, scope and check-file flags, base rules, last check result and sibling bundle filenames. Its size is included in `bundle_bytes`.

`bundle` exports changed rules files as pre-worker bytes under `.delegate-code/<slug>.review/base-rules/` and lists their relative paths in `base_rules_files` when present. It covers nested `AGENTS.md`, `CLAUDE.md` and `.cursor/rules/`, plus root `.cursorrules` and `.github/copilot-instructions.md`. Newly added rules have no base snapshot; each bundle removes stale snapshots and refuses a symlinked snapshot directory.

`resume` preserves prior final outputs if the starting note or worker launch fails; once the worker starts, stale outputs are discarded. `apply` attempts to record `applied_fingerprint` in an existing regular run note after success, so an idle delegation with that record stays `finished` even after `$TASK` is deleted or the timeout passes. Resuming clears that applied state. Missing `$TASK` or `.run` does not block `apply`.

Before step 6, read `references/providers.md` for the exact CLI flags the runner uses, model and effort flags, spend caps, status classification and troubleshooting. When you check existing delegations, clean up `.delegate-code/`, or split one request into several delegations, read `references/multi-and-status.md`.

Once the user asks for the delegation, these steps need no further approval: reading repository files, writing the brief and plan in a temporary directory, creating the worktree and branch under an ignored `.delegate-code/`, running the check command and the worker in restricted mode, reading diffs, running `second-opinion` reviews, and sending the one correction. Ask the user before full access, a spend above the user's limit, applying or merging, and anything outside the repository.

## Workflow

1. **Confirm the handoff.** Delegate only when the user asked another agent to do the work. If the task is unclear, touches secrets or production, or needs decisions nobody has made yet, ask the user before delegating.
2. **Write the brief** in `brief.md` in a new temporary directory outside the repository. Create it with `mktemp -d` and use its absolute path as `$TASK`. Use `what-to-ask` if it is installed and the task notes are rough or ambiguous. The worker sees none of this chat, so the brief must stand on its own. It states:
   - the goal and the done criteria;
   - the files the worker may change, as a list of paths or globs, and what must not change (step 8 checks the diff against this list). Before you settle the list, search for every type, enum, `Literal`, schema or registry the change extends and add the file that defines it; a missing definition file is the usual avoidable `BLOCKED`;
   - decisions already settled. If code evidence contradicts one, the worker stops and flags it as `BLOCKED` or `NEEDS_CONTEXT` instead of silently working around it;
   - how far changes may reach. By default, the worker makes the smallest change that meets the done criteria. It never cuts trust-boundary validation, error handling that prevents data loss, security, or fixes to callers or fixtures the change breaks. It also never cuts one small test for new non-trivial logic (a branch, loop, parser, security check or data write). When a real validation boundary blocks building a test fixture, the worker writes a valid artifact on disk instead of calling private functions or disabling the check. When consolidation is wanted, name the duplicated code and the shared helper or file to move it into. Do not tell the worker it owns the codebase. That invites unrequested refactors, tests and behavior changes that a scope rule does not cancel;
   - the exact check command that proves the change: one repo-local command the worker can run in restricted mode. External validators outside the repository and visual or live checks stay with the caller in step 8;
   - the report shape. The worker leads with the result, then lists concrete `path:line` facts and verification results above the 3-line ending. It omits step-by-step narration and recaps. Never set a word cap on the worker's report: a cap drops facts, so ask the worker to cut filler, never facts;
   - "Do not commit, push, or edit outside this directory.";
   - the required ending, quoted in full:

     ```text
     Diagnose and fix ordinary obstacles yourself, such as a failing test,
     an import or type error, or a flaky command worth one retry, using only
     the files you may change. Stop only for a real blocker: a fix that needs
     a file outside your list, a missing permission or dependency, or a
     settled decision the code contradicts.
     Edit files with native edit tools, and after your last code edit run
     the check command alone, unpiped and last (no `| tail`, no `&& ...`).
     Lead your final message with the result. Above the ending lines, list
     concrete `path:line` facts and the check results. Skip step-by-step
     narration and recaps. Cut filler, never facts; there is no word cap.
     End your final message with these lines, each separated by a blank line:
     **Status:** DONE, DONE_WITH_CONCERNS, BLOCKED or NEEDS_CONTEXT.
     **Outcome:** one sentence: what changed and whether the check passed.
     **Next step:** exactly `none` on DONE or DONE_WITH_CONCERNS (the caller
     owns review and merge; put concerns in the body and Outcome); the one
     human action only on BLOCKED or NEEDS_CONTEXT.
     If the brief leaves a choice that would change the result, stop before
     editing and answer NEEDS_CONTEXT with your questions; do not guess.
     Never weaken, skip or delete a test to make the check pass.
     ```

     A piped or chained check hides its exit code, so Your Turn marks the subtask `Edits unchecked`. A review `Next step` on a finished worker pins the subtask in `Needs you` after the caller merges.

   Leave out credentials, private data, and chat history the task does not need. Reread the brief as the worker would read it. Fill anything the worker would have to guess from the repo or chat. Ask the user only if a guess would change the result. Unless the user approves it first, remove any step the worker must not take (migration, deletion, production or network side effect).
3. **Preflight.**
   - Run `which -a <worker>`, `<worker> --version` and the command's `--help` (`codex exec --help`, `claude --help` or `agy --help`). Use only flags the help lists.
   - If `type -a <worker>` shows a shell function or alias that wraps the CLI, the runner already bypasses it by resolving the binary on `PATH`. To pin one of several binaries from `which -a <worker>`, pass `--binary <path>`.
   - Run `git check-ignore -q .delegate-code/x`. If `.delegate-code/` is not ignored, ask the user once whether to ignore both `.second-opinion/` and `.delegate-code/` in this repository. If the user agrees, add the missing ones to `.git/info/exclude` (or `.gitignore` if the user prefers):

     ```sh
     for d in .second-opinion .delegate-code; do
       git check-ignore -q "$d/x" || echo "$d/" >> "$(git rev-parse --git-path info/exclude)"
     done
     ```
   - Check `git status --short`. The worktree starts from `HEAD`, so it does not hold uncommitted changes.
     - Disjoint from the brief's allowed files and not imported or depended on by the task: continue and disclose them in the report. Before any post-merge version bump, check whether a bump is already dirty.
     - Overlapping allowed files or files the task depends on: tell the user and confirm before creating the worktree.
4. **Create the worktree** inside the ignored folder:

   ```sh
   git worktree add -b delegate-code/<slug> .delegate-code/<slug> HEAD
   ```

   Before the worker starts, run the brief's check command once in the new worktree:
   - If the check cannot run (missing dependency, wrong path, missing script), fix the command in the brief or tell the user. Do not send a worker a check it cannot run.
   - A new worktree has none of the main checkout's untracked environment (`.venv`, `node_modules`). If the project's own runner cannot build it there, call the main checkout's tools by absolute path (for example `PYTHONPATH=. <repo>/.venv/bin/pytest tests/x -q`). Put that exact command in the brief and, for a restricted Claude or Antigravity worker, in `--allow-tool`.
   - If the check already passes, it cannot prove the change. Add a failing check, or state in the brief what the check must newly show.
   - If the brief creates a new test file absent on `HEAD`, run an existing sibling test or toolchain check as the baseline instead. Let it finish before launching the worker; never leave an overlapping build running in the worktree.
   - Record the baseline result. For step 8, list the files the check depends on (test files, fixtures, check script or config).
5. **Choose the access mode.**
   - **Restricted** (default): the worker edits files in the worktree and runs only the commands it needs. Add `--allow-preset read-only` so a Claude or Antigravity worker is not denied harmless inspection commands (`ls`, `wc`, `head`, `grep`, `rg`, and for Claude `git status`, `diff`, `log`, `show`).
   - **Full access**: no approvals and no worker sandbox. Use it only when the user asks for it for this run or states it in standing instructions. The worktree is then the only boundary, so the no-edit-outside rule and step 8's scope check matter more.
6. **Run the worker** with `start --existing-worktree --check-cmd '<the brief's check command>'` from the repository root. Run `start` and `check` in the background or set the host Bash tool timeout above `--timeout-seconds` plus cleanup grace. The runner checks that the path is a registered worktree on `delegate-code/<slug>` with no run note yet, runs the worker inside it, writes the run note (`.delegate-code/<slug>.run`), and stops the worker's process group when the time limit expires (status `timeout`, exit 124). It also cleans up lingering descendants in that group after a normal exit. `--check-cmd` records the check for step 8 and runs nothing; leave it out only when the check is visual, live or outside the repository.
   - If the status is anything other than `ok`, treat the run as failed. Do not switch to another agent or API without asking the user.
   - Separate ordinary obstacles from hard blockers. Ordinary obstacles are missing local context answerable from the repo and transient environment glitches safe to retry. Resolve them before stopping. Hard blockers are withheld permissions, quota limits, outside-directory edits and unapproved side effects. On a hard blocker, stop immediately.
7. **Read the result** from the JSON reply: `status`, `session_id`, `worker_status`, `outcome` and `next_step`; the full final message is at `final_message_path`. If the handoff fields are `null`, treat the run as unverified, not failed:
   - `DONE`: go to step 8.
   - `DONE_WITH_CONCERNS`: go to step 8 and verify each concern.
   - `NEEDS_CONTEXT`: answer from the repository or chat, or ask the user. Then send the answers as a resumed correction. Do not resend the unchanged brief.
   - `BLOCKED`: report the blocker and stop. Do not retry the same worker with the same brief.
8. **Verify it yourself.** The caller does not rely on the worker's report:
   - check scope with `git -C .delegate-code/<slug> status --short` and `git -C .delegate-code/<slug> diff --no-ext-diff --no-textconv HEAD` (which covers both unstaged edits and any manually staged files, while `git status --short` lists new `??` files), and confirm that `git status --short` in the main checkout shows no new changes; if the worker committed and moved `HEAD`, `bundle` refuses, so inspect `git -C .delegate-code/<slug> log <base_commit>..HEAD`;
   - list and review every changed file outside the brief's allowed file list, even when the edit looks harmless; use `out_of_scope_files` when the run has stored scope patterns;
   - if the diff touches any file the check depends on, review those edits before running anything, report them, and confirm that no test was weakened, skipped or deleted and no check file runs unexpected commands; start with `touched_check_files` and inspect other dependencies too;
   - review the diff against the brief; check callers, compatibility paths and tests before accepting code deletions or simplifications;
   - only then run `check --slug <slug>` (when a repo-local check command applies) and compare it with the step 4 baseline; on `passed: false`, start from `failure_excerpt`, read the `$TASK/check.log` lines its pointers name, and read more of `$TASK/check.log` when a kept line ends in `[...]` or needs more context.

   **Independent review.** The caller planned the task and is not neutral. If the user asks for an independent review, or the change is risky (security, data, public API), run `second-opinion` with a provider that is neither the worker nor you, on the bundle that the runner's `bundle` writes to `.delegate-code/<slug>.review/` (`brief.md`, `final.md`, `diff.patch`), next to the worktree and not inside it. Ask the reviewer for two separate answers and one line:
   - **Brief**: met, not met, or cannot verify from the diff, for each done criterion.
   - **Findings**: Critical, Important or Minor with file and line, numbered across severities. Each Critical and Important finding is backed by a concrete failure case.
   - a `Not checked:` line.

   `bundle` never stages the worktree, so `git diff` there still shows the worker's changes. Run the review with `second-opinion --mode code-review`, which keeps the reviewer on the diff and the code it touches and tells it not to run tests; keep the runner's default timeout. If a signature or behavior changes, tell the reviewer to inspect connected callers and tests outside `diff.patch`. The reviewer reads them inside the worktree `.delegate-code/<slug>/`, not the main checkout. Before acting on a finding, confirm it in the code or with a failing test. Drop unconfirmed findings or label them unverified. Correct only confirmed Critical and Important findings and unmet criteria. List Minor findings in the report.

   **Correction and repeated-failure consult.** Compact what you send. Write `fix.md` (and any diagnostic prompt) as the exact failing assertion or error line, the confirmed findings with file and line, and the unmet done criterion. Leave out full logs, passing output, unconfirmed review prose and earlier diffs. Point to files by path instead of pasting them. If something misses the brief, send one short correction with `resume --fix-file "$TASK/fix.md"`, which keeps the session and access mode. If the first run used a lower explicit effort and the CLI supports it, you may step up effort one level with `--effort`. After a long first run, `resume --fresh` sends the correction to a new session in the same worktree instead. The runner allows exactly one correction per delegation and refuses a second `resume` or `resume --fresh` with exit 2. After the correction, rerun `bundle --since-fingerprint <fingerprint of the reviewed bundle>`; `delta.patch` then holds only what the correction changed. For the delta review, pass prior addressed, deferred and refuted findings with evidence; reopen them if the correction touched their supporting code. If `base_rules_files` is present, also pass the pre-worker rules in the bundle's `base-rules/`. If the worker still fails or repeats the same error, stop and report what is left. When an eligible third CLI (`second-opinion`, installed, not declined, and neither the worker nor you) is available, you may run one bounded read-only diagnostic consult on the brief, diff and error output before stopping. Never start an automatic fix-and-review loop.

   **Fingerprint the reviewed state.** After the worker exits and review is done, run `bundle`. It hashes the whole worktree, untracked files included, through a temporary index and returns the hash as `fingerprint`. Record it.
9. **Report and apply on approval.** Report the worker, access mode, branch, worktree path, worker Status and Outcome, the `check` result against the baseline, any check-file edits, review findings, and fingerprint. Until the user approves, do not merge, commit, push or remove the worktree.
   - On approval, run `apply --expected-fingerprint <hash> --confirm`. It rehashes the worktree, refuses a mismatch without touching the main checkout, and otherwise applies the fingerprinted tree's diff (the worker does not commit, so `git merge` would bring in nothing). On a mismatch, show what changed, rerun `bundle` and review again; never apply by hand.
   - Rerun the brief's check command in the main checkout, because `HEAD` may have moved. If it fails, stop, keep the worktree and branch, and report the failure.
   - If it passes, run `cleanup --confirm`, which removes the worktree, run note, review folder and branch. Keep `$TASK` until the user is done with it.
   - Before creating any dependent worktree from `HEAD`, commit on the target branch. Also commit when the user asks for a commit.

## Boundaries

- One task per worktree, each on its own branch.
- The worker edits only inside its worktree. The caller does all merging.
- If whole-repo scanners pick up `.delegate-code/`, exclude it from test discovery or linters.
- Usage, quota and data handling follow the user's account for each worker service.
