---
name: second-opinion
metadata:
  version: "0.13.0"
description: Asks Claude, Anthropic, Codex, OpenAI, Gemini, Google, or Antigravity through installed local CLIs and saves a repository-local audit artifact. Use for an explicitly requested external-model second opinion, critique, brainstorm, review, or research pass.
---

# Second Opinion

Requires Python 3, Git and the explicitly selected authenticated CLI. Requests send the scoped prompt to that provider; audit artifacts stay in the target repository.

Use the Claude, Codex or Antigravity CLI as a focused external advisor. Keep execution local, read-only, independent of OMX, and auditable. The caller is the agent running this skill; the advisor is the external model; the runner is `scripts/run_advisor.py`. Read `references/runner-and-artifact.md` when you need exact provider CLI shapes, status recovery rules, folder-ignore setup, or the audit artifact layout.

## Usage

```text
$second-opinion claude <question or task>
$second-opinion gemini <question or task>
$second-opinion codex <question or task>
```

Natural-language requests such as "ask Claude", "ask Codex", "ask Gemini", or "get an external second opinion" use the same workflow.

## Select the Provider

- Use `claude` when the user names Claude or Anthropic.
- Use `codex` when the user names Codex, OpenAI, or GPT.
- Use `gemini` through the `agy` binary when the user names Gemini, Google, or Antigravity.
- If the user asks for a second opinion without naming a provider, pick an installed provider that fits the task and state the choice.
- When the user names a provider explicitly, never substitute another one. Never ask the agent you are running in; a second opinion comes from a different model.
- Never use the deprecated `gemini` binary, an OMX command, MCP, or web search as a silent fallback.

Check only the selected binary (`command -v claude`, `command -v codex`, or `command -v agy`). If it is missing, stop and report it. Do not install software or switch providers unless the user asks.

## Build the Prompt

Include:

1. The user's exact objective and requested provider.
2. The exact review target: uncommitted changes, a named base branch, one commit, specific files, a plan or architecture document, or supplied text.
3. The minimum local context needed to answer well.
4. The expected output shape. Ask for concise, evidence-backed findings. Add no arbitrary word or token budget unless the user asks for a bound. Preserve the full raw output in the artifact.
5. A requirement to separate evidence, inference, and uncertainty. Ask for conclusions with their evidence, not a written-out chain of reasoning. Some providers decline prompts that ask them to reproduce internal reasoning.
6. For code or a diff, ask the advisor to check connected callers, tests and config where behavior changes, and what the layer below actually does. Scrutinize fallbacks that silently swallow failures. For deletions or dead-code claims, verify callers and compatibility obligations before recommending removal.
7. The checks the caller already ran on the target, each with its exact command and result, labeled "reported by the author, not rerun". Ask the advisor to treat these as reported evidence. Ask the advisor to say if the target suggests a check is missing or would not cover the change.
8. This completion-authority prefix:

```text
This read-only review is already authorized. Begin immediately; do not present a plan and do not ask for confirmation. Return the completed review in this response. Do not modify files or external systems.
```

When the user supplies a ready prompt (such as one drafted with `what-to-ask`), keep its task, scope, and constraints as written. Add only the missing items above.

When the review covers files prepared by another skill (such as a `delegate-code` brief, worker output and diff), place them in a Git-ignored repo-local folder such as `.delegate-code/<slug>.review/`. Sandboxed providers then read them with native file tools, and large diffs stay out of CLI arguments.

If the review target is not established, do not assume `main`, the current branch, or the entire repository. When different targets would materially change the review, ask the user one short question. Exclude secrets, credentials, auth files, unrelated content, and out-of-scope private data.

## Run the Advisor

Use `scripts/run_advisor.py`. Write UTF-8 task and prompt files in a temporary directory using a native filesystem API (no shell interpolation), then run:

```bash
python3 <skill-dir>/scripts/run_advisor.py \
  --provider <claude|codex|gemini> \
  --repo-root <repo-root> \
  --task-file <task-file> \
  --prompt-file <prompt-file> \
  --timeout-seconds 600 \
  [--model <model>] \
  [--effort <low|medium|high|xhigh|max>] \
  [--mode code-review] \
  [--isolated] \
  [--resume <session_id>]
```

The optional `--isolated` flag defaults to false. For Claude, it limits settings to project and local sources, disables configured MCP servers, plugin directory injection, CLAUDE.md loading and automatic memory, and preserves OAuth or subscription login. It applies to the first attempt and any retry. Codex and Gemini are unchanged by this flag. See `references/runner-and-artifact.md` for the exact command and child environment.

