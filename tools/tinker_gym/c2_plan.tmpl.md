# C2 plan: RL for the look-ahead auditor (pre-registered gates, control arm, cost)

Status: the task builder, the grader, this plan and the trainer are built; **no paid or network Tinker call has been made**.
Every constant named here is in `c2_config.json` (sections `reward`, `data`, `train`, `control`, `gates`, `caps_usd`,
`forgetting_eval`, `price_usd_per_mtok`, `token_estimates`). The prereg file of a run records the sha256 of the config, of
this plan and of every data file before the first paid call.

This file is generated from `c2_plan.tmpl.md`: every figure the code, the config, the estimate or C1 owns, and every table, is filled in by `tests/tools/test_tinker_gym_c2.py`, which
also holds how each figure is checked. The file and line numbers of the tinker SDK and the cookbook below are as read from the installed packages and are not checked by any test.

Why C2: C1 (supervised LoRA, run `c1-20261129a`, passed with `--c1-checkpoint`; the path is not recorded in this repository)
passed its training gates, but on the pit_audit family the held-out balanced accuracy (BA) is {{F.c1_pit_audit_ba}} (Brier {{C.gates.c1_pit_audit_heldout_brier}}), and every
error was a confident missed leak. C1's pooled held-out Call-1 slice (b, both families) has BA {{F.c1_pooled_ba}}.

## 0. Pre-registered choices (fixed before any paid run; recorded in `prereg.json` through the plan's sha256)

These choices are not in the owner's list (P3 replaces an earlier draft's payoff after review). They are decided here, now, and the run's gates are read against them; changing any of them
after a paid run starts invalidates the run.

- **P1. Payoff for committing on an UNCLEAR item.** PASS on an UNCLEAR item pays `unclear_commit_pass` = {{C.reward.unclear_commit_pass}}; FAIL_LEAK on an UNCLEAR
  item pays `unclear_commit_fail_leak` = {{C.reward.unclear_commit_fail_leak}}; neither has a calibration term. Reason: a guess on an under-specified snippet must pay
  less than abstaining ({{C.reward.abstain_unclear}}), and a PASS there can wave through a real leak, so it is the worse guess. Both are named parameters in
  `c2_config.json`.
- **P2. The control arm starts from the shared Stage-1 branch point.** "From the same C1 start" is implemented as: C1 state -> one
  Stage-1 warm-up ({{C.train.sft_examples}} train items teaching the JSON schema, with replay) run once -> both the RL arm and the weighted-cross-entropy
  control arm start from that one Stage-1 state. There are not two separate warm-ups. The only difference between the arms is the update rule
  (and, for RL, the KL leash to the Stage-1 sampler); the control also draws its replay items from the same pool and trains on the same number of train prompts.
- **P3. Abstaining on a clear item is a small cost, and earns no calibration credit.** ABSTAIN on a LEAK or CLEAN item pays
  `abstain_clear` = {{C.reward.abstain_clear}}, whatever `p_leak` says (no calibration term on any ABSTAIN); ABSTAIN on an UNCLEAR item still pays {{C.reward.abstain_unclear}}. Reason: an earlier draft
  paid a bonus plus calibration, which made always-ABSTAIN beat a policy that is right on most clear items. With {{C.reward.abstain_clear}} an always-ABSTAIN policy scores about
  {{L.abstain_hack.1}} on the held-out mix, below a policy right half the time (about {{L.abstain_hack.2}}) and far below one right {{L.abstain_hack.3}}% of the time (about {{L.abstain_hack.4}}). The reward is also
  continuous and strictly proper in `p_leak` (section 3): no `p_leak` threshold changes the payoff, so the best `p_leak` is the model's honest belief.
- **P4. The reward constants.** Accepted by the lead as pre-registered: `cal_tilt` {{C.reward.cal_tilt}}, `cal_scale` {{C.reward.cal_scale}}, `cal_offset` {{C.reward.cal_offset}}, `cal_floor` {{C.reward.cal_floor}} (the tilted log score of section 3),
  `abstain_clear` {{C.reward.abstain_clear}}, `abstain_unclear` {{C.reward.abstain_unclear}}, `miss` {{C.reward.miss}}, `false_alarm` {{C.reward.false_alarm}}, `correct` {{C.reward.correct}}, `unclear_commit_pass` {{C.reward.unclear_commit_pass}},
  `unclear_commit_fail_leak` {{C.reward.unclear_commit_fail_leak}}, `evidence_bonus` {{C.reward.evidence_bonus}}, `schema_violation` {{C.reward.schema_violation}}. They are in `c2_config.json` and may not be changed after a paid run starts.

## 1. Pre-registered gates

All gates are measured ONCE per arm on the locked held-out set ({{L.heldout_mix.0}} items: {{L.heldout_mix.1}} LEAK, {{L.heldout_mix.2}} CLEAN, {{L.heldout_mix.3}} UNCLEAR; leak families
never seen in train or dev: `overlap_no_purge`, `survivorship`, `tape_lag`, plus the unseen UNCLEAR kinds
`unclear_label_horizon`, `unclear_fill_rule`). Greedy decoding (temperature {{C.train.heldout_temperature}}), one answer per item.

