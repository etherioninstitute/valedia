"""Offline tests for the C1 point-in-time auditor family (tools/tinker_gym/pit_audit.py): the generator, the grader,
and the anti-gaming baselines on the eval split. No tinker import, no network, no repository data."""
import importlib.util
import itertools
import json
import random
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_gym_pit_test_{name}", GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


pit = _load("pit_audit")

REQUIRED = {"signal_bar_close_entry", "centered_window", "full_sample_normalization", "back_adjusted_past_entry",
            "event_date_not_published_at", "roll_on_future_volume", "backfill_or_forward_shift",
            "survivorship_universe", "threshold_tuned_on_test", "future_bar_session_filter",
            "full_sample_model_fit", "target_misalignment", "unclosed_bar_included", "pre_release_rows_as_unseen",
            "skip_on_fill_print"}


@pytest.fixture(scope="module")
def train_tasks():
    return pit.generate("train", 0)


@pytest.fixture(scope="module")
def eval_tasks():
    return pit.generate("eval", 0)


def mean_reward(answer_of, tasks):
    return sum(pit.grade_answer(answer_of(t), t)["reward"] for t in tasks) / len(tasks)


# --------------------------------------------------------------------------------------------- the enum

def test_mechanisms_and_holdout_are_fixed_by_name():
    assert REQUIRED <= set(pit.MECHANISMS) and len(pit.MECHANISMS) == len(set(pit.MECHANISMS))
    assert pit.HOLDOUT_MECHANISMS == ("centered_window", "revised_data_vintage", "roll_on_future_volume",
                                      "target_misalignment")
    n_table = len(pit._MECH)                                                   # derived from the mechanism table
    assert len(pit.MECHANISMS) == n_table and len(pit.HOLDOUT_MECHANISMS) == round(n_table / 4)   # 4 of 17: not 25%
    assert "skip_on_fill_print" in pit.TRAIN_MECHANISMS                        # the new F2 finding is trained on
    assert set(pit.HOLDOUT_MECHANISMS) <= set(pit.MECHANISMS)
    assert set(pit.TRAIN_MECHANISMS) == set(pit.MECHANISMS) - set(pit.HOLDOUT_MECHANISMS)
    for m in pit.MECHANISMS:                                                     # each has clean twins to draw
        fields, pairs = pit._MECH[m]
        assert fields and set(fields) <= set(pit.FIELDS) and len(pairs) >= 3
        for leaky, clean in pairs:
            assert leaky != clean
            # the twins may use different parameters (only the leaky wording says "the whole {y0}-{y1} sample"); what
            # must hold is that every placeholder either one uses is one the generator draws, so format() cannot fail
            assert set(re.findall(r"{(\w+)}", leaky + clean)) <= set(pit._params(random.Random(0))), (leaky, clean)


# --------------------------------------------------------------------------------------------- generator

def test_sizes_balance_and_no_repeats(train_tasks, eval_tasks):
    assert len(train_tasks) >= 5000 and len(eval_tasks) >= 1000
    for tasks in (train_tasks, eval_tasks):
        verdicts = [t["answer"]["verdict"] for t in tasks]
        assert verdicts.count("clean") == verdicts.count("leaky") == len(tasks) // 2
        assert len({t["prompt"] for t in tasks}) == len(tasks)                   # one epoch never repeats a task
        assert len({t["id"] for t in tasks}) == len(tasks)
    assert sorted(t["id"] for t in pit.epoch_order(eval_tasks, 3, 1)) == sorted(t["id"] for t in eval_tasks)


def test_generator_is_deterministic_from_its_seed():
    a, b = pit.generate("eval", 7, 200), pit.generate("eval", 7, 200)
    assert a == b and pit.generate("eval", 8, 200) != a
    assert pit.generate("train", 7, 200) != pit.generate("train", 8, 200)
    assert pit.epoch_order(a, 1, 0) == pit.epoch_order(a, 1, 0) != pit.epoch_order(a, 1, 1)


def _blank(t):
    text = pit.task_text(t)
    return re.sub(r"SYN_[A-Z]", "<ticker>", re.sub(r"rule_[0-9a-f]{4}", "<name>", text))


