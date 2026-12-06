# Plan: reinforcement learning for the look-ahead auditor

This run asks one question: does reinforcement learning on the calibrated, abstaining reward make the supervised look-ahead auditor better than a weighted cross-entropy control, trained on the same prompts, when both are judged once on the locked held-out set?

The money is booked once, before anything is paid: the run reserves 23 US dollars on the spend ledger, inside the owner's 68 US dollar cap for the supervised auditor and the reinforcement-learning run together, and the arm caps plus the unmetered reserve add up to less than that booking.

The behaviour rules of the trainer (what it refuses, how a cost cap ends a run, what each exit code means) are written as tests in tests/tools/test_tinker_gym_c2.py. The tables below are rendered by that file from the code, the config and the generated data, and it fails when the plan on disk differs from what it renders; the only figures it holds by hand are two inputs of the first table: the mean prompt length, an estimate (the first run's real-tokenizer figure scaled by how much longer this data's prompts are, which that file recomputes), and the token count of the held-out slice of the supervised auditor's first call, which only the real tokenizer gives. The run itself measures both with the real tokenizer before it books anything.

## What the run costs (the mean prompt length in the first table is an estimate)

| What | US dollars (an upper bound) |
|---|---|
| Stage 1 | 0.923629 |
| Stage 1 format check (the gate: the first dev items, answered once) | 0.006263219999999999 |
| Stage 1 with its format check and its reference evaluation | 1.0402371000000001 |
| One final evaluation | 0.11034487999999999 |
| One RL step | 0.1136294 |
| RL arm, all steps | 17.04441 |
| RL arm, dev evaluations with their sampler saves | 0.5705288 |
| RL arm, dev evaluations with their sampler saves and state saves | 0.8905288 |
| RL arm, total | 18.045283679999997 |
| Control arm, all steps | 1.764288 |
| Control arm, saves | 0.04 |
| Control arm, total | 1.91463288 |
| Everything metered, upper bound | 21.000153659999995 |
| Everything metered plus the unmetered reserve | 21.500153659999995 |
| Mean prompt tokens, an estimate: the first run's real-tokenizer figure scaled by the prompt length of this data | 362.58 |
| Tokens of the Call-1 slice, measured offline with the real tokenizer | 117861 |
| Items of the Call-1 slice, counted from C1's own slices | 400 |
| Fits its cap: stage1 | yes |
| Fits its cap: rl | yes |
| Fits its cap: control | yes |
| Fits its cap: total | yes |

## The caps

| Cap (US dollars, or a count) | Value |
|---|---|
| total | 23 |
| stage1_sft | 1.29 |
| rl_arm | 18.5 |
| control_arm | 2.7 |
| final_heldout_eval_each | 0.15 |
| unmetered_reserve | 0.5 |
| max_checkpoints | 200 |
| the arm caps and the unmetered reserve, added | 22.990000000000002 |
| the owner's cap for the supervised auditor and the reinforcement-learning run together | 68 |

## What the dry run prints, with the fake client

