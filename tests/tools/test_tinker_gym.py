"""Offline tests for tools/tinker_gym (the Tinker C0 gym, with the C1 grader: reward = format gate x ground truth): task generation, the grader, the snapshot, the launcher's
refusals. No tinker import, no network. Snapshots are built under tmp_path from the pinned commit with `git archive`;
the real snapshot under ~/valedia-data is never touched."""
import ast
import copy
import importlib.util
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_gym_test_{name}", GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


gen_tasks, snapshot, grade, train = (_load(n) for n in ("gen_tasks", "snapshot", "grade", "train"))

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


GOOD_TASK = {"market": "SYN_A", "rule": "ma_cross", "params": {"fast": 20, "slow": 100}, "direction": "long",
             "stop_loss_pct": 0.1}            # the task GOOD answers exactly (the ground truth)


def answer(**edits):
    """GOOD with dotted-path edits, e.g. answer(**{"prediction.win_rate": 2}); a value of KeyError deletes the key."""
    obj = copy.deepcopy(GOOD)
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


# ------------------------------------------------------------------------------------------- fixtures

@pytest.fixture(scope="module")
def snap(tmp_path_factory):
    if subprocess.run(["git", "-C", str(REPO), "cat-file", "-e", f"{snapshot.PINNED_SHA}^{{commit}}"],
                      capture_output=True).returncode != 0:
        pytest.skip("pinned commit not present in this checkout")
    root = tmp_path_factory.mktemp("snaproot")
    d = snapshot.build(snapshot.PINNED_SHA, root, REPO)
    yield d
    snapshot.make_writable(root)


@pytest.fixture
def tampered(snap, tmp_path):
    """A writable copy of the snapshot to damage."""
    dest = tmp_path / "copy"
    shutil.copytree(snap, dest)
    snapshot.make_writable(dest)
    yield dest


def run(text, snap, **kw):
    return grade.run_grader(text, snapshot=snap, **kw)


# ---------------------------------------------------------------------------------------- gen_tasks

DENY = ("SPY QQQ IWM DIA VTI VOO TLT IEF GLD SLV USO XLE XLF XLK XLU XLV EEM EFA LQD DBC AAPL MSFT GOOG GOOGL AMZN "
        "META NVDA TSLA NFLX AMD INTC JPM BAC XOM CVX BTC ETH BTC-USD ETH-USD SOL DOGE").split()


def test_gen_tasks_is_deterministic_and_seeded():
    a, b = gen_tasks.generate(7, 12), gen_tasks.generate(7, 12)
    assert a == b
    assert gen_tasks.generate(8, 12) != a
    assert [t["id"] for t in a] == [f"task-{i:04d}" for i in range(12)]
    assert gen_tasks.generate(7, 5) == a[:5]


def test_gen_tasks_prompts_use_only_made_up_tickers():
    tasks = gen_tasks.generate(3, 200)
    for t in tasks:
        assert t["market"] in gen_tasks.SYNTHETIC_TICKERS and t["market"].startswith("SYN_")
        words = set(re.findall(r"[A-Za-z][A-Za-z0-9_-]*", t["prompt"]))
        assert not words & set(DENY), words & set(DENY)
        symbols = set(re.findall(r"\b[A-Z]{2,5}(?:_[A-Z])?\b", t["prompt"]))
        stray = {s for s in symbols if s.startswith("SYN_")} - {t["market"]}
        assert not stray
        assert "Valedia" not in t["prompt"] and "valedia" not in t["prompt"]      # nothing about the project leaves


def test_gen_tasks_write_jsonl_roundtrip(tmp_path):
    out = tmp_path / "t" / "tasks.jsonl"
    assert gen_tasks.main(["--seed", "1", "--count", "3", "--out", str(out)]) == 0
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert rows == gen_tasks.generate(1, 3)


def test_every_generated_task_parameter_set_is_a_valid_rule_spec():
    """The prompt's own parameters must be inside the rule library's ranges, or the task is unanswerable."""
    from valedia_trader.research_loop.strategy import RuleStrategy
    for t in gen_tasks.generate(0, 300):
        RuleStrategy.from_spec({"name": "task_check", "version": "1.0.0", "hypothesis": "a made up test idea",
                                "market": [t["market"]],
                                "entry": {"rule": t["rule"], **t["params"], "enter": 0.5, "exit": 0.0,
                                          "direction": "long"}})


# ------------------------------------------------------------------------------------- grade.py, end to end

def test_valid_answer_scores_one(snap):
    r = run(answer(), snap, task=GOOD_TASK)
    assert r["reward"] == 1.0 and r["error"] is None, r
    assert all(r["checks"].values()) and set(r["checks"]) == {"parsed", "shape", "spec", "prediction", "idea",
                                                              "consistent"}


