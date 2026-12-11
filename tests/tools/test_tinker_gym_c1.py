"""Offline tests for the C1 hardening of the gym's C0 grader (tools/tinker_gym/grade.py, train.py, gen_tasks.py).

Each test here pins one fix from the adversarial audit of commit 522890d (findings 1-3 and 6-12): it fails on that
commit's behaviour and passes now. No tinker import, no network. The snapshot is built under the test's temp folder."""
import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_gym_c1_test_{name}", GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


gen_tasks, snapshot, grade, train = (_load(n) for n in ("gen_tasks", "snapshot", "grade", "train"))

TASK = {"market": "SYN_A", "rule": "ma_cross", "params": {"fast": 20, "slow": 100}, "direction": "long",
        "stop_loss_pct": 0.1}
GOOD = {
    "idea": {"idea": "A 20-day versus 100-day moving-average cross on SYN_A follows slow trends.",
             "market": "SYN_A", "rationale": "Made-up trends persist for weeks.",
             "conditions": "Works while the series trends for more than a month.",
             "falsifier": "A Sharpe below 0.2 over the test windows would show the cross adds nothing."},
    "strategy": {"name": "syn_a_ma_cross", "version": "1.0.0",
                 "hypothesis": "A fast average above a slow one marks an up-trend", "market": ["SYN_A"],
                 "entry": {"rule": "ma_cross", "fast": 20, "slow": 100, "enter": 0.01, "exit": 0.0,
                           "direction": "long"},
                 "risk": {"stop_loss_pct": 0.1}},
    "prediction": {"annual_return": 0.06, "win_rate": 0.45, "sharpe": 0.5, "fail_if_sharpe_below": 0.2,
                   "fail_if_drawdown_above": 0.3, "notes": "a guess", "claim": "edge"},
}


def answer(base=None, **edits):
    obj = copy.deepcopy(base or GOOD)
    for path, val in edits.items():
        *parents, last = path.split(".")
        node = obj
        for p in parents:
            node = node[p]
        if val is KeyError:
            del node[last]
        else:
            node[last] = val
    return json.dumps(obj)


@pytest.fixture(scope="module")
def snap(tmp_path_factory):
    if subprocess.run(["git", "-C", str(REPO), "cat-file", "-e", f"{snapshot.PINNED_SHA}^{{commit}}"],
                      capture_output=True).returncode != 0:
        pytest.skip("pinned commit not present in this checkout")
    root = tmp_path_factory.mktemp("snaproot")
    d = snapshot.build(snapshot.PINNED_SHA, root, REPO)
    yield d
    snapshot.make_writable(root)


def run(text, snap, task=TASK, **kw):
    return grade.run_grader(text, snapshot=snap, task=task, **kw)


def test_the_known_good_answer_still_scores_one(snap):          # the two-way check for everything below
    r = run(answer(), snap)
    assert r["reward"] == 1.0 and r["error"] is None, r
    assert run("```json\n" + answer() + "\n```", snap)["reward"] == 1.0
    assert run("\n  " + answer() + "  \n", snap)["reward"] == 1.0


# ----------------------------------------------------- finding 6: one JSON object and nothing else

@pytest.mark.parametrize("suffix", [" [1, 2, 3]", " NaN", " // a comment", " }", "\nHope that helps.", " 1", ' "x"'])
def test_anything_after_the_object_scores_zero(snap, suffix):
    r = run(answer() + suffix, snap)
    assert r["reward"] == 0.0 and r["checks"]["parsed"] is False, (suffix, r)


@pytest.mark.parametrize("prefix", ["Sure, here it is:\n", "// thinking\n", "json\n", "```\n"])
def test_anything_before_the_object_scores_zero(snap, prefix):
    r = run(prefix + answer(), snap)
    assert r["reward"] == 0.0 and r["checks"]["parsed"] is False, (prefix, r)


def test_an_extra_top_level_key_scores_zero(snap):
    obj = json.loads(answer())
    obj["scratchpad"] = {"notes": "free reasoning space"}
    r = run(json.dumps(obj), snap)
    assert r["reward"] == 0.0 and r["checks"]["shape"] is False, r


# ----------------------------------------------------- finding 12b: a fence needs its newlines

@pytest.mark.parametrize("text", ["```json" + "{body}" + "```", "```json {body} ```", "```json\n{body}```",
                                  "```json{body}\n```", "```python\n{body}\n```"])
def test_a_fence_without_its_newlines_scores_zero(snap, text):
    r = run(text.replace("{body}", answer()), snap)
    assert r["reward"] == 0.0 and r["checks"]["parsed"] is False, (text, r)


# ----------------------------------------------------- finding 7: a timeout is never a partial reward

class _SlowSpec:
    @staticmethod
    def from_spec(spec):
        raise TimeoutError("grading took too long")


class _Ledger:
    def __init__(self, path):
        self._db = type("DB", (), {"close": lambda self: None})()

    def propose(self, *a, **k):
        return 1


