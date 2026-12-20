<div align="center">

# Your Turn Loop

<p align="center"><strong>A handoff protocol for working across AI coding agents.</strong></p>

![Portable skills · SKILL.md](https://img.shields.io/badge/Portable%20skills-SKILL.md-56645f)
![No MCP required](https://img.shields.io/badge/No%20MCP-required-2f7a6b)

[Get started](#get-started) · [Cross-agent loop](#cross-agent-loop) · [Measured results](#measured-results) · [Help](#help)

</div>

The companion skills for [Your Turn](https://github.com/martin-gomola/your-turn),
for developers who work with more than one AI coding agent. Write a brief
another agent can act on, delegate it, and get back a result that ends with the
same two lines in every agent:

```text
**Outcome:** The CSV export includes only the filtered rows; relevant tests passed.

**Next step:** none
```

That [your-turn-handoff](docs/handoff.md) format is the protocol. Paste it into
any agent and the next brief starts from a settled result, not a retold chat.
The [protocol spec](https://martin-gomola.github.io/your-turn-loop/spec.html)
defines each field for agents and for tools that read the block.

## Why

- **The agents you already pay for.** The skills drive the agent CLIs you have
  signed in (`claude`, `codex`, `agy`), so work runs on those logins, such as a
  Claude or ChatGPT plan. No API keys to set up or per-call billing to plan.
- **One orchestrator, many agents.** The agent you talk to is the brain: it
  picks the skills a task needs and hands work to the others, spreading it
  across the quotas you have.
- **Your own tools stay in.** Your other skills and MCP servers remain available
  to every agent. These skills only move work and results between them.

For how this compares with agent frameworks and terminal wrappers, see
[Why Your Turn](https://github.com/martin-gomola/your-turn#why-your-turn-instead-of-another-agent-framework).

## Cross-agent loop

| Step | Who acts | Skill | Use it when |
| --- | --- | --- | --- |
| Plan | You → orchestrator | [orchestrate](skills/orchestrate/SKILL.md) | Give one goal and name a worker and reviewer, or let it propose them; it runs the steps below without you pasting between agents and stops for merges and decisions. |
| Brief | You → orchestrator | [what-to-ask](skills/what-to-ask/SKILL.md) | Turn notes, a screenshot, or another agent's result into a self-contained prompt. |
| Delegate | Orchestrator → reviewer | [second-opinion](skills/second-opinion/SKILL.md) | Get a read-only second opinion through an installed Claude, Codex or Antigravity CLI. |
| Delegate | Orchestrator → builder | [delegate-code](skills/delegate-code/SKILL.md) | Have Codex, Claude or Antigravity implement a scoped task in its own worktree while your agent reviews the diff. |
| Delegate | Orchestrator → builder | [codex-image](skills/codex-image/SKILL.md) | Let any agent without an image tool create icons, illustrations or previews through a local Codex CLI. |
| Result | Every agent | [your-turn-handoff](docs/handoff.md) | End every answer with a clear Outcome and Next step, plus Recap and Decision in longer chats. |
| Your turn | You | [Your Turn inbox](https://github.com/martin-gomola/your-turn) (optional) | See which chats need you, then carry a result back as the next brief. |

[Work across agents](docs/across-agents.md) walks through the loop and lists the
handoffs that still need you to paste text.

## Measured results

Two reproducible benchmarks ship in `scripts/` alongside the
[handoff benchmark guide](docs/handoff-benchmark.md). Only directly recorded
runner outputs are reported; no dollar costs are estimated.

### Review contract vs raw diff (`scripts/bench_review.py`)

Live run on 13 self-contained synthetic patches (9 planted defects, 4 clean
changes; 39/39 runs `ok`) with `--isolated`:

| Reviewer | Proxy recall | Clean false positives | `Not checked:` | Turns | Tokens | Wall time |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `claude` (`--mode code-review --isolated`) | 8/9 (89%) | 0/4 (0%) | 13/13 (100%) | 15 | 319,689 | 170.0 s |
| `codex` (`--mode code-review`) | 7/9 (78%) | 0/4 (0%) | 13/13 (100%) | 13 | 1,170,896 | 302.3 s |
| Two-reviewer union (`claude` + `codex`) | 8/9 (89%) | 0/4 (0%) | 13/13 (100%) | 28 | 1,490,585 | 472.3 s |
| `claude` raw diff baseline (`--isolated`) | 7/9 (78%) | 4/4 (100%)* | 0/13 (0%) | 30 | 593,982 | 147.8 s |

Scope and limits of this pilot:

- Concept-group recall is a deterministic proxy, not a semantic judge. Manual
  inspection of the saved report confirmed both contract reviewers caught 9/9
  defects (`claude` cited `state.py:3-6` without repeating `load_state`, and
  `codex` cited `store.py:2` without repeating `write_state`).
- \*On clean diffs, the raw baseline followed "no issues" with explanatory
  bullets on two cases (counted by the free-form parser), executed local tests
  on `clean-helper`, and raised out-of-scope concurrency/fsync worries on
  `clean-atomic-guard`. Passing `--mode code-review` kept Claude on the diff in
  half the turns (15 vs 30) and 46% fewer tokens (319,689 vs 593,982), with
  100% `Not checked:` disclosure.
- `--isolated` avoids user MCP/hook startup for Claude reviews (13.1 s average
  per case here vs 29.9 s average in an earlier non-isolated 8-case run) and
  left no side-effect files in the temporary repositories.

### Delegation runner checks (`scripts/bench_delegate.py`)

Deterministic offline corpus (8 build/test failure logs and 8 `events.jsonl`
telemetry streams):

| Benchmark | Result |
| :--- | :--- |
| Check-log distiller (`failure_excerpt` vs raw `check.log`) | 65,400 to 6,186 bytes (90.5% reduction), 27/27 answer-key hits, 8/8 valid line pointers, under 1.3 ms per log |
| Loop telemetry (`events.jsonl` repeated tool detection) | 8/8 exact matches (4/4 loops caught, 0/4 false positives on edit-test-fix cycles) |

Reproduce locally:

```sh
python3 scripts/bench_delegate.py
python3 scripts/bench_review.py
python3 scripts/bench_review.py --live --isolated --compare-raw \
  --provider claude --second-provider codex --output-dir .second-opinion/bench-review
```

## Get started

[Open the skill installer](https://martin-gomola.github.io/your-turn-loop/) to
choose skills, coding agents, and whether to install for this project or all your
projects. Copy one command and run it in your terminal. Installation uses the
[Skills CLI](https://github.com/vercel-labs/skills) and requires Node.js 22.20+
and Git. Codex, Claude Code, Cursor, Antigravity, and Gemini CLI are supported.
Generated commands disable Skills CLI telemetry for that run.

Install only the behavior you need. The standalone
[your-turn-handoff](docs/handoff.md) skill works with or without the separate
[Your Turn inbox](https://github.com/martin-gomola/your-turn).

## Help

- [Update or remove your installation](docs/install.md)
- [Skill missing, duplicate, or unable to install?](docs/install.md#troubleshooting)
- [Development and validation](docs/development.md)
- [Installer page (local preview)](docs/development.md#installer-page)
- [MIT license](LICENSE)