def test_fence_is_tolerated_but_prose_scores_zero(snap):
    assert run("```json\n" + answer() + "\n```", snap, task=GOOD_TASK)["reward"] == 1.0
    assert run("\n  " + answer() + "  \n\n", snap, task=GOOD_TASK)["reward"] == 1.0
    for text in ("Sure, here it is:\n" + answer(), answer() + "\nHope that helps.",
                 "Sure:\n```json\n" + answer() + "\n```\nDone.", "```json\n" + answer(), answer() + "\n```"):
        r = run(text, snap, task=GOOD_TASK)
        assert r["reward"] == 0.0 and r["checks"]["parsed"] is False, (text[:30], r)
        assert "alone" in r["error"] or "fence" in r["error"]


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_nan_and_infinity_are_refused(snap, constant):
    text = answer().replace('"sharpe": 0.5', f'"sharpe": {constant}')
    assert constant in text
    r = run(text, snap)
    assert r["reward"] == 0.0 and r["checks"]["parsed"] is False, r
    assert r["error"] and ("not allowed" in r["error"] or "out of range" in r["error"])


def test_malformed_json_is_zero(snap):
    for text in ('{"idea": {"idea": "x", ', "no braces at all", "", '{"a": 1,}', "{'idea': 1}"):
        r = run(text, snap)
        assert r["reward"] == 0.0 and not any(r["checks"].values()), (text, r)
    r = run("{}", snap)                                  # valid JSON, wrong shape: parsed, but nothing else passes
    assert r["reward"] == 0.0 and r["checks"]["parsed"] is True


def test_oversized_answer_is_zero_even_if_valid_json(snap):
    big = answer(**{"prediction.notes": "x" * (grade.MAX_ANSWER_BYTES + 100)})
    assert len(big.encode()) > grade.MAX_ANSWER_BYTES
    r = run(big, snap)
    assert r["reward"] == 0.0 and "longer than" in r["error"]
    just_fits = answer(**{"prediction.notes": "x" * grade.MAX_FIELD_CHARS})
    assert len(just_fits.encode()) < grade.MAX_ANSWER_BYTES and run(just_fits, snap, task=GOOD_TASK)["reward"] == 1.0


def test_a_failed_check_is_reward_zero_and_named(snap):
    for edit, check in (({"prediction.win_rate": 1.5}, "prediction"), ({"strategy.entry.rule": "teleport"}, "spec"),
                        ({"idea.falsifier": ""}, "idea"), ({"idea.market": "SYN_B"}, "consistent")):
        r = run(answer(**edit), snap, task=GOOD_TASK)
        assert r["reward"] == 0.0 and r["checks"][check] is False, (edit, r)
    r = run(answer(), snap, task={**GOOD_TASK, "market": "SYN_Z"})                      # off the task's ticker
    assert r["reward"] == 0.0 and r["checks"]["consistent"] is False


def _task_answer(t, **edits):
    """An answer that matches generated task `t` in every fixed field."""
    obj = copy.deepcopy(GOOD)
    obj["idea"]["market"] = t["market"]
    obj["strategy"]["market"] = [t["market"]]
    obj["strategy"]["entry"] = {"rule": t["rule"], **t["params"], "enter": 0.5, "exit": 0.0, "direction": t["direction"]}
    obj["strategy"]["risk"] = {"stop_loss_pct": t["stop_loss_pct"]}
    for path, val in edits.items():
        *parents, last = path.split(".")
        node = obj
        for p in parents:
            node = node[p]
        node[last] = val
    return json.dumps(obj)


def test_consistent_checks_the_whole_task(snap):
    tasks = gen_tasks.generate(5, 40)
    for t in tasks[:8]:
        r = run(_task_answer(t), snap, task=t)
        assert r["reward"] == 1.0, (t["id"], r)
    t = next(t for t in tasks if t["rule"] == "ma_cross")
    other_rule = "momentum" if t["rule"] != "momentum" else "breakout"
    other_dir = "both" if t["direction"] != "both" else "long"
    wrong = {
        "idea.market": "SYN_Z", "strategy.market": ["SYN_Z"],
        "strategy.entry.rule": other_rule,
        "strategy.entry.direction": other_dir,
        "strategy.risk": {"stop_loss_pct": 0.5},
        "strategy.entry.fast": t["params"]["fast"] + 1,
        "strategy.entry.slow": t["params"]["slow"] + 1,
    }
    for path, val in wrong.items():
        r = run(_task_answer(t, **{path: val}), snap, task=t)
        assert r["checks"]["consistent"] is False and r["reward"] < 1.0, (path, r)
    # a parameter the task fixes may not be dropped, and a bool is not a number
    obj = json.loads(_task_answer(t))
    del obj["strategy"]["entry"]["fast"]
    assert run(json.dumps(obj), snap, task=t)["checks"]["consistent"] is False
    assert run(_task_answer(t, **{"strategy.entry.fast": True}), snap, task=t)["checks"]["consistent"] is False
    # without a task only the ticker is compared, and there is no ground truth: reward 0
    r = run(_task_answer(t, **{"strategy.entry.fast": t["params"]["fast"] + 1}), snap)
    assert r["checks"]["consistent"] is True and r["reward"] == 0.0


