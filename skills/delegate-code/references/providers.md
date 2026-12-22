# Worker CLIs, Flags and Troubleshooting

Load this reference before starting or resuming a worker in `delegate-code` step 6 or step 8. `scripts/run_worker.py` is the only way to launch a worker: it builds the commands below, runs them with an argument list (no shell), and owns the watchdog, run note and status classification. Do not run the worker CLIs by hand.

## Code Mode Runner

Run it from the repository root; `$SKILL` is this skill's folder:

```sh
# after `git worktree add` and the baseline check in step 4:
python3 "$SKILL/scripts/run_worker.py" start --slug csv-export --worker codex \
  --task-dir "$TASK" --existing-worktree --check-cmd 'npm test' \
  --allowed-path 'src/export/**' --allowed-path 'tests/export/**'
python3 "$SKILL/scripts/run_worker.py" start --slug parser --worker claude \
  --task-dir "$TASK" --existing-worktree --allow-preset read-only \
  --allow-tool "Bash(pytest tests/test_parse.py)" --check-cmd 'pytest tests/test_parse.py' \
  --effort medium --max-budget-usd 2
python3 "$SKILL/scripts/run_worker.py" start --slug retry --worker agy \
  --task-dir "$TASK" --existing-worktree --allow-tool pytest --check-cmd 'pytest tests/test_client.py'
# step 8, after reviewing the scope, the diff and any edits to the check's own files:
python3 "$SKILL/scripts/run_worker.py" check --slug csv-export
# the one allowed correction; parser was capped at $2, so name what is left of that cap:
python3 "$SKILL/scripts/run_worker.py" resume --slug parser --fix-file "$TASK/fix.md" \
  --effort high --max-budget-usd 0.5
```

