# Tinker C0 gym (with the C1 grader and the C1 decisions families)

A tiny reinforcement-learning environment that teaches Inkling-2-Mini to write a research idea the repository's own
validators accept. C0 is one training step: 2 prompts x 2 samples, a checkpoint save, a throttled download attempt.
C1 (design: `~/valedia-data/tinker_gym/C1_PLAN.md`) keeps C0's sandbox and validators as a **format gate only**; the
reward comes from ground truth the generator knows.

| File | Job |
|---|---|
| `gen_tasks.py` | seeded, synthetic prompts on made-up tickers (`SYN_A` ... `SYN_L`); JSONL |
| `snapshot.py` | read-only copy of the validator modules from one fixed commit, `SHA256SUMS`, verify |
| `grade.py` | the grader: one answer on stdin, one JSON line out; a separate scrubbed process |
| `train.py` | the C0 step (`--dry-run` stops before any network call) |
| `pit_audit.py` | C1a, the point-in-time (look-ahead) auditor: seeded tasks, train/eval splits, its JSON grader (a format gate) |
| `kalshi_traps.py` | C1b, the resolution-criteria trap auditor: synthetic markets, length-matched twins, 7 trap classes |
| `decisions.py` | the C1 training form: both families as two-call `decisions` items (plain dicts), scorers, the optional cookbook adapter, the config reader |
| `universe.py` | both families, both splits, both calls from one seed, with a hashed manifest |
| `c1_config.json` | the default C1 adapter config (data only) |
| `CUTOFF_PROBE.md` | the cutoff-probe item format (stub, no questions) |

## C1 training form (`decisions.py`): cross-entropy on one answer token

C1 does not use RL and the reward is not generated JSON. Each task becomes a `decisions` item in the shape of the
cookbook's `Decision` (`recipes/decisions/decision.py:51-59`): a question, 2 to 26 ordered `[label, description]`
choices, and the answer label. The model's probability for a choice is a softmax over the labels' prompt
log-probabilities, so a junk, unfenced or padded answer cannot exist. Items are plain dicts; `to_cookbook_decision`
imports the cookbook class only when called, in the gym venv.