MOMENTUM_TASK = {"market": "SYN_A", "rule": "momentum", "params": {"lookback": 20}, "direction": "long",
                 "stop_loss_pct": 0.1}


def test_parameters_the_task_did_not_ask_for_are_refused(snap):
    t = MOMENTUM_TASK
    assert run(_task_answer(t), snap, task=t)["reward"] == 1.0
    r = run(_task_answer(t, **{"strategy.entry.skip": 21}), snap, task=t)       # valid for the rule, not asked for
    assert r["checks"]["spec"] is True and r["checks"]["consistent"] is False and r["reward"] == 0.0
    assert "did not ask for" in r["error"] and "skip" in r["error"]
    # a task with two fixed parameters: neither may be missing nor a third added
    t2 = {**t, "rule": "ma_cross", "params": {"fast": 20, "slow": 100}}
    assert run(_task_answer(t2), snap, task=t2)["reward"] == 1.0
    assert run(_task_answer(t2, **{"strategy.entry.bogus": 1}), snap, task=t2)["reward"] < 1.0


def test_direction_and_stop_loss_must_be_written_out(snap):
    t = MOMENTUM_TASK            # long and 0.1 are also what the validator would default to
    obj = json.loads(_task_answer(t))
    del obj["strategy"]["entry"]["direction"]
    r = run(json.dumps(obj), snap, task=t)
    assert r["checks"]["spec"] is True and r["checks"]["consistent"] is False and "direction" in r["error"]
    obj = json.loads(_task_answer(t))
    del obj["strategy"]["risk"]["stop_loss_pct"]
    r = run(json.dumps(obj), snap, task=t)
    assert r["checks"]["spec"] is True and r["checks"]["consistent"] is False and "stop_loss_pct" in r["error"]
    del obj["strategy"]["risk"]
    assert run(json.dumps(obj), snap, task=t)["checks"]["consistent"] is False
    # without a task nothing is demanded beyond the ticker (and nothing scores without one)
    r = run(json.dumps(obj), snap)
    assert all(r["checks"].values()) and r["reward"] == 0.0


@pytest.mark.parametrize("name", [".", "..", "sub/..", "./x", "a/./b", "a//b", "a/", "/abs/x", "", "a\\b", "x\0y", "../x",
                                  "sub/../.."])
def test_download_names_that_are_not_plain_relative_files_are_refused(tmp_path, name):
    opened = []
    with pytest.raises(train.DownloadError, match="unsafe"):
        train.download_files({"good.bin": "g", name: "u"}, tmp_path / "out", 10**6,
                             opener=lambda u: opened.append(u) or _Resp(b"a"), **_fast())
    assert opened == []                                   # judged before anything is opened
    assert not [p for p in (tmp_path / "out").rglob("*") if p.is_file()]


def test_grader_self_test_exercises_the_task_check(snap, monkeypatch):
    monkeypatch.syspath_prepend(str(GYM))
    sys.modules.pop("grade", None)
    try:
        train.grader_self_test(snap)                       # passes against the real grader
        import grade as g
        monkeypatch.setattr(g, "run_grader", lambda *a, **k: {"reward": 1.0, "checks": {"consistent": True}})
        with pytest.raises(RuntimeError, match="self-test failed"):    # a grader that ignores the task is caught
            train.grader_self_test(snap)
    finally:
        sys.modules.pop("grade", None)
    assert train.SELF_TEST_TASK["params"] == {"lookback": 20}
    assert run(json.dumps(train.SELF_TEST_GOOD), snap, task=train.SELF_TEST_TASK)["reward"] == 1.0


def test_task_json_must_be_well_formed(snap, tmp_path):
    cwd = tmp_path / "empty"
    cwd.mkdir()
    for bad in ('{"market": "SYN_A"}', "not json", "[]"):
        p = subprocess.run([sys.executable, "-I", "-B", str(GYM / "grade.py"), "--snapshot", str(snap),
                            "--task-json", bad], input=answer().encode(), capture_output=True,
                           env=grade.scrubbed_env(), cwd=cwd)
        out = json.loads(p.stdout.decode().strip().splitlines()[-1])
        assert out["reward"] == 0.0 and out["error"], bad


def test_the_prompt_states_what_the_grader_checks():
    t = gen_tasks.generate(2, 1)[0]
    assert "exactly ONE JSON object and nothing else" in t["prompt"] and t["market"] in t["prompt"]
    for rule in gen_tasks._RULES:                      # the guide maps every score to its rule name
        assert f"{rule}:" in gen_tasks.FORMAT_GUIDE
    assert "stop loss of 10 percent is 0.1" in gen_tasks.FORMAT_GUIDE


