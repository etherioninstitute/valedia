# Plan: reinforcement learning for the look-ahead auditor

This run asks one question: does reinforcement learning on the calibrated, abstaining reward make the supervised look-ahead auditor better than a weighted cross-entropy control, trained on the same prompts, when both are judged once on the locked held-out set?

The money is booked once, before anything is paid: the run reserves {{USD.total}} US dollars on the spend ledger, inside the owner's {{USD.owner_cap}} US dollar cap for the supervised auditor and the reinforcement-learning run together, and the arm caps plus the unmetered reserve add up to less than that booking.

The behaviour rules of the trainer (what it refuses, how a cost cap ends a run, what each exit code means) are written as tests in {{TEXT.test_file}}. The tables below are rendered by that file from the code, the config and the generated data, and it fails when the plan on disk differs from what it renders; the only figures it holds by hand are two inputs of the first table: the mean prompt length, an estimate (the first run's real-tokenizer figure scaled by how much longer this data's prompts are, which that file recomputes), and the token count of the held-out slice of the supervised auditor's first call, which only the real tokenizer gives. The run itself measures both with the real tokenizer before it books anything.

## What the run costs (the mean prompt length in the first table is an estimate)

{{TABLE.estimate}}

## The caps

{{TABLE.caps}}

## What the dry run prints, with the fake client

{{TABLE.dry_run}}

## What changed since run two

Run two's held-out set was seen in the analysis, so this run has a new locked held-out set of leak families and UNCLEAR kinds that no split shares, hash-pinned before any model sees it; run two's set is kept byte for byte as a comparison that is never trained on, never a dev set and never a gate. The dev set withholds families from the train set (it is leave-family-out) and chooses the best checkpoint. The six gates are unchanged byte for byte. The first stage has a gate of its own: after it the first {{GATE.n}} dev items are answered once, and a valid rate under {{GATE.floor}} stops the run before the reference evaluation and before any RL step is paid for. Each change of the config is a row of the table (the config path, the old value and the new one).

{{TABLE.changes}}

## What abstaining on a clear item costs

An item that is clearly a leak or clearly clean should not be answered with ABSTAIN. The table gives the expected reward, through the grader and calibration included, of each answer when the belief that the item leaks is fifty-fifty: abstaining is worse than either verdict and worse than a random one.

{{TABLE.abstain}}

## The dry run at more steps

The same dry run with {{STEPS.more}} RL steps, a control arm long enough to see as many prompts and the RL cap and the total raised to what that needs (the owner sets the real cap).

{{TABLE.dry_run_more}}