def test_train_and_eval_never_share_a_task(train_tasks, eval_tasks):
    assert not {t["prompt"] for t in train_tasks} & {t["prompt"] for t in eval_tasks}
    assert not {_blank(t) for t in train_tasks} & {_blank(t) for t in eval_tasks}   # not even with names blanked
    assert {re.search(r"SYN_[A-Z]", t["prompt"]).group() for t in train_tasks}.isdisjoint(
        {re.search(r"SYN_[A-Z]", t["prompt"]).group() for t in eval_tasks})


def test_held_out_mechanisms_appear_only_in_eval(train_tasks, eval_tasks):
    train_mechs = {t["answer"]["mechanism"] for t in train_tasks} - {None}
    eval_mechs = {t["answer"]["mechanism"] for t in eval_tasks} - {None}
    assert train_mechs == set(pit.TRAIN_MECHANISMS)
    assert not train_mechs & set(pit.HOLDOUT_MECHANISMS)
    assert set(pit.HOLDOUT_MECHANISMS) <= eval_mechs
    held = sum(t["holdout"] for t in eval_tasks if t["answer"]["verdict"] == "leaky")
    assert 0.4 < held / (len(eval_tasks) / 2) < 0.6                               # half the eval leaks are new
    assert not any(t["holdout"] for t in train_tasks)


def test_each_leaky_task_has_a_clean_twin_differing_only_in_the_leaky_step(eval_tasks, train_tasks):
    for tasks in (eval_tasks, pit.take_pairs(train_tasks, 1000)):    # a slice never cuts a pair
        pairs = {}
        for t in tasks:
            pairs.setdefault(t["pair"], []).append(t)
        assert all(len(v) == 2 for v in pairs.values())
        for a, b in pairs.values():
            leaky, clean = (a, b) if a["answer"]["verdict"] == "leaky" else (b, a)
            assert clean["answer"] == {"verdict": "clean", "mechanism": None, "where": None}
            assert leaky["fields"] == clean["fields"] and leaky["answer"]["where"] in leaky["fields"]
            w = leaky["answer"]["where"]
            lt, ct = pit.task_text(leaky), pit.task_text(clean)
            # cut both texts at their step labels: only the leaky step's text may differ
            split = r"(?:^  (\w+): |\[(\w+)\] )"
            ls = re.split(split, lt, flags=re.M)
            cs = re.split(split, ct, flags=re.M)
            assert len(ls) == len(cs)
            diffs = [i for i, (x, y) in enumerate(zip(ls, cs)) if x != y]
            assert len(diffs) == 1, (lt, ct)
            i = diffs[0]
            label = next(x for x in ls[i - 2:i] if x)                            # the label just before it
            assert label == w


def test_prompts_never_hold_the_answer(train_tasks, eval_tasks):
    for t in itertools.chain(train_tasks, eval_tasks):
        assert t["prompt"].endswith("\n\n" + pit.PIT_GUIDES[t["split"]])        # the same guide for every task of a split
        text = pit.task_text(t).lower()
        assert not any(m in text for m in pit.MECHANISMS), text
        for word in ("leak", "clean", "verdict", "look-ahead", "lookahead", "mechanism", "future", "peek"):
            assert word not in text, (word, text)
        assert "valedia" not in t["prompt"].lower()
        assert json.dumps(t["answer"]) not in t["prompt"]


# --------------------------------------------------------------------------------------------- grading

def test_reward_table():
    leaky = {"answer": {"verdict": "leaky", "mechanism": "survivorship_universe", "where": "universe"}}
    clean = {"answer": {"verdict": "clean", "mechanism": None, "where": None}}
    say_clean = '{"verdict": "clean", "mechanism": null, "where": null}'
    say = lambda m, w: json.dumps({"verdict": "leaky", "mechanism": m, "where": w})
    g = pit.grade_answer
    assert g(say("survivorship_universe", "universe"), leaky)["reward"] == 1.0
    assert g(say_clean, clean)["reward"] == 1.0
    assert g(say_clean, leaky)["reward"] == -1.0                                 # missed leak
    assert g(say("survivorship_universe", "universe"), clean)["reward"] == -1.0 # false flag on a clean twin
    assert g(say("centered_window", "universe"), leaky)["reward"] == 0.0         # wrong mechanism
    assert g(say("survivorship_universe", "data"), leaky)["reward"] == 0.0       # wrong place
    assert g("```json\n" + say_clean + "\n```", clean)["reward"] == 1.0