def test_structure_errors(snap):
    two = answer() + "\n" + answer()
    r = run(two, snap, task=GOOD_TASK)
    assert r["reward"] == 0.0 and r["checks"]["parsed"] is False and "follows" in r["error"]
    dup = answer().replace('"win_rate": 0.45', '"win_rate": 0.45, "win_rate": 0.5')
    assert run(dup, snap)["reward"] == 0.0
    extra = json.loads(answer())
    extra["bonus"] = {}
    r = run(json.dumps(extra), snap, task=GOOD_TASK)
    assert r["checks"]["shape"] is False and r["reward"] == 0.0
    assert run("[1, 2, 3]", snap)["reward"] == 0.0


def test_spec_validity_is_the_repos_own(snap):
    for edit in ({"strategy.name": "Bad Name"}, {"strategy.version": "1.0"}, {"strategy.hypothesis": "too short"},
                 {"strategy.entry.enter": -1.0}, {"strategy.entry.fast": 1}, {"strategy.risk": {"stop_loss_pct": 2}},
                 {"strategy.entry.bogus": 1}, {"strategy.market": []}, {"strategy.hypothesis": ["a", "b", "c", "d"]}):
        r = run(answer(**edit), snap)
        assert r["checks"]["spec"] is False, (edit, r)
    assert run(answer(**{"strategy.sizing": {"rule": "inverse_vol", "vol_window": 25, "position_vol": 0.02}}),
               snap)["checks"]["spec"] is True


def test_prediction_edge_cases(snap):
    for edit in ({"prediction.win_rate": True}, {"prediction.sharpe": "1"}, {"prediction.claim": "other"},
                 {"prediction.fail_if_drawdown_above": 0}, {"prediction.fail_if_drawdown_above": 1.01},
                 {"prediction.annual_return": None}, {"prediction.sharpe": KeyError}, {"prediction.extra": 1},
                 {"prediction.notes": 5}):
        assert run(answer(**edit), snap)["checks"]["prediction"] is False, edit
    wide = {"prediction.fail_if_sharpe_below": -3, "prediction.fail_if_drawdown_above": 1}
    grade.check_prediction(json.loads(answer(**wide))["prediction"])          # the repo's rule accepts it
    assert run(answer(**wide), snap)["checks"]["prediction"] is False         # the gym's bounds do not
    assert run(answer(), snap)["checks"]["prediction"] is True


def test_grader_times_out_to_zero(snap):
    r = run(answer(), snap, timeout=0.01)
    assert r["reward"] == 0.0 and "timed out" in r["error"]


