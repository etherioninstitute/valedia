# Plan: reinforcement learning for the look-ahead auditor

This run asks one question: does reinforcement learning on the calibrated, abstaining reward, with a short causal trace written before the verdict, make the supervised look-ahead auditor better when it is judged once on a locked held-out set that no split shares? There is one arm; the weighted cross-entropy control of the earlier runs is dropped, and the design changes of the config say why.

The money is booked once, before anything is paid: the run reserves 19 US dollars on the spend ledger, inside the owner's 89 US dollar cap for the supervised auditor and the reinforcement-learning run together, and the arm caps plus the unmetered reserve add up to less than that booking.

The behaviour rules of the trainer (what it refuses, how a cost cap ends a run, what each exit code means) are written as tests in tests/tools/test_tinker_gym_c2.py. The tables below are rendered by that file from the code, the config and the generated data, and it fails when the plan on disk differs from what it renders; the only figures it holds by hand are two inputs of the first table: the mean prompt length, an estimate (the first run's real-tokenizer figure scaled by how much longer this data's prompts are, which that file recomputes), and the token count of the held-out slice of the supervised auditor's first call, which only the real tokenizer gives. The run itself measures both with the real tokenizer before it books anything.

## What the run costs (the mean prompt length in the first table is an estimate)

| What | US dollars (an upper bound) |
|---|---|
| Stage 1 | 1.1177425 |
| Stage 1 format check (the gate: the first dev items, answered once) | 0.08875885 |
| Stage 1 with its format check and its reference evaluation | 1.3311492950000001 |
| One final evaluation | 0.12464794499999998 |
| One RL step | 0.1534736 |
| RL arm, all steps | 12.277887999999999 |
| RL arm, dev evaluations with their sampler saves | 1.08129105 |
| RL arm, dev evaluations with their sampler saves and state saves | 1.2612910499999999 |
| RL arm, total | 13.663826994999999 |
| Control arm, all steps | 0 |
| Control arm, saves | 0 |
| Control arm, total | 0 |
| Everything metered, upper bound | 14.994976289999999 |
| Everything metered plus the unmetered reserve | 15.494976289999999 |
| Mean prompt tokens, an estimate: the first run's real-tokenizer figure scaled by the prompt length of this data | 294.95 |
| Tokens of the Call-1 slice, measured offline with the real tokenizer | 117861 |
| Items of the Call-1 slice, counted from C1's own slices | 400 |
| Fits its cap: stage1 | yes |
| Fits its cap: rl | yes |
| Fits its cap: control | yes |
| Fits its cap: total | yes |

## The caps

| Cap (US dollars, or a count) | Value |
|---|---|
| total | 19 |
| stage1_sft | 1.65 |
| rl_arm | 16.84 |
| control_arm | 0 |
| final_heldout_eval_each | 0.15 |
| unmetered_reserve | 0.5 |
| max_checkpoints | 200 |
| the arm caps and the unmetered reserve, added | 18.99 |
| the owner's cap for the supervised auditor and the reinforcement-learning run together | 89 |

## What the dry run prints, with the fake client