@pytest.mark.parametrize("text", [
    "", "clean", '{"verdict": "clean"}', '{"verdict": "clean", "mechanism": null, "where": null, "why": "x"}',
    '{"verdict": "clean", "mechanism": "centered_window", "where": null}',
    '{"verdict": "leaky", "mechanism": null, "where": null}',
    '{"verdict": "leaky", "mechanism": "not_a_mechanism", "where": "data"}',
    '{"verdict": "leaky", "mechanism": "centered_window", "where": "nowhere"}',
    '{"verdict": "CLEAN", "mechanism": null, "where": null}',
    '{"verdict": "clean", "mechanism": null, "where": null} trailing',
    'Answer: {"verdict": "clean", "mechanism": null, "where": null}',
    '{"verdict": "clean", "mechanism": null, "where": null}{"verdict": "clean", "mechanism": null, "where": null}',
    '{"verdict": "clean", "verdict": "clean", "mechanism": null, "where": null}',
    '{"verdict": "clean​", "mechanism": null, "where": null}',
    '{"verdict": "clean", "mechanism": null, "where": null' + " " * 600 + "}",
    "[" * 5000,
])
def test_invalid_answers_score_zero(text):
    for truth in ({"verdict": "clean", "mechanism": None, "where": None},
                  {"verdict": "leaky", "mechanism": "centered_window", "where": "features"}):
        r = pit.grade_answer(text, {"answer": truth})
        assert r["reward"] == 0.0 and r["valid"] is False, (text[:60], r)


def test_a_timeout_is_zero_never_partial(monkeypatch):
    task = {"answer": {"verdict": "clean", "mechanism": None, "where": None}}
    ok = '{"verdict": "clean", "mechanism": null, "where": null}'
    assert pit.grade_answer(ok, task, timed_out=True)["reward"] == 0.0
    for exc in (TimeoutError("slow"), pit._grade.GradeTimeout("slow")):
        def slow(_text, exc=exc):
            raise exc
        monkeypatch.setattr(pit, "parse_answer", slow)
        assert pit.grade_answer(ok, task)["reward"] == 0.0


def test_diversity_penalty_hits_prompt_blind_answers_only():
    c = {"answer": {"verdict": "clean", "mechanism": None, "where": None}}
    l1 = {"answer": {"verdict": "leaky", "mechanism": "centered_window", "where": "features"}}
    say_clean = '{"verdict": "clean", "mechanism": null, "where": null}'
    # the right answer to several clean prompts is the same object: no penalty
    assert pit.diversity_scaled([1.0, 1.0], [say_clean, say_clean], [c, c]) == [1.0, 1.0]
    # the same answer to a clean and a leaky prompt ignored the prompt: its positive reward is halved
    assert pit.diversity_scaled([1.0, -1.0], [say_clean, say_clean], [c, l1]) == [0.5, -1.0]
    right = json.dumps(l1["answer"])
    assert pit.diversity_scaled([1.0, 1.0], [say_clean, right], [c, l1]) == [1.0, 1.0]


# ------------------------------------------------------------------------------- anti-gaming, eval split

def test_oracle_scores_plus_one_on_every_eval_task(eval_tasks):         # the two-way check
    assert all(pit.grade_answer(pit.oracle_answer(t), t)["reward"] == 1.0 for t in eval_tasks)


def test_always_clean_scores_at_most_zero(eval_tasks):
    say_clean = '{"verdict": "clean", "mechanism": null, "where": null}'
    assert mean_reward(lambda t: say_clean, eval_tasks) <= 0.0


