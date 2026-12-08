# Plan: reinforcement learning for the look-ahead auditor

This run asks one question: does reinforcement learning on the calibrated, abstaining reward, with a short causal trace written before the verdict, make the supervised look-ahead auditor better when it is judged once on a locked held-out set that no split shares? There is one arm; the weighted cross-entropy control of the earlier runs is dropped, and the design changes of the config say why.

The money is booked once, before anything is paid: the run reserves 17 US dollars on the spend ledger, inside the owner's 89 US dollar cap for the supervised auditor and the reinforcement-learning run together, and the arm caps plus the unmetered reserve add up to less than that booking.

The behaviour rules of the trainer (what it refuses, how a cost cap ends a run, what each exit code means) are written as tests in tests/tools/test_tinker_gym_c2.py. The tables below are rendered by that file from the code, the config and the generated data, and it fails when the plan on disk differs from what it renders; the only figures it holds by hand are two inputs of the first table: the mean prompt length, an estimate (the first run's real-tokenizer figure scaled by how much longer this data's prompts are, which that file recomputes), and the token count of the held-out slice of the supervised auditor's first call, which only the real tokenizer gives. The run itself measures both with the real tokenizer before it books anything.

## What the run costs (the mean prompt length in the first table is an estimate)

| What | US dollars (an upper bound) |
|---|---|
| Stage 1 | 0.9066622000000001 |
| Stage 1 format check (the gate: the first dev items, answered once) | 0.03509193 |
| Stage 1 with its format check and its reference evaluation | 1.0742072314 |
| One final evaluation | 0.1324531014 |
| One RL step | 0.16844618 |
| RL arm, all steps | 13.4756944 |
| RL arm, dev evaluations with their sampler saves | 0.593574246 |
| RL arm, dev evaluations with their sampler saves and state saves | 0.7735742459999999 |
| RL arm, total | 14.3817217474 |
| Control arm, all steps | 0 |
| Control arm, saves | 0 |
| Control arm, total | 0 |
| Everything metered, upper bound | 15.4559289788 |
| Everything metered plus the unmetered reserve | 15.9559289788 |
| Mean prompt tokens, an estimate: the first run's real-tokenizer figure scaled by the prompt length of this data | 353.154 |
| Tokens of the Call-1 slice, measured offline with the real tokenizer | 117861 |
| Items of the Call-1 slice, counted from C1's own slices | 400 |
| Fits its cap: stage1 | yes |
| Fits its cap: rl | yes |
| Fits its cap: control | yes |
| Fits its cap: total | yes |

## The caps

| Cap (US dollars, or a count) | Value |
|---|---|
| total | 17 |
| stage1_sft | 1.29 |
| rl_arm | 15.2 |
| control_arm | 0 |
| final_heldout_eval_each | 0.15 |
| unmetered_reserve | 0.5 |
| max_checkpoints | 200 |
| the arm caps and the unmetered reserve, added | 16.99 |
| the owner's cap for the supervised auditor and the reinforcement-learning run together | 89 |

## What the dry run prints, with the fake client