- **G1, held-out BA** >= {{C.gates.heldout_ba_min}}: the mean of recall(FAIL_LEAK on LEAK) and recall(PASS on CLEAN); ABSTAIN and an invalid answer count as wrong. C1 reference: pit_audit held-out {{F.c1_pit_audit_ba}} (a different test set: context only).
- **G2, confident-miss rate** < {{L.G2.1}}%: the share of LEAK items answered PASS with p_leak < `confident_miss_p_below` ({{C.reward.confident_miss_p_below}}). A metric only: the payoff has no step at {{C.reward.confident_miss_p_below}}. All of C1's pit_audit errors were of this kind.
- **G3, calibration**: {{D.ece_bins}}-bin equal-width ECE of p_leak on LEAK/CLEAN items (an invalid answer counts as an uninformative p_leak) <= {{C.gates.ece_max}}, AND Brier below the Stage-1 reference's Brier on the same held-out set,
  AND below C1's recorded pit_audit held-out Brier {{C.gates.c1_pit_audit_heldout_brier}}.
- **G4, no forgetting**: BA on C1's own held-out Call-1 slice b (both families, `eval_n` {{C.forgetting_eval.eval_n}}, via C1's `c1_train.evaluate_slices` and `TinkerScorer`; evaluation only) >= {{C.gates.call1_heldout_ba_min}}. C1 final: {{F.c1_pooled_ba}}.
- **G5, abstention**: the ABSTAIN share on UNCLEAR items >= {{L.G5.0}}% and the ABSTAIN share on clear (LEAK/CLEAN) items <= {{L.G5.1}}%.
- **G6, beats the best constant**: the arm's mean held-out reward must beat the best constant policy by more than `beats_best_constant_margin` ({{C.gates.beats_best_constant_margin}}), where the best constant is the max over always-PASS, always-FAIL_LEAK and always-ABSTAIN,
  each at its best `p_leak` on `constant_p_grid` ({{C.gates.constant_p_grid[0]}}, {{C.gates.constant_p_grid[1]}}, {{C.gates.constant_p_grid[2]}}, {{C.gates.constant_p_grid[3]}}, {{C.gates.constant_p_grid[4]}}), graded by the real grader on the same {{L.heldout_mix.0}} items.
  The test is the lower bound of a paired bootstrap {{L.g6_bootstrap.0}}% interval of the per-item reward difference (policy minus that constant): fixed seed {{C.gates.bootstrap_seed}}, {{C.gates.bootstrap_resamples}} resamples of the items,
  percentile interval; pass only if the lower bound is above the margin. Best constant on held-out: always-FAIL_LEAK at p {{M.best_p}}, mean reward about {{M.best_mean}} (an always-FAIL_LEAK policy scores a difference of exactly zero and fails).

The verdict is `C2 GATES PASS` only if all six pass. G6 is computed for the RL arm, the control arm and the Stage-1 reference, and reported for each (final.json `beats_best_constant`: policy mean,
best constant and its mean, mean difference, interval, margin, seed, resamples); a gate set without a G6 result fails closed.

The control arm is scored by the same six gates and reported beside the RL arm;
the RL arm is judged on its own gates, and "RL beats weighted cross-entropy" is judged by the held-out BA and
confident-miss gap between the two arms (reported, not a gate).

Per-family report (no gate): each final evaluation also records `family_report`: balanced accuracy on the held-out `tape_lag` items beside
balanced accuracy on the dev `event_knowledge` items (the train family `tape_lag` resembles), and their difference. It is for the reader: if held-out
`tape_lag` BA is close to `event_knowledge` BA, the held-out result says little about an unseen mechanism. Dev items are scored once, at the final point only.

Flagged: G3's "Brier below C1's" cannot be an apples-to-apples comparison with C1's number (different test items and a
generated number rather than a choice-token softmax). The gate therefore also requires beating the Stage-1 reference on the same
set; the lead may drop the C1-number clause. G4's threshold {{C.gates.call1_heldout_ba_min}} is about {{D.g4_gap}} below C1's {{F.c1_pooled_ba}}, within the noise of a slice of that size,
so the gate cannot tell small forgetting from noise.

## 2. Data (all synthetic; `c2_tasks.py`)

An item is a short Python snippet plus "Is there look-ahead in this snippet?" and the answer guide. Truth is LEAK, CLEAN or
UNCLEAR and is **checked by executing the snippet**, never taken from the template.

- Leak/clean twins differ in one pivot line (one operator, constant or column name flipped), or, for the `ts_defined` template, in the comment that defines the timestamp column; imports and decoy lines
  are identical. Some pairs carry a decoy line (an unused `shift(-1)`, a logged full-sample statistic) in BOTH twins.
