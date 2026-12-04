# Plan: reinforcement learning for the look-ahead auditor

This run asks one question: does reinforcement learning on the calibrated, abstaining reward make the supervised look-ahead auditor better than a weighted cross-entropy control, trained on the same prompts, when both are judged once on the locked held-out set?

The money is booked once, before anything is paid: the run reserves {{USD.total}} US dollars on the spend ledger, inside the owner's {{USD.owner_cap}} US dollar cap for the supervised auditor and the reinforcement-learning run together, and the arm caps plus the unmetered reserve add up to less than that booking.

The behaviour rules of the trainer (what it refuses, how a cost cap ends a run, what each exit code means) are written as tests in {{TEXT.test_file}}. The three tables below are rendered by that file from the code, the config and the generated data, and it fails when the plan on disk differs from what it renders; the only figures it holds by hand are two inputs of the first table: the mean prompt length, an estimate (the first run's real-tokenizer figure scaled by how much longer this data's prompts are, which that file recomputes), and the token count of the held-out slice of the supervised auditor's first call, which only the real tokenizer gives. The run itself measures both with the real tokenizer before it books anything.

## What the run costs (the mean prompt length in the first table is an estimate)

{{TABLE.estimate}}

## The caps

{{TABLE.caps}}

## What the dry run prints, with the fake client

{{TABLE.dry_run}}