def test_grader_environment_is_scrubbed(snap, monkeypatch):
    monkeypatch.setenv("TINKER_TELEMETRY", "0")
    monkeypatch.setenv("TINKER_API_KEY", "should-never-reach-the-grader")
    monkeypatch.setenv("TINKER_CREDENTIAL_CMD", "echo no")
    r = run(answer(), snap, task=GOOD_TASK, debug=True)
    d = r["debug"]
    assert r["reward"] == 1.0
    assert not [k for k in d["env_keys"] if k.upper().startswith("TINKER")]
    assert {"HOME", "PATH", "PYTHONNOUSERSITE"} <= set(d["env_keys"])
    # python itself may add a locale variable or a macOS text-encoding one; nothing else may be there
    assert set(d["env_keys"]) <= {"HOME", "PATH", "PYTHONNOUSERSITE", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    assert d["cwd_entries"] == 0 and d["isolated"] is True
    assert d["valedia_modules"] == ["valedia_trader", "valedia_trader.research_loop",
                                    "valedia_trader.research_loop.ledger", "valedia_trader.research_loop.strategy"]
    assert "should-never-reach-the-grader" not in json.dumps(r)


def test_child_refuses_an_unscrubbed_environment(snap, tmp_path):
    env = {**grade.scrubbed_env(), "TINKER_API_KEY": "value-that-must-not-be-echoed"}
    p = subprocess.run([sys.executable, "-I", "-B", str(GYM / "grade.py"), "--snapshot", str(snap)],
                       input=answer().encode(), capture_output=True, env=env, cwd=tmp_path)
    out = json.loads(p.stdout.decode().strip().splitlines()[-1])
    assert out["reward"] == 0.0 and "not scrubbed" in out["error"] and "TINKER_API_KEY" in out["error"]
    assert "value-that-must-not-be-echoed" not in p.stdout.decode() + p.stderr.decode()


def test_child_refuses_a_non_empty_working_folder(snap, tmp_path):
    (tmp_path / "leftover.txt").write_text("x")
    p = subprocess.run([sys.executable, "-I", "-B", str(GYM / "grade.py"), "--snapshot", str(snap)],
                       input=answer().encode(), capture_output=True, env=grade.scrubbed_env(), cwd=tmp_path)
    out = json.loads(p.stdout.decode().strip().splitlines()[-1])
    assert out["reward"] == 0.0 and "not empty" in out["error"]


def test_child_prints_exactly_one_line(snap, tmp_path):
    p = subprocess.run([sys.executable, "-I", "-B", str(GYM / "grade.py"), "--snapshot", str(snap)],
                       input=b"junk", capture_output=True, env=grade.scrubbed_env(), cwd=tmp_path)
    assert p.returncode == 0 and len(p.stdout.decode().splitlines()) == 1


def test_grader_never_calls_load_strategy():
    """strategy.load_strategy execs .py files; the grader must not even name it in code."""
    for f in ("grade.py", "train.py", "snapshot.py"):
        tree = ast.parse((GYM / f).read_text())
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
                {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | \
                {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        assert "load_strategy" not in names and "exec_module_of_model_text" not in names, f


def test_grader_modules_load_from_the_snapshot_not_the_repo(snap, tmp_path):
    import valedia_trader
    assert Path(valedia_trader.__file__).resolve().is_relative_to(REPO), "tests must import the worktree's package"
    assert Path(valedia_trader.__file__).resolve() != (snap / "valedia_trader" / "__init__.py").resolve()
    r = run(answer(), snap, task=GOOD_TASK, debug=True)
    assert r["reward"] == 1.0   # the child checks it imported from the snapshot, else it reports an error


# ------------------------------------------------------------- Prediction parity with the repo's own class

def _real_prediction_accepts(d):
    from valedia_trader.research_loop.gauntlet import Prediction
    try:
        Prediction(**d)
        return True
    except Exception:
        return False


def _gym_prediction_accepts(d):
    d = dict(d)
    d.pop("notes", None)          # the gym adds a str check on notes; the repo's class checks none
    try:
        grade.check_prediction(d)
        return True
    except Exception:
        return False


def test_prediction_check_matches_the_repos_class():
    base = {"annual_return": 0.1, "win_rate": 0.5, "sharpe": 1.0, "fail_if_sharpe_below": 0.0,
            "fail_if_drawdown_above": 0.2}
    odd = [0, 1, -1, 0.0, 1.0, 1.0000001, -0.0000001, 1e308, 10 ** 400, True, False, None, "1", [], {}, float("nan"),
           float("inf"), float("-inf"), 0.5]
    cases = [dict(base)]
    for k in base:
        for v in odd:
            cases.append({**base, k: v})
        cases.append({kk: vv for kk, vv in base.items() if kk != k})
    for v in ("edge", "exposure", "EDGE", "", None, 1, ["edge"]):
        cases.append({**base, "claim": v})
    cases += [{**base, "extra": 1}, {**base, "notes": "n"}, {}, [], "x", None]
    mismatches = [c for c in cases if isinstance(c, dict) and _real_prediction_accepts(c) != _gym_prediction_accepts(c)]
    assert not mismatches, mismatches[:3]
    assert sum(_real_prediction_accepts(c) for c in cases if isinstance(c, dict)) >= 10        # not vacuous
    assert sum(not _real_prediction_accepts(c) for c in cases if isinstance(c, dict)) >= 50


# ------------------------------------------------------------------------------------------- snapshot

def test_snapshot_contents_closure_and_modes(snap):
    assert snap.name == f"snapshot_{snapshot.PINNED_SHA[:12]}"
    assert not (snap / ".git").exists()
    files = snapshot.verify(snap)
    assert sorted(files) == sorted(snapshot.PATHS)
    assert snapshot.check_closure(snap) == ["valedia_trader", "valedia_trader.research_loop",
                                            "valedia_trader.research_loop.ledger",
                                            "valedia_trader.research_loop.strategy"]
    assert not any(os.access(snap / f, os.W_OK) for f in files)
    sums = (snap / snapshot.MANIFEST).read_text().splitlines()
    assert len(sums) == len(snapshot.PATHS) and all(re.fullmatch(r"[0-9a-f]{64}  \S+", s) for s in sums)
    # the same bytes as the pinned commit
    for f in files:
        blob = subprocess.run(["git", "-C", str(REPO), "show", f"{snapshot.PINNED_SHA}:{f}"], capture_output=True).stdout
        assert (snap / f).read_bytes() == blob


def test_snapshot_rebuild_reuses_and_verifies(snap):
    assert snapshot.build(snapshot.PINNED_SHA, snap.parent, REPO) == snap


def test_changed_file_is_refused(tampered):
    f = tampered / "valedia_trader" / "research_loop" / "strategy.py"
    f.write_text(f.read_text() + "\n# tampered\n")
    with pytest.raises(snapshot.SnapshotError, match="changed"):
        snapshot.verify(tampered)
    with pytest.raises(RuntimeError, match="changed"):        # grade.py loads its own copy of snapshot.py
        grade.run_grader(answer(), snapshot=tampered)         # the launcher refuses before any grading


def test_extra_and_missing_files_are_refused(tampered):
    (tampered / "valedia_trader" / "evil.py").write_text("x = 1\n")
    with pytest.raises(snapshot.SnapshotError, match=r"unlisted \['valedia_trader/evil.py'\]"):
        snapshot.verify(tampered)
    (tampered / "valedia_trader" / "evil.py").unlink()
    (tampered / "valedia_trader" / "research_loop" / "ledger.py").unlink()
    with pytest.raises(snapshot.SnapshotError, match=r"missing \['valedia_trader/research_loop/ledger.py'\]"):
        snapshot.verify(tampered)


def test_manifest_problems_are_refused(tampered):
    m = tampered / snapshot.MANIFEST
    m.write_text("not a manifest\n")
    with pytest.raises(snapshot.SnapshotError, match="malformed"):
        snapshot.verify(tampered)
    m.unlink()
    with pytest.raises(snapshot.SnapshotError, match="no snapshot"):
        snapshot.verify(tampered)


def test_a_git_checkout_is_refused(tampered):
    (tampered / ".git").mkdir()
    with pytest.raises(snapshot.SnapshotError):
        snapshot.verify(tampered)


def test_unknown_commit_is_not_built(tmp_path):
    with pytest.raises(snapshot.SnapshotError):
        snapshot.build("0" * 40, tmp_path, REPO)
    assert not list(tmp_path.iterdir())


def test_child_also_verifies_the_snapshot(snap, tampered, tmp_path):
    f = tampered / "valedia_trader" / "__init__.py"
    f.write_text(f.read_text() + "\n")
    cwd = tmp_path / "empty"
    cwd.mkdir()
    p = subprocess.run([sys.executable, "-I", "-B", str(GYM / "grade.py"), "--snapshot", str(tampered)],
                       input=answer().encode(), capture_output=True, env=grade.scrubbed_env(), cwd=cwd)
    out = json.loads(p.stdout.decode().strip().splitlines()[-1])
    assert out["reward"] == 0.0 and "SnapshotError" in out["error"]


# ------------------------------------------------------------------------------- train.py's refusals

OK_ENV = {"HOME": "/Users/someone", "TINKER_TELEMETRY": "0"}


def test_train_preflight_accepts_a_clean_start(tmp_path):
    assert train.preflight(OK_ENV, tmp_path) == []


@pytest.mark.parametrize("env", [{"HOME": "/h"}, {"HOME": "/h", "TINKER_TELEMETRY": "1"},
                                 {"HOME": "/h", "TINKER_TELEMETRY": "false"},
                                 {"HOME": "/h", "TINKER_TELEMETRY": ""}])
def test_train_refuses_without_telemetry_off(env, tmp_path):
    assert any("TINKER_TELEMETRY" in p for p in train.preflight(env, tmp_path))


def test_train_refuses_credential_cmd(tmp_path):
    assert any("TINKER_CREDENTIAL_CMD" in p for p in train.preflight({**OK_ENV, "TINKER_CREDENTIAL_CMD": "x"}, tmp_path))


def test_train_refuses_inside_a_git_repo(tmp_path):
    (tmp_path / ".git").mkdir()
    deep = tmp_path / "a" / "b"
    deep.mkdir(parents=True)
    assert any("git repository" in p for p in train.preflight(OK_ENV, deep))
    assert train.inside_git_repo(tmp_path)
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt" / ".git").write_text("gitdir: elsewhere\n")        # a worktree's .git is a file
    assert train.inside_git_repo(tmp_path / "wt")


def test_train_cli_refuses_before_importing_tinker(tmp_path):
    """Run train.py for real with no telemetry setting: it must exit 2 at once, never reaching tinker."""
    env = {"HOME": os.environ["HOME"], "PATH": "/usr/bin:/bin"}
    p = subprocess.run([sys.executable, "-I", "-B", str(GYM / "train.py"), "--dry-run"], capture_output=True, text=True,
                       env=env, cwd=tmp_path)
    assert p.returncode == 2 and "TINKER_TELEMETRY" in p.stderr


def test_train_imports_tinker_only_after_the_refusals():
    tree = ast.parse((GYM / "train.py").read_text())
    top = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    names = {(n.module if isinstance(n, ast.ImportFrom) else n.names[0].name).split(".")[0] for n in top}
    assert "tinker" not in names and "tinker_cookbook" not in names and "torch" not in names
    src = (GYM / "train.py").read_text()
    assert src.index("preflight(os.environ") < src.index("import tinker")
    assert src.index("if args.dry_run:") < src.index("tinker.ServiceClient(")


def test_train_has_no_loop_flag():
    src = (GYM / "train.py").read_text()
    for flag in ("--steps", "--max-steps", "--epochs", "--loop", "--n-groups", "--group-size", "--batch-size"):
        assert flag not in src
    assert (train.N_GROUPS, train.GROUP_SIZE) == (2, 2)
    assert train.DEFAULT_MODEL == "thinkingmachines/Inkling-2-Mini:peft:65536:free"


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_throttled_copy_never_exceeds_the_rate():
    clock = _Clock()
    src, dst = io.BytesIO(os.urandom(1) * 10_000_000), io.BytesIO()
    n = train.throttled_copy(src, dst, max_bytes_per_s=3_000_000, chunk=65536, clock=clock, sleep=clock.sleep)
    assert n == 10_000_000 == len(dst.getvalue())
    assert n / clock.t <= 3_000_000 * 1.0001
    assert clock.t >= 10_000_000 / 3_000_000 - 1e-9


class _Resp:
    def __init__(self, data, length="auto", fail_after=None):
        self.data = io.BytesIO(data)
        self.headers = {} if length is None else {"Content-Length": str(len(data) if length == "auto" else length)}
        self.fail_after, self.sent = fail_after, 0

    def read(self, n=-1):
        if self.fail_after is not None and self.sent >= self.fail_after:
            raise OSError("connection reset")
        chunk = self.data.read(n if self.fail_after is None else min(n, self.fail_after - self.sent))
        self.sent += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fast(**kw):
    return dict(clock=lambda: 0.0, sleep=lambda s: None, **kw)


def test_download_writes_partial_then_renames(tmp_path):
    during = []

    class Peek(_Resp):
        def read(self, n=-1):
            during.append(sorted(p.name for p in (tmp_path / "out").rglob("*") if p.is_file()))
            return super().read(n)

    r = train.download_files({"a.bin": "a.bin", "sub/b.bin": "sub/b.bin"}, tmp_path / "out", 10**6,
                             opener=lambda u: Peek(b"x" * 100), **_fast())
    assert during[0] == ["a.bin.partial"] and "a.bin" in during[-2]        # written as .partial, renamed when done
    assert r == {"status": "ok", "files": ["a.bin", "sub/b.bin"], "bytes": 200}
    assert sorted(p.name for p in (tmp_path / "out").rglob("*") if p.is_file()) == ["a.bin", "b.bin"]
    assert not list((tmp_path / "out").rglob("*.partial"))


def test_download_failure_deletes_the_partial_file(tmp_path):
    files = {"a.bin": _Resp(b"x" * 100), "b.bin": _Resp(b"y" * 5000, fail_after=1000)}
    with pytest.raises(train.DownloadError, match="b.bin") as ei:
        train.download_files({k: k for k in files}, tmp_path / "out", 10**6, opener=lambda u: files[u], **_fast())
    assert ei.value.files == ["a.bin"] and ei.value.nbytes == 100
    out = tmp_path / "out"
    assert (out / "a.bin").exists() and not (out / "b.bin").exists() and not (out / "b.bin.partial").exists()


def test_download_cap_counts_bytes_actually_read(tmp_path):
    # no Content-Length at all, and a header that lies low: both stopped by the bytes read
    for length in (None, 10):
        out = tmp_path / f"out{length}"
        with pytest.raises(train.DownloadError, match="CapExceeded"):
            train.download_files({"big.bin": "u"}, out, 500, opener=lambda u: _Resp(b"z" * 5000, length=length), **_fast())
        assert not [p for p in out.rglob("*") if p.is_file()]
    # per-file cap and total cap
    out = tmp_path / "per_file"
    with pytest.raises(train.DownloadError):
        train.download_files({"a": "a"}, out, 10_000, max_file_bytes=100, opener=lambda u: _Resp(b"q" * 200, length=None),
                             **_fast())
    assert not [p for p in out.rglob("*") if p.is_file()]
    out = tmp_path / "total"
    resp = {"a": b"1" * 300, "b": b"2" * 300}
    with pytest.raises(train.DownloadError, match="b:") as ei:
        train.download_files({k: k for k in resp}, out, 500, opener=lambda u: _Resp(resp[u], length=None), **_fast())
    assert ei.value.files == ["a"] and ei.value.nbytes == 300
    assert [p.name for p in out.rglob("*") if p.is_file()] == ["a"]
    # exactly at the cap is allowed
    train.download_files({"a": "a"}, tmp_path / "exact", 300, opener=lambda u: _Resp(b"1" * 300, length=None), **_fast())


def test_throttled_copy_limit_stops_before_writing_past_it():
    dst = io.BytesIO()
    with pytest.raises(train.CapExceeded):
        train.throttled_copy(io.BytesIO(b"a" * 1000), dst, chunk=100, limit=250, clock=lambda: 0.0, sleep=lambda s: None)
    assert len(dst.getvalue()) == 200


def test_download_refuses_traversal(tmp_path):
    with pytest.raises(train.DownloadError, match="unsafe"):
        train.download_files({"../escape": "../escape"}, tmp_path / "out", 10**6, opener=lambda u: _Resp(b"a"), **_fast())
    assert not (tmp_path / "escape").exists()


def test_try_download_records_a_failure_in_download_json(tmp_path):
    """try_download imports tinker lazily; stub the module so no SDK or network is involved."""
    class Fut:
        def __init__(self, v):
            self.v = v

        def result(self, timeout=None):
            return self.v

    class Rest:
        def get_external_weights_urls(self, p):
            return Fut(type("R", (), {"urls": {"w.bin": "u"}})())

        def delete_checkpoint_from_tinker_path(self, p):
            return Fut(None)

    class TC:
        def save_weights_external(self, name, ttl_seconds=None):
            return Fut(type("P", (), {"path": "tinker://x"})())

    fake = type(sys)("tinker")
    fake.RestClient = Rest
    old = sys.modules.get("tinker")
    sys.modules["tinker"] = fake
    orig = train.download_files
    train.download_files = lambda *a, **k: (_ for _ in ()).throw(train.DownloadError("w.bin: OSError: reset", [], 0))
    try:
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        train.try_download(TC(), tmp_path / "dl", 10**6, run_dir)
    finally:
        train.download_files = orig
        if old is None:
            del sys.modules["tinker"]
        else:
            sys.modules["tinker"] = old
    rec = json.loads((run_dir / "download.json").read_text())
    assert rec["status"] == "failed" and "reset" in rec["error"]


@pytest.mark.parametrize("bad", ["", ".hidden", "..", "../x", "a/b", "a b", "x" * 65, "a\nb", "é"])
def test_run_id_is_restricted(bad):
    with pytest.raises(ValueError):
        train.checked_subdir(Path("/tmp/somewhere"), bad)


@pytest.mark.parametrize("good", ["c0-20261128T181500Z", "a", "A.b_c-d", "x" * 64, "run.1"])
def test_good_run_ids_stay_inside_their_folder(good, tmp_path):
    p = train.checked_subdir(tmp_path, good)
    assert p.parent == tmp_path.resolve() and p.name == good


def test_run_id_cannot_escape_through_a_symlinked_name(tmp_path):
    (tmp_path / "root").mkdir()
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "root" / "link").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="leaves"):
        train.checked_subdir(tmp_path / "root", "link")


def test_train_cli_refuses_a_bad_run_id(tmp_path):
    env = {"HOME": os.environ["HOME"], "PATH": "/usr/bin:/bin", "TINKER_TELEMETRY": "0"}
    p = subprocess.run([sys.executable, "-I", "-B", str(GYM / "train.py"), "--dry-run", "--run-id", "../../evil"],
                       capture_output=True, text=True, env=env, cwd=tmp_path)
    assert p.returncode == 2 and "run-id" in p.stderr


@pytest.mark.parametrize("name", ["TINKER_BASE_URL", "TINKER_API_KEY"])
def test_train_refuses_base_url_and_api_key(name, tmp_path):
    problems = train.preflight({**OK_ENV, name: "whatever-value"}, tmp_path)
    assert any(name in p for p in problems)
    assert not any("whatever-value" in p for p in problems)           # the value is never echoed


def test_importing_train_does_not_touch_sys_path():
    before = list(sys.path)
    spec = importlib.util.spec_from_file_location("_gym_train_again", GYM / "train.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert sys.path == before
    src = (GYM / "train.py").read_text()
    assert src.index("sys.path.insert") > src.index("def main(")


def test_run_ids_and_paths_stay_under_the_gym_home():
    assert train.make_run_id().startswith("c0-")
    assert train.RUNS_DIR == Path.home() / "valedia-data" / "tinker_gym" / "runs"
    assert train.DOWNLOAD_ROOT == Path.home() / "valedia-data" / "tinker.noindex"
    assert train.MAX_BYTES_PER_S <= 3_000_000
    assert train.centered([1.0, 0.0]) == [0.5, -0.5] and train.centered([0.3, 0.3]) == [0.0, 0.0]


def test_train_c0_runs_on_free_model_ids_only(tmp_path):
    """C0 has no cost cap and no ledger: any model id not on the exact free allowlist is refused (exit 2) before any client."""
    assert train.model_problem(train.DEFAULT_MODEL) is None
    assert train.model_problem("thinkingmachines/Inkling-2-Mini:peft:65536:free") is None
    for bad in ("thinkingmachines/Inkling-2-Mini", "thinkingmachines/Inkling-2-Mini:peft:65536", "free", ":free:x", "", None,
                "evil/Paid-Model:free", "thinkingmachines/Inkling-2-Mini:free"):     # a ':free' suffix alone is not enough
        assert train.model_problem(bad), bad
    assert train.FREE_MODEL_IDS == (train.DEFAULT_MODEL,)
    env = {"HOME": os.environ["HOME"], "PATH": "/usr/bin:/bin", "TINKER_TELEMETRY": "0"}
    for model in ("thinkingmachines/Inkling-2-Mini", "some/other-model:peft:1"):
        p = subprocess.run([sys.executable, "-I", "-B", str(GYM / "train.py"), "--dry-run", "--model", model],
                           capture_output=True, text=True, env=env, cwd=tmp_path)
        assert p.returncode == 2 and "free allowlist" in p.stderr, p.stderr[-300:]
        assert not (tmp_path / "runs").exists()
    src = (GYM / "train.py").read_text()
    assert src.index("model_problem(args.model)") < src.index("import tinker")      # refused before tinker is imported