Codex runs with `--json`. The runner extracts the latest completed agent message and sums CLI-reported turns, input tokens, cached input tokens and output tokens across completed turns. Cached input is already included in Codex input tokens, so the artifact token total counts it once. Unreported cost and cache writes stay null; plain-text output remains supported.

For a review of a diff or a `delegate-code` bundle, pass `--mode code-review`. The runner then tells the advisor to stay on the diff and the code it touches and not to run tests, builds or installs, which is what usually makes a review time out. Keep the 600 s default when the host permits.
Allow host Bash timeout headroom for cleanup and artifact writing: run in the background when supported, or if the foreground tool cap is at or below the runner's 600 s default, pass `--timeout-seconds` at least 30 s below that cap.

Keep each provider's default model and effort unless the user names them or sets them in standing role preferences. Pass only flags supported by the installed CLI's `--help`. After the runner exits, remove only the temporary task and prompt files.

Before invoking the provider, the runner requires the candidate artifact path `<repo-root>/.second-opinion/...` to pass `git check-ignore`. If that check fails, ask the user once to ignore both `.second-opinion/` and `.delegate-code/` (see `references/runner-and-artifact.md`).

### Continue a Claude Conversation

Every Claude result includes `session_id` in the runner's JSON and artifact. For a user-requested follow-up in the same conversation, rerun the runner with `--resume <session_id>` and a prompt containing only the follow-up. Keep the latest `session_id`. Use `--resume` only with a `session_id` returned by an earlier `second-opinion` call in this repository. `gemini` (text output) and `codex` (`--ephemeral`) always start fresh.

## Interpret the Status and Synthesize

For a review or critique, ask the advisor for a compact Markdown contract:

- findings with file/source evidence and severity (`Critical`, `Important` or `Minor`), framed as problem -> concrete impact -> smallest requested change, with explicit no-change boundaries;
- findings numbered sequentially across severities, so the caller and user can refer to them by number;
- uncertainties;
- an overall assessment;
- a final `Not checked:` line naming relevant verification gaps, or `Not checked: none`.

If the target includes a task brief (such as a `delegate-code` diff), add a separate question. Ask whether each done criterion is met, not met, or cannot be verified from the diff. For brainstorming or research, adapt the fields to the deliverable.

Define the severities in the prompt:

- Ground severity in supported consequence, not wording or category: give the input or state and what breaks.
- `Critical` requires a concrete scenario causing data loss, a security hole, or action without user approval.
- `Important` requires a real defect with concrete impact; vague worries and style taste do not qualify. Wording, duplication and polish without a supported defect are `Minor`.

The runner writes two files: the review (`artifact`, `.md`) with the status, action item and the final answer verbatim, and the raw log (`raw_log`, `.log`) with the prompt, command and every attempt's stdout and stderr. Read the review first; open the raw log only to diagnose a status other than `ok`. Return a short synthesis to the parent chat:

- **Verify before recommending:** if the advisor contradicts local evidence, distinguish both positions. Verify the disputed claim before recommending action. Escalate unresolved high-impact disagreements or an exhausted recovery attempt to the user, with the evidence and the smallest next check.
- **Preserve every verdict:** report the verdict for every finding or proposal, not a subset. An "agree with changes" or "modify" verdict is approval with a change, not a rejection. If the caller rates a finding's severity differently after checking the files, report both ratings side by side (the advisor's and the caller's) with a one-line reason. Never replace the advisor's rating silently.
- **Keep order separate from scope:** a priority, order or "do first" answer sequences the endorsed items; it never drops the rest. When asking the advisor to prioritize, ask for an order over endorsed items, not a choice of which to keep.

The runner returns `ok`, `timeout`, `empty`, `protocol`, `permission`, `refusal`, or `failed` (see `references/runner-and-artifact.md` for recovery details). The runner retries `protocol` and `permission` at most once safely. It never auto-retries `empty`, `timeout`, `refusal`, or `failed`.

## Verify and Return

- Require `status: ok`. A zero exit code with `empty`, `protocol`, `permission`, or `refusal` is not success.
- Confirm the review and raw log exist under `<repo-root>/.second-opinion/`.
- Treat the external answer as advisory. Before acting, verify material claims against local files, official docs, or runtime evidence.
- Return the provider, concise result (listing every finding's verdict, with any suggested order separately), artifact path, and any verification gap.

Stop after delivering the opinion and artifact, unless the user also asked to implement its recommendations or an approved quality-gate workflow applies. Do not start an automatic fix-and-review loop.
