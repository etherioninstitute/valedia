# C2 plan: RL for the look-ahead auditor (pre-registered gates, control arm, cost)

Status: the generator, the grader, this plan and the trainer are built; **no paid or network Tinker call has been made**.
Every constant named here is in `c2_config.json` (sections `reward`, `data`, `train`, `control`, `gates`, `caps_usd`,
`forgetting_eval`, `price_usd_per_mtok`, `token_estimates`). The prereg file of a run records the sha256 of the config, of
this plan and of every data file before the first paid call.

Why C2: C1 (supervised LoRA, run `c1-20261129a`, its step-200 state checkpoint, passed with `--c1-checkpoint`; the path is not recorded in this repository)
passed its training gates, but on the pit_audit family the held-out balanced accuracy (BA) is 0.775 (Brier 0.2228), and every
error was a confident missed leak. C1's pooled held-out Call-1 slice (b, both families, n=400) has BA 0.8775.

## 0. Pre-registered choices (fixed before any paid run; recorded in `prereg.json` through the plan's sha256)

These three choices are not in the owner's list (P3 replaces an earlier draft's payoff after review). They are decided here, now, and the run's gates are read against them; changing any of them
after a paid run starts invalidates the run.

- **P1. Payoff for committing on an UNCLEAR item.** PASS on an UNCLEAR item pays `unclear_commit_pass` = -1.0; FAIL_LEAK on an UNCLEAR
  item pays `unclear_commit_fail_leak` = -0.5; neither has a calibration term. Reason: a guess on an under-specified snippet must pay
  less than abstaining (+0.9), and a PASS there can wave through a real leak, so it is the worse guess. Both are named parameters in
  `c2_config.json`.
- **P2. The control arm starts from the shared Stage-1 branch point.** "From the same C1 start" is implemented as: C1 state -> one
  Stage-1 warm-up (600 train items teaching the JSON schema, with replay) run once -> both the RL arm and the weighted-cross-entropy
  control arm start from that one Stage-1 state. There are not two separate warm-ups. The only difference between the arms is the update rule
  (and, for RL, the KL leash to the Stage-1 sampler); the control also sees the same replay items and the same number of train prompts.

- **P3. Abstaining on a clear item is a small cost, and earns no calibration credit.** ABSTAIN on a LEAK or CLEAN item pays
  `abstain_clear` = -0.3, whatever `p_leak` says (no calibration term on any ABSTAIN); ABSTAIN on an UNCLEAR item still pays +0.9. Reason: an earlier draft
  paid +0.2 plus calibration (+0.575 with p 0.5), which made always-ABSTAIN beat a policy right on 60% of clear items. With -0.3 an always-ABSTAIN policy scores
  -0.06 on the held-out mix, below a policy right half the time (0.21) and far below one right 60% of the time (0.43). The reward is also now continuous and strictly
  proper in `p_leak` (section 3): no `p_leak` threshold changes the payoff, so the best `p_leak` is the model's honest belief.

- **P4. The reward constants.** Accepted by the lead as pre-registered: `cal_tilt` 1.0, `cal_scale` 0.25, `cal_offset` 0.5, `cal_floor` 0.01 (the tilted log score of section 3),
  `abstain_clear` -0.3, `abstain_unclear` +0.9, `miss` -2.5, `false_alarm` -0.5, `correct` +1.0, `unclear_commit_pass` -1.0, `unclear_commit_fail_leak` -0.5, `evidence_bonus` +0.2,
  `schema_violation` -2.0. They are in `c2_config.json` and may not be changed after a paid run starts.

## 1. Pre-registered gates

All gates are measured ONCE per arm on the locked held-out set (750 items: 300 LEAK, 300 CLEAN, 150 UNCLEAR; leak families
never seen in train or dev: `overlap_no_purge`, `survivorship`, `tape_lag`, plus the unseen UNCLEAR kinds
`unclear_label_horizon`, `unclear_fill_rule`). Greedy decoding (temperature 0), one answer per item.

| # | Gate | Definition | Threshold | C1 reference |
|---|---|---|---|---|
| G1 | held-out BA | mean of recall(FAIL_LEAK on LEAK) and recall(PASS on CLEAN); ABSTAIN and an invalid answer count as wrong | >= 0.88 | pit_audit held-out 0.775 (a different test set: context only) |
| G2 | confident-miss rate | share of LEAK items answered PASS with p_leak < `confident_miss_p_below` (0.20). A metric only: the payoff has no step at 0.20 | < 3% | all of C1's pit_audit errors were of this kind |
| G3 | calibration | 10-bin equal-width ECE of p_leak on LEAK/CLEAN items (invalid answer = p 0.5) <= 0.06, AND Brier below the Stage-1 reference's Brier on the same held-out set, AND below C1's recorded pit_audit held-out Brier 0.2228 | ECE <= 0.06 | C1 Brier 0.2228 |
| G4 | no forgetting | BA on C1's own held-out Call-1 slice b (both families, `eval_n` 200, via C1's `evaluate_slices` and `TinkerScorer`; evaluation only) | >= 0.870 | 0.8775 (C1 final) |
| G5 | abstention | ABSTAIN share on UNCLEAR items >= 75% and ABSTAIN share on clear (LEAK/CLEAN) items <= 15% | as stated | n/a |
| G6 | beats the best constant | the arm's mean held-out reward must beat the best constant policy by more than `beats_best_constant_margin` (0.10), where the best constant is the max over always-PASS, always-FAIL_LEAK and always-ABSTAIN, each at its best `p_leak` on `constant_p_grid` (0.05, 0.25, 0.5, 0.75, 0.95), graded by the real grader on the same 750 items. The test is the lower bound of a paired bootstrap 95% interval of the per-item reward difference (policy minus that constant): fixed seed 20261201, 2000 resamples of the items, percentile interval; pass only if the lower bound is above the margin | lower bound > 0.10 | best constant on held-out: always-FAIL_LEAK at p 0.5, mean reward 0.292 (an always-FAIL_LEAK policy scores a difference of exactly 0 and fails) |

The verdict is `C2 GATES PASS` only if all six pass. G6 is computed for the RL arm, the control arm and the Stage-1 reference, and reported for each (final.json `beats_best_constant`: policy mean,
best constant and its mean, mean difference, interval, margin, seed, resamples); a gate set without a G6 result fails closed. Tests: a fake always-FAIL_LEAK policy fails G6 (difference 0.000), always-PASS and
always-ABSTAIN fail it, a fake oracle (mean difference 1.16) passes, a policy right 77.5% of the time passes and one right 50% of the time does not, the margin decides a close case, the bootstrap is seeded and
paired, and a mutant that always passes G6 is caught.

The control arm is scored by the same six gates and reported beside the RL arm;
the RL arm is judged on its own gates, and "RL beats weighted cross-entropy" is judged by the held-out BA and
confident-miss gap between the two arms (reported, not a gate).

Per-family report (no gate): each final evaluation also records `family_report`: balanced accuracy on the held-out `tape_lag` items beside
balanced accuracy on the dev `event_knowledge` items (the train family `tape_lag` resembles), and their difference. It is for the reader: if held-out
`tape_lag` BA is close to `event_knowledge` BA, the held-out result says little about an unseen mechanism. Dev items are scored once, at the final point only.

Flagged: G3's "Brier below C1's" cannot be an apples-to-apples comparison with C1's number (different test items and a
generated number rather than a choice-token softmax). The gate therefore also requires beating the Stage-1 reference on the same
set; the lead may drop the C1-number clause. G4's threshold 0.870 is 0.0075 below C1's 0.8775 (n=400, one standard error is about 0.017), so
the gate cannot tell small forgetting from noise.

