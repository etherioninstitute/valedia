# Plan: reinforcement learning for the look-ahead auditor

This run asks one question: does reinforcement learning on the calibrated, abstaining reward make the supervised look-ahead auditor better than a weighted cross-entropy control, trained on the same prompts, when both are judged once on the locked held-out set?

The money is booked once, before anything is paid: the run reserves 19.5 US dollars on the spend ledger, inside the owner's 45 US dollar cap for the supervised auditor and the reinforcement-learning run together, and the arm caps plus the unmetered reserve add up to less than that booking.

The behaviour rules of the trainer (what it refuses, how a cost cap ends a run, what each exit code means) are written as tests in tests/tools/test_tinker_gym_c2.py. The three tables below are rendered by that file from the code, the config and the generated data, and it fails when the plan on disk differs from what it renders; the only figures it holds by hand are two inputs of the first table: the mean prompt length, an estimate (the first run's real-tokenizer figure scaled by how much longer this data's prompts are, which that file recomputes), and the token count of the held-out slice of the supervised auditor's first call, which only the real tokenizer gives. The run itself measures both with the real tokenizer before it books anything.

## What the run costs (the mean prompt length in the first table is an estimate)

| What | US dollars (an upper bound) |
|---|---|
| Stage 1 | 0.23917809999999998 |
| Stage 1 with its reference evaluation | 0.34544313699999996 |
| One final evaluation | 0.10626503699999998 |
| One RL step | 0.10449224 |
| RL arm, all steps | 12.5390688 |
| RL arm, dev evaluations with their sampler saves | 0.448706765 |
| RL arm, dev evaluations with their sampler saves and state saves | 0.7087067650000001 |
| RL arm, total | 13.354040602000001 |
| Control arm, all steps | 1.26523584 |
| Control arm, saves | 0.04 |
| Control arm, total | 1.411500877 |
| Everything metered, upper bound | 15.110984616000001 |
| Everything metered plus the unmetered reserve | 15.610984616000001 |
| Mean prompt tokens, an estimate: the first run's real-tokenizer figure scaled by the prompt length of this data | 311.818 |
| Tokens of the Call-1 slice, measured offline with the real tokenizer | 117861 |
| Items of the Call-1 slice, counted from C1's own slices | 400 |
| Fits its cap: stage1 | yes |
| Fits its cap: rl | yes |
| Fits its cap: control | yes |
| Fits its cap: total | yes |

## The caps

| Cap (US dollars, or a count) | Value |
|---|---|
| total | 19.5 |
| stage1_sft | 0.8 |
| rl_arm | 15.5 |
| control_arm | 2.2 |
| final_heldout_eval_each | 0.15 |
| unmetered_reserve | 0.5 |
| max_checkpoints | 200 |
| the arm caps and the unmetered reserve, added | 19 |
| the owner's cap for the supervised auditor and the reinforcement-learning run together | 45 |

## What the dry run prints, with the fake client

| What the dry run prints | US dollars, to four decimals as it prints them |
|---|---|
| Stage 1 | 0.2519 |
| Stage 1 with its reference evaluation | 0.3472 |
| One final evaluation | 0.0953 |
| One RL step | 0.1096 |
| RL arm, all steps | 13.1478 |
| RL arm, dev evaluations with their sampler saves | 0.457 |
| RL arm, dev evaluations with their sampler saves and state saves | 0.7169 |
| RL arm, total | 13.9601 |
| Control arm, all steps | 1.3464 |
| Control arm, saves | 0.04 |
| Control arm, total | 1.4817 |
| Everything metered, upper bound | 15.789 |
| Everything metered plus the unmetered reserve | 16.289 |
| Mean prompt tokens the estimate used (never less than the config's token_estimates.prompt) | 340 |
| Fits its cap: control | yes |
| Fits its cap: rl | yes |
| Fits its cap: stage1 | yes |
| Fits its cap: total | yes |
