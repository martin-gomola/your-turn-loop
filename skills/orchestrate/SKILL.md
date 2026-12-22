---
name: orchestrate
metadata:
  version: "0.6.4"
description: Takes one goal with several parts, splits it into tasks, assigns a worker and reviewer among the local Codex, Claude Code and Antigravity CLIs and routes images, then runs the Your Turn Loop skills to the end without the user pasting between agents. Use when the user has a multi-task goal to coordinate across agents, names roles such as "worker codex, reviewer claude", or asks the agent to orchestrate. Avoid for a single brief, one read-only review, one delegation of one scoped task, an image alone, or work the current agent should do itself.
---

# Orchestrate

Use this workflow as the entry point of the Your Turn Loop. The orchestrator
(the calling agent) keeps the plan, the reviews and the decisions; other local
agents do the work. It composes the companion skills and does not restate
their rules. When a step names a skill, follow that skill. The orchestrator
needs the companion skills it uses, and the agents' CLIs installed and signed
in. It installs nothing and never reads or prints credentials.

## Roles

| Role | Does | Can be | Through |
| --- | --- | --- | --- |
| Worker | Writes code in its own worktree | `codex`, `claude` or `agy` | `delegate-code` |
| Reviewer | Gives a read-only review of a plan or diff | `claude`, `codex` or `gemini` (`agy`) | `second-opinion` |

Worker and reviewer are delegated roles, and their own skills' rules apply.
Neither role is ever the agent you are running in. Cursor orchestrates but is
never a worker or reviewer. For each task, the reviewer is neither that task's
worker nor you.

Images are not a delegated role. If you have your own image tool, Codex
included, make them with it. Without one, hand them to a local Codex through
`codex-image`.

Resolve roles once per goal (a single pair or per-task routing) through rules
1, 2 and 3 in this order:

1. **The request.** Use roles the user names, such as "worker: codex, reviewer:
   claude", per-task overrides such as "core: claude, tests: codex", or
   optional model and effort hints such as "worker: codex (medium), reviewer:
   claude (sonnet, high)".
2. **Standing preference.** Otherwise use a `Your Turn roles` line or block in
   the agent's instructions (`AGENTS.md`, `CLAUDE.md` or global rules), either
   a single pair (`Your Turn roles: worker codex, reviewer claude`) or per-task
   routing by work type, with optional model and effort hints in parentheses.
   Say where the roles came from.
3. **Proposal.** Otherwise propose, from the installed CLIs, the ones that
   suit the task and keep the boundaries above: a worker among `codex`,
   `claude` and `agy` that is neither you nor Cursor, and a reviewer among
   `claude`, `codex` and `gemini` that is neither that worker, nor you, nor
   Cursor. Ask the user once and wait for the answer before the first
   delegation, because roles decide whose quota and judgment the goal uses.

When a per-task worker matches the default reviewer, swap that task's reviewer
to the other configured agent so every task keeps an independent reviewer
without asking again.

If no hint is given, keep each CLI's default model and effort. Pass optional
model or effort flags only after you confirm them in that CLI's `--help`.

If the user names only one role, such as the worker, and the other is not in
standing instructions, propose the missing role under rule 3. Wait once for
the user before the first delegation.

If a named role breaks a rule above or its CLI is missing, tell the user which
and ask. Do not swap in another agent without the user's approval.

## Workflow

Keep the goal, the done criteria and what is out of scope in view; they are
what the final report is judged against. Sequence work freely except where
the order below matters, for the reason given.

1. **Goal and plan.** State the goal, the done criteria and what is out of
   scope in a few lines. Settle roles before the first delegation, so no work
   runs under an agent the user has not accepted. Split the goal as
   `delegate-code` describes under "Several delegations". For two or more
   code tasks, keep its `plan.md`, so later tasks and the report share one
   record. Write the goal, the done criteria and what is out of scope at the top of that `plan.md`. Each
   delegated task costs a brief, a worktree, a worker run and a review, and
   uses the user's quota. Delegate a part only when it is independent of the
   others or too large to review as one diff.    Keep tightly coupled or small
   parts in one task, or do them yourself as local. Do not split a feature and
   its basic proving unit test into two worktrees just to swap workers;
   separate tests into their own task only when they are a standalone suite,
   regression pass or independent work. Give each task its kind
   (code, image, review, or local for a task you do yourself) and, for code,
   its worker and reviewer. Show the plan and roles to the user in a short
   table. If no role waits on the user, start.
2. **Brief each task.** When `orchestrate` composes `delegate-code`, this
   rule replaces its use of `what-to-ask` whenever installed: use `what-to-ask`
   when you turn rough or ambiguous notes into a brief, and write `brief.md`
   directly when the goal, scope and check are already clear. Either way,
   `delegate-code` sets the brief's format and required contents, and you
   carry in the progress notes it keeps from earlier tasks.
   Pass its file list as repeatable `--allowed-path` entries to `start`, and include the bundle's `manifest.json` in the review handoff for scope and check-file flags. When parallel tasks share a contract boundary (such as code and docs/skills), mark them as one coupled merge group in `plan.md`, include the sibling scope in each brief and review handoff, and merge them together.
