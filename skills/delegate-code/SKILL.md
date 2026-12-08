---
name: delegate-code
metadata:
  version: "0.15.0"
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

**Code Mode runner.** When Python 3.12+ is available, use `scripts/run_worker.py` for steps 6, 7, 8 and 9 instead of hand-built shell pipelines. The runner uses only the standard library and lives in this skill's folder. Run it from the repository root as `python3 <skill-dir>/scripts/run_worker.py <subcommand>`. The runner resolves the worker binary on `PATH` (never a shell alias). It validates every slug, path, model and session id, and prints one JSON object per call:

| Subcommand | Workflow step | What it does |
| --- | --- | --- |
| `start` | 6, 7 | Checks `.delegate-code/` is ignored, uses the step 4 worktree (`--existing-worktree`) or creates it, reads `$TASK/brief.md` unless `--brief-file` names another, writes the run note, runs the worker in restricted mode (unless `--full-access`) under a 1800 s watchdog, and returns `status`, `session_id`, `worker_status`, `outcome`, `next_step` and `metrics` (`wall_seconds`, `turns`, `cost_usd`, tokens; `null` when the CLI reports none) |
| `resume` | 8 | Sends `--fix-file` to the same session (or, with `--fresh`, a new session in the same worktree) with the same access mode and records the latest session id, `metrics` and every run's summary in `runs`; a capped Claude run needs the remaining `--max-budget-usd` |
| `status` | checks | Read-only `running`, `finished`, `abandoned` or `unknown` per delegation, with the last run's `metrics` summary, `runs`, and, for Codex and Claude, `steps` so far and `last_event` (the latest command, edited file or message) while the worker runs |
| `bundle` | 8 | Writes `.delegate-code/<slug>.review/` and returns the `fingerprint` without staging anything in the worktree; `--since-fingerprint <earlier>` also writes `delta.patch` with only the changes since that bundle |
| `apply` | 9 | With `--confirm`, refuses a `--expected-fingerprint` mismatch, then `git apply`s the fingerprinted tree's diff into the main checkout; keeps the worktree |
| `cleanup` | 9 | With `--confirm`, removes a `finished` or `abandoned` worktree, run note, review folder and branch |

The runner does not replace any rule below. The caller still writes the brief, runs the check command and reviews the diff. The caller passes `--full-access`, `--confirm` or a spend cap only after the user approves it. A `null` `worker_status`, `outcome` or `next_step` means the run is unverified.

Before step 6, read `references/providers.md` for exact CLI flags, resume syntax, model and effort flags, spend caps, watchdog wrapping and troubleshooting. When you check existing delegations, clean up `.delegate-code/`, or split one request into several delegations, read `references/multi-and-status.md`.

Once the user asks for the delegation, these steps need no further approval: reading repository files, writing the brief and plan in a temporary directory, creating the worktree and branch under an ignored `.delegate-code/`, running the check command and the worker in restricted mode, reading diffs, running `second-opinion` reviews, and sending the one correction. Ask the user before full access, a spend above the user's limit, applying or merging, and anything outside the repository.

## Workflow

1. **Confirm the handoff.** Delegate only when the user asked another agent to do the work. If the task is unclear, touches secrets or production, or needs decisions nobody has made yet, ask the user before delegating.
2. **Write the brief** in `brief.md` in a new temporary directory outside the repository. Create it with `mktemp -d` and use its absolute path as `$TASK`. Use `what-to-ask` if it is installed. The worker sees none of this chat, so the brief must stand on its own. It states:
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
   - If `type -a <worker>` shows a shell function or alias that wraps the CLI, bypass the wrapper in step 6. Call the resolved binary path from `which -a <worker>`, or invoke `command <worker>` with the intended arguments. The wrapper then cannot widen access or break flag order.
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
   - **Restricted** (default): the worker edits files in the worktree and runs only the commands it needs. With the runner, add `--allow-preset read-only` so a Claude or Antigravity worker is not denied harmless inspection commands (`ls`, `wc`, `head`, `grep`, `rg`, and for Claude `git status`, `diff`, `log`, `show`).
   - **Full access**: no approvals and no worker sandbox. Use it only when the user asks for it for this run or states it in standing instructions. The worktree is then the only boundary, so the no-edit-outside rule and step 8's scope check matter more.
6. **Run the worker** from inside the worktree (`cd .delegate-code/<slug>`). Run it in the background when the host supports it. With the runner, create the worktree and run the baseline as in step 4, then launch with `start --existing-worktree`. The runner checks that the path is a registered worktree on `delegate-code/<slug>` with no run note yet. Without the runner, follow `references/providers.md` for the exact command, optional model and effort flags, spend cap and run note (`.delegate-code/<slug>.run`). That file also covers the hard watchdog (`perl -e 'alarm shift; exec @ARGV' 1800` or `timeout 1800`) and status classification (`ok`, `empty`, `timeout`, `failed`).
   - If the status is anything other than `ok`, treat the run as failed. Do not switch to another agent or API without asking the user.
   - Separate ordinary obstacles from hard blockers. Ordinary obstacles are missing local context answerable from the repo and transient environment glitches safe to retry. Resolve them before stopping. Hard blockers are withheld permissions, quota limits, outside-directory edits and unapproved side effects. On a hard blocker, stop immediately.