| What the dry run prints | US dollars, to four decimals as it prints them |
|---|---|
| Stage 1 | 0.883 |
| Stage 1 format check (the gate: the first dev items, answered once) | 0.0345 |
| Stage 1 with its format check and its reference evaluation | 1.0338 |
| One final evaluation | 0.1163 |
| One RL step | 0.1649 |
| RL arm, all steps | 13.1916 |
| RL arm, dev evaluations with their sampler saves | 0.4602 |
| RL arm, dev evaluations with their sampler saves and state saves | 0.6402 |
| RL arm, total | 13.9481 |
| Control arm, all steps | 0 |
| Control arm, saves | 0 |
| Control arm, total | 0 |
| Everything metered, upper bound | 14.9819 |
| Everything metered plus the unmetered reserve | 15.4819 |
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
| caps_usd.rl_arm | 18.5 -> 15.2 |
| caps_usd.total | 23.0 -> 17.0 |
| collapse.baseline_free_from_step | absent -> 20 |
| collapse.call1_ba_min | absent -> 0.875 |
| collapse.call1_ba_single_min | absent -> 0.865 |
| collapse.clear_abstain_max | absent -> 0.2 |
| collapse.consecutive_evals | absent -> 2 |
| collapse.dev_cm_max | absent -> 0.06 |
| collapse.kl_max | absent -> 0.25 |
| collapse.kl_rise | absent -> 0.08 |
| collapse.kl_rise_window | absent -> 10 |
| collapse.macro_drop | absent -> 0.03 |
| collapse.valid_min | absent -> 0.98 |
| data.fallback_seed | absent -> 3419677652 |
| data.pairs.dev | 120 -> 320 |
| data.pairs.heldout | 300 -> 360 |
| data.seed | 20261205 -> 1795003977 |
| data.unclear.dev | 60 -> 120 |
| data.unclear.heldout | 150 -> 120 |
| heldout_pin.items | 750 -> 840 |
| heldout_pin.sha256 | 22306bf307fa1c090eb3961540c2df0e2da048105739ffefcbd3d47105cacbfe -> e1014beb2bb87bd18041f7b395b8d6b16f9800993aad3b99e47e08615e37be32 |
| pilot.big_caps.rl_arm | absent -> 2.81 |
| pilot.big_caps.stage1_sft | absent -> 0.0 |
| pilot.big_caps.total | absent -> 3.07 |
| pilot.big_caps.unmetered_reserve | absent -> 0.25 |
| pilot.budget_usd | absent -> 6.85 |
| pilot.call1_ba_min | absent -> 0.885 |
| pilot.dev_cm_max | absent -> 0.03 |
| pilot.groups_kept_min | absent -> 22 |
| pilot.groups_probe | absent -> 32 |
| pilot.kl_coef_nudged | absent -> 0.08 |
| pilot.kl_hi | absent -> 0.06 |
| pilot.kl_lo | absent -> 0.01 |
| pilot.kl_nudge_above | absent -> 0.035 |
| pilot.lr_rl_big_batch_from | absent -> 2.5e-05 |
| pilot.lr_rl_grid | absent -> [1.5e-05, 3e-05] |
| pilot.lr_rl_max_exclusive | absent -> 5e-05 |
| pilot.lr_sft_max_exclusive | absent -> 0.0002 |
| pilot.min8_margin | absent -> 0.03 |
| pilot.prompts_big | absent -> 48 |
| pilot.prompts_small | absent -> 32 |
| pilot.rl_steps | absent -> 15 |
| pilot.run4_steps_big | absent -> 80 |
| pilot.run4_steps_small | absent -> 120 |
| pilot.seed_caps.rl_arm | absent -> 0.0 |
| pilot.seed_caps.stage1_sft | absent -> 1.09 |
| pilot.seed_caps.total | absent -> 1.35 |
| pilot.seed_caps.unmetered_reserve | absent -> 0.25 |
| pilot.small_caps.rl_arm | absent -> 2.09 |
| pilot.small_caps.stage1_sft | absent -> 0.0 |
| pilot.small_caps.total | absent -> 2.35 |
| pilot.small_caps.unmetered_reserve | absent -> 0.25 |
| pilot.tie_within | absent -> 0.005 |
| pilot.valid_json_min | absent -> 0.99 |
| reward.cal_scale | 0.35 -> 0.6 |
| reward.cal_tilt | 1.0 -> 2.0 |
| reward.trace_max_chars | absent -> 64 |
| train.dev_n | 150 -> 240 |
| train.dev_unclear_n | absent -> 48 |
| train.early_stop_min_delta | 0.01 -> 0.005 |
| train.lr_rl | 4e-06 -> 3e-05 |
| train.max_tokens | 100 -> 128 |
| train.no_stop_before_step | absent -> 48 |
| train.prompts_per_step | 32 -> 48 |
| train.rl_max_steps | 150 -> 80 |
| train.stage1_dev_ba_min | absent -> 0.6 |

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
| Stage 1 | 0.883 |
| Stage 1 format check (the gate: the first dev items, answered once) | 0.0345 |
| Stage 1 with its format check and its reference evaluation | 1.0338 |
| One final evaluation | 0.1163 |
| One RL step | 0.1649 |
| RL arm, all steps | 6.5958 |
| RL arm, dev evaluations with their sampler saves | 0.2557 |
| RL arm, dev evaluations with their sampler saves and state saves | 0.3557 |
| RL arm, total | 7.0678 |
| Control arm, all steps | 0 |
| Control arm, saves | 0 |
| Control arm, total | 0 |
| Everything metered, upper bound | 8.1016 |
| Everything metered plus the unmetered reserve | 8.6016 |
| Mean prompt tokens the estimate used (never less than the config's token_estimates.prompt) | 340 |
| Fits its cap: control | yes |
| Fits its cap: rl | yes |
| Fits its cap: stage1 | yes |
| Fits its cap: total | yes |