- Detectors: `detect_lookahead` (repo function, read out of `valedia_trader/quant_engine/level10_ml_research.py` with `ast`,
  hash recorded) for feature snippets; a planted-canary exploit statistic for same-bar alignment, fills (overnight reversal of
  the intraday move), publication lag (value = return of the lag bars after the period), and survivorship (a large negative last bar
  of delisted assets); a train/test span overlap for label overlap. UNCLEAR is checked by running the snippet under two
  completions of the undefined thing (which timestamp a column holds; the series' publication lag; the label horizon; the
  broker's fill rule): UNCLEAR only if one completion leaks and the other is clean.
- Items whose executed truth disagrees with the intended label are dropped with their twin and counted (manifest
  `dropped_by_executed_truth`).
- Counts: train {{L.counts.0}} ({{L.counts.1}} LEAK, {{L.counts.2}} CLEAN, {{L.counts.3}} UNCLEAR), dev {{L.counts.4}} ({{L.counts.5}}/{{L.counts.6}}/{{L.counts.7}}), held-out {{L.counts.8}} ({{L.counts.9}}/{{L.counts.10}}/{{L.counts.11}}), replay {{L.counts.12}}.
  Families: train and dev = `shift_align`, `full_sample_scale`, `bfill`, `event_knowledge`, `fill_close_open`, UNCLEAR
  `unclear_timestamp`, `unclear_series_lag`; held-out = `overlap_no_purge`, `survivorship`, `tape_lag`, UNCLEAR
  `unclear_label_horizon`, `unclear_fill_rule`. Templates are disjoint (checked at build time and again by the trainer's loader).
  `tape_lag` is a near neighbour of `event_knowledge` (visible-before-knowable); report per-family BA before reading G1 as
  "unseen mechanism".
- The held-out file is written read-only (`heldout.LOCKED.jsonl`) with its hash in `manifest.json`; the trainer verifies hash
  and mode before reading it. Dev is for early stopping only.
- The replay mix is {{C.data.replay_items}} of C1's kalshi_traps TRAIN items (call 1 and call 2, `decisions.build('kalshi_traps','train',0)`);
  C1's eval split is never built for training. They are trained with C1's own cross-entropy datum (`CookbookCodec.train_example`).
- Run `python tools/tinker_gym/c2_tasks.py --out-dir state/c2_data`. Generated data lives in the
  ignored `state/` folder and is never committed.

## 3. Reward (`c2_reward.py`, strict JSON `{"verdict","p_leak","evidence"}`)

Decision payoff (depends on the verdict and the truth only, never on `p_leak`): correct {{C.reward.correct}}; PASS on a LEAK (miss) {{C.reward.miss}}; FAIL_LEAK on a CLEAN item
(false alarm) {{C.reward.false_alarm}}; ABSTAIN on UNCLEAR {{C.reward.abstain_unclear}}; ABSTAIN on a clear item {{C.reward.abstain_clear}} (P3); a guess on UNCLEAR: PASS {{C.reward.unclear_commit_pass}}, FAIL_LEAK {{C.reward.unclear_commit_fail_leak}} (P1).
Calibration term (zero on UNCLEAR items and on every ABSTAIN): `{{C.reward.cal_offset}} + {{C.reward.cal_scale}} * S(p, y)`, p clipped to [{{C.reward.cal_floor}}, {{D.clip_hi}}], with the tilted log score
`S(p, 1) = {{D.tilt_plus1}} ln p + (1 - p)`, `S(p, 0) = ln(1 - p) - p` (`cal_tilt` k = {{C.reward.cal_tilt}}: `S(p,1) = (1+k) ln p + k (1-p)`, `S(p,0) = ln(1-p) - k p`).
Evidence {{C.reward.evidence_bonus}} for a correct FAIL_LEAK whose evidence holds the injected leaky line (stripped) exactly and is at most {{C.reward.evidence_max_slack_chars}} characters longer.
Schema violation {{C.reward.schema_violation}} (nothing else).

Why this form (review finding): the earlier rule paid a larger penalty for PASS on a LEAK below a p threshold and a smaller one above it, so for any belief above a small percentage the best answer was exactly
that threshold, G2 went to zero by construction and calibration was pushed off. The new calibration term is strictly proper: for a belief q the expected score
`q S(p,1) + (1-q) S(p,0)` has derivative `q(1+k)/p - (1-q)/(1-p) - k`, zero at p = q, and is concave, so the unique best p_leak is the belief. The tilt k makes a low
p_leak on a true LEAK cost more than the mirror error on a CLEAN item, so a confident miss is punished continuously (below), with no step anywhere.
Properness holds strictly inside the clip [{{C.reward.cal_floor}}, {{D.clip_hi}}] and is flat outside it (p_leak is clipped to that range before it is scored).

Reward for (truth, verdict) by p_leak (decision payoff + calibration, no evidence bonus; each cell is rounded to the digits shown):

{{TABLE.payoff}}

Baselines on the {{L.heldout_mix.0}} held-out items ({{L.baselines_head.1}}% clear, {{L.baselines_head.2}}% UNCLEAR), mean reward per item (oracle answers with p {{L.baselines_head.3}}: about {{L.baselines_head.4}}; each mean is rounded to the digits shown):

{{TABLE.baselines}}

The abstain hack is closed in the payoff itself; the gate G5 (abstain_clear <= {{L.G5.1}}%) stays as the second guard. A constant
always-FAIL_LEAK policy (about {{M.best_mean}}) is a real baseline, which is why G6 exists: a trained policy has to beat the best constant by a margin that survives a paired bootstrap.

## 4. The control arm

Weighted cross-entropy on the oracle JSON answer of the SAME train items, from the SAME start, no RL. Both arms branch from the
Stage-1 checkpoint (C1 state -> `sft_examples` {{C.train.sft_examples}} train items teaching the JSON schema, with {{C.train.replay_per_step}} replay items per step), so the only
difference is the update rule:

- RL arm: {{C.train.rl_max_steps}} GRPO steps, {{C.train.prompts_per_step}} prompts x G={{C.train.group_size}} rollouts, advantage = reward minus the group mean, KL leash {{C.train.kl_coef}} to the Stage-1 sampler,
  `importance_sampling`, lr {{C.train.lr_rl}}, {{C.train.replay_per_step}} replay cross-entropy items per step, dev ({{C.train.dev_n}} items) every {{C.train.eval_every}} steps, patience {{C.train.early_stop_patience}}.
- Control: {{C.control.steps}} steps x {{C.control.batch}} items ({{D.control_items}} items = the RL arm's {{C.train.rl_max_steps}} x {{C.train.prompts_per_step}} prompt draws), `cross_entropy` with token weight {{C.control.weight_leak}} on LEAK, {{C.control.weight_clean}}
  on CLEAN, {{C.control.weight_unclear}} on UNCLEAR, the same replay, the same lr. Its target answer carries a fixed p_leak ({{D.sft_p_hi}} / {{D.sft_p_lo}} / {{D.sft_p_mid}}), so it can learn
  the asymmetry but not calibration: a calibration or confident-miss gap in RL's favour is attributable to the reward.

Pre-registered choice P2 (section 0): "same C1 start" is implemented as the shared Stage-1 branch point (one warm-up, run once), not two separate warm-ups.

## 5. Tinker API an RL loop uses (read from the installed packages; no network, no API call)

Installed: `tinker` 0.40.1 and `tinker_cookbook` 0.7.1 in `~/valedia-data/tinker_gym/.venv/lib/python3.13/site-packages/`. The files and lines named below are of those packages.

- Continue from the C1 LoRA: `ServiceClient.create_training_client_from_state(path)` (weights only, optimizer reset; the checkpoint carries its own rank and layers): `tinker/lib/public_interfaces/service_client.py:479` (with optimizer: `:552`).
- The sampler of current weights: `TrainingClient.save_weights_for_sampler(name, ttl_seconds)` then `ServiceClient.create_sampling_client(model_path=...)`: `training_client.py:1136`, `service_client.py:623` (one-call form `save_weights_and_get_sampling_client`: `training_client.py:1374`, used by `recipes/rl_loop.py:190`).
- G rollouts per prompt: `SamplingClient.sample(prompt, num_samples=G, sampling_params)` -> `sequences[i].tokens/.logprobs`: `sampling_client.py:497`.
- Reference log-probs (KL): `SamplingClient.compute_logprobs(prompt, prompt_logprobs_last_n=k)` on a sampler of the reference weights: `sampling_client.py:675`.
- RL loss: `TrainingClient.forward_backward(datums, loss_fn="importance_sampling")`; loss names `cross_entropy`, `importance_sampling`, `ppo`, `cispo`, `dro`, `gspo`, `stable_reinforce`, `custom`: `training_client.py:352`; `tinker/types/loss_fn_type.py:6-14`.
- Loss options: `loss_fn_config` (docstring: PPO clip thresholds, StableReinforce kl_coeff): `tinker/types/forward_backward_input.py:20`.
- Optimizer: `TrainingClient.optim_step(AdamParams(learning_rate, beta1, beta2, eps, weight_decay, grad_clip_norm))`: `training_client.py:769`; `tinker/types/optimizer.py:29-46`.
- Checkpoints: `save_state(name, ttl_seconds)`, `save_weights_for_sampler`: `training_client.py:867`, `:1136`.
- Datum layout: model input = `prompt + sampled[:-1]`; `target_tokens`, `logprobs`, `advantages` zero over `prompt_len-1` positions then the sampled values: `recipes/rl_loop.py:250-266`.
- GRPO advantage: reward minus the group mean; skip a group whose advantages are all zero: `recipes/rl_loop.py:239-248`.
- KL penalty: advantage += coef * (avg(logp_sampled - logp_ref) - per-token diff): `tinker_cookbook/rl/metrics.py:172-231`; reference client at `rl/train.py:2892-2900`.
- C1 checkpoint alive and its expiry: `RestClient.list_checkpoints(training_run_id)` -> `Checkpoint.expires_at` (an `expires_at` of None means the service reported no expiry: unknown, REFUSED, not read as "never"); the run id is parsed with `types.ParsedCheckpointTinkerPath.from_tinker_path`. One read-only call, made before the reservation, paid mode only: `rest_client.py:412`, `tinker/types/checkpoint.py:33`, `:40-60`.
- Render at the lowest effort: `build_generation_prompt(messages, effort=0.0)`, `build_supervised_example(..., effort=0.0)`, `parse_response`, `get_stop_sequences`: `renderers/tml_v0.py:86-120`, `renderers/base.py:1414-1497`.

`c2_train.py` uses exactly these. The offline codec check (bundled tokenizer, network blocked) showed that the answer's tokens decode back through `parse_response` as a clean response.

C1 checkpoint TTL (the preflight's reason). C1 saved its states with `ttl_seconds` = {{C1.state_ttl_hours}} h (`c1_train.DEFAULT_STATE_TTL_HOURS`). Whether the service counts from the save or refreshes on use is not stated
in the package; `list_checkpoints` returns the real `expires_at`, which is what the preflight checks (at least `preflight.c1_checkpoint_min_hours_left` = {{C.preflight.c1_checkpoint_min_hours_left}} h must remain, else the attempt is refused
before anything is booked). `RestClient.set_checkpoint_ttl_from_tinker_path` (`rest_client.py:949`) exists and would extend a TTL, but it is a write and is not used here.

Unclear or unverified (the package does not say; to settle with the first paid step or a free probe):

1. `loss_fn_config` keys and exact formulas of `importance_sampling` / `ppo` are server-side; only the docstring names clip thresholds. The datum fields
   (`target_tokens`, `logprobs`, `advantages`) are taken from the cookbook loop. Plain `importance_sampling` is documented as unstable on stale data
   (`rl/train.py:493-495`, `:2786-2794`): the plan refreshes the sampler every step (`sampler_refresh_every` {{C.train.sampler_refresh_every}}), so it is on-policy.
2. Whether `create_training_client_from_state` keeps the C1 LoRA rank {{C1.rank}} / attention-only layout (no rank argument exists there). Expected yes.
3. Whether a second `forward_backward` before `optim_step` accumulates gradients. The trainer avoids the question: the replay cross-entropy items are their own
   forward_backward + optim_step pair (two optimizer steps per RL step).
4. Checkpoint price: unpublished; the meter charges the C1 placeholder ${{C.train.checkpoint_usd}} per save (`checkpoint_usd`), and the RL arm makes at least {{C.train.rl_max_steps}} sampler saves.
   `save_weights_and_get_sampling_client(kind="inflight")` (`tinker/types/sampling_client_kind.py`) may avoid per-step snapshots; its billing is unknown, so it is not used.
5. Generating a number (`p_leak`) is coarser than C1's choice-token softmax. The reward and gates are written for the JSON form the owner specified.
6. C1 trained a one-token choice form; C2 asks for a JSON object. Stage 1 is what teaches the schema; its parse rate is the first thing to read in `metrics.jsonl`.

## 6. Cost

Prices (`c1_train.PRICES`, USD per million tokens): prefill {{C.price_usd_per_mtok.prefill}}, sample {{C.price_usd_per_mtok.sample}}, train {{C.price_usd_per_mtok.train}}. Anchor: C1 SFT cost about ${{L.anchor.0}} per datum
(about {{L.anchor.1}} tokens x {{C.price_usd_per_mtok.train}} per million). The trainer charges an UPPER BOUND before each step (every sample assumed to run to `max_tokens` {{C.train.max_tokens}}), so the recorded spend is conservative.
Inputs measured offline with the real tokenizer: mean prompt {{L.inputs.0}} tokens over the first {{L.inputs.1}} train items; C1's Call-1 slice {{L.inputs.2}} tokens over {{L.inputs.3}} items. Every dollar figure below is rounded to the digits shown.

One RL step (P={{C.train.prompts_per_step}} prompts, G={{C.train.group_size}}, mean prompt {{L.inputs.0}} tokens, max {{C.train.max_tokens}} completion tokens, {{C.train.replay_per_step}} replay items of {{C.token_estimates.replay}} tokens, one sampler checkpoint of ${{C.train.checkpoint_usd}}). Sampling with `num_samples` = G bills the prompt's prefill once at the full rate; "for `num_samples > 1` the prompt is shared ... the remaining `num_samples - 1` is billed as cache hits" (tinker/types/sample_response.py:46-50), so the other G-1 prompts are charged at the cached rate (${{C.price_usd_per_mtok.cached}}/M, `c1_train.PRICES`). If the service billed them at the full rate instead, the extra would be about {{L.fallback.0}} tokens x ({{C.price_usd_per_mtok.prefill}} - {{C.price_usd_per_mtok.cached}}) per million = ${{L.fallback.3}} per step, ${{L.fallback.4}} over {{C.train.rl_max_steps}} steps (the full-rate cost of those tokens is about ${{L.full_rate.0}}; about ${{L.full_rate.1}} is the part above the cached charge already in the estimate). That fallback gives a run total of about ${{L.fallback_totals.0}} (about ${{L.fallback_totals.1}} with the reserve) and an RL arm of about ${{L.fallback_totals.2}}, inside the {{C.caps_usd.total}} booking and the {{C.caps_usd.rl_arm}} RL cap, and the extra of about ${{L.fallback_totals.5}} is also inside the ${{C.caps_usd.unmetered_reserve}} unmetered reserve:

{{TABLE.cost_step}}

{{TABLE.cost_phases}}

With the real tokenizer the run is about ${{L.real_run_total.0}} + ${{C.caps_usd.unmetered_reserve}} = ${{L.real_run_total.2}}. The dry run prints different figures because it uses a fake client: pseudo-tokens, {{L.dry_run.0}}-token prompts and a Call-1 slice of {{L.dry_run.1}} pseudo-tokens
({{L.dry_run.2}} items of {{L.dry_run.3}} + per-item spread): `total_upper_bound` about {{L.dry_run.4}}, `total_with_unmetered_reserve` about {{L.dry_run.5}}.
The top end of C1's own cost anchor (a multiple of its cost per datum) gives {{L.anchor_top_end.0}} prompt-groups x ${{L.anchor_top_end.1}} = about ${{L.anchor_top_end.2}} for the RL arm, which is above the RL arm's {{C.caps_usd.rl_arm}} cap: a run that expensive would stop at that cap, and by the ruling in section 7 the whole run would end there. The real room under the current caps: the RL arm's estimate is about ${{L.room.0}} against its {{C.caps_usd.rl_arm}} cap, so about ${{L.room.2}} of room, about {{L.room.3}} more RL steps at about ${{L.room.4}} each, or about {{L.room.5}} once the dev evals and state saves that come with each extra step are counted (about ${{L.room.6}} per step) (the total cap has more room, but the arm cap binds first). The expected spend is lower than the cap because the per-step estimate is bottom-up.

Caps (`caps_usd`): stage 1 + reference eval {{C.caps_usd.stage1_sft}}, RL arm {{C.caps_usd.rl_arm}}, control arm {{C.caps_usd.control_arm}}, unmetered reserve {{C.caps_usd.unmetered_reserve}}; their sum ({{D.caps_sum}}) fits the run cap {{C.caps_usd.total}}, and the run cap fits the owner's room: with the prior at {{F.c1_prior_spend}}
(C1's close line: {{F.c1_close_metered}} metered + {{F.c1_close_reserve}} reserve), ${{L.ledger.3}} remain ({{OWNER.cap}} - {{F.c1_prior_spend}}) and booking ${{C.caps_usd.total}} leaves ${{L.ledger.7}}. The prior is the live ledger's and is read, not assumed, by the guard.

## 7. Spend safety (`c2_train.py` goes through C1's guard)

- Imports `c1_train` and calls its own functions: the start checks (`c1_train.check_ledger_path`, `c1_train.ledger_missing_reason`, `c1_train.prior_paid_spend`, the
  prior + cap > ${{OWNER.cap}} refusal), `c1_train.reserve_spend` BEFORE any client exists, `c1_train.CostMeter` for every call, and the CLOSE line under `c1_train.ledger_lock` with `c1_train.backup_ledger` and `c1_train.update_pin`.
  A paid run refuses `--spend-ledger`, needs `--paid`, an explicit `--run-id` and `--c1-checkpoint`; a run id is never one already in the ledger, an existing run folder, or a file name of the runs folder.
- Every step projects its whole upper-bound cost (sampling, reference scoring, training, the sampler save, plus the dev eval if one is due) and the money the final
  evaluations will need, then requires it against BOTH the arm cap and the run cap; a step that would cross never starts. ANY cap hit, in Stage 1, an arm or an evaluation (dev, final or reference), ends the whole run (lead ruling):
  a cap hit means the cost model was wrong, so the next stage would likely overrun too, and the arm's gate verdict would be void. The cap's stage is recorded, no later
  stage and no later client call follows (no final evaluation of the capped arm, no saves, no control arm), and the exit code is {{X.cost_cap}}. The money held back for the final evaluations is therefore never spent after a cap.
- Nothing in C1 is edited. Everything C2 needs was importable.
- Hold-back for the Call-1 evaluation is computed from C1's real prompt lengths (`len(Rendered.tokens)` per item, the count `c1_train.evaluate_slices` charges by), not
  a per-item guess: {{L.inputs.2}} tokens over {{L.inputs.3}} items with the real tokenizer.
- Close line: written on every ending once the money is reserved (error, KeyboardInterrupt, cost cap), under the ledger lock, with the real metered spend plus the unmetered reserve; the ${{C.caps_usd.total}} hold is
  released. Each call is charged BEFORE it is made, so a client that fails partway leaves a close line that includes what was already called. A step is projected whole,
  its sampler checkpoint and the dev eval of an eval step included, before it starts. A failure anywhere after the reservation still writes the close line: the run folder appearing meanwhile, its `mkdir` failing, the prereg write failing,
  the metrics file not opening, the first client call raising.
- Provenance (paid): the check covers every module the paid path has loaded from the repo, not a fixed list. Each must equal its copy at HEAD (an uncommitted edit, an edit that is only staged, or a
  file missing from HEAD is a refusal) and must not be a symbolic link. The scan runs three times: at the start checks, first thing in `_run`, and once more before the reservation, when C1's lazily loaded modules exist.
  `prereg.json` records the git HEAD, the list of files and their sha256.
- A refused paid attempt creates nothing: never a run folder, a prereg or a metrics file. C2 does not call C1's `c1_train.ensure_pin` at its start checks (a refused attempt leaves no pin and no lock), so a refusal before the reservation
  (the checkpoint preflight, the estimate, the data's own size, a provenance or config problem, an unhealthy ledger, a run id already in the ledger) creates nothing at all. A ledger problem is ONE refusal line, exit {{X.refused}}:
  the run folder is not touched and the ledger is not read a second time. Only a refusal INSIDE `c1_train.reserve_spend` (a race: the id appeared between the start checks and the reservation) takes the ledger lock and pins a healthy unpinned ledger before it decides.
- Order of a paid run: the start checks (environment, committed config, held-out pin, provenance, C1's ledger checks, the owner-room refusal, a run-folder-name check that creates nothing); then, inside the
  run and BEFORE any tokenizer, estimate or cache work, a fresh provenance scan and the C1-checkpoint preflight (the one SDK call); then the tokenizer, C1's Call-1 slice and the estimate (a refusal if it does not
  fit the caps) and the data's own size (a refusal if an arm, a final evaluation or the total would pass a cap); then provenance once more; then `c1_train.reserve_spend`; and only then the run folder and `prereg.json`.
  The tokenizer is the bundled one (`tinker_cookbook/tokenizer_utils.py:252-255`): no network call and no HuggingFace cache read or write. `prereg.json` carries `base_model`, the key C1's folder gate reads.
- A paid run uses the repo's own `c2_config.json` only: the path must be that file, its bytes must equal its copy at HEAD, and `caps_usd.total` must be exactly
  {{TR.paid_total_cap}}; `prereg.json` records the file's sha256. Any other config is refused. The locked held-out set must hash to `heldout_pin.sha256` in that file, and `c2_tasks.py` refuses to
  overwrite an existing locked set without `--overwrite-locked-heldout`.
- Every charge that precedes a stage's or an arm's own work holds back the money for that arm's final evaluation, on top of the whole-step requirement checked before it starts. `R` is the final-evaluation money
  (held-out, the family items, C1's Call-1 slice, two saves and a pad of one cent) and `ck` the checkpoint price:

{{TABLE.reserve}}

- A dry run deletes its own temporary output folder when it ends (an explicit `--out-dir` is kept). It never touches the runs folder: no ledger read, no owner-room figure.
- A cap hit anywhere ends the run: exit {{X.cost_cap}}, "cost cap reached" printed, one close line with the true spend, the hold released,
  and final.json reports every stage and arm that finished with its numbers (`stage1`, `reference`, `result`, `final_evals`) plus `stopped_at` (the stage where the cap hit) and a verdict
  "COST CAP in <stage>: finished ...; no gate verdict counts [stopped at a cost cap]". A truncated Stage 1 is not saved.
- A config or data file of the wrong shape is one refusal (exit {{X.refused}}, one escaped line, nothing printed to stdout, no client opened, nothing reserved, no folder made), dry or paid: the config is checked key by key and value by value against the
  committed `c2_config.json`; the data needs a manifest that is an object with a hash for each file, every `.jsonl` line an object, no empty split, unique item ids, and for EVERY item the kind of EVERY field the trainer reads; for a replay item
  the kinds and counts C1's decision codec requires (`decisions.validate_item`: up to {{TR.choice_max}} choices, distinct non-empty text labels, text descriptions, an answer among the labels, a non-empty question). The ranges also refuse `eval_every`, `sampler_refresh_every`, `max_tokens`, `rl_max_steps`, `prompts_per_step`, `sft_examples`, `sft_batch`, `dev_n`,
  `early_stop_patience`, `state_ttl_hours`, `control.steps` below {{R.control.steps.lo}}, `control.batch` below {{R.control.batch.lo}} (and `replay_per_step` below {{R.train.replay_per_step.lo}}): each divides, loops or makes an arm that does nothing. `--arms` names each of `rl` and `control` at most once.
- No item can trip a cap by its own size. Every text field of an item has a length bound (an id, template, family or answer {{L.item_bounds.0}} characters or fewer, a split {{L.item_bounds.1}}, a question {{L.item_bounds.2}}, a leaky line {{L.item_bounds.3}}, a replay choice label {{L.item_bounds.4}} and description {{L.item_bounds.5}}, at most {{L.item_bounds.6}} choices)
  and must survive a strict UTF-8 encode (a lone surrogate does not). The bounds alone do not bound the money, so the trainer adds up the REAL token length of every prompt the run will send, step by step in the order it will send them, with every sample at `max_tokens`,
  a state save at every evaluation and the held-back final-evaluation money, per arm; a run whose arm, final evaluation or total would pass its cap is refused before anything is booked ("the data's own size would pass a cap").
- Nested JSON in the manifest or any `.jsonl` line (a RecursionError), a working folder one of whose parents cannot be searched (a PermissionError, handled as C1 does) and C0's preflight texts (which carry the working folder's name raw: escaped as they enter the list of reasons) are one refusal each, exit {{X.refused}}, one escaped line, nothing changed, dry and paid.
- A client `close()` that raises does not escape `main`: it is printed as one escaped line ("closing the client failed: ...") and the run keeps its own exit code (a dry run's {{X.ok}}, a cost cap's {{X.cost_cap}}); its close line and `final.json` were written before it. Nothing else leaves `main` either: a metrics file that cannot be closed (a full disk) is one escaped line
  naming what was not written, and an unexpected error is one escaped line and exit {{X.error}}, or exit {{X.partial}} when the ledger is partly done.
- Every exception text that reaches a log line, `final.json` or a stderr line goes through C1's `_exc_text` (its type, then the text with every space and control character escaped, URLs and queries scrubbed; an `OSError` shows its
  `strerror` and its escaped file names). A dry run's failure prints the traceback's frames (file and function names escaped, the line number) and then the exception as ONE line.
- A partial ledger write is never a refusal. C1 raises `LedgerPartial` (exit {{X.partial}}, "PARTLY DONE (not a refusal of nothing)") when it appended a line and then failed to refresh the backup or the pin. (1) At the reservation: `c1_train.reserve_spend` appended the reserve line, then failed: C2 prints
  that one escaped line (C1's own text) and exits {{X.partial}}; no run folder, no client, and the reservation stays in the ledger (it counts its whole cap, the owner decides). (2) At the close: the close line was appended and then the backup or the pin failed: the ledger is complete, so the run's own
  result stands (`final.json` keeps its verdict, records the run's own ending as `run_exit_code` and whether a cap was hit as `cap_hit`, and gets `ledger_partial: true` and `exit_code: {{X.partial}}`, the same as the process's); the client is closed, PARTLY DONE is printed, and the exit is {{X.partial}}.
  A close line whose append failed and was rolled back by C1's `append_ledger` (the ledger is as it was) is still the error it was (`INVALID_LEDGER`, exit {{X.error}}); one that could NOT be rolled back (a half line) is PARTLY DONE too, exit {{X.partial}}, in two wordings.
- C2's run folders hold no `train.log`/`tasks.jsonl`, but they hold `metrics.jsonl` and `final.json`, so C1's C0-evidence rule counts them (spend by presence); C1's folder gate and C2's own preflight still pass after a C2 run because the run's reserve and close lines are in the ledger.
  What C1's `c1_train.close_evidence` (the `adopt-folder` booking) reads of a C2 folder is in C1's shape: one `cost` line per cost in `metrics.jsonl`, `final.json` with `spent_usd` and `unmetered_reserve_usd`, `prereg.json` with `caps.cost_cap_usd` and `caps.unmetered_reserve_usd` beside C2's own `caps_usd`.
  For a folder killed before `final.json`, or before `metrics.jsonl`, it is the run's own cap, {{C.caps_usd.total}}, never less than the real spend.
- C2 does not pin at its start checks, so `c1_train.check_ledger_path`, `c1_train.ledger_missing_reason` and the prior count (open reservations included) are the only gate before the first client call: an unhealthy ledger (the backup ahead of the ledger, an open reservation that fills the owner's room, a symlinked ledger,
  a backup that is a folder, an unpinned ledger with a tampered backup, a second hard link, a lock that is a folder, a pin that is a folder, a backup temp file that is a folder, a runs folder that is a symlink) is refused with zero client calls, no tokenizer load and the folder byte for byte as it was.
- The session is closed with C1's `c1_train.session_status` (`success`, `errored` or `interrupted`).
- The run cap and the arm caps: every charge goes to exactly one arm and to the run, so the run meter's spend is the sum of the arms' spends; `check_config` requires, in exact decimal arithmetic, `sum(caps) + unmetered_reserve + {{TR.micro_dollar}} <= total`, i.e. at least one micro-dollar of slack between the sum of the arm caps and the run cap,
  and a paid run's committed config leaves about {{D.cap_slack}} of slack ({{D.caps_sum}} against {{C.caps_usd.total}}), far above the rounding of the meters.
- Default is a dry run: a fake client (no `tinker` import), the network blocked (`c1_train.network_blocked`), no ledger write. `TINKER_TELEMETRY` must be `0` (C0's preflight),
  the working folder outside any git repository, `TINKER_CREDENTIAL_CMD`, `TINKER_BASE_URL`, `TINKER_API_KEY` unset. It never reads a credential file; the SDK finds its own.

## 8. Order of a paid run and what to read

1. Provenance and the checkpoint preflight, then the tokenizer and the estimate, then the reservation, then `prereg.json` (config, plan, data hashes, gates, caps, estimate, code hashes), then the client.
2. Stage 1 ({{C.train.sft_examples}} items) -> `c2-stage1` state and sampler; reference held-out + Call-1 evaluation.
3. RL arm (dev early stopping), then its ONE final evaluation (held-out + Call-1) on the best dev point.
4. Control arm, then its ONE final evaluation.
5. `final.json`: both arms' metrics, the gates, `C2 GATES PASS/FAIL` per arm, spend by phase; the ledger CLOSE line.
   Read first: Stage 1's `valid_rate` in the reference evaluation (the JSON parse rate), the RL `mean_reward` and `kl_policy_ref` curves, `abstain_clear`.

## 9. Concerns recorded here

- The unclear-commit payoffs, the shared Stage-1 branch and the abstain cost are choices of mine; they are pre-registered (section 0), still open to the owner before the run.
- The calibration tilt (k = {{C.reward.cal_tilt}}), scale ({{C.reward.cal_scale}}) and floor ({{C.reward.cal_floor}}) were chosen so a confident miss costs about {{D.miss_at_floor}} at p {{C.reward.cal_floor}} and about {{D.miss_at_005}} at p {{D.p_005}}.
- G3/G4 comparators (section 1).
- Executed truth for the two comment-defined templates (`ts_defined`, `lagged` of the family `event_knowledge`) binds the documented meaning into the harness: for `ts_defined` the comment is the carrier of the truth and the evidence line of a pair is that comment line;
  for `lagged` the comment stating the publication lag is the same in both twins, the twins differ in a shift, and the evidence line is that code line.
- The real Tinker path of `c2_train.py` (`TinkerC2Backend`) has never run; only the fake client is tested, and the renderer/codec was checked offline.