7. **Read the result** from `last.md` (Codex), `result` in `result.json` (Claude) or `response` in `result.json` (Antigravity). Take `Status`, `Outcome` and `Next step`. If they are missing, treat the run as unverified, not failed:
   - `DONE`: go to step 8.
   - `DONE_WITH_CONCERNS`: go to step 8 and verify each concern.
   - `NEEDS_CONTEXT`: answer from the repository or chat, or ask the user. Then send the answers as a resumed correction. Do not resend the unchanged brief.
   - `BLOCKED`: report the blocker and stop. Do not retry the same worker with the same brief.
8. **Verify it yourself.** The caller does not rely on the worker's report:
   - check scope with `git -C .delegate-code/<slug> status --short` and `git -C .delegate-code/<slug> diff HEAD` (which covers both unstaged edits and any manually staged files, while `git status --short` lists new `??` files), and confirm that `git status --short` in the main checkout shows no new changes;
   - list and review every changed file outside the brief's allowed file list, even when the edit looks harmless;
   - run the brief's check command in the worktree and compare it with the step 4 baseline;
   - if the diff touches any file the check depends on, review those edits first, report them, and confirm that no test was weakened, skipped or deleted;
   - review the diff against the brief.

   **Independent review.** The caller planned the task and is not neutral. If the user asks for an independent review, or the change is risky (security, data, public API), run `second-opinion` with a provider that is neither the worker nor you. Put the bundle in `.delegate-code/<slug>.review/`, next to the worktree and not inside it:

   ```sh
   R=.delegate-code/<slug>.review && mkdir -p "$R"
   cp "$TASK/brief.md" "$R/" && cp <worker final message> "$R/final.md"
   git -C .delegate-code/<slug> add -A && git -C .delegate-code/<slug> diff --cached > "$R/diff.patch"
   ```

   Ask the reviewer for two separate answers and one line:
   - **Brief**: met, not met, or cannot verify from the diff, for each done criterion.
   - **Findings**: Critical, Important or Minor with file and line, numbered across severities. Each Critical and Important finding is backed by a concrete failure case.
   - a `Not checked:` line.

   The runner's `bundle` writes the same three files without staging the worktree, so `git diff` there still shows the worker's changes. Run the review with `second-opinion --mode code-review`, which keeps the reviewer on the diff and the code it touches and tells it not to run tests; keep the runner's default timeout. If a signature or behavior changes, tell the reviewer to inspect connected callers and tests outside `diff.patch`. The reviewer reads them inside the worktree `.delegate-code/<slug>/`, not the main checkout. Before acting on a finding, confirm it in the code or with a failing test. Drop unconfirmed findings or label them unverified. Correct only confirmed Critical and Important findings and unmet criteria. List Minor findings in the report.

   **Correction and repeated-failure consult.** Compact what you send. Write `fix.md` (and any diagnostic prompt) as the exact failing assertion or error line, the confirmed findings with file and line, and the unmet done criterion. Leave out full logs, passing output, unconfirmed review prose and earlier diffs. Point to files by path instead of pasting them. If something misses the brief, send one short correction to the same session from inside the worktree. Use the resume command in `references/providers.md` with the same access mode. If the first run used a lower explicit effort and the CLI supports it, you may step up effort one level. After a long first run, `resume --fresh` sends the correction to a new session in the same worktree instead. After the correction, rerun `bundle --since-fingerprint <fingerprint of the reviewed bundle>`; `delta.patch` then holds only what the correction changed. If the worker still fails or repeats the same error, stop and report what is left. When an eligible third CLI (`second-opinion`, installed, not declined, and neither the worker nor you) is available, you may run one bounded read-only diagnostic consult on the brief, diff and error output before stopping. Never start an automatic fix-and-review loop.

   **Fingerprint the reviewed state.** After the worker exits and review is done, hash the whole worktree, untracked files included. Staging commits nothing. The runner's `bundle` writes the review bundle above and returns this hash as `fingerprint`:

   ```sh
   git -C .delegate-code/<slug> add -A && git -C .delegate-code/<slug> write-tree
   ```
9. **Report and apply on approval.** Report the worker, access mode, branch, worktree path, worker Status and Outcome, your check result, review findings, and fingerprint. Until the user approves, do not merge, commit, push or remove the worktree.
   - On approval, rerun the fingerprint command first. If the hash differs, stop, show what changed, and review again before applying. The runner's `apply --expected-fingerprint <hash> --confirm` does this check and the apply below in one call. The runner's `cleanup --confirm` does the removal step.
   - The worker does not commit, so `git merge delegate-code/<slug>` would bring in nothing. Apply the fingerprinted tree into the main checkout. It does not depend on the worktree index, which the runner's `bundle` leaves unstaged:

     ```sh
     git -C .delegate-code/<slug> diff --binary HEAD <fingerprint> | git apply
     ```
   - Rerun the brief's check command in the main checkout, because `HEAD` may have moved. If it fails, stop, keep the worktree and branch, and report the failure.
   - If it passes, run `git worktree remove --force .delegate-code/<slug>`. Remove `.delegate-code/<slug>.run` and any `.delegate-code/<slug>.review/` folder, then run `git branch -D delegate-code/<slug>`. Keep `$TASK` until the user is done with it.
   - Before creating any dependent worktree from `HEAD`, commit on the target branch (or commit in the worktree and merge). Also commit when the user asks for a commit.

## Boundaries

- One task per worktree, each on its own branch.
- The worker edits only inside its worktree. The caller does all merging.
- If whole-repo scanners pick up `.delegate-code/`, exclude it from test discovery or linters.
- Usage, quota and data handling follow the user's account for each worker service.
