# Advisor Runner, Command Shapes and Audit Artifact

Load this reference when inspecting provider CLI flags, recovery behavior, or the audit artifact layout for `second-opinion`.

## Provider Command Shapes

`scripts/run_advisor.py` invokes these read-only commands through a native process API, omitting `--model` and `--effort` unless passed to the runner:

```bash
claude -p --permission-mode plan --output-format json \
  [--strict-mcp-config --setting-sources project,local] \
  [--model <model>] [--effort <level>] [--resume <session_id>]
# prompt piped on stdin
```

```bash
agy --mode plan --sandbox --print-timeout 600s \
  --output-format text [--model <model>] [--effort <level>] -p="<final prompt>"
```

```bash
codex exec --sandbox read-only --ephemeral --json \
  [--model <model>] [-c model_reasoning_effort="<level>"] -
# prompt piped on stdin
```

The runner's boolean `--isolated` flag defaults to false and affects only Claude. It adds `--strict-mcp-config` and `--setting-sources project,local` on the first attempt and any retry. The child receives a copy of the current environment without `CLAUDE_CODE_PLUGIN_DIRS`, with `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1` and `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`. This disables configured MCP servers, plugin directory injection, CLAUDE.md loading and automatic memory while retaining project and local settings, plan permissions, JSON output, model, effort, resume and OAuth or subscription login. Never pass `--bare`, which breaks subscription OAuth login. Without isolation, or with Codex or Gemini, the child inherits the environment unchanged.

Codex JSONL is recognized only when an object has a string `type` beginning with `thread.`, `turn.` or `item.`, or equal to `error`. Other output is preserved as plain text, including unrelated JSON. The latest `item.completed` agent message supplies the answer. Completed turns are counted, and their reported input, cached input and output tokens are summed. Cost and cache write tokens remain null. The artifact's token total adds input and output tokens only for Codex, because cached input is already included; other providers also add separately reported cache reads and writes.

Every Codex `turn.failed` makes the attempt fail. An `error` event also fails unless a subsequent completed agent message and completed turn recover it. A timeout retains its status even if failure events were emitted.

Never replace the runner with `eval`, interpolate the prompt into a shell program, enable dangerous permission bypasses, or allow the advisor to write to the workspace. Remove only the temporary task and prompt files after the runner exits.

## Status Classification and Recovery

The runner prints a JSON result and returns one of these statuses:

- `ok`: completed non-empty response.
- `timeout`: the bounded execution expired; partial output is preserved.
- `empty`: the CLI exited successfully without a response.
- `protocol`: a confirmation request, a short opening plan-only preamble, or a code review missing the case-insensitive `Not checked` marker (plain text, bold label or Markdown heading). Replies over 2,000 characters are checked for blocking confirmation questions in their trailing 600 characters, excluding verification advice such as "please confirm" or "once you confirm". Opinion-mode numbered plans are accepted. Code reviews must end with verification gaps or `Not checked: none`.
- `permission`: Antigravity auto-denied a command because headless mode could not prompt. Both denial markers must occur in stderr, with a non-zero exit or empty stdout, and provider `gemini` (or the legacy unspecified provider). Successful non-empty Claude and Codex answers are unaffected.
- `refusal`: Claude's safety classifier declined the request (`stop_reason: "refusal"` in its JSON). A common benign cause is a prompt asking it to write out its internal reasoning; remove that and rerun only on the user's request.
- `failed`: missing dependency, unsafe artifact path, non-zero CLI exit, or another execution failure.

Recovery boundaries:

