# Tinker C0 gym

A tiny reinforcement-learning environment that teaches Inkling-2-Mini to write a research idea the repository's own
validators accept. C0 is one training step: 2 prompts x 2 samples, a checkpoint save, a throttled download attempt.

| File | Job |
|---|---|
| `gen_tasks.py` | seeded, synthetic prompts on made-up tickers (`SYN_A` ... `SYN_L`); JSONL |
| `snapshot.py` | read-only copy of the validator modules from one fixed commit, `SHA256SUMS`, verify |
| `grade.py` | the grader: one answer on stdin, one JSON line out; a separate scrubbed process |
| `train.py` | the C0 step (`--dry-run` stops before any network call) |

## What the grader checks

The answer is one JSON object `{"idea", "strategy", "prediction"}` (the exact format is in each prompt).
Weights: `shape` 10, `spec` 30, `prediction` 25, `idea` 20, `consistent` 15. Not one strict JSON object: reward 0.
All five pass: reward 1.0.

- `shape` also needs the object alone: only whitespace (or one ```json fence) around it, as the prompt asks. Prose
  around it still parses but loses these 10 points.
- `consistent`: one ticker across idea and strategy, and (train.py passes `--task-json`) the task's own ticker, rule,
  fixed parameters (window lengths), direction and stop loss.

- `spec`: `RuleStrategy.from_spec` (`research_loop/strategy.py`). `load_strategy` is never called: it executes `.py` files.
- `prediction`: the pure field check of `Prediction` (`research_loop/gauntlet.py:82-103`), re-implemented in
  `grade.py` and compared with the real class by a test. Importing `gauntlet` would pull 17 repo modules and
  cvxpy, statsmodels, sklearn, xgboost, polars (1.4 s against 0.2 s); the snapshot is four files instead.
- `idea`: `HypothesisLedger(":memory:").propose` (`research_loop/ledger.py:157-171`) plus non-empty text fields.
- Strict JSON: NaN, Infinity, `1e999`, duplicate keys and a second object are refused. The answer is capped at 16 KiB.
- The grader process: `python -I -B`, env only `HOME`, `PATH=/usr/bin:/bin`, `PYTHONNOUSERSITE=1`, cwd a fresh empty
  temp folder, snapshot folder put first on `sys.path` by `grade.py` itself, 10 s hard timeout (reward 0).
  It refuses to run if any `TINKER_*` variable is present or its working folder is not empty.

## One-time: build the snapshot

The pinned commit is `snapshot.PINNED_SHA`. Not a git checkout; files are mode 0444.

    ~/valedia-data/tinker_gym/.venv/bin/python tools/tinker_gym/snapshot.py build     # -> ~/valedia-data/tinker_gym/snapshot_<sha12>/
    ~/valedia-data/tinker_gym/.venv/bin/python tools/tinker_gym/snapshot.py verify ~/valedia-data/tinker_gym/snapshot_<sha12>
    ~/valedia-data/tinker_gym/.venv/bin/python tools/tinker_gym/snapshot.py closure ~/valedia-data/tinker_gym/snapshot_<sha12>

`train.py` verifies the manifest before the first grading run and `run_grader` before every one; a mismatch stops the run.

## Run C0

From `~/valedia-data/tinker_gym` (not a git repository; `train.py` refuses to start inside one), with the scrubbed
environment. First the dry run (builds the snapshot check, tasks, tokenizer, renderer and prompts, then stops; no
network call, no Tinker object):

    cd ~/valedia-data/tinker_gym
    env -i HOME="$HOME" PATH="$HOME/.local/bin:/usr/bin:/bin" TINKER_TELEMETRY=0 \
        .venv/bin/python <worktree>/tools/tinker_gym/train.py --dry-run

Then the real step (the same command without `--dry-run`; the SDK finds its own stored credential under `HOME`):

    env -i HOME="$HOME" PATH="$HOME/.local/bin:/usr/bin:/bin" TINKER_TELEMETRY=0 \
        .venv/bin/python <worktree>/tools/tinker_gym/train.py

It refuses to start unless `TINKER_TELEMETRY` is exactly `0`, the working folder is outside any git repository, and
`TINKER_CREDENTIAL_CMD`, `TINKER_BASE_URL` and `TINKER_API_KEY` are unset (the SDK's own stored credential is the
only source). It never reads or prints a key. `--run-id` must be `[A-Za-z0-9._-]{1,64}` with no leading dot.

Model: `thinkingmachines/Inkling-2-Mini:peft:65536:free` (`--model` overrides). The cookbook strips the `:peft:...`
suffix for its own lookups (renderer `tml_v0`, tokenizer `h200k_base_chat`, bundled, no download); whether the
service accepts the suffixed id is only known when the real run starts.

Outputs: `~/valedia-data/tinker_gym/runs/<run-id>/` (`train.log`, `tasks.jsonl`, `samples.jsonl` with each answer,
reward and checks, `metrics.json`, `checkpoint_path.txt`, `download.json`). After the step: a resumable state
checkpoint (kept 7 days), then an external-weights export, downloaded into `~/valedia-data/tinker.noindex/<run-id>/`
at no more than 3 MB/s. Each file is written as `<name>.partial`, fsynced and renamed only when complete; the
`--max-download-mb` cap (default 2048) counts the bytes actually read, per file and in total, with or without a
Content-Length header; a failure or a passed cap deletes the partial file and `download.json` says `"status":
"failed"`. The temporary export is deleted afterwards. A failed download is logged, not fatal. If no group has reward variance there is
nothing to learn from: the step is skipped and the checkpoint still saved.

## What leaves the machine

Only: the two synthetic prompts (format guide, made-up ticker, a rule name and look-back windows from the seeded
draw), the model's samples, and the training signal built from the rewards, plus the LoRA weights Tinker trains.
The format guide does name the rule library's rule names and parameter ranges.

Never: anything from the repository's data, ledger, journal, memory or strategies; real tickers or market numbers; the
word "Valedia"; any credential or environment value; the grader's source or snapshot. The grader and the snapshot stay
local. SDK telemetry is off (`TINKER_TELEMETRY=0`); the session name is the generic `c0-gym`; no `user_metadata` is
sent (the cookbook's own recipes would attach a git revision; `train.py` does not use that code).

## Tests

    cd <worktree> && ~/valedia-data/bin/test-slot tinker-gym <repo .venv>/bin/python -m pytest -q -p no:cacheprovider \
        --basetemp=/private/tmp/valedia-test-tmp/tinker-gym/bt tests/tools/test_tinker_gym.py

Offline: no tinker import, no network. Snapshots are built under the test's temp folder.