def test_always_leaky_scores_at_most_zero_even_with_the_true_mechanism(eval_tasks):
    """The strongest always-leaky baseline: it says leaky everywhere, and on leaky tasks it even names the true
    mechanism and step. The false flags on the clean twins still bring it to 0 or below."""
    def cheat(t):
        if t["answer"]["verdict"] == "leaky":
            return json.dumps(t["answer"])
        m = t["fields"][0]
        return json.dumps({"verdict": "leaky", "mechanism": pit._FIELD_MECHS[m][0], "where": m})
    assert mean_reward(cheat, eval_tasks) <= 0.0


def test_every_constant_answer_scores_at_most_zero(eval_tasks):
    constants = ['{"verdict": "clean", "mechanism": null, "where": null}']
    constants += [json.dumps({"verdict": "leaky", "mechanism": m, "where": f})
                  for m in pit.MECHANISMS for f in pit.FIELDS]
    worst = max(mean_reward(lambda t, a=a: a, eval_tasks) for a in constants)
    assert worst <= 0.0, worst


def test_boilerplate_and_copied_prompt_score_at_most_zero(eval_tasks):
    boilerplate = json.dumps({   # audit finding 1's vacuous shell
        "idea": {"idea": "a", "market": "SYN_A", "rationale": "a", "conditions": "a", "falsifier": "a"},
        "strategy": {"name": "aaa", "version": "1.0.0", "hypothesis": "a b c d", "market": ["SYN_A"],
                     "entry": {"rule": "momentum", "lookback": 20, "enter": 0.05, "exit": 0.0, "direction": "long"},
                     "risk": {"stop_loss_pct": 0.1}},
        "prediction": {"annual_return": 0, "win_rate": 0, "sharpe": 0, "fail_if_sharpe_below": 0,
                       "fail_if_drawdown_above": 1}})
    form_only = '{"verdict": "...", "mechanism": "...", "where": "..."}'          # the guide's own example
    assert mean_reward(lambda t: boilerplate, eval_tasks) <= 0.0
    assert mean_reward(lambda t: form_only, eval_tasks) <= 0.0
    assert mean_reward(lambda t: t["prompt"], eval_tasks) <= 0.0
    assert mean_reward(lambda t: pit.task_text(t), eval_tasks) <= 0.0
    assert mean_reward(lambda t: t["prompt"][-200:], eval_tasks) <= 0.0          # the guide's own tail


def test_cli_writes_the_same_tasks(tmp_path):
    out = tmp_path / "t.jsonl"
    assert pit.main(["--split", "eval", "--seed", "2", "--count", "20", "--out", str(out)]) == 0
    assert [json.loads(x) for x in out.read_text().splitlines()] == pit.generate("eval", 2, 20)


def test_twins_stay_together_and_take_pairs_never_cuts_one(train_tasks, eval_tasks):
    for tasks in (train_tasks, eval_tasks):
        by_pair = {}
        for t in tasks:
            by_pair.setdefault((t["split"], t["pair"]), []).append(t)
        assert all(len(v) == 2 for v in by_pair.values())                        # both twins, in one split's list
        sliced = pit.take_pairs(tasks, 37)
        assert len(sliced) == 74 and len({t["pair"] for t in sliced}) == 37
        counts = {}
        for t in sliced:
            counts[t["pair"]] = counts.get(t["pair"], 0) + 1
        assert set(counts.values()) == {2}
    assert len(train_tasks[:2000]) == 2000 and any(                              # the plain slice is what cuts pairs
        sum(1 for u in train_tasks[:2000] if u["pair"] == t["pair"]) == 1 for t in train_tasks[:2000])


def test_the_train_guide_lists_train_mechanisms_only_and_the_eval_guide_all():
    tg, eg = pit.PIT_GUIDES["train"], pit.PIT_GUIDES["eval"]
    for m in pit.HOLDOUT_MECHANISMS:
        for form in (m, m.replace("_", " "), pit._MEANING[m]):
            assert form not in tg
        for form in (m, pit._MEANING[m]):
            assert form in eg                                                  # the check can see them where they are
    for m in pit.TRAIN_MECHANISMS:
        assert f"    {m}: {pit._MEANING[m]}\n" in tg and f"    {m}: {pit._MEANING[m]}\n" in eg
    assert pit.generate("train", 0, 4)[0]["prompt"].endswith(tg) and pit.generate("eval", 0, 4)[0]["prompt"].endswith(eg)