- On `protocol`, the runner retries at most once with a corrective non-interactive prefix and, in code-review mode, a `Not checked:` reminder. Do not answer the advisor's confirmation request.
- For `gemini`, the runner asks for native read-only file tools and no terminal commands in the first prompt, because headless Antigravity denies commands.
- On `permission`, the runner retries at most once with a command-free correction: use native read-only file tools and supplied context, state uncertainty where evidence is unavailable, and return the completed opinion without requesting permissions. Recovery must not edit Antigravity settings, add allow rules, switch providers, drop sandbox mode, or use `--dangerously-skip-permissions`. If the retry is also permission-blocked, preserve both attempts, return `permission`, and report that an exact command grant requires explicit user authorization.
- Do not retry `empty`, `timeout`, `refusal`, or `failed` automatically.
- Attempt 1 and any retry share one monotonic timeout deadline. A retry gets only the remaining budget; fewer than 5 s remaining preserves Attempt 1 and its status without launching another process. Provider timeout flags round remaining seconds up; the runner enforces the exact remaining budget.
- On timeout and normal exit, the runner cleans up lingering members of the CLI's process group with SIGTERM then SIGKILL, allowing about 1.5 s grace on timeout and 0.2 s on normal exit, and returning immediately when the group is gone. Pipe draining after timeout is bounded; escaped children holding pipes cannot block completion. Allow host Bash timeout headroom for cleanup and artifact writing: run in the background when supported, or if the foreground tool cap is at or below the runner's 600 s default, pass `--timeout-seconds` at least 30 s below that cap.

## Error Recovery

| Failure | Cause | Recovery |
| --- | --- | --- |
| Runner refuses to run before invoking the provider | The artifact path fails `git check-ignore` because `.second-opinion/` is not ignored | Ask the user once, add the working folders to the exclude file as shown below, then rerun. |
| `failed` with a missing dependency | The provider CLI (`claude`, `agy` or `codex`) is not on `PATH` | Report the missing CLI; use another installed provider only if the user agrees. |
| `timeout` | The bounded execution expired | Report the partial output preserved in the artifact; rerun with a narrower prompt only on the user's request. |
| `permission` after the single retry | Headless Antigravity denied a command twice | Preserve both attempts and report that an exact command grant requires explicit user authorization. |
| `refusal` | Claude's safety classifier declined, often because the prompt asked it to write out its internal reasoning | Remove that request and rerun only on the user's request. |

## Ignore Working Folders and Save the Artifact

Artifacts are saved under:

```text
<repo-root>/.second-opinion/second-opinion-<provider>-<slug>-<UTC timestamp>.md
<repo-root>/.second-opinion/second-opinion-<provider>-<slug>-<UTC timestamp>.log
```

Use a filesystem-safe lowercase slug and a UTC timestamp such as `20260825T143000Z`. Before invoking the provider, the runner requires the final artifact path to pass `git check-ignore`; it refuses to run otherwise. Keep `.second-opinion/` local and ignored by Git. If it is not ignored, ask the user once whether to ignore both working folders of these skills in this repository, so `delegate-code` will not ask again. On a yes, add the missing ones to the untracked exclude file (or to `.gitignore` if the user prefers):

```sh
for d in .second-opinion .delegate-code; do
  git check-ignore -q "$d/x" || echo "$d/" >> "$(git rev-parse --git-path info/exclude)"
done
```

The review (`.md`, `artifact` in the JSON reply) contains:

1. Original user task
2. Provider, classified status, attempt count, final exit status, wall seconds, any CLI-reported usage (`turns`, `tokens`, `cost_usd`), session id and the raw log's name
3. Action item
4. The final attempt's stdout verbatim, fenced

The raw log (`.log`, `raw_log` in the JSON reply) contains:

1. Provider and final prompt
2. Exact CLI command shape, excluding secrets
3. Status, exit status, wall seconds, raw stdout and raw stderr of every attempt

The runner refuses a symlinked `.second-opinion/` or artifact name and verifies directory containment. It reserves both names with exclusive, no-follow creation and `0600` permissions, rolling back a partial reservation on collision; concurrent runs and leftover files cannot overwrite or mix pairs. It creates temporary files with exclusive, no-follow creation and `0600` permissions through the opened directory descriptor. Each final file replaces only its verified reservation atomically. It publishes the review before the raw log, so a failed review publication leaves no orphan log. A later log failure can leave a review without its log.

`--mode code-review` adds a scope paragraph after the completion-authority prefix: the diff and the code it touches, connected code only where behavior changes, no tests, builds, linters or installs, and the required `Not checked:` ending. Preserve raw output verbatim. Clearly label any summary written by the current agent so it is not confused with the advisor's words.
