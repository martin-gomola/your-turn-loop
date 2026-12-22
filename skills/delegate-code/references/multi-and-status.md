# Multi-Delegation Plans and Status Checks

Load this reference when checking running or leftover delegations in `.delegate-code/`, or when splitting one request into two or more delegations.

## Check on Delegations

When the user asks how a delegation is going, or what is left in `.delegate-code/`, run the runner's read-only `status`; it reads each `.delegate-code/*.run` note and its worktree and changes nothing.

- **Progress.** Report `elapsed_seconds` and `changed_files`, which work for every worker. For Codex and Claude, `status` also reports `steps` and `last_event` from `$TASK/events.jsonl` while the worker runs; give the last step in plain words, such as "ran the tests" or "edited src/list.py". When `loops` appears, say which call repeated and how often (for example "re-ran `pytest -x` 5 times without an edit"). Antigravity writes `result.json` only at the end, so changed files are its only progress signal.
- **State.**
  - `running`: the run note's `pid` is alive (the worker's, or a step 8 `check` with `run_status` `checking`);
  - `finished`: no live process, and either a nonempty final message (`last.md` or `result.json` in `task`) or a valid `applied_fingerprint` in the run note, even after `$TASK` is deleted or the timeout passes;
  - `abandoned`: no live process, no final message, and the time limit has passed;
  - `unknown`: anything else, including a worktree with no note. Never call it abandoned without that evidence.
- **Cleanup.** List what each finished or abandoned worktree holds (changes, commits, or nothing) and offer to review, keep, or remove it. Remove it only with `cleanup --confirm` after the user approves; `cleanup` refuses `running` and `unknown` delegations.

From the repository root, `$SKILL` being this skill's folder:

```sh
python3 "$SKILL/scripts/run_worker.py" status                 # every delegation; changes nothing
python3 "$SKILL/scripts/run_worker.py" status --slug csv-export
python3 "$SKILL/scripts/run_worker.py" check --slug csv-export    # after reviewing the diff and check-file edits
python3 "$SKILL/scripts/run_worker.py" bundle --slug csv-export   # review bundle + fingerprint
python3 "$SKILL/scripts/run_worker.py" apply --slug csv-export \
  --expected-fingerprint <hash from bundle> --confirm        # only after the user approves
python3 "$SKILL/scripts/run_worker.py" cleanup --slug csv-export --confirm
```

`status` reports each delegation's `state`, `elapsed_seconds`, `changed_files`, `last_check` after a `check` (a later `start` or `resume` clears it), and, for Codex and Claude, `steps` and `last_event` (type and a short summary from `events.jsonl`), plus `loops` only when a tool call repeated 3+ times with no file edit between. `check` adds `failure_excerpt` with exact `check.log` line pointers when it fails, and `bundle` adds `diff_stats` and `bundle_bytes` for triage. `state` follows the rules above exactly; `run_status` (`ok`, `failed`, `timeout` and so on) alone never makes a run `finished`, so a recent failed run without a final message or applied fingerprint stays `unknown` until its time limit passes. `bundle` and `apply` bind the fingerprinted tree to the worktree's starting `base_commit` and refuse if worktree `HEAD` moved; legacy notes without it use `HEAD`. Patches use `git diff --no-ext-diff --no-textconv --binary <base_commit> <tree>`; file lists, stats and deltas also disable both helpers. Later index edits cannot change what was reviewed. `apply` fails without touching the main checkout when the fingerprint differs; it never removes the worktree, so rerun the check command in the main checkout before `cleanup`. `cleanup` refuses `running` and `unknown` delegations and also removes `<slug>.lock`.

`bundle` refreshes `.delegate-code/<slug>.review/base-rules/` with pre-worker bytes of changed repository rules that existed at `base_commit`. Its JSON includes sorted `base_rules_files` only when files were exported. New rules have no base copy; a later bundle removes stale snapshots and refuses a symlinked `base-rules` directory. For delta review, use `bundle --since-fingerprint <reviewed hash>`, pass `delta.patch`, prior addressed, deferred and refuted findings with evidence, and the `base-rules/` files listed in `base_rules_files`. Reopen a prior disposition when its supporting code changed.

`status` lists clean repository-relative paths for tracked changes and every untracked file, without mutating the index. Pass repeatable `start --allowed-path '<pattern>'` entries from the brief to enable `allowed_paths` and sorted `out_of_scope_files` in both status and bundle output. Both also flag sorted `touched_check_files` when test, build, configuration or rules files changed. Review those edits before `check`. Every bundle writes `manifest.json` with the fingerprint, base and prior fingerprints, worker, changed files, diff stats, all scope and rules lists, last check result and sorted sibling bundle filenames; include it in the reviewer handoff for initial and delta bundles.

`resume` preserves prior `last.md` and `result.json` on starting-note or pre-launch failure, but discards them once a worker runs and clears any prior applied fingerprint. Successful `apply` attempts to write `applied_fingerprint` under the delegation lock only when a regular non-symlink `.run` exists; a bookkeeping `OSError` does not fail the apply. Missing `$TASK` or `.run` still permits applying. With no `.run`, status remains `unknown`.

Run `start` and `check` in the background or give the host Bash tool a timeout exceeding `--timeout-seconds` plus cleanup grace. The runner cleans up lingering descendants in its process group after both normal exits and timeouts.

## Several Delegations

**Split only when it pays.** Keep a request as one delegation when one worker can finish it within the watchdog limit and its parts share most of their files. Split it when the parts touch separate files and can run in parallel, or when one run would be too large to review as one diff. Each extra task costs a brief, a worktree and a review, so do not split for neatness.

When one request becomes more than one delegation, create one shared plan directory (`mktemp -d`, use its absolute path as `$PLAN`) and write `$PLAN/plan.md` before any worktree exists. List each task with its slug, its files (the same list its brief carries) and the slugs it depends on. Give each task its own `$TASK` directory, such as `$PLAN/<slug>/` or a separate `mktemp -d`, so parallel tasks never overwrite each other's `brief.md`, `last.md`, `events.jsonl`, `result.json`, `worker.log` or `diff.patch`.

- If two tasks list the same file, make one depend on the other. Never run them at the same time.
- Give each task repeatable `--allowed-path` entries matching its brief. The runner rejects overlap with another scoped delegation whose pid is alive, including glob matches and conservative wildcard directory-prefix overlaps. Finished and abandoned delegations do not reserve scope. `resume` keeps the stored patterns; consult `manifest.json` for the reviewed scope and any violations.
- Every worktree branches from `HEAD`. A task with no dependencies starts from `HEAD` as it is. A dependent task starts only after each task it depends on is reviewed and committed on the target branch, so its worktree, created from `HEAD`, sees their code. An applied but uncommitted change is not in `HEAD`.
- Run independent tasks in parallel, each through steps 2 to 9 on its own. If two parallel tasks share a contract boundary (such as code and docs/skills), mark them as one coupled merge group in `plan.md`, state the sibling task's scope and shared contract in each brief and review handoff so reviewers distinguish sibling dependencies from bugs, and apply both together on approval. If one task is waiting on merge approval or user input, keep running any other independent tasks and their reviews before pausing, so the user can review and approve them together.
- If a task fails or is blocked, do not start the tasks that depend on it. Report them as not started.
- **Progress notes.** When a task is committed, fails or is blocked, add one line under `## Done` in `plan.md`: the slug, its state, and what a later task must know, such as a new function name, a changed interface or a trap the worker hit. Before you write a dependent task's brief, read those lines and put the ones it needs into the brief. Its worker cannot see the earlier runs.