| What the dry run prints | US dollars, to four decimals as it prints them |
|---|---|
| Stage 1 | 0.883 |
| Stage 1 format check (the gate: the first dev items, answered once) | 0.0061 |
| Stage 1 with its format check and its reference evaluation | 0.9824 |
| One final evaluation | 0.0933 |
| One RL step | 0.1096 |
| RL arm, all steps | 16.4348 |
| RL arm, dev evaluations with their sampler saves | 0.5624 |
| RL arm, dev evaluations with their sampler saves and state saves | 0.8824 |
| RL arm, total | 17.4105 |
| Control arm, all steps | 1.683 |
| Control arm, saves | 0.04 |
| Control arm, total | 1.8163 |
| Everything metered, upper bound | 20.2092 |
| Everything metered plus the unmetered reserve | 20.7092 |
| Mean prompt tokens the estimate used (never less than the config's token_estimates.prompt) | 340 |
| Fits its cap: control | yes |
| Fits its cap: rl | yes |
| Fits its cap: stage1 | yes |
| Fits its cap: total | yes |

## What changed since run two

Run two's held-out set was seen in the analysis, so this run has a new locked held-out set of leak families and UNCLEAR kinds that no split shares, hash-pinned before any model sees it; run two's set is kept byte for byte as a comparison that is never trained on, never a dev set and never a gate. The dev set withholds families from the train set (it is leave-family-out) and chooses the best checkpoint. The six gates are unchanged byte for byte. The first stage has a gate of its own: after it the first 60 dev items are answered once, and a valid rate under 0.95 stops the run before the reference evaluation and before any RL step is paid for. A run that this gate stops ends with exit code 5: the first stage is paid and booked, the reserve and close lines are written and nothing more is spent (exit code 4 or 1 when the close line's backup, pin or write then fails); exit code 2 is kept for a refusal before anything is booked. The new held-out set's ids carry a prefix of their own, so none is an id of run two's set, no code (comments aside) and no pair expression (comments, variables, numbers and strings masked, a leading `return` or `<name> =` and a `window=` keyword dropped) is in two splits, and the UNCLEAR items of the dev and held-out sets are built by templates that no train kind uses, with decidable items that define, in plain view, the kinds of name an UNCLEAR item leaves undefined. The UNCLEAR items of the helper, setting, config-object and function kinds are built from the body of a decidable item of the same split that reads a name defined in view, with the definition of that name left out (their block defines other names of the same kind, as many as the decidable item's block does); the two events kinds of the train set are not. The tests check a named set of surface features of the train, dev and held-out items (among them the number of distinct names and of definitions of each kind), singly and in pairs, and a logistic regression fit on the train items on the features without those counts, against both abstention gates, and the train items for any feature that is mostly UNCLEAR. Every answer the run teaches is checked against the answer budget of 100 tokens in the run's own tokens, end token included, before anything is booked. Each change of the config is a row of the table (the config path, the old value and the new one).

| Config path | From -> to |
|---|---|
| reward.abstain_clear | -0.3 -> -0.8 |
| data.seed | 20261204 -> 20261205 |
| data.frozen_run2_seed | absent -> 20261204 |
| data.pairs.train | 600 -> 1500 |
| data.pairs.dev | 150 -> 120 |
| data.unclear.train | 300 -> 400 |
| data.unclear.dev | 75 -> 60 |
| train.lr_sft | 1e-05 -> 3e-05 |
| train.sft_examples | 600 -> 2400 |
| train.stage1_gate_n | absent -> 60 |
| train.stage1_min_valid_rate | absent -> 0.95 |
| caps_usd.stage1_sft | 0.8 -> 1.29 |
| train.rl_max_steps | 120 -> 150 |
| control.steps | 160 -> 200 |
| caps_usd.rl_arm | 15.5 -> 18.5 |
| caps_usd.control_arm | 2.2 -> 2.7 |
| caps_usd.total | 19.5 -> 23.0 |
| heldout_pin.sha256 | fcb9a21e1360af83eb3500c65436405fc639dd1533a314a01b3eaf74bddb59a7 -> 22306bf307fa1c090eb3961540c2df0e2da048105739ffefcbd3d47105cacbfe |

## What abstaining on a clear item costs

An item that is clearly a leak or clearly clean should not be answered with ABSTAIN. The table gives the expected reward, through the grader and calibration included, of each answer when the belief that the item leaks is fifty-fifty: abstaining is worse than either verdict and worse than a random one.

| Answer to a clear item at a fifty-fifty belief | Expected reward |
|---|---|
| FAIL_LEAK | 0.38609773020602867 |
| PASS | -0.6139022697939712 |
| ABSTAIN | -0.8 |
| a random verdict | -0.11390226979397128 |

## The dry run at fewer steps

The same dry run with 120 RL steps and a control arm of 160 steps, the shape of the run before this one, under the committed caps. It is shown for comparison: it fits them with room to spare. The run this plan describes has 150 RL steps and a control arm of 200 steps (the first dry run above), and its figures fit the committed caps too.

| What the dry run prints | US dollars, to four decimals as it prints them |
|---|---|
| Stage 1 | 0.883 |
| Stage 1 format check (the gate: the first dev items, answered once) | 0.0061 |
| Stage 1 with its format check and its reference evaluation | 0.9824 |
| One final evaluation | 0.0933 |
| One RL step | 0.1096 |
| RL arm, all steps | 13.1478 |
| RL arm, dev evaluations with their sampler saves | 0.457 |
| RL arm, dev evaluations with their sampler saves and state saves | 0.7169 |
| RL arm, total | 13.9581 |
| Control arm, all steps | 1.3464 |
| Control arm, saves | 0.04 |
| Control arm, total | 1.4797 |
| Everything metered, upper bound | 16.4202 |
| Everything metered plus the unmetered reserve | 16.9202 |
| Mean prompt tokens the estimate used (never less than the config's token_estimates.prompt) | 340 |
| Fits its cap: control | yes |
| Fits its cap: rl | yes |
| Fits its cap: stage1 | yes |
| Fits its cap: total | yes |