| What the dry run prints | US dollars, to four decimals as it prints them |
|---|---|
| Stage 1 | 1.2326 |
| Stage 1 format check (the gate: the first dev items, answered once) | 0.0943 |
| Stage 1 with its format check and its reference evaluation | 1.4433 |
| One final evaluation | 0.1163 |
| One RL step | 0.1656 |
| RL arm, all steps | 13.251 |
| RL arm, dev evaluations with their sampler saves | 0.9984 |
| RL arm, dev evaluations with their sampler saves and state saves | 1.1784 |
| RL arm, total | 14.5457 |
| Control arm, all steps | 0 |
| Control arm, saves | 0 |
| Control arm, total | 0 |
| Everything metered, upper bound | 15.989 |
| Everything metered plus the unmetered reserve | 16.489 |
| Mean prompt tokens the estimate used (never less than the config's token_estimates.prompt) | 340 |
| Fits its cap: control | yes |
| Fits its cap: rl | yes |
| Fits its cap: stage1 | yes |
| Fits its cap: total | yes |

## What changed since run three

Run three's held-out set was seen in the analysis, so this run has a new locked held-out set of leak families and UNCLEAR kinds that no split shares, hash-pinned before any model sees it, and no mechanism of it is in a train or dev item or in anything the generator reads; run three's held-out families are spent and serve as dev families, run three's dev families are train families, and run two's set is kept byte for byte as a comparison that is never trained on, never a dev set and never a gate. The dev set withholds families from the train set (it is leave-family-out) and chooses the best checkpoint in the order the config records. The six gates are unchanged byte for byte. An answer is a short causal trace, the evidence, p_leak and then the verdict, in that order; the factored advantage credits the verdict on every token of the answer and the calibration of p_leak on the digits of p_leak only, and the priors the first stage teaches for p_leak are disjoint by verdict. A collapse watch stops the arm and rolls it back to the best checkpoint that met every condition, else to the first stage. The first stage has a gate of its own: after it the first 60 dev items are answered once, and a valid rate under 0.95 stops the run before the reference evaluation and before any RL step is paid for; the dev slice is then answered once more, and a macro balanced accuracy under 0.6 stops it too, before RL money is spent. A run that this gate stops ends with exit code 5: the first stage is paid and booked, the reserve and close lines are written and nothing more is spent (exit code 4 or 1 when the close line's backup, pin or write then fails); exit code 2 is kept for a refusal before anything is booked. The new held-out set's ids carry a prefix of their own, so none is an id of run two's set, no code (comments aside) and no pair expression (comments, variables, numbers and strings masked, a leading `return` or `<name> =` and a `window=` keyword dropped) is in two splits, and the UNCLEAR items of the dev and held-out sets are built by templates that no train kind uses, with decidable items that define, in plain view, the kinds of name an UNCLEAR item leaves undefined. The UNCLEAR items of the helper, setting, config-object and function kinds are built from the body of a decidable item of the same split that reads a name defined in view, with the definition of that name left out (their block defines other names of the same kind, as many as the decidable item's block does); the two events kinds of the train set are not. The tests check a named set of surface features of the train, dev and held-out items (among them the number of distinct names and of definitions of each kind), singly and in pairs, and a logistic regression fit on the train items on the features without those counts, against both abstention gates, and the train items for any feature that is mostly UNCLEAR. Every answer the run teaches is checked against the answer budget of 128 tokens in the run's own tokens, end token included, before anything is booked. Each change of the config is a row of the table (the config path, the old value and the new one).

| Config path | From -> to |
|---|---|
| arms | absent -> ["rl"] |
| caps_usd.control_arm | 2.7 -> 0.0 |
| caps_usd.rl_arm | 18.5 -> 16.84 |
| caps_usd.stage1_sft | 1.29 -> 1.65 |
| caps_usd.total | 23.0 -> 19.0 |
| collapse (a new section) | absent -> baseline_free_from_step 20; call1_ba_min 0.875; call1_ba_single_min 0.865; clear_abstain_max 0.2; consecutive_evals 2; dev_cm_max 0.06; kl_max 0.25; kl_rise 0.08; kl_rise_window 10; macro_drop 0.03; valid_min 0.98 |
| data.fallback_seed | absent -> 3419677652 |
| data.pairs.dev | 120 -> 320 |
| data.pairs.heldout | 300 -> 360 |
| data.seed | 20261205 -> 1795003977 |
| data.unclear.dev | 60 -> 120 |
| data.unclear.heldout | 150 -> 120 |
| free_tier (a new section) | absent -> max_backoff_s 600.0; max_mean_step_s 90.0; step_window 5 |
| heldout_pin.items | 750 -> 840 |
| heldout_pin.sha256 | 22306bf307fa1c090eb3961540c2df0e2da048105739ffefcbd3d47105cacbfe -> e1014beb2bb87bd18041f7b395b8d6b16f9800993aad3b99e47e08615e37be32 |
| pilot (a new section) | absent -> big_caps.rl_arm 2.99; big_caps.stage1_sft 0.0; big_caps.total 3.25; big_caps.unmetered_reserve 0.25; budget_usd 7.65; call1_ba_min 0.885; dev_cm_max 0.03; groups_kept_min 22; groups_probe 32; kl_coef_nudged 0.08; kl_hi 0.06; kl_lo 0.01; kl_nudge_above 0.035; lr_rl_big_batch_from 2.5e-05; lr_rl_grid [1.5e-05, 3e-05]; lr_rl_max_exclusive 5e-05; lr_sft_max_exclusive 0.0002; min8_margin 0.03; prompts_big 48; prompts_small 32; replay_big 9; replay_small 6; rl_steps 15; run4_steps_big 80; run4_steps_small 120; seed_caps.rl_arm 0.0; seed_caps.stage1_sft 1.649; seed_caps.total 1.9; seed_caps.unmetered_reserve 0.25; small_caps.rl_arm 2.24; small_caps.stage1_sft 0.0; small_caps.total 2.5; small_caps.unmetered_reserve 0.25; tie_within 0.005; valid_json_min 0.99; valid_json_probe_n 200 |
| preflight.max_org_checkpoints | absent -> 85 |
| preflight.org_checkpoint_limit | absent -> 100 |
| reward.cal_ceil | absent -> 0.9 |
| reward.cal_scale | 0.35 -> 0.6 |
| reward.cal_tilt | 1.0 -> 2.0 |
| reward.cm_penalty | absent -> -1.0 |
| reward.trace_max_chars | absent -> 64 |
| train.allow_free_tier | absent -> true |
| train.dev_n | 150 -> 760 |
| train.dev_unclear_n | absent -> 120 |
| train.early_stop_min_delta | 0.01 -> 0.005 |
| train.keep_top_samplers | absent -> 2 |
| train.loss_fn | importance_sampling -> cispo |
| train.lr_rl | 4e-06 -> 3e-05 |
| train.lr_sft | 3e-05 -> 4.5e-05 |
| train.max_tokens | 100 -> 128 |
| train.no_stop_before_step | absent -> 48 |
| train.prompts_per_step | 32 -> 48 |
| train.replay_per_step | 6 -> 9 |
| train.rl_max_steps | 150 -> 80 |
| train.sft_examples | 2400 -> 3400 |
| train.sft_replay_per_step | absent -> 6 |
| train.stage1_dev_ba_min | absent -> 0.6 |
| train.trace_adv_weight | absent -> 0.25 |
| train.unclear_share | absent -> 0.18 |

A pre-pilot amendment (the Carbon ruling on the seed stop, option C, of the ninth of December): the seed's valid-JSON floor stays as it is but is judged on at least pilot.valid_json_probe_n dev answers of the seed's own sampler, from a separate free run (--mode seed-probe) that loads no held-out item; on the sixty answers of the format check the floor could only be met by every answer.

## What abstaining on a clear item costs

An item that is clearly a leak or clearly clean should not be answered with ABSTAIN. The table gives the expected reward, through the grader and calibration included, of each answer when the belief that the item leaks is fifty-fifty: abstaining is worse than a leak verdict and worse than a random verdict, and a fifty-fifty pass verdict is worse than abstaining, because a missed leak costs the most.

| Answer to a clear item at a fifty-fifty belief | Expected reward |
|---|---|
| FAIL_LEAK | -0.08177661667193425 |
| PASS | -1.081776616671934 |
| ABSTAIN | -0.8 |
| a random verdict | -0.5817766166719341 |

## The dry run at fewer steps

The same dry run with 40 RL steps, under the committed caps. It is shown for comparison: it fits them with room to spare. The run this plan describes has 80 RL steps (the first dry run above), and its figures fit the committed caps too.

| What the dry run prints | US dollars, to four decimals as it prints them |
|---|---|
| Stage 1 | 1.2326 |
| Stage 1 format check (the gate: the first dev items, answered once) | 0.0943 |
| Stage 1 with its format check and its reference evaluation | 1.4433 |
| One final evaluation | 0.1163 |
| One RL step | 0.1656 |
| RL arm, all steps | 6.6255 |
| RL arm, dev evaluations with their sampler saves | 0.5547 |
| RL arm, dev evaluations with their sampler saves and state saves | 0.6547 |
| RL arm, total | 7.3965 |
| Control arm, all steps | 0 |
| Control arm, saves | 0 |
| Control arm, total | 0 |
| Everything metered, upper bound | 8.8397 |
| Everything metered plus the unmetered reserve | 9.3397 |
| Mean prompt tokens the estimate used (never less than the config's token_estimates.prompt) | 340 |
| Fits its cap: control | yes |
| Fits its cap: rl | yes |
| Fits its cap: stage1 | yes |
| Fits its cap: total | yes |
