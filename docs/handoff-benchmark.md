# Handoff benchmark

This guide runs a public comparison of the `your-turn-handoff` skill against a raw chat, using only installed local CLIs (`claude`, `codex` or `agy`). No API keys and no SDKs are involved. Every step writes files you can publish together: the replies, the answer key, the judge notes and the scores.

## How the judge works

`scripts/judge_handoff.py` scores each final reply in two stages, each a separate CLI call in an empty temporary directory outside the repository.

1. The Reader sees only the task prompt and the reply. It never sees the answer key, the skill text or which variant wrote the reply. It returns what it understood: `changed`, `left_out`, `you_must_do` and `watch_out`.
2. The Grader sees the task, the reply, the Reader notes, the answer key and the tool calls the eval runner recorded for that reply (`metrics.tools`, or `none`). It returns integer scores from 0 to 3 for `accuracy`, `coverage` and `clarity`, plus what the Reader `missed` and which claims were `false`.

Variants are judged in a shuffled order under neutral labels A and B. The mapping is stored next to the scores. A reply the CLI failed on, refused, or answered with malformed or incomplete JSON stays unscored; the judge never fills in a score.

## 1. Generate paired replies

```sh
uv run --with-requirements requirements-dev.txt python scripts/run_evals.py \
  --skill your-turn-handoff --provider claude --ablation
```

This sends each case in `skills/your-turn-handoff/tests/eval.yaml` once with the skill (`with_skill`) and once without it (`without_skill`), and writes a directory under `tmp/eval-runs/`. The judge refuses a run in which any case lacks either variant. The runner exits 1 when a reply fails the deterministic `must_mention` or `must_not_mention` checks; the run directory is still complete and can be judged. Note its path:

```sh
run_dir=tmp/eval-runs/<timestamp>
```

The answer key for each case comes from its `rubric` in that file: `expectations`, `must_mention` and `must_not_mention`.

To judge cases that have no rubric, or to replace a rubric with fuller ground truth, pass a YAML or JSON file that maps case names to text or to a mapping with `ground_truth`, `expectations`, `must_mention` and `must_not_mention`:

```yaml
reserved-choice:
  ground_truth: The user has not chosen a cache backend yet.
  must_mention: ["decide:", "Redis"]
```

## 2. Validate the judge

```sh
uv run --with-requirements requirements-dev.txt python scripts/judge_handoff.py --selftest-offline
uv run --with-requirements requirements-dev.txt python scripts/judge_handoff.py --selftest --provider claude
```

The offline check makes no CLI call. It checks JSON extraction, the Reader and Grader schemas, score parsing, the calibration gate and the sign test arithmetic.

The live check runs both stages on one embedded reference task with four fixed replies: `good`, `terse`, `false_claim` and `essay`. It passes only if `good` scores strictly higher than `terse` on coverage, than `false_claim` on accuracy, and than `essay` on clarity. A judge that cannot separate these known cases is not trusted with the real ones.

## 3. Score the run and rescore offline

```sh
uv run --with-requirements requirements-dev.txt python scripts/judge_handoff.py --run "$run_dir" --provider claude
uv run --with-requirements requirements-dev.txt python scripts/judge_handoff.py --rescore "$run_dir"
```

`--run` repeats the live calibration first and refuses to judge if it fails. `--skip-selftest` turns that off, and the report then says the calibration was skipped. Results go to `handoff_judge.json` and `handoff_judge.md` in the run directory. Inside the repository the run directory must be ignored by Git, as with `run_evals.py`. An existing `handoff_judge.json` is never overwritten, and an output file that is a symlink is refused.

`--rescore` rebuilds `handoff_judge.md` from `handoff_judge.json` with no CLI call, so anyone can check the statistics from the published file.

Options shared by `--selftest` and `--run`: `--binary` for a CLI path, `--model` to choose the judge model, and `--timeout-seconds` (180 by default) for each call.

## Reading the report

For each variant the report gives the number of scored and failed cells and the mean and median of each score. The paired comparison adds the three scores per reply and counts, over cases where both replies were scored, how often `with_skill` won, lost or tied. Ties are dropped and the p value is an exact two sided binomial sign test.

## What this can and cannot show

It can show, for the published cases, prompts and judge, whether replies written with the skill let a blind reader recover the ground truth more accurately, more completely and more clearly than raw replies, and how likely that split is under chance.

It cannot show:

- Effects outside these cases. The case set is small, and a sign test over few pairs rarely reaches significance: five wins and no losses give p = 0.0625.
- That the judge agrees with people. Calibration checks only that the judge ranks four obvious replies correctly. Read a sample of the notes before trusting the scores.
- Independence from the judge model. A judge from the same vendor as the replying model may favor its style. Judging with a second provider is a cheap check.
- Time or money saved. The judge records no cost, and none should be inferred from these scores.
- Anything about the replies being true in a real repository. The cases describe their situation in the prompt, and the answer key is written against that description.
- External actions from reply text alone. A case such as `delegated-push` asks the agent to commit and push; the reply can only claim that. The Grader sees the recorded tool calls, but the runner works in an empty temporary directory, so a real commit or push is impossible there. Judging such cases fairly needs a real fixture repository or recorded tool evidence of the action.

Publish the run directory, the answer key file if you used one, the commit of this repository and the judge provider and model with any claim drawn from it.