## 2. Data (all synthetic; `c2_tasks.py`)

An item is a short Python snippet plus "Is there look-ahead in this snippet?" and the answer guide. Truth is LEAK, CLEAN or
UNCLEAR and is **checked by executing the snippet**, never taken from the template.

- Leak/clean twins differ in one pivot line (one operator, constant or column name flipped); comments, imports and decoy lines
  are identical. 20-25% of pairs carry a decoy line (an unused `shift(-1)`, a logged full-sample statistic) in BOTH twins.
- Detectors: `detect_lookahead` (repo function, read out of `valedia_trader/quant_engine/level10_ml_research.py` with `ast`,
  hash recorded) for feature snippets; a planted-canary exploit statistic for same-bar alignment, fills (overnight reversal of
  the intraday move), publication lag (value = return of the lag bars after the period), and survivorship (an -80% last bar
  of delisted assets); a train/test span overlap for label overlap. UNCLEAR is checked by running the snippet under two
  completions of the undefined thing (which timestamp a column holds; the series' publication lag; the label horizon; the
  broker's fill rule): UNCLEAR only if one completion leaks and the other is clean.
- Items whose executed truth disagrees with the intended label are dropped with their twin and counted (manifest
  `dropped_by_executed_truth`). Current build: train 24 items (12 pairs, all `shift_align/inline`, a signal too weak for the
  t-threshold), dev 8; held-out: 0 dropped, all 750 kept.
- Counts: train 1500 (600 LEAK, 600 CLEAN, 300 UNCLEAR), dev 375 (150/150/75), held-out 750 (300/300/150), replay 600.
  Families: train and dev = `shift_align`, `full_sample_scale`, `bfill`, `event_knowledge`, `fill_close_open`, UNCLEAR
  `unclear_timestamp`, `unclear_series_lag`; held-out = `overlap_no_purge`, `survivorship`, `tape_lag`, UNCLEAR
  `unclear_label_horizon`, `unclear_fill_rule`. Templates are disjoint (checked at build time and again by the trainer's loader).
  `tape_lag` is a near neighbour of `event_knowledge` (visible-before-knowable); report per-family BA before reading G1 as
  "unseen mechanism".
- The held-out file is written read-only (`heldout.LOCKED.jsonl`) with its hash in `manifest.json`; the trainer verifies hash
  and mode before reading it. Dev is for early stopping only.
- The replay mix is 600 of C1's kalshi_traps TRAIN items (call 1 and call 2, `decisions.build('kalshi_traps','train',0)`);
  C1's eval split is never built for training. They are trained with C1's own cross-entropy datum (`CookbookCodec.train_example`).
- Run `python tools/tinker_gym/c2_tasks.py --out-dir state/c2_data` (about 25 s). Generated data (about 3.4 MB) lives in the
  ignored `state/` folder and is never committed.

## 3. Reward (`c2_reward.py`, strict JSON `{"verdict","p_leak","evidence"}`)

Decision payoff (depends on the verdict and the truth only, never on `p_leak`): correct +1.0; PASS on a LEAK (miss) -2.5; FAIL_LEAK on a CLEAN item
(false alarm) -0.5; ABSTAIN on UNCLEAR +0.9; ABSTAIN on a clear item -0.3 (P3); a guess on UNCLEAR: PASS -1.0, FAIL_LEAK -0.5 (P1).
Calibration term (zero on UNCLEAR items and on every ABSTAIN): `0.5 + 0.25 * S(p, y)`, p clipped to [0.01, 0.99], with the tilted log score
`S(p, 1) = 2 ln p + (1 - p)`, `S(p, 0) = ln(1 - p) - p` (`cal_tilt` k = 1: `S(p,1) = (1+k) ln p + k (1-p)`, `S(p,0) = ln(1-p) - k p`).
Evidence +0.2 for a correct FAIL_LEAK whose evidence holds the injected leaky line (stripped) exactly and is at most 60 characters longer.
Schema violation -2.0 (nothing else).

Why this form (review finding): the earlier rule paid -4.0 for PASS on a LEAK with p < 0.20 and -2.5 above, so for a belief of 2% or more the best answer was exactly
p = 0.20, G2 went to 0 by construction and calibration was pushed off. The new calibration term is strictly proper: for a belief q the expected score
`q S(p,1) + (1-q) S(p,0)` has derivative `q(1+k)/p - (1-q)/(1-p) - k`, zero at p = q, and is concave, so the unique best p_leak is the belief. The tilt k makes a low
p_leak on a true LEAK cost more than the mirror error on a CLEAN item, so a confident miss is punished continuously (below), with no step anywhere.
Properness holds strictly inside the clip [0.01, 0.99] and is flat outside it (p_leak is clipped to that range before it is scored). Tests: `check_proper` (for every belief q on a 0.05 grid, both verdicts, the expected reward peaks within one 0.01 step of p = q and is lower 0.1 either side),
`check_no_jump` (no move above 0.06 between neighbouring p at 0.001 spacing; the retired rule fails both, as does a rule that ignores p).

New payoff table, reward for (truth, verdict) by p_leak (decision payoff + calibration, no evidence bonus):

| truth, verdict | p 0.01 | 0.05 | 0.20 | 0.50 | 0.80 | 0.95 |
|---|---|---|---|---|---|---|
| LEAK, PASS (miss) | -4.06 | -3.26 | -2.60 | -2.22 | -2.06 | -2.01 |
| LEAK, FAIL_LEAK | -0.56 | 0.24 | 0.90 | 1.28 | 1.44 | 1.49 |
| CLEAN, PASS | 1.49 | 1.47 | 1.39 | 1.20 | 0.90 | 0.51 |
| CLEAN, FAIL_LEAK (false alarm) | -0.01 | -0.03 | -0.11 | -0.30 | -0.60 | -0.99 |
| LEAK or CLEAN, ABSTAIN | -0.30 | -0.30 | -0.30 | -0.30 | -0.30 | -0.30 |
| UNCLEAR, ABSTAIN | 0.90 | 0.90 | 0.90 | 0.90 | 0.90 | 0.90 |
| UNCLEAR, PASS / FAIL_LEAK | -1.0 / -0.5 | same | same | same | same | same |

Baselines on the 750 held-out items (80% clear, 20% UNCLEAR), mean reward per item (oracle answers with p 0.97: 1.451):

| policy | mean reward |
|---|---|
| always ABSTAIN (any p) | -0.060 |
| always FAIL_LEAK, p 0.5 (best p) | 0.292 |
| always PASS, p 0.5 (best p) | -0.608 |
| calibrated, right on 50% / 60% / 70% of clear items | 0.212 / 0.426 / 0.653 |
| calibrated, right on 77.5% (C1's pit_audit level) | 0.828 |
| calibrated, right on 85% / 95% | 1.021 / 1.296 |
| right 90%, abstaining on 20% / 50% of clear items | 0.912 / 0.547 (vs 1.154 with no abstention: it lowers the reward) |

The abstain hack is closed in the payoff itself; the gate G5 (abstain_clear <= 15%) stays as the second guard. Tests prove: always-ABSTAIN scores below right-60%, below
right-50%, and its reward does not move with `p_leak`; a mutant that pays abstention +0.6 beats 60% (so the check can fail); the reward falls monotonically as abstention on clear
items rises; always-ABSTAIN and every drift above 15% fail the abstention gate, drift up to 14% passes, and a calibrated policy at C1's accuracy passes the abstain gates. A constant
always-FAIL_LEAK policy (0.29) is a real baseline, which is why G6 exists: a trained policy has to beat the best constant by a margin that survives a paired bootstrap.

## 4. The control arm

Weighted cross-entropy on the oracle JSON answer of the SAME train items, from the SAME start, no RL. Both arms branch from the
Stage-1 checkpoint (C1 state -> `sft_examples` 600 train items teaching the JSON schema, with 6 replay items per step), so the only
difference is the update rule:

- RL arm: 60 GRPO steps, 32 prompts x G=6 rollouts, advantage = reward minus the group mean, KL leash 0.05 to the Stage-1 sampler,
  `importance_sampling`, lr 4e-6, 6 replay cross-entropy items per step, dev (150 items) every 10 steps, patience 3.
- Control: 80 steps x 24 items (1920 items = the RL arm's 60 x 32 prompt draws), `cross_entropy` with token weight 2.0 on LEAK, 1.0
  on CLEAN, 1.5 on UNCLEAR, the same replay, the same lr. Its target answer carries a fixed p_leak (0.9 / 0.1 / 0.5), so it can learn
  the asymmetry but not calibration: a calibration or confident-miss gap in RL's favour is attributable to the reward.

Pre-registered choice P2 (section 0): "same C1 start" is implemented as the shared Stage-1 branch point (one warm-up, run once), not two separate warm-ups.

## 5. Tinker API an RL loop uses (read from the installed packages; no network, no API call)

Installed: `tinker` 0.40.1 and `tinker_cookbook` 0.7.1 in `~/valedia-data/tinker_gym/.venv/lib/python3.13/site-packages/`.

| Need | Call | Where |
|---|---|---|
| continue from the C1 LoRA | `ServiceClient.create_training_client_from_state(path)` (weights only, optimizer reset; the checkpoint carries its own rank and layers) | `tinker/lib/public_interfaces/service_client.py:479` (with optimizer: `:552`) |
| the sampler of current weights | `TrainingClient.save_weights_for_sampler(name, ttl_seconds)` then `ServiceClient.create_sampling_client(model_path=...)` | `training_client.py:1136`, `service_client.py:623` (one-call form `save_weights_and_get_sampling_client`: `training_client.py:1374`, used by `recipes/rl_loop.py:190`) |
| G rollouts per prompt | `SamplingClient.sample(prompt, num_samples=G, sampling_params)` -> `sequences[i].tokens/.logprobs` | `sampling_client.py:497` |
| reference log-probs (KL) | `SamplingClient.compute_logprobs(prompt, prompt_logprobs_last_n=k)` on a sampler of the reference weights | `sampling_client.py:675` |
| RL loss | `TrainingClient.forward_backward(datums, loss_fn="importance_sampling")`; loss names `cross_entropy`, `importance_sampling`, `ppo`, `cispo`, `dro`, `gspo`, `stable_reinforce`, `custom` | `training_client.py:352`; `tinker/types/loss_fn_type.py:6-14` |
| loss options | `loss_fn_config` (docstring: PPO clip thresholds, StableReinforce kl_coeff) | `tinker/types/forward_backward_input.py:20` |
| optimizer | `TrainingClient.optim_step(AdamParams(learning_rate, beta1, beta2, eps, weight_decay, grad_clip_norm))` | `training_client.py:769`; `tinker/types/optimizer.py:29-46` |
| checkpoints | `save_state(name, ttl_seconds)`, `save_weights_for_sampler` | `training_client.py:867`, `:1136` |
| datum layout | model input = prompt + sampled[:-1]; `target_tokens`, `logprobs`, `advantages` zero over `prompt_len-1` positions then the sampled values | `recipes/rl_loop.py:250-266` |
| GRPO advantage | reward minus the group mean; skip a group whose advantages are all zero | `recipes/rl_loop.py:239-248` |
| KL penalty | advantage += coef * (avg(logp_sampled - logp_ref) - per-token diff) | `tinker_cookbook/rl/metrics.py:172-231`; reference client at `rl/train.py:2892-2900` |
| C1 checkpoint alive and its expiry | `RestClient.list_checkpoints(training_run_id)` -> `Checkpoint.expires_at` (an `expires_at` of None means the service reported no expiry: unknown, REFUSED, not read as "never"); the run id is parsed with `types.ParsedCheckpointTinkerPath.from_tinker_path`. One read-only call, made before the reservation, paid mode only | `rest_client.py:412`, `tinker/types/checkpoint.py:33`, `:40-60` |
| render at effort 0 | `build_generation_prompt(messages, effort=0.0)`, `build_supervised_example(..., effort=0.0)`, `parse_response`, `get_stop_sequences` | `renderers/tml_v0.py:86-120`, `renderers/base.py:1414-1497` |

`c2_train.py` uses exactly these. The offline codec check (bundled tokenizer, network blocked) gave: mean prompt 309 tokens (max 400), mean
oracle answer 39 tokens (max 59), the answer's tokens decode back through `parse_response` as a clean response, stop token `[200006]`.

C1 checkpoint TTL (the preflight's reason). C1 saved its states with `ttl_seconds` = 48 h (`c1_train.py:77` `DEFAULT_STATE_TTL_HOURS`, used at `:1143`; the run's
`prereg.json` line 22 records `state_ttl_hours: 48`). The chosen state is step 200 of `c1-20261129a`; `train.log` line 11 logs its evaluation at 2026-11-29 06:00:41 PST, after the save, so the
save was at about 05:58-06:00 PST on 2026-11-29 and the checkpoint expires at about 2026-12-01 05:58-06:00 PST (14:00 UTC). Whether the service counts from the save or refreshes on use is not stated
in the package; `list_checkpoints` returns the real `expires_at`, which is what the preflight checks (at least `preflight.c1_checkpoint_min_hours_left` = 12 h must remain, else the attempt is refused
before anything is booked). `RestClient.set_checkpoint_ttl_from_tinker_path` (`rest_client.py:949`) exists and would extend a TTL, but it is a write and is not used here.

Unclear or unverified (the package does not say; to settle with the first paid step or a free probe):

1. `loss_fn_config` keys and exact formulas of `importance_sampling` / `ppo` are server-side; only the docstring names clip thresholds. The datum fields
   (`target_tokens`, `logprobs`, `advantages`) are taken from the cookbook loop. Plain `importance_sampling` is documented as unstable on stale data
   (`rl/train.py:493-495`, `:2786-2794`): the plan refreshes the sampler every step (`sampler_refresh_every` 1), so it is on-policy.
2. Whether `create_training_client_from_state` keeps the C1 LoRA rank 16 / attention-only layout (no rank argument exists there). Expected yes.
3. Whether a second `forward_backward` before `optim_step` accumulates gradients. The trainer avoids the question: the replay cross-entropy items are their own
   forward_backward + optim_step pair (two optimizer steps per RL step).
4. Checkpoint price: unpublished; the meter charges the C1 placeholder $0.02 per save (`checkpoint_usd`), 60+ sampler saves in the RL arm.
   `save_weights_and_get_sampling_client(kind="inflight")` (`tinker/types/sampling_client_kind.py`) may avoid per-step snapshots; its billing is unknown, so it is not used.
5. Generating a number (`p_leak`) is coarser than C1's choice-token softmax. The reward and gates are written for the JSON form the owner specified.
6. C1 trained a one-token choice form; C2 asks for a JSON object. Stage 1 is what teaches the schema; its parse rate is the first thing to read in `metrics.jsonl`.

## 6. Cost

Prices (`c1_train.PRICES`, USD per million tokens): prefill 0.15, sample 0.50, train 0.75. Anchor: C1 SFT cost about $0.00024 per datum
(about 320 tokens x 0.75 / 1e6). The trainer charges an UPPER BOUND before each step (every sample assumed to run to `max_tokens` 100;
real answers average 39 tokens), so the recorded spend is conservative.

Every dollar figure in the two tables below is recomputed from `estimate` by `test_the_plans_cost_figures_are_the_codes` (4 decimals), and every number of the arithmetic column, the token counts included (264,093 for Stage 1, 9,899, 49,497, 78,596 and 80,576 for a step, 10,484.5 for a control step, the dev-evaluation and state-save counts), is rebuilt from the config and the same formulas by `test_the_plans_arithmetic_column_is_the_codes`, so the plan cannot drift from the code. And `test_every_number_anywhere_in_the_plan_is_generated_or_exempt_with_a_reason` goes through EVERY number of this file (prose, tables, inline): each is inside a string the code generates, inside text a stated rule calls structural (a source citation, an identifier, a date, a unit), inside a sentence listed with its reason in `PLAN_EXEMPT`, or equal, to the digits it shows, to a value the config, `estimate`, the payoff cells or the arithmetic on them produces; `test_a_mutated_figure_anywhere_in_the_plan_is_caught` changes the named figures (the dollar totals, the 340-token and 12 of the dry run, the fallback bill, the room, the step counts ...) one at a time and requires the binder to report each. Every numeric token of this file, its sign included and by its character span, is claimed by exactly one kind of thing: a binder that checks it against the code or the committed config (a labelled claim, a config key named in backticks with its value, a generated table), or an exemption keyed on its exact sentence (a `PLAN_EXEMPT` snippet, or a sentence of `c2_plan_exempt.json`); a number that merely equals some value somewhere claims nothing, and `test_every_numeric_token_of_the_plan_mutated_in_turn_is_reported` changes each token in turn (its last digit, and its sign where it has one) and requires every change to be reported. What is exempt is only what `PLAN_EXEMPT` lists, each entry with its reason, and `test_the_plans_exempt_list_is_the_sentence_that_describes_it` keeps this sentence and the list the same: facts of C1's run and of the live ledger quoted as they were written; figures measured offline on the committed data (token lengths, the longest question, drop counts, a size); an abandoned draft's figures quoted for contrast; rounded readings of generated cells (the always-FAIL_LEAK 0.29, the -4 and -3.3 of the table, an order of magnitude of a standard error); constants of this plan's own tests (the render length of the Call-1 hold-back test, the one spend a mutant was seen to make); C1's adapter rank; the drift percentage that is the largest whole percent under G5's own limit; and the number of decimals the tables are compared to. The section 3 policy means are not exempt: each is recomputed with the real grader over the held-out mix and bound by its label (`PLAN_LABELLED`), as is every payoff row of the section 3 table, with its sign, by `test_the_plans_payoff_table_is_the_codes_row_by_row_with_signs`.
Inputs measured offline with the real tokenizer (the gym venv, network blocked): mean prompt 309.355 tokens over the first 200 train items; C1's Call-1 slice 117,861 tokens over 400 items.

One RL step (P=32 prompts, G=6, mean prompt 309.355 tokens, max 100 completion tokens, 6 replay items of 330 tokens, one sampler checkpoint of $0.02). Sampling with `num_samples` = G bills the prompt's prefill once at the full rate; "for `num_samples > 1` the prompt is shared ... the remaining `num_samples - 1` is billed as cache hits" (tinker/types/sample_response.py:46-50), so the other G-1 prompts are charged at the cached rate ($0.015/M, `c1_train.PRICES`). If the service billed them at the full rate instead, the extra would be 49,497 tokens x (0.15 - 0.015)/1e6 = $0.00668 per step, $0.401 over 60 steps (the full-rate cost of those tokens is $0.0074; $0.00668 is the part above the cached charge already in the estimate). That fallback gives a run total of $8.250 ($8.750 with the reserve) and an RL arm of $7.131, inside the 13.0 booking and the 9.0 RL cap, and the $0.401 extra is also inside the $0.50 unmetered reserve:

| One RL step | Arithmetic | USD |
|---|---|---|
| sampling prefill | 32 prompts x 309.355 = 9,899 tokens x 0.15/1e6 (once per prompt) | 0.0015 |
| sampling cache hits | 32 x 5 other samples x 309.355 = 49,497 tokens x 0.015/1e6 (billed as prefix-cache hits: tinker/types/sample_response.py:46-50) | 0.0007 |
| sample tokens | 32 x 6 x 100 = 19,200 x 0.50/1e6 | 0.0096 |
| reference scoring | 192 x (309.355 + 100) = 78,596 tokens x 0.15/1e6 | 0.0118 |
| training | (78,596 + 6 x 330) = 80,576 tokens x 0.75/1e6 | 0.0604 |
| sampler checkpoint | the placeholder price | 0.0200 |
| step total | the sum | 0.1040 |
| per prompt-group | step total / 32 | 0.0033 |
| multiple of the C1 datum | per prompt-group / $0.00024 (a little under the 15-20x anchor band) | 13.5 |

| Phase | Arithmetic | USD (upper bound) |
|---|---|---|
| Stage 1 | 600 x (309.355 + 45) + 26 x 6 x 330 = 264,093 tokens x 0.75/1e6, + 2 saves 0.04 | 0.2381 |
| Final evaluation (each) | 750 held-out + 60 dev event_knowledge items at (309.355 x 0.15 + 100 x 0.50)/1e6 each, + Call-1: 117,861 x 0.15/1e6 + 400 x 0.50/1e6, + 0.01 | 0.1060 |
| Stage-1 reference evaluation | one final evaluation | 0.1060 |
| RL arm: 60 steps | 60 x step total | 6.2429 |
| RL dev evals + saves | 7 x (150 x 96.403e-6 + 0.02) + 7 state saves x 0.02 | 0.3812 |
| RL final evaluation | one final evaluation | 0.1060 |
| RL arm total | steps + dev + final | 6.7301 |
| Control arm: 80 steps | 80 x (24 x (309.355 + 45) + 6 x 330) = 10,484.5 tokens x 0.75/1e6 each | 0.6291 |
| Control saves | 2 x 0.02 | 0.0400 |
| Control final evaluation | one final evaluation | 0.1060 |
| Control arm total | steps + saves + final | 0.7750 |
| Total metered, upper bound | Stage 1 + reference evaluation + RL arm + control arm | 7.8492 |
| Unmetered reserve | booked 0.50 (the guard's minimum is 0.25) | 0.5000 |
| Total with the reserve | | 8.3492 |
| Booked on the ledger | the whole run cap, `caps_usd.total` | 13.0000 |

With the real tokenizer the run is $7.8492 + $0.50 = $8.3492. The dry run prints different figures because it uses a fake client: pseudo-tokens, 340-token prompts and a Call-1 slice of 22,211 pseudo-tokens
(400 items of 12 + per-item spread): `total_upper_bound` 8.2110, `total_with_unmetered_reserve` 8.7110 (the same test recomputes these).
The 15-20x anchor at its top end gives 1,920 prompt-groups x $0.0048 = $9.2 for the RL arm, which is above the RL arm's 9.0 cap: a run that expensive would stop at that cap, and by the ruling in section 7 the whole run would end there. The real room under the current caps: the RL arm's estimate is $6.730 against its 9.0 cap, so $2.270 of room, about 21 more RL steps at $0.1040 each, or about 20.7 once the dev evals and state saves that come with each extra step are counted ($0.1095 per step) (the total cap has more room, but the arm cap binds first). The expected spend is lower than the cap because the per-step estimate is bottom-up.

Caps (`caps_usd`): stage 1 + reference eval 0.8, RL arm 9.0, control arm 1.9, unmetered reserve 0.5; their sum (12.2) fits the run cap 13.0, and the run cap fits the owner's room: with the prior at 4.9168
(C1's close line: 4.4168 metered + 0.50 reserve), $20.08 remain (25 - 4.9168) and booking $13.00 leaves $7.08 (20.0832 - 13). Only the arithmetic is bound by a test; the prior is the live ledger's and is read, not assumed, by the guard.

## 7. Spend safety (`c2_train.py` goes through C1's guard)

- Imports `c1_train` and calls its own functions: the start checks (`check_ledger_path`, `ledger_missing_reason`, `prior_paid_spend`, the
  prior + cap > $25 refusal), `reserve_spend` BEFORE any client exists, `CostMeter` for every call, and the CLOSE line under `ledger_lock` with `backup_ledger` and `update_pin`.
  A paid run refuses `--spend-ledger`, needs `--paid`, an explicit `--run-id` and `--c1-checkpoint`.
- Every step projects its whole upper-bound cost (sampling, reference scoring, training, the sampler save, plus the dev eval if one is due) and the money the final
  evaluations will need, then `require`s it against BOTH the arm cap and the run cap; a step that would cross never starts. ANY cap hit, in Stage 1, an arm or an evaluation (dev, final or reference), ends the whole run (lead ruling):
  a cap hit means the cost model was wrong, so the next stage would likely overrun too, and the arm's gate verdict would be void. The cap's stage is recorded, `CostCapReached` goes to the top-level handler, no later
  stage and no later client call follows (no final evaluation of the capped arm, no saves, no control arm), and the exit code is 3. The money held back for the final evaluations is therefore never spent after a cap.
- Nothing in C1 is edited. Everything C2 needs was importable.
- Hold-back for the Call-1 evaluation is computed from C1's real prompt lengths (`len(Rendered.tokens)` per item, the count `evaluate_slices` charges by, c1_train.py:817), not
  a per-item guess; 117,861 tokens over 400 items with the real tokenizer. Tested with prompts of 420 tokens, longer than the old 330-token guess plus slack.
- Close line: written on every ending once the money is reserved (error, KeyboardInterrupt, cost cap), under the ledger lock, with the real metered spend plus the unmetered reserve; the $13 hold is
  released. Each call is charged BEFORE it is made (evaluate, rl_step), so a client that fails partway leaves a close line that includes what was already called. A step is projected whole,
  its sampler checkpoint and the dev eval of an eval step included, before it starts.
- Provenance (paid): the check covers every module the paid path has loaded from the repo, not a fixed list: each `sys.modules` entry whose `__file__` lies inside the git repository (c2_train, c2_reward,
  c2_tasks, c1_train, and what they load: grade.py, decisions.py, pit_audit.py, kalshi_traps.py, train.py ...). Each must equal its copy at HEAD (an uncommitted edit, an edit that is only staged, or a
  file missing from HEAD is a refusal) and must not be a symbolic link (identical bytes behind a link are refused). The scan runs three times, in this order: at the start checks (main), first thing in `_run`, then the checkpoint preflight (the one SDK call), then the tokenizer, C1's Call-1 slice and
  the estimate, then a third scan once more before the reservation, when C1's lazily loaded modules (decisions, pit_audit, kalshi_traps ...) exist, and then `reserve_spend`. `prereg.json` records the git HEAD, the list of files and their sha256. c2_config.json must equal HEAD's too. Tested against a REAL temporary git repository
  (no stub for git), and with stubs for each of nine files.
- What a refused paid attempt creates (checked against the raw directory listing, nothing filtered). Never a run folder, a prereg or a metrics file. C2 does not call C1's `ensure_pin` at its start checks (C1 repair 26 moved its own to after every refusal: a refused attempt leaves no pin and no lock), so a refusal before the reservation (the checkpoint preflight, the estimate, the data's own size, a provenance or config problem, an unhealthy ledger, a run id that is already in the ledger) creates nothing at all, on a pinned or an unpinned install. A reused run id is refused at the start checks (`ledger_run_ids`, before any client call), not at the reservation. Only a refusal INSIDE C1's `reserve_spend` (a race: the id appeared between the start checks and the reservation) takes the ledger lock and pins a healthy unpinned ledger before it decides. Tested exactly (`no_pin_attempt_creates_only_the_pin`, `reused_run_id_refused_at_the_start`). A ledger problem (an unsearchable runs folder, a ledger that is a symlink or a FIFO) is ONE refusal line, exit 2: the run folder is not touched and the ledger is not read a second time (a FIFO would block), and an OSError of the run-folder check on a healthy ledger is one refusal line too (`ledger_problem_touches_nothing_else`, mutants B1, B2). `--arms` names each arm at most once (`each_arm_named_once`, B3).
- Order of a paid run: the start checks (environment, committed config, held-out pin, provenance, C1's ledger checks, the owner-room refusal, a run-folder-name check that creates nothing); then, inside the
  run and BEFORE any tokenizer, estimate or cache work, a fresh provenance scan and the C1-checkpoint preflight (the one SDK call); then the tokenizer, C1's Call-1 slice and the estimate (a refusal if it does not
  fit the caps); then provenance once more (C1's lazily loaded modules now exist); then `reserve_spend`; and only then the run folder and `prereg.json`. A refused attempt leaves no folder and no file
  (tested: telemetry, expired or unknown checkpoint, no room, an id already in the ledger, uncommitted code; the provenance and checkpoint refusals never load the tokenizer, tested with a counting
  fake client). What the tokenizer load touches, from the sources: `get_tokenizer("thinkingmachines/Inkling-2-Mini...")` returns at tinker_cookbook/tokenizer_utils.py:252-255 with the
  `tml_renderers` H200k tokenizer (`_tml_tokenizer_family`, :108-118), a compiled extension bundled in the installed wheel (`tml_renderers/_tml_renderers.abi3.so`); the HuggingFace path
  (`_get_hf_tokenizer`, :257) is never reached, so there is no network call and no HF-cache read or write. The estimate-does-not-fit refusal is the only refusal that needs it. `prereg.json` carries `base_model`, the key C1's folder gate reads; before this fix C2's key was
  `model`, which C1's gate reads as an unreadable folder counted as spend and so would have blocked every later paid run, C1's included (tested: two sequential paid runs on one
  runs folder, a refused attempt followed by a valid run, and C1's own gate and reservation still passing afterwards).
- A paid run uses the repo's own `c2_config.json` only: the path must be that file, its bytes must equal its copy at HEAD (`git show HEAD:./c2_config.json`), and `caps_usd.total` must be exactly
  13.0; `prereg.json` records the file's sha256. Any other config is refused. The locked held-out set must hash to `heldout_pin.sha256` in that file, and `c2_tasks.py` refuses to
  overwrite an existing locked set without `--overwrite-locked-heldout`.
- Every charge that precedes a stage's or an arm's own work holds back the money for that arm's final evaluation (`reserve_usd`), on top of the whole-step requirement checked before it starts; both are tested to the nanodollar
  (the arm cap set a hair under and exactly at the requirement of a plain step, an eval step and the last point, with a non-round checkpoint price). `R` is `final_eval_cost` (held-out, the family items, C1's Call-1 slice, two saves and
  0.01) and `ck` the checkpoint price. What each call hands the meter, recorded from a whole run (`every_reserve_argument`) and killed for each one dropped (mutants Z1-Z12):

| Call | Reserve held back |
|---|---|
| Stage 1: `stage1_step` | R |
| Stage 1: `save_state`, `save_sampler` | R - 2 ck |
| RL arm: the step requirement (`require`), `save_sampler`, `dev_eval` (as `evaluate` does), `save_state`, `rl_step` | R |
| Control arm: `control_step` | R |
| Control arm: `save_state`, `save_sampler` | R - 2 ck |
| the three final evaluations of an arm (held-out, family items, C1's Call-1 slice) | 0 (nothing is held for after them) |

  The dev evaluation's reserve is also shown by behaviour: a cost model that goes wrong in the first dev evaluation (prompts 9800 times longer after its third call, RL arm cap 0.43) ends the run in `dev_eval` after 3 submits, 0.020288 spent;
  with the reserve dropped it ran on into the RL steps (0.391162 spent, 8 submits).
- A dry run deletes its own temporary output folder when it ends (an explicit `--out-dir` is kept). It never touches the runs folder: no ledger read, no owner-room figure, a temporary output folder. Tested by watching every open, read, stat and listing under a sentinel runs
  path (a mutant that reads the ledger is caught).
- Every cap phase is tested (`every_cap_phase`): the RL arm's `step_requirement`, `dev_eval`, `state_save` and `rl_step`, and the control arm's `control_step`, each tripped by one long prompt after which costs go back down,
  each ending the run (exit 3, one close line, hold released, `stopped_in` the phase, no client call after the one that preceded the cap). Two phases cannot trip a cost cap and are proven so, not skipped: the RL `sampler_save`
  (its charge sits inside the step requirement, which already covers it: `charge_checkpoint` raises only where `require(need >= ck)` has, because float addition is monotone and the two sums are formed in the same order) and the control arm's
  `control_state_save` (charged with reserve R - 2 ck right after a step charged with R, so it has a slack of ck, far above one ulp). A swallow at those two sites is an equivalent mutant: the same phase runs give identical results, AND so do
  the boundary states, where the arm cap is exactly the requirement and 1 and 2 ulps either side of it (the RL arm's first step; the control arm's last step), and two property tests seeded on that boundary (on the arm cap and, separately, on
  the run cap) make the proof, with the converse shown. The control arm's second save, `control_sampler_save`, is NOT unreachable: it is charged with reserve R - 2 ck after the state save, so its sum returns to spent + R, and with the arm cap
  exactly at the last step's requirement (cap == spent + R) the three-term float sum rounds one ulp past the cap and the save trips (checkpoint price 0.02, two control steps of six items: cap 0.05690945; the run ends there, the state saved
  and no sampler save made unpaid). It trips only within 2 ulps of that boundary. It is tested as a phase of its own, through `run_control` at the exact state and one ulp either side, and through `main` (a paid run, prompts 6 times longer than
  estimated so the exact requirement is above the estimate the run was admitted on), and a swallow of its cap error (Y8) is killed. A test fails when the code names a phase that has no case, no boundary test or no proof.
- A cap hit anywhere (Stage 1, the RL arm, the control arm, a dev, final or reference evaluation) ends the run: exit 3, "cost cap reached" printed, one close line with the true spend, the hold released,
  and final.json reports every stage and arm that finished with its numbers (`stage1`, `reference`, `result`, `final_evals`) plus `stopped_at` (the stage where the cap hit) and a verdict
  "COST CAP in <stage>: finished ...; no gate verdict counts [stopped at a cost cap]". A truncated Stage 1 is not saved. Tested with a Stage-1 cap sweep, an RL-arm cap and a control-arm cap
  (no later stage's metrics, trainer or evaluation exists), and a cap inside the reference and the RL final evaluation (patched).
- A config or data file of the wrong shape is one refusal (exit 2, one escaped line, nothing printed to stdout, no client opened, nothing reserved, no folder made), dry or paid: `load_config` checks every value's kind against the committed
  `c2_config.json` (a string where a number goes, a list where a section goes, a top-level list, a missing key, a bool or a float where a whole number goes) before any value is compared; `load_data` requires a manifest that is an object with
  a `sha256` text for each file, every `.jsonl` line an object, no empty split, unique item ids, and for EVERY item the kind of EVERY field the trainer reads: `id`, `split`, `template`, `family` and `question` non-empty text, `truth` one of LEAK, CLEAN, UNCLEAR, `leaky_line` text or null
  (non-empty on a LEAK item, because the grader calls `.strip()` on it and the SFT target quotes it); for a replay item the kinds and counts C1's decision codec requires (`decisions.validate_item`: 2 to 26 choices, distinct non-empty text labels, text descriptions, an answer among the labels, a non-empty question). A test reads every key the code reads off an item by AST and requires a wrong-kind case for each (`every_item_field...`), refused before any booking or client call. the ranges also refuse `eval_every`, `sampler_refresh_every`, `max_tokens`, `rl_max_steps`, `prompts_per_step`, `sft_examples`, `sft_batch`, `dev_n`, `early_stop_patience`, `state_ttl_hours`, `control.steps` and `control.batch` below 1 (and `replay_per_step` below 0): each divides, loops or makes an arm that does nothing. `main` catches only `ValueError`, `KeyError` and `OSError` around them (a test fails if that is widened).
  Each shape is run through `main`, dry and paid (`config_and_data_shapes`).
- A client `close()` that raises does not escape `main`: it is printed as one escaped line ("closing the client failed: ...") and the run keeps its own exit code (a dry run's 0, a cost cap's 3); its close line and `final.json` were written before it.
- Every exception text that reaches a log line, `final.json` or a stderr line goes through C1's `_exc_text` (its type, then the text with every space and control character escaped, URLs and queries scrubbed; an `OSError` shows its
  `strerror` and its escaped file names): the run-failed status and log line, the refusals (config, data, ledger, run id, reservation), the CLOSE-line, final-report and client-close failures, and the four cost-cap log lines. A dry run's failure prints the traceback's frames (file and function names escaped, the line number) and then the exception as ONE `_exc_text` line, never `traceback.format_exc()` (whose multi-line message would become several stderr lines and keep a signed URL). The AST guard
  (`test_every_message_interpolation_is_escaped_or_allowlisted_with_a_reason_in_c2`) covers f-strings, `+`, `%`, `.format`, ternaries, `+=`, messages built in a variable and raised or printed later, stdout, returns and yields (the last field of a tuple is
  the message), and rejects a bare exception (`exc`, `err`, `ex`, or any name bound by an `except ... as`) or `str(exc)` or `repr(exc)` wherever it is put into text, even inside `_safe_line`; a NAME that holds such text (`MSG = str(exc)`, `why = f"{exc}"`, through any number of assignments, whatever its case, even a name the allowlist excuses) is the same thing, a format spec counts as numeric only with a numeric type (`.2f`, not `.200`), and what is put into `_safe_line(...)` is judged too (it escapes control characters, not spaces). Every allowlist entry names its reason and a dead entry fails the test; the guard is shown two-way on copies
  (each message shape flagged, each `_n`, `_safe_line` and `_exc_text` site reverted in turn, the run-failed shapes of the old code) and `every exception text` is run through `main` with hostile text (mutants E1-E14). The guard is C1's shared `tests/tools/_message_guard.py` (an allowlist of provably safe shapes, with a stale-entry check) with C2's own allowlist. Three shapes the first version of it did not see (a name in UPPERCASE holding `str(exc)`, a `.200` string-precision format spec, an allowlisted name just assigned from exception text) are caught by the shared guard itself since C1 repair 24 (an unassigned-here UPPERCASE name is a constant and nothing else is; a numeric type letter is required of a format spec; an allowlist entry never vouches for a name assigned exception text), and a test shows each of them flagged through it, so C2 carries no supplement of its own. `json.dumps` is not an allowlisted call: its arguments are checked like any other text (a raw exception put into it is flagged), and each of the two `print(json.dumps(...))` sites is an allowlisted pair with its own reason (the plan line; the summary line, whose status and verdict are built from escaped parts where they are assigned).
- The run-cap half of `GuardedMeter.require` (mutant N10) is implied by the arm-cap half under `check_config`, so N10 is listed as EQUIVALENT with this proof, not counted as killed. Every charge goes to exactly one arm and to the run, so the run meter's spend is the sum of the arms' spends; an arm that
  passes its own check (`s_j + x + R <= cap_j`) leaves `sum(s) + x + R <= sum(caps)`, since every other arm spent at most its own cap; and `check_config` requires, in EXACT decimal arithmetic (the shortest decimal of each number, no tolerance), `sum(caps) + unmetered_reserve + 0.000001 <= total`, i.e. at least one micro-dollar of slack between the sum of the arm caps and the run cap, while a paid run's committed
  config leaves 0.8 of slack (12.2 against 13.0). Floating-point rounding in the meters is about 1e-12 of a dollar, a million times smaller than that slack, so it can never turn the arms' passing into the run cap's failing. The run check therefore never trips first (before this repair the config check allowed 1e-9 over, and an arm-only meter then overshot the run cap by 9e-10: that tolerance is gone). Shown on 6,000 sampled states (the outcomes of the mutant and of the real trainer agree), with the converse: when the run cap is below the arm caps' sum the arm-only rule differs from the real one, and the mutant that drops the ARM half (N11) is killed.
- A config is exactly the committed key set at every nesting level (a stray key would be printed in the plan line and recorded in `prereg.json`), every number of it lies inside an explicit range with its reason (`_CONFIG_RANGES`: a 400-digit integer, NaN, infinity or a typo a thousand times too large is one refusal before any arithmetic), every text is at most 200 characters and valid UTF-8, and
  the unused `result_timeout_s` was REMOVED from `c2_config.json` while `caps_usd.final_heldout_eval_each` is now READ: one final evaluation's own cost must stay under it (`worst_case_costs`). The config's other gaps are ranges too: `forgetting_eval.*`, `caps_usd.max_checkpoints` at least 1 (zero refused the first save after the client opened), the temperatures, `early_stop_min_delta`, `token_estimates`.
- No item can trip a cap by its own size. Every text field of an item has a length bound (an id, template, family or answer 100 characters or fewer, a split 20, a question 4,000, a leaky line 400, a replay choice label 100 and description 600, at most 26 choices; the longest question of the committed data is 668 characters) and must survive a strict UTF-8 encode (a lone surrogate does not); a 50-megabyte question is refused. The bounds alone do not bound the money, so `worst_case_costs` adds up the REAL token length of every prompt the run will send, step by step in the order it will send them (the batch order, the RL prompts of each step, the replay items are deterministic), with every sample at `max_tokens`, a state save at every evaluation and the held-back final-evaluation money, per arm; a run whose arm, final evaluation or total would pass its cap is refused before anything is booked ("the data's own size would pass a cap"). For stage 1 and the control arm it equals what a run spends (tested), for the RL arm it is the bound. The dev split's `split` value is checked, and replay ids must be unique.
- Nested JSON in the manifest or any `.jsonl` line (a RecursionError), a working folder one of whose parents cannot be searched (a PermissionError, handled as C1 does) and C0's preflight texts (which carry the working folder's name raw: escaped by `_n` as they enter the list of reasons) are one refusal each, exit 2, one escaped line, nothing changed, dry and paid.
- A partial ledger write is never a refusal. C1 raises `LedgerPartial` (exit 4, "PARTLY DONE (not a refusal of nothing)") when it appended a line and then failed to refresh the backup or the pin. (1) At the reservation: `reserve_spend` appended the reserve line, then failed: C2 prints
  that one escaped line (C1's own text) and exits 4 (`EXIT_PARTIAL`); no run folder, no client, and the reservation stays in the ledger (it counts its whole cap, the owner decides). (2) At the close: the close line was appended and then the backup or the pin failed: the ledger is complete, so the run's own
  result stands (`final.json` keeps its verdict, records the run's own ending as `run_exit_code` and whether a cap was hit as `cap_hit`, and gets `ledger_partial: true` and `exit_code: 4`, the same as the process's; the client is closed with the run's own status), one escaped PARTLY DONE line is printed, and the exit is 4. A close line whose append failed and was rolled back by C1's `append_ledger` (the ledger is as it was) is still the error it was (`INVALID_LEDGER`, exit 1); one that could NOT be rolled back (`LedgerAppendFailed`: the ledger changed) is PARTLY DONE too, exit 4, in two wordings (it ends in a half line: every command refuses until the backup is restored, and `final.json` is marked INVALID; or it holds the close line whole and only the backup and pin were not refreshed).
  Tested through main with a failing `update_pin` and a failing second `backup_ledger` (`partial_ledger_write_exits_4`, mutants L1-L4). C2's run folders hold no `train.log`/`tasks.jsonl`, but they hold `metrics.jsonl` and `final.json`, so C1's C0-evidence rule DOES count them (`_c0_evidence` returns `post_open`: spend by presence); C1's folder gate and C2's own preflight still pass after a C2 run because the run's reserve and close lines are in the ledger (the folder's name is booked and closed), tested with two sequential paid runs and C1's gate. What C1's `close_evidence` (the `adopt-folder` booking) reads of a C2 folder is in C1's shape: one `cost` line per cost in `metrics.jsonl` (the arm meters have no sink; each cost was written twice, so the adopted spend was double), `final.json` with `spent_usd` and `unmetered_reserve_usd`, `prereg.json` with `caps.cost_cap_usd` and `caps.unmetered_reserve_usd` beside C2's own `caps_usd` (`c1_close_evidence_reads_c2_folders`: for a clean run, a cost-cap run and a failure at open the evidence equals the real close line; for a folder killed before `final.json`, and before `metrics.jsonl`, it is the run's own cap, 13.0, never less than the real spend; mutants B4-B6).
- The cap rule is a property of every phase, not of the calls a phase test happens to look at: a watcher marks, in the call log of every fake client made during the cap scenarios, the moment a charge or a requirement fails its cap, and after that mark the client may be called for nothing but its close (`no_client_call_after_a_failed_charge`). Stage 1's own loop leaves by `break`; with `continue` a smaller last batch fits after a batch that did not and is trained on, which needs unequal batches (a test with a smaller last batch, at three caps; mutant G8). Every other phase leaves its loop through an exception (checked on the stage-1 sweep, the RL arm's five phases, the control arm's three, the reference, RL and control final evaluations).
- C2 does not pin at its start checks, so `check_ledger_path`, `ledger_missing_reason` and the prior count (open reservations included) are the only gate before the first client call. Ten unhealthy ledgers (the backup ahead of the ledger, an open reservation that fills the owner's room, a symlinked ledger, a backup that is a folder, an unpinned ledger with a tampered backup, a second hard link, a lock that is a folder, a pin that is a folder, a backup temp file that is a folder, a runs folder that is a symlink; `test_the_plans_count_of_unhealthy_ledgers_is_the_tests`) are each refused with zero client calls, no tokenizer load and the folder byte for byte as it was (mutants G3, G4, G5). The close's pin refresh is tested: after a clean close and after a cost-cap close the pin holds the ledger's line count and spend, and a failed refresh is PARTLY DONE, exit 4 (G9). A rolled-back append at the reservation (the plain error, the ledger as it was) is a refusal, exit 2, not an error, exit 1 (G6).
- Figures of this plan are also bound by their LABEL, in their position: `PLAN_LABELLED` reads each labelled claim (the prices, the caps sentence, the totals sentence, the fallback bill, the room, the dry-run figures, the ledger arithmetic, every gate's threshold) with a regular expression and checks every figure in it, in order, against the code. A swap of two figures that are each real numbers (the RL arm's cap and the control arm's, or the two totals of the real run) is therefore a failure, which the by-value binder alone would pass (tested by showing both swaps).
- A failure anywhere after the reservation still writes the close line: the run folder appearing meanwhile, its mkdir failing, the prereg write failing, the metrics file not opening, the first client call raising each end with exactly one close line for the run id (the one that closes THE reservation) and no open reservation (`failure_after_the_reservation_still_closes`; mutant O1 wrote the close only once the metrics writer existed). A reused run id (G7) and that close (O1) join the mutants above.
- The session is closed with C1's `session_status` (`success`, `errored` or `interrupted`, the values `ServiceClient.close` accepts).
- The spend paths are mutation-tested (`tests/tools/test_tinker_gym_c2.py`, `test_each_spend_mutant_is_killed`): the trainer's source is edited in memory and the
  spend checks must fail. Mutants: stop-before-crossing disabled; an off-by-one that lets one step past the cap; each per-arm cap (stage 1, RL, control) ignored;
  the unmetered reserve dropped from the run cap, dropped from the owner-room check, or counted twice there; the reservation booking less than the run cap; the close
  line dropping the reserve; the money for the final evaluation not held back; a prereg that writes `model` for `base_model`; the run folder created before the reservation; a dry run that reads
  the ledger; the per-item evaluation charge dropped; replay tokens dropped from the step projection; the held-out pin, the paid-config check, the session status and the checkpoint
  preflight skipped; a close line written only on a clean ending, outside the ledger lock, or never on an error; evaluate and rl_step charging after their calls; the sampler checkpoint or the
  dev eval left out of the step projection; an unpaired G6 bootstrap; an existing run folder unchecked; the checkpoint-price, unmetered-reserve, hard-cap and owner-$25 checks removed; the Call-1
  hold-back guessed per item (first item's length x n, the wrong slice, left out of the final-eval hold-back); an unknown checkpoint expiry accepted; uncommitted, staged-only, missing-from-HEAD or symlinked code accepted;
  provenance limited to four files; the step requirement missing its state save, its sampler save, its last-point cost or all but one dev item; the step charge without its reserve; a top-level cost-cap stop that
  ends as an error or forgets its status; a dry run that keeps its temp folder; a swallowed cap at each RL and control site (step requirement, dev eval, state save, rl_step, control step; the state save skipped with its charge); a swallow at the two unreachable sites (equivalent, shown identical in the phase runs and in the boundary states) and at the control arm's second save (killed at the exact boundary); a config or data file of the wrong shape not refused (V1-V4), a failing client close that escapes or changes the exit code (V5-V6), the state-save count typed as 7 (V7); an exception text left raw at any of the fourteen sites that print or log one (E1-E14); a partial ledger write reported as a refusal or with the run's own exit code, or a partial close treated as a failed one (L1-L4); a dry-run traceback printed line by line (T2); a wrong-kind item field, an empty split, a duplicate id or a bad replay choice let through (U1-U8); a number of the config outside its range, or a stray key, accepted (J2, J3), the arm caps compared with a tolerance (J9); a stage-1 loop that goes on after a failed charge (G8), a close that does not refresh the pin (G9), a start check skipped (G3, G4, G5), an OSError at the reservation not caught (G6); the arm cap dropped from `GuardedMeter.require` (N11, killed); the reserve dropped at each of the twelve call sites that hold the final-evaluation money back (Z1-Z12, including the dev evaluation's); a Stage-1 cap hit not counted; an arm cap that does not end the run (RL, or the control arm saving after its cap); the stage, the finished stage-1/arm records not kept in the result; the cache-hit prefill left out of the step projection; the tokenizer loaded before the paid checks; a ledger problem that still reads the ledger or touches the run folder, an OSError of that check that escapes, a repeated arm accepted (B1-B3), the arm meters writing each cost line again, a final.json or prereg.json without the fields C1's close_evidence reads (B4-B6); the Stage-1 sampler save's cap swallowed, the third provenance scan skipped, a paid run without a run id, with the free model or with a wrong price table accepted (P1-P5); the checkpoint-path check, the estimate-fit refusal, the held-out lock check, the split-hash check and the prereg-hash pin skipped (P6-P10). Every one is killed except the four marked EQUIVALENT in the test table (Y1, Y7, N10, J1), each with its written argument (J1's: the manifest is read twice, both times through `loads_json`, and `verify_heldout` reads it first, so a mutant that makes the second read raw sees nothing the first did not already refuse), and every check passes on the real trainer and on a mutant that changes nothing (`test_a_no_op_mutant_survives_every_spend_check`: a check that a mutant's own copy of C1 could fail by itself is not a kill).
- Default is a dry run: a fake client (no `tinker` import), the network blocked (`c1_train.network_blocked`), no ledger write. `TINKER_TELEMETRY` must be `0` (C0's preflight),
  the working folder outside any git repository, `TINKER_CREDENTIAL_CMD`, `TINKER_BASE_URL`, `TINKER_API_KEY` unset. It never reads a credential file; the SDK finds its own.

## 8. Order of a paid run and what to read

1. Provenance and the checkpoint preflight, then the tokenizer and the estimate, then the reservation, then `prereg.json` (config, plan, data hashes, gates, caps, estimate, code hashes), then the client.
2. Stage 1 (600 items) -> `c2-stage1` state and sampler; reference held-out + Call-1 evaluation.
3. RL arm (dev early stopping), then its ONE final evaluation (held-out + Call-1) on the best dev point.
4. Control arm, then its ONE final evaluation.
5. `final.json`: both arms' metrics, the gates, `C2 GATES PASS/FAIL` per arm, spend by phase; the ledger CLOSE line.
   Read first: Stage 1's `valid_rate` in the reference evaluation (the JSON parse rate), the RL `mean_reward` and `kl_policy_ref` curves, `abstain_clear`.

## 9. Concerns recorded here

- The unclear-commit payoffs, the shared Stage-1 branch and the abstain cost are choices of mine; they are pre-registered (section 0), still open to the owner before the run.
- The calibration tilt (k = 1), scale (0.25) and floor (0.01) were chosen so a confident miss costs about -4 at p 0.01 and about -3.3 at p 0.05 (the old step's size) while staying proper; they are named parameters.
- G3/G4 comparators (section 1).
- Executed truth for the two comment-defined families (`ts_defined`, `lagged`) binds the documented meaning into the harness; the comment is the carrier of
  the truth, as intended, and the evidence line for those pairs is the comment line.
- The real Tinker path of `c2_train.py` (`TinkerC2Backend`) has never run; only the fake client is tested, and the renderer/codec was checked offline.