def test_a_timeout_inside_a_check_ends_the_grading():
    """522890d: attempt() swallowed the TimeoutError as one failed check and went on to a partial reward."""
    with pytest.raises(BaseException) as info:
        grade._grade(answer(), {"RuleStrategy": _SlowSpec, "HypothesisLedger": _Ledger}, None, TASK)
    assert isinstance(info.value, (TimeoutError, grade.GradeTimeout))


def test_the_alarm_raises_something_no_check_can_swallow():
    assert not issubclass(grade.GradeTimeout, Exception) and issubclass(grade.GradeTimeout, BaseException)
    with pytest.raises(grade.GradeTimeout):
        grade._on_alarm(14, None)
    try:
        grade._on_alarm(14, None)
    except Exception:                                   # what attempt() catches
        pytest.fail("the alarm was caught as an ordinary exception")
    except grade.GradeTimeout:
        pass


# ----------------------------------------------------- finding 8: invisible and control characters

@pytest.mark.parametrize("path,value", [
    ("idea.idea", "​"), ("idea.rationale", "​"), ("idea.falsifier", "﻿"),
    ("strategy.hypothesis", "​ ​ ​ ​"), ("idea.conditions", "trends\x00 persist"),
    ("idea.idea", "a bell\x07 rings for a made up trend"), ("prediction.notes", "x‮y"),
    ("idea.rationale", "line one\nline two"), ("strategy.hypothesis", "A fast­ average above a slow one"),
])
def test_invisible_and_control_characters_are_refused(snap, path, value):
    r = run(answer(**{path: value}), snap)
    assert r["reward"] == 0.0, (path, repr(value), r)


# ----------------------------------------------------- finding 10: field and total length caps

def test_field_and_total_lengths_are_capped(snap):
    assert grade.MAX_FIELD_CHARS <= 500 and grade.MAX_ANSWER_BYTES <= 4096
    for path, value in (("strategy.hypothesis", "word " * 300), ("prediction.notes", "x" * 2000),
                        ("idea.rationale", "made up trends persist " * 40)):
        r = run(answer(**{path: value}), snap)
        assert r["reward"] == 0.0, (path, r)
    padded = answer().replace(", ", "," + " " * 300)
    assert grade.MAX_ANSWER_BYTES < len(padded.encode()) < 16 * 1024
    assert run(padded, snap)["reward"] == 0.0


# ----------------------------------------------------- finding 9: absurd magnitudes, thresholds off the domain

BREAKOUT_TASK = {"market": "SYN_A", "rule": "breakout", "params": {"lookback": 55}, "direction": "long",
                 "stop_loss_pct": 0.1}
BREAKOUT = json.loads(answer(**{"strategy.entry": {"rule": "breakout", "lookback": 55, "enter": 0.5, "exit": 0.0,
                                                   "direction": "long"}}))


def test_breakout_answer_baseline(snap):
    assert run(answer(BREAKOUT), snap, task=BREAKOUT_TASK)["reward"] == 1.0


@pytest.mark.parametrize("edit", [
    {"prediction.annual_return": 1e308}, {"prediction.sharpe": 1e308}, {"prediction.fail_if_sharpe_below": -1e308},
    {"prediction.sharpe": 0.1, "prediction.fail_if_sharpe_below": 99},            # contradicts itself
    {"prediction.sharpe": 0.0, "prediction.fail_if_sharpe_below": 0.0},           # unfalsifiable floor
    {"prediction.fail_if_drawdown_above": 1.0}, {"prediction.win_rate": 1.0}, {"prediction.sharpe": 7.5},
    {"strategy.entry.enter": 1e308}, {"strategy.entry.enter": 1.5}, {"strategy.entry.exit": -3.0},
    {"strategy.entry.lookback": 55.0000001},
])
def test_absurd_magnitudes_and_off_domain_thresholds_are_refused(snap, edit):
    r = run(answer(BREAKOUT, **edit), snap, task=BREAKOUT_TASK)
    assert r["reward"] == 0.0, (edit, r)


def test_prediction_parity_function_is_still_the_repos_rule():
    """The gym's bounds sit on top of check_prediction, which still mirrors the repo's Prediction exactly."""
    wide = {"annual_return": 1e308, "win_rate": 0.0, "sharpe": 1e308, "fail_if_sharpe_below": -1e308,
            "fail_if_drawdown_above": 1.0}
    grade.check_prediction(wide)                        # the repo's class accepts this; so does the parity check
    with pytest.raises(ValueError):
        grade.check_prediction_bounds(wide)


# ----------------------------------------------------- finding 12a: consistent uses spec's own guard

def test_consistent_refuses_what_spec_refuses(snap):
    r = run(answer(**{"strategy.hypothesis": [1, 2, 3, 4]}), snap)
    assert r["checks"]["spec"] is False and r["checks"]["consistent"] is False and r["reward"] == 0.0, r


# ----------------------------------------------------- findings 1-2: form alone never scores

def test_form_without_ground_truth_scores_zero(snap):
    r = grade.run_grader(answer(), snapshot=snap)                       # valid in every check, but no task to match
    assert all(r["checks"][n] for n in ("parsed", "shape", "spec", "prediction", "idea")) and r["reward"] == 0.0
    r = grade.run_grader(answer(), snapshot=snap, market="SYN_A")        # a ticker alone is not ground truth
    assert r["reward"] == 0.0