3. **Run each task** once what it depends on is in place:
   - code: `delegate-code` with the task's worker. Commit every prerequisite
     task on `HEAD` before you start a dependent worktree, because a
     worktree only sees what `HEAD` holds;
   - image: your own image tool, or `codex-image`;
   - review of a plan or design before building: `second-opinion` with the
     reviewer;
   - local: do it yourself.
4. **Review and stuck-worker consult.** Before you ask for merge approval,
   follow `delegate-code`'s verification for every code task. Then run its
   independent review through `second-opinion` with that task's reviewer
   resolved above, so the judgment comes from neither the planner nor the
   worker. If you have no reviewer,
   because no eligible third CLI is installed or the user declines one, run
   that review only when the change is risky. When a correction changes more
   than a few lines and you have a reviewer, you may run one delta review in
   `--mode code-review` on the `delta.patch` that `delegate-code`'s
   `bundle --since-fingerprint` writes, not on the whole diff again. It is
   one pass per correction, never a loop. Carry prior addressed, deferred and
   refuted findings with evidence; reopen them if the correction touched
   supporting code. If the worker edited rules files, include their pre-worker
   copies exported by `delegate-code`'s `bundle` under
   `.delegate-code/<slug>.review/base-rules/`. Allow host Bash timeout headroom: run scripts in the background when supported and keep the runner's 1800 s default for workers; lower `--timeout-seconds` only when a foreground tool cap is at or below the runner's default, to at least 30 s below that cap. When the caller applies a local post-review edit before a delta review, pass `--delta-author caller` to `bundle`.
   If a worker repeats the same
   failure after a correction and you have a reviewer, run one bounded
   read-only diagnostic pass through `second-opinion` on the brief, diff and
   error output. Then stop and report to the user. Report the reviewer's
   answer as `second-opinion` requires.
5. **Stop only when the user must act**, because each of these needs a human
   choice or permission. The companion skills' own preflight and access gates
   still apply, such as confirming overlapping uncommitted edits before a
   worktree, approving `.delegate-code/` or `.second-opinion/` ignore setup,
   or approving full access or a spend cap:
   - to confirm proposed roles, or to name a role whose CLI is missing;
   - for a decision that changes the result;
   - for a worker's `NEEDS_CONTEXT` question that the repository and this
     chat cannot answer;
   - to approve a merge. Merge nothing until the user approves it. Start a
     dependent task only after you merge every task it depends on. Bundle
     post-merge verification or local restarts that `AGENTS.md` authorizes
     into this one approval instead of a second approval turn;
   - before a step with an outside effect: push, release, deploy, delete, or a
     message or post;
   - after a failed, `BLOCKED` or out-of-quota run. Handle it as
     `delegate-code` says.

   Once the roles are settled, these steps need no approval: reading the
   repository, writing plans and briefs, starting delegations in restricted
   mode, running checks, reading diffs, running read-only reviews and
   diagnostic consults, and sending each task's one correction.

   Diagnose ordinary obstacles and work through them instead of stopping
   early. Ordinary obstacles are missing local context answerable from the
   repo and transient tool glitches safe to retry. On a deliberate hard
   blocker above, stop immediately. While one task waits on merge approval or
   user input, keep running any other independent tasks and their reviews
   before pausing. The user can then review and approve ready tasks together.
   Otherwise keep going until every task is ready to merge, merged, failed,
   blocked or waiting on the user.
6. **Report** one table for the goal.
   When `plan.md` exists, judge its done criteria against each code task's brief and worktree, including a task that is ready to merge and not yet on `HEAD`. A criterion that no brief states is one more table row with status `not started`. Do not start that row. Add no such row when every criterion is already stated in some brief. Skip this judgment while any planned code task is failed, blocked or still running, and name that task in the table.

   | Task | Agent and role | Status | Check | Metrics | Left for you |
   | --- | --- | --- | --- | --- | --- |

   Status is merged, ready to merge, failed, blocked or not started. Metrics
   is the runner's `metrics` in one short cell, such as `312s, 14 turns, 1.2M
   tok, $0.84`. Keep only what the runner reported, or write `-` when it
   reported nothing. After a correction pass, list every run from `runs`
   (initial + correction), not only the last. If the `your-turn-handoff` block
   is installed, end with it, and put the action that unblocks the most work
   as `Next step`. That block is the thread's only human handoff: finished
   workers return `Next step: none`.

## Boundaries

- Work moves only through the agents' CLIs, their worktrees and the files the
  companion skills write. No skill types into another agent's chat or reads its
  history, and none uses the Your Turn inbox to pass messages.
- Tasks the user wants you to do yourself stay with you.
- If a companion skill is not installed, the orchestrator does not replace it
  from memory. Name the missing skill, skip that kind of task, and tell the
  user how to install it.
- Data and quota follow each companion skill's own boundaries.