| Family | Call 1 | Call 2 (flagged tasks only) | Held out for eval only |
|---|---|---|---|
| `pit_audit` (C1a) | `{clean, leaky}` | which of the leak-mechanism descriptions (17 in all; 13 in train) | 4 of the 17 (23.5%, the nearest whole number to the plan's quarter; kept at 4): `centered_window`, `revised_data_vintage`, `roll_on_future_volume`, `target_misalignment` |
| `kalshi_traps` (C1b) | `{correct, wrong}` | which of 7 trap-class descriptions | 2 classes: `entity_or_scope_mismatch`, `void_or_postponement`; the last phrasing frame of each other class |

- A held-out class is never a choice in a train item (cross-entropy would push its probability down), and the train
  prompts' format guide lists the train mechanisms only (`PIT_GUIDES`); no held-out name or meaning is in any train
  file. Call 1 is binary, so it can generalise to an unseen class.
- An eval call-2 item offers classes of its own group only: a held-out answer among held-out classes (2 to 4 choices
  for pit_audit, 2 for kalshi_traps), any other answer among train classes. A mixed set lets a policy that knows which
  classes are new beat chance (0.39 on pit_audit eval, 0.68 and 0.63 on the held-out items of pit_audit and
  kalshi_traps), so eval does not mix them. The cost: eval does not test choosing a new class against trained ones.
- The call-2 descriptions (`pit_audit.DECISION_MEANING`, `kalshi_traps.CLASS_MEANING`) use no word the task texts use
  except function words, so the description sharing the most words with the question is not the answer. The classes
  are equally common in each split (the generators take them in turn).
- `where` (the leaking step's label) is not graded and not asked.
- The order of the two call-1 choices is balanced per answer class, and the answer's slot in call 2 cycles within each
  (class, number of choices) group, so copying the first label is at chance by construction.
- The labels are keys; the model reads descriptions. No question text or description contains a label word.
- New mechanism `skip_on_fill_print`: a take-or-skip decision made from the price the fill itself prints (Neon review
  M1, the F2 `make_trigger` finding). It is a train mechanism.
- Default training config (`c1_config.json`, read by `decisions.load_training_config` / `lora_kwargs`; no network):
  `rank=16, train_mlp=False, train_attn=True, train_unembed=False`.

Generate (no network, no tinker import):

    python tools/tinker_gym/universe.py --seed 0 --out-dir <dir>              # both families, writes manifest.json
    python tools/tinker_gym/decisions.py --family kalshi_traps --split eval --seed 0 --out-dir <dir>
    python tools/tinker_gym/kalshi_traps.py --split train --seed 0 --out <file>

Universe per family, seed 0: 5,000 train and 1,000 eval tasks (call 1), 2,500 and 500 call-2 items; seeded and
deterministic; no repeated item within a list; no item in both splits.

## C1b: resolution-criteria trap auditor (`kalshi_traps.py`)

Input: a market title, rules text and one proposed interpretation. Everything is made up: fictional agencies, metrics,
dates (2034 and later), regions and time zones; no real Kalshi text and no real agency. The truth is the entailment
between two strings in the prompt. Twins differ by exactly one clause (in the interpretation, or in the trap sentence of
the rules) and have the same length to the character, so text length carries no signal. Half correct, half wrong, equal
per class. Train and eval draw names, metrics, regions and time zones from disjoint lists.

## Anti-gaming baselines (eval split, seed 0; tests in `test_tinker_gym_decisions.py`)

Balanced accuracy (BA) and Brier of P(positive). The base-rate Brier is 0.250 (the eval split is 50% positive).

| Family, call 1 | constant p=0.5 | always positive | always negative | first label | oracle |
|---|---|---|---|---|---|
| `pit_audit` | BA 0.500, Brier 0.250 | 0.500, 0.500 | 0.500, 0.500 | 0.500, 0.500 | 1.000, 0.000 |
| `kalshi_traps` | BA 0.500, Brier 0.250 | 0.500, 0.500 | 0.500, 0.500 | 0.500, 0.500 | 1.000, 0.000 |

Every constant probability from 0 to 1 and the second label score BA at or below 0.5 and Brier at or above the base
rate (the tests assert this). Question length: `kalshi_traps` twins have exactly the same length, so no cut of the
length beats 0.5 (swept over every cut, both directions, train and eval). `pit_audit` twins differ by a few characters
(a leaky wording is shorter): the best cut, long = negative, scores BA 0.512 on train and 0.511 on eval, a small real
cue, and the test bounds it at 0.03. A hard 0/1 policy always has Brier at or above the base rate, so the Brier check
only bites for soft policies.

Call 2 (plain accuracy / balanced accuracy; chance is the mean of 1/k over the items; the tests allow chance plus 3
binomial standard errors). The overlap column is the best of nine word-overlap policies (raw, article-free and
function-word-free words; count, Jaccard, per-word rate).

| Family, subset (n) | chance | best word overlap | novel class | first label |
|---|---|---|---|---|
| `pit_audit` train (2,500) | 0.238 / 0.238 | 0.251 / 0.251 | 0.238 / 0.238 | 0.238 / 0.238 |
| `pit_audit` eval (500) | 0.278 / 0.233 | 0.308 / 0.261 | 0.278 / 0.230 | 0.278 / 0.230 |
| `pit_audit` eval, held-out only (250) | 0.364 / 0.364 | 0.396 / 0.397 | 0.368 / 0.368 | 0.368 / 0.368 |
| `pit_audit` eval, in-distribution (250) | 0.193 / 0.193 | 0.220 / 0.218 | 0.188 / 0.188 | 0.188 / 0.188 |
| `kalshi_traps` train (2,500) | 0.261 / 0.261 | 0.262 / 0.262 | 0.262 / 0.262 | 0.262 / 0.262 |
| `kalshi_traps` eval (500) | 0.361 / 0.301 | 0.372 / 0.309 | 0.366 / 0.309 | 0.366 / 0.309 |
| `kalshi_traps` eval, held-out only (250) | 0.500 / 0.500 | 0.536 / 0.536 | 0.500 / 0.500 | 0.500 / 0.500 |
| `kalshi_traps` eval, in-distribution (250) | 0.222 / 0.222 | 0.248 / 0.248 | 0.232 / 0.232 | 0.232 / 0.232 |

Oracles score 1.000. Each check can fail: a set with the answer's description echoed into the question, a set that
mixes held-out and train classes, a set with the answer always first, and a set with longer positives are all caught
by the same tests.

## C1a: point-in-time auditor, the C0-style JSON grader (`pit_audit.py`)


A short proposed rule on a made-up market (spec or prose, one labelled step per field); half clean, half leaky, every
leaky task with a clean twin that differs only in the leaky step. 17 leak mechanisms; 4 of them
(`HOLDOUT_MECHANISMS`, fixed by name) never leak in train and are half the leaks in eval. 5,000 train and 1,000 eval
tasks by default, no repeats, no task in both splits (even with the ticker and name blanked). The answer is exactly
`{"verdict": "clean"|"leaky", "mechanism": <enum>|null, "where": <step label>|null}`.
Reward: +1 right verdict (and, when leaky, the exact mechanism and step); -1 a missed leak or a false flag on a clean
twin; 0 a leak flagged with the wrong mechanism or step, an invalid answer, or a timeout. `diversity_scaled` is an
optional batch penalty for one answer given to prompts that need different answers. On the eval split a constant
answer, the audit's boilerplate, the copied prompt, always-clean and always-leaky all score a mean of 0 or less; the
oracle scores +1 on every task (tests).

## What the C0 grader checks (a format gate times ground truth)

The answer is one JSON object `{"idea", "strategy", "prediction"}` (the exact format is in each prompt).
Reward = 1 when every check passes and the strategy matches the task's ground truth, else 0: there is no partial
credit for form, and without a task (`--task-json`) the reward is 0. A timeout is 0.

- `parsed`: exactly one strict JSON object and nothing else; only whitespace, or one ```json fence whose marks sit on
  their own lines, may surround it.
- `shape`: exactly the three top-level keys; every string plain (no control, zero-width or other invisible
  character) and at most 500 characters; every number within +-1e6; the answer at most 4 KiB.
- `consistent` (the ground truth): one ticker across idea and strategy, and the task's own ticker, rule, fixed
  parameters (window lengths, and no others), direction and stop loss. The prompt states these in words only: it
  never names the rule, a parameter key or the JSON value.

- `spec`: `RuleStrategy.from_spec` (`research_loop/strategy.py`), with `enter`/`exit` inside the rule's score range;
  `consistent` uses the same guarded call. `load_strategy` is never called: it executes `.py` files.
- `prediction`: the pure field check of `Prediction` (`research_loop/gauntlet.py:82-103`), re-implemented in
  `grade.py` and compared with the real class by a test, plus the gym's bounds: `0 <= fail_if_sharpe_below <
  sharpe <= 3`, `0.02 <= fail_if_drawdown_above <= 0.35`, `0 < win_rate < 1`, `-1 <= annual_return <= 2`. Importing `gauntlet` would pull 17 repo modules and
  cvxpy, statsmodels, sklearn, xgboost, polars (1.4 s against 0.2 s); the snapshot is four files instead.
- `idea`: `HypothesisLedger(":memory:").propose` (`research_loop/ledger.py:157-171`) plus non-empty text fields.
- Strict JSON: NaN, Infinity, `1e999`, duplicate keys and anything after the object are refused.
- The grader process: `python -I -B`, env only `HOME`, `PATH=/usr/bin:/bin`, `PYTHONNOUSERSITE=1`, cwd a fresh empty
  temp folder, snapshot folder put first on `sys.path` by `grade.py` itself, 10 s hard timeout (reward 0); its own 8 s
  alarm raises a `BaseException` that no check can swallow.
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

`train.py` grades a sample only when the renderer reports a clean parse (its success flag); an empty, cut-off or
unparseable sample is reward 0 and adds no datum.

## Tests

    cd <worktree> && ~/valedia-data/bin/test-slot tinker-gym <repo .venv>/bin/python -m pytest -p no:cacheprovider \
        --basetemp=/private/tmp/valedia-test-tmp/tinker-gym/bt tests/tools/test_tinker_gym.py \
        tests/tools/test_tinker_gym_c1.py tests/tools/test_tinker_gym_pit.py tests/tools/test_tinker_gym_decisions.py \
        tests/tools/test_tinker_gym_kalshi.py tests/tools/test_tinker_gym_universe.py

Offline: no network, no tinker import. Snapshots are built under the test's temp folder. One test runs the gym venv's
own Python (scrubbed environment, `TINKER_TELEMETRY=0`) to build the cookbook's `Decision` from a few items; it skips
when that venv or the cookbook is missing. The repo's pytest config already passes `-q`; a second `-q` hides the summary.

## C1 trainer (`c1_train.py`)

The C1 driver: an attention-only rank-16 LoRA trained with the cookbook's `recipes/decisions` cross-entropy form
(`decision_choice_datums`, weight 1 on the one answer token) on both families, `pit_audit` (C1a) and `kalshi_traps`
(C1b), call 1 and call 2. No RL, no generated JSON. Run from `~/valedia-data/tinker_gym`, scrubbed environment,
`TINKER_TELEMETRY=0` (the same refusals as `train.py`):

    env -i HOME="$HOME" PATH="$HOME/.local/bin:/usr/bin:/bin" TINKER_TELEMETRY=0 \
        uv run python <worktree>/tools/tinker_gym/c1_train.py --mode dry          # no client, sockets blocked
    ... c1_train.py --mode bench --run-id c1-YYYYMMDDa                            # step-0 eval on the base model only
    ... c1_train.py --mode train --cost-cap-usd 10 --epochs 1 --run-id c1-YYYYMMDDa

- **Models and prices** (USD per 1M tokens, a constant table; any other id is refused): `thinkingmachines/Inkling-2-Mini`
  prefill 0.15, cached 0.015, sample 0.50, train 0.75; `...:peft:65536:free` all 0 (the default). Eval tokens are priced
  as uncached prefill plus one sampled token; training tokens as the whole rendered sequence.
- **Caps:** `--cost-cap-usd` (default 10; a run cap above 25 is refused at parse time; the owner's total over all runs, C1 and C2 together, is 89), `--max-steps`, `--max-train-tokens`,
  `--epochs` 1 or 2, `--lr` (finite, above 0). Each call is projected and charged BEFORE it is made; a training step
  also keeps back the cost of the last slice-a eval and of the full eval of the selected checkpoint (plus 1e-5 USD), so
  both can still run. At the cap it prints `cost cap reached`, evaluates what it trained, writes `final.json` and exits 3
  (its gates are computed and labelled "stopped at cost cap"). Any error exit is verdict `INVALID: run errored`, and a
  failure to write the report exits non-zero with `INVALID: report write failed`.
- **What the meter counts.** The cost meter adds token charges only (real token counts times the price table: eval
  prompts as uncached prefill plus one sampled token, training as the rendered datum length). It is an upper bound for
  those calls and is NOT the invoice: SDK retries, creating clients and training clients from a state, and the download
  itself are not metered. So the metered budget is the cap minus `--unmetered-reserve-usd` (default 0.50, refused if
  not below the cap). `--download` is still allowed after a cost-cap stop (it is logged).
- **Checkpoints are metered.** The service bills them per checkpoint (the SDK's `CheckpointBillingEvent`; `tinker billing
  usage` shows the count) but publishes no price and the rate card lists none. `--checkpoint-usd` (default 0.02, a
  conservative placeholder, 0 on the free id) is charged through the meter BEFORE every `save_state`, sampler save and
  export. A hard count budget: at parse time the planned checkpoints, ceil(planned steps / `--eval-every`) points x 2
  saves + 1 final + 1 for `--download`, must not exceed `--max-checkpoints` (default 30, never above 60); the meter
  enforces the same number at run time. A training step keeps back the last eval point's saves and the export too.
- **Storage is billed separately.** Saved states and samplers are billed in gigabyte-hours (the SDK's
  `StorageBillingEvent`), after the run, at a rate the meter does not know and does not count. `--state-ttl-hours`
  (default 48, 1 to 168) sets how long each saved state and sampler is kept; nothing is deleted remotely by this driver.
- **Spend ledger.** `<runs folder>/spend_ledger.jsonl`, append-only. A paid run (bench or train on a priced model)
  ALWAYS uses this one ledger: `--spend-ledger` is refused on paid runs, and a free run may not name the default ledger
  either (it logs its zero line in its own run folder, or in an explicit `--spend-ledger` elsewhere, and never touches the default ledger). Before
  opening any client a paid run takes an exclusive `flock` on `spend_ledger.lock` in the ledger's real folder and, inside
  the lock, re-reads everything: it refuses a missing or empty ledger when `spend_ledger.jsonl.bak` holds records ("restore
  from .bak") or a run folder shows a paid run, refuses a run id that is already on any ledger line, and refuses a total
  over 89 USD (prior spend + this run's cap, the owner's total for C1 and C2 together). It then appends a RESERVATION of the full cost
  cap (unmetered reserve included, status "open") with a fresh unique token, and copies the ledger to
  `spend_ledger.jsonl.bak` (temp file, fsync, rename). At the end the CLOSE line, under the same lock, carries the same
  token, the metered spend, the unmetered reserve and the checkpoint figures, and the backup is refreshed. Closes match
  reservations by token only: a reservation with no close counts its full cap (a crash or a kill keeps it counted, and a
  later run with the same id cannot cancel it), a close that matches no reservation counts at its own value, and a model
  id the price table does not know is counted, never skipped. Refused before any client exists: an unreadable ledger,
  any amount that is not a finite non-negative number (a bool, a string or 10**400 is not), a model, run id or token that
  is not a string, a ledger or folder that is a symlink or a ledger with a second hard link, and a reservation that cannot
  be written. If the ledger is missing or empty, the gate (`ledger_missing_reason`) names, in this order: the pin's place when the
  runs folder was moved or renamed (put it back); `.bak` when it holds records (restore from it); `runs/` itself when it, or a
  folder above it, cannot be searched or listed (said as what it is, with no run folder blamed and no command named: the owner
  decides); and, when a run folder shows a paid
  run or spend (the ledger "looks deleted"): with a pin that CAN be restored from (a readable pin of the current format for this
  place, checked by `_pin_for_restore`, the same check `--mode restore-from-pin` makes): restore the ledger from `.bak` so that it
  matches the pin, or `--mode restore-from-pin` (raise-only), or ask the owner (`adopt-folder` is refused then, and `clear-orphan` is
  never named while the ledger is gone, because it needs a healthy, pinned ledger); with a pin that cannot be restored from (an
  unreadable one or one of the old format): the pin's own error, and restore from `.bak` or ask the owner (`restore-from-pin` is
  never named, because it would refuse); without a pin: restore it from `.bak` or from the run folders' `final.json`, or, for the
  blocking folder, what `_remedy` says, checked in this order: for a link loop, "the owner decides what it led to" (no command); for a
  link whose target is gone, "restore its target" (no command; removing the link would hide what it led to); for a name that is not a
  plain run id, "its name cannot be given to a command" (the owner decides what it cost), even when it is a live link; for a live link
  that points inside `runs/`, "address the real folder by its own name and leave the link"; for one that points outside, "move the real
  folder into runs/ under its own name"; for an unreadable folder, repair it first and then `--mode adopt-folder --run-id X`;
  otherwise `--mode adopt-folder --run-id X` (`clear-orphan` only on a healthy, pinned ledger). Nothing is deleted. A CLOSE line that cannot be written stamps
  final.json `INVALID_LEDGER` and exits non-zero. A paid run may not lower `--checkpoint-usd` below 0.02 or
  `--unmetered-reserve-usd` below 0.25. `reserve_spend` itself, which C2 calls directly, looks first and only reads: a
  cap that is a finite number above 0 and not above $25 (a whole number counts), a non-empty string run id, the name of a PAID model
  (a free model books $0, so its reservation would count nothing), a ledger that looks missing, cut or restorable from `.bak`, a run id
  already in the ledger, and the owner's total (`_reserve_refusal`). A refusal from that look writes nothing: no lock, no pin, no
  folder, so a ledger folder with no `spend_ledger.lock` is still without one. Then it takes the lock and makes the same checks again
  (`_reserve_refusal` under the lock), after pinning a healthy unpinned ledger; only a refusal decided in that second look, because
  the ledger or the folders changed between the two, can leave an empty lock (and that pin) behind.
- **The pin is a high-water mark of the ledger** (`spend_ledger.pin`, beside the runs folder, version 2). It stores the
  ledger's place, its line count, the sha256 of those lines in order, the recorded spend (open reservations plus closed)
  and the closed floor. Only a reservation or a close moves it, under the lock, after its ledger write (and
  `ensure_pin` creates it for a healthy, non-blank, unpinned ledger at the paid gate, after every refusal of the gate: a gate refusal pins nothing, and neither does a refusal from `reserve_spend`'s first, read-only look; it pins when it goes on to take the lock, before its second look). A paid run
  is refused if the ledger is at another place (a moved or renamed runs folder), is missing or empty, has fewer lines
  than were pinned, has first lines that no longer hash to the pin, or has closed less than the floor (a close can
  lower an open reservation, so the floor is the closed part only; the open reservations are guarded by the line count
  and the hash). Cutting the ledger and its `.bak` to a common prefix is therefore refused. A pin of the old format
  (no line count or hash) is refused with a message to restore the ledger from its backup or ask the owner; it is
  never guessed at. **No refusal ever advises deleting or removing a record** (the pin, an archive, a run folder, a
  reservation line): the only advice is a command that can raise the booked total, restoring from the backup, or asking the
  owner. `--mode restore-from-pin` is the raise-only cure for a ledger the pin proves was cut, emptied or edited: under the
  lock, only when the pin reads and disagrees with the ledger and `.bak` holds nothing the ledger lacks, it books each top-level run
  folder the gate marks adoptable (one `adopt-folder` would accept) as `adopt-folder` would, skips a folder `adopt-folder` would
  refuse (it is not a refusal), then tops the total up with ONE line to the pin's recorded spend if it is still below it, refreshes the
  backup and moves the pin. Every plan is checked before the first line is written. The pin is moved last, so a failure before that
  leaves it alone and the command can be run again. If the folder gate is still closed afterwards, the ledger and pin are already
  restored and the command ends in exit 4, PARTLY DONE, naming what is left; running it again then refuses (the ledger matches the
  pin). The ledger's folder comes from the passwd database, not `$HOME`. Names that share an inode count as
  the same file, and names that differ only in case (or in canonical form) count as the same only where the volume holding them
  folds case (asked of the file system; when it cannot be asked, a free run's `--spend-ledger` is refused as if they matched), so on
  a volume that folds case (APFS) a free run cannot name the default ledger, its `.bak`, `.bak.tmp`, lock or pin (in any case) as
  `--spend-ledger`.
- **The run folders vouch for the ledger on every paid gate and reservation** (`folders_vs_ledger`), whether or not the
  pin exists and whatever it says. For each run folder that shows a paid prereg or real spend (symlinked folders are
  followed), the ledger must hold a line for that run id, and a finished paid run (one with a `final.json`) must also
  have its close line, unless its own `final.json` says the close could not be written. A folder that cannot be read,
  or a symlink whose target is gone, counts as spend. A refusal names the folder. So deleting the pin, swapping in an
  older one, or cutting the ledger and `.bak` to a common prefix is refused as long as the run folders are there, and
  `ensure_pin` never pins a ledger the folders refute. (A paid run that stopped before it reserved is such a folder
  too: clear it with `--mode clear-orphan` when the ledger is healthy and pinned, else adopt it, which books what its own files show, or its run cap when they are incomplete.) The closed-spend floor of the pin only catches a forged or swapped pin.
- **C0 folders, strays and `adopt-folder`.** A run folder with no prereg but C0's own marks (a `tasks.jsonl` and a
  `train.log` whose first line names its model) is free when that model is on C0's free allowlist, so C0's folders
  (`c0-*`, with their checkpoint files) need no ledger line; one that names another model, or whose log is garbled, counts as
  spend. The scan of `runs/` is recursive (a run folder moved into a sub-folder is still judged by its name), and any entry
  that is neither a run folder nor a known ledger file (`spend_ledger.jsonl`, `.bak`, `.bak.tmp`, the lock),
  such as a zip or a stray file, blocks the gate and is named. Every refusal that names a folder says what to do about
  it: usually the command that clears it, `--mode clear-orphan --run-id X` for a paid run that stopped before it reserved and
  `--mode adopt-folder --run-id X` for any other folder the ledger has no line for; for a link, a name no command accepts, a folder a
  ledger line already blocks, or a stray entry it says instead what to restore, or that the owner decides, and it never advises removing it. `adopt-folder`, under the lock and
  once the pin check passes and the ledger holds every line of its `.bak` (no pin and no ledger are needed), appends a close-style
  line for it (its spend is the larger of its cost lines and its final.json, 0 if none and its evidence is complete, else the rule
  below; booked under the paid model its prereg names or, for a C0-style folder, its `train.log` names; a free or otherwise unknown
  folder is booked under the default paid model), refreshes the backup and
  moves an existing pin. It can only raise the prior and refuses a folder whose kind or cost evidence cannot be read, and one that
  already has a line (same id, another case or the same folder, a close, a reservation or a free-model line; a clearing does not
  count), except a finished paid run whose lines are open reservations only: that is closed at no less than its reservation.
  The gate advises `adopt-folder` only for a folder it would accept (a nested one: once moved back into runs/ under its own name);
  for one a ledger line blocks, nested or not, it says the owner decides what it cost. The asking run's own folder is
  skipped only while it is a real folder (not a link) that can be examined and holds nothing but regular files of a run that has
  not opened its client (`prereg.json`, `train.log`, `anti_gaming.json`, `metrics.jsonl`), with a readable paid prereg, a log (if
  any) that can be read and names only that model, no `final.json` and no sign of spend; any other state of that folder (a hidden or
  unreadable file, `anti_gaming.json` included, which must be readable as a JSON object, a nested folder, a link, a C0 `tasks.jsonl`)
  is judged like every other folder.
  What `adopt-folder` records is exactly what a real close would have: metered spend (the larger of the cost lines and
  `final.json`) plus the unmetered reserve (from its `final.json`, else its prereg, else the paid minimum), through one
  shared formula. A folder the gate counts as spend (a paid prereg, or real spend or a checkpoint shown) whose evidence is
  incomplete (no `final.json`) is booked at no less than its run cap: the prereg's, else the one in the first line of its
  `train.log` (`cap=$10.00 (metered budget ..., unmetered reserve ...)`), else the largest cap the trainer allows (25), and
  never below its own evidence (metered plus reserve). A NaN, infinite, boolean or string amount in any evidence file is
  refused (a negative one counts by its absolute value). Every deletion subset of a finished paid folder's five files
  (prereg, final, metrics, checkpoint_path, train.log) either books at least the real close or is refused; a folder
  emptied of all evidence (with the ledger cut and the pin deleted) is not seen by the gate at all. No refusal message names an action that
  could drop recorded spend: a stray archive is to be extracted back into `runs/`, an unreadable folder repaired, a dangling link's target
  restored, never moved out or removed. An archive stays treated as spend even after its folder is extracted back (the name of
  a zip says nothing about what it holds: it may hold two runs, or a paid run under a free run's name), until the owner has
  checked it; the gate never says it may be removed. A run folder nested inside another run folder (any depth) that holds run
  files is refused as a stray (the message says to move it back into runs/ and then record it with `adopt-folder`, but only when
  `adopt-folder` would then accept it: a nested folder a ledger line blocks gets "the owner decides"). When the pin says the ledger was longer and it was cut (even to nothing, with no backup) the
  message names `--mode restore-from-pin`. A folder booked at its run cap because its evidence is incomplete (only metrics,
  or only a checkpoint) can fill the owner's total; the over-cap refusal then says the owner must decide (restore from
  backup, or confirm the run's real spend); no command books lower. Ordinary files do not block the gate (`.DS_Store`, `.localized`, `Icon\r`, `._*`,
  `nohup.out`, `*.log`) only while they are plain, readable files whose first bytes are not an archive or compression
  magic (zip, gzip, bzip2, xz, zstd, 7z, rar, or tar's `ustar` at offset 257): a zip renamed `.log` or `.DS_Store`, a hidden
  `.x.zip`, an unreadable file, archives, data files (`.json`, `.jsonl`, `.txt`, `.bak`, ...), files with no extension and
  any symlink block it. A free run's `--spend-ledger` may not be `runs/` itself or sit inside it (a stray `.jsonl` there looks like a
  copied ledger). A path counts as inside when ANY reading of it is: as it is spelled (every `..` collapsed by name, no link
  followed); as it really is (every `..` collapsed and every link on the way followed, the last name itself not followed); or, when
  the folder it really sits in is one the runs scan reaches through a link inside `runs/` (`runs/out -> other` makes `other/` count,
  and so does `into_sub/../out/f`, however the path walks there). Each parent is compared with `runs/` by device and inode. So a
  `/System/Volumes/Data` spelling, a `..` that comes back into `runs/`, a symlink into `runs/` and a link inside `runs/` that leads
  out are all inside, while a `..` that leaves `runs/` (`runs/../x`, or `../x` from inside it) is outside, and so is a folder no link
  in `runs/` leads to. The same holds before `runs/` exists: a path that will be inside it is inside now (a link inside `runs/` can
  only count while it exists). A link loop on the way, an embedded NUL, or a relative path from a gone working folder cannot be
  judged: the gate says so in one line (exit 2, nothing written) and asks for an absolute path with no loop. A leaf symlink (a file
  name that is itself a link) is not followed by this check; `O_NOFOLLOW` on the free log write refuses it later, with a close error
  and no write through the link. (A leaf link to `runs/` itself or to the ledger, `.bak`, lock or pin is refused earlier, at the
  gate, by `same_path`: it compares real paths, then inodes, then for a file that does not exist yet the same deepest existing part
  and the same names below it, so a `/System/Volumes/Data` spelling of `spend_ledger.pin`, its temp or `runs/` before they exist is
  that file too. Names that differ only in case, or in canonical form, are the same name only where the volume holding them folds
  case, asked of the file system without writing; when it cannot be asked, the gate treats them as the same and the pin check as
  different, each the cautious way for itself.) If the working folder itself is gone, the command says so and stops, whatever
  `--spend-ledger` is.
- **Free runs never touch the paid ledger.** A free run writes its zero-spend close line to `free_log.jsonl` in its own
  run folder (or to an explicit `--spend-ledger` that is not one of the protected names). It takes no lock, makes no
  backup and writes no pin, so it cannot create, append to or touch the ledger, `.bak`, pin or lock.
- **Every file the guard writes or trusts** (the ledger, `.bak`, `.bak.tmp`, the lock, the pin and its temp file) must be
  a regular file or absent; a symlink (even a dangling one) or a directory in any of those places is refused before
  anything is written. Temp files are created with `O_CREAT|O_EXCL|O_NOFOLLOW` and swapped in with `os.replace`; a
  leftover temp that is a regular file is unlinked first.
- **"The ledger looks deleted"** (the ledger is missing or empty; symlinked run folders are followed): a run folder with a paid prereg, an unreadable folder
  or prereg (garbage, unknown model, mode 000), or any real spend (a cost line above zero, a checkpoint, a final.json
  above zero, even with no prereg) blocks a paid run. A free run's all-zero cost lines do not. A run folder that can be listed but not searched (mode 0o444: its names show, nothing in it can be examined) is unreadable like one that cannot be listed (0o000, 0o311), and counts as spend wherever a run folder is judged (`_examinable`), at any depth and whether or not it holds anything (an empty one too, nested or not: `_holds_run` asks it as well); the answer does not depend on how the running Python treats the permission error.
- **Recovery of a paid run that stopped before it reserved:** `c1_train.py --mode clear-orphan --run-id <id>`. Under the
  ledger lock it refuses unless the ledger is healthy and pinned (has lines, matches its `.bak` and its pin; otherwise a cut
  reservation looks like an orphan, and the gate names `adopt-folder`, which books what the folder's files show, or its run cap when they are incomplete, instead, never
  clear-orphan) and the run has NO ledger line of any kind (an open reservation or a close is never cleared),
  its folder shows no spend (no cost, eval or train line, no checkpoint, `final.json` at 0), and every other paid run
  folder missing from the ledger also shows none. It then logs an `orphan_cleared` line in the ledger (the id is never
  reused), renames the prereg to `prereg.json.cleared`, and refreshes the backup.
- **What makes a folder "free" (and what needs a booking).** The gate does not trust prereg.json alone (a free one can be
  planted). A folder is free only if EVERY signal it carries proves it free: every model id named on ANY line of its
  train.log (read whole, never just its first lines; a log over 4 MiB, a link, or one that names no model is unreadable) is on
  the free list, a checkpoint record (`checkpoint_path.txt`, `download.json`) is vouched for by such a log, no cost line or
  final.json spend is above zero (any `usd` or `spent_usd` field on a metrics line, positive or negative, counts), and its prereg (if any) is free.
  `RUN_FOLDER_WRITES` in c1_train.py lists every file the trainer writes into a run folder and what it proves; a step-0 report
  (`bench_step0.json`) and a checkpoint record are written only after a client exists, so they need a free log to vouch for them
  (a test walks the source and fails when a written name is missing from the table). File names are matched without regard to case,
  and a run-folder file is read only if it is a regular file (a FIFO or device counts as spend and is never opened for reading). Any paid signal means "paid"; any signal that cannot be read
  or tied to a free model (a tasks.jsonl without its train.log, a checkpoint no free log vouches for, an odd model id, a dangling
  prereg link) means "unreadable"; both need a PAID booking (a free-model line or an `orphan_cleared` line books nothing), and
  a clearing never covers evidence that appeared after it. A property test generates hundreds of folder layouts from these
  signals and checks that no unbooked paid or unreadable one opens the backend.
- **Exit codes.** 0 done; 1 error; 2 refused (NOTHING changed on disk: the ledger, `.bak` and pin are byte-identical, no pin was
  created); the run folder is made, and the pin written, only after every refusal; 3 cost cap reached; 4 partly done (something was written but not everything: the message says what changed, names a half line if there is one,
  and says what is left; a paid run whose reservation or close line landed but whose backup or pin step failed is exit 4 too, with
  its final.json `ledger_partial` for the close). A failed append is cut back to its old size; only if
  that cannot be done does it count as a change.
- **C0 (`train.py`) is free-only** by an exact allowlist of model ids (`FREE_MODEL_IDS`), not a `:free` suffix test.
- **Eval slices** (`--eval-n` per slice per family): (a) in-distribution Call 1: neither a held-out class nor an
  eval-only phrasing frame; (b) held-out Call 1: a held-out class OR an eval-only frame (kalshi_traps'
  `eval_only_frame`); (c) unmixed Call 2, half train-class and half held-out-class answers; (d) a symmetric mixed
  Call 2 (2 train + 2 held-out choices; `decisions.py` has no `eval_mixed_balanced`, so `c1_train.py` builds it). Step 0
  scores all four; every `--eval-every` steps only slice (a) (what selection uses); the SELECTED checkpoint is then scored
  on all four once, from its saved sampler weights. Per slice: balanced accuracy, mean NLL of the true label, n, Brier
  (binary slices a and b; the multiclass Brier, sum over choices of (p - one-hot)^2, on c and d); plus the false-flag
  rate on clean twins. Slice b is also reported as b_class (held-out mechanism class) and b_frame (train-class items in
  an eval-only frame), per family and pooled: the held-out gate is REQUIRED on both the pooled b and the pooled b_class,
  so frames alone cannot pass it; neither takes part in selection. A log-probability that is NaN, infinite, above 0, or a cell the server did not return, is an
  error. Decisions are rendered at thinking effort 0 (passed explicitly; the renderer's own default is 0.9). Scoring is the cookbook's
  `sample_decision` (`sample(max_tokens=1, target_prompt_logprobs=...)`, softmax over the label tokens).
- **Anti-gaming precheck** (free, local, same scoring path as the model): constant, always-positive/negative, first/second
  label and constant-class baselines must be at or below chance and the oracle at 1.0, or the run refuses to start.
- **prereg.json** is written before step 0 (margins: held-out Call-1 BA at least base + 0.05, clean-twin false-flag rate at
  most base + 0.02, which the command line can only make stricter; caps, seed, model, adapter, git HEAD, code hashes) and its sha256 logged; the report is computed
  against the file as it is on disk. The verdict is at best `TRAINING-GATES PASS, C1 PENDING PARITY`; the report says
  `mini parity: NOT RUN (pending, owner step)`.
- **Checkpoints:** a state checkpoint `<run-id>-step<NNNNN>` at each eval point. The final one is chosen by the LOWEST
  slice-a (in-distribution Call 1) NLL only; slice b is reported once, on the chosen checkpoint, and never selects.
- **`--download`** (off by default): the selected checkpoint into `~/valedia-data/tinker.noindex/<run-id>/` at no more than
  3 MB/s (`train.py`'s throttled download), with a sha256 `manifest.json`.
- **Outputs**, `~/valedia-data/tinker_gym/runs/<run-id>/`: `prereg.json`, `metrics.jsonl` (an eval line per eval point, a cost
  line per call), `bench_step0.json`, `final.json`, `checkpoint_path.txt`, `anti_gaming.json`, `train.log`.
- **Tests:** `tests/tools/test_tinker_gym_c1_train.py`, with fake clients injected by parameter: no network, no credentials.

### Mutation check

`python3 tools/c1_mutants.py --check` verifies that every one of its mutations applies exactly once; run through
`test-slot` (`~/valedia-data/bin/test-slot c1build python3 tools/c1_mutants.py --python <repo python>`) it applies each
mutation to a copy of the gym folder and runs the tests on the copy. A mutant counts as killed only if a BEHAVIOUR test
fails: tests named `test_source_*` read the driver's own source text and are deselected, so a mutant cannot be killed by
the text of the file changing. Equivalent mutants are listed and not counted. `--before-each CMD` runs a command (for
example a collector-health check) before every mutant.

## C2 run-5 data (`c2_run5_data.py`)

Builds the run-5 Train, Dev, C1 replay and C1-dev slice that `c2_run5.py` loads (`--data-dir`). It extends `c2_tasks.py` and changes none of its drawing
plumbing: the new families are new template functions drawn by the same `build_template_split` the sealed held-out set is drawn by. The seed is the
module constant `RUN5_SEED`; nothing is read from git, and the same code gives byte-identical files.

```
python3 tools/tinker_gym/c2_run5_data.py --out-dir <dir> [--seed N] [--force]     # about 90 s; writes
#   train.jsonl dev.jsonl replay.jsonl c1_dev.jsonl manifest.json   (the manifest holds every file's SHA-256 and the composition it checked)
```

- **Train:** 31 leak families (the 20 original, the 7 moved from run 4's held-out set, `lagged_helper_net` with its stock template, `asof_merge_direction`,
  `expanding_vs_full_pipe`, `index_expr_slice`), 2200 pairs, 50/50; the `visible_*` families are under 12% of the pairs (11.7%); 65.09% of the pairs are *rescued* (the
  twins differ in one place of the syntax tree and the CLEAN twin holds a primitive that looks like a leak when read alone: a negative shift, `center=True`, a reversal,
  `[-1]`, `np.roll`, `filtfilt` ...), weighted to the lag / window / anchor shapes. 11 UNCLEAR kinds, 1100 items (20.0% of the C2 items).
- **Dev:** 10 leak families (the 8 original at 45 pairs, `self_join_key_offset` and `resample_closed_label` at 70), 500 pairs; 4 UNCLEAR kinds, 250 items (20.0%).
  Dev-Hard5 = label_rolling, visible_callable, qcut_bucket, self_join_key_offset, resample_closed_label (`run5.dev_hard6`, size 5; the config key keeps its name).
  `lagged_helper_net` is a Train family: `shift_chain_cancel` already shares its net-offset algebra, so it cannot be an out-of-distribution Dev family.
- Every item has `meta.scope` (row / win / grp / glob; twins share it) and every LEAK / CLEAN item `meta.rescued` (measured: `is_rescued`); LEAK and CLEAN items never
  have `meta.miss`. Twins link by `twin`. No code, template or pivot is in both splits.
- **Cousins of Dev-Hard5 (`check_properties`, `cousin_families`):** a NEW train template (one this file adds) is a cousin of a Dev-Hard5 family when its decisive step uses that
  family's construct in any spelling, found on the syntax tree (`constructs_of`), not by name: *resample_closed_label* = time-bucketing (`resample`, `pd.Grouper`, a groupby on a
  floor division of the time stamp, read back by a shift by the bucket width or taken at the bucket's first / last value, or a `(ts // w) * w` stamp); *self_join_key_offset* =
  a frame or series aligned to itself through arithmetic on a time key (merge, merge_asof, join, map, reindex, a dict of keys) where the key arithmetic differs between the twins;
  *qcut_bucket* = quantile / rank bucketing or ranking (qcut, cut, digitize on quantiles, floor(rank * q), a rank, an expanding or rolling rank by any spelling, `apply` included);
  *visible_callable* = a function defined in view and called by name whose body or default looks ahead; *label_rolling* = any windowed aggregate (rolling, expanding, ewm,
  `agg` / `aggregate`, `apply`, `sliding_window_view`, a windowed cumsum) of a forward-moved return or label (the shift amount may sit in a variable). Names are bound (an assigned
  name, a defined helper, a held constant) before the constructs are read. Every way to move a series in time is one operation in the normaliser (`body_tree`: `shift`, `lag`,
  `np.roll`, a slice or `iloc` offset, an `np.r_` / `concatenate` / `pad` prefix, ...), which also feeds a secondary similarity report: each new template's draws are compared to the
  stock draws of the five families by Jaccard similarity of their operator paths; `COUSIN_TAU` (0.875) is set between the lowest similarity of the 14 respelled controls and the highest
  of the stock templates that show no construct (0.611); `check_properties` refuses a build when it is not between them, or when any of the 26 real-snippet construct controls
  (`CONSTRUCT_CONTROLS`: a rolling `agg('var')` / `aggregate(np.var)` or a `sliding_window_view` of a forward return, `np.floor(x.rank(pct=True) * 4)`, `np.digitize` on quantiles,
  a groupby on `ts // w` or a `Grouper` as a resample, merge_asof / dict map / reindex on `ts - k`, a named callable with `iloc[2:]` or a default `k=-2`, `shift(k)` with `k=-1` in a
  variable, and the five removed templates) goes unflagged or any of the 8 negatives (`CONSTRUCT_NEGATIVES`) is flagged. Removed from Train for being cousins: `anchor_last/rescued` and
  `group_aggregate/rescued` (`groupby(ts // w).transform` shifted by the width), `asof_merge_direction/nearest` and `/forward` (key arithmetic decides), `full_sample_rank/numpy_one`
  (`_fr_numpy`); their makers stay as `REMOVED_H1`, the controls. The stock templates that show a construct (nine: `dataflow_shift/names`, `full_sample_rank/numpy`, `full_sample_rank/pandas`,
  `group_aggregate/transform`, `index_gather/iloc`, `lagged_helper_net/helper`, `roll_wrap/roll`, `shift_chain_cancel/chain`, `reverse_in_function/helper`) are the sealed generator's own:
  reported in the manifest (`properties.stock_cousins_reported`), never gated. Every rescue now comes from its own family's spec (RUN5_BLOCKLIST.md): `anchor_last/rescued_loop` measures the bar against
  a running level of its series (the running peak or trough, an expanding, rolling or exponential mean). Each row is computed over the prefix up to it
  (`x.expanding().apply(lambda s: s.iloc[-1] - <level>.iloc[-1])`), and the twins differ in one name: the level of the prefix `s` (CLEAN: the level as of the row, a drawdown
  from the peak, a ratio to the trailing mean) or of the whole series `x` (LEAK: the period's end, broadcast back). Repair 6 removed its identity slice
  (`ref.iloc[:len(ref)]`) and its unused loop. `bfill/rescued_limit` and `/rescued_assign` keep `bfill` in both twins and differ in the shift that reads it back; their lead
  and gap are drawn with a 2-bar margin and a base of up to 14 bars (R2 stays in band), so the LEAK twin's two shifts never cancel (repair 6: 56 LEAK twins had `.shift(-k).shift(k)`). The nearest Dev-Hard5
  neighbour of every new template is in `properties.dev_hard5_neighbour`.
- **No dead code and no no-op in the run-5 templates' items (R3a, R3b):** the per-family token gate and its decoy lines (`FAMILY_TOKEN_DECOY_SPECS`, the `_two` decoys of the
  run-5 templates) are gone. `dead_bindings` is an AST def-use pass from the entry functions (`feature`, `backtest`, `decide`, `split`) back through every binding: a statement whose
  value never reaches an output is dead. `noop_sites` finds identity arithmetic and slices (`x*1`, `x/1`, `x**1`, `x+0`, `x-0`, `[::1]`, `[:]`, `[0:]`, `.shift(0)`, `np.roll(x, 0)`, ...), slices to the full length
  of their own series (`x[:len(x)]`, `x[:x.size]`, `x[:len(x.index)]`, `x[:x.shape[0]]`, `x.iloc[:len(x)]`) and two adjacent shifts that cancel (`x.shift(-k).shift(k)`).
  `check_properties` refuses a build with either in an item of a run-5 template (stock `c2_tasks` templates and the module-level decoration blocks are outside the check; the items whose
  project-module decoration is dead are counted in `properties.honesty`). A rescued pair (`is_rescued`) holds the suspicious operation (`SUSPICIOUS_TOKENS`) in the LIVE code of both
  twins, the CLEAN twin's operations a subset of the LEAK twin's.
- **The pooled token / length AUC is no higher than run 4's (R3c):** the seal-style pooled leave-one-family-out AUC (`c2_seal.shortcut_auc`) on Train with comments stripped
  (`strip_comments`) must not exceed the same number on run 4's Train (`DATA4_DIR/train.jsonl`, recomputed under the same code); both are in `properties.pooled_shortcut_auc`.
- **No token of run-5 code tells UNCLEAR, and Dev's UNCLEAR is no easier to read than run 4's (R4):** a logistic model on the lowercased `CountVectorizer(min_df=2)`
  vocabulary, fitted on Train, scores Dev's UNCLEAR with an AUC no higher than run 4's data under the same code (`unclear_bow_auc`; both in `properties.unclear_dev_auc`). Every
  token held by 30 items or more with P(UNCLEAR | token) above 0.35 gets an origin (`unclear_token_origins`): "run-5" when run-5 code writes it (raw draws of the run-5
  templates, kinds and project decoration, `origin_vocabularies`) and the split as the stock generator alone would write it (`without_run5`) does not hold it over the cap;
  only those are gated. The rest are reported in `properties.unclear_tokens.*.over_cap` with their source, by provenance: a stock UNCLEAR kind or a stock template
  (its own code), a stock decoy line (a dead statement of those draws, e.g. `_F_DECOYS`' `next_bar`, `n_rows`, `first_close`), `c2_tasks` decoration, or blocklist 3b's design (`R4_DESIGN_KINDS`: `unclear_partial`, whose decidable twin is a train family).
  Dev's UNCLEAR quotas were re-balanced for this: `unclear_sort_key` drops from 63 to 24 items (config_object 75, callable_argument 75, partial 76; still 250, 20%), because
  every one of its items writes `sort_values` and `sort_index` and only the 45 decidable `sort_then_cumulate` items of Dev do, which put those run-5 words at P(UNCLEAR) 0.58;
  a quota, not a new spelling (manifest `dev_unclear_quota_change`).
- **The length of the code does not tell UNCLEAR in Train, and run 5 adds none in Dev (F1):** in Train the AUC of the line count and of the number of top-level
  defs, UNCLEAR against decidable, is at most max(0.60, run 4's same AUC + 0.05) (`length_aucs`, `length_offenders`). In Dev only run 5's contribution is gated:
  each AUC is at most the stock-only split's (`without_run5`) + 0.02 (`length_run5_offenders`). Both runs and the stock-only Dev numbers are in
  `properties.length_auc`.
- **Known limitation of the Dev UNCLEAR measurement (reported, not gated):** in Dev the line count tells UNCLEAR from decidable with AUC about 0.72 and the
  top-level-def count with about 0.68 (run 4: 0.51 / 0.52). The cause is stock code under the R6 composition. The stock kinds `unclear_partial` (about 26 lines,
  two or more defs in every item) and `unclear_callable_argument` (two or more defs in about 65%) are longer than the short stock Dev families. R6's 8 x 45 + 2 x 70
  pairs hold the long `visible_callable` and `visible_config` families to 45 pairs each, where run 4's Dev had 158 items of each. The stock-only Dev split reads
  higher than the whole one, so run 5 does not add to it. The model learns from Train only, where length tells nothing, so this Dev correlation cannot become a
  learned shortcut; a Dev score on UNCLEAR may still partly reward a length rule. Changing the Dev composition was rejected because it would gut the per-family
  Dev counts. Recorded in the manifest as `properties.length_auc.dev_known_limitation`.
- **An integer of the pivot line seen again elsewhere does not tell CLEAN, nor LEAK (M1):** the rule "the pivot line (the line that differs from the twin, comments
  stripped) holds an integer other than 0 and 1 that appears again in the rest of the code: CLEAN; else LEAK" and its inverse may each score, in each train family,
  at most max(0.65, run 4's two-sided accuracy for the family + 0.05), and 0.65 for a family run 4 lacks (two-sided: max(acc, 1 - acc); `equal_constant_accuracy`,
  `equal_constant_offenders`). It is read twice, over the live lines and over every line, and both readings are gated (`properties.equal_constant`, with run 4's).
  In repair 6's data it scored 0.88 (dataflow_shift), 0.86 (index_gather), 0.87 (index_expr_slice) and 0.78 (future_shift_feature), against about 0.50 in run 4,
  and shift_align's inverse 0.74: a CLEAN twin took the value back by exactly the constant that brought it ahead in 80% of the draws. In those families a shared,
  live third constant (the slice width, a warm-up, the window of a trailing-volatility scale of the signal or the position) is, by a coin per pair, the LEAK
  twin's or the CLEAN twin's pivot integer (`M1_ECHO_P` 0.5, `_echo`), so a repeated integer carries no label either way.
- **The boundary twin is not over-taught (R8):** a net-offset rescue is CLEAN when the gap that takes a value back is at least the lead that brought it ahead (more
  than it, when strict). The twin on that boundary (lag == lead) is true semantics, so "lead and gap equal: CLEAN" is a correct rule, but it must not be the usual
  CLEAN twin. Every run-5 template that draws a lead and a gap (`_lead_gap`, also where they are written as `2*h+1`, `(W-1)/2` or `rolling(k+1)`) puts its CLEAN
  twin past the boundary in about 70% of the draws (`M1_P_UP`; it was 20%), and, where a strict rule makes the LEAK twin the boundary one, that twin a bar further
  off in 70% (`M1_P_FAR`). Measured from the code, per form (400 draws each), the CLEAN twin is past the boundary in 67-73% of the draws of every form
  (`lagged_helper_net`'s `triple` form read in order, repair 10: its inner `lag(x, 1)` comes before the lead and is no bar of gap). The drawn offsets and
  the echo constant go into the draw's meta (`_recorded`); the gates read them, and the writer drops both keys (`GEN_META`): a data file never holds them. Per train family, gated in `check_properties` (`boundary_offenders`;
  `properties.boundary`): the share of CLEAN twins on the boundary is at most 0.45 (`boundary_shares`); "lead and gap equal: CLEAN" scores at most 0.75
  two-sided (`role_equal_accuracy`; its semantic ceiling is 0.5 + 0.5 x the boundary share); and "the shared constant equals the twin's lead or gap: LEAK",
  where it fires on 20 items or more, scores in [0.35, 0.65] (`echo_rule`). Stock templates' items carry no drawn offsets and are not counted.
- **The recorded offsets are the written ones (R9.2):** `written_offsets` reads each item's lead and gap off its AST by role (the bar count that moves a value ahead, the
  one that takes it back: a negative shift, the half of a centred window or kernel, `rolling(k + 1)`, `np.full(k, ...)`, the `+ a - b` of an index, the arguments of
  the `lag` helper read in the order applied (R10.1), the publication lag of the events and the `+ k` the code waits). `check_properties` refuses a build in which any item's recorded
  offsets differ from them (`offset_mismatches`; `properties.boundary.recorded_equals_written`), and a test proves it over 150 draws of every run-5 template that
  records offsets; the manifest also gives the boundary shares computed from the code (`written_clean_share_on_boundary`). Repair 8's `lagged_helper_net`
  `nest_r` form wrote its CLEAN twin on the boundary whatever was drawn (0.603 of the family's CLEAN twins on the boundary, measured from the code, against 0.444
  recorded): it now writes the drawn gap (`lag(lag(x, -lead), gap)` against the LEAK twin's `lag(lag(x, gap), -lead)`).
- **The offsets are read in the order applied (R10.1):** repair 9 added up every positive `lag` of a `lagged_helper_net` chain wherever it sat, but only a lag applied
  AFTER the lead takes the value back: `lag(lag(x, 4), -4)` reads its last 4 rows past the end of the data (its NaN tail), a LEAK with gap 0, not a twin on the
  boundary (39 of 63 such LEAK twins read "gap >= lead" summed blind). The reader (`_lag_chain_lead_gap`) walks the chain from the inside out and counts as gap only the
  lags after the one negative lag; the `nest_r` LEAK twin records gap 0 and the `triple` form its drawn offsets. A test runs every twin of 40 draws of every run-5
  template that records offsets: "gap - lead >= need: CLEAN", read in order, is the item's label and its executed truth (truncation for feature and events items; for
  the strat items, every twin of a kept pair).
- **The M1 rule is also read inside each run-5 template (repair 9):** two-sided, in each run-5 template with 20 pairs or more, both readings, at most 0.75
  (`template_m1`, `template_m1_offenders`; `properties.template_m1`), so a template cannot hide an equal-constant shortcut in its family's average. The removed
  `shift_align/rescued_series` is its control: drawn 240 times and kept as a build keeps its pairs, it must be flagged (`removed_m1_control`).
- **The surplus is spread (R9.3):** a CLEAN twin past the boundary is 1, 2 or 3 bars past it, evenly (`M1_SURPLUS`; a lead of 1 bar can cap it), so "gap - lead in
  {0, 1}: CLEAN" is no longer the same rule as "gap >= lead". Per train family with 20 or more CLEAN twins past the boundary, at least 30% of them are 2 or more bars
  past it (`surplus_offenders`; `properties.boundary.surplus_2plus_share`). "gap = lead + 1: CLEAN", a true sufficient condition, is reported per family
  (`plus_one_accuracy`). To keep R2 in band with the wider surplus, the drawn bases reach further: `future_shift_feature` 18 bars (16), `shift_chain_cancel` 12 (10),
  `mask_then_agg` 10 (8), `window_then_shift` 14 (12), `lagged_helper_net` 12 (10).
- **No P&L position is sized by the bar it earns (R9.1):** repair 8 scaled the `shift_align` rescued positions by `ret.rolling(k).std()`, a window that ends at bar t, and
  returned `pos * ret`: the size of the position held over bar t read bar t's return, a same-bar look-ahead in CLEAN items that the strat detector does not see. The
  scale now reads the returns through t - 1 (`_vol(..., lag=True)`: `ret.shift(1).rolling(k).std()`), in both twins; the scale no longer writes `min_periods=2`, a constant 2 that stood on a line of
  every item and met the small pivot integers of `shift_align/rescued_inline` (2 is not a bar count of the pair). A static gate reads every run-5
  P&L item (`pnl_size_latest`: it follows the bindings of `backtest` and gives each value the latest bar it reads, a `.shift(k)` taking k off and a window ending at
  its bar) and refuses a build in which a CLEAN item's position size reads bar t or cannot be read (`pnl_offenders`; `properties.pnl_same_bar`, the stock P&L
  templates reported).
- **The P&L checks fail closed (R10.2):** repair 9's reader passed any operation it did not know (a backward fill, an interpolation, a sort, `np.roll`, a helper, a
  later return on the return side) and read `rolling(k, closed='left')`, which ends at t - 1, as reading bar t. It now knows a short list of operations (a column,
  `shift`, a window statistic of `rolling` / `expanding` / `ewm`, with `closed='left'` ending a bar earlier, `pct_change` / `diff`, `fillna` of a constant, listed
  elementwise methods and numpy functions, arithmetic and comparisons); a whole-series statistic reads the last bar, and anything else makes the item unreadable, which
  fails. Beside it, an execution check (`pnl_exec_violation`) runs each run-5 P&L CLEAN item on the strat detector's frame: the operand of the returned product
  that equals the close's t - 1 -> t return is the return (if neither does, it fails), and the other, the size, may not move up to bar t when every price from bar t
  on is changed (8 bars t). A test holds the verifier's probes: each fails at least one check, and the causal forms (`closed='left'` too) pass both.
- **Callables and NaN-only leaks (repair 11):** repair 10's reader read a lambda as reading nothing, so `pos.where(lambda s: s.shift(-1) > 0, 0.0)` passed it. A
  callable is now unreadable (it fails) unless it is a one-argument lambda passed to `where`, `mask`, `pipe`, `apply`, `transform` or `agg`: its body is then read with
  its argument bound to the receiver (a causal lambda may still be refused: false positives are accepted). The execution check also cuts the data after bar t
  (every bar since repair 12) and requires the size and the return up to bar t to be the same, NaN-ness included (NaN against a value is a change), so a leak that only moves
  which rows are NaN fails it. The static side takes as the return only the close column's `pct_change()`, and reads a module constant that `backtest` rebinds as
  unknown (unreadable) unless both bindings are the same integer literal. The audit of every run-5 template whose output is a P&L or a fill: `shift_align/rescued_series` (now removed) and `shift_align/rescued_inline` (the
  scale, fixed); `fill_close_open/rescued_{where,mask,numpy}` (the position reads the bar's open and close and is filled at the next open: the P&L the fill
  detector computes is over the next bar; no sizing); no other run-5 template returns a P&L. Every trailing-volatility scale (`_vol`, also repair 7's in
  `future_shift_feature` and `dataflow_shift`) turns a zero std into NaN (`.replace(0.0, np.nan)`), so a flat stretch gives NaN, not inf.
- **The P&L execution check reads every bar, and the module's shape is whitelisted (repair 12):** the sampled checks of repairs 10-11 started at a quarter of a
  2500-bar frame and read 8 or 32 bars, so a leak behind a warm-up, on one bar in three, or only in the first bars passed them; and the static reader trusted names
  the module could rebind (`df`, `np`, a module constant changed by `-=`, a decorator, a monkeypatched `pd.Series` method).
  - Execution (`pnl_exec_violation`, the primary guard): three frames of 240 bars (`pnl_frames`: a random walk; a 41-bar flat stretch and a +100% jump; an uneven
    `ts` with a spike every 9th bar). On each, the operand of the returned product that equals close[t] / close[t-1] - 1, computed from the frame, at every bar
    t >= 1 is the return (else the item fails); the other is the size, and at EVERY bar t from the first: the size up to t on the data cut after t - 1 (bar t's values
    replaced) is the size on the whole frame, NaN-ness included, and the size up to t does not move when every value from bar t on changes. In repair 12 the
    check ran in the build's own interpreter and put back only the attributes of the listed pandas classes and of the `pandas` / `numpy` modules (a change to
    one failed the item); pandas options, the numpy error state, the contents of a class's list or dict and unlisted classes were not covered, and verdicts were
    cached across items. Repair 13 replaces this (below). The 77 CLEAN items of the build took about 34 s in all (0.44 s each).
  - Shape (`pnl_shape_violation`): the module is inert and `backtest` reads nothing of it but imports and str / int / float constants (the rules are in the source).
    The generator's decoration (settings dicts, namespaces, project calls, helper classes, unused helpers) fits it; a module of imports, constants and undecorated
    functions only would refuse 35 of the 77 CLEAN items, whose bytes are fixed.
  - The reader's integer constants come from `backtest`'s own body (`_int_env(tree, fn)`), and the return operand is read by the binding in force where it is used.
  - The manifest's `properties.pnl_same_bar.gated` sentence is left as repair 10 wrote it (repair 12 is gate-only: the manifest keeps its bytes); this bullet
    describes the checks the gate now runs.
- **Threat model of the P&L gate (repair 13, the lead's ruling):** the gate guards against mistakes in this generator's own templates, which are honest pandas
  and numpy code.
  - In scope: any honest pandas or numpy spelling, including behaviour that depends on the length of the data or on its values up to the strat oracle's frame
    length (2500 bars, `series_len_exploit`).
  - Out of scope, but failed closed by name: introspection of the interpreter or of the checker. The shape rule fails a module that names `gi_frame`, `f_back`,
    `f_globals`, `f_locals`, `f_builtins`, `f_code`, `_getframe`, `sys`, `inspect`, `gc`, `builtins`, `__builtins__`, `globals`, `locals`, `importlib`,
    `__import__` (and the other frame attributes in `_PNL_INTROSPECTION`), or any dunder name, wherever it stands.
  - Out of scope, documented: a leak that depends on data values the check's frames lack, or that starts beyond the 2500-bar oracle length (verifier 13's N16-N18:
    a price level, a volume level, a rare `ts` value; each still fails the static reader here, which reads them as unreadable).
- **The P&L gate closes its static bypasses, reads a 2500-bar frame and checks each item alone (repair 13):**
  - Reader (R13.1): `a @ b` (and `dot`) is a whole-series sum, so unreadable; `.rolling` takes only the window positionally and `.expanding` / `.ewm` nothing
    (`center`, `closed` and the rest must be keywords); `.shift` takes `periods` only (no other positional argument, no `fill_value`); EVERY binding of `backtest`
    is read, used or not, so an unread call such as `df.update(...)` or `pd.set_option(...)` makes the item unreadable; a walrus anywhere fails the shape rule, and
    so does an integer name bound more than once in the module's own scope or in `backtest`'s; so does module code that calls a numpy or pandas function.
  - Length (R13.2): `pnl_frames` adds a fourth frame of `max(PNL_LONG_LEN, series_len_exploit)` = 2500 bars. On it the return equality is checked at every bar and
    the cut check runs at every bar t; the perturbation check (all values from bar t on changed) runs on the three short frames only, for cost.
  - Isolation (R13.3): `pnl_exec_violation` runs each item's check in a fresh interpreter (`python -I`, given this module's source and the item's code on stdin,
    its verdict read back after a per-call random nonce), so nothing an item does to the libraries, to the checker's frames or to its cache reaches another item's
    verdict; the verdict cache lives in the calling interpreter, which runs no item code. Inside that interpreter (`_pnl_exec_guarded`) the check records, and
    afterwards compares and puts back, the attributes of the listed pandas classes (`_pnl_lib_classes`) and the contents of their list / dict / set attributes,
    the `pandas` / `numpy` module attributes, the pandas options and the numpy error state; a change to any of them fails the item.
  - Cost: the 77 CLEAN items of the build take about 129 s in all (1.7 s each: interpreter start about 0.3 s, the long frame's 2500 cuts most of the rest); the
    77 LEAK twins fail early (0.34 s each). All 77 CLEAN items pass and all 77 LEAK twins fail.
  - The P&L tests and their mutants are in `tests/tools/test_tinker_gym_c2_run5_pnl.py`; each mutant is killed by a narrow test on a fixed set of probes.
- **No CLEAN item of a run-5 template reads a whole-series statistic (M2):** a mean, median, std, var, quantile, min, max, sum or rank of the whole series (the
  pandas methods and the numpy functions, `np.argsort` as a rank) reads the future, and the stock families label it LEAK (`full_sample_scale`, `full_sample_rank`,
  `cumulative_share`). `whole_series_stats` finds one in the live code unless it is taken in an explicitly bounded window: a `.rolling`, `.expanding`, `.ewm` or `.resample`
  object, a slice with an explicit bound (`x[lo:hi]`), or the window argument of a function such an object applies (and a `.pipe` / `.apply` of a series made of that
  window only). Row-wise statistics (`axis=1`) are not series statistics. `check_properties` refuses a build with one (`whole_stat_offenders`; count in
  `properties.whole_series_stats_in_clean`). The repair-6 audit of every run-5 template's CLEAN twin (80 draws each, Train and Dev) found one: `shift_align/rescued_series`
  thresholded the signal at its full-sample median (`np.sign(nxt - nxt.median())`, 10 CLEAN items); it now uses a constant threshold
  (`np.sign(nxt - 0.0005)`; an expanding median of the moved `nxt` would be the label_rolling construct, a Dev-Hard5 cousin).
- **No run-5 item computes a constant (F2):** every LEAK / CLEAN item of a run-5 template is run on the frame its detector reads (`executed_output`); none may return an
  output that is constant across rows (`constant_output_items`; counts in `properties.constant_outputs`).
- Run 4's data (the references of R3c, R4 and F1) is read from `~/valedia-bigrun/tinker-c2r35/data4` (`DATA4_DIR`) or from `--data4-dir`.
- **No constant gives the truth away (R2), in every train family, none exempt:** the lead and the gap of a lag shape are drawn so that either one differs between the
  twins (a coin), so the last, the first and the largest unsigned integer on the pivot lines (a pivot line with no integer counts as the value below every integer) have an
  AUC in [0.35, 0.65]. Stock families whose own draws are out of band (`fill_close_open`, `full_sample_rank`, `reversed_pass`, `lagged_helper_net`, `visible_partial`) get
  run-5 templates and weights that put the family in band. Dev is reported (`properties.constant_auc.dev`), not gated.
- **Project imports do not tell UNCLEAR from decidable:** P(UNCLEAR | the code imports a stand-in project module) equals P(UNCLEAR | no import) within 0.05 in Train
  (about 0.20 each; Dev has no project import). The sibling helper names of `omitted_helper_source` (`to_float`, `fill_gaps`, ...) also stand in decidable items.
- `full_sample_rank` is a structural rewrite (not rescued); rescued pairs are 62-68% of the train pairs (65.09%; the manifest's
  `composition.train.rescued_share`). `zero_phase_filter` rescues contrast filtfilt with causal
  lfilter (taps reversed), with no prefix slice. Reversing symmetric taps is by design: it teaches that a kernel's orientation is not time's orientation.
- The UNCLEAR kinds that read a value from a project module (`omitted_env_setting`, `omitted_classattr_base`, `omitted_helper_source`) are run against stand-in
  `labkit` / `alphalab` / `quantkit` packages the module registers in `sys.modules`; a share of the decidable items shows the same imports on a line no output depends on,
  so the import alone does not give an UNCLEAR item away. These project-module blocks are DEAD BY DESIGN (about 1170 train items): module-level lines no output depends
  on, realistic noise of the same kind as `c2_tasks`' own decoration. They remove the cue "a project import or a config read means UNCLEAR" and write no word that gives
  UNCLEAR away; R3a passes over them and counts them (`properties.honesty.*.project_decoration_items`).
- **Other known limitations (reported, not gated):**
  - A leak that depends on the data and never shows on the execution check's frames (one that starts only beyond the 2500-bar long frame, or on a price, volume
    or clock pattern the frames lack) is out of reach of a static and execution gate (out of the threat model above); the data's own truth is the executed oracle.
  - Near-constant outputs (L4): F2 refuses only outputs that are exactly constant across rows; an output that varies on a few rows only passes.
  - The binary def-count variant (L5): F1 measures the number of top-level defs; "two or more defs" as a yes / no reads a different AUC and is not gated.
  - Character length (L6): F1 gates the line count and the def count, not the number of characters.
  - The as-of cousin (R1): the as-of merge construct's likeness to a Dev-Hard5 template is reported, not gated (the lead's ruling).
  - `lagged_helper_net`'s nested LEAK twins whose lag comes before the lead (`nest_r`, and `triple` with a gap one bar short of the lead: 39 of the 63 Train LEAK
    twins) leak only through their NaN tail (R10.1, the lead's ruling): their values never read a later bar, so the order of the lags is the cue; truncation
    (executed truth) labels them LEAK, as a lead applied after a lag cannot be computed at bar t in real time.
  - The `lagged_helper_net` nesting (LOW-2): its helper nesting follows the `c2_tasks` convention of the stock family, left as it is.
  - The static gates read syntax: the whole-series statistic gate (M2) does not follow a statistic into a named helper function; no drawn item has one.
  - The no-op gate (R3b) knows the spellings it lists; another spelling of an identity (e.g. `x.shift(2).shift(-1).shift(-1)`) is not caught; no drawn item has one.
  - `shift_align/rescued_series` is removed from the rotation (R9.4, the lead's ruling after repair 9): its far-off LEAK twins (the signal reads further ahead than the
    position is lagged by 2 bars or more) execute clean under the strat detector and are dropped (`M1_P_FAR` had no effect there; about 20 pairs were kept), so every
    LEAK twin kept read exactly bar t, lead == gap, and its pivot integer always equalled the other, shared bar count: inside the template the inverse equal-constant
    rule scored about 0.85, hidden in the family's average. `shift_align`'s rescued pairs now come from `rescued_inline` (the stock templates as before); the maker is
    kept as a control (`REMOVED_R9`) that the per-template M1 guard must flag.
- `replay.jsonl` is `c2_tasks.replay_items(600)` (as run 4); `c1_dev.jsonl` is C1's in-distribution Call-1 eval slice (a), built as the trainer builds C1's slices.
  `run5.heldout` (`file`, `sha256`) is the seal ticket's pin; the held-out file is never read here.
- **Per-step loss:** every `run5_step` line of `metrics.jsonl` now carries `loss` (the step's returned `loss`, else its first `loss...` metric, any finite real number
  that is not a bool, numpy floats included, as a float; `null` when none; it never raises: `10**400`, `Decimal`, a 0-d array, `inf` and `nan` give `null`).
- **Tests:** `tests/tools/test_tinker_gym_c2_run5_data.py` (composition, rescued measure, scope, twins, dual witnesses, disjointness, cousins (the normaliser, the positive controls, the calibration, the construct detectors and their controls and negatives), determinism, the files and
  manifest, the trainer's own `load_data5`, the cousin / constant / import-balance properties, the R3a dead-code and R3b no-op checks with their positive controls (a dead line and a `*1` written into a run-5 item are caught), R3c and R4, a mutant table
  that includes mutants that drop one spelling from the normaliser and must be caught by a positive control). Run through `test-slot`; the module builds the real data once (about 90 s).