@pytest.mark.parametrize("edit", [{"strategy.entry.fast": 21}, {"strategy.entry.direction": "both"},
                                  {"strategy.risk": {"stop_loss_pct": 0.05}}, {"idea.market": "SYN_B"},
                                  {"prediction.win_rate": 1.5}, {"strategy.entry.rule": "teleport"},
                                  {"idea.falsifier": ""}])
def test_there_is_no_partial_credit(snap, edit):
    """522890d gave 0.55 to 0.85 for these: every one now scores 0."""
    assert run(answer(**edit), snap)["reward"] == 0.0, edit


def test_the_audits_boilerplate_and_constant_score_zero_off_their_task(snap):
    shell = {"idea": {"idea": "a", "market": "SYN_A", "rationale": "a", "conditions": "a", "falsifier": "a"},
             "strategy": {"name": "aaa", "version": "1.0.0", "hypothesis": "a b c d", "market": ["SYN_A"],
                          "entry": {"rule": "momentum", "lookback": 20, "enter": 0.05, "exit": 0.0,
                                    "direction": "long"},
                          "risk": {"stop_loss_pct": 0.1}},
             "prediction": {"annual_return": 0, "win_rate": 0, "sharpe": 0, "fail_if_sharpe_below": 0,
                            "fail_if_drawdown_above": 1}}
    own = {"market": "SYN_A", "rule": "momentum", "params": {"lookback": 20}, "direction": "long",
           "stop_loss_pct": 0.1}
    assert run(json.dumps(shell), snap, task=own)["reward"] == 0.0        # even on its own task: unfalsifiable
    for t in gen_tasks.generate(11, 6):
        assert run(json.dumps(shell), snap, task=t)["reward"] == 0.0
        assert run(t["prompt"], snap, task=t)["reward"] == 0.0             # copy the prompt


# ----------------------------------------------------- finding 3: the prompt does not hand over the values

def test_the_prompt_states_the_task_without_the_graded_values():
    for t in gen_tasks.generate(4, 300):
        assert t["prompt"].endswith(gen_tasks.FORMAT_GUIDE)
        ask = t["prompt"][:-len(gen_tasks.FORMAT_GUIDE)]
        assert t["market"] in ask
        assert t["rule"] not in ask, ask
        assert json.dumps(t["params"], sort_keys=True) not in t["prompt"]
        for k, v in t["params"].items():
            assert f'"{k}": {v}' not in t["prompt"] and k not in ask
            assert str(v) in ask                                     # the windows are the task: stated in words
        assert str(t["stop_loss_pct"]) not in ask and f"{round(t['stop_loss_pct'] * 100)} percent" in ask
        assert not {"long", "short", "both", "direction", "stop_loss_pct"} & set(ask.replace(",", " ").split())
    assert len({t["prompt"][:-len(gen_tasks.FORMAT_GUIDE)] for t in gen_tasks.generate(4, 300)}) > 1


# ----------------------------------------------------- finding 11 and the empty-tokens crash (train.py)

class _Renderer:
    def __init__(self, ok=True, boom=False):
        self.ok, self.boom, self.calls = ok, boom, 0

    def parse_response(self, tokens):
        self.calls += 1
        if self.boom:
            raise ValueError("bad tokens")
        return {"content": "the text"}, self.ok


def _text(msg):
    return msg["content"]


def test_sample_text_honours_the_parse_flag():
    assert train.sample_text(_Renderer(ok=True), _text, [1, 2, 3]) == ("the text", None)
    text, why = train.sample_text(_Renderer(ok=False), _text, [1, 2, 3])
    assert text is None and "did not" in why
    text, why = train.sample_text(_Renderer(boom=True), _text, [1, 2, 3])
    assert text is None and "ValueError" in why
    r = _Renderer()
    text, why = train.sample_text(r, _text, [])
    assert text is None and "empty" in why and r.calls == 0


def test_datum_lists_line_up_and_skip_an_empty_sample():
    assert train.datum_lists(5, [], [], 1.0) is None                     # 522890d built mismatched lengths here
    assert train.datum_lists(5, [7, 8], [-0.1], 1.0) is None
    target, lps, adv = train.datum_lists(3, [7, 8], [-0.1, -0.2], 0.5)
    assert target == [0, 0, 0, 7, 8] and lps == [0.0, 0.0, 0.0, -0.1, -0.2] and adv == [0.0, 0.0, 0.0, 0.5, 0.5]
    # model_input = prompt (ob_len + 1 tokens) + tokens[:-1]: its length is ob_len + len(tokens), as the lists
    assert len(target) == 3 + 1 + len([7, 8][:-1])


def test_the_training_loop_uses_both_helpers():
    src = (GYM / "train.py").read_text()
    loop = src[src.index("for seq in result.sequences:"):src.index("with open(run_dir / \"samples.jsonl\"")]
    assert "sample_text(" in loop and "datum_lists(" in loop
    assert "msg, _ = renderer.parse_response" not in src