- Without `--existing-worktree`, `start` creates the worktree and starts the worker at once, leaving no room for the step 4 baseline; use it only when the baseline was already recorded. `resume`, `bundle`, `apply` and `cleanup` refuse a path that is a symlink or not a registered worktree on `delegate-code/<slug>`.
- Repeat `--allowed-path '<pattern>'` on `start` to record the brief's scope. Patterns must be nonempty relative POSIX paths or globs without backslashes, parent traversal segments or control characters. Repeated slashes and leading `./` are normalized, and duplicates are removed in order. `*` and `?` match within one segment; a whole `**` segment matches zero or more segments, so `**/*.py` includes root files. The run note stores `allowed_paths` as a JSON array, and `resume` keeps it. Before starting, the runner refuses a conflict with another note whose pid is alive and whose scope overlaps: equal patterns, either pattern matching the other, or shared fixed directory prefixes of wildcard patterns. Prefix comparison is conservative. Finished and abandoned runs do not block a start. Omitted scope preserves legacy behavior.
- `status` returns clean repository-relative changed and untracked paths without changing the index. Both `status` and `bundle` include `allowed_paths` and sorted `out_of_scope_files` for nonempty scopes, and sorted `touched_check_files` when any exist. Check-file detection covers rules, common build and test configuration, files under `test/` or `tests/`, Python test names and `conftest.py`, plus names matching `*.test.*` or `*.spec.*`. Inspect these edits before running `check`.
- Restricted mode is the default; `--full-access` switches to the bypass flags and only after the user asked for it. `--allow-tool` is a Claude `--allowedTools` entry or an Antigravity program (`pytest` or `command(pytest)`); Codex rejects it. `--allow-preset read-only` adds `ls`, `wc`, `head`, `grep` and `rg` (no `tail`, since `tail -f` never exits; Claude also gets `git status`, `diff`, `log` and `show`; Antigravity rules match a whole program, so it gets no `git`) and adds nothing for Codex, whose sandbox already runs commands. `resume` keeps every stored entry.
- `start` reads `$TASK/brief.md` when `--brief-file` is omitted. The worker's prompt is that brief plus `Time limit: <seconds>s (the runner stops the process when this limit expires).` and, for restricted Claude, a one-line hint to use native file tools (`Read`, `Grep`, `Glob`, `Edit`, `Write`) and single Bash commands without `;`, `&&` or `<(...)`. For Codex and Claude the runner writes it to `$TASK/runtime-brief.md` and sends it on stdin; Antigravity gets it in `-p=`. `$TASK/brief.md` and the review bundle's `brief.md` keep the clean brief. Same-session `resume` sends `--fix-file` unchanged; `resume --fresh` prepends `$TASK/brief.md` and `allowed_paths` to `--fix-file` with the time limit (and restricted Claude hint), writes `$TASK/runtime-fix.md` for stdin, and keeps `$TASK/brief.md` and `--fix-file` untouched so a fresh restricted worker never has to read outside the worktree.
- `--check-cmd '<command>'` (one line, no control characters or line separators) is only stored in the run note; `start` and `resume` never run it, because the worker may have edited the files it runs (`Makefile`, tests, config) and it runs with the caller's permissions. In step 8, after reviewing the diff and those files, `check --slug <slug>` runs it (or its own `--check-cmd`) once with `/bin/sh -c` inside the worktree, stdin closed, in its own process group under `--timeout-seconds` (default 1800), and writes stdout and stderr to `$TASK/check.log`. It returns `status` `ok`, `failed` (exit 1) or `timeout` (exit 124) and `check` (`command`, `passed`, `exit_code`, `timed_out`, `log_path`), and records `last_check` for `status`; a new `start` or `resume` clears it. A failed or timed-out check also returns `failure_excerpt` (stdlib only; `check.log` and `last_check` stay as they are): ANSI codes and `\r` overwrites are removed, a log of at most 80 lines or 4,000 characters passes through, and a longer one keeps failing test headers, error and assertion lines, whole Python tracebacks (chained ones included), summaries and nearby context, ignores zero-result lines such as `0 failed`, keeps one copy of a repeated warning, and replaces each gap with `[N lines omitted; read <log>:L<a>-L<b>]` (1-indexed lines of `check.log`). A log with no error line keeps its head and tail. The excerpt is capped at 100 lines and 8,000 characters. While it runs, the run note holds its pid with run status `checking`, so `status` reports `running` and `resume`, `cleanup` and a second `check` refuse. A failing check never triggers a resume.
- `resume` separates timeout recovery from post-review correction under a per-delegation lock (`.delegate-code/<slug>.lock`): resuming a `timeout` run spends `timeout_resumes` (at most 1) and leaves the correction slot (`resumes`, at most 1) available for review fixes. A second call in either slot exits 2 with an error telling the caller to stop and report to the user.
- `resume` reuses the worker, `$TASK`, access mode, allowed tools, model, effort and check command from the run note, adds any new `--allow-tool` entries, and saves the session id the worker returns (Antigravity's new `conversation_id`). `resume --fresh` keeps all of that, starts a new session in the same worktree without needing a stored session id, and supplies the original brief and `allowed_paths` on stdin; use it after a long or timed-out run so a small continuation does not replay the whole session history.
- `start` records the worktree's exact starting commit as `base_commit`. `bundle` and `apply` refuse if worktree `HEAD` moved since `start`; legacy notes without `base_commit` use `HEAD`.
- `bundle` accepts `--task-dir` and refuses one that is not the run note's. It fingerprints through a temporary Git index, so the worktree's own index and `git diff` stay as the worker left them. Patch, file-list and stats diffs, including deltas, use `--no-ext-diff --no-textconv` to disable external helpers. It returns `diff_stats` from `git diff --no-ext-diff --no-textconv --numstat <base_commit> <tree>` (`files` sorted by `path` with `insertions`, `deletions` and `binary`, null counts for binary files, and `totals`) and `bundle_bytes`, the on-disk size of each file it wrote (`brief.md`, `final.md`, `diff.patch`, `manifest.json`, and `delta.patch` with `--since-fingerprint`). Patches are never trimmed. Pass `--delta-author caller` with `--since-fingerprint` when the caller made a local post-review edit so `manifest.json` records who wrote `delta.patch`.
- Every `.delegate-code/<slug>.review/manifest.json` is written atomically as sorted, indented JSON with a trailing newline. It holds `slug`, `worker`, `fingerprint`, `base_commit`, `since_fingerprint` (null initially), `changed_files`, `diff_stats`, `allowed_paths`, `out_of_scope_files`, `touched_check_files`, `base_rules_files`, `last_check` (a dict or null), and sorted `bundle_files` naming sibling review files written for this bundle. Scope and rules lists stay present even when empty. `bundle_files` includes `delta.patch` only for delta bundles and excludes the manifest itself.
- `--binary <path>` pins the worker binary; otherwise it is resolved on `PATH`, so a shell alias or function cannot add flags such as `--yolo`. `--timeout-seconds` defaults to 1800; on expiry the runner sends `SIGTERM`, then `SIGKILL`, to the worker's process group. Normal exits also clean up lingering descendants in that group. Run `start` and `check` in the background or with a host Bash tool timeout exceeding `--timeout-seconds` plus cleanup grace (allow at least 2 s and startup overhead).
- The JSON reply holds `status`, `exit_code`, `session_id`, `metrics` (this run), `runs` (every run's summary, oldest first), `worktree`, `branch`, `final_message_path`, `worker_log_path`, and the worker's `worker_status`, `outcome` and `next_step` (`null` when missing, so the run is unverified). Contract errors print `{"status": "error"}` and exit 2.

## CLI Flags the Runner Uses

Outputs go to `$TASK`: `events.jsonl` (Codex and Claude stdout), `result.json`, `last.md` (Codex) and `worker.log` (stderr). Confirm that each flag still appears in `<worker> --help` during preflight.

| Worker | Restricted | Full access | Resume | Final message and session id |
| --- | --- | --- | --- | --- |
| Codex | `codex exec --sandbox workspace-write --json -o $TASK/last.md -` | `--dangerously-bypass-approvals-and-sandbox` instead of `--sandbox` | `codex exec resume -c 'sandbox_mode="workspace-write"' ... <thread_id> -` (`resume` has no `--sandbox` flag) | `last.md`; `thread_id` of the `thread.started` event |
| Claude | `claude -p --permission-mode acceptEdits --allowedTools <entry> --output-format stream-json --verbose` | `--permission-mode bypassPermissions` | `--resume <session_id>` | `result` and `session_id` of the last `"type": "result"` line, which the runner copies to `result.json` |
| Antigravity | `agy --mode accept-edits --sandbox --settings '{"permissions":{"allow":["command(<program>)"]}}' --print-timeout <seconds>s --output-format json -p=<prompt>` | `--dangerously-skip-permissions` | `--conversation <conversation_id>`; a new `conversation_id` comes back each time | `response` and `conversation_id` in `result.json`; denials in `denied_actions` |

Claude's `stream-json` needs `--verbose` in print mode and makes `events.jsonl` grow while the worker runs. `is_error: true` or an error subtype such as `error_max_budget_usd` is a failed run even when the exit code is 0. Antigravity takes the prompt as the `-p` argument, not on stdin, and its allow rule matches the program name, such as `command(npm)` for `npm test`.

## Model and Effort Flags

Keep the user's default model and effort unless the user names a model or effort, or sets it in standing role preferences. Never edit the worker's config. The runner's `--model` and `--effort` map to:

- **Claude:** `--model <model>`, `--effort <low|medium|high|xhigh|max>`
- **Codex:** `--model <model>`, `-c model_reasoning_effort="<low|medium|high|xhigh|max>"`
- **Antigravity:** `--model <model>`, `--effort <low|medium|high|xhigh|max>`

On the single allowed correction pass (step 8), if the first run used a lower explicit effort and the CLI's `--help` supports an effort flag, you may step effort up one level (for example, `medium` to `high`) on that correction pass.

## Spend Cap

By default runs have no spend cap: on a subscription the user pays a flat fee, not per token, and the watchdog's time limit still stops a runaway run. Pass `--max-budget-usd <usd>` (Claude only) when the user gives a limit, or when the worker bills an API key per token and the user has not said to run without one. The run note records the cap, and `resume` refuses to run until you pass the remaining budget explicitly. Several delegations share one total: split it so the caps add up to no more than the user's limit. A run stopped by the cap is a failed run; report it as that and do not raise the cap without asking. Codex and Antigravity have no spend flag, so the time limit is their only cap; say so when the user asked for a spend limit.

## Status Classification

The runner returns one `status` per run, and every status but `ok` is a failed run with a non-zero exit code:

- `ok` (exit 0): exit 0 and a non-empty final message;
- `empty` (65): exit 0 but no final message;
- `timeout` (124): the watchdog limit expired;
- `permission` (77): Antigravity `denied_actions`, or both headless command denial markers in Antigravity's `worker.log` when the exit is non-zero or the final message is empty; stderr markers do not override a successful Codex or Claude answer;
- `refusal` (78): Claude `stop_reason` is `refusal`;
- `failed` (1): any other exit code, malformed JSON, or Claude `is_error: true`; read the tail of `worker.log`.

`status` reports progress while the worker runs: `steps` (Codex completed items or Claude assistant messages so far) and `last_event` from `events.jsonl`, plus `loops` only when the same canonical tool call ran 3 or more times with no file edit in between (`[{"tool", "sample", "count"}]`, highest count first). Shell commands match after dropping trailing `| head`/`| tail -n N` and collapsing bare numbers; `Grep` and `Glob` match on tool, pattern and path; `Read` matches on `file_path`; Claude blocks count once per `tool_use` id. `Edit`, `Write`, `MultiEdit`, `NotebookEdit` and Codex `file_change` reset the counts. Counts are observed calls only, never token or cost estimates. Antigravity writes `result.json` only at the end. Do not wait past the limit.

## Error Recovery

| Failure | Cause | Recovery |
| --- | --- | --- |
| `Operation not permitted` or connection errors | A sandboxed caller, such as Claude Code's sandbox or Codex in `workspace-write` without network, blocks the worker from writing its own state (`~/.codex`, `~/.claude` or `~/.gemini`) or reaching its service | Run the worker outside the caller's sandbox with the user's approval. |
| `model_not_found` or "not supported with a ChatGPT account" | An old binary earlier on `PATH` does not know newer models | Compare `which -a` results and their versions, pass the newest one with `--binary`, and tell the user which old binary shadows it. |
| Transport errors about unreachable MCP servers in `worker.log` | The worker's own config, not the run | Ignore them; judge the run by the exit code and the final message. |
| Status `timeout`, exit 124 | The watchdog limit expired | Read the tail of `worker.log` and report a failed run. |
| Entries in Antigravity `denied_actions` or another confirmed restricted-mode command denial | Restricted mode blocked a command the worker needed | Add the missing `--allow-tool` entry on the one correction pass only if that command is already within the user's authorization; otherwise stop and ask the user. |
| Exit 0 with an empty final message and no confirmed denial | The worker ended without answering | Read the tail of `worker.log`, classify the run as `empty` (a failed run) and report it; do not retry automatically or widen permissions. |
| Claude `is_error: true` or a subtype such as `error_max_budget_usd` | The run failed or hit its spend cap despite exit 0 | Report a failed run; do not raise the cap without asking. |
| `resume` exits 2 with "at most one correction resume" | The delegation already used its one correction | Stop and report what is left to the user; do not start a new delegation to get around the cap. |
| `check` with `passed: false` | The worker's change does not pass the brief's check | Start from `failure_excerpt`, read the `$TASK/check.log` lines its pointers name, confirm the failure yourself, and use the one correction or report. |
| `check` or `resume` exits 2 with "still running" | A worker or another `check` holds the delegation | Wait for it, using `status`; never clear the run note's `pid` by hand. |
