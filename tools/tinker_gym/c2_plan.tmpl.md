# Plan: reinforcement learning for the look-ahead auditor

This run asks one question: does reinforcement learning on the calibrated, abstaining reward, with a short causal trace written before the verdict, make the supervised look-ahead auditor better when it is judged once on a locked held-out set that no split shares? There is one arm; the weighted cross-entropy control of the earlier runs is dropped, and the design changes of the config say why.

The money is booked once, before anything is paid: the run reserves {{USD.total}} US dollars on the spend ledger, inside the owner's {{USD.owner_cap}} US dollar cap for the supervised auditor and the reinforcement-learning run together, and the arm caps plus the unmetered reserve add up to less than that booking.

The behaviour rules of the trainer (what it refuses, how a cost cap ends a run, what each exit code means) are written as tests in {{TEXT.test_file}}. The tables below are rendered by that file from the code, the config and the generated data, and it fails when the plan on disk differs from what it renders; the only figures it holds by hand are two inputs of the first table: the mean prompt length, an estimate (the first run's real-tokenizer figure scaled by how much longer this data's prompts are, which that file recomputes), and the token count of the held-out slice of the supervised auditor's first call, which only the real tokenizer gives. The run itself measures both with the real tokenizer before it books anything.

## What the run costs (the mean prompt length in the first table is an estimate)

{{TABLE.estimate}}

## The caps

{{TABLE.caps}}

## What the dry run prints, with the fake client

{{TABLE.dry_run}}

## What changed since run three

Run three's held-out set was seen in the analysis, so this run has a new locked held-out set of leak families and UNCLEAR kinds that no split shares, hash-pinned before any model sees it, and no mechanism of it is in a train or dev item or in anything the generator reads; run three's held-out families are spent and serve as dev families, run three's dev families are train families, and run two's set is kept byte for byte as a comparison that is never trained on, never a dev set and never a gate. The dev set withholds families from the train set (it is leave-family-out) and chooses the best checkpoint in the order the config records. The six gates are unchanged byte for byte. An answer is a short causal trace, the evidence, p_leak and then the verdict, in that order; the factored advantage credits the verdict on every token of the answer and the calibration of p_leak on the digits of p_leak only, and the priors the first stage teaches for p_leak are disjoint by verdict. A collapse watch stops the arm and rolls it back to the best checkpoint that met every condition, else to the first stage. The first stage has a gate of its own: after it the first {{GATE.n}} dev items are answered once, and a valid rate under {{GATE.floor}} stops the run before the reference evaluation and before any RL step is paid for; the dev slice is then answered once more, and a macro balanced accuracy under {{GATE.composition_floor}} stops it too, before RL money is spent. A run that this gate stops ends with exit code {{EXIT.gate_stop}}: the first stage is paid and booked, the reserve and close lines are written and nothing more is spent (exit code {{EXIT.partial}} or {{EXIT.error}} when the close line's backup, pin or write then fails); exit code {{EXIT.refused}} is kept for a refusal before anything is booked. The new held-out set's ids carry a prefix of their own, so none is an id of run two's set, no code (comments aside) and no pair expression (comments, variables, numbers and strings masked, a leading `return` or `<name> =` and a `window=` keyword dropped) is in two splits, and the UNCLEAR items of the dev and held-out sets are built by templates that no train kind uses, with decidable items that define, in plain view, the kinds of name an UNCLEAR item leaves undefined. The UNCLEAR items of the helper, setting, config-object and function kinds are built from the body of a decidable item of the same split that reads a name defined in view, with the definition of that name left out (their block defines other names of the same kind, as many as the decidable item's block does); the two events kinds of the train set are not. The tests check a named set of surface features of the train, dev and held-out items (among them the number of distinct names and of definitions of each kind), singly and in pairs, and a logistic regression fit on the train items on the features without those counts, against both abstention gates, and the train items for any feature that is mostly UNCLEAR. Every answer the run teaches is checked against the answer budget of {{TRAIN.max_tokens}} tokens in the run's own tokens, end token included, before anything is booked. Each change of the config is a row of the table (the config path, the old value and the new one).

{{TABLE.changes}}

A pre-pilot amendment (the Carbon ruling on the seed stop, option C, of the ninth of December): the seed's valid-JSON floor stays as it is but is judged on at least pilot.valid_json_probe_n dev answers of the seed's own sampler, from a separate free run (--mode seed-probe) that loads no held-out item; on the sixty answers of the format check the floor could only be met by every answer.

## What abstaining on a clear item costs

An item that is clearly a leak or clearly clean should not be answered with ABSTAIN. The table gives the expected reward, through the grader and calibration included, of each answer when the belief that the item leaks is fifty-fifty: abstaining is worse than a leak verdict and worse than a random verdict, and a fifty-fifty pass verdict is worse than abstaining, because a missed leak costs the most.

{{TABLE.abstain}}

## The dry run at fewer steps

The same dry run with {{STEPS.fewer}} RL steps, under the committed caps. It is shown for comparison: it fits them with room to spare. The run this plan describes has {{STEPS.committed}} RL steps (the first dry run above), and its figures fit the committed caps too.

{{TABLE.dry_run_fewer}}
