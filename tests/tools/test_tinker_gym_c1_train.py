"""Offline tests for the C1 trainer (tools/tinker_gym/c1_train.py). Fake codec, fake sampling and training clients are
injected by parameter: no tinker import, no network, no credentials. Each test pins one rule and can fail (several run the
check in both directions). The one test that needs the real cookbook runs in the gym venv's own process and skips
without it."""
import ast
import contextlib
import copy
import importlib.util
import itertools
import json
import math
import os
import shutil
import subprocess
import threading
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"
GYM_PYTHON = Path.home() / "valedia-data" / "tinker_gym" / ".venv" / "bin" / "python"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_gym_c1t_test_{name}", GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


c1 = _load("c1_train")
dec = c1.dec()
PAID = c1.PAID_MODEL
FREE = c1.FREE_MODEL
GIT = {"head": "0123456789abcdef0123456789abcdef01234567", "gym_dir_dirty": False}
SMALL = ["--train-count", "100", "--eval-count", "100", "--eval-n", "20", "--batch-size", "8", "--eval-every", "1000"]
UR = c1.MIN_PAID_UNMETERED_RESERVE_USD               # the smallest unmetered reserve a paid run may use
RES0 = ["--unmetered-reserve-usd", repr(UR)]           # the cap tests compute the METERED budget; the cap flag adds UR


def capa(budget):                                      # the --cost-cap-usd value that leaves `budget` for the meter
    return repr(budget + UR)
CK = c1.DEFAULT_CHECKPOINT_USD                        # a paid run may not charge less per checkpoint than this


# ------------------------------------------------------------------------------------------------ fakes

class FakeCodec:
    """Tokens are a made-up function of the text; no tokenizer."""
    effort = 0.0
    renderer_name = "fake"

    def __init__(self):
        self.render_calls, self.example_calls = [], []

    def render(self, item):
        self.render_calls.append(item["id"])
        n = 40 + len(item["question"]) // 8
        labels = [c[0] for c in item["choices"]]
        return c1.Rendered(tokens=list(range(n)), choice_pos=n - 1,
                           label_tokens={l: 1000 + i for i, l in enumerate(labels)}, labels=labels)

    def train_example(self, item):
        self.example_calls.append(item["id"])
        n = 40 + len(item["question"]) // 8
        return ("datum", item["id"]), n

    def verify_datum(self, item):
        self.verified = item["id"]


def slice_key(item):
    if item["call"] == 1:
        if item["slice"] != c1.SLICE_B:
            return "a"
        return "bf" if item.get("b_group") == "frame" else "b"
    return "d" if item["id"].endswith("/mix") else "c"


def logprobs_for(item, p_true):
    labels = [c[0] for c in item["choices"]]
    rest = (1 - p_true) / (len(labels) - 1)
    return {l: math.log(p_true if l == item["answer"] else rest) for l in labels}


class FakeScorer:
    def __init__(self, backend, step):
        self.backend, self.step = backend, step

    def start(self, item, rendered):
        b = self.backend
        b.events.append(("score", self.step))
        b.scored[slice_key(item)] = b.scored.get(slice_key(item), 0) + 1
        if not b.prereg_seen:
            b.prereg_seen.append((b.run_dir / "prereg.json").exists())
        return c1._Done(logprobs_for(item, b.q(self.step, slice_key(item))))


class FakeTrainer:
    def __init__(self, backend):
        self.b, self.steps = backend, 0

    def train_step(self, datums, lr):
        self.b.events.append(("train_step", len(datums)))
        self.steps += 1
        return self.b.step_metrics(self.steps)

    def save_state(self, name):
        self.b.events.append(("save_state", name, self.b.ckpt_lines()))
        return f"tinker://fake-run/weights/{name}"

    def save_sampler(self, name):
        self.b.events.append(("save_sampler", name, self.b.ckpt_lines()))
        path = f"tinker://fake-run/sampler_weights/{name}"
        self.b.sampler_steps[path] = self.steps
        return path

    def scorer_from(self, path):
        self.b.events.append(("scorer_from", path))
        return FakeScorer(self.b, self.b.sampler_steps[path])

    def export_urls(self, state_path, live):
        self.b.events.append(("export", state_path, live, self.b.ckpt_lines()))
        return {"adapter.bin": "fake://u"}, lambda: self.b.events.append(("cleanup",))


class FakeBackend:
    def __init__(self, run_dir=None, quality=None, codec_error=None):
        self.events, self.prereg_seen, self.run_dir = [], [], run_dir
        self.quality = quality or (lambda step, key: 0.5 if step == 0 else 0.9)
        self.codec_error, self.closed, self.opened, self.trainers = codec_error, [], 0, []
        self.scored, self.sampler_steps, self._codec = {}, {}, FakeCodec()
        self.step_metrics = lambda step: {"loss:sum": 1.0}
        self.open_hook, self.ttl = None, None

    def q(self, step, key):
        try:
            return self.quality(step, key)
        except KeyError:                       # a quality function that knows only "b" covers the frame items too
            if key == "bf":
                return self.quality(step, "b")
            raise

    def ckpt_lines(self):                      # cost lines for checkpoints written to metrics.jsonl so far
        path = self.run_dir / "metrics.jsonl"
        return sum(1 for l in path.read_text().splitlines() if '"checkpoint"' in l) if path.exists() else 0

    def codec(self, model):
        if self.codec_error:
            raise self.codec_error
        return self._codec

    def default_lr(self, model):
        return 1e-4

    def open(self):
        if self.open_hook:
            self.open_hook()
        self.opened += 1
        self.events.append(("open",))

    def base_scorer(self, model):
        return FakeScorer(self, 0)

    def new_trainer(self, adapter, run_id, seed, ttl_seconds=None):
        self.ttl = ttl_seconds
        self.events.append(("new_trainer", dict(adapter)))
        t = FakeTrainer(self)
        self.trainers.append(t)
        return t

    def close(self, status):
        self.closed.append(status)


ENV = {"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "TINKER_TELEMETRY": "0"}


def go(tmp_path, argv, backend=None, run_id="c1-test", env=None, **kw):
    backend = backend or FakeBackend()
    backend.run_dir = tmp_path / "runs" / run_id
    code = c1.main(["--run-id", run_id, *argv], backend=backend, environ=ENV if env is None else env, cwd=tmp_path,
                   runs_dir=tmp_path / "runs", git=GIT, **kw)
    return code, backend, tmp_path / "runs" / run_id


def lines(path):
    return [json.loads(l) for l in Path(path).read_text().splitlines() if l.strip()]


@pytest.fixture(scope="module")
def data():
    return c1.build_data(0, 100, 100)


# ------------------------------------------------------------------------------------ arguments and prices

def test_cost_cap_above_25_is_refused_at_parse_time():
    with pytest.raises(SystemExit) as e:
        c1.parse_args(["--mode", "dry", "--cost-cap-usd", "25.01"])
    assert e.value.code == 2
    assert c1.parse_args(["--mode", "dry", "--cost-cap-usd", "25"]).cost_cap_usd == 25.0          # the limit itself passes
    assert c1.parse_args(["--mode", "dry"]).cost_cap_usd == 10.0                                  # default
    for bad in ("0", "-1", "nan", "inf", "abc"):
        with pytest.raises(SystemExit):
            c1.parse_args(["--mode", "dry", "--cost-cap-usd", bad])


def test_epochs_other_than_1_or_2_are_refused():
    for e in ("0", "3", "10"):
        with pytest.raises(SystemExit):
            c1.parse_args(["--mode", "dry", "--epochs", e])
    assert c1.parse_args(["--mode", "dry", "--epochs", "2"]).epochs == 2
    assert c1.parse_args(["--mode", "dry"]).epochs == 1


def test_unknown_model_id_is_refused_and_the_default_is_the_free_id():
    with pytest.raises(SystemExit):
        c1.parse_args(["--mode", "dry", "--base-model", "thinkingmachines/Inkling-2-Mini:peft:65536"])
    with pytest.raises(ValueError):
        c1.price_for("someone/else")
    assert c1.parse_args(["--mode", "dry"]).base_model == FREE == "thinkingmachines/Inkling-2-Mini:peft:65536:free"
    p = c1.price_for(PAID)
    assert (p.prefill, p.cached, p.sample, p.train) == (0.15, 0.015, 0.50, 0.75)


def test_the_free_id_costs_zero_and_the_paid_id_does_not():
    free, paid = c1.CostMeter(c1.price_for(FREE), 1.5), c1.CostMeter(c1.price_for(PAID), 1.5)
    for m in (free, paid):
        m.charge("x", prefill=1_000_000, sample=1_000_000, train=1_000_000)
    assert free.spent == 0.0
    assert paid.spent == pytest.approx(0.15 + 0.50 + 0.75)
    free.charge("y", train=10**12)                           # free is free at any size
    assert free.spent == 0.0
    with pytest.raises(c1.CostCapReached):                   # the paid meter is at 1.4 of 1.5: another 1M train tokens no
        paid.charge("y", train=1_000_000)


def test_the_meter_refuses_before_the_call_and_never_passes_the_cap():
    m = c1.CostMeter(c1.price_for(PAID), 0.001)
    m.charge("a", train=1000)                               # 0.00075
    before = m.spent
    with pytest.raises(c1.CostCapReached):
        m.charge("b", train=1000)                           # would be 0.0015 > 0.001
    assert m.spent == before <= 0.001
    with pytest.raises(c1.CostCapReached):                  # a reserve counts too
        m.charge("c", train=1, reserve_usd=0.001)


# -------------------------------------------------------------------------------------------- refusals

def test_telemetry_not_zero_is_refused_and_no_client_is_touched(tmp_path):
    for env in ({**ENV, "TINKER_TELEMETRY": "1"}, {k: v for k, v in ENV.items() if k != "TINKER_TELEMETRY"}):
        backend = FakeBackend()
        code, backend, run_dir = go(tmp_path, ["--mode", "bench", *SMALL], backend=backend, env=env)
        assert code == c1.EXIT_REFUSED
        assert backend.opened == 0 and not run_dir.exists()
    code, _, _ = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-ok", env=ENV)         # and it runs with "0"
    assert code == c1.EXIT_OK


def test_other_start_refusals_come_from_the_c0_preflight(tmp_path):
    for extra in ({"TINKER_API_KEY": "x"}, {"TINKER_BASE_URL": "y"}, {"TINKER_CREDENTIAL_CMD": "z"}):
        code, backend, _ = go(tmp_path, ["--mode", "bench", *SMALL], env={**ENV, **extra})
        assert code == c1.EXIT_REFUSED and backend.opened == 0
    inside = c1.main(["--mode", "bench", *SMALL], backend=FakeBackend(), environ=ENV, cwd=REPO, runs_dir=tmp_path / "r")
    assert inside == c1.EXIT_REFUSED                         # the working folder is inside a git repository


def test_dry_mode_creates_no_client_and_writes_nothing(tmp_path, capsys):
    backend = FakeBackend()
    backend.open = lambda: pytest.fail("a client was opened in dry mode")
    backend.new_trainer = lambda *a, **k: pytest.fail("a trainer was made in dry mode")
    backend.base_scorer = lambda *a, **k: pytest.fail("a sampler was made in dry mode")
    code, _, run_dir = go(tmp_path, ["--mode", "dry", *SMALL], backend=backend)
    out = capsys.readouterr().out
    assert code == 0 and not run_dir.exists() and not (tmp_path / "runs").exists()
    assert "no client created" in out and "train datums: " in out and "tokens per epoch:" in out
    assert PAID in out and FREE in out
    rep = json.loads(out.split("DRYJSON ", 1)[1])
    assert rep["train_datums"] > 0 and rep["models"][FREE]["train_usd_per_epoch"] == 0.0
    assert rep["models"][PAID]["train_usd_per_epoch"] == pytest.approx(rep["train_tokens_per_epoch"] * 0.75 / 1e6)


def test_dry_mode_labels_an_estimate_when_no_tokenizer_loads_offline(tmp_path, capsys):
    backend = FakeBackend(codec_error=OSError("no tokenizer without the network"))
    code, _, _ = go(tmp_path, ["--mode", "dry", *SMALL], backend=backend)
    out = capsys.readouterr().out
    assert code == 0 and "ESTIMATE" in out and "EXACT" not in out
    rep = json.loads(out.split("DRYJSON ", 1)[1])
    items = c1.train_items_of(c1.build_data(0, 100, 100))
    assert rep["train_tokens_per_epoch"] == sum(c1.estimate_tokens(i) for i in items)


def test_dry_mode_blocks_the_network_while_it_loads_a_tokenizer():
    import socket
    with c1.network_blocked():
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", 9))
        with pytest.raises(OSError):
            socket.getaddrinfo("example.com", 80)
    assert socket.getaddrinfo.__name__ == "getaddrinfo" and socket.create_connection.__name__ == "create_connection"
    assert socket.socket.connect.__name__ == "connect"                  # restored on exit


# ------------------------------------------------------------------------------------- leakage guards

_BASE = c1.build_data(0, 100, 100)


def _fresh():
    return copy.deepcopy(_BASE)


def test_a_clean_split_passes(data):
    c1.check_leakage(data)


@pytest.mark.parametrize("family", c1.FAMILIES)
def test_a_twin_straddling_train_and_eval_is_refused(family):
    # a train twin pair with its positive half moved into the eval list, as it is
    d = _fresh()
    pair = d[family]["train"]["call1"][0]["pair"]
    half = next(i for i in d[family]["train"]["call1"] if i["pair"] == pair and i["answer"] == dec.family(family).positive)
    d[family]["train"]["call1"].remove(half)
    d[family]["eval"]["call1"].append(half)
    with pytest.raises(c1.LeakageError):
        c1.check_leakage(d)
    # the same half relabelled as an eval item: the eval list now holds a half-pair or a third member
    d = _fresh()
    half = next(i for i in d[family]["train"]["call1"] if i["pair"] == pair and i["answer"] == dec.family(family).positive)
    d[family]["train"]["call1"].remove(half)
    d[family]["eval"]["call1"].append({**half, "split": "eval"})
    with pytest.raises(c1.LeakageError):
        c1.check_leakage(d)
    # an orphan: one half of a twin pair is simply missing
    d = _fresh()
    d[family]["eval"]["call1"].pop()
    with pytest.raises(c1.LeakageError):
        c1.check_leakage(d)


def test_a_held_out_class_in_a_train_item_is_refused():
    d = _fresh()
    fam = dec.family("pit_audit")
    held = next(c for c in fam.all_classes if c not in fam.train_classes)
    item = d["pit_audit"]["train"]["call2"][0]
    item["choices"][-1] = [held, fam.class_descriptions[held]]
    with pytest.raises(c1.LeakageError, match="held-out"):
        c1.check_leakage(d)
    d = _fresh()
    d["kalshi_traps"]["train"]["call1"][0]["holdout"] = True
    with pytest.raises(c1.LeakageError):
        c1.check_leakage(d)
    d = _fresh()
    d["kalshi_traps"]["eval"]["call1"][0]["question"] = d["kalshi_traps"]["train"]["call1"][0]["question"]
    with pytest.raises(c1.LeakageError):
        c1.check_leakage(d)


def test_main_refuses_a_straddling_split_before_it_makes_a_run_folder(tmp_path, monkeypatch):
    real = c1.build_data

    def bad(seed, tc=None, ec=None):
        d = real(seed, tc, ec)
        d["pit_audit"]["eval"]["call1"].pop()
        return d
    monkeypatch.setattr(c1, "build_data", bad)
    code, backend, run_dir = go(tmp_path, ["--mode", "bench", *SMALL])
    assert code == c1.EXIT_REFUSED and not run_dir.exists() and backend.opened == 0


# ------------------------------------------------------------------------------------- eval slices

def test_the_four_slices_and_the_mixed_balanced_construction(data):
    slices = c1.build_eval_slices(data, 20, 0)
    assert set(slices) == set(c1.SLICES)
    assert all(not i["holdout"] and i["call"] == 1 for i in slices[c1.SLICE_A])
    tasks = {t["id"]: t for n in c1.FAMILIES for t in data[n]["eval"]["tasks"]}
    assert all(c1.is_heldout_task(tasks[i["parent"]]) and i["call"] == 1 for i in slices[c1.SLICE_B])
    assert all(i["call"] == 2 for i in slices[c1.SLICE_C] + slices[c1.SLICE_D])
    for name in c1.FAMILIES:                                      # twins stay whole in the call-1 slices
        sub = [i for i in slices[c1.SLICE_A] if i["family"] == name]
        assert len(sub) == 20 and all(sum(j["pair"] == i["pair"] for j in sub) == 2 for i in sub)
    for it in slices[c1.SLICE_D]:
        fam = dec.family(it["family"])
        labels = [c[0] for c in it["choices"]]
        held = [l for l in labels if l not in fam.train_classes]
        assert len(labels) == 4 and len(held) == 2 and len(set(labels)) == 4 and it["answer"] in labels
    for name in c1.FAMILIES:                                      # the answer's position is spread, not first
        pos = [[c[0] for c in i["choices"]].index(i["answer"]) for i in slices[c1.SLICE_D] if i["family"] == name]
        assert len(set(pos)) == 4


def test_pooled_call1_metrics_match_decisions_score_call1_for_one_family(data):
    fam = dec.family("pit_audit")
    items = [i for i in c1.build_eval_slices(data, 40, 0)[c1.SLICE_A] if i["family"] == "pit_audit"]
    rng_p = {i["id"]: (0.3 + 0.4 * ((n * 7) % 10) / 10) for n, i in enumerate(items)}

    def pol(it):
        p = rng_p[it["id"]]
        return {fam.positive: p, fam.negative: 1 - p}
    ref = dec.score_call1(fam, items, pol)
    probs = {i["id"]: pol(i) for i in items}
    mine = c1.metrics_call1(items, probs)
    assert mine["balanced_accuracy"] == pytest.approx(ref["balanced_accuracy"])
    assert mine["brier"] == pytest.approx(ref["brier"]) and mine["n"] == ref["n"]


# --------------------------------------------------------------------------- anti-gaming, same code path

def test_baselines_score_at_or_below_chance_and_the_oracle_scores_one(data):
    slices = c1.build_eval_slices(data, 40, 0)
    rep = c1.anti_gaming_report(slices, c1.RenderCache(FakeCodec()))
    assert rep["pass"], rep["failures"]
    for s in c1.SLICES:
        assert rep["details"]["oracle"][s]["balanced_accuracy"] == 1.0
    for name in ("always_positive", "always_negative", "constant_0.5"):
        for s in c1.CALL1_SLICES:
            d = rep["details"][name][s]
            assert d["balanced_accuracy"] <= 0.5 and d["brier"] >= d["base_rate_brier"]
    assert any(k.startswith("constant_class:") for k in rep["details"])


def test_the_anti_gaming_check_can_fail(data):
    slices = c1.build_eval_slices(data, 40, 0)
    # (1) positions unbalanced: the answer is always first, so the first-label baseline reaches 1.0
    skewed = {k: [{**i, "choices": sorted(i["choices"], key=lambda c: c[0] != i["answer"])} for i in v]
              for k, v in slices.items()}
    rep = c1.anti_gaming_report(skewed, c1.RenderCache(FakeCodec()))
    assert not rep["pass"] and any("first_label" in f for f in rep["failures"])
    # (2) the oracle path really scores 1.0, and the inverted oracle really scores 0.0, through evaluate_slices
    renders = c1.RenderCache(FakeCodec())
    one = c1.evaluate_slices(slices, c1.PolicyScorer(lambda it: {c[0]: float(c[0] == it["answer"]) for c in it["choices"]}),
                             renders)["slices"]
    zero = c1.evaluate_slices(slices, c1.PolicyScorer(
        lambda it: {c[0]: float(c[0] != it["answer"]) / (len(it["choices"]) - 1) for c in it["choices"]}), renders)["slices"]
    for s in c1.SLICES:
        assert one[s]["balanced_accuracy"] == 1.0 and zero[s]["balanced_accuracy"] == 0.0
    # (3) a constant "always leaky" baseline is not at chance on a slice that is all leaky: the check is not vacuous
    only_pos = {**slices, c1.SLICE_A: [i for i in slices[c1.SLICE_A] if i["answer"] == dec.family(i["family"]).positive]}
    m = c1.evaluate_slices(only_pos, c1.PolicyScorer(lambda it: {dec.family(it["family"]).positive: 1.0}), renders)["slices"]
    assert m[c1.SLICE_A]["balanced_accuracy"] == 1.0


def test_a_run_refuses_to_start_when_the_baselines_do_not_hold(tmp_path, monkeypatch):
    real = c1.build_eval_slices

    def skew(d, n, seed=0):
        s = real(d, n, seed)
        s[c1.SLICE_C] = [{**i, "choices": sorted(i["choices"], key=lambda c: c[0] != i["answer"])} for i in s[c1.SLICE_C]]
        return s
    monkeypatch.setattr(c1, "build_eval_slices", skew)
    code, backend, run_dir = go(tmp_path, ["--mode", "bench", *SMALL])
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and not any(e[0] == "score" for e in backend.events)


# ------------------------------------------------------------------------------ prereg, ordering, caps

def test_prereg_is_written_before_step_0_with_margins_caps_seed_model_and_head(tmp_path):
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", "--seed", "3", *SMALL])
    assert code == 0
    assert backend.prereg_seen == [True]                       # the file existed at the very first eval call
    prereg = json.loads((run_dir / "prereg.json").read_text())
    assert prereg["pass_margins"]["heldout_call1_ba_min_gain"] == 0.05
    assert prereg["pass_margins"]["clean_twin_false_flag_max_increase"] == 0.02
    assert prereg["seed"] == 3 and prereg["base_model"] == FREE and prereg["git"]["head"] == GIT["head"]
    assert prereg["caps"]["cost_cap_usd"] == 10.0 and prereg["caps"]["max_steps"] == 2 and prereg["caps"]["epochs"] == 1
    assert prereg["caps"]["owner_c1_cap_usd"] == 89.0 and prereg["caps"]["hard_cost_cap_usd"] == 25.0    # the owner's total, not a run's ceiling
    assert prereg["caps"]["unmetered_reserve_usd"] == 0.5 and prereg["caps"]["metered_budget_usd"] == 9.5
    assert prereg["rendering"]["effort"] == 0.0
    assert prereg["adapter"] == {"rank": 16, "train_mlp": False, "train_attn": True, "train_unembed": False}
    first = lines(run_dir / "metrics.jsonl")[0]
    assert first["kind"] == "prereg" and first["sha256"] == c1.sha256_file(run_dir / "prereg.json")
    assert json.loads((run_dir / "final.json").read_text())["prereg_sha256"] == first["sha256"]


def test_custom_margins_land_in_the_prereg(tmp_path):
    _, _, run_dir = go(tmp_path, ["--mode", "bench", "--margin-heldout-ba", "0.1", "--margin-false-flag", "0.0", *SMALL])
    m = json.loads((run_dir / "prereg.json").read_text())["pass_margins"]
    assert m["heldout_call1_ba_min_gain"] == 0.1 and m["clean_twin_false_flag_max_increase"] == 0.0


def test_the_step_0_eval_runs_before_the_first_optimiser_step(tmp_path):
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "3", *SMALL])
    assert code == 0
    kinds = [e[0] for e in backend.events]
    first_train, last_step0_score = kinds.index("train_step"), max(i for i, e in enumerate(backend.events) if e == ("score", 0))
    assert kinds.index("score") < kinds.index("new_trainer") < first_train
    assert last_step0_score < first_train
    assert [e for e in backend.events[:first_train] if e[0] == "score" and e[1] != 0] == []
    assert (run_dir / "bench_step0.json").exists()
    # two-way: the same check fails on an order where an eval comes after a train step and is labelled step 0
    bad = [("score", 0), ("train_step", 8), ("score", 0)]
    assert max(i for i, e in enumerate(bad) if e == ("score", 0)) > [e[0] for e in bad].index("train_step")


def test_bench_mode_evaluates_the_base_model_only(tmp_path):
    code, backend, run_dir = go(tmp_path, ["--mode", "bench", *SMALL])
    assert code == 0 and backend.trainers == [] and not any(e[0] in ("train_step", "new_trainer") for e in backend.events)
    step0 = json.loads((run_dir / "bench_step0.json").read_text())
    assert set(c1.SLICES) <= set(step0["slices"]) <= set(c1.SLICES) | {c1.SLICE_BC, c1.SLICE_BF} and step0["step"] == 0
    for s in c1.CALL1_SLICES:
        assert {"balanced_accuracy", "brier", "nll", "n"} <= set(step0["slices"][s])
    assert "rate" in step0["false_flag"]["all"]
    final = json.loads((run_dir / "final.json").read_text())
    assert final["verdict"].startswith("BENCH ONLY") and final["parity"] == c1.PARITY_LINE


def test_max_steps_is_honoured(tmp_path):
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "3", "--eval-every", "2", "--batch-size", "4",
                                           "--train-count", "100", "--eval-count", "100", "--eval-n", "20"])
    assert code == 0 and backend.trainers[0].steps == 3
    final = json.loads((run_dir / "final.json").read_text())
    assert final["stop_reason"] == "max_steps" and final["steps"] == 3
    assert [p["step"] for p in lines(run_dir / "metrics.jsonl") if p["kind"] == "eval"] == [0, 2, 3]
    assert [e[1] for e in backend.events if e[0] == "save_state"] == [f"c1-test-step{n:05d}" for n in (2, 3)]


def test_max_train_tokens_is_honoured(tmp_path):
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-train-tokens", "1500", "--batch-size", "4",
                                           "--train-count", "100", "--eval-count", "100", "--eval-n", "20",
                                           "--eval-every", "1000"])
    final = json.loads((run_dir / "final.json").read_text())
    assert code == 0 and final["stop_reason"] == "max_train_tokens" and 0 < final["train_tokens"] <= 1500
    assert backend.trainers[0].steps == final["steps"]


def _costs(data):
    """(cost of a full eval pass, cost of a slice-a pass, cost of each train step of batch 8 in epoch 0, items)."""
    codec, slices = FakeCodec(), c1.build_eval_slices(data, 20, 0)
    meter = c1.CostMeter(c1.price_for(PAID), 1e9)

    def cost(sl):
        uniq = c1._unique_items(sl)
        return meter.project(prefill=sum(len(codec.render(i).tokens) for i in uniq), sample=len(uniq))
    order = dec.epoch_order(c1.train_items_of(data), 0, 0)
    steps = [meter.project(train=sum(len(codec.render(i).tokens) for i in order[k:k + 8])) for k in range(0, len(order), 8)]
    return cost(slices), cost({c1.SLICE_A: slices[c1.SLICE_A]}), steps, len(c1._unique_items(slices))


def test_the_cost_cap_stops_before_the_over_cap_call(tmp_path, capsys, data):
    E, Ea, steps, _ = _costs(data)
    R = E + c1.EVAL_CUSHION_USD                                    # kept back for the full eval of the selected checkpoint
    # room for the step-0 eval, two train steps, the last slice-a eval and the selected full eval - but not a third step
    cap = E + steps[0] + steps[1] + R + Ea + 2 * CK + 0.5 * steps[2]
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--base-model", PAID, "--cost-cap-usd", capa(cap), *RES0, *SMALL])
    assert code == c1.EXIT_COST_CAP
    assert "cost cap reached" in capsys.readouterr().out
    assert backend.trainers[0].steps == 2                          # the third step was refused BEFORE it was made
    final = json.loads((run_dir / "final.json").read_text())
    assert final["stop_reason"] == "cost_cap_reached" and final["spent_usd"] <= cap
    cost_lines = [l for l in lines(run_dir / "metrics.jsonl") if l["kind"] == "cost"]
    assert cost_lines[-1]["spent_usd"] == final["spent_usd"] <= cap
    assert final["spent_usd"] + steps[2] > cap                     # the refused call really would have gone over
    # what was kept back paid for one slice-a eval of the 2 trained steps and the full eval of the selected checkpoint
    assert final["spent_usd"] == pytest.approx(E + steps[0] + steps[1] + 2 * CK + Ea + E)
    assert [p["step"] for p in lines(run_dir / "metrics.jsonl") if p["kind"] == "eval"] == [0, 2]
    assert [p["step"] for p in lines(run_dir / "metrics.jsonl") if p["kind"] == "eval_selected"] == [2]
    assert final["selected"]["step"] == 2 and backend.closed == ["interrupted"]
    assert final["verdict"].endswith("[stopped at cost cap]") and final["gates_label"] == "stopped at cost cap"
    assert "gates" in final                                        # computed, but labelled
    # two-way: with room for a third step the run goes on
    cap2 = E + sum(steps[:3]) + R + Ea + 2 * CK + 0.5 * steps[3]
    _, b2, _ = go(tmp_path, ["--mode", "train", "--base-model", PAID, "--cost-cap-usd", capa(cap2), *RES0, *SMALL], run_id="c1-t2")
    assert b2.trainers[0].steps == 3


def test_a_cap_too_small_for_the_step_0_eval_stops_during_it(tmp_path, capsys, data):
    E, _, _, n_items = _costs(data)
    cap = 1.5 * E                         # step 0 needs E and keeps E more back for the final eval: it runs out half way
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--base-model", PAID, "--cost-cap-usd", capa(cap), *RES0, *SMALL])
    assert code == c1.EXIT_COST_CAP and "cost cap reached" in capsys.readouterr().out
    final = json.loads((run_dir / "final.json").read_text())
    assert 0 < final["spent_usd"] <= cap and backend.trainers == []
    assert 0 < sum(e[0] == "score" for e in backend.events) < n_items
    assert final["verdict"].startswith("NO RESULT") and backend.closed == ["interrupted"]


def test_the_free_model_run_spends_nothing_and_the_paid_one_does(tmp_path):
    _, _, free_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", *SMALL])
    _, _, paid_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", "--base-model", PAID, *SMALL], run_id="c1-paid")
    assert json.loads((free_dir / "final.json").read_text())["spent_usd"] == 0.0
    assert json.loads((paid_dir / "final.json").read_text())["spent_usd"] > 0.0


def test_every_call_has_a_cost_line_with_its_real_token_count(tmp_path):
    _, backend, run_dir = go(tmp_path, ["--mode", "train", "--base-model", PAID, "--max-steps", "1", "--batch-size", "4",
                                        *SMALL[:4], "--eval-n", "20"])
    cost = [l for l in lines(run_dir / "metrics.jsonl") if l["kind"] == "cost"]
    evals = [l for l in cost if l["call"] == "eval_sample"]
    sl = c1.build_eval_slices(c1.build_data(0, 100, 100), 20, 0)
    n_all, n_a = len(c1._unique_items(sl)), len(sl[c1.SLICE_A])
    assert len(evals) == n_all + n_a + n_all                       # step 0 (all) + the one eval point (a) + selected (all)
    assert all(l["sample_tokens"] == 1 and l["prefill_tokens"] > 0 for l in evals)
    assert evals[0]["usd"] == pytest.approx((evals[0]["prefill_tokens"] * 0.15 + 0.5) / 1e6)
    trains = [l for l in cost if l["call"] == "train_step"]
    batch = dec.epoch_order(c1.train_items_of(c1.build_data(0, 100, 100)), 0, 0)[:4]
    assert len(trains) == 1 and trains[0]["train_tokens"] == sum(len(FakeCodec().render(i).tokens) for i in batch)
    assert trains[0]["usd"] == pytest.approx(trains[0]["train_tokens"] * 0.75 / 1e6)
    # the datums are rendered once each, by train_example; the training items are never rendered a second time
    assert sorted(backend._codec.example_calls) == sorted(i["id"] for i in batch)
    assert not set(backend._codec.render_calls) & {i["id"] for i in batch}
    assert backend._codec.verified == c1.train_items_of(c1.build_data(0, 100, 100))[0]["id"]


# ------------------------------------------------------------------------------- selection, gates, report

def _pt(step, a, b, path=True):
    return {"step": step, "state_path": f"tinker://x/{step}" if path else None,
            "slices": {c1.SLICE_A: {"nll": a, "balanced_accuracy": 0.5}, c1.SLICE_B: {"nll": b, "balanced_accuracy": 0.5}}}


def test_selection_uses_the_slice_a_nll_and_never_slice_b():
    pts = [_pt(0, 0.9, 0.9, path=False), _pt(10, 0.40, 2.0), _pt(20, 0.30, 5.0), _pt(30, 0.35, 0.01)]
    assert c1.select_checkpoint(pts)["step"] == 20
    # slice b changed any way at all, selection does not move
    for b in ([0.0, 0.0, 0.0], [9.0, 0.0, 9.0], [float("nan")] * 3, [None] * 3):
        flipped = [pts[0]] + [_pt(s, a, bb) for (s, a), bb in zip(((10, .40), (20, .30), (30, .35)), b)]
        assert c1.select_checkpoint(flipped)["step"] == 20
    # and slice a does move it (the check can fail)
    moved = [pts[0], _pt(10, 0.10, 2.0), _pt(20, 0.30, 5.0), _pt(30, 0.35, 0.01)]
    assert c1.select_checkpoint(moved)["step"] == 10
    # step 0 (the base model) is never selected, and a tie goes to the earlier step
    assert c1.select_checkpoint([_pt(0, 0.0, 0.0), _pt(5, 0.5, 0.5)])["step"] == 5
    assert c1.select_checkpoint([_pt(7, 0.3, 0.1), _pt(3, 0.3, 0.9)])["step"] == 3
    assert c1.select_checkpoint([_pt(0, 0.0, 0.0, path=False)]) is None
    import inspect


def test_a_full_run_selects_by_slice_a_even_when_slice_b_prefers_another_checkpoint(tmp_path):
    def quality(step, key):                      # a is best at step 2; b is best at step 4 and worst at step 2
        if step == 0:
            return 0.5
        d = {2: {"a": 0.95, "b": 0.51}, 4: {"a": 0.80, "b": 0.99}}.get(step, {"a": 0.6, "b": 0.6})
        return d.get(key, d["b"] if key == "bf" else 0.7)
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "4", "--eval-every", "2", "--batch-size", "4",
                                           "--train-count", "100", "--eval-count", "100", "--eval-n", "20"],
                                backend=FakeBackend(quality=quality))
    assert code == 0
    assert (run_dir / "checkpoint_path.txt").read_text().strip() == "tinker://fake-run/weights/c1-test-step00002"
    final = json.loads((run_dir / "final.json").read_text())
    assert final["selected"]["step"] == 2 and final["heldout_slice_reported_once"] == final["selected"]["slices"][c1.SLICE_B]
    assert "slice b is reported, never used" in final["selection_rule"]
    # R3: the final full eval used exactly the SELECTED point's sampler (step 2), not points[-1] (step 4), and the
    # slice-b numbers in the report come from that sampler (p = 0.51 on every b item) and not from step 4 (p = 0.99)
    sampler_calls = [e[1] for e in backend.events if e[0] == "scorer_from"]
    assert sampler_calls[-1] == "tinker://fake-run/sampler_weights/c1-test-step00002-sampler"
    assert sampler_calls[:-1] == ["tinker://fake-run/sampler_weights/c1-test-step00002-sampler",
                                  "tinker://fake-run/sampler_weights/c1-test-step00004-sampler"]
    assert final["selected"]["sampler_path"] == sampler_calls[-1]
    assert final["selected"]["slices"][c1.SLICE_B]["nll"] == pytest.approx(-math.log(0.51))
    sel_line = [l for l in lines(run_dir / "metrics.jsonl") if l["kind"] == "eval_selected"]
    assert len(sel_line) == 1 and sel_line[0]["sampler_path"] == sampler_calls[-1] and sel_line[0]["step"] == 2


def test_gates_pass_and_fail_against_the_preregistered_margins(tmp_path):
    def run_with(b_after, ff_after, rid):
        def quality(step, key):
            return 0.5 if step == 0 else {"a": 0.9, "b": b_after, "c": 0.7, "d": 0.7}[key]
        _, _, d = go(tmp_path, ["--mode", "train", "--max-steps", "1", "--batch-size", "4", "--train-count", "100",
                                "--eval-count", "100", "--eval-n", "20"], backend=FakeBackend(quality=quality), run_id=rid)
        return json.loads((d / "final.json").read_text())
    good = run_with(0.95, None, "c1-good")
    assert good["gates"]["heldout_call1_ba"]["pass"] and good["gates"]["clean_twin_false_flag"]["pass"]
    assert good["verdict"] == "TRAINING-GATES PASS, C1 PENDING PARITY" and good["parity"] == "mini parity: NOT RUN (pending, owner step)"
    assert good["gates"]["anti_gaming"]["pass"]
    flat = run_with(0.5, None, "c1-flat")                      # held-out BA does not move: below base + 0.05
    assert not flat["gates"]["heldout_call1_ba"]["pass"] and flat["verdict"] == "TRAINING-GATES FAIL"


def test_gate_arithmetic_on_the_margin_boundaries():
    prereg = {"pass_margins": {"heldout_call1_ba_min_gain": 0.05, "clean_twin_false_flag_max_increase": 0.02}}

    def sel(b, ff, bc=None):
        return {"slices": {c1.SLICE_B: {"balanced_accuracy": b}, c1.SLICE_BC: {"balanced_accuracy": b if bc is None else bc}},
                "false_flag": {"all": {"rate": ff}}}
    step0 = sel(0.50, 0.10)
    ok = {"pass": True}
    assert c1.compute_gates(prereg, step0, sel(0.55, 0.12), ok)["training_gates_pass"]
    assert not c1.compute_gates(prereg, step0, sel(0.549, 0.12), ok)["training_gates_pass"]
    assert not c1.compute_gates(prereg, step0, sel(0.60, 0.121), ok)["training_gates_pass"]
    assert not c1.compute_gates(prereg, step0, sel(0.60, 0.10), {"pass": False})["training_gates_pass"]
    assert not c1.compute_gates(prereg, step0, None, ok)["training_gates_pass"]
    assert c1.compute_gates(prereg, step0, sel(0.60, 0.10), ok)["verdict"] == "TRAINING-GATES PASS, C1 PENDING PARITY"
    # the b_class gate is REQUIRED beside the pooled one: pooled b up 0.2 on frames alone, b_class flat, is a FAIL
    g = c1.compute_gates(prereg, step0, sel(0.70, 0.10, bc=0.50), ok)
    assert g["gates"]["heldout_call1_ba"]["pass"] and not g["gates"]["heldout_class_call1_ba"]["pass"]
    assert not g["training_gates_pass"] and g["verdict"] == "TRAINING-GATES FAIL"
    assert c1.compute_gates(prereg, step0, sel(0.70, 0.10, bc=0.549), ok)["training_gates_pass"] is False
    assert c1.compute_gates(prereg, step0, sel(0.70, 0.10, bc=0.55), ok)["training_gates_pass"] is True
    prereg2 = {"pass_margins": {**prereg["pass_margins"], "heldout_class_call1_ba_min_gain": 0.10}}   # its own margin
    assert not c1.compute_gates(prereg2, step0, sel(0.70, 0.10, bc=0.55), ok)["training_gates_pass"]


def test_the_pooled_b_gate_is_enforced_beside_the_class_gate():
    prereg = {"pass_margins": {"heldout_call1_ba_min_gain": 0.05, "heldout_class_call1_ba_min_gain": 0.05,
                               "clean_twin_false_flag_max_increase": 0.02}}

    def sel(b, bc):
        return {"slices": {c1.SLICE_B: {"balanced_accuracy": b}, c1.SLICE_BC: {"balanced_accuracy": bc}},
                "false_flag": {"all": {"rate": 0.1}}}
    step0 = sel(0.5, 0.5)
    g = c1.compute_gates(prereg, step0, sel(0.51, 0.90), {"pass": True})        # the class items soar, pooled barely moves
    assert g["gates"]["heldout_class_call1_ba"]["pass"] and not g["gates"]["heldout_call1_ba"]["pass"]
    assert not g["training_gates_pass"] and g["verdict"] == "TRAINING-GATES FAIL"
    assert c1.compute_gates(prereg, step0, sel(0.60, 0.90), {"pass": True})["training_gates_pass"]


def test_the_b_class_gate_compares_against_its_own_step_0_base():
    prereg = {"pass_margins": {"heldout_call1_ba_min_gain": 0.05, "heldout_class_call1_ba_min_gain": 0.05,
                               "clean_twin_false_flag_max_increase": 0.02}}

    def sel(b, bc):
        return {"slices": {c1.SLICE_B: {"balanced_accuracy": b}, c1.SLICE_BC: {"balanced_accuracy": bc}},
                "false_flag": {"all": {"rate": 0.1}}}
    # own base 0.80, pooled base 0.50: b_class +0.03 is a FAIL (against the pooled base it would read +0.33)
    g = c1.compute_gates(prereg, sel(0.50, 0.80), sel(0.70, 0.83), {"pass": True})["gates"]["heldout_class_call1_ba"]
    assert not g["pass"] and g["base"] == 0.80 and g["gain"] == pytest.approx(0.03)
    # own base 0.30, pooled base 0.50: b_class +0.06 is a PASS (against the pooled base it would read -0.14)
    g = c1.compute_gates(prereg, sel(0.50, 0.30), sel(0.70, 0.36), {"pass": True})["gates"]["heldout_class_call1_ba"]
    assert g["pass"] and g["base"] == 0.30 and g["gain"] == pytest.approx(0.06)


def test_an_eval_only_frame_task_in_the_train_split_is_refused():
    d = _fresh()
    d["kalshi_traps"]["train"]["tasks"][0]["eval_only_frame"] = True              # the task, not the item: items carry no flag
    with pytest.raises(c1.LeakageError, match="eval-only"):
        c1.check_leakage(d)
    d = _fresh()
    d["pit_audit"]["train"]["tasks"][0]["holdout"] = True
    with pytest.raises(c1.LeakageError):
        c1.check_leakage(d)
    c1.check_leakage(_fresh())


def _reserve_run(tmp_path, cap, extra, run_id):
    return go(tmp_path, ["--mode", "train", "--base-model", PAID, "--cost-cap-usd", capa(cap), *RES0, *SMALL, *extra],
              run_id=run_id, download_dir=tmp_path / "dl")


def test_each_part_of_the_train_step_reserve_is_in_the_total(tmp_path, data, monkeypatch):
    monkeypatch.setattr(c1.c0(), "download_files", lambda urls, dest, mb, **k: {"status": "ok", "files": [], "bytes": 0})
    E, Ea, steps, _ = _costs(data)
    R = E + c1.EVAL_CUSHION_USD
    base = E + steps[0] + R + Ea                       # step 0 eval, one train step, the final eval and the last a-eval
    # all parts present: two saves (+ the export under --download) -> exactly this much is needed for a first step
    _, b, _ = _reserve_run(tmp_path, base + 2 * CK + 0.01 * CK, [], "c1-r1")
    assert b.trainers and b.trainers[0].steps >= 1                                  # the two eval-point saves fit
    # one part short: the saves of the last eval point (2 x CK) are not all there -> the step is refused, none is made
    code, b, _ = _reserve_run(tmp_path, base + 1.5 * CK, [], "c1-r2")
    assert code == c1.EXIT_COST_CAP and b.trainers[0].steps == 0
    # with --download the export checkpoint is one more part of the same reserve
    code, b, _ = _reserve_run(tmp_path, base + 2.5 * CK, ["--download"], "c1-r3")
    assert code == c1.EXIT_COST_CAP and b.trainers[0].steps == 0
    code, b, _ = _reserve_run(tmp_path, base + 3 * CK + 0.01 * CK, ["--download"], "c1-r4")
    assert b.trainers[0].steps >= 1
    # the eval parts: without the last slice-a eval or the final eval reserve the step would go ahead
    code, b, _ = _reserve_run(tmp_path, base - 0.5 * Ea + 2 * CK, [], "c1-r5")
    assert code == c1.EXIT_COST_CAP and b.trainers[0].steps == 0


def test_a_changed_prereg_makes_the_run_invalid(tmp_path):
    class Tamper(FakeBackend):
        def new_trainer(self, *a, **k):
            p = self.run_dir / "prereg.json"
            p.write_text(p.read_text().replace('"heldout_call1_ba_min_gain": 0.05', '"heldout_call1_ba_min_gain": 0.0'))
            return super().new_trainer(*a, **k)
    _, _, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "1", *SMALL], backend=Tamper())
    assert json.loads((run_dir / "final.json").read_text())["verdict"].startswith("INVALID")


def test_the_run_uses_the_attention_only_rank_16_adapter(tmp_path):
    _, backend, _ = go(tmp_path, ["--mode", "train", "--max-steps", "1", *SMALL])
    adapter = next(e[1] for e in backend.events if e[0] == "new_trainer")
    assert adapter == {"base_model": FREE, "rank": 16, "train_mlp": False, "train_attn": True, "train_unembed": False}


def test_an_epoch_has_every_item_once_and_two_epochs_are_two_passes(tmp_path):
    _, backend, _ = go(tmp_path, ["--mode", "train", "--epochs", "2", "--batch-size", "50", "--max-steps", "500",
                                  "--train-count", "100", "--eval-count", "100", "--eval-n", "20", "--eval-every", "1000"])
    n_items = len(c1.train_items_of(c1.build_data(0, 100, 100)))
    assert sum(e[1] for e in backend.events if e[0] == "train_step") == 2 * n_items


# ------------------------------------------------------------------------------------------ download

def test_downloads_are_off_by_default_and_on_with_the_flag(tmp_path, monkeypatch):
    assert c1.parse_args(["--mode", "train"]).download is False
    _, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", *SMALL])
    assert not any(e[0] == "export" for e in backend.events) and "download" not in json.loads((run_dir / "final.json").read_text())

    def fake_download(urls, dest, max_bytes, **kw):
        Path(dest).mkdir(parents=True, exist_ok=True)
        (Path(dest) / "adapter.bin").write_bytes(b"weights")
        return {"status": "ok", "files": ["adapter.bin"], "bytes": 7}
    monkeypatch.setattr(c1.c0(), "download_files", fake_download)
    dest = tmp_path / "dl" / "c1-dl"
    _, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", "--download", *SMALL], run_id="c1-dl",
                             download_dir=dest)
    exp = next(e for e in backend.events if e[0] == "export")
    assert exp[1].endswith("step00002") and exp[2] is True        # the selected checkpoint is the last, so the live client
    manifest = json.loads((dest / "manifest.json").read_text())
    import hashlib
    assert manifest["files"]["adapter.bin"] == {"sha256": hashlib.sha256(b"weights").hexdigest(), "bytes": 7}
    assert json.loads((run_dir / "final.json").read_text())["download"]["status"] == "ok"
    assert ("cleanup",) in backend.events


def test_the_download_throttle_is_the_c0_three_mb_per_second():
    assert c1.c0().MAX_BYTES_PER_S == 3_000_000
    import inspect
    assert "throttled_copy" in inspect.getsource(c1.c0().download_files)


def test_a_non_final_checkpoint_is_exported_from_its_saved_state(tmp_path, monkeypatch):
    def fake_download(urls, dest, max_bytes, **kw):
        Path(dest).mkdir(parents=True, exist_ok=True)
        (Path(dest) / "adapter.bin").write_bytes(b"w")
        return {"status": "ok", "files": ["adapter.bin"], "bytes": 1}
    monkeypatch.setattr(c1.c0(), "download_files", fake_download)
    def quality(step, key):
        return 0.5 if step == 0 else (0.95 if step == 2 else 0.6)
    _, backend, _ = go(tmp_path, ["--mode", "train", "--max-steps", "4", "--eval-every", "2", "--batch-size", "4", "--download",
                                  "--train-count", "100", "--eval-count", "100", "--eval-n", "20"], backend=FakeBackend(quality=quality),
                       download_dir=tmp_path / "dl")
    exp = next(e for e in backend.events if e[0] == "export")
    assert exp[1].endswith("step00002") and exp[2] is False


# ------------------------------------------------------------------------------------ run id, secrets

def test_run_id_is_c1_date_letter(tmp_path):
    from datetime import datetime
    now = datetime(2026, 11, 30, 9, 0)
    assert c1.make_run_id(tmp_path, now) == "c1-20261130a"
    (tmp_path / "c1-20261130a").mkdir()
    assert c1.make_run_id(tmp_path, now) == "c1-20261130b"


def test_source_never_names_the_credential_file_or_opens_the_sdk_home():
    path = GYM / "c1_train.py"
    text = path.read_text()
    needle = "credentials" + ".json"                        # built at run time: this file never spells it out
    assert needle not in text
    tree = ast.parse(text)
    strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert not any("credentials" in s and ".json" in s for s in strings)
    assert needle not in Path(__file__).read_text()          # nor does this test file
    assert not any(".tinker" in s for s in strings if "tinker.noindex" not in s)
    for node in ast.walk(tree):                                  # no open()/Path() call whose arguments mention the SDK home
        if isinstance(node, ast.Call):
            src = ast.unparse(node)
            if src.startswith(("open(", "Path(", "os.path.expanduser(")) or ".expanduser" in src:
                assert ".tinker" not in src and "credential" not in src.lower(), src
    # it also does not read any environment VALUE except through the C0 preflight (names only are logged)
    assert "os.environ[" not in text and "getenv(" not in text


def test_source_imports_tinker_lazily_only_inside_functions():
    tree = ast.parse((GYM / "c1_train.py").read_text())
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
            assert not any(n.split(".")[0] in ("tinker", "tinker_cookbook", "torch") for n in names), names


# ------------------------------------------------------------------- repair round 1: slices, metrics, guards

def test_slice_b_holds_every_held_out_class_and_eval_only_frame_item_and_slice_a_none():
    d = c1.build_data(0, 400, 400)
    sl = c1.build_eval_slices(d, None, 0)                       # no truncation: the whole call-1 eval set
    for name in c1.FAMILIES:
        tasks = {t["id"]: t for t in d[name]["eval"]["tasks"]}
        a = [i for i in sl[c1.SLICE_A] if i["family"] == name]
        b = [i for i in sl[c1.SLICE_B] if i["family"] == name]
        everything = d[name]["eval"]["call1"]
        flagged = [i for i in everything if tasks[i["parent"]].get("eval_only_frame") or tasks[i["parent"]]["holdout"]]
        assert not {i["id"] for i in a} & {i["id"] for i in b}                       # disjoint
        assert {i["id"] for i in a} | {i["id"] for i in b} == {i["id"] for i in everything}   # and they cover call 1
        assert {i["id"] for i in b} == {i["id"] for i in flagged}
        assert not any(tasks[i["parent"]].get("eval_only_frame") or tasks[i["parent"]]["holdout"] for i in a)
    kal = {t["id"]: t for t in d["kalshi_traps"]["eval"]["tasks"]}
    frame_only = [t for t in kal.values() if t["eval_only_frame"] and not t["holdout"]]
    assert frame_only, "the composition check is vacuous unless a train-class eval-only-frame task exists"
    b_ids = {i["parent"] for i in sl[c1.SLICE_B] if i["family"] == "kalshi_traps"}
    assert all(t["id"] in b_ids for t in frame_only)
    # the old rule (holdout flag only) would have put them in slice a: the check can fail
    old_a = {i["parent"] for i in d["kalshi_traps"]["eval"]["call1"] if not i["holdout"]}
    assert any(t["id"] in old_a for t in frame_only)


def test_truncated_slices_keep_every_family_and_both_answer_groups(data):
    sl = c1.build_eval_slices(data, 10, 0)
    for name in c1.FAMILIES:
        fam = dec.family(name)
        held = set(fam.all_classes) - set(fam.train_classes)
        for s in (c1.SLICE_C, c1.SLICE_D):
            mine = [i for i in sl[s] if i["family"] == name]
            assert any(i["answer"] in held for i in mine) and any(i["answer"] not in held for i in mine)
        for s in c1.CALL1_SLICES:
            assert {i["answer"] for i in sl[s] if i["family"] == name} == {fam.negative, fam.positive}
    broken = copy.deepcopy(data)                                # a family with no held-out answers in call 2
    fam = dec.family("pit_audit")
    broken["pit_audit"]["eval"]["call2"] = [i for i in broken["pit_audit"]["eval"]["call2"]
                                            if i["answer"] in fam.train_classes]
    with pytest.raises(ValueError, match="lacks"):
        c1.build_eval_slices(broken, 10, 0)


def test_call2_slices_report_the_multiclass_brier():
    items = [{"id": "x1", "family": "pit_audit", "answer": "a", "choices": [["a", ""], ["b", ""], ["c", ""], ["d", ""]]},
             {"id": "x2", "family": "pit_audit", "answer": "b", "choices": [["a", ""], ["b", ""]]}]
    probs = {"x1": {"a": 0.7, "b": 0.1, "c": 0.1, "d": 0.1}, "x2": {"a": 0.5, "b": 0.5}}
    m = c1.metrics_call2(items, probs)
    assert m["brier"] == pytest.approx(((0.3 ** 2 + 3 * 0.1 ** 2) + (0.5 ** 2 + 0.5 ** 2)) / 2)
    assert m["chance_brier"] == pytest.approx(((1 - 1 / 4) + (1 - 1 / 2)) / 2)
    oracle = {"x1": {"a": 1.0, "b": 0.0, "c": 0.0, "d": 0.0}, "x2": {"a": 0.0, "b": 1.0}}
    assert c1.metrics_call2(items, oracle)["brier"] == 0.0
    uniform = {"x1": {l: 0.25 for l in "abcd"}, "x2": {"a": 0.5, "b": 0.5}}
    assert c1.metrics_call2(items, uniform)["brier"] == pytest.approx(m["chance_brier"])      # uniform = the chance Brier


def test_a_full_run_reports_the_brier_on_slices_c_and_d(tmp_path):
    _, _, run_dir = go(tmp_path, ["--mode", "bench", *SMALL])
    step0 = json.loads((run_dir / "bench_step0.json").read_text())
    for s in c1.CALL2_SLICES:
        assert {"brier", "chance_brier", "accuracy", "balanced_accuracy", "nll"} <= set(step0["slices"][s])


def test_intermediate_evals_are_slice_a_only_and_slice_b_is_scored_exactly_twice(tmp_path):
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "4", "--eval-every", "2", "--batch-size", "4",
                                           "--train-count", "100", "--eval-count", "100", "--eval-n", "20"])
    assert code == 0
    sl = c1.build_eval_slices(c1.build_data(0, 100, 100), 20, 0)
    n = {k: len(v) for k, v in sl.items()}
    ev = lines(run_dir / "metrics.jsonl")
    mid = [e for e in ev if e["kind"] == "eval" and e["step"] > 0]
    assert [e["step"] for e in mid] == [2, 4] and all(set(e["slices"]) == {c1.SLICE_A} for e in mid)
    full = [e for e in ev if e["kind"] in ("eval_selected",) or (e["kind"] == "eval" and e["step"] == 0)]
    assert len(full) == 2 and all(set(c1.SLICES) <= set(e["slices"]) for e in full)
    assert backend.scored["b"] + backend.scored.get("bf", 0) == 2 * n[c1.SLICE_B]                 # step 0 + the selected checkpoint, nothing between
    assert backend.scored["a"] == (1 + 2 + 1) * n[c1.SLICE_A]       # step 0, two eval points, the selected checkpoint
    assert backend.scored["c"] == 2 * n[c1.SLICE_C] and backend.scored["d"] == 2 * n[c1.SLICE_D]
    # the selected checkpoint is scored from its saved sampler weights
    assert ("scorer_from", "tinker://fake-run/sampler_weights/c1-test-step00004-sampler") in backend.events or \
           ("scorer_from", "tinker://fake-run/sampler_weights/c1-test-step00002-sampler") in backend.events


def test_the_adapter_is_asserted_before_any_client_exists(tmp_path, monkeypatch):
    real = c1.dec().lora_kwargs
    for bad in ({"rank": 32}, {"train_mlp": True}, {"train_unembed": True}, {"train_attn": False}, {"base_model": "x/y"}):
        monkeypatch.setattr(c1.dec(), "lora_kwargs", lambda m, bad=bad: {**real(m), **bad})
        code, backend, run_dir = go(tmp_path, ["--mode", "train", *SMALL], run_id="c1-bad")
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and not run_dir.exists(), bad
    monkeypatch.setattr(c1.dec(), "lora_kwargs", real)
    assert c1.checked_adapter(FREE)["base_model"] == FREE


def test_a_nan_or_infinite_training_loss_aborts_the_run_as_invalid(tmp_path):
    for bad in (float("nan"), float("inf")):
        backend = FakeBackend()
        backend.step_metrics = lambda step, bad=bad: {"loss:sum": 1.0 if step == 1 else bad}
        code, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "5", "--batch-size", "4", "--train-count",
                                               "100", "--eval-count", "100", "--eval-n", "20"], backend=backend,
                                    run_id=f"c1-div{int(bad == bad)}")
        final = json.loads((run_dir / "final.json").read_text())
        assert code == c1.EXIT_ERROR and backend.trainers[0].steps == 2
        assert final["verdict"] == "INVALID: run errored" and "gates" not in final
        assert backend.closed == ["errored"]
    c1.check_step_metrics({"loss:sum": 1.5, "note": "text"})                     # fine metrics pass
    with pytest.raises(c1.TrainingDiverged):
        c1.check_step_metrics({"loss:sum": float("-inf")})


def test_the_learning_rate_must_be_finite_and_positive():
    for bad in ("nan", "inf", "-1e-4", "0", "x"):
        with pytest.raises(SystemExit):
            c1.parse_args(["--mode", "train", "--lr", bad])
    assert c1.parse_args(["--mode", "train", "--lr", "1e-4"]).lr == 1e-4


def test_margins_may_only_be_made_stricter():
    for argv in (["--margin-heldout-ba", "0.04"], ["--margin-heldout-ba", "0"], ["--margin-false-flag", "0.03"],
                 ["--margin-false-flag", "0.5"], ["--margin-heldout-ba", "1.5"], ["--margin-false-flag", "-0.01"]):
        with pytest.raises(SystemExit):
            c1.parse_args(["--mode", "train", *argv])
    a = c1.parse_args(["--mode", "train", "--margin-heldout-ba", "0.05", "--margin-false-flag", "0.02"])
    assert (a.margin_heldout_ba, a.margin_false_flag) == (0.05, 0.02)
    a = c1.parse_args(["--mode", "train", "--margin-heldout-ba", "0.2", "--margin-false-flag", "0"])
    assert (a.margin_heldout_ba, a.margin_false_flag) == (0.2, 0.0)


def test_session_status_is_one_of_the_three_the_sdk_accepts(tmp_path):
    assert c1.session_status(c1.EXIT_OK) == "success"
    assert c1.session_status(c1.EXIT_COST_CAP) == "interrupted" and c1.session_status(c1.EXIT_OK, True) == "interrupted"
    assert c1.session_status(c1.EXIT_ERROR) == "errored" and c1.session_status(c1.EXIT_REFUSED) == "errored"
    _, b, _ = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-s1")
    assert b.closed == ["success"]
    _, b, _ = go(tmp_path, ["--mode", "train", "--max-steps", "1", *SMALL], run_id="c1-s2")
    assert b.closed == ["success"]


def test_an_exception_closes_the_session_as_errored_and_the_verdict_is_invalid(tmp_path):
    class Boom(FakeBackend):
        def new_trainer(self, *a, **k):
            raise RuntimeError("boom https://signed.example/x?X-Amz-Signature=SECRET")
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", *SMALL], backend=Boom())
    final = json.loads((run_dir / "final.json").read_text())
    assert code == c1.EXIT_ERROR and backend.closed == ["errored"]
    assert final["verdict"] == "INVALID: run errored" and "gates" not in final and "PASS" not in final["verdict"]
    assert "SECRET" not in json.dumps(final) and "SECRET" not in (run_dir / "train.log").read_text()


def test_a_refused_run_is_errored_and_invalid(tmp_path, monkeypatch):
    real = c1.build_eval_slices

    def skew(d, n, seed=0):
        s = real(d, n, seed)
        s[c1.SLICE_C] = [{**i, "choices": sorted(i["choices"], key=lambda c: c[0] != i["answer"])} for i in s[c1.SLICE_C]]
        return s
    monkeypatch.setattr(c1, "build_eval_slices", skew)
    code, backend, run_dir = go(tmp_path, ["--mode", "train", *SMALL])
    assert code == c1.EXIT_REFUSED and backend.closed == ["errored"]
    assert json.loads((run_dir / "final.json").read_text())["verdict"] == "INVALID: run errored"


def test_the_unmetered_reserve_comes_off_the_budget(tmp_path, capsys):
    a = c1.parse_args(["--mode", "train"])
    assert a.unmetered_reserve_usd == 0.5
    code, _, run_dir = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "3", *SMALL])
    final = json.loads((run_dir / "final.json").read_text())
    assert code == 0 and final["metered_budget_usd"] == 2.5 and final["unmetered_reserve_usd"] == 0.5
    assert {l["cap_usd"] for l in lines(run_dir / "metrics.jsonl") if l["kind"] == "cost"} == {2.5}
    for argv in (["--cost-cap-usd", "0.5"], ["--cost-cap-usd", "1", "--unmetered-reserve-usd", "1"]):
        code, backend, _ = go(tmp_path, ["--mode", "bench", *argv, *SMALL], run_id="c1-rr")
        assert code == c1.EXIT_REFUSED and backend.opened == 0
    with pytest.raises(SystemExit):
        c1.parse_args(["--mode", "bench", "--unmetered-reserve-usd", "-1"])


def test_a_download_after_a_cost_cap_stop_is_allowed_and_logged(tmp_path, monkeypatch, data):
    def fake_download(urls, dest, max_bytes, **kw):
        Path(dest).mkdir(parents=True, exist_ok=True)
        (Path(dest) / "adapter.bin").write_bytes(b"w")
        return {"status": "ok", "files": ["adapter.bin"], "bytes": 1}
    monkeypatch.setattr(c1.c0(), "download_files", fake_download)
    E, Ea, steps, _ = _costs(data)
    cap = E + steps[0] + steps[1] + E + c1.EVAL_CUSHION_USD + Ea + 3 * CK + 0.5 * steps[2]   # 2 saves + the export
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--base-model", PAID, "--cost-cap-usd", capa(cap), *RES0,
                                           "--download", *SMALL], download_dir=tmp_path / "dl")
    assert code == c1.EXIT_COST_CAP and any(e[0] == "export" for e in backend.events)
    assert json.loads((run_dir / "final.json").read_text())["download"]["status"] == "ok"
    assert "after a cost-cap stop" in (run_dir / "train.log").read_text()


def test_signed_urls_never_reach_the_report_or_the_log(tmp_path, monkeypatch):
    t = c1.scrub("HTTP Error: https://store.example/a/b?X-Amz-Signature=abc123&X-Amz-Expires=3600 refused; also /x?k=v")
    assert "abc123" not in t and "X-Amz" not in t and "k=v" not in t

    def failing(urls, dest, max_bytes, **kw):
        raise RuntimeError("could not fetch https://store.example/a?X-Amz-Signature=TOPSECRET")
    monkeypatch.setattr(c1.c0(), "download_files", failing)
    _, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", "--download", *SMALL],
                             download_dir=tmp_path / "dl")
    final = json.loads((run_dir / "final.json").read_text())
    assert final["download"]["status"] == "failed"
    assert "TOPSECRET" not in json.dumps(final) and "TOPSECRET" not in (run_dir / "train.log").read_text()
    assert ("cleanup",) in backend.events


def test_the_softmax_rejects_nan_inf_and_positive_logprobs(tmp_path):
    assert c1._softmax({"a": -0.1, "b": -3.0})["a"] > 0.9
    for bad in (float("nan"), float("inf"), 0.5):
        with pytest.raises(ValueError):
            c1._softmax({"a": bad, "b": -1.0})
    c1.assert_finite({"a": [1.0, {"b": 2.0}], "c": None})
    for bad in ({"a": float("nan")}, {"a": [float("inf")]}):
        with pytest.raises(ValueError):
            c1.assert_finite(bad)
    with pytest.raises(ValueError):                                 # a NaN can never be written to a JSON file
        c1.write_json(tmp_path / "x.json", {"a": float("nan")})


def test_rendered_prompts_are_validated():
    ok = c1.Rendered(tokens=[1, 2, 3], choice_pos=2, label_tokens={"a": 7, "b": 8}, labels=["a", "b"])
    c1.validate_rendered(ok)
    for bad in (c1.Rendered([1, 2, 3], 3, {"a": 7, "b": 8}, ["a", "b"]), c1.Rendered([1, 2, 3], 0, {"a": 7, "b": 8}, ["a", "b"]),
                c1.Rendered([1, 2, 3], 2, {"a": 7}, ["a", "b"]), c1.Rendered([1, 2, 3], 2, {"a": 7}, ["a"])):
        with pytest.raises(ValueError):
            c1.validate_rendered(bad)


# ------------------------------------------------------------------ repair round 2: checkpoints, b split, ledger

def test_the_checkpoint_projection():
    a = c1.parse_args(["--mode", "train"])
    assert c1.projected_checkpoints(15000, a) == 5 * 2 + 1                       # 235 steps, a point per 50 steps, + final
    assert c1.projected_checkpoints(15000, c1.parse_args(["--mode", "train", "--download"])) == 12      # + the export
    b = c1.parse_args(["--mode", "train", "--epochs", "2", "--eval-every", "100"])
    assert c1.projected_checkpoints(15000, b) == 5 * 2 + 1                       # 470 steps, 5 points
    c = c1.parse_args(["--mode", "train", "--max-steps", "10", "--eval-every", "4"])
    assert c1.projected_checkpoints(15000, c) == 3 * 2 + 1                       # ceil(10 / 4) points


def test_a_run_over_the_checkpoint_budget_is_refused(tmp_path):
    with pytest.raises(SystemExit):                                              # 47 points x 2 + 1 = 95 > 30
        c1.parse_args(["--mode", "train", "--eval-every", "5"])
    with pytest.raises(SystemExit):
        c1.parse_args(["--mode", "train", "--max-checkpoints", "61"])           # never above 60
    with pytest.raises(SystemExit):
        c1.parse_args(["--mode", "train", "--max-checkpoints", "0"])
    assert c1.parse_args(["--mode", "train", "--max-checkpoints", "60", "--eval-every", "10"]).max_checkpoints == 60
    c1.parse_args(["--mode", "bench", "--eval-every", "1"])                      # bench and dry save nothing: not checked
    assert c1.parse_args(["--mode", "train"]).max_checkpoints == 30 and c1.parse_args(["--mode", "train"]).checkpoint_usd == 0.02
    with pytest.raises(SystemExit):                                              # through main, before any client
        go(tmp_path, ["--mode", "train", "--eval-every", "1", "--max-checkpoints", "5", "--train-count", "100",
                      "--eval-count", "100"])
    # and the meter enforces the same number at run time
    m = c1.CostMeter(c1.price_for(PAID), 10.0, checkpoint_usd=0.02, max_checkpoints=2)
    m.charge_checkpoint("a"), m.charge_checkpoint("b")
    with pytest.raises(c1.CheckpointBudgetExceeded):
        m.charge_checkpoint("c")
    assert m.checkpoints == 2 and m.spent == pytest.approx(0.04)


def test_the_meter_charges_each_checkpoint_before_the_save_in_call_order(tmp_path, monkeypatch):
    def fake_download(urls, dest, max_bytes, **kw):
        Path(dest).mkdir(parents=True, exist_ok=True)
        (Path(dest) / "adapter.bin").write_bytes(b"w")
        return {"status": "ok", "files": ["adapter.bin"], "bytes": 1}
    monkeypatch.setattr(c1.c0(), "download_files", fake_download)
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--base-model", PAID, "--max-steps", "4", "--eval-every", "2",
                                           "--batch-size", "4", "--download", "--train-count", "100", "--eval-count", "100",
                                           "--eval-n", "20"], download_dir=tmp_path / "dl")
    assert code == 0
    saves = [e for e in backend.events if e[0] in ("save_state", "save_sampler", "export")]
    assert [e[0] for e in saves] == ["save_state", "save_sampler", "save_state", "save_sampler", "export"]
    # when save number n is made, exactly n checkpoint charges are already in the metrics file: charge first, save second
    assert [e[-1] for e in saves] == [1, 2, 3, 4, 5]
    ck = [l for l in lines(run_dir / "metrics.jsonl") if l["kind"] == "cost" and "checkpoint" in l]
    assert [l["call"] for l in ck] == ["save_state", "save_sampler", "save_state", "save_sampler", "export_checkpoint"]
    assert all(l["usd"] == 0.02 for l in ck)
    final = json.loads((run_dir / "final.json").read_text())
    train_eval = [l for l in lines(run_dir / "metrics.jsonl") if l["kind"] == "cost" and "checkpoint" not in l]
    assert final["spent_usd"] == pytest.approx(sum(l["usd"] for l in train_eval) + 5 * 0.02)
    # the free id: counted, never charged
    _, _, free_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", "--eval-every", "1", *SMALL[:6]], run_id="c1-fr")
    assert json.loads((free_dir / "final.json").read_text())["spent_usd"] == 0.0


def test_a_checkpoint_charge_over_the_cap_raises_before_anything_is_spent():
    m = c1.CostMeter(c1.price_for(PAID), 0.05, checkpoint_usd=0.02)
    m.charge_checkpoint("a"), m.charge_checkpoint("b")
    saved = []
    with pytest.raises(c1.CostCapReached):
        m.charge_checkpoint("c")                    # the pattern in run(): charge, and only then save
        saved.append("c")
    assert saved == [] and m.spent == pytest.approx(0.04) and m.checkpoints == 2
    m2 = c1.CostMeter(c1.price_for(PAID), 0.05, checkpoint_usd=0.02)
    with pytest.raises(c1.CostCapReached):          # the reserve for the last eval counts against a checkpoint too
        m2.charge_checkpoint("d", reserve_usd=0.04)
    m2.charge_checkpoint("d", reserve_usd=0.02)
    free = c1.CostMeter(c1.price_for(FREE), 0.05)   # checkpoint_usd 0: counted, never charged
    free.charge_checkpoint("x")
    assert free.spent == 0.0 and free.checkpoints == 1


def test_the_b_slice_is_split_into_class_and_frame_items_per_family():
    d = c1.build_data(0, 400, 400)
    sl = c1.build_eval_slices(d, 200, 0)
    b = sl[c1.SLICE_B]
    cls = [i for i in b if i["b_group"] == "class"]
    frm = [i for i in b if i["b_group"] == "frame"]
    assert cls and frm and len(cls) + len(frm) == len(b)
    tasks = {t["id"]: t for n in c1.FAMILIES for t in d[n]["eval"]["tasks"]}
    assert all(tasks[i["parent"]]["holdout"] for i in cls)
    assert all(not tasks[i["parent"]]["holdout"] and tasks[i["parent"]]["eval_only_frame"] for i in frm)
    assert {i["family"] for i in frm} == {"kalshi_traps"}                       # pit_audit has no frame flag
    res = c1.evaluate_slices({c1.SLICE_B: b}, c1.PolicyScorer(lambda it: {c[0]: float(c[0] == it["answer"]) for c in it["choices"]}),
                             c1.RenderCache(FakeCodec()))["slices"]
    assert res[c1.SLICE_BC]["n"] == len(cls) and res[c1.SLICE_BF]["n"] == len(frm) and res[c1.SLICE_B]["n"] == len(b)
    assert set(res[c1.SLICE_BC]["by_family"]) == {"pit_audit", "kalshi_traps"}   # per family, and pooled
    assert set(res[c1.SLICE_BF]["by_family"]) == {"kalshi_traps"}


def test_frames_alone_cannot_pass_the_held_out_gate(tmp_path):
    def quality(step, key):                    # after training: frame items improve, held-out CLASS items stay flat
        if step == 0:
            return 0.5
        return {"a": 0.9, "b": 0.5, "bf": 0.95, "c": 0.7, "d": 0.7}[key]
    argv = ["--mode", "train", "--max-steps", "1", "--batch-size", "4", "--train-count", "100", "--eval-count", "400",
            "--eval-n", "200"]
    code, _, run_dir = go(tmp_path, argv, backend=FakeBackend(quality=quality), run_id="c1-frames")
    final = json.loads((run_dir / "final.json").read_text())
    g = final["gates"]
    assert code == 0 and g["heldout_call1_ba"]["pass"], g["heldout_call1_ba"]      # pooled b rose, on frames alone
    assert not g["heldout_class_call1_ba"]["pass"] and g["heldout_class_call1_ba"]["gain"] == 0.0
    assert final["verdict"] == "TRAINING-GATES FAIL" and not final["training_gates_pass"]
    prereg = json.loads((run_dir / "prereg.json").read_text())["pass_margins"]
    assert prereg["heldout_class_call1_ba_min_gain"] == 0.05 and "heldout_class_call1_ba" in " ".join(prereg["required_gates"])
    # two-way: the class items improving too passes both
    def both(step, key):
        return 0.5 if step == 0 else {"a": 0.9, "b": 0.95, "bf": 0.95, "c": 0.7, "d": 0.7}[key]
    _, _, run2 = go(tmp_path, argv, backend=FakeBackend(quality=both), run_id="c1-both")
    assert json.loads((run2 / "final.json").read_text())["verdict"] == "TRAINING-GATES PASS, C1 PENDING PARITY"


def test_neither_b_slice_can_move_the_selection():
    def pt(step, a, b, bc, bf):
        return {"step": step, "state_path": f"s{step}", "slices": {c1.SLICE_A: {"nll": a}, c1.SLICE_B: {"nll": b},
                                                                    c1.SLICE_BC: {"nll": bc}, c1.SLICE_BF: {"nll": bf}}}
    pts = [pt(2, 0.5, 9.0, 9.0, 9.0), pt(4, 0.6, 0.0, 0.0, 0.0)]
    assert c1.select_checkpoint(pts)["step"] == 2
    assert c1.select_checkpoint([pt(2, 0.5, 0.0, 0.0, 0.0), pt(4, 0.6, 9.0, 9.0, 9.0)])["step"] == 2


def test_a_failed_report_write_exits_nonzero_and_is_stamped_invalid(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(c1, "_finish", boom)
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "1", *SMALL])
    assert code == c1.EXIT_ERROR and backend.closed == ["errored"]
    final = json.loads((run_dir / "final.json").read_text())
    assert final["verdict"] == "INVALID: report write failed" and final["exit_code"] == c1.EXIT_ERROR
    # even when the stamp cannot be written either, the exit is non-zero
    monkeypatch.setattr(c1, "write_json", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    code, _, _ = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-ro")
    assert code == c1.EXIT_ERROR


def _ledger(tmp_path):
    return tmp_path / "runs" / "spend_ledger.jsonl"


def _seed(tmp_path, *recs):
    (tmp_path / "spend_ledger.pin").unlink(missing_ok=True)                  # a re-seeded ledger is a new ledger: no old pin
    _ledger(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    _ledger(tmp_path).write_text("".join(json.dumps(r) + "\n" for r in recs))


def _reserve(run_id, usd, model=PAID):
    return {"event": "reserve", "run_id": run_id, "model": model, "reserved_usd": usd, "status": "open"}


def _close(run_id, metered, unmetered=0.5, model=PAID):
    return {"event": "close", "run_id": run_id, "model": model, "metered_spent_usd": metered, "unmetered_reserve_usd": unmetered}


def test_a_paid_run_reserves_its_full_cap_before_the_client_opens_and_closes_with_actual_spend(tmp_path):
    seen = []
    backend = FakeBackend()
    backend.open_hook = lambda: seen.append(lines(_ledger(tmp_path)) if _ledger(tmp_path).exists() else [])
    code, _, run_dir = go(tmp_path, ["--mode", "train", "--base-model", PAID, "--max-steps", "2", *SMALL], backend=backend)
    assert code == 0
    assert len(seen) == 1 and len(seen[0]) == 1                              # at open(): exactly the reservation, no close yet
    r = seen[0][0]
    assert r["event"] == "reserve" and r["run_id"] == "c1-test" and r["model"] == PAID and r["status"] == "open"
    assert r["reserved_usd"] == 10.0                                          # the FULL cap, unmetered reserve included
    led = lines(_ledger(tmp_path))
    assert [l["event"] for l in led] == ["reserve", "close"]
    close = led[1]
    spent = json.loads((run_dir / "final.json").read_text())["spent_usd"]
    assert close["run_id"] == "c1-test" and close["exit_code"] == 0 and close["checkpoints"] == 2
    assert close["metered_spent_usd"] == spent > 0 and close["unmetered_reserve_usd"] == 0.5
    assert close["recorded_usd"] == pytest.approx(spent + 0.5)
    assert close["checkpoint_usd"] == pytest.approx(2 * CK)
    assert c1.prior_paid_spend(_ledger(tmp_path)) == pytest.approx(spent + 0.5)    # a closed run: actual + its reserve


def test_every_paid_run_appends_a_reservation_and_a_close_and_an_error_exit_still_closes(tmp_path):
    go(tmp_path, ["--mode", "train", "--base-model", PAID, "--max-steps", "2", *SMALL])
    first = _ledger(tmp_path).read_text()

    class Boom(FakeBackend):
        def new_trainer(self, *a, **k):
            raise RuntimeError("boom")
    go(tmp_path, ["--mode", "train", "--base-model", PAID, "--max-steps", "2", *SMALL], backend=Boom(), run_id="c1-err")
    text = _ledger(tmp_path).read_text()
    assert text.startswith(first) and len(text.splitlines()) == 4                   # append-only
    err = lines(_ledger(tmp_path))[-1]
    assert err["event"] == "close" and err["run_id"] == "c1-err" and err["exit_code"] == c1.EXIT_ERROR
    assert err["metered_spent_usd"] > 0
    before = _ledger(tmp_path).read_bytes()
    code, _, free_dir = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-free")  # a free run logs its zero line ITSELF ...
    last = lines(free_dir / "free_log.jsonl")[-1]
    assert code == 0 and last["event"] == "close" and last["model"] == FREE and last["metered_spent_usd"] == 0.0
    assert last["recorded_usd"] == 0.0 and _ledger(tmp_path).read_bytes() == before     # ... and never touches the paid ledger


def test_an_open_reservation_counts_at_its_full_value_and_a_closed_run_at_actual_plus_reserve(tmp_path):
    _seed(tmp_path, _reserve("crashed", 84.0))                                  # a crash or a kill: never closed
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 84.0
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5.01", *SMALL], run_id="c1-a")
    assert code == c1.EXIT_REFUSED and backend.opened == 0                       # 84 + 5.01 > 89
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5", *SMALL], run_id="c1-b")
    assert code == 0                                                             # 84 + 5 = 89
    _seed(tmp_path, _reserve("r1", 10.0), _close("r1", 3.0, 0.5))                 # closed: 3 + 0.5, not the 10
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 3.5
    _seed(tmp_path, _reserve("r1", 10.0), _close("r1", -1.0, 0.5))                # a negative spend is not a record at all
    with pytest.raises(ValueError):
        c1.prior_paid_spend(_ledger(tmp_path))
    _seed(tmp_path, _reserve("r1", 10.0), _close("r1", 3.0), _reserve("r2", 7.0))    # one closed, one open
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 3.5 + 7.0
    _seed(tmp_path, _reserve("dup", 4.0), _reserve("dup", 6.0), _close("dup", 1.0, 0.5))    # unmatched reservation counts in full
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 1.5 + 6.0
    _seed(tmp_path, {"run_id": "legacy", "model": PAID, "metered_spent_usd": 2.0})     # the old one-line format still counts
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 2.0
    _seed(tmp_path, _reserve("f", 99.0, FREE), _close("f", 0.0, 0.0, FREE))             # free runs never count
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 0.0


def test_the_recorded_total_includes_the_unmetered_reserve(tmp_path):
    _seed(tmp_path, _reserve("r", 89.0), _close("r", 88.5, 0.5))                  # 88.50 + 0.50 = 89.00 is all of it
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 89.0
    for cap in ("10", "1", "0.51"):
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", cap, *SMALL], run_id="c1-z")
        assert code == c1.EXIT_REFUSED and backend.opened == 0, cap
    _seed(tmp_path, _reserve("r", 89.0), _close("r", 88.0, 0.5))                  # 88.50: room for a cap of 0.5
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "0.51", *SMALL, "--unmetered-reserve-usd", "0.25"],
                    run_id="c1-zz")
    assert code == c1.EXIT_REFUSED                                               # 88.5 + 0.51 > 89


def test_the_owners_total_is_eighty_nine_for_c1_and_c2_together_and_a_single_runs_cap_stays_at_twenty_five():
    """The owner set the total to $89 (C1 and C2 together, 2026-12-07, to book C2 run 4 and rerun C1); the ceiling of ONE run's cap is a separate number and did not move."""
    assert c1.OWNER_C1_CAP_USD == 89.0 and c1.HARD_CAP_USD == 25.0
    assert c1.parse_args(["--mode", "dry", "--cost-cap-usd", "25"]).cost_cap_usd == 25.0
    with pytest.raises(SystemExit):
        c1.parse_args(["--mode", "dry", "--cost-cap-usd", "25.01"])


# reserve_spend / the paid gate, the owner's total  -- prior + cap against $89
#   State: the prior paid spend of the ledger (closed runs at actual + reserve, open reservations at their cap) and the cap asked for.
#   Transitions: one reservation (reserve_spend) or one paid start (the gate), each over the same ledger.
#   Preconditions: 0 < cap <= 25 (a run's ceiling); the total is refused when prior + cap > 89 in binary64, the rule the code uses.
#   Postconditions: a fit appends one reservation of exactly the cap; a refusal says "over the owner's $89 for C1 and C2 together" and
#     writes nothing (no line, no lock, no pin, no folder, no run folder).
#   Invariants: the verdict is monotone in the prior and in the cap; it is the same for the direct caller and the gate.
#   Liveness: every row returns a verdict.
def test_the_owners_total_boundary_is_exactly_eighty_nine_for_the_direct_caller_and_the_gate(tmp_path, capsys):
    """Both sides of the $89 total with the real figures of the ledger: the prior is $58.6489 to 4 places, and C2 run 4's booking
    (23.0) fits (81.6489), the C1 rerun's (6.5) fits (65.1489), and both together fit in either order (88.1489); after run 4's booking
    a 7.3511 cap is exactly 89.0 and fits, 7.3512 (89.0001) does not; after both bookings 0.8511 is exactly 89.0 and fits, 0.8512
    does not, nor does a cap of 1 (89.1489). Also the exact sums, a cent either side, the binary64 steps around 89 (their distances
    are computed in the labels), sums that are a half step or less above 89 and round to exactly 89.0 (they fit, for the direct caller
    and for the gate alike), a sum just past that half step (it does not), a full ledger. The direct caller and the paid gate say the
    same; a refusal writes nothing."""
    ulp = 89.0 - math.nextafter(89.0, 0.0)                                              # the spacing of binary64 at the total
    def steps(base, k):                                                                 # `base` moved k representable numbers (k < 0: down)
        x = base
        for _ in range(abs(k)):
            x = math.nextafter(x, math.inf if k > 0 else 0.0)
        return x
    rows = [  # (label, prior, cap, expected: True fits / False refused)
        ("exactly 89 (69.5 + 19.5)", 69.5, 19.5, True), ("exactly 89 (64 + 25, the run ceiling)", 64.0, 25.0, True),
        ("exactly 89 (76 + 13)", 76.0, 13.0, True),
        ("a cent over (76.01 + 13)", 76.01, 13.0, False), ("a cent under (75.99 + 13)", 75.99, 13.0, True),
        ("the previous total no longer binds: 55.01 + 13 = 68.01", 55.01, 13.0, True),
        ("the previous total no longer binds: the ledger after the C1 close, to 4 places (43.4129), + 24.6 = 68.0129", 43.4129, 24.6, True),
        ("the ledger now, to 4 places (58.6489) + 23.0 (C2 run 4's booking) = 81.6489", 58.6489, 23.0, True),
        ("the ledger now, to 4 places, + 6.5 (the C1 rerun) = 65.1489", 58.6489, 6.5, True),
        ("the ledger now, to 4 places, + 25 (the run ceiling) = 83.6489", 58.6489, 25.0, True),
        ("after run 4's booking (81.6489) + 6.5 (the C1 rerun) = 88.1489", 81.6489, 6.5, True),
        ("after the C1 rerun's booking (65.1489) + 23.0 (run 4) = 88.1489", 65.1489, 23.0, True),
        ("after run 4's booking + 7.3511 = 89.0 exactly (exact for the rounded prior)", 81.6489, 7.3511, True),
        ("after run 4's booking + 7.3512 = 89.0001", 81.6489, 7.3512, False),
        ("after run 4's booking + 7.36 = 89.0089", 81.6489, 7.36, False),
        ("after both bookings (88.1489) + 0.85 = 88.9989", 88.1489, 0.85, True),
        ("after both bookings + 0.8511 = 89.0 exactly (exact for the rounded prior)", 88.1489, 0.8511, True),
        ("after both bookings + 0.8512 = 89.0001", 88.1489, 0.8512, False),
        ("after both bookings + 1 = 89.1489", 88.1489, 1.0, False),
        ("fresh ledger, the ceiling alone", 0.0001, 25.0, True),
        ("full ledger, the smallest cap", 89.0, 0.01, False), ("full ledger, a sliver", 89.0, 0.001, False),
        ("a hair under full, a cap that fits", 88.99, 0.01, True), ("a hair under full, a cap that does not", 88.99, 0.011, False),
        ("88 + 1", 88.0, 1.0, True), ("88 + 1.01", 88.0, 1.01, False)]
    assert 58.6489 + 23.0 == 81.6489 and 58.6489 + 6.5 == 65.1489                      # each booking on the ledger lands on the prior of its row
    assert 81.6489 + 6.5 == 88.1489 and 65.1489 + 23.0 == 88.1489                       # both bookings, in either order, land on 88.1489
    assert 81.6489 + 7.3511 == 89.0 and 88.1489 + 0.8511 == 89.0                        # the rows labelled "exactly 89.0" are exact in binary64
    assert 69.5 + 19.5 == 89.0 and 64.0 + 25.0 == 89.0 and 76.0 + 13.0 == 89.0          # and so are the rows labelled "exactly 89"
    one = math.ulp(89.0)                                                                 # the spacing at the total (89 and 66 are in 64..128; 23 is in 16..32, where the spacing is a quarter of it)
    assert math.ulp(66.0) == one and math.ulp(23.0) * 4 == one and 66.0 + 23.0 == 89.0
    def far(prior, cap):                                                                 # how many spacings the binary64 sum is from 89, computed, not assumed
        return round((prior + cap - 89.0) / one)
    for k in (1, 2, 3):                                                                  # a few spacings above and below, 66 + 23 (run 4's booking) at the total
        up, down = steps(66.0, k), steps(66.0, -k)
        rows.append((f"{far(up, 23.0)} ulps above 89 (prior 66 moved up {k} steps, cap 23)", up, 23.0, False))
        rows.append((f"{-far(down, 23.0)} ulps below 89 (prior 66 moved down {k} steps, cap 23)", down, 23.0, True))
    quarter = steps(23.0, 1)                                                             # one step of 23 is a quarter of a spacing of 89
    assert 66.0 + quarter == 89.0 and math.fsum((66.0, quarter, -89.0)) == one / 4      # a quarter of a spacing above 89 rounds down to exactly 89.0
    rows.append(("absorbed: 66 + (23 + 1 step) is a quarter of a spacing above 89 and rounds to exactly 89.0", 66.0, quarter, True))
    half = steps(23.0, 2)
    assert 66.0 + half == 89.0 and math.fsum((66.0, half, -89.0)) == one / 2            # the sum is exactly half a spacing above 89 and rounds (to even) to exactly 89.0
    rows.append(("absorbed: 66 + (23 + 2 steps) is half a spacing above 89 and rounds to exactly 89.0", 66.0, half, True))
    three = steps(23.0, 3)
    assert 66.0 + three > 89.0 and math.fsum((66.0, three, -89.0)) == 3 * one / 4 and far(66.0, three) == 1   # three quarters of a spacing above 89 rounds up to the next number
    rows.append(("past the half step: 66 + (23 + 3 steps) rounds to 1 ulp above 89", 66.0, three, False))
    for n, (label, prior, cap, fits) in enumerate(rows):
        for how in ("direct", "gate"):
            if how == "gate" and cap < 1.0:
                continue                                                                 # (the gate refuses a cap that does not leave 0.25 for the unmetered reserve: another reason)
            case = tmp_path / f"{how}{n}"
            _seed(case, _close("c1-old", prior, 0.0))
            _bak(case).write_bytes(_ledger(case).read_bytes())
            assert c1.prior_paid_spend(_ledger(case)) == prior, label
            before = _dir_state(case)
            if how == "direct":
                if fits:
                    c1.reserve_spend(_ledger(case), f"c1-new{n}", PAID, cap)
                    assert lines(_ledger(case))[-1]["reserved_usd"] == cap, label
                else:
                    with pytest.raises(c1.LedgerRefused, match="over the owner's \\$89 for C1 and C2 together"):
                        c1.reserve_spend(_ledger(case), f"c1-new{n}", PAID, cap)
                    assert _dir_state(case) == before and not (case / "runs" / "spend_ledger.lock").exists(), label
                    assert not (case / "spend_ledger.pin").exists(), label
            else:
                capsys.readouterr()
                code, backend, run_dir = go(case, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", repr(cap), *RES0, *SMALL], run_id=f"c1-run{n}")
                err = capsys.readouterr().err
                if fits:
                    assert code == 0 and backend.opened == 1, (label, code, err[-200:])
                else:
                    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "over the owner's $89 for C1 and C2 together" in err, (label, code, err[-200:])
                    assert not run_dir.exists() and _dir_state(case) == before, label
    assert ulp == one and ulp > 0 and 89.0 + ulp > 89.0


def _dir_state(root):
    """Every file under root with its bytes (and every folder): what a refusal must leave exactly as it was."""
    return sorted((str(q.relative_to(root)), q.read_bytes() if q.is_file() else None) for q in Path(root).rglob("*"))


def test_reserve_spend_refuses_a_cap_that_is_not_a_finite_number_above_zero_and_within_one_runs_ceiling_and_writes_nothing(tmp_path):
    """A direct caller (C2 calls it directly) gets the command line's single-run ceiling: the owner's total ($89) is not a run's cap."""
    _seed(tmp_path, _reserve("old", 1.0), _close("old", 0.5, 0.5))
    _pin_seeded(tmp_path)
    ledger = _ledger(tmp_path)
    before = _dir_state(tmp_path)
    assert any(name.endswith("spend_ledger.pin") for name, _ in before) and any(name.endswith(".bak") for name, _ in before)
    for bad in (25.01, 30.0, 26, 0, 0.0, -5.0, -0.01, float("nan"), float("inf"), -float("inf"), True, None, "5"):
        with pytest.raises(c1.LedgerRefused, match="a run's cap must be a finite number above 0 and not above \\$25") as ei:
            c1.reserve_spend(ledger, "c1-bad", PAID, bad)
        assert not isinstance(ei.value, c1.LedgerPartial) and c1._n(bad) in str(ei.value), bad
        assert _dir_state(tmp_path) == before, bad                    # the ledger, .bak and .pin byte-unchanged; no lock, no file made
    token = c1.reserve_spend(ledger, "c1-top", PAID, 25.0)                # the largest cap one run may have is accepted ...
    assert token and lines(ledger)[-1]["reserved_usd"] == 25.0 and lines(ledger)[-1]["run_id"] == "c1-top"
    assert c1.prior_paid_spend(ledger) == pytest.approx(26.0)
    c1.reserve_spend(_ledger(tmp_path / "second"), "c1-small", PAID, 0.01)     # ... and so is a small positive one (a fresh install)
    assert lines(_ledger(tmp_path / "second"))[-1]["reserved_usd"] == 0.01


def test_a_paid_train_run_may_not_choose_its_own_spend_ledger_any_more_than_a_bench_run(tmp_path):
    outside = tmp_path / "elsewhere" / "free_looking.jsonl"
    for mode in ("bench", "train"):
        code, backend, run_dir = go(tmp_path, ["--mode", mode, "--base-model", PAID, "--spend-ledger", str(outside), *SMALL],
                                    run_id=f"c1-{mode}")
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and not run_dir.exists(), mode
        assert not outside.exists() and not outside.parent.exists() and not _ledger(tmp_path).exists(), mode


def test_reserve_spend_counts_the_prior_spend_of_a_paid_model_it_is_not_booking_for(tmp_path):
    odd = "someone/else-1T"
    _seed(tmp_path, _reserve("u1", 88.0, odd))
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 88.0 and c1.prior_paid_spend(_ledger(tmp_path), PAID) == 0.0
    with pytest.raises(c1.LedgerRefused, match="over the owner's \\$89 for C1 and C2 together"):
        c1.reserve_spend(_ledger(tmp_path), "c1-direct", PAID, 1.01)            # 88 + 1.01 > 89, whatever model the 88 was booked for
    c1.reserve_spend(_ledger(tmp_path), "c1-direct", PAID, 1.0)                  # 88 + 1 = 89 is the last that fits
    assert lines(_ledger(tmp_path))[-1]["run_id"] == "c1-direct"


def test_the_main_gate_counts_a_foreign_models_prior_spend_and_a_refusal_there_makes_no_run_folder_and_no_pin(tmp_path):
    odd = "someone/else-1T"
    _seed(tmp_path, _reserve("u1", 88.0, odd))
    before = _ledger(tmp_path).read_bytes()
    code, backend, run_dir = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "1.01", *SMALL], run_id="c1-u")
    assert code == c1.EXIT_REFUSED and backend.opened == 0                       # 88 + 1.01 > 89
    assert not run_dir.exists() and not (tmp_path / "spend_ledger.pin").exists()  # refused at the gate: before any folder, before any pin
    assert _ledger(tmp_path).read_bytes() == before and not _bak(tmp_path).exists()


def test_the_ledger_lock_is_exclusive_and_the_check_and_reservation_are_one_step(tmp_path):
    import fcntl
    ledger = _ledger(tmp_path)
    lock = ledger.parent / "spend_ledger.lock"                                     # a fixed name, beside the real ledger
    with c1.ledger_lock(ledger):
        with open(lock, "a") as other:
            with pytest.raises(BlockingIOError):                                 # another process cannot get in meanwhile
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with open(lock, "a") as other:                                               # and it is released afterwards
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(other, fcntl.LOCK_UN)
    # reserve_spend holds the lock for its check and its append
    held = []
    real_append = c1.append_ledger

    def spying(path, rec):
        with open(lock, "a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
        real_append(path, rec)
    c1.append_ledger = spying
    try:
        c1.reserve_spend(ledger, "r1", PAID, 5.0)
    finally:
        c1.append_ledger = real_append
    assert held == [True]


def test_two_paid_runs_at_once_cannot_together_pass_the_total(tmp_path):
    inner = []
    _seed(tmp_path, _close("c1-prior", 44.0, 0.0))                       # $44 already spent: the first run (25) fits, the second (21) would not

    def start_second_run():                 # while the first holds its reservation and has not spent a cent
        code, b2, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "21", *SMALL], run_id="c1-two")
        inner.append((code, b2.opened))
    backend = FakeBackend()
    backend.open_hook = start_second_run
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "25", *SMALL], backend=backend)
    assert code == 0 and inner == [(c1.EXIT_REFUSED, 0)]                         # 44 closed + 25 reserved + 21 = 90 > 89 (and 44 + 21 = 65 would fit alone)


def test_a_failed_reservation_write_refuses_the_run_before_any_client(tmp_path, monkeypatch):
    def broken(path, rec):
        raise OSError("read-only file system")
    monkeypatch.setattr(c1, "append_ledger", broken)
    _ledger(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    _ledger(tmp_path).write_text("")
    code, backend, run_dir = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL])
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and backend.trainers == []
    assert not any(e[0] == "score" for e in backend.events)
    assert json.loads((run_dir / "final.json").read_text())["verdict"] == "INVALID: run errored"
    code, backend, _ = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-free")  # a free run does not use the ledger at all
    assert code == 0
    monkeypatch.setattr(c1, "append_free_log", broken)                              # its own log failing is still an error
    code, backend, _ = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-free2")
    assert code == c1.EXIT_ERROR


def test_a_failed_close_write_stamps_the_report_invalid_ledger(tmp_path, monkeypatch):
    real = c1.append_ledger
    calls = []

    def second_fails(path, rec):
        calls.append(rec["event"])
        if rec["event"] == "close":
            raise OSError("disk full")
        real(path, rec)
    monkeypatch.setattr(c1, "append_ledger", second_fails)
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--base-model", PAID, "--max-steps", "2", *SMALL])
    final = json.loads((run_dir / "final.json").read_text())
    assert calls == ["reserve", "close"] and code == c1.EXIT_ERROR and backend.closed == ["errored"]
    assert final["status"] == "INVALID_LEDGER" and final["verdict"] == "INVALID: ledger write failed"
    assert "PASS" not in final["verdict"] and "gates" not in final


def test_a_paid_run_refuses_spend_ledger_entirely_and_a_free_run_may_log_anywhere(tmp_path):
    cases = {"fresh": None, "empty": "", "newline": "\n", "free lines only": json.dumps(_close("f", 0.0, 0.0, FREE)) + "\n",
             "non-empty": json.dumps(_close("old", 1.0)) + "\n"}
    for name, content in cases.items():
        other = tmp_path / f"{name.replace(' ', '_')}.jsonl"
        if content is not None:
            other.write_text(content)
        code, backend, run_dir = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--spend-ledger", str(other), *SMALL],
                                    run_id="c1-sl")
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and not run_dir.exists(), name
        assert other.read_text() == (content or "") if content is not None else not other.exists()
    for mode in ("bench", "train"):                              # even the default path, spelled out, is refused
        code, backend, _ = go(tmp_path, ["--mode", mode, "--base-model", PAID, "--spend-ledger", str(_ledger(tmp_path)), *SMALL],
                              run_id="c1-sl2")
        assert code == c1.EXIT_REFUSED and backend.opened == 0
    free_ledger = tmp_path / "free.jsonl"
    code, _, _ = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(free_ledger), *SMALL], run_id="c1-free")
    assert code == 0 and json.loads(free_ledger.read_text())["model"] == FREE and not _ledger(tmp_path).exists()
    code, _, _ = go(tmp_path, ["--mode", "dry", "--base-model", PAID, "--spend-ledger", str(tmp_path / "x"), *SMALL], run_id="c1-d")
    assert code == 0                                              # dry never touches a ledger


def test_a_symlinked_or_hard_linked_ledger_is_refused_and_the_lock_follows_the_real_folder(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    ledger = real / "spend_ledger.jsonl"
    ledger.write_text(json.dumps(_close("old", 1.0)) + "\n")
    link_dir = tmp_path / "linkdir"
    link_dir.symlink_to(real)
    with pytest.raises(c1.LedgerRefused):                                          # the folder is a symlink
        with c1.ledger_lock(link_dir / "spend_ledger.jsonl"):
            pass
    link_file = real / "alias.jsonl"
    link_file.symlink_to(ledger)
    with pytest.raises(c1.LedgerRefused):                                          # the file is a symlink
        c1.check_ledger_path(link_file)
    hard = tmp_path / "hard.jsonl"
    os.link(ledger, hard)                                                          # a second name: st_nlink 2
    for name in (ledger, hard):
        with pytest.raises(c1.LedgerRefused):
            c1.check_ledger_path(name)
        with pytest.raises(c1.LedgerRefused):
            c1.reserve_spend(name, "r", PAID, 1.0)
    hard.unlink()
    assert c1.check_ledger_path(ledger) == Path(os.path.realpath(ledger))
    assert c1.prior_paid_spend(ledger) == 1.5
    # through main: a paid run on a runs folder whose ledger is a symlink is refused before any client
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "spend_ledger.jsonl").symlink_to(ledger)
    backend = FakeBackend()
    backend.run_dir = runs / "c1-sym"
    code = c1.main(["--mode", "bench", "--base-model", PAID, "--run-id", "c1-sym", *SMALL], backend=backend, environ=ENV,
                   cwd=tmp_path, runs_dir=runs, git=GIT)
    assert code == c1.EXIT_REFUSED and backend.opened == 0


def test_two_paid_runs_racing_past_the_unlocked_check_reserve_exactly_one(tmp_path):
    """Both runs reach `reserve_spend` together (a barrier at its top, before the lock) with $40 already spent:
    exactly one may reserve, and the total stays within the limit. (The reservations are made directly: a full run writes its
    prereg first, and a sibling's folder with no ledger line is, by design, refused as an orphan.) Fails if the check is
    not re-read under the lock."""
    import threading
    _seed(tmp_path, _close("f", 0.0, 0.0, FREE), _close("prior", 40.0, 0.0))     # a ledger with content and $40 spent: one 25 fits (65), two do not (90 > 89)
    barrier = threading.Barrier(2, timeout=20)
    results = {}
    c1.RESERVE_TEST_HOOK = barrier.wait
    try:
        def one(run_id):
            try:
                c1.reserve_spend(_ledger(tmp_path), run_id, PAID, 25.0)
                results[run_id] = "reserved"
            except c1.LedgerRefused as exc:
                results[run_id] = "refused"
        threads = [threading.Thread(target=one, args=(r,)) for r in ("c1-ra", "c1-rb")]
        for th in threads:
            th.start()
        for th in threads:
            th.join(60)
    finally:
        c1.RESERVE_TEST_HOOK = None
    assert sorted(results.values()) == ["refused", "reserved"], results
    assert sum(r["event"] == "reserve" for r in lines(_ledger(tmp_path))) == 1
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 65.0 <= c1.OWNER_C1_CAP_USD


def test_a_missing_ledger_beside_a_paid_run_folder_looks_deleted(tmp_path, capsys):
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p1")
    assert code == 0 and _ledger(tmp_path).exists()
    bak = _ledger(tmp_path).with_name("spend_ledger.jsonl.bak")
    assert bak.read_text() == _ledger(tmp_path).read_text()                         # the backup after the close
    capsys.readouterr()
    _ledger(tmp_path).unlink()                                                      # the record is gone, the backup is not
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p2")
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "restore from .bak" in capsys.readouterr().err
    bak.unlink()                                                                    # ... and now the backup too
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p2")
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "c1-p1" in err
    assert "create it empty" not in err and "pinned" in err        # a ledger was pinned: restore only
    assert "restore-from-pin" in err and "delete" not in err.lower()      # and the cure only adds: never "delete the pin"
    assert c1.ledger_looks_deleted(tmp_path / "runs", _ledger(tmp_path)) == "c1-p1"
    # an EMPTY ledger counts as missing
    _ledger(tmp_path).write_text("")
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p2")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    _ledger(tmp_path).write_text("\n  \n")                                          # whitespace only is empty too
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p2")
    assert code == c1.EXIT_REFUSED
    # a free run is not held up, and does not create or append to the missing default ledger
    _ledger(tmp_path).unlink()
    code, _, _ = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-f1")
    assert code == 0 and not _ledger(tmp_path).exists()
    # restored from the run folders (here: a valid line) a paid run may go on
    _seed(tmp_path, _close("c1-p1", 0.01))
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p3")
    assert code == 0
    # only a PAID prereg counts: a folder of free runs does not, and an unreadable prereg is ignored
    fresh = tmp_path / "fresh"
    (fresh / "c1-x").mkdir(parents=True)
    (fresh / "c1-x" / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    assert c1.ledger_looks_deleted(fresh, fresh / "spend_ledger.jsonl") is None              # free folders only
    (fresh / "c1-y").mkdir()
    (fresh / "c1-y" / "prereg.json").write_text("not json")                                  # an unreadable prereg is spend
    assert c1.ledger_looks_deleted(fresh, fresh / "spend_ledger.jsonl") == "c1-y"


def test_state_ttl_is_capped_at_168_hours():
    assert c1.parse_args(["--mode", "train", "--state-ttl-hours", "168"]).state_ttl_hours == 168
    for bad in ("168.01", "1000", "0.99"):
        with pytest.raises(SystemExit):
            c1.parse_args(["--mode", "train", "--state-ttl-hours", bad])


def test_ledger_fields_must_be_real_non_negative_numbers_and_strings_where_strings_belong(tmp_path, capsys):
    good = {"event": "reserve", "run_id": "a", "model": PAID, "reserved_usd": 1.0}
    bad_lines = [{**good, "reserved_usd": -0.01},                                   # neg_reserve_allowed
                 {**good, "reserved_usd": True}, {**good, "reserved_usd": "5"}, {**good, "reserved_usd": None},
                 {**good, "reserved_usd": float("inf")}, {**good, "reserved_usd": [1]},
                 {**good, "model": 5}, {**good, "model": ["x"]}, {**good, "model": ""}, {**good, "run_id": 7},
                 {**good, "run_id": ["a"]}, {**good, "run_id": {"a": 1}},
                 {"event": "close", "run_id": "a", "model": PAID, "metered_spent_usd": True},
                 {"event": "close", "run_id": "a", "model": PAID, "metered_spent_usd": "3"},
                 {"event": "close", "run_id": "a", "model": PAID, "metered_spent_usd": 1, "unmetered_reserve_usd": "0.5"},
                 {"event": "close", "run_id": "a", "model": PAID, "metered_spent_usd": 1, "unmetered_reserve_usd": -1},
                 {"event": "close", "run_id": "a", "model": PAID, "metered_spent_usd": 1, "recorded_usd": "9"},
                 {"event": "close", "run_id": "a", "model": PAID, "metered_spent_usd": 1, "recorded_usd": False}]
    for rec in bad_lines:
        _seed(tmp_path, rec)
        with pytest.raises(ValueError):
            c1.prior_paid_spend(_ledger(tmp_path))
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-bl")
        err = capsys.readouterr().err
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and "Traceback" not in err and "refused:" in err, rec
    _seed(tmp_path, good)
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 1.0                            # the good line is fine
    _seed(tmp_path, {**good, "run_id": None})
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 1.0


def test_a_type_error_while_reading_or_reserving_is_a_clean_refusal(tmp_path, monkeypatch, capsys):
    def odd(*a, **k):
        raise TypeError("unhashable type: 'list'")
    monkeypatch.setattr(c1, "prior_paid_spend", odd)                                  # the pre-check in main
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-t1")
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "Traceback" not in err and "refused:" in err
    monkeypatch.undo()
    monkeypatch.setattr(c1, "reserve_spend", odd)                                     # the reservation inside the run
    code, backend, run_dir = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-t2")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    assert "TypeError" in json.loads((run_dir / "final.json").read_text())["status"]


def test_a_model_the_price_table_does_not_know_is_counted_not_skipped(tmp_path):
    odd = "someone/else-1T"
    _seed(tmp_path, _reserve("u1", 12.0, odd))
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 12.0                           # an open reservation, full value
    _seed(tmp_path, _reserve("u1", 12.0, odd), _close("u1", 3.0, 0.5, odd))
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 3.5
    _seed(tmp_path, {"event": "close", "run_id": "u2", "model": odd, "metered_spent_usd": 1.0, "recorded_usd": 4.0})
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 4.0                            # the larger of the two figures
    _seed(tmp_path, _reserve("u1", 88.0, odd))
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "1.01", *SMALL], run_id="c1-u")
    assert code == c1.EXIT_REFUSED and backend.opened == 0                          # 88 + 1.01 > 89
    assert c1.prior_paid_spend(_ledger(tmp_path), PAID) == 0.0                      # a one-model view still filters


def test_a_paid_run_may_not_lower_the_checkpoint_price():
    for mode in ("bench", "train"):
        for bad in ("0", "0.019", "0.0"):
            with pytest.raises(SystemExit):
                c1.parse_args(["--mode", mode, "--base-model", PAID, "--checkpoint-usd", bad])
        assert c1.parse_args(["--mode", mode, "--base-model", PAID, "--checkpoint-usd", "0.02"]).checkpoint_usd == 0.02
        assert c1.parse_args(["--mode", mode, "--base-model", PAID, "--checkpoint-usd", "0.5"]).checkpoint_usd == 0.5
    assert c1.parse_args(["--mode", "train", "--checkpoint-usd", "0"]).checkpoint_usd == 0.0        # the free id: any value
    c1.parse_args(["--mode", "dry", "--base-model", PAID, "--checkpoint-usd", "0"])                  # dry saves nothing


def test_the_state_ttl_flag_reaches_every_save(tmp_path):
    a = c1.parse_args(["--mode", "train"])
    assert a.state_ttl_hours == 48
    for bad in ("0", "0.5", "-1", "nan"):
        with pytest.raises(SystemExit):
            c1.parse_args(["--mode", "train", "--state-ttl-hours", bad])
    _, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", *SMALL])
    assert backend.ttl == 48 * 3600
    assert json.loads((run_dir / "prereg.json").read_text())["caps"]["state_ttl_hours"] == 48
    _, backend, _ = go(tmp_path, ["--mode", "train", "--max-steps", "2", "--state-ttl-hours", "24", *SMALL], run_id="c1-ttl")
    assert backend.ttl == 24 * 3600
    # the real trainer wrapper hands that TTL to both SDK saves (a fake training client)
    seen = []

    class Res:
        path = "tinker://x/y"

    class Fut:
        def result(self, timeout=None):
            return Res()

    class TC:
        def save_state(self, name, ttl_seconds=None):
            seen.append(("state", ttl_seconds))
            return Fut()

        def save_weights_for_sampler(self, name, ttl_seconds=None):
            seen.append(("sampler", ttl_seconds))
            return Fut()
    t = c1.TinkerTrainer(None, TC(), "r", 24 * 3600)
    t.save_state("a"), t.save_sampler("b")
    assert seen == [("state", 86400), ("sampler", 86400)]
    seen.clear()
    t = c1.TinkerTrainer(None, TC(), "r")
    t.save_state("a")
    assert seen == [("state", 48 * 3600)]


def test_an_unreadable_ledger_refuses_a_paid_run_and_not_a_free_one(tmp_path):
    _ledger(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    _ledger(tmp_path).write_text("not json\n")
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-x")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    code, _, _ = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-y")
    assert code == 0
    with pytest.raises(ValueError):
        c1.prior_paid_spend(_ledger(tmp_path))
    for bad in ('{"event": "reserve", "run_id": "a", "model": "%s"}' % PAID,                  # no amount
                '{"event": "wat", "run_id": "a", "model": "%s", "metered_spent_usd": 1}' % PAID,
                '{"event": "close", "run_id": "a", "model": "%s", "metered_spent_usd": "nan"}' % PAID):
        _ledger(tmp_path).write_text(bad + "\n")
        with pytest.raises(ValueError):
            c1.prior_paid_spend(_ledger(tmp_path))


def test_the_default_ledger_lives_in_the_runs_folder(tmp_path):
    backend = FakeBackend()
    backend.run_dir = tmp_path / "runs" / "c1-dl"
    code = c1.main(["--mode", "bench", "--base-model", PAID, "--run-id", "c1-dl", *SMALL], backend=backend, environ=ENV,
                   cwd=tmp_path, runs_dir=tmp_path / "runs", git=GIT)
    assert code == 0 and (tmp_path / "runs" / "spend_ledger.jsonl").exists()
    # a free run logs its zero line in its own run folder and never touches the default ledger (that would hide a deleted ledger)
    solo = tmp_path / "solo"
    b2 = FakeBackend()
    b2.run_dir = solo / "c1-fr"
    assert c1.main(["--mode", "bench", "--run-id", "c1-fr", *SMALL], backend=b2, environ=ENV, cwd=tmp_path,
                   runs_dir=solo, git=GIT) == 0
    assert not (solo / "spend_ledger.jsonl").exists()
    assert c1.OWNER_C1_CAP_USD == 89.0


# ------------------------------------------------------------------ repair round 5: tokens, backup, overflow

def _today_id(letter):
    from datetime import datetime
    return f"c1-{datetime.now().strftime('%Y%m%d')}{letter}"


def test_a_reused_run_id_cannot_cancel_a_crashed_runs_reservation(tmp_path, capsys):
    # the verifier's repro: run A (cap 20) reserved and was killed; its folder was deleted; run B reuses the id and closes
    tok_a, tok_b = "a" * 32, "b" * 32
    _seed(tmp_path, {**_reserve("c1-ra", 20.0), "token": tok_a})
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 20.0
    close_b = {**_close("c1-ra", 1.0, 0.5), "token": tok_b}
    _seed(tmp_path, {**_reserve("c1-ra", 20.0), "token": tok_a}, {**_reserve("c1-ra", 1.0), "token": tok_b}, close_b)
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 20.0 + 1.5                      # B closed itself; A is still open at 20
    _seed(tmp_path, {**_reserve("c1-ra", 20.0), "token": tok_a}, close_b)           # a close with no reservation of its own
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 20.0 + 1.5                      # counts at its own value, cancels nothing
    _seed(tmp_path, {**_reserve("c1-ra", 20.0), "token": tok_a}, {**_close("c1-ra", 1.0, 0.5), "token": tok_a})
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 1.5                             # the matching token DOES close A
    # through the program: the id is already in the ledger, so a paid run with it is refused under the lock
    _seed(tmp_path, {**_reserve("c1-ra", 20.0), "token": tok_a})
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "1", *SMALL], run_id="c1-ra")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    assert c1.prior_paid_spend(_ledger(tmp_path)) == 20.0                            # prior stays 20
    import shutil
    shutil.rmtree(tmp_path / "runs" / "c1-ra", ignore_errors=True)                    # (the refused run's own folder)
    with pytest.raises(c1.LedgerRefused, match="already in the ledger"):
        c1.reserve_spend(_ledger(tmp_path), "c1-ra", PAID, 1.0)
    # ... and a free run's line with that id blocks it too (any ledger line)
    import shutil
    shutil.rmtree(tmp_path / "runs" / "c1-ra", ignore_errors=True)                    # (its folder would be an orphan now)
    _seed(tmp_path, _close("c1-fr", 0.0, 0.0, FREE))
    with pytest.raises(c1.LedgerRefused, match="already in the ledger"):
        c1.reserve_spend(_ledger(tmp_path), "c1-fr", PAID, 1.0)


def test_every_reservation_has_its_own_token_and_its_close_carries_it(tmp_path):
    go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-k1")
    go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-k2")
    recs = lines(_ledger(tmp_path))
    res = [r for r in recs if r["event"] == "reserve"]
    clo = [r for r in recs if r["event"] == "close"]
    assert len(res) == len(clo) == 2
    assert all(isinstance(r["token"], str) and len(r["token"]) == 32 for r in res)
    assert res[0]["token"] != res[1]["token"]
    assert [c["token"] for c in clo] == [r["token"] for r in res]
    assert [c["run_id"] for c in clo] == ["c1-k1", "c1-k2"]
    for bad in (5, "", ["x"]):
        _seed(tmp_path, {**_reserve("a", 1.0), "token": bad})
        with pytest.raises(ValueError):
            c1.prior_paid_spend(_ledger(tmp_path))


def test_the_default_run_id_skips_ids_that_are_in_the_ledger(tmp_path):
    from datetime import datetime
    now = datetime(2026, 11, 30, 9, 0)
    assert c1.make_run_id(tmp_path / "none", now) == "c1-20261130a"
    assert c1.make_run_id(tmp_path / "none", now, taken={"c1-20261130a", "c1-20261130b"}) == "c1-20261130c"
    _seed(tmp_path, {**_reserve(_today_id("a"), 5.0), "token": "t" * 32})             # a crashed run whose folder is gone
    assert c1.ledger_run_ids(_ledger(tmp_path)) == {_today_id("a")}
    backend = FakeBackend()
    code = None
    backend.run_dir = tmp_path / "runs" / _today_id("b")
    code = c1.main(["--mode", "bench", "--base-model", PAID, *SMALL], backend=backend, environ=ENV, cwd=tmp_path,
                   runs_dir=tmp_path / "runs", git=GIT)
    assert code == 0 and (tmp_path / "runs" / _today_id("b")).is_dir() and not (tmp_path / "runs" / _today_id("a")).exists()


def test_a_free_run_may_not_name_the_default_ledger_even_by_another_spelling(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    for spelling in (str(_ledger(tmp_path)), str(runs / ".." / "runs" / "spend_ledger.jsonl")):
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--spend-ledger", spelling, *SMALL], run_id="c1-fd")
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and not _ledger(tmp_path).exists()
    (tmp_path / "alias").symlink_to(runs)
    code, _, _ = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(tmp_path / "alias" / "spend_ledger.jsonl"), *SMALL],
                    run_id="c1-fd")
    assert code == c1.EXIT_REFUSED                                                   # resolved: the same file
    code, _, _ = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(tmp_path / "elsewhere.jsonl"), *SMALL], run_id="c1-fe")
    assert code == 0


def test_the_reservation_check_is_repeated_under_the_lock_for_a_missing_or_empty_ledger(tmp_path):
    runs = tmp_path / "runs"
    (runs / "c1-old").mkdir(parents=True)
    (runs / "c1-old" / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    ledger = _ledger(tmp_path)
    for setup in (lambda: None, lambda: ledger.write_text(""), lambda: ledger.write_text("\n")):
        setup()
        with pytest.raises(c1.LedgerRefused, match="c1-old"):
            c1.reserve_spend(ledger, "c1-new", PAID, 1.0)
        assert not ledger.exists() or ledger.read_text().strip() == ""              # nothing was created or appended
    (runs / "c1-new").mkdir()                                                        # the run's own folder never blocks it
    (runs / "c1-new" / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (runs / "c1-old" / "prereg.json").unlink()
    token = c1.reserve_spend(ledger, "c1-new", PAID, 1.0)
    assert len(token) == 32 and lines(ledger)[0]["token"] == token
    # a non-empty .bak beside a missing or empty ledger: restore from it
    ledger.unlink()
    with pytest.raises(c1.LedgerRefused, match="restore from .bak"):
        c1.reserve_spend(ledger, "c1-new2", PAID, 1.0)
    ledger.write_text("")
    with pytest.raises(c1.LedgerRefused, match="restore from .bak"):
        c1.reserve_spend(ledger, "c1-new2", PAID, 1.0)


def test_the_ledger_is_backed_up_atomically_after_every_reservation_and_close(tmp_path):
    seen = []
    backend = FakeBackend()
    ledger = _ledger(tmp_path)
    bak = ledger.with_name("spend_ledger.jsonl.bak")
    backend.open_hook = lambda: seen.append((bak.read_text() if bak.exists() else None, ledger.read_text()))
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], backend=backend)
    assert code == 0
    assert seen == [(seen[0][1], seen[0][1])] and "reserve" in seen[0][1]            # right after the reservation
    assert bak.read_text() == ledger.read_text() and '"close"' in bak.read_text()   # and after the close
    assert not (tmp_path / "runs" / "spend_ledger.jsonl.bak.tmp").exists()           # the temp file was renamed away
    # the backup is a temp file plus a rename: a failure while writing the copy leaves the old backup whole
    good = bak.read_text()
    real_replace = os.replace
    try:
        os.replace = lambda *a: (_ for _ in ()).throw(OSError("rename failed"))
        with pytest.raises(OSError):
            c1.backup_ledger(ledger)
    finally:
        os.replace = real_replace
    assert bak.read_text() == good
    # free runs never write a backup
    solo = tmp_path / "solo" / "spend_ledger.jsonl"
    solo.parent.mkdir()
    solo.write_text(json.dumps(_close("x", 0.0, 0.0, FREE)) + "\n")
    b2 = FakeBackend()
    b2.run_dir = solo.parent / "c1-s"
    assert c1.main(["--mode", "bench", "--run-id", "c1-s", *SMALL], backend=b2, environ=ENV, cwd=tmp_path,
                   runs_dir=solo.parent, git=GIT) == 0
    assert not solo.with_name("spend_ledger.jsonl.bak").exists()


def test_the_refusal_message_never_tells_the_owner_to_create_an_empty_ledger(tmp_path):
    (tmp_path / "runs" / "c1-old").mkdir(parents=True)
    (tmp_path / "runs" / "c1-old" / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    msg = c1.ledger_missing_reason(tmp_path / "runs", _ledger(tmp_path))
    assert msg and "create" not in msg.lower() and "final.json" in msg and ".bak" in msg
    assert "--mode adopt-folder --run-id c1-old" in msg and "clear-orphan" not in msg   # a damaged ledger: adopt (books the cap), never clear


def test_a_huge_ledger_amount_is_a_clean_refusal_not_a_crash(tmp_path, capsys, monkeypatch):
    big = "1" + "0" * 400                                                              # 10**400 overflows float()
    for field in ("reserved_usd", "metered_spent_usd", "unmetered_reserve_usd", "recorded_usd"):
        rec = {"event": "reserve", "run_id": "a", "model": PAID, "reserved_usd": 1} if field == "reserved_usd" else \
              {"event": "close", "run_id": "a", "model": PAID, "metered_spent_usd": 1}
        text = json.dumps(rec)[:-1] + f', "{field}": {big}}}'
        _ledger(tmp_path).parent.mkdir(parents=True, exist_ok=True)
        _ledger(tmp_path).write_text(text.replace('"reserved_usd": 1, "reserved_usd"', '"reserved_usd"') + "\n")
        with pytest.raises(ValueError):
            c1.prior_paid_spend(_ledger(tmp_path))
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-ov")
        err = capsys.readouterr().err
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and "Traceback" not in err and "refused:" in err, field
    # an OverflowError from anywhere on the check is also a clean refusal
    def boom(*a, **k):
        raise OverflowError("int too large to convert to float")
    monkeypatch.setattr(c1, "prior_paid_spend", boom)
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-ov2")
    assert code == c1.EXIT_REFUSED and "Traceback" not in capsys.readouterr().err


def test_a_paid_run_may_not_lower_the_unmetered_reserve_below_a_quarter_dollar():
    for mode in ("bench", "train"):
        for bad in ("0", "0.24", "0.249"):
            with pytest.raises(SystemExit):
                c1.parse_args(["--mode", mode, "--base-model", PAID, "--unmetered-reserve-usd", bad])
        assert c1.parse_args(["--mode", mode, "--base-model", PAID, "--unmetered-reserve-usd", "0.25"]).unmetered_reserve_usd == 0.25
    assert c1.parse_args(["--mode", "train", "--unmetered-reserve-usd", "0"]).unmetered_reserve_usd == 0.0    # the free id
    c1.parse_args(["--mode", "dry", "--base-model", PAID, "--unmetered-reserve-usd", "0"])


def test_closes_are_written_under_the_same_lock_as_reservations(tmp_path, monkeypatch):
    import fcntl
    lock = tmp_path / "runs" / "spend_ledger.lock"
    real = c1.append_ledger
    held = {}

    def spy(path, rec):
        with open(lock, "a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(other, fcntl.LOCK_UN)
                held[rec["event"]] = False
            except BlockingIOError:
                held[rec["event"]] = True
        real(path, rec)
    monkeypatch.setattr(c1, "append_ledger", spy)
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL])
    assert code == 0 and held == {"reserve": True, "close": True}


# ------------------------------------------------------------------ repair round 6

def _orphan(tmp_path, run_id="c1-orph", model=PAID):
    """A paid run folder that stopped between its prereg and its reservation: prereg.json and an empty metrics file."""
    d = tmp_path / "runs" / run_id
    d.mkdir(parents=True)
    (d / "prereg.json").write_text(json.dumps({"base_model": model}))
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "prereg", "sha256": "x"}) + "\n")
    return d


def _pin_seeded(tmp_path):
    """Back up and pin the ledger that `_seed` wrote (a seeded ledger is otherwise unpinned)."""
    _bak(tmp_path).write_bytes(_ledger(tmp_path).read_bytes())
    c1.write_pin(_ledger(tmp_path))


def _healthy(tmp_path):
    """A healthy, pinned ledger with one closed paid run: the only state in which clear-orphan is allowed (a cut reservation
    cannot be told from an orphan in any other)."""
    _seed(tmp_path, {**_reserve("c1-base", 5.0), "token": "b" * 32}, {**_close("c1-base", 1.0), "token": "b" * 32})
    _pin_seeded(tmp_path)


def _clear(tmp_path, run_id="c1-orph", extra=()):
    backend = FakeBackend()
    return c1.main(["--mode", "clear-orphan", "--run-id", run_id, *extra], backend=backend, environ=ENV, cwd=tmp_path,
                   runs_dir=tmp_path / "runs", git=GIT), backend


def test_a_paid_run_that_stopped_before_reserving_can_be_cleared_on_a_healthy_pinned_ledger_and_the_clearing_is_logged(tmp_path, monkeypatch, capsys):
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p0")      # a real paid run: ledger, .bak, pin
    assert code == 0 and (tmp_path / "spend_ledger.pin").exists()
    base = c1.prior_paid_spend(_ledger(tmp_path))
    n0 = len(lines(_ledger(tmp_path)))
    real = c1.reserve_spend
    monkeypatch.setattr(c1, "reserve_spend", lambda *a, **k: (_ for _ in ()).throw(OSError("killed before the reservation")))
    code, _, orph = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-orph")
    monkeypatch.setattr(c1, "reserve_spend", real)
    assert code == c1.EXIT_REFUSED and (orph / "prereg.json").exists() and len(lines(_ledger(tmp_path))) == n0
    capsys.readouterr()
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-next")
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "--mode clear-orphan --run-id c1-orph" in err   # blocked by it
    code, backend = _clear(tmp_path)
    assert code == 0 and backend.opened == 0
    assert not (orph / "prereg.json").exists() and (orph / "prereg.json.cleared").exists()       # kept as evidence
    rec = lines(_ledger(tmp_path))
    assert len(rec) == n0 + 1 and rec[-1]["event"] == "orphan_cleared" and rec[-1]["run_id"] == "c1-orph" and rec[-1]["model"] == PAID
    assert "at" in rec[-1] and _ledger(tmp_path).with_name("spend_ledger.jsonl.bak").read_text() == _ledger(tmp_path).read_text()
    assert c1.prior_paid_spend(_ledger(tmp_path)) == base
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-next")
    assert code == 0                                                                       # the block is gone
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-orph")
    assert code == c1.EXIT_REFUSED                                                          # a cleared id is never reused
    code, _ = _clear(tmp_path)
    assert code == c1.EXIT_REFUSED                                                          # and never cleared twice


def test_clear_orphan_is_refused_unless_the_ledger_is_healthy_and_pinned_and_the_gate_names_adopt_instead(tmp_path, monkeypatch, capsys):
    """A first-ever orphan (no ledger) or any damaged ledger: a cut reservation looks the same as an orphan, so clear-orphan
    is never named and refuses; adopt-folder books what the folder's files show, or its run cap when they are incomplete (it can only add)."""
    real = c1.reserve_spend
    monkeypatch.setattr(c1, "reserve_spend", lambda *a, **k: (_ for _ in ()).throw(OSError("killed before the reservation")))
    code, _, orph = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-orph")
    monkeypatch.setattr(c1, "reserve_spend", real)
    assert code == c1.EXIT_REFUSED and not _ledger(tmp_path).exists()
    capsys.readouterr()
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-next")
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and "clear-orphan" not in err and "--mode adopt-folder --run-id c1-orph" in err
    assert "books what its own files show" in err
    assert _clear(tmp_path)[0] == c1.EXIT_REFUSED and (orph / "prereg.json").exists()          # no ledger: refused
    _seed(tmp_path, {**_reserve("c1-base", 5.0), "token": "b" * 32}, {**_close("c1-base", 1.0), "token": "b" * 32})
    _bak(tmp_path).write_bytes(_ledger(tmp_path).read_bytes())                                 # a healthy ledger but NO pin
    assert _clear(tmp_path)[0] == c1.EXIT_REFUSED and (orph / "prereg.json").exists()
    c1.write_pin(_ledger(tmp_path))
    cut = _ledger(tmp_path).read_text().splitlines(keepends=True)[0]
    _ledger(tmp_path).write_text(cut)                                                          # pinned, then cut by a line, .bak cut too:
    _bak(tmp_path).write_text(cut)                                                             # healthy by every test but the pin's
    assert c1.ledger_healthy(_ledger(tmp_path)) and c1.pin_problem(_ledger(tmp_path))
    assert _clear(tmp_path)[0] == c1.EXIT_REFUSED and (orph / "prereg.json").exists()
    assert "clear-orphan" not in c1.folders_vs_ledger(tmp_path / "runs", _ledger(tmp_path))     # the gate does not name it either
    _ledger(tmp_path).write_text("")                                                           # a blank ledger with a hand-made pin of 0 lines
    _bak(tmp_path).unlink()
    c1.pin_path(_ledger(tmp_path)).write_text(json.dumps({"version": 2, "ledger": os.path.realpath(_ledger(tmp_path)), "lines": 0,
                                                          "sha256": c1._lines_hash([]), "recorded_usd": 0.0, "floor_usd": 0.0}) + "\n")
    assert c1.pin_problem(_ledger(tmp_path)) is None and not c1.ledger_healthy(_ledger(tmp_path))
    assert _clear(tmp_path)[0] == c1.EXIT_REFUSED and (orph / "prereg.json").exists()
    assert "clear-orphan" not in c1.folders_vs_ledger(tmp_path / "runs", _ledger(tmp_path))
    _ledger(tmp_path).write_text(cut)
    _bak(tmp_path).write_text(cut)
    _bak(tmp_path).unlink()
    c1.pin_path(_ledger(tmp_path)).unlink()
    (orph / "final.json").unlink(missing_ok=True)                                              # a prereg-only folder: its cap is the evidence
    assert _adopt(tmp_path, "c1-orph") == 0                                                    # adopt books its run cap
    cap = json.loads((orph / "prereg.json").read_text())["caps"]["cost_cap_usd"]
    assert lines(_ledger(tmp_path))[-1]["recorded_usd"] == pytest.approx(cap) and cap > 0


def test_clearing_never_touches_a_run_with_a_ledger_line_or_any_sign_of_spend(tmp_path):
    d = _orphan(tmp_path)
    for name, recs in {"open reservation": [{**_reserve("c1-orph", 5.0), "token": "t" * 32}],
                       "closed": [{**_reserve("c1-orph", 5.0), "token": "t" * 32}, {**_close("c1-orph", 0.0), "token": "t" * 32}],
                       "legacy close": [_close("c1-orph", 0.0)],
                       "free line": [_close("c1-orph", 0.0, 0.0, FREE)]}.items():
        _seed(tmp_path, *recs)
        _pin_seeded(tmp_path)
        before = _ledger(tmp_path).read_text()
        code, _ = _clear(tmp_path)
        assert code == c1.EXIT_REFUSED, name
        assert _ledger(tmp_path).read_text() == before and (d / "prereg.json").exists(), name
    _healthy(tmp_path)
    healthy = _ledger(tmp_path).read_bytes()
    # a folder with any sign of spend is not an orphan
    for what in ("cost line", "eval line", "train step", "checkpoint", "final spent", "unreadable final", "nested metrics"):
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "prereg"}) + "\n")
        for f in ("final.json", "checkpoint_path.txt"):
            (d / f).unlink(missing_ok=True)
        if what == "cost line":
            (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.0}) + "\n")
        elif what == "eval line":
            (d / "metrics.jsonl").write_text(json.dumps({"kind": "eval", "step": 0}) + "\n")
        elif what == "train step":
            (d / "metrics.jsonl").write_text(json.dumps({"kind": "train_step"}) + "\n")
        elif what == "checkpoint":
            (d / "checkpoint_path.txt").write_text("tinker://x\n")
        elif what == "final spent":
            (d / "final.json").write_text(json.dumps({"spent_usd": 0.01}))
        elif what == "unreadable final":
            (d / "final.json").write_text("not json")
        else:
            (d / "metrics.jsonl").write_text("[" * 200000 + "\n")
        code, _ = _clear(tmp_path)
        assert code == c1.EXIT_REFUSED and (d / "prereg.json").exists() and _ledger(tmp_path).read_bytes() == healthy, what
    # and a run with zero recorded spend and a final.json that says so IS an orphan
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "prereg"}) + "\n")
    (d / "final.json").write_text(json.dumps({"status": "refused: spend ledger: killed", "spent_usd": 0.0, "steps": 0, "eval_points": 0}))
    assert _clear(tmp_path)[0] == 0


def test_clearing_refuses_when_the_ledger_looks_deleted_behind_it(tmp_path):
    d = _orphan(tmp_path)
    real = tmp_path / "runs" / "c1-real"                         # a paid run that spent money and is NOT in the ledger
    real.mkdir()
    (real / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (real / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 1.0}) + "\n")
    code, _ = _clear(tmp_path)
    assert code == c1.EXIT_REFUSED and (d / "prereg.json").exists() and not _ledger(tmp_path).exists()
    _healthy(tmp_path)                                                                          # a healthy pinned ledger that lacks the real run
    healthy = _ledger(tmp_path).read_bytes()
    assert _clear(tmp_path)[0] == c1.EXIT_REFUSED and (d / "prereg.json").exists() and _ledger(tmp_path).read_bytes() == healthy
    _seed(tmp_path, {**_reserve("c1-real", 5.0), "token": "r" * 32})                          # once the real run is accounted for
    _pin_seeded(tmp_path)
    assert _clear(tmp_path)[0] == 0
    # other ORPHANS beside it do not block it (they show no spend)
    _orphan(tmp_path, "c1-orph2")
    _orphan(tmp_path, "c1-orph3")
    assert _clear(tmp_path, "c1-orph2")[0] == 0 and _clear(tmp_path, "c1-orph3")[0] == 0
    assert [l["run_id"] for l in lines(_ledger(tmp_path)) if l["event"] == "orphan_cleared"] == ["c1-orph", "c1-orph2", "c1-orph3"]


def test_clearing_needs_a_paid_prereg_the_run_id_and_the_lock_and_never_the_spend_ledger_flag(tmp_path):
    _healthy(tmp_path)
    assert _clear(tmp_path, "c1-none")[0] == c1.EXIT_REFUSED                                 # no such folder
    free = tmp_path / "runs" / "c1-free"
    free.mkdir(parents=True)
    (free / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    assert _clear(tmp_path, "c1-free")[0] == c1.EXIT_REFUSED                                 # a free prereg is not its business
    _orphan(tmp_path)
    assert _clear(tmp_path, extra=["--spend-ledger", str(tmp_path / "x.jsonl")])[0] == c1.EXIT_REFUSED
    backend = FakeBackend()
    assert c1.main(["--mode", "clear-orphan", *[]], backend=backend, environ=ENV, cwd=tmp_path, runs_dir=tmp_path / "runs",
                   git=GIT) == c1.EXIT_REFUSED                                                # no --run-id
    assert c1.main(["--mode", "clear-orphan", "--run-id", "../evil"], backend=backend, environ=ENV, cwd=tmp_path,
                   runs_dir=tmp_path / "runs", git=GIT) == c1.EXIT_REFUSED
    import fcntl
    lock = tmp_path / "runs" / "spend_ledger.lock"
    held = []
    real_append = c1.append_ledger

    def spy(path, rec):
        with open(lock, "a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(other, fcntl.LOCK_UN)
                held.append(False)
            except BlockingIOError:
                held.append(True)
        real_append(path, rec)
    c1.append_ledger = spy
    try:
        assert _clear(tmp_path)[0] == 0
    finally:
        c1.append_ledger = real_append
    assert held == [True]                                                                     # the clearing is under the lock


def test_the_c0_free_allowlist_is_exact_and_matches_the_price_table():
    t = c1.c0()
    assert t.FREE_MODEL_IDS == (t.DEFAULT_MODEL,) and c1.FREE_MODEL in t.FREE_MODEL_IDS
    assert all(m in t.FREE_MODEL_IDS for m, p in c1.PRICES.items() if not (p.prefill or p.cached or p.sample or p.train))
    assert not any(m in t.FREE_MODEL_IDS for m, p in c1.PRICES.items() if p.prefill or p.cached or p.sample or p.train)
    for bad in ("evil/Paid-Model:free", "thinkingmachines/Inkling-2-Mini:free", c1.FREE_MODEL + " ", c1.FREE_MODEL.upper(),
                "x:peft:65536:free", PAID, ""):
        assert t.model_problem(bad), bad                    # ends in ':free' is not enough
    assert t.model_problem(c1.FREE_MODEL) is None


def test_a_case_variant_of_the_default_ledger_is_refused_for_a_free_run(tmp_path):
    go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p1")
    ledger, bak = _ledger(tmp_path), _ledger(tmp_path).with_name("spend_ledger.jsonl.bak")
    good_bak = bak.read_text()
    ci = _case_insensitive(tmp_path)                                                         # (Neon r40 F16: case variants are one file only where the volume folds case)
    assert c1.same_path(ledger, ledger.parent / "Spend_Ledger.jsonl") is ci and c1.same_path(ledger, ledger.parent / "SPEND_LEDGER.JSONL") is ci
    assert not c1.same_path(ledger, ledger.parent / "other.jsonl")
    hard = tmp_path / "hardalias.jsonl"
    os.link(ledger, hard)
    assert c1.same_path(ledger, hard)                                                       # the same inode under another name
    hard.unlink()
    ledger.unlink()                                                                         # a deleted ledger: the alias must not recreate it
    for spelling in (("Spend_Ledger.jsonl", "SPEND_LEDGER.JSONL", "spend_ledger.JSONL") if ci else ()):      # (on a volume that keeps case they are other files)
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(ledger.parent / spelling), *SMALL], run_id="c1-fa")
        assert code == c1.EXIT_REFUSED and backend.opened == 0, spelling
    assert not any(p.name.lower() == "spend_ledger.jsonl" for p in ledger.parent.iterdir())
    assert bak.read_text() == good_bak                                                      # and the backup is untouched


def test_a_moved_or_renamed_runs_folder_does_not_start_a_fresh_ledger(tmp_path, capsys):
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p1")
    pin = tmp_path / "spend_ledger.pin"
    assert code == 0 and json.loads(pin.read_text())["ledger"] == os.path.realpath(_ledger(tmp_path))     # pinned at the first reservation
    runs = tmp_path / "runs"
    runs.rename(tmp_path / "runs.old")                                                      # the folder is renamed away
    capsys.readouterr()
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p2")
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "pinned" in capsys.readouterr().err
    assert not (runs / "spend_ledger.jsonl").exists()
    # ... or moved elsewhere and used from there: the pin names the original place
    moved = tmp_path / "elsewhere"
    (tmp_path / "runs.old").rename(moved)
    backend = FakeBackend()
    backend.run_dir = moved / "c1-p3"
    code = c1.main(["--mode", "bench", "--base-model", PAID, "--run-id", "c1-p3", *SMALL], backend=backend, environ=ENV,
                   cwd=tmp_path, runs_dir=moved, git=GIT)
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "pinned to" in capsys.readouterr().err
    # put back: allowed again
    moved.rename(runs)
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p4")
    assert code == 0
    # an unreadable pin refuses too, and an emptied ledger beside a pin with no backup is refused with no run folder in sight
    pin.write_text("not json")
    assert go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p5")[0] == c1.EXIT_REFUSED
    pin.write_text(json.dumps({"ledger": os.path.realpath(_ledger(tmp_path))}))
    for p in runs.iterdir():
        if p.is_dir():
            shutil_rm(p)
    (runs / "spend_ledger.jsonl").write_text("")
    (runs / "spend_ledger.jsonl.bak").unlink()
    assert go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-p6")[0] == c1.EXIT_REFUSED


def shutil_rm(p):
    import shutil
    shutil.rmtree(p)


def test_the_ledger_location_comes_from_the_passwd_database_not_home(tmp_path, monkeypatch):
    import pwd
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    assert c1.canonical_home() == real_home and c1.GYM_HOME == real_home / "valedia-data" / "tinker_gym"
    monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
    assert c1.canonical_home() == real_home                                                  # $HOME is not consulted
    fresh = _load("c1_train")                                                                # a module imported under a new $HOME
    assert fresh.RUNS_DIR == real_home / "valedia-data" / "tinker_gym" / "runs" and str(tmp_path) not in str(fresh.RUNS_DIR)
    assert fresh.default_ledger(fresh.RUNS_DIR) == real_home / "valedia-data" / "tinker_gym" / "runs" / "spend_ledger.jsonl"


def test_deeply_nested_json_is_a_clean_refusal_everywhere_it_is_read(tmp_path, capsys):
    deep = "[" * 200000
    _ledger(tmp_path).parent.mkdir(parents=True)
    _ledger(tmp_path).write_text(deep + "\n")
    with pytest.raises(ValueError):
        c1.prior_paid_spend(_ledger(tmp_path))
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-deep")
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "Traceback" not in err and "refused:" in err
    (tmp_path / "runs" / "c1-d1").mkdir()                                                   # a deeply nested prereg is unreadable
    (tmp_path / "runs" / "c1-d1" / "prereg.json").write_text(deep)
    _ledger(tmp_path).write_text("")
    assert c1.ledger_looks_deleted(tmp_path / "runs", _ledger(tmp_path)) == "c1-d1"          # unreadable counts as spend
    (tmp_path / "runs" / "spend_ledger.jsonl.bak").unlink(missing_ok=True)
    pin = tmp_path / "spend_ledger.pin"
    pin.write_text(deep)
    assert "cannot be read" in c1.pin_problem(_ledger(tmp_path))
    d = tmp_path / "runs" / "c1-d2"                                                         # the orphan checks read JSON too
    d.mkdir()
    (d / "metrics.jsonl").write_text(deep + "\n")
    (d / "prereg.json").write_text(deep)
    assert c1._never_spent(d) is False and c1._paid_prereg_model(d) is None


def test_a_run_id_collision_or_the_27th_automatic_id_is_a_clean_refusal(tmp_path, capsys, monkeypatch):
    (tmp_path / "runs" / "c1-taken").mkdir(parents=True)
    monkeypatch.setattr(c1, "make_run_id", lambda *a, **k: "c1-taken")                      # another process took the id
    backend = FakeBackend()
    code = c1.main(["--mode", "bench", *SMALL], backend=backend, environ=ENV, cwd=tmp_path, runs_dir=tmp_path / "runs", git=GIT)
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "Traceback" not in err and "already exists" in err
    monkeypatch.undo()
    code, backend, _ = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-taken")           # an explicit existing id
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    for letter in "abcdefghijklmnopqrstuvwxyz":                                               # 26 runs today already
        (tmp_path / "runs" / _today_id(letter)).mkdir(exist_ok=True)
    backend = FakeBackend()
    code = c1.main(["--mode", "bench", *SMALL], backend=backend, environ=ENV, cwd=tmp_path, runs_dir=tmp_path / "runs", git=GIT)
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "Traceback" not in err and "26 runs" in err


# ------------------------------------------------------------------ repair round 7: clear-orphan is not a laundry

def _bak(tmp_path):
    return _ledger(tmp_path).with_name("spend_ledger.jsonl.bak")


def _two_reservations(tmp_path):
    """A real ledger with run A's open reservation of $20 and run X's of $3, its backup and its pin."""
    ledger = _ledger(tmp_path)
    c1.reserve_spend(ledger, "c1-a", PAID, 20.0)
    c1.reserve_spend(ledger, "c1-x", PAID, 3.0)
    assert len(lines(ledger)) == 2 and _bak(tmp_path).read_bytes() == ledger.read_bytes()
    assert (tmp_path / "spend_ledger.pin").exists()
    return ledger


def _paid_reserve_is_refused(tmp_path, run_id):
    """The deleted-ledger test: with the ledger gone, a fresh paid run reserving a full $25 must not be allowed."""
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "25", *SMALL], run_id=run_id)
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    with pytest.raises(c1.LedgerRefused):
        c1.reserve_spend(_ledger(tmp_path), run_id + "-direct", PAID, 25.0)


def test_clear_orphan_cannot_launder_a_deleted_ledger_into_a_second_25_dollars(tmp_path):
    ledger = _two_reservations(tmp_path)                       # $23 reserved and open
    _orphan(tmp_path, "c1-b")
    bak_before = _bak(tmp_path).read_bytes()
    ledger.unlink()                                            # the ledger is deleted; the pin and the backup remain
    for variant in ("pin present", "pin absent"):
        if variant == "pin absent":
            (tmp_path / "spend_ledger.pin").unlink()
        code, _ = _clear(tmp_path, "c1-b")
        assert code == c1.EXIT_REFUSED, variant
        assert _bak(tmp_path).read_bytes() == bak_before and not ledger.exists(), variant     # the backup is byte-identical
        assert (tmp_path / "runs" / "c1-b" / "prereg.json").exists()
        _paid_reserve_is_refused(tmp_path, "c1-n" + variant[4])      # so $23 + $25 never happens (nor a fresh $89)
        assert _bak(tmp_path).read_bytes() == bak_before
    # the cleared id is run A itself (its own folder looks like an orphan): refused as well
    d = _orphan(tmp_path, "c1-a")
    assert _clear(tmp_path, "c1-a")[0] == c1.EXIT_REFUSED and (d / "prereg.json").exists()
    assert _bak(tmp_path).read_bytes() == bak_before


def test_clear_orphan_refuses_a_truncated_ledger_and_the_paid_gate_does_too(tmp_path):
    ledger = _two_reservations(tmp_path)
    _orphan(tmp_path, "c1-b")
    full = ledger.read_text()
    bak_before = _bak(tmp_path).read_bytes()
    ledger.write_text(full.splitlines()[0] + "\n")             # the second line is cut off: it is only in the backup
    code, _ = _clear(tmp_path, "c1-b")
    assert code == c1.EXIT_REFUSED and _bak(tmp_path).read_bytes() == bak_before
    assert ledger.read_text() == full.splitlines()[0] + "\n" and (tmp_path / "runs" / "c1-b" / "prereg.json").exists()
    assert c1.ledger_missing_reason(tmp_path / "runs", ledger) and "restore from .bak" in c1.ledger_missing_reason(tmp_path / "runs", ledger)
    _paid_reserve_is_refused(tmp_path, "c1-t")                  # the cut ledger no longer hides the $3 from a new $25 either
    ledger.write_text("")                                      # emptied instead of cut
    assert _clear(tmp_path, "c1-b")[0] == c1.EXIT_REFUSED and _bak(tmp_path).read_bytes() == bak_before
    ledger.write_text(full)                                    # healthy again: now the clearing works and the backup only grows
    assert _clear(tmp_path, "c1-b")[0] == 0
    new_bak = _bak(tmp_path).read_text().splitlines()
    assert all(l in new_bak for l in bak_before.decode().splitlines()) and len(new_bak) == len(bak_before.decode().splitlines()) + 1
    assert _bak(tmp_path).read_bytes() == ledger.read_bytes()
    assert c1.prior_paid_spend(ledger) == 23.0                  # the open reservations still count after the clearing


def test_a_pinned_ledger_that_is_deleted_together_with_its_backup_is_never_cleared_around(tmp_path):
    _two_reservations(tmp_path)
    _orphan(tmp_path, "c1-b")
    _ledger(tmp_path).unlink()
    _bak(tmp_path).unlink()                                    # the pin is all that is left of the $23
    assert (tmp_path / "spend_ledger.pin").exists()
    code, _ = _clear(tmp_path, "c1-b")
    assert code == c1.EXIT_REFUSED
    assert not _ledger(tmp_path).exists() and not _bak(tmp_path).exists()           # nothing was created
    assert (tmp_path / "runs" / "c1-b" / "prereg.json").exists()
    _paid_reserve_is_refused(tmp_path, "c1-p")


def test_the_backup_is_never_shrunk_or_replaced_by_a_smaller_ledger(tmp_path):
    ledger = _two_reservations(tmp_path)
    before = _bak(tmp_path).read_bytes()
    ledger.write_text(ledger.read_text().splitlines()[0] + "\n")
    with pytest.raises(c1.LedgerRefused, match="never shrunk"):
        c1.backup_ledger(ledger)
    assert _bak(tmp_path).read_bytes() == before
    ledger.write_bytes(before + b'{"event": "orphan_cleared", "run_id": "c1-q", "model": "' + PAID.encode() + b'"}\n')
    c1.backup_ledger(ledger)                                    # a superset is fine
    assert _bak(tmp_path).read_bytes() == ledger.read_bytes()
    assert c1._lines_missing(_bak(tmp_path), ledger) == 0 and c1._lines_missing(tmp_path / "none", ledger) == 0


def test_clear_orphan_matches_run_ids_exactly_and_never_through_an_alias(tmp_path):
    ledger = _two_reservations(tmp_path)                       # c1-a is reserved
    runs = tmp_path / "runs"
    a = _orphan(tmp_path, "c1-a")                              # its folder, which still shows a paid prereg and no spend
    bak_before = _bak(tmp_path).read_bytes()
    assert _clear(tmp_path, "C1-A")[0] == c1.EXIT_REFUSED      # a case alias of the reserved folder
    (runs / "c1-z").symlink_to(a)                              # a symlink named like a fresh run
    assert _clear(tmp_path, "c1-z")[0] == c1.EXIT_REFUSED
    assert (a / "prereg.json").exists() and not (a / "prereg.json.cleared").exists()
    # a symlink to a genuine orphan that the ledger knows nothing about: clearing "through" it is refused too
    w = _orphan(tmp_path, "c1-w")
    (runs / "c1-wl").symlink_to(w)
    assert _clear(tmp_path, "c1-wl")[0] == c1.EXIT_REFUSED
    assert (w / "prereg.json").exists() and not (w / "prereg.json.cleared").exists() and len(lines(ledger)) == 2
    (runs / "c1-wl").unlink()
    shutil_rm(w)
    # a folder that differs from a ledger id only in case
    q = _orphan(tmp_path, "C1-X")                              # the ledger holds c1-x
    assert _clear(tmp_path, "C1-X")[0] == c1.EXIT_REFUSED and (q / "prereg.json").exists()
    # a real folder that is the same directory as a ledger id's (that id is a symlink to it)
    real = _orphan(tmp_path, "c1-real")
    (runs / "c1-a").rename(runs / "c1-a.moved")
    (runs / "c1-a").symlink_to(real)
    assert _clear(tmp_path, "c1-real")[0] == c1.EXIT_REFUSED and (real / "prereg.json").exists()
    assert _bak(tmp_path).read_bytes() == bak_before and len(lines(ledger)) == 2
    # the plain case still works
    (runs / "c1-a").unlink()
    (runs / "c1-a.moved").rename(runs / "c1-a")
    (runs / "c1-z").unlink()
    (runs / "c1-a" / "prereg.json").unlink()
    _orphan(tmp_path, "c1-ok")
    assert _clear(tmp_path, "c1-ok")[0] == 0 and (runs / "c1-ok" / "prereg.json.cleared").exists()
    assert _bak(tmp_path).read_bytes().startswith(bak_before) and len(lines(ledger)) == 3


def test_an_unreadable_folder_or_prereg_counts_as_spend_for_clear_orphan(tmp_path):
    _healthy(tmp_path)
    healthy = _ledger(tmp_path).read_bytes()
    _orphan(tmp_path, "c1-b")
    other = _orphan(tmp_path, "c1-other")
    prereg = other / "prereg.json"
    cases = {"prereg unreadable": lambda: prereg.chmod(0), "folder unreadable": lambda: other.chmod(0),
             "prereg garbage": lambda: prereg.write_text("not json"), "prereg unknown model": lambda: prereg.write_text(json.dumps({"base_model": "x/y"}))}
    for name, make in cases.items():
        make()
        try:
            code, _ = _clear(tmp_path, "c1-b")
        finally:
            other.chmod(0o755)
            prereg.chmod(0o644)
        assert code == c1.EXIT_REFUSED, name
        assert (tmp_path / "runs" / "c1-b" / "prereg.json").exists() and _ledger(tmp_path).read_bytes() == healthy, name
        prereg.write_text(json.dumps({"base_model": PAID}))
    # the target folder itself unreadable: refused as well
    tgt = tmp_path / "runs" / "c1-b"
    (tgt / "prereg.json").chmod(0)
    try:
        assert _clear(tmp_path, "c1-b")[0] == c1.EXIT_REFUSED
    finally:
        (tgt / "prereg.json").chmod(0o644)
    assert c1._folder_status(tgt) == ("paid", PAID) and c1._folder_status(tmp_path / "none-here") == ("none", None)
    (tgt / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    assert c1._folder_status(tgt) == ("free", FREE)
    other.chmod(0o755)


def test_a_free_run_may_not_name_the_ledgers_backup_lock_or_pin(tmp_path):
    _two_reservations(tmp_path)
    runs = tmp_path / "runs"
    for target in (runs / "spend_ledger.jsonl.bak", runs / "spend_ledger.lock", tmp_path / "spend_ledger.pin",
                   runs / "spend_ledger.jsonl.bak.tmp", runs / "Spend_Ledger.JSONL.BAK", runs / "SPEND_LEDGER.LOCK",
                   tmp_path / "spend_ledger.pin.tmp"):
        before = target.read_bytes() if target.exists() else None
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(target), *SMALL], run_id="c1-fz")
        assert code == c1.EXIT_REFUSED and backend.opened == 0, target.name
        assert (target.read_bytes() if target.exists() else None) == before
    code, _, _ = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(tmp_path / "ok.jsonl"), *SMALL], run_id="c1-fy")
    assert code == 0


# ------------------------------------------------------------------ repair round 8

def test_a_planted_backup_temp_symlink_cannot_truncate_the_ledger(tmp_path):
    ledger = _two_reservations(tmp_path)
    before, bak_before = ledger.read_bytes(), _bak(tmp_path).read_bytes()
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    tmp_link = ledger.with_name("spend_ledger.jsonl.bak.tmp")
    for target in (ledger.name, str(victim), str(tmp_path / "does-not-exist")):          # the p5 shape, and others
        tmp_link.symlink_to(target)
        with pytest.raises(c1.LedgerRefused):
            c1.reserve_spend(ledger, "c1-b", PAID, 1.0)
        with pytest.raises(c1.LedgerRefused):
            c1.backup_ledger(ledger)
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-pl")
        assert code == c1.EXIT_REFUSED and backend.opened == 0
        assert ledger.read_bytes() == before and _bak(tmp_path).read_bytes() == bak_before     # nothing was appended or cut
        assert victim.read_text() == "keep me" and not _bak(tmp_path).is_symlink()
        tmp_link.unlink()
    # a leftover temp that is a regular file is simply replaced
    tmp_link.write_text("stale")
    c1.backup_ledger(ledger)
    assert not tmp_link.exists() and _bak(tmp_path).read_bytes() == before
    # the direct writer: a symlink is a refusal (never followed, never truncated), a regular leftover is unlinked first
    link = tmp_path / "link.tmp"
    link.symlink_to(victim)
    with pytest.raises(c1.LedgerRefused):
        c1._write_new_file(link, b"x")
    assert victim.read_text() == "keep me"
    reg = tmp_path / "reg.tmp"
    reg.write_text("old")
    c1._write_new_file(reg, b"new")
    assert reg.read_bytes() == b"new" and not reg.is_symlink()


def test_every_file_the_guard_writes_or_trusts_must_be_a_regular_file_or_absent(tmp_path):
    ledger = _two_reservations(tmp_path)
    decoy = tmp_path / "decoy"
    decoy.write_text("")
    names = {"ledger": ledger, "backup": _bak(tmp_path), "backup temp": ledger.with_name("spend_ledger.jsonl.bak.tmp"),
             "lock": ledger.parent / "spend_ledger.lock", "pin": tmp_path / "spend_ledger.pin",
             "pin temp": tmp_path / "spend_ledger.pin.tmp"}
    for what, path in names.items():
        held = path.read_bytes() if path.exists() else None
        if path.exists():
            path.rename(path.with_name(path.name + ".held"))
        path.symlink_to(decoy)
        try:
            with pytest.raises(c1.LedgerRefused):
                c1.check_ledger_path(ledger)
            code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-sy")
            assert code == c1.EXIT_REFUSED and backend.opened == 0, what
        finally:
            path.unlink()
            if held is not None:
                path.with_name(path.name + ".held").rename(path)
        assert decoy.read_text() == ""
    for what, path in names.items():                                       # a directory is not a regular file either
        if not path.exists():
            path.mkdir()
            try:
                with pytest.raises(c1.LedgerRefused):
                    c1.check_ledger_path(ledger)
            finally:
                path.rmdir()
    c1.check_ledger_path(ledger)                                           # all regular or absent: fine


def test_the_paid_gate_pins_a_healthy_unpinned_ledger_only_after_it_has_decided_to_go_ahead(tmp_path, capsys):
    ledger = _ledger(tmp_path)
    _seed(tmp_path, _close("old", 88.5, 0.5))                                # a live install: a close, no pin, no backup
    pin = tmp_path / "spend_ledger.pin"
    assert not pin.exists()
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "1", *SMALL], run_id="c1-g1")
    assert code == c1.EXIT_REFUSED and backend.opened == 0                    # 89 + 1 > 89: the gate says no ...
    assert not pin.exists() and not (tmp_path / "runs" / "c1-g1").exists()    # ... and a refusal creates no pin and no run folder
    other = tmp_path / "ahead"                                                # a healthy unpinned ledger with room: the run goes ahead
    _seed(other, _close("old", 1.0, 0.5))
    assert not (other / "spend_ledger.pin").exists()
    code, backend, _ = go(other, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "1", *RES0, *SMALL], run_id="c1-g0")
    assert code == 0 and (other / "spend_ledger.pin").exists()               # a run that goes ahead pins the ledger
    assert c1.ensure_pin(ledger) is True and pin.exists()                    # (the pin the refused run did not write)
    runs = tmp_path / "runs"
    capsys.readouterr()
    runs.rename(tmp_path / "runs.aside")                                     # now runs/ is moved aside
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-g2")
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "pinned" in err and ("0 lines" in err or "missing or empty" in err)
    assert not (runs / "spend_ledger.jsonl").exists()
    (tmp_path / "runs.aside").rename(runs)
    assert c1.ensure_pin(ledger) is False                                    # already pinned: nothing to do
    # an unhealthy ledger is NOT pinned: a ledger that lacks lines its backup holds, a blank one, an unreadable one
    pin.unlink()
    for name, setup in {"lacks bak lines": lambda: (_bak(tmp_path).write_text(ledger.read_text() + ledger.read_text())),
                        "blank": lambda: (_bak(tmp_path).unlink(missing_ok=True), ledger.write_text("")),
                        "unreadable": lambda: (_bak(tmp_path).unlink(missing_ok=True), ledger.write_text("not json\n"))}.items():
        _seed(tmp_path, _close("old", 24.5, 0.5))
        _bak(tmp_path).unlink(missing_ok=True)
        setup()
        assert c1.ensure_pin(ledger) is False and not pin.exists(), name
    assert c1.ledger_healthy(ledger) is False


def test_ensure_pin_never_creates_a_folder_a_lock_or_a_pin_for_a_ledger_that_is_not_there(tmp_path):
    ledger = tmp_path / "gym" / "runs" / "spend_ledger.jsonl"                 # nothing exists yet
    assert c1.ensure_pin(ledger) is False
    assert not (tmp_path / "gym").exists()                                    # no folder, no lock, no pin
    ledger.parent.mkdir(parents=True)
    assert c1.ensure_pin(ledger) is False and list(ledger.parent.iterdir()) == [] and not (tmp_path / "gym" / "spend_ledger.pin").exists()
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "25", "--eval-n", "20",
                                     "--train-count", "100", "--eval-count", "100", "--unmetered-reserve-usd", "0.25",
                                     "--max-steps", "1"], run_id="c1-first")   # a first-ever run: gate, then the reservation
    assert code == 0 and (tmp_path / "spend_ledger.pin").exists()


def test_the_paid_gate_counts_unreadable_folders_and_spend_without_a_prereg(tmp_path, capsys):
    runs = tmp_path / "runs"
    runs.mkdir()
    ledger = _ledger(tmp_path)
    assert c1.ledger_looks_deleted(runs, ledger) is None
    cases = {}

    def make(name, prereg=None, metrics=None, final=None, ckpt=False, mode=None):
        d = runs / name
        d.mkdir()
        if prereg is not None:
            (d / "prereg.json").write_text(prereg)
        if metrics is not None:
            (d / "metrics.jsonl").write_text(metrics)
        if final is not None:
            (d / "final.json").write_text(final)
        if ckpt:
            (d / "checkpoint_path.txt").write_text("tinker://x\n")
        if mode is not None:
            (d / "prereg.json").chmod(mode)
        return d
    specs = {"corrupt prereg": dict(prereg="not json"), "unknown model prereg": dict(prereg=json.dumps({"base_model": "x/y"})),
             "mode 000 prereg": dict(prereg=json.dumps({"base_model": FREE}), mode=0),
             "paid prereg": dict(prereg=json.dumps({"base_model": PAID})),
             "cost without prereg": dict(metrics=json.dumps({"kind": "cost", "usd": 0.5}) + "\n"),
             "final spend without prereg": dict(final=json.dumps({"spent_usd": 0.5})),
             "checkpoint without prereg": dict(ckpt=True),
             "garbage metrics without prereg": dict(metrics="not json\n"),
             "spend in a free-model folder": dict(prereg=json.dumps({"base_model": FREE}),
                                                  metrics=json.dumps({"kind": "cost", "usd": 0.25}) + "\n")}
    for name, spec in specs.items():
        d = make("c1-case", **spec)
        try:
            assert c1.ledger_looks_deleted(runs, ledger) == "c1-case", name
            assert c1.ledger_missing_reason(runs, ledger) and "c1-case" in c1.ledger_missing_reason(runs, ledger), name
            code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-gx")
            err = capsys.readouterr().err
            assert code == c1.EXIT_REFUSED and backend.opened == 0 and "c1-case" in err, name
        finally:
            (d / "prereg.json").chmod(0o644) if (d / "prereg.json").exists() else None
            import shutil
            shutil.rmtree(d)
    # the folder itself unreadable (mode 000)
    d = make("c1-case", prereg=json.dumps({"base_model": FREE}))
    d.chmod(0)
    try:
        assert c1.ledger_looks_deleted(runs, ledger) == "c1-case"
    finally:
        d.chmod(0o755)
    import shutil
    shutil.rmtree(d)
    # benign folders do not count: a free run with all-zero cost lines, a symlink, a plain file; and the asker's own folder
    make("c1-free", prereg=json.dumps({"base_model": FREE}), metrics=json.dumps({"kind": "cost", "usd": 0.0}) + "\n",
         final=json.dumps({"spent_usd": 0.0}))
    (runs / "c1-free" / "train.log").write_text(_c0_line(FREE, "c1-free"))                      # a real free run's own log vouches for its files
    (runs / "c1-link").symlink_to(runs / "c1-free")
    (runs / "notes.txt").write_text("x")
    assert c1.ledger_looks_deleted(runs, ledger) is None
    make("c1-me", prereg=json.dumps({"base_model": PAID}))
    assert c1.ledger_looks_deleted(runs, ledger, skip="c1-me") is None and c1.ledger_looks_deleted(runs, ledger) == "c1-me"


def test_clear_orphan_refuses_when_another_folder_without_a_paid_prereg_shows_real_spend(tmp_path):
    _healthy(tmp_path)
    d = _orphan(tmp_path, "c1-b")
    other = tmp_path / "runs" / "c1-other"
    other.mkdir()
    (other / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 2.0}) + "\n")       # no prereg at all
    assert _clear(tmp_path, "c1-b")[0] == c1.EXIT_REFUSED and (d / "prereg.json").exists()
    (other / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.0}) + "\n")       # zero cost: harmless ...
    assert _clear(tmp_path, "c1-b")[0] == c1.EXIT_REFUSED                                       # ... but a post-open file with no free log is not
    (other / "train.log").write_text(_c0_line(FREE, "c1-other"))                                 # a free log vouches for it
    assert _clear(tmp_path, "c1-b")[0] == 0


def test_a_self_looping_symlink_run_id_is_a_clean_refusal_in_clear_orphan(tmp_path, capsys):
    runs = tmp_path / "runs"
    runs.mkdir()
    os.symlink("c1-loop", runs / "c1-loop")                                   # c1-loop -> c1-loop
    os.symlink("c1-b2", runs / "c1-b1")
    os.symlink("c1-b1", runs / "c1-b2")                                       # a two-step loop
    for rid in ("c1-loop", "c1-b1"):
        code, backend = _clear(tmp_path, rid)
        err = capsys.readouterr().err
        assert code == c1.EXIT_REFUSED and "Traceback" not in err and "refused:" in err, rid
    with pytest.raises(c1.LedgerRefused, match="cannot be resolved"):
        c1.clear_orphan_prereg(runs, _ledger(tmp_path), "c1-loop")


def test_same_run_covers_case_and_the_same_folder_independently(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    assert c1.same_run(runs, "c1-x", "c1-x") and c1.same_run(runs, "c1-x", "C1-X")        # no folders at all: case alone
    assert not c1.same_run(runs, "c1-x", "c1-y")
    (runs / "c1-real").mkdir()
    (runs / "c1-alias").symlink_to(runs / "c1-real")
    assert c1.same_run(runs, "c1-alias", "c1-real") and c1.same_run(runs, "c1-real", "c1-alias")   # one inode, two names
    assert not c1.same_run(runs, "c1-alias", "c1-nothing")


def test_lines_missing_counts_duplicates_not_just_kinds(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    old.write_text("A\nA\nB\n")
    new.write_text("A\nB\n")
    assert c1._lines_missing(old, new) == 1                                  # one A was lost: a set would say 0
    new.write_text("B\n")
    assert c1._lines_missing(old, new) == 2
    new.write_text("A\nA\nB\nC\n")
    assert c1._lines_missing(old, new) == 0
    new.write_text("A \nA\n B\n")                                             # whitespace is trimmed
    assert c1._lines_missing(old, new) == 0
    # and through the guard: a ledger that lost a duplicated line is not healthy
    ledger = _ledger(tmp_path)
    c1.reserve_spend(ledger, "c1-a", PAID, 2.0)
    line = ledger.read_text()
    _bak(tmp_path).write_text(line + line)                                    # the backup knew a duplicate that the ledger lost
    assert c1.ledger_healthy(ledger) is False and "restore from .bak" in c1.ledger_missing_reason(tmp_path / "runs", ledger)


def test_a_case_alias_of_a_genuine_unreserved_orphan_is_refused_by_the_listing_alone(tmp_path):
    _healthy(tmp_path)
    w = _orphan(tmp_path, "c1-w2")                                            # nothing in the ledger knows this run
    assert _clear(tmp_path, "C1-W2")[0] == c1.EXIT_REFUSED
    assert (w / "prereg.json").exists()
    assert _clear(tmp_path, "c1-w2")[0] == 0                                   # its true name works


# ------------------------------------------------------------------ repair round 9

def _snapshot(paths):
    return {str(p): ((p.read_bytes(), p.stat().st_mtime_ns) if p.exists() else None) for p in paths}


def _guard_files(tmp_path):
    runs = tmp_path / "runs"
    return [runs / "spend_ledger.jsonl", runs / "spend_ledger.jsonl.bak", runs / "spend_ledger.jsonl.bak.tmp",
            runs / "spend_ledger.lock", tmp_path / "spend_ledger.pin", tmp_path / "spend_ledger.pin.tmp"]


@pytest.mark.parametrize("keep_pin", [True, False])
def test_a_free_run_cannot_turn_an_emptied_ledger_into_a_passable_one(tmp_path, keep_pin):
    ledger = _ledger(tmp_path)
    c1.reserve_spend(ledger, "c1-a", PAID, 20.0)                        # a crashed run's open $20
    d = tmp_path / "runs" / "c1-a"
    d.mkdir()
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    ledger.write_text("")                                               # the ledger is emptied and its backup is lost
    _bak(tmp_path).unlink()
    if not keep_pin:
        (tmp_path / "spend_ledger.pin").unlink()
    code, backend, free_dir = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-free1")
    assert code == 0 and ledger.read_text() == "" and not _bak(tmp_path).exists()      # the free run wrote nothing there
    assert (free_dir / "free_log.jsonl").exists()                                       # its own log is in its folder
    for cap in ("22", "25", "1"):
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", cap, *SMALL], run_id="c1-b")
        assert code == c1.EXIT_REFUSED and backend.opened == 0, cap
    with pytest.raises(c1.LedgerRefused):
        c1.reserve_spend(ledger, "c1-c", PAID, 22.0)


def test_a_free_run_after_the_runs_folder_was_swapped_for_one_with_an_empty_ledger(tmp_path):
    ledger = _ledger(tmp_path)
    c1.reserve_spend(ledger, "c1-a", PAID, 20.0)
    runs = tmp_path / "runs"
    runs.rename(tmp_path / "runs.aside")                                # runs/ moved aside ...
    runs.mkdir()
    ledger.write_text("")                                               # ... an empty ledger appears ...
    code, backend, _ = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-free2")      # ... then one free run
    assert code == 0 and ledger.read_text() == "" and not _bak(tmp_path).exists()
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "22", *SMALL], run_id="c1-b")
    assert code == c1.EXIT_REFUSED and backend.opened == 0


def test_a_free_run_touches_none_of_the_paid_ledgers_files(tmp_path):
    ledger = _two_reservations(tmp_path)
    files = _guard_files(tmp_path)
    before, names = _snapshot(files), sorted(p.name for p in (tmp_path / "runs").iterdir())
    for mode in ("bench", "train"):
        code, _, _ = go(tmp_path, ["--mode", mode, "--max-steps", "1", *SMALL], run_id=f"c1-free-{mode}")
        assert code == 0
    assert _snapshot(files) == before                                                  # bytes and mtimes, all six names
    assert sorted(p.name for p in (tmp_path / "runs").iterdir()) == sorted(names + ["c1-free-bench", "c1-free-train"])
    # a free run on a bare runs folder creates no ledger, backup, lock or pin
    solo = tmp_path / "solo"
    b2 = FakeBackend()
    b2.run_dir = solo / "c1-s"
    assert c1.main(["--mode", "bench", "--run-id", "c1-s", *SMALL], backend=b2, environ=ENV, cwd=tmp_path, runs_dir=solo,
                   git=GIT) == 0
    assert [p.name for p in solo.iterdir()] == ["c1-s"] and not (tmp_path / "spend_ledger.pin.tmp").exists()


def _pin(tmp_path):
    return json.loads((tmp_path / "spend_ledger.pin").read_text())


def test_the_pin_is_a_high_water_mark_moved_only_by_a_reservation_or_a_close(tmp_path):
    ledger = _ledger(tmp_path)
    seen = []
    real = c1.append_ledger

    def spy(path, rec):                                                   # the pin as it is AT the moment of each write
        pin = tmp_path / "spend_ledger.pin"
        seen.append((rec["event"], json.loads(pin.read_text())["lines"] if pin.exists() else None))
        real(path, rec)
    c1.append_ledger = spy
    try:
        token = c1.reserve_spend(ledger, "c1-a", PAID, 20.0)
        assert seen == [("reserve", None)]                                # not yet pinned when the line is written
        p = _pin(tmp_path)
        assert p["version"] == 2 and p["lines"] == 1 and p["recorded_usd"] == 20.0 and p["floor_usd"] == 0.0
        assert p["sha256"] == c1._lines_hash(c1._ledger_lines(ledger))    # moved AFTER the write
        with c1.ledger_lock(ledger):
            c1.append_ledger(ledger, {**_close("c1-a", 2.0, 0.5), "token": token})
            assert _pin(tmp_path)["lines"] == 1                           # an append alone does not move it ...
            c1.backup_ledger(ledger)
            c1.update_pin(ledger)                                         # ... the close path does, under the lock
    finally:
        c1.append_ledger = real
    p = _pin(tmp_path)
    assert p["lines"] == 2 and p["recorded_usd"] == 2.5 and p["floor_usd"] == 2.5 and p["sha256"] == c1._lines_hash(c1._ledger_lines(ledger))
    assert c1.pin_problem(ledger) is None
    # the cumulative figure can fall (a close lowered a reservation): that is allowed, the floor never falls
    c1.reserve_spend(ledger, "c1-b", PAID, 3.0)
    assert _pin(tmp_path)["lines"] == 3 and _pin(tmp_path)["floor_usd"] == 2.5 and c1.pin_problem(ledger) is None


def test_cutting_the_ledger_and_its_backup_to_a_common_prefix_is_refused(tmp_path):
    ledger = _two_reservations(tmp_path)                                  # true prior $23
    for n in (1, 0):
        full = ledger.read_text()
        keep = "".join(full.splitlines(keepends=True)[:n])
        ledger.write_text(keep)
        _bak(tmp_path).write_text(keep)                                   # both cut: no backup disagrees
        assert c1.pin_problem(ledger) and "pinned" in c1.pin_problem(ledger)
        assert c1.ledger_missing_reason(tmp_path / "runs", ledger)
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "22", *SMALL], run_id="c1-cut")
        assert code == c1.EXIT_REFUSED and backend.opened == 0, n
        with pytest.raises(c1.LedgerRefused):
            c1.reserve_spend(ledger, "c1-d", PAID, 22.0)
        ledger.write_text(full)
        _bak(tmp_path).write_text(full)
    assert c1.pin_problem(ledger) is None


def test_replacing_lines_edited_and_cheaper_is_refused_by_the_hash_and_the_floor(tmp_path):
    ledger = _two_reservations(tmp_path)
    good = ledger.read_text()
    first, second = good.splitlines()
    edited = json.loads(second)
    edited["reserved_usd"] = 0.5                                          # same number of lines, a cheaper second one
    ledger.write_text(first + "\n" + json.dumps(edited) + "\n")
    _bak(tmp_path).write_text(ledger.read_text())
    assert "no longer match" in c1.pin_problem(ledger)
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "22", *SMALL], run_id="c1-ed")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    # the floor on its own: a pin whose hash and count fit but whose closed spend is higher than the ledger shows
    ledger.write_text(good)
    _bak(tmp_path).write_text(good)
    pin = tmp_path / "spend_ledger.pin"
    rec = json.loads(pin.read_text())
    rec["floor_usd"] = 9.0
    pin.write_text(json.dumps(rec) + "\n")
    msg = c1.pin_problem(ledger)
    assert msg and "lower than the pinned" in msg
    rec["floor_usd"] = 0.0
    pin.write_text(json.dumps(rec) + "\n")
    assert c1.pin_problem(ledger) is None
    for bad in ({"lines": True}, {"lines": -1}, {"lines": "2"}, {"sha256": 5}, {"floor_usd": "x"}, {"floor_usd": float("nan")}):
        pin.write_text(json.dumps({**rec, **bad}, allow_nan=True) + "\n")
        assert c1.pin_problem(ledger) and "cannot be read" in c1.pin_problem(ledger), bad
    pin.write_text(json.dumps(rec) + "\n")
    ledger.write_text(good + json.dumps({"event": "orphan_cleared", "run_id": "c1-q", "model": PAID}) + "\n")
    assert c1.pin_problem(ledger) is None                                 # a longer ledger with the same prefix is fine


def test_an_old_format_pin_is_refused_with_a_clear_message_not_guessed_at(tmp_path):
    ledger = _two_reservations(tmp_path)
    pin = tmp_path / "spend_ledger.pin"
    pin.write_text(json.dumps({"ledger": os.path.realpath(ledger), "created_at": "2026-11-29T00:00:00+00:00"}) + "\n")
    msg = c1.pin_problem(ledger)
    assert msg and "old-format pin" in msg and "owner" in msg and "remove the pin" not in msg
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-old")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    with pytest.raises(c1.LedgerRefused, match="old-format"):
        c1.reserve_spend(ledger, "c1-n", PAID, 1.0)
    assert c1.ensure_pin(ledger) is False and "version" not in json.loads(pin.read_text())     # never rewritten silently
    _orphan(tmp_path, "c1-o")
    assert _clear(tmp_path, "c1-o")[0] == c1.EXIT_REFUSED
    pin.unlink()                                                          # after the owner checked it by hand ...
    import shutil
    shutil.rmtree(tmp_path / "runs" / "c1-o")                             # (and the orphan was dealt with)
    assert c1.ensure_pin(ledger) is True and json.loads(pin.read_text())["version"] == 2    # ... a new pin is written


def test_the_gate_follows_a_symlinked_run_folder_to_its_target(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    ledger = _ledger(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    spent = outside / "c1-spent"
    spent.mkdir()
    (spent / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 3.0}) + "\n")
    benign = outside / "c1-benign"
    benign.mkdir()
    (benign / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    (runs / "c1-linkfree").symlink_to(benign)
    assert c1.ledger_looks_deleted(runs, ledger) is None                  # a link to a harmless folder
    (runs / "c1-dangling").symlink_to(outside / "nowhere")
    assert c1.ledger_looks_deleted(runs, ledger) == "c1-dangling"         # a link that cannot be judged counts as spend
    (runs / "c1-dangling").unlink()
    (runs / "c1-link").symlink_to(spent)                                  # a link to a SPENT folder: counts
    assert c1.ledger_looks_deleted(runs, ledger) == "c1-link"
    (runs / "c1-link").unlink()
    (runs / "c1-linkpaid").symlink_to(_orphan(tmp_path, "c1-realpaid"))   # a link to a paid prereg: counts
    (runs / "c1-realpaid").rename(outside / "c1-realpaid")
    (runs / "c1-linkpaid").unlink()
    (runs / "c1-linkpaid").symlink_to(outside / "c1-realpaid")
    assert c1.ledger_looks_deleted(runs, ledger) == "c1-linkpaid"


def test_a_symlink_planted_between_the_check_and_the_open_is_refused_by_the_exclusive_open(tmp_path):
    ledger = _two_reservations(tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n" * 4)
    cases = {"backup": (lambda: c1.backup_ledger(ledger), ledger.with_name("spend_ledger.jsonl.bak.tmp")),
             "pin": (lambda: c1.write_pin(ledger, update=True), tmp_path / "spend_ledger.pin.tmp"),
             "direct": (lambda: c1._write_new_file(tmp_path / "direct.tmp", b"x"), tmp_path / "direct.tmp")}
    ledger_bytes, bak_bytes = ledger.read_bytes(), _bak(tmp_path).read_bytes()
    for name, (call, target) in cases.items():
        planted = []

        def hook(path, target=target, planted=planted):
            assert Path(path) == target and not os.path.lexists(path)       # the lstat check has already passed
            os.symlink(victim, path)                                        # ... and now a symlink appears
            planted.append(path)
        c1.WRITE_TEST_HOOK = hook
        try:
            with pytest.raises((OSError, c1.LedgerRefused)):
                call()
        finally:
            c1.WRITE_TEST_HOOK = None
        assert planted, f"{name}: the write did not go through _write_new_file"
        assert victim.read_text() == "keep me\n" * 4, name                  # never followed, never truncated
        assert ledger.read_bytes() == ledger_bytes and _bak(tmp_path).read_bytes() == bak_bytes, name
        os.unlink(target)


def test_the_reservation_refuses_on_a_read_first_and_pins_only_inside_the_lock_and_never_an_unhealthy_ledger(tmp_path):
    ledger = _ledger(tmp_path)
    pin = tmp_path / "spend_ledger.pin"
    _seed(tmp_path, _close("old", 88.5, 0.5))                              # healthy, unpinned, full
    before = _dir_state(tmp_path)
    with pytest.raises(c1.LedgerRefused):
        c1.reserve_spend(ledger, "c1-n", PAID, 1.0)                        # refused on cap by the read-only first look ...
    assert not pin.exists() and not (tmp_path / "runs" / "spend_ledger.lock").exists() and _dir_state(tmp_path) == before   # ... which writes nothing
    _seed(tmp_path, _close("old", 20.0, 0.5))                              # room: the first look passes ...
    def spend_meanwhile():                                                   # ... and another run books the room before the lock is taken
        c1.append_ledger(ledger, _close("other", 68.0, 0.5))
    c1.RESERVE_TEST_HOOK = spend_meanwhile
    try:
        with pytest.raises(c1.LedgerRefused, match="over the owner's"):
            c1.reserve_spend(ledger, "c1-n", PAID, 1.0)                    # refused on cap under the lock ...
    finally:
        c1.RESERVE_TEST_HOOK = None
    assert pin.exists() and json.loads(pin.read_text())["version"] == 2     # ... but pinned first, inside the reservation
    pin.unlink()
    _bak(tmp_path).write_text(ledger.read_text() * 2)                      # unhealthy: the backup knows more than the ledger
    with pytest.raises(c1.LedgerRefused):
        c1.reserve_spend(ledger, "c1-n", PAID, 1.0)
    assert not pin.exists()
    _bak(tmp_path).unlink()
    ledger.write_text("not json\n")                                         # unreadable
    with pytest.raises(ValueError):                                         # (a refusal either way: nothing was reserved)
        c1.reserve_spend(ledger, "c1-n", PAID, 1.0)
    assert not pin.exists() and ledger.read_text() == "not json\n"


def test_a_paid_run_moves_the_pin_with_its_close_and_the_pin_matches_the_ledger_afterwards(tmp_path):
    ledger = _ledger(tmp_path)
    code, _, run_dir = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-pm")
    assert code == 0
    p = _pin(tmp_path)
    final = json.loads((run_dir / "final.json").read_text())
    assert p["lines"] == len(lines(ledger)) == 2                             # the reservation AND the close are in the pin
    assert p["sha256"] == c1._lines_hash(c1._ledger_lines(ledger))
    assert p["floor_usd"] == pytest.approx(final["spent_usd"] + 0.5) == pytest.approx(p["recorded_usd"])
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-pm2")
    assert code == 0 and _pin(tmp_path)["lines"] == 4 and c1.pin_problem(ledger) is None


def test_the_cap_total_is_refused_at_the_gate_before_any_run_folder_exists(tmp_path):
    _seed(tmp_path, {**_reserve("c1-a", 84.0), "token": "a" * 32})
    code, backend, run_dir = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5.01", *SMALL], run_id="c1-gate")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    assert not run_dir.exists()                                              # the gate said no; the run never started


def test_an_unreadable_runs_folder_is_a_refusal_not_an_absent_file(tmp_path, capsys):
    ledger = _two_reservations(tmp_path)
    runs = tmp_path / "runs"
    runs.chmod(0o600)                                                         # readable, but not searchable: lstat fails with EACCES
    try:
        with pytest.raises(OSError):
            c1._only_regular(ledger, "the ledger")
        with pytest.raises(OSError):
            c1.check_ledger_path(ledger)
        capsys.readouterr()
        backend = FakeBackend()
        code = c1.main(["--mode", "bench", "--base-model", PAID, "--run-id", "c1-eacces", *SMALL], backend=backend, environ=ENV,
                       cwd=tmp_path, runs_dir=runs, git=GIT)
        err = capsys.readouterr().err
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and "Traceback" not in err
    finally:
        runs.chmod(0o755)


def test_ensure_pin_defers_to_a_pin_that_appears_between_its_check_and_its_lock(tmp_path):
    ledger = _ledger(tmp_path)
    _seed(tmp_path, _close("old", 1.0, 0.5))
    pin = tmp_path / "spend_ledger.pin"
    real_lock = c1.ledger_lock
    import contextlib

    @contextlib.contextmanager
    def racing_lock(path):                                                   # another process pins it while we wait for the lock
        with real_lock(path):
            pin.write_text(json.dumps({"version": 2, "ledger": os.path.realpath(ledger), "lines": 1, "sha256": "other",
                                       "floor_usd": 0, "recorded_usd": 0}) + "\n")
            yield
    c1.ledger_lock = racing_lock
    try:
        assert c1.ensure_pin(ledger) is False                               # it noticed, and did not claim to have pinned
    finally:
        c1.ledger_lock = real_lock
    assert json.loads(pin.read_text())["sha256"] == "other"


def test_clear_orphan_refuses_a_truncated_ledger_by_the_backup_check_alone(tmp_path):
    ledger = _two_reservations(tmp_path)
    _orphan(tmp_path, "c1-b")
    (tmp_path / "spend_ledger.pin").unlink()                                 # no pin to say so: only the backup knows
    full = ledger.read_text()
    ledger.write_text(full.splitlines()[0] + "\n")
    bak_before = _bak(tmp_path).read_bytes()
    code, _ = _clear(tmp_path, "c1-b")
    assert code == c1.EXIT_REFUSED and _bak(tmp_path).read_bytes() == bak_before
    assert (tmp_path / "runs" / "c1-b" / "prereg.json").exists()


def _two_real_runs(tmp_path):
    """Two real paid runs: the ledger holds reserve+close for each, with a run folder for each, and the pin."""
    ledger = _ledger(tmp_path)
    go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-r1")
    old_pin = (tmp_path / "spend_ledger.pin").read_bytes()
    go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-r2")
    assert len(lines(ledger)) == 4 and _bak(tmp_path).read_bytes() == ledger.read_bytes()
    return ledger, old_pin


def _cut(tmp_path, keep, bak=True):
    ledger = _ledger(tmp_path)
    kept = "".join(ledger.read_text().splitlines(keepends=True)[:keep])
    ledger.write_text(kept)
    if bak:
        _bak(tmp_path).write_text(kept)
    else:
        _bak(tmp_path).unlink()


def _must_refuse(tmp_path, ledger, names):
    msg = c1.ledger_missing_reason(tmp_path / "runs", ledger)
    assert msg and names in msg, msg
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "22", *SMALL], run_id="c1-cut")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    with pytest.raises(c1.LedgerRefused):
        c1.reserve_spend(ledger, "c1-new", PAID, 22.0)
    assert c1.ensure_pin(ledger) is False and not (tmp_path / "spend_ledger.pin").exists()      # a refuted ledger is never pinned


def test_deleting_the_pin_and_cutting_the_ledger_and_backup_is_refused_by_the_run_folders(tmp_path):          # N1
    ledger, _ = _two_real_runs(tmp_path)
    (tmp_path / "spend_ledger.pin").unlink()
    _cut(tmp_path, 2)                                                  # r1's reserve and close survive; r2's lines are gone
    _must_refuse(tmp_path, ledger, "c1-r2")


def test_deleting_the_pin_and_the_backup_and_cutting_the_ledger_is_refused(tmp_path):                             # N1b
    ledger, _ = _two_real_runs(tmp_path)
    (tmp_path / "spend_ledger.pin").unlink()
    _cut(tmp_path, 2, bak=False)
    _must_refuse(tmp_path, ledger, "c1-r2")


def test_an_older_valid_pin_swapped_in_beside_a_cut_ledger_is_refused(tmp_path):                                  # N2
    ledger, old_pin = _two_real_runs(tmp_path)
    _cut(tmp_path, 2)
    (tmp_path / "spend_ledger.pin").write_bytes(old_pin)               # a pin that fits the cut prefix exactly
    assert c1.pin_problem(ledger) is None                              # the pin alone is satisfied ...
    msg = c1.ledger_missing_reason(tmp_path / "runs", ledger)
    assert msg and "c1-r2" in msg                                       # ... the folders are not
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "22", *SMALL], run_id="c1-cut")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    with pytest.raises(c1.LedgerRefused):
        c1.reserve_spend(ledger, "c1-new", PAID, 22.0)


def test_an_unpinned_legacy_ledger_cut_with_its_backup_is_refused_before_it_is_ever_pinned(tmp_path):
    ledger, _ = _two_real_runs(tmp_path)
    (tmp_path / "spend_ledger.pin").unlink()                           # a legacy install: no pin at all
    _cut(tmp_path, 1)                                                  # only r1's reservation survives; its close and r2 are gone
    msg = c1.ledger_missing_reason(tmp_path / "runs", ledger)
    assert msg and ("c1-r1" in msg or "c1-r2" in msg)
    _must_refuse(tmp_path, ledger, "c1-r")


def test_a_missing_close_line_for_a_finished_paid_run_is_refused_unless_its_close_failed(tmp_path):
    ledger, _ = _two_real_runs(tmp_path)
    (tmp_path / "spend_ledger.pin").unlink()
    _cut(tmp_path, 3)                                                  # r2's reservation is kept, its close is cut
    msg = c1.ledger_missing_reason(tmp_path / "runs", ledger)
    assert msg and "c1-r2" in msg and "close line" in msg
    final = tmp_path / "runs" / "c1-r2" / "final.json"
    rec = json.loads(final.read_text())
    final.write_text(json.dumps({**rec, "status": "INVALID_LEDGER"}))   # the run itself said its close could not be written
    assert c1.folders_vs_ledger(tmp_path / "runs", ledger) is None


def test_a_healthy_ledger_with_matching_folders_still_allows_and_a_first_paid_run_works(tmp_path):
    ledger, _ = _two_real_runs(tmp_path)
    assert c1.folders_vs_ledger(tmp_path / "runs", ledger) is None and c1.ledger_missing_reason(tmp_path / "runs", ledger) is None
    (tmp_path / "spend_ledger.pin").unlink()                           # a legacy, unpinned but whole ledger is pinned and allowed
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-r3")
    assert code == 0 and (tmp_path / "spend_ledger.pin").exists() and len(lines(ledger)) == 6
    fresh = tmp_path / "other" / "runs"                                # a first-ever paid run on a bare install (own pin place)
    backend = FakeBackend()
    backend.run_dir = fresh / "c1-first"
    assert c1.main(["--mode", "bench", "--base-model", PAID, "--run-id", "c1-first", *SMALL], backend=backend, environ=ENV,
                   cwd=tmp_path, runs_dir=fresh, git=GIT) == 0


def test_folders_vs_ledger_counts_orphans_unreadable_folders_spend_without_prereg_and_dangling_links(tmp_path):
    runs = tmp_path / "runs"
    ledger = _ledger(tmp_path)
    c1.reserve_spend(ledger, "c1-known", PAID, 1.0)
    assert c1.folders_vs_ledger(runs, ledger) is None
    cases = {
        "paid prereg, no ledger line": lambda d: (d / "prereg.json").write_text(json.dumps({"base_model": PAID})),
        "cost without prereg": lambda d: (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.4}) + "\n"),
        "unreadable prereg": lambda d: (d / "prereg.json").write_text("not json"),
        "unknown model": lambda d: (d / "prereg.json").write_text(json.dumps({"base_model": "x/y"})),
    }
    import shutil
    for name, make in cases.items():
        d = runs / "c1-x"
        d.mkdir()
        make(d)
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "c1-x" in msg, name
        if name == "paid prereg, no ledger line":                                  # a FRESH own folder (a readable paid prereg alone) is skipped
            assert c1.folders_vs_ledger(runs, ledger, skip="c1-x") is None, name
        else:                                                                      # anything else is judged like every other folder, whoever asks
            assert c1.folders_vs_ledger(runs, ledger, skip="c1-x"), name           # (a garbled or unknown-model prereg is NOT a fresh paid run's)
        shutil.rmtree(d)
    d = runs / "c1-x"
    d.mkdir()
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    d.chmod(0)
    try:
        assert "c1-x" in c1.folders_vs_ledger(runs, ledger)
    finally:
        d.chmod(0o755)
    shutil.rmtree(d)
    # a free run's folder, a plain file, and an id the ledger knows are all fine
    free = runs / "c1-f"
    free.mkdir()
    (free / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    (free / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.0}) + "\n")
    (free / "train.log").write_text(_c0_line(FREE, "c1-f"))
    (runs / ".DS_Store").write_text("x")                                      # the one stray file the Finder makes
    known = runs / "c1-known"
    known.mkdir()
    (known / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    assert c1.folders_vs_ledger(runs, ledger) is None
    # a cleared orphan has an id line and no prereg
    (runs / "c1-cleared").mkdir()
    (runs / "c1-cleared" / "prereg.json.cleared").write_text("{}")
    assert c1.folders_vs_ledger(runs, ledger) is None
    # a symlink whose target is gone cannot be judged: it counts as spend, in the folder check and at the gate
    (runs / "c1-dangling").symlink_to(tmp_path / "nowhere")
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "c1-dangling" in msg and "target is gone" in msg
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-dg")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    (runs / "c1-dangling").unlink()
    assert c1.folders_vs_ledger(runs, ledger) is None


def test_a_symlink_planted_at_the_free_log_after_the_checks_is_never_followed(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me\n")
    planted = []

    def hook(path):
        os.symlink(victim, path)                                       # after main's protected-name check, before the open
        planted.append(path)
    c1.FREE_LOG_TEST_HOOK = hook
    try:
        code, backend, run_dir = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-fl")
    finally:
        c1.FREE_LOG_TEST_HOOK = None
    assert planted and victim.read_text() == "keep me\n"               # O_NOFOLLOW: the victim was not written
    assert code == c1.EXIT_ERROR                                        # and the free log failing is an error exit
    assert json.loads((run_dir / "final.json").read_text())["status"] == "INVALID_LEDGER"


# ------------------------------------------------------------------ repair round 11

def _c0_folder(runs, name, model=None, dry=False, checkpoint=True, log_ok=True):
    """A C0 (train.py) run folder: tasks.jsonl, a train.log whose first line names the model, no prereg.json."""
    d = runs / name
    d.mkdir(parents=True)
    (d / "tasks.jsonl").write_text("{}\n")
    line = (f"2026-11-28 18:36:56,658 INFO run {name}; dry_run={dry}; model={model or FREE}; other TINKER_ variable names "
            f"present: none\n") if log_ok else "garbage\n"
    (d / "train.log").write_text(line + "2026-11-28 18:36:59,588 INFO snapshot verified\n")
    if not dry:
        (d / "metrics.json").write_text("{}")
        (d / "samples.jsonl").write_text("")
        (d / "download.json").write_text("{}")
    if checkpoint and not dry:
        (d / "checkpoint_path.txt").write_text("tinker://x\n")
    return d


def test_a_c0_folder_on_a_free_model_is_free_and_any_other_c0_folder_is_spend(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    ledger = _ledger(tmp_path)
    c1.reserve_spend(ledger, "c1-known", PAID, 1.0)
    d = _c0_folder(runs, "c0-20261128a")                                   # free model, a checkpoint, no prereg
    dry = _c0_folder(runs, "c0-dryrun-20261128d", dry=True)
    assert c1._folder_status(d) == ("free", FREE) and c1._folder_status(dry) == ("free", FREE)
    assert c1.folders_vs_ledger(runs, ledger) is None
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-after-c0")
    assert code == 0                                                        # the paid gate allows it
    import shutil
    for name, kw in {"paid model": dict(model=PAID), "unknown model": dict(model="x/y"), "garbled log": dict(log_ok=False)}.items():
        bad = _c0_folder(runs, "c0-bad", **kw)
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "c0-bad" in msg, name                                 # it counts as spend ...
        assert ("repair it" in msg and "do not remove" in msg) if name == "garbled log" else ("adopt-folder" in msg), name       # ... and says how to clear it
        shutil.rmtree(bad)
    lone = runs / "c0-lone"                                                 # a checkpoint and nothing that says whose
    lone.mkdir()
    (lone / "checkpoint_path.txt").write_text("tinker://x\n")
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "c0-lone" in msg
    shutil.rmtree(lone)
    spent = _c0_folder(runs, "c0-spent")                                    # a "free" C0 folder that nevertheless shows spend
    (spent / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.5}) + "\n")
    assert "c0-spent" in c1.folders_vs_ledger(runs, ledger)
    shutil.rmtree(spent)
    assert c1.folders_vs_ledger(runs, ledger) is None


def test_adopt_folder_records_the_folders_own_spend_and_clears_the_refusal(tmp_path, capsys):
    runs = tmp_path / "runs"
    ledger = _ledger(tmp_path)
    c1.reserve_spend(ledger, "c1-known", PAID, 1.0)
    before = c1.prior_paid_spend(ledger)
    d = runs / "c1-lost"                                                    # a paid run whose lines were lost
    d.mkdir()
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 1.25}) + "\n" + json.dumps({"kind": "cost", "usd": 0.75}) + "\n")
    (d / "final.json").write_text(json.dumps({"spent_usd": 1.0}))
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "c1-lost" in msg and "--mode adopt-folder --run-id c1-lost" in msg
    pin_before = json.loads((tmp_path / "spend_ledger.pin").read_text())["lines"]
    code, backend = (lambda r: (r, None))(c1.main(["--mode", "adopt-folder", "--run-id", "c1-lost"], backend=FakeBackend(), environ=ENV,
                                                   cwd=tmp_path, runs_dir=runs, git=GIT))
    assert code == 0 and "adopted c1-lost: $2.250000" in capsys.readouterr().out
    rec = lines(ledger)[-1]
    assert rec["event"] == "close" and rec["run_id"] == "c1-lost" and rec["adopted"] is True and rec["model"] == PAID
    assert rec["metered_spent_usd"] == 2.0 and rec["unmetered_reserve_usd"] == 0.25    # the larger of the cost lines and final.json,
    assert rec["recorded_usd"] == 2.25                                                 # plus the paid minimum reserve a real close adds
    assert c1.prior_paid_spend(ledger) == pytest.approx(before + 2.25)             # raised, never lowered
    assert _pin(tmp_path)["lines"] == pin_before + 1 and _bak(tmp_path).read_bytes() == ledger.read_bytes()
    assert c1.folders_vs_ledger(runs, ledger) is None and c1.pin_problem(ledger) is None
    code = c1.main(["--mode", "adopt-folder", "--run-id", "c1-lost"], backend=FakeBackend(), environ=ENV, cwd=tmp_path,
                   runs_dir=runs, git=GIT)
    assert code == c1.EXIT_REFUSED and len(lines(ledger)) == 2                    # a folder with a close is never adopted twice
    # a folder whose evidence is a bare checkpoint (no cost line, no prereg) is adopted: the prior may only rise, here by its largest cap
    z = runs / "c0-old"
    z.mkdir()
    (z / "checkpoint_path.txt").write_text("tinker://x\n")
    before = c1.prior_paid_spend(ledger)
    assert "adopt-folder --run-id c0-old" in c1.folders_vs_ledger(runs, ledger)
    assert c1.main(["--mode", "adopt-folder", "--run-id", "c0-old"], backend=FakeBackend(), environ=ENV, cwd=tmp_path,
                   runs_dir=runs, git=GIT) == 0
    assert c1.prior_paid_spend(ledger) >= before and c1.folders_vs_ledger(runs, ledger) is None   # a lost cap books the largest one
    # refusals: no id, the spend-ledger flag, a missing folder, an unreadable one, an unhealthy ledger
    for argv in (["--mode", "adopt-folder"], ["--mode", "adopt-folder", "--run-id", "c1-lost2", "--spend-ledger", str(tmp_path / "x")],
                 ["--mode", "adopt-folder", "--run-id", "c1-nothing"], ["--mode", "adopt-folder", "--run-id", "../evil"]):
        assert c1.main(argv, backend=FakeBackend(), environ=ENV, cwd=tmp_path, runs_dir=runs, git=GIT) == c1.EXIT_REFUSED, argv
    u = runs / "c1-unreadable"
    u.mkdir()
    (u / "prereg.json").write_text("not json")
    assert c1.main(["--mode", "adopt-folder", "--run-id", "c1-unreadable"], backend=FakeBackend(), environ=ENV, cwd=tmp_path,
                   runs_dir=runs, git=GIT) == c1.EXIT_REFUSED
    (u / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (u / "final.json").write_text("not json")
    assert c1.main(["--mode", "adopt-folder", "--run-id", "c1-unreadable"], backend=FakeBackend(), environ=ENV, cwd=tmp_path,
                   runs_dir=runs, git=GIT) == c1.EXIT_REFUSED                        # cost evidence unreadable
    (u / "final.json").write_text(json.dumps({"spent_usd": 0.5}))
    full = ledger.read_text()
    ledger.write_text(full.splitlines()[0] + "\n")                                   # the ledger was cut: nothing is adopted into it
    assert c1.main(["--mode", "adopt-folder", "--run-id", "c1-unreadable"], backend=FakeBackend(), environ=ENV, cwd=tmp_path,
                   runs_dir=runs, git=GIT) == c1.EXIT_REFUSED and len(lines(ledger)) == 1
    ledger.write_text(full)


def test_every_refusal_that_names_a_folder_names_a_command_that_clears_it(tmp_path):
    import re
    setups = {
        "paid orphan": lambda d: (d / "prereg.json").write_text(json.dumps({"base_model": PAID})),
        "paid with spend": lambda d: ((d / "prereg.json").write_text(json.dumps({"base_model": PAID})),
                                      (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.4}) + "\n")),
        "checkpoint only": lambda d: (d / "checkpoint_path.txt").write_text("tinker://x\n"),
        "cost without prereg": lambda d: (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.4}) + "\n"),
        "finished, no close": lambda d: ((d / "prereg.json").write_text(json.dumps({"base_model": PAID})),
                                         (d / "final.json").write_text(json.dumps({"spent_usd": 0.2})),
                                         (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.2}) + "\n")),
    }
    for n, (name, make) in enumerate(setups.items()):
        case = tmp_path / f"case{n}"
        runs, ledger = case / "runs", _ledger(case)
        c1.reserve_spend(ledger, "c1-known", PAID, 1.0)
        d = runs / "c1-fx"
        d.mkdir()
        make(d)
        if name == "finished, no close":                                     # its reservation is there, its close is not
            c1.append_ledger(ledger, {**_reserve("c1-fx", 1.0), "token": "f" * 32})
            c1.update_pin(ledger)
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "c1-fx" in msg, name
        mode, rid = re.search(r"--mode (clear-orphan|adopt-folder) --run-id (\S+?)[\s;,)]", msg + " ").groups()
        assert rid == "c1-fx"
        backend = FakeBackend()
        code = c1.main(["--mode", mode, "--run-id", rid], backend=backend, environ=ENV, cwd=case, runs_dir=runs, git=GIT)
        assert code == 0 and c1.folders_vs_ledger(runs, ledger) is None, (name, mode, msg)
        assert c1.pin_problem(ledger) is None and backend.opened == 0


def test_adopting_a_finished_run_whose_close_was_cut_never_lowers_the_prior(tmp_path):
    ledger, _ = _two_real_runs(tmp_path)
    (tmp_path / "spend_ledger.pin").unlink()
    _cut(tmp_path, 3)                                                       # r2's reservation is there; its close is not
    before = c1.prior_paid_spend(ledger)                                    # r1 closed + r2 still reserved at its full cap
    assert "adopt-folder --run-id c1-r2" in c1.folders_vs_ledger(tmp_path / "runs", ledger)
    assert c1.main(["--mode", "adopt-folder", "--run-id", "c1-r2"], backend=FakeBackend(), environ=ENV, cwd=tmp_path,
                   runs_dir=tmp_path / "runs", git=GIT) == 0
    rec = lines(ledger)[-1]
    assert rec["adopted"] is True and rec["token"] == lines(ledger)[2]["token"]        # it pairs with the reservation
    assert c1.prior_paid_spend(ledger) >= before - 1e-9                      # the close is never below the reservation
    assert c1.folders_vs_ledger(tmp_path / "runs", ledger) is None
    # an unclosed reservation of a run that did NOT finish (no final.json) is not adoptable: it is simply open
    d = tmp_path / "runs" / "c1-open"
    d.mkdir()
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    c1.append_ledger(ledger, {**_reserve("c1-open", 1.0), "token": "o" * 32})
    assert c1.main(["--mode", "adopt-folder", "--run-id", "c1-open"], backend=FakeBackend(), environ=ENV, cwd=tmp_path,
                   runs_dir=tmp_path / "runs", git=GIT) == c1.EXIT_REFUSED


def test_adopt_folder_takes_the_lock_and_refuses_an_emptied_or_cut_ledger_without_a_pin(tmp_path):
    import fcntl
    ledger, _ = _two_real_runs(tmp_path)
    runs = tmp_path / "runs"
    lost = runs / "c1-lost"
    lost.mkdir()
    (lost / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.5}) + "\n")
    held = []
    real = c1.append_ledger

    def spy(path, rec):
        with open(runs / "spend_ledger.lock", "a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(other, fcntl.LOCK_UN)
                held.append(False)
            except BlockingIOError:
                held.append(True)
        real(path, rec)
    c1.append_ledger = spy
    try:
        assert c1.main(["--mode", "adopt-folder", "--run-id", "c1-lost"], backend=FakeBackend(), environ=ENV, cwd=tmp_path,
                       runs_dir=runs, git=GIT) == 0
    finally:
        c1.append_ledger = real
    assert held == [True]                                                    # the adoption is written under the lock
    # no pin: the backup is the only witness. An EMPTIED ledger and a CUT ledger are not adopted into
    (tmp_path / "spend_ledger.pin").unlink()
    full, bak_before = ledger.read_text(), _bak(tmp_path).read_bytes()
    other = runs / "c1-lost2"
    other.mkdir()
    (other / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.5}) + "\n")
    for keep in ("", "".join(full.splitlines(keepends=True)[:2])):
        ledger.write_text(keep)
        code = c1.main(["--mode", "adopt-folder", "--run-id", "c1-lost2"], backend=FakeBackend(), environ=ENV, cwd=tmp_path,
                       runs_dir=runs, git=GIT)
        assert code == c1.EXIT_REFUSED and ledger.read_text() == keep and _bak(tmp_path).read_bytes() == bak_before


def test_the_deleted_ledger_scan_judges_a_spent_own_folder_and_skips_only_a_fresh_one(tmp_path):
    runs = tmp_path / "runs"
    ledger = _ledger(tmp_path)
    d = runs / "c1-x"
    d.mkdir(parents=True)
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "prereg"}) + "\n")
    assert c1.ledger_looks_deleted(runs, ledger, skip="c1-x") is None        # a fresh own prereg: the asker, skipped
    assert c1.ledger_looks_deleted(runs, ledger) == "c1-x"
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.3}) + "\n")
    assert c1.ledger_looks_deleted(runs, ledger, skip="c1-x") == "c1-x"      # a folder that spent is judged, whoever asks


def _live_layout(tmp_path):
    """The shapes of the real runs/ folder (no real data): two C0 folders, one finished paid C1 run with its reserve and
    close, and three free C1 folders. The next paid gate must ALLOW, with the prior at what the ledger says."""
    runs = tmp_path / "runs"
    _c0_folder(runs, "c0-20261128a")
    _c0_folder(runs, "c0-dryrun-20261128d", dry=True)
    paid = runs / "c1-20261129a"
    paid.mkdir()
    (paid / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
    (paid / "metrics.jsonl").write_text(json.dumps({"kind": "prereg"}) + "\n" + json.dumps({"kind": "cost", "usd": 4.416810749999987}) + "\n")
    (paid / "final.json").write_text(json.dumps({"spent_usd": 4.416810749999987, "status": "done", "unmetered_reserve_usd": 0.5,
                                                 "cost_cap_usd": 10.0, "exit_code": 0}))
    (paid / "anti_gaming.json").write_text("{}\n")
    (paid / "bench_step0.json").write_text(json.dumps({"run_id": "c1-20261129a", "model": PAID, "spent_usd": 0.0031570999999999986, "step": 0}) + "\n")   # (a real one names its model and its spend)
    (paid / "train.log").write_text(_c0_line(PAID, "c1-20261129a"))                       # a real log names its model on its first line
    (paid / "checkpoint_path.txt").write_text("tinker://x\n")
    for name in ("c1-20261129free-bench", "c1-20261129free-smoke", "c1-20261129free-smoke2"):
        f = runs / name
        f.mkdir()
        (f / "prereg.json").write_text(json.dumps({"base_model": FREE}))
        (f / "metrics.jsonl").write_text(json.dumps({"kind": "prereg"}) + "\n" + json.dumps({"kind": "cost", "usd": 0.0}) + "\n")
        (f / "final.json").write_text(json.dumps({"spent_usd": 0.0, "status": "done"}))
        (f / "train.log").write_text(_c0_line(FREE, name))
        if name != "c1-20261129free-bench":
            (f / "checkpoint_path.txt").write_text("tinker://x\n")
    tok = "a355230f706b4433b0ec008014631ac0"
    ledger = _ledger(tmp_path)
    ledger.write_text(json.dumps({"event": "reserve", "model": PAID, "reserved_usd": 10.0, "run_id": "c1-20261129a", "token": tok}) + "\n"
                      + json.dumps({"event": "close", "metered_spent_usd": 4.416810749999987, "model": PAID,
                                    "recorded_usd": 4.916810749999987, "run_id": "c1-20261129a", "token": tok,
                                    "unmetered_reserve_usd": 0.5}) + "\n")
    _bak(tmp_path).write_bytes(ledger.read_bytes())                          # the live folder has a backup and no pin
    return runs, ledger


def test_the_live_runs_layout_passes_the_next_paid_gate(tmp_path):
    """The shapes of the real runs/ folder (no real data): two C0 folders, one finished paid C1 run with its reserve and
    close, and three free C1 folders. The next paid gate must ALLOW, with the prior at what the ledger says."""
    runs, ledger = _live_layout(tmp_path)
    assert not (tmp_path / "spend_ledger.pin").exists()
    assert c1.prior_paid_spend(ledger) == pytest.approx(4.916810749999987)
    assert c1.folders_vs_ledger(runs, ledger) is None and c1.ledger_missing_reason(runs, ledger) is None
    code, backend, run_dir = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL],
                                run_id="c1-20261130a")
    assert code == 0 and backend.opened == 1                                 # the next paid gate ALLOWS and the run goes ahead
    assert (tmp_path / "spend_ledger.pin").exists() and c1.pin_problem(ledger) is None
    assert c1.prior_paid_spend(ledger) > 4.9168


def test_a_run_folder_moved_into_a_subfolder_or_zipped_does_not_hide_its_spend(tmp_path):
    ledger, _ = _two_real_runs(tmp_path)
    runs = tmp_path / "runs"
    (tmp_path / "spend_ledger.pin").unlink()
    _cut(tmp_path, 2)                                                        # r2's lines gone, as in R7b / R8
    archive = runs / "archive"
    archive.mkdir()
    (runs / "c1-r2").rename(archive / "c1-r2")                               # R7b: moved one level down
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "archive/c1-r2" in msg and "Move it back" in msg
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "22", *SMALL], run_id="c1-cut")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    (archive / "c1-r2").rename(runs / "c1-r2")
    import shutil
    shutil.make_archive(str(runs / "c1-r2"), "zip", runs / "c1-r2")           # R8: replaced by a zip
    shutil.rmtree(runs / "c1-r2")
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "c1-r2.zip" in msg and "not a run folder" in msg
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "22", *SMALL], run_id="c1-cut")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    (runs / "c1-r2.zip").unlink()
    archive.rmdir()
    # a legitimate archive: an INTACT ledger and a folder moved down is fine; so are the known files, .DS_Store and empty folders
    ledger2, _ = _two_real_runs(tmp_path / "again")
    r2 = tmp_path / "again" / "runs"
    (r2 / "old").mkdir()
    (r2 / "c1-r1").rename(r2 / "old" / "c1-r1")
    (r2 / ".DS_Store").write_text("x")
    (r2 / "empty").mkdir()
    assert c1.folders_vs_ledger(r2, ledger2) is None
    (r2 / "old" / "notes.txt").write_text("x")                               # a stray file inside the container
    assert "old/notes.txt" in c1.folders_vs_ledger(r2, ledger2)
    (r2 / "old" / "notes.txt").unlink()
    (r2 / "stray.txt").write_text("x")
    assert "stray.txt" in c1.folders_vs_ledger(r2, ledger2)
    (r2 / "stray.txt").unlink()
    assert {"spend_ledger.jsonl", "spend_ledger.jsonl.bak", "spend_ledger.lock"} <= set(c1.KNOWN_RUNS_FILES)
    assert c1.folders_vs_ledger(r2, ledger2) is None                          # (the ledger, .bak and lock sit in r2 all along)


def test_free_spend_checkpoints_live_symlinks_and_garbled_finals_are_judged_not_skipped(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    ledger = _ledger(tmp_path)
    c1.reserve_spend(ledger, "c1-known", PAID, 1.0)
    import shutil
    # a FREE prereg that shows real spend counts
    f = runs / "c1-fx"
    f.mkdir()
    (f / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    (f / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.3}) + "\n")
    assert "c1-fx" in c1.folders_vs_ledger(runs, ledger)
    shutil.rmtree(f)
    # a folder with no prereg and a checkpoint counts
    n = runs / "c1-nx"
    n.mkdir()
    (n / "checkpoint_path.txt").write_text("tinker://x\n")
    assert "c1-nx" in c1.folders_vs_ledger(runs, ledger)
    shutil.rmtree(n)
    # a live symlink to a spent folder counts
    outside = tmp_path / "outside" / "spent"
    outside.mkdir(parents=True)
    (outside / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 2.0}) + "\n")
    (runs / "c1-link").symlink_to(outside)
    assert "c1-link" in c1.folders_vs_ledger(runs, ledger)
    (runs / "c1-link").unlink()
    # a garbled final.json never exempts a missing close
    p = runs / "c1-gx"
    p.mkdir()
    (p / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (p / "final.json").write_text("not json at all")
    c1.append_ledger(ledger, {**_reserve("c1-gx", 1.0), "token": "g" * 32})
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "c1-gx" in msg and "no close line" in msg
    assert c1._final_status(p) is None
    (p / "final.json").write_text(json.dumps({"status": "INVALID_LEDGER"}))
    assert c1.folders_vs_ledger(runs, ledger) is None                         # only a final.json that SAYS so exempts it


def test_a_direct_reservation_cannot_skip_a_folder_that_is_not_its_own_fresh_one(tmp_path):
    ledger, _ = _two_real_runs(tmp_path)
    (tmp_path / "spend_ledger.pin").unlink()
    _cut(tmp_path, 2)                                                        # r2's lines are gone, its folder (spent, finished) is not
    with pytest.raises(c1.LedgerRefused, match="c1-r2"):
        c1.reserve_spend(ledger, "c1-r2", PAID, 1.0)                         # asking AS r2 must not hide r2
    assert c1.reserve_spend.__doc__ and len(lines(ledger)) == 2
    fresh = tmp_path / "runs" / "c1-new"                                      # but a genuinely fresh own folder is skipped
    import shutil
    shutil.rmtree(tmp_path / "runs" / "c1-r2")
    fresh.mkdir()
    (fresh / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (fresh / "metrics.jsonl").write_text(json.dumps({"kind": "prereg"}) + "\n")
    assert c1._fresh_own(fresh) is True
    c1.reserve_spend(ledger, "c1-new", PAID, 1.0)
    assert len(lines(ledger)) == 3
    (fresh / "checkpoint_path.txt").write_text("x")                           # any sign of more than a fresh prereg: not fresh
    assert c1._fresh_own(fresh) is False
    (fresh / "checkpoint_path.txt").unlink()
    (fresh / "final.json").write_text("{}")
    assert c1._fresh_own(fresh) is False


def test_a_stray_file_or_archive_blocks_the_gate_even_when_the_ledger_is_missing(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    ledger = _ledger(tmp_path)
    assert c1.ledger_missing_reason(runs, ledger) is None                    # a bare runs folder: first-ever run
    (runs / "c1-gone.zip").write_text("x")
    msg = c1.ledger_missing_reason(runs, ledger)
    assert msg and "c1-gone.zip" in msg
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-z")
    assert code == c1.EXIT_REFUSED and backend.opened == 0


# ------------------------------------------------------------------ repair round 12

LIVE_PRIOR = 4.916810749999987                                              # the live ledger's close: 4.4168 metered + 0.5 reserve


def _adopt(tmp_path, run_id):
    return c1.main(["--mode", "adopt-folder", "--run-id", run_id], backend=FakeBackend(), environ=ENV, cwd=tmp_path,
                   runs_dir=tmp_path / "runs", git=GIT)


def test_adopting_the_live_run_after_the_ledger_is_cut_records_exactly_what_its_close_did(tmp_path):
    runs, ledger = _live_layout(tmp_path)
    assert c1.prior_paid_spend(ledger) == pytest.approx(LIVE_PRIOR)
    real_close = lines(ledger)[1]
    ledger.write_text("")                                                   # the ledger and its backup are cut, no pin
    _bak(tmp_path).unlink()
    assert _adopt(tmp_path, "c1-20261129a") == 0
    rec = lines(ledger)[-1]
    assert rec["recorded_usd"] == pytest.approx(real_close["recorded_usd"]) == pytest.approx(4.91681075)
    assert rec["metered_spent_usd"] == pytest.approx(real_close["metered_spent_usd"])
    assert rec["unmetered_reserve_usd"] == 0.5 and rec["model"] == PAID and rec["adopted"] is True
    assert c1.prior_paid_spend(ledger) == pytest.approx(LIVE_PRIOR) and c1.prior_paid_spend(ledger) >= LIVE_PRIOR - 1e-12
    assert c1.folders_vs_ledger(runs, ledger) is None                       # and the gate passes again, at the true prior


LIVE_FILES = ("prereg.json", "final.json", "metrics.jsonl", "checkpoint_path.txt", "train.log")
LOG_FIRST = "run c1-20261129a mode=train model=thinkingmachines/Inkling-2-Mini cap=$10.00 (metered budget $9.50, unmetered reserve $0.50)\n"


def _live_paid_folder(runs, keep):
    """The live paid folder with only the files in `keep`; the train.log holds the trainer's real first line."""
    d = runs / "c1-20261129a"
    shutil_rm(d)
    d.mkdir(parents=True)
    full = {
        "prereg.json": json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}),
        "final.json": json.dumps({"spent_usd": 4.416810749999987, "status": "done", "unmetered_reserve_usd": 0.5,
                                  "cost_cap_usd": 10.0, "exit_code": 0}),
        "metrics.jsonl": json.dumps({"kind": "prereg"}) + "\n" + json.dumps({"kind": "cost", "usd": 4.416810749999987}) + "\n",
        "checkpoint_path.txt": "tinker://x\n",
        "train.log": LOG_FIRST + "later lines\n",
    }
    for name in keep:
        (d / name).write_text(full[name])
    return d


def test_adopting_the_live_paid_run_after_it_lost_any_files_never_books_below_its_true_spend(tmp_path, capsys):
    """Every deletion subset of {prereg, final, metrics, checkpoint_path, train.log} on a live-layout copy: the ledger is
    cut to nothing (no backup, no pin); if the gate still counts the folder, adopting it books at least what its real
    close recorded (cap-based when the evidence is incomplete), or adopt refuses."""
    import itertools
    true_close = 4.91681075
    table = []
    for n, keep in enumerate(c for k in range(len(LIVE_FILES) + 1) for c in itertools.combinations(LIVE_FILES, k)):
        case = tmp_path / f"s{n}"
        runs, ledger = _live_layout(case)
        _live_paid_folder(runs, keep)
        ledger.write_text("")
        _bak(case).unlink()
        label = "+".join(f.split(".")[0].replace("checkpoint_path", "ckpt") for f in keep) or "(empty)"
        counted = "c1-20261129a" in (c1.ledger_missing_reason(runs, ledger) or "")
        if not counted:
            assert not keep or keep == ("train.log",), keep              # only a lone log (or nothing) may escape the gate: parked R1b
            table.append((label, "gate does not count it (parked R1b)"))
            continue
        code = _adopt(case, "c1-20261129a")
        if code == c1.EXIT_REFUSED:
            table.append((label, "adopt refuses"))
            continue
        assert code == 0, (keep, code)
        booked = c1.prior_paid_spend(ledger)
        assert booked >= true_close - 1e-9, (keep, booked)
        table.append((label, f"books {booked:.4f}"))
        assert c1.folders_vs_ledger(runs, ledger) is None, keep
    assert len(table) == 32
    with capsys.disabled():
        print("\nper-subset adopt table (files kept -> result):")
        for label, res in table:
            print(f"  {label:<48} {res}")


def test_a_nonfinite_or_malformed_amount_anywhere_refuses_adopt(tmp_path):
    """NaN or infinity in any amount field is refused (never read as zero or as 'less than the cap'); a string or a
    negative amount is read as its absolute value or refused; never skipped."""
    def folder(case, cost=None, final=None, prereg=None, raw_cost=None):
        runs = case / "runs"
        d = runs / "c1-x"
        d.mkdir(parents=True)
        (d / "prereg.json").write_text(json.dumps(prereg or {"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
        if cost is not None:
            (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": cost}) + "\n")
        if raw_cost is not None:
            (d / "metrics.jsonl").write_text(raw_cost + "\n")
        if final is not None:
            (d / "final.json").write_text(final if isinstance(final, str) else json.dumps(final))
        return d
    cases = {
        "cost NaN": dict(raw_cost='{"kind": "cost", "usd": NaN}'),
        "cost Infinity": dict(raw_cost='{"kind": "cost", "usd": Infinity}'),
        "cost -Infinity": dict(raw_cost='{"kind": "cost", "usd": -Infinity}'),
        "cost string": dict(cost="4.4"),
        "cost bool": dict(cost=True),
        "final spent NaN": dict(cost=4.4, final='{"spent_usd": NaN, "unmetered_reserve_usd": 0.5}'),
        "final spent Infinity": dict(cost=4.4, final='{"spent_usd": Infinity}'),
        "final reserve NaN": dict(cost=4.4, final='{"spent_usd": 4.4, "unmetered_reserve_usd": NaN}'),
        "final reserve Infinity": dict(cost=4.4, final='{"spent_usd": 4.4, "unmetered_reserve_usd": Infinity}'),
        "final spent string": dict(cost=4.4, final={"spent_usd": "4.4"}),
        "final reserve string": dict(cost=4.4, final={"spent_usd": 4.4, "unmetered_reserve_usd": "0.5"}),
        "prereg cap NaN": dict(cost=4.4, prereg={"base_model": PAID, "caps": {"cost_cap_usd": float("nan")}}),
        "prereg cap Infinity": dict(cost=4.4, prereg={"base_model": PAID, "caps": {"cost_cap_usd": float("inf")}}),
        "prereg reserve NaN": dict(cost=4.4, prereg={"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": float("nan")}}),
        "prereg reserve Infinity": dict(cost=4.4, prereg={"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": float("inf")}}),
    }
    for n, (label, kw) in enumerate(cases.items()):
        case = tmp_path / f"n{n}"
        folder(case, **kw)
        ledger = _ledger(case)
        ledger.write_text("")
        before = ledger.read_bytes()
        assert _adopt(case, "c1-x") == c1.EXIT_REFUSED, label
        assert ledger.read_bytes() == before, label                       # a refusal writes nothing
    # a negative amount counts by its absolute value: a sign flip never lowers a booking
    case = tmp_path / "neg"
    folder(case, cost=-4.4, final={"spent_usd": -4.4, "unmetered_reserve_usd": -0.5})
    assert _adopt(case, "c1-x") == 0
    assert c1.prior_paid_spend(_ledger(case)) == pytest.approx(4.9)
    # a final.json that says spent 0 with no reserve info on a paid run still books the paid floor (0.25)
    case = tmp_path / "zero"
    folder(case, final={"spent_usd": 0}, prereg={"base_model": PAID})
    assert _adopt(case, "c1-x") == 0
    assert lines(_ledger(case))[-1]["recorded_usd"] == pytest.approx(c1.MIN_PAID_UNMETERED_RESERVE_USD)
    # a lost cap on an incomplete counted folder reads train.log's first line; a cap smaller than the evidence never wins
    case = tmp_path / "logcap"
    d = folder(case, cost=2.0)
    (d / "prereg.json").unlink()
    (d / "train.log").write_text(LOG_FIRST)
    assert _adopt(case, "c1-x") == 0
    assert lines(_ledger(case))[-1]["recorded_usd"] == pytest.approx(10.0)
    case = tmp_path / "logreserve"                                              # a final.json without a reserve: the train.log's first line gives it
    d = folder(case, final={"spent_usd": 2.0}, prereg={"base_model": PAID})
    (d / "train.log").write_text(LOG_FIRST)
    assert _adopt(case, "c1-x") == 0
    assert lines(_ledger(case))[-1]["recorded_usd"] == pytest.approx(2.5)
    case = tmp_path / "preregreserve"                                           # ... else the prereg's reserve
    folder(case, final={"spent_usd": 2.0}, prereg={"base_model": PAID, "caps": {"unmetered_reserve_usd": 0.75}})
    assert _adopt(case, "c1-x") == 0
    assert lines(_ledger(case))[-1]["recorded_usd"] == pytest.approx(2.75)
    case = tmp_path / "hardcap"                                                 # no prereg, no log, no final: the largest cap the trainer allows
    d = folder(case, cost=2.0)
    (d / "prereg.json").unlink()
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 2.0}) + "\n")
    assert _adopt(case, "c1-x") == 0
    assert lines(_ledger(case))[-1]["recorded_usd"] == pytest.approx(c1.HARD_CAP_USD)
    case = tmp_path / "smallcap"
    folder(case, cost=6.0, prereg={"base_model": PAID, "caps": {"cost_cap_usd": 3.0, "unmetered_reserve_usd": 0.5}})
    assert _adopt(case, "c1-x") == 0
    assert lines(_ledger(case))[-1]["recorded_usd"] == pytest.approx(6.5)        # evidence 6.0 + 0.5 beats the cap 3.0


def test_the_free_spend_ledger_inside_runs_is_found_by_identity_not_by_spelling(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    inner = runs / "sub"
    inner.mkdir()
    assert c1._sits_inside(inner / "spend_ledger.jsonl", runs) and c1._sits_inside(runs / "spend_ledger.jsonl", runs)
    assert not c1._sits_inside(tmp_path / "spend_ledger.jsonl", runs)
    assert c1._sits_inside(runs / "a" / ".." / "x.jsonl", runs)                   # a .. spelling
    link = tmp_path / "link"
    link.symlink_to(runs)
    assert c1._sits_inside(link / "x.jsonl", runs)                                # a symlink spelling
    other = tmp_path / "other"
    other.mkdir()
    assert not c1._sits_inside(other / "x.jsonl", runs)
    import types
    real_stat = os.stat
    want = real_stat(runs)

    (tmp_path / "otherdev").mkdir()
    otherdev = os.path.realpath(tmp_path / "otherdev")                        # (by real path: a symlinked --basetemp spells it another way)

    def fake_stat(p, *a, **k):                                                # the same inode number on ANOTHER device is another folder
        st = real_stat(p, *a, **k)
        if os.path.realpath(str(p)) == otherdev:
            return types.SimpleNamespace(st_dev=want.st_dev + 1, st_ino=want.st_ino)
        return st
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(c1.os, "stat", fake_stat)
        assert not c1._sits_inside(tmp_path / "otherdev" / "x.jsonl", runs)
    data = Path("/System/Volumes/Data")
    if not data.exists():
        pytest.skip("no /System/Volumes/Data spelling on this system")
    spelled = data / str(runs.resolve()).lstrip("/")
    if not spelled.exists():
        pytest.skip("the /System/Volumes/Data spelling of the temp folder does not exist here")
    assert str(spelled) != str(runs.resolve())
    assert c1._sits_inside(spelled / "x.jsonl", runs)                             # the same folder under its firmlink spelling
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", FREE, "--spend-ledger", str(spelled / "x.jsonl"), *SMALL],
                          run_id="c1-f1")
    assert code == c1.EXIT_REFUSED and backend.opened == 0


def test_a_log_file_that_is_really_an_archive_or_unreadable_blocks_the_gate(tmp_path):
    import bz2, gzip, io, lzma, tarfile, zipfile
    runs = tmp_path / "runs"
    runs.mkdir()
    ledger = _ledger(tmp_path)
    c1.reserve_spend(ledger, "c1-known", PAID, 1.0)
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as z:
        z.writestr("a", "x")
    tbuf = io.BytesIO()
    with tarfile.open(fileobj=tbuf, mode="w") as t:
        info = tarfile.TarInfo("a")
        t.addfile(info, io.BytesIO(b""))
    magic = {
        "zip": zbuf.getvalue(), "zip-empty": b"PK\x05\x06" + b"\x00" * 18, "gzip": gzip.compress(b"x"), "bz2": bz2.compress(b"x"),
        "xz": lzma.compress(b"x"), "zstd": b"\x28\xb5\x2f\xfd" + b"\x00" * 8, "7z": b"7z\xbc\xaf\x27\x1c" + b"\x00" * 8,
        "tar": tbuf.getvalue(), "rar": b"Rar!\x1a\x07\x00", "zip-spanned": b"PK\x07\x08" + b"\x00" * 8,
    }
    for kind, data in magic.items():
        for name in ("run.log", "nohup.out", "._x", ".DS_Store", "x.y.log"):
            (runs / name).write_bytes(data)
            msg = c1.folders_vs_ledger(runs, ledger)
            assert msg and name in msg, (kind, name)                           # an archive wearing an ordinary name is counted
            (runs / name).unlink()
    for name in (".x.zip", ".x.log.zip", "._x.zip"):                            # a dot prefix or AppleDouble name does not make a zip ignorable
        (runs / name).write_bytes(magic["zip"])
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and name in msg, name
        (runs / name).unlink()
    for name in (".x.zip", ".hidden", ".x.jsonl", ".x.tar", ".nohup.out", "x.log.bak"):    # hidden or odd names that are not the ordinary ones
        (runs / name).write_text("x")
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and name in msg, name
        (runs / name).unlink()
    for name in ("run.log", "nohup.out", "._x", ".DS_Store"):                   # plain data, an empty file, text and AppleDouble bytes pass
        for data in (b"", b"plain text\n", b"\x00\x05\x16\x07\x00\x02\x00\x00", b"PK"):
            (runs / name).write_bytes(data)
            assert c1.folders_vs_ledger(runs, ledger) is None, (name, data)
            (runs / name).unlink()
    (runs / "run.log").write_text("x")
    (runs / "run.log").chmod(0)
    try:
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "run.log" in msg                                         # an unreadable file is refused, not skipped
    finally:
        (runs / "run.log").chmod(0o644)
    (runs / "run.log").unlink()
    (runs / "ustar.log").write_bytes(b"\x00" * 257 + b"ustar" + b"\x00" * 20)    # tar magic at offset 257
    assert c1.folders_vs_ledger(runs, ledger)


def _pinned_live(tmp_path, second=False, open_res=False):
    """The live layout, pinned; optionally a second real paid run, or an open reservation whose run crashed at once."""
    runs, ledger = _live_layout(tmp_path)
    assert c1.ensure_pin(ledger) is True
    if second:
        code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL], run_id="c1-20261130a")
        assert code == 0
    if open_res:
        d = runs / "c1-20261130r"
        d.mkdir()
        (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
        c1.reserve_spend(ledger, "c1-20261130r", PAID, 10.0)
    return runs, ledger, json.loads(c1.pin_path(ledger).read_text())["recorded_usd"]


def _restore(tmp_path):
    return c1.main(["--mode", "restore-from-pin"], backend=FakeBackend(), environ=ENV, cwd=tmp_path, runs_dir=tmp_path / "runs", git=GIT)


def _evidence_total(runs, ledger):
    """What the folders show that the ledger has no line for: the evidence of every paid or spending top-level folder."""
    total = 0.0
    for d in sorted(runs.iterdir()):
        if d.is_dir():
            kind, _m = c1._folder_status(d)
            if kind == "paid" or c1._shows_money(d, free=kind == "free"):
                ev = c1.close_evidence(d, kind)
                total = max(total, ev["recorded"] if ev else 0.0)
    return total


def test_restore_from_pin_never_leaves_the_total_below_the_pin_or_the_folders_and_no_message_says_delete(tmp_path, capsys):
    """Every pin-kept case: the ledger (and .bak) are cut, the pin stays. No refusal advises deleting the pin; the named
    --mode restore-from-pin only adds, and the final prior is at least the pin's recorded spend AND at least what the
    folders still present show, and no more than the larger of the two (nothing is double counted)."""
    table = []

    def cut_to(n):
        def f(runs, ledger):
            keep = "".join(ledger.read_text().splitlines(keepends=True)[:n])
            ledger.write_text(keep)
            _bak(ledger.parent.parent).write_text(keep) if keep else _bak(ledger.parent.parent).unlink()
        return f

    def gone(n, folder):
        def f(runs, ledger):
            cut_to(n)(runs, ledger)
            shutil.rmtree(runs / folder)
        return f

    def hidden(runs, ledger):
        cut_to(0)(runs, ledger)
        (runs / "archive").mkdir()
        (runs / "c1-20261129a").rename(runs / "archive" / "c1-20261129a")

    def nested(runs, ledger):                                                 # a run folder inside a free run folder: never adoptable
        inner = runs / "c0-20261128a" / "inner"
        inner.mkdir()
        (inner / "prereg.json").write_text(json.dumps({"base_model": PAID}))
        cut_to(0)(runs, ledger)

    def newer(runs, ledger):                                                  # a run that spent after the pin was written
        d = runs / "c1-20261130x"
        d.mkdir()
        (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 3.0}) + "\n")
        (d / "final.json").write_text(json.dumps({"spent_usd": 3.0, "unmetered_reserve_usd": 0.5}))
        cut_to(0)(runs, ledger)
    cases = [
        ("cut to 0", {}, cut_to(0), 0.0), ("cut to 1", {}, cut_to(1), 0.0),
        ("middle prefix (3 of 4 lines)", {"second": True}, cut_to(3), 0.0), ("middle prefix (2 of 4 lines)", {"second": True}, cut_to(2), 0.0),
        ("folder gone, cut to 0", {}, gone(0, "c1-20261129a"), 0.0), ("2nd folder gone, cut to 2", {"second": True}, gone(2, "c1-20261130a"), 0.0),
        ("folder hidden in archive/", {}, hidden, 0.0), ("open reservation cut (2 of 4)", {"open_res": True}, cut_to(2), 0.0),
        ("open reservation cut (0)", {"open_res": True}, cut_to(0), 0.0),
        ("newer folder, cut to 0", {}, newer, 3.5),                        # evidence 4.9168 + 3.5 is above the pin
        ("nested run folder, cut to 0", {}, nested, 0.0),
    ]
    for n, (label, kw, damage, extra) in enumerate(cases):
        case = tmp_path / f"r{n}"
        runs, ledger, pin_usd = _pinned_live(case, **kw)
        damage(runs, ledger)
        reason = c1.ledger_missing_reason(runs, ledger)
        assert reason and "delete" not in reason.lower() and "--mode restore-from-pin, which only adds" in reason, (label, reason)
        assert "ask the owner" in reason, (label, reason)
        for word in ("remove it", "delete spend_ledger.pin"):
            assert word not in reason, (label, reason)
        out = c1.restore_from_pin(runs, ledger)
        total = c1.prior_paid_spend(ledger)
        present = _evidence_total(runs, ledger) + extra
        assert total >= pin_usd - 1e-9, (label, total, pin_usd)
        assert total >= present - 1e-9, (label, total, present)
        after = total - out["topped_up"]                                         # what the adoptions alone made it
        assert total <= max(pin_usd, after) + 1e-9, (label, total, pin_usd, after)       # the top-up is the difference, not the pin
        assert c1.pin_problem(ledger) is None, label
        left = c1.ledger_missing_reason(runs, ledger)
        assert _bak(case).read_bytes() == ledger.read_bytes(), label                                 # the backup follows
        if label.startswith("folder hidden"):
            assert out["left"] and "Move it back into runs/" in out["left"] and left                # restored, but the gate stays closed
        elif label.startswith("nested"):
            assert out["left"] and "holds a nested folder inner/" in out["left"] and left
        else:
            assert out["left"] is None and left is None, (label, out["left"], left)
        assert _restore(case) == c1.EXIT_REFUSED                                                # nothing left to restore
        table.append((label, pin_usd, present, total))
    with capsys.disabled():
        print("\nrestore-from-pin table (case | pin spend | folder evidence | final prior):")
        for label, pin_usd, present, total in table:
            print(f"  {label:<34} {pin_usd:>9.4f} {present:>9.4f} {total:>9.4f}")
    case = tmp_path / "cli"                                                                      # and the command line itself
    runs, ledger, pin_usd = _pinned_live(case)
    ledger.write_text("")
    _bak(case).unlink()
    assert _restore(case) == 0 and c1.prior_paid_spend(ledger) >= pin_usd - 1e-9 and c1.ledger_missing_reason(runs, ledger) is None


def test_restore_from_pin_runs_under_the_lock_and_says_when_the_folder_gate_stays_closed(tmp_path, monkeypatch, capsys):
    import fcntl
    runs, ledger, pin_usd = _pinned_live(tmp_path)
    ledger.write_text("")
    _bak(tmp_path).unlink()
    (runs / "archive").mkdir()
    (runs / "c1-20261129a").rename(runs / "archive" / "c1-20261129a")                          # restored, yet the gate stays closed
    held = []
    for name in ("append_ledger", "write_pin", "backup_ledger"):
        real = getattr(c1, name)

        def spy(*a, _real=real, **k):
            with open(runs / "spend_ledger.lock", "a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(other, fcntl.LOCK_UN)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
            return _real(*a, **k)
        monkeypatch.setattr(c1, name, spy)
    capsys.readouterr()
    assert _restore(tmp_path) == c1.EXIT_PARTIAL                                      # it changed the ledger and the pin: not "refused"
    err = capsys.readouterr().err
    assert "PARTLY DONE" in err and "the folder gate is still closed" in err and "Move it back into runs/" in err
    assert "the ledger was changed (as printed above)" in err and "nothing was booked" not in err, err       # the top-up changed it (Neon r44 M2)
    assert held and all(held), held


def test_a_failure_between_the_adoptions_and_the_top_up_leaves_the_pin_alone_so_restore_can_be_run_again(tmp_path, monkeypatch, capsys):
    runs, ledger, pin_usd = _pinned_live(tmp_path, second=True)
    ledger.write_text("")                                                                       # cut to 0 ...
    _bak(tmp_path).unlink()
    shutil.rmtree(runs / "c1-20261130a")                                                        # ... and the second run's folder is gone
    pin_before = c1.pin_path(ledger).read_bytes()
    real = c1.append_ledger

    def fail_on_topup(path, rec):
        if rec.get("mode") == "restore-from-pin":
            raise OSError("disk full")
        real(path, rec)
    monkeypatch.setattr(c1, "append_ledger", fail_on_topup)
    capsys.readouterr()
    assert _restore(tmp_path) == c1.EXIT_PARTIAL                                      # a close line was appended before the failure
    err = capsys.readouterr().err
    assert "the pin was NOT moved" in err and "the pin was moved" not in err and "can be run again" in err, err   # the words match the fact
    assert c1.pin_path(ledger).read_bytes() == pin_before                                       # the high-water mark was not moved
    assert c1.pin_problem(ledger) is not None
    monkeypatch.setattr(c1, "append_ledger", real)
    assert _restore(tmp_path) == 0
    assert c1.prior_paid_spend(ledger) >= pin_usd - 1e-9 and c1.pin_problem(ledger) is None


LEDGER_NAME_IN_TESTS = "spend_ledger.jsonl"


def test_restore_from_pin_refuses_what_it_cannot_do_and_never_lowers_anything(tmp_path, capsys):
    runs, ledger, pin_usd = _pinned_live(tmp_path)
    assert _restore(tmp_path) == c1.EXIT_REFUSED                                              # a ledger that matches its pin
    shutil.rmtree(runs / "c1-20261129a")                                                      # (no folder to adopt: only the checks decide)
    before = ledger.read_bytes()
    _bak(tmp_path).write_bytes(before)                                                          # a backup that holds MORE than the cut ledger
    ledger.write_text(ledger.read_text().splitlines(keepends=True)[0])
    pin_before = c1.pin_path(ledger).read_bytes()
    assert _restore(tmp_path) == c1.EXIT_REFUSED and c1.pin_path(ledger).read_bytes() == pin_before
    assert ledger.read_text() == before.decode().splitlines(keepends=True)[0]                 # restore from .bak first: nothing written
    _ledger_text = before.decode()
    ledger.write_text(_ledger_text)                                                           # whole again; the pin of ANOTHER ledger:
    _bak(tmp_path).unlink()
    good_pin = json.loads(c1.pin_path(ledger).read_text())
    c1.pin_path(ledger).write_text(json.dumps({**good_pin, "ledger": str(tmp_path / "elsewhere" / LEDGER_NAME_IN_TESTS), "lines": 9}) + "\n")
    pin_other = c1.pin_path(ledger).read_bytes()
    assert _restore(tmp_path) == c1.EXIT_REFUSED and c1.pin_path(ledger).read_bytes() == pin_other
    c1.pin_path(ledger).write_text(json.dumps({**good_pin, "lines": 9}) + "\n")
    ledger.write_text(_ledger_text.splitlines(keepends=True)[0])
    c1.pin_path(ledger).unlink()
    assert _restore(tmp_path) == c1.EXIT_REFUSED                                              # no pin: nothing to restore from
    assert "no pin to restore from" in capsys.readouterr().err
    c1.pin_path(ledger).write_text(json.dumps({"ledger": os.path.realpath(ledger)}) + "\n")
    _bak(tmp_path).unlink(missing_ok=True)
    assert _restore(tmp_path) == c1.EXIT_REFUSED                                              # an old-format pin cannot be used
    msg = c1.ledger_missing_reason(runs, ledger)
    assert msg and "owner" in msg and "delete" not in msg.lower()
    for bad in (float("nan"), float("inf"), -1.0, True, "4.9", None):
        c1.pin_path(ledger).write_text(json.dumps({"version": 2, "ledger": os.path.realpath(ledger), "lines": 2, "sha256": "x",
                                                   "recorded_usd": bad, "floor_usd": 0.0}, allow_nan=True) + "\n")
        assert _restore(tmp_path) == c1.EXIT_REFUSED, bad
    assert c1.main(["--mode", "restore-from-pin", "--spend-ledger", str(tmp_path / "x.jsonl")], backend=FakeBackend(), environ=ENV,
                   cwd=tmp_path, runs_dir=runs, git=GIT) == c1.EXIT_REFUSED


def test_a_pin_that_no_longer_matches_never_advises_deleting_it_in_any_message(tmp_path):
    runs, ledger, _ = _pinned_live(tmp_path)
    pin = c1.pin_path(ledger)
    good = json.loads(pin.read_text())
    for patch in ({"sha256": "0" * 64}, {"lines": 9}, {"floor_usd": 99.0}):                  # hash, fewer lines, higher floor
        pin.write_text(json.dumps({**good, **patch}) + "\n")
        msg = c1.pin_problem(ledger)
        assert msg and "restore-from-pin" in msg and "delete" not in msg.lower() and "remove" not in msg.lower(), (patch, msg)
    pin.write_text("not json")
    msg = c1.pin_problem(ledger)
    assert msg and "owner" in msg and "delete" not in msg.lower()


def test_an_archive_is_never_advised_to_be_removed_even_when_its_folder_is_back_or_it_holds_other_runs(tmp_path):
    """F2: the name of a zip says nothing about what is in it. A zip of two runs, or a paid run zipped under a free run's
    name, must keep the gate closed with no advice to remove it, whether or not a same-named folder is present."""
    runs, ledger = _live_layout(tmp_path)
    assert c1.ensure_pin(ledger) is True
    paid = runs / "c1-20261129a"
    free = runs / "c1-20261129free-bench"
    two = tmp_path / "two"
    two.mkdir()
    shutil.copytree(paid, two / "c1-20261129a")
    shutil.copytree(free, two / "c1-20261129z")
    shutil.make_archive(str(runs / "c1-20261129a"), "zip", two)                            # holds two runs, one not in runs/
    shutil.make_archive(str(runs / "c1-20261129free-bench"), "zip", paid)                  # a PAID run under a free run's name
    for name in ("c1-20261129a.zip", "c1-20261129free-bench.zip", "c1-20261129a.tar.gz", "c1-20261129a.tgz"):
        if name.endswith(("gz", "tgz")):
            shutil.make_archive(str(runs / name.split(".")[0]), "gztar", two)
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "never advises moving it out or removing it" in msg and "owner" in msg, (name, msg)
        assert "extract an archive back into runs/ as its run folder" in msg, (name, msg)
        for bad in ("redundant", "you may now remove", "may now be removed"):
            assert bad not in msg, (name, msg)
        (runs / name).unlink(missing_ok=True) if name.endswith("zip") else None
    assert not any("redundant" in (c1.folders_vs_ledger(runs, ledger) or "") for _ in range(1))


def test_a_run_folder_nested_inside_another_run_folder_is_refused_as_a_stray_or_counted(tmp_path):
    """F4: a free run folder, a C0 folder or a paid one with a nested folder holding run files used to hide it."""
    runs, ledger = _live_layout(tmp_path)
    assert c1.ensure_pin(ledger) is True
    assert c1.folders_vs_ledger(runs, ledger) is None
    for host in ("c1-20261129free-smoke", "c0-20261128a", "c1-20261129a", "c0-dryrun-20261128d"):
        for marker, body in (("prereg.json", json.dumps({"base_model": PAID})), ("metrics.jsonl", ""), ("checkpoint_path.txt", "tinker://x\n"),
                             ("final.json", "{}"), ("train.log", "x\n"), ("tasks.jsonl", "")):
            for depth in (1, 2):
                inner = runs / host / "inner"
                if depth == 2:
                    inner = inner / "deeper"
                inner.mkdir(parents=True)
                (inner / marker).write_text(body)
                msg = c1.folders_vs_ledger(runs, ledger)
                assert msg and f"run folder {host} holds a nested folder inner/" in msg and "adopt-folder" in msg, (host, marker, depth, msg)
                shutil_rm(runs / host / "inner")
    deep = runs / "c1-20261129a" / "d1" / "d2" / "d3" / "d4" / "d5" / "d6" / "d7"
    deep.mkdir(parents=True)                                                               # nested too deep to judge: refused, not trusted
    assert c1.folders_vs_ledger(runs, ledger)
    shutil_rm(runs / "c1-20261129a" / "d1")
    (runs / "c1-20261129a" / "inner").mkdir()                                              # an EMPTY nested folder is not a run
    assert c1.folders_vs_ledger(runs, ledger) is None
    (runs / "c1-20261129a" / "inner" / "notes.txt").write_text("x")                        # nor a folder with only notes
    assert c1.folders_vs_ledger(runs, ledger) is None
    # a nested paid run spend counts: moving it to the top level and adopting books it
    shutil.copytree(runs / "c1-20261129a", runs / "c1-20261129free-smoke" / "c1-20261130x")
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "c1-20261130x" in msg and "adopt-folder --run-id c1-20261130x" in msg


def test_a_nested_dot_folder_or_an_unreadable_nested_folder_inside_a_run_folder_is_refused(tmp_path):
    """N2: `_holds_run` must not skip dot-named folders nor treat an unreadable folder as empty. Two-way: each case passes
    the gate once the folder is harmless (renamed content removed, permissions restored)."""
    runs, ledger = _live_layout(tmp_path)
    assert c1.ensure_pin(ledger) is True
    host = runs / "c1-20261129a"
    assert c1.folders_vs_ledger(runs, ledger) is None
    for name in (".hidden", ".a/.b"):                                                       # dot-named, one and two levels
        d = host / name
        d.mkdir(parents=True)
        (d / "prereg.json").write_text(json.dumps({"base_model": PAID}))
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "holds a nested folder" in msg and "owner" in msg and "adopt-folder --run-id ." not in msg, (name, msg)
        assert "move it out" not in msg, msg
        shutil_rm(host / name.split("/")[0])
        assert c1.folders_vs_ledger(runs, ledger) is None, name                                # and the way back: harmless again
    locked = host / "inner"
    locked.mkdir()
    locked.chmod(0)
    try:
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "holds a nested folder inner/" in msg                                   # unreadable: counted as spend
    finally:
        locked.chmod(0o755)
    assert c1.folders_vs_ledger(runs, ledger) is None                                          # readable and empty: harmless


def test_a_dot_named_run_folder_never_makes_the_gate_name_a_command_that_refuses(tmp_path, capsys):
    """N4: `--run-id .c1-hidden` is refused by every command, so the gate must say the owner decides, and stay closed."""
    for variant in ("prereg only", "finished paid"):
        case = tmp_path / variant.replace(" ", "_")
        runs, ledger = _live_layout(case)
        assert c1.ensure_pin(ledger) is True
        hid = runs / ".c1-hidden"
        hid.mkdir()
        (hid / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
        if variant == "finished paid":
            (hid / "final.json").write_text(json.dumps({"spent_usd": 1.0, "unmetered_reserve_usd": 0.5}))
            ledger.write_text(ledger.read_text() + json.dumps({"event": "reserve", "run_id": ".c1-hidden", "model": PAID,
                                                               "reserved_usd": 5.0, "token": "h" * 32}) + "\n")
            _bak(case).write_bytes(ledger.read_bytes())
            c1.write_pin(ledger, update=True)
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and ".c1-hidden" in msg and "owner" in msg and "--mode adopt-folder --run-id .c1-hidden" not in msg, (variant, msg)
        assert "clear-orphan" not in msg and "move it out" not in msg and "delete" not in msg.lower()
        code, backend, _ = go(case, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL], run_id="c1-20261130a")
        err = capsys.readouterr().err
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and "owner" in err                 # the gate stays closed
        assert c1.main(["--mode", "adopt-folder", "--run-id", ".c1-hidden"], backend=FakeBackend(), environ=ENV, cwd=case,
                       runs_dir=runs, git=GIT) == c1.EXIT_REFUSED                                 # (the command really would refuse)
    # a plain name still names its command (the other way of the same coin)
    plain = runs / "c1-plain"
    shutil.move(str(runs / ".c1-hidden"), str(plain))
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg is None or "--mode adopt-folder --run-id c1-plain" in msg
    # restore-from-pin books everything it can and says the dot folder is left to the owner (no crash, nothing lowered)
    case = tmp_path / "restore"
    runs, ledger, pin_usd = _pinned_live(case)
    hid = runs / ".c1-hidden"
    hid.mkdir()
    (hid / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    ledger.write_text("")
    _bak(case).unlink()
    out = c1.restore_from_pin(runs, ledger)
    assert out["left"] and ".c1-hidden" in out["left"] and "owner" in out["left"]
    assert c1.prior_paid_spend(ledger) >= pin_usd - 1e-9 and c1.ledger_missing_reason(runs, ledger)


def test_a_folder_chain_a_thousand_levels_deep_is_a_clean_refusal_not_a_recursion_crash(tmp_path, capsys, monkeypatch):
    """The scan is bounded (it never descends past MAX_WALK_DEPTH) and the paid gate catches RecursionError anyway."""
    runs, ledger = _live_layout(tmp_path)
    assert c1.ensure_pin(ledger) is True
    chain = runs / "deep"
    chain.mkdir()
    here = os.getcwd()
    try:
        os.chdir(chain)
        for _ in range(1100):
            os.mkdir("a")
            os.chdir("a")
    finally:
        os.chdir(here)
    try:
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "nested more than" in msg and "owner" in msg and "removing it" in msg.replace("never advises moving it out or ", "never ")
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL], run_id="c1-20261130a")
        err = capsys.readouterr().err
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and "Traceback" not in err and "nested more than" in err
    finally:
        shutil.rmtree(chain)
    assert c1.folders_vs_ledger(runs, ledger) is None                                           # and the way back: shallow again, the gate opens
    code, _, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL], run_id="c1-20261130d")
    assert code == 0                                                                            # the other way: nothing wrong, the run goes ahead
    capsys.readouterr()
    # whatever else recurses too far is a clean refusal as well, in the main gate and in the reservation
    def boom(*a, **k):
        raise RecursionError("maximum recursion depth exceeded")
    monkeypatch.setattr(c1, "ledger_missing_reason", boom)
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL], run_id="c1-20261130b")
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "RecursionError" in err and "Traceback" not in err
    monkeypatch.undo()
    monkeypatch.setattr(c1, "reserve_spend", boom)
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL], run_id="c1-20261130c")
    assert code == c1.EXIT_REFUSED and backend.opened == 0


def test_the_scan_judges_eight_container_levels_and_refuses_the_ninth(tmp_path):
    runs, ledger = _live_layout(tmp_path)
    assert c1.ensure_pin(ledger) is True
    chain = runs / "archive"
    for depth in range(1, c1.MAX_WALK_DEPTH + 1):                                              # 'archive' is level 1
        if depth > 1:
            chain = chain / "a"
        chain.mkdir()
        assert c1.folders_vs_ledger(runs, ledger) is None, depth                                # up to the bound: judged, harmless
    (chain / "a").mkdir()                                                                      # one more
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "nested more than" in msg
    (chain / "a").rmdir()
    assert c1.folders_vs_ledger(runs, ledger) is None                                          # and back


def test_a_folder_named_with_a_leading_dash_or_dot_names_no_command_and_gets_no_move_advice(tmp_path, capsys):
    """`--run-id -x` is read by argparse as an option, so no command can name such a folder: the owner decides. Inside a
    container a non-command name also gets no 'Move it back' advice. A plain name still names its command."""
    runs, ledger = _live_layout(tmp_path)
    assert c1.ensure_pin(ledger) is True
    paid = json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}})
    for name in ("-x", "--x", "-"):
        d = runs / name
        d.mkdir()
        (d / "prereg.json").write_text(paid)
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "owner" in msg and f"--run-id {name}" not in msg and "adopt-folder" not in msg and "clear-orphan" not in msg, (name, msg)
        assert "leading dot and no leading dash" in msg, msg                                    # the reason names the dash rule
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL], run_id="c1-20261130a")
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and "owner" in capsys.readouterr().err
        shutil_rm(d)
        assert c1.folders_vs_ledger(runs, ledger) is None, name                                # the way back
    for name in ("a-b", "x-", "c1-y"):                                                         # a dash inside or at the end is a plain run id
        d = runs / name
        d.mkdir()
        (d / "prereg.json").write_text(paid)
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and f"--run-id {name}" in msg, (name, msg)
        shutil_rm(d)
    (runs / "archive").mkdir()
    for name in (".hid", "-d", "c1-z"):
        d = runs / "archive" / name
        d.mkdir()
        (d / "prereg.json").write_text(paid)
        msg = c1.folders_vs_ledger(runs, ledger)
        if name == "c1-z":
            assert msg and "Move it back into runs/ first" in msg and "--run-id c1-z" in msg
        else:
            assert msg and "owner" in msg and "move it back" not in msg.lower() and f"--run-id {name}" not in msg, (name, msg)
        shutil_rm(d)
    assert c1.folders_vs_ledger(runs, ledger) is None


@contextlib.contextmanager
def _deadline(seconds):
    """Fail (instead of hanging) when a scan that must be linear is not: SIGALRM raises inside the pure-Python walk."""
    import signal

    def fire(*_a):
        raise AssertionError(f"the scan took more than {seconds} s: it is not linear")
    old = signal.signal(signal.SIGALRM, fire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def test_symlink_loops_are_visited_once_so_the_scan_is_linear_and_every_loop_is_refused(tmp_path, monkeypatch):
    import time
    runs, ledger, pin_usd = _pinned_live(tmp_path)
    ring = runs / "ring"
    (ring / "sub").mkdir(parents=True)
    for i in range(5):                                                                          # five links back to the folder itself ...
        (ring / f"l{i}").symlink_to(ring)
        (ring / "sub" / f"m{i}").symlink_to(ring)                                               # ... and five more from below
        (ring / "sub" / f"n{i}").symlink_to(ring / "sub")
    t0 = time.perf_counter()
    with _deadline(10):
        findings = list(c1._scan_folders(runs, ledger))
        msg = c1.folders_vs_ledger(runs, ledger)
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, elapsed
    assert findings and all("already reached" in m for _a, _r, _d, m in findings) and msg and "already reached" in msg
    assert len(findings) <= 15                                                                  # one per link, not one per path
    ledger.write_text("")                                                                       # restore-from-pin under the lock stays fast too
    _bak(tmp_path).unlink()
    t0 = time.perf_counter()
    with _deadline(10):
        out = c1.restore_from_pin(runs, ledger)
    assert time.perf_counter() - t0 < 2.0 and out["left"] and "already reached" in out["left"]
    assert c1.prior_paid_spend(ledger) >= pin_usd - 1e-9
    shutil_rm(ring)                                                                             # the way back: no loop, the gate opens
    assert c1.folders_vs_ledger(runs, ledger) is None
    sub = runs / "c1-20261129a" / "sub"                                                         # loops INSIDE a run folder (the nested probe)
    sub.mkdir()
    for i in range(10):
        (sub / f"s{i}").symlink_to(sub)
    calls = []
    real_holds = c1._holds_run

    def counting(x, depth=0, seen=None):
        calls.append(depth)
        return real_holds(x, depth, seen)
    monkeypatch.setattr(c1, "_holds_run", counting)
    t0 = time.perf_counter()
    with _deadline(10):
        msg = c1.folders_vs_ledger(runs, ledger)
    monkeypatch.undo()
    assert time.perf_counter() - t0 < 2.0 and msg and "holds a nested folder sub/" in msg
    assert len(calls) <= 3, calls                                                               # the folder, then its first link: a revisit stops the walk
    shutil_rm(sub)
    assert c1.folders_vs_ledger(runs, ledger) is None


def test_a_link_to_a_folder_already_in_runs_is_refused_and_a_self_loop_is_called_a_loop_not_gone(tmp_path):
    runs, ledger = _live_layout(tmp_path)
    assert c1.ensure_pin(ledger) is True
    (runs / "alias").symlink_to(runs / "c1-20261129a")                                          # two names for one run folder
    assert c1.folders_vs_ledger(runs, ledger)                                                  # refused (the alias has no ledger line)
    assert any("already reached" in m for _a, _r, _d, m in c1._scan_folders(runs, ledger))     # and the twin is never judged twice
    (runs / "alias").unlink()
    assert c1.folders_vs_ledger(runs, ledger) is None
    assert c1._link_state(runs / "c1-20261129a") is None and c1._link_state(runs / "no-such-name") is None   # not a link: nothing to say
    (runs / "up").symlink_to(runs)                                                              # a link up to runs/ itself
    first = next(iter(c1._scan_folders(runs, ledger)))
    assert first[1] == "up" and "already reached" in first[3]                                  # caught at the link, not a level below
    (runs / "up").unlink()
    (runs / "x").symlink_to("x")                                                                # x -> x
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "symbolic link loop" in msg and "target is gone" not in msg and "x" in msg
    assert "owner" in msg and "advises removing the link" in msg
    assert "symbolic link loop" in c1._remedy(runs / "x", ledger)
    (runs / "x").unlink()
    (runs / "y").symlink_to(runs / "nowhere")                                                   # a dangling link is still "gone"
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "target is gone" in msg and "symbolic link loop" not in msg
    assert "restore its target" in c1._remedy(runs / "y", ledger)
    (runs / "y").unlink()
    (runs / "p").symlink_to("q")                                                                # a two-link ring
    (runs / "q").symlink_to("p")
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "symbolic link loop" in msg
    (runs / "p").unlink()
    (runs / "q").unlink()
    assert c1.folders_vs_ledger(runs, ledger) is None


def _restore_modes(base):
    for root_, dirs_, files_ in os.walk(base):
        for n_ in dirs_:
            try:
                os.chmod(os.path.join(root_, n_), 0o755)
            except OSError:
                pass


def test_a_folder_that_can_be_entered_but_not_listed_is_refused_at_every_depth_and_by_every_command(tmp_path, capsys, monkeypatch):
    """A folder at mode 0o100 or 0o300 answers 'no such file' to every name, so it looks empty: the old gate let the paid
    run through. Any folder whose listing fails, at any depth, is refused as spend with plain text that says so."""
    paid = json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}})
    n = 0
    for mode in (0o100, 0o300):
        for where in ("runs", "archive"):
            for filled in (True, False):
                n += 1
                case = tmp_path / f"c{n}"
                runs, ledger = _live_layout(case)
                assert c1.ensure_pin(ledger) is True
                parent = runs if where == "runs" else runs / "archive"
                parent.mkdir(exist_ok=True)
                u = parent / "u"
                u.mkdir()
                if filled:
                    (u / "inner").mkdir()
                    (u / "inner" / "prereg.json").write_text(paid)
                    (u / "inner" / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 7.5}) + "\n")
                label = (oct(mode), where, "filled" if filled else "empty")
                try:
                    u.chmod(mode)
                    msg = c1.folders_vs_ledger(runs, ledger)
                    assert msg and "cannot be listed" in msg and "owner" in msg and "u" in msg, (label, msg)
                    exact = "folder u cannot be listed" if where == "runs" else "folder archive/u cannot be listed"
                    assert exact in msg, (label, msg)                                          # named once, as the folder itself
                    capsys.readouterr()
                    code, backend, _ = go(case, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL],
                                          run_id="c1-20261130a")
                    err = capsys.readouterr().err
                    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "cannot be listed" in err, (label, err[-300:])
                    if where == "runs":                                                          # the commands that book a folder refuse it too
                        assert _adopt(case, "u") == c1.EXIT_REFUSED, label
                        before = ledger.read_bytes()
                        ledger.write_text("")
                        _bak(case).unlink()
                        out = c1.restore_from_pin(runs, ledger)
                        assert out["left"] and "cannot be listed" in out["left"], (label, out)
                        assert c1.prior_paid_spend(ledger) >= 4.91
                    # a fresh own-folder skip never hides a folder that cannot be listed
                    assert c1.folders_vs_ledger(runs, ledger, skip="u") if where == "runs" else True
                finally:
                    _restore_modes(case)
                after = c1.folders_vs_ledger(runs, ledger)
                if filled:
                    assert after and "cannot be listed" not in after, (label, after)             # now it is judged on what it holds
                else:
                    assert after is None or "cannot be listed" not in after, (label, after)
    # a run folder whose sub-folders cannot be listed (nested_runs): the listing error is a refusal, never an empty list
    runs, ledger = _live_layout(tmp_path / "nested")
    assert c1.ensure_pin(ledger) is True
    host = runs / "c1-20261129a"
    real_iterdir = Path.iterdir

    def iterdir(self):
        if str(self) == str(host):
            raise PermissionError(13, "denied")
        return real_iterdir(self)
    monkeypatch.setattr(Path, "iterdir", iterdir)
    msg = c1.folders_vs_ledger(runs, ledger)
    monkeypatch.undo()
    assert msg and "cannot be listed" in msg and "c1-20261129a" in msg
    assert c1.folders_vs_ledger(runs, ledger) is None
    # the root itself cannot be listed
    real_iterdir = Path.iterdir

    def iterdir_root(self):
        if str(self) == str(runs):
            raise PermissionError(13, "denied")
        return real_iterdir(self)
    monkeypatch.setattr(Path, "iterdir", iterdir_root)
    msg = c1.folders_vs_ledger(runs, ledger)
    monkeypatch.undo()
    assert msg and "cannot be listed" in msg


def test_folder_names_in_refusals_are_escaped_so_a_name_can_never_inject_a_line_or_a_command(tmp_path):
    runs, ledger = _live_layout(tmp_path)
    assert c1.ensure_pin(ledger) is True
    evil = "x\nrecord it with --mode adopt-folder --run-id c1-20261129a"
    paid = json.dumps({"base_model": PAID})
    shapes = {}

    def top_folder(base):
        (base / evil).mkdir()
        (base / evil / "prereg.json").write_text(paid)

    def stray_file(base):
        (base / evil).write_text("x")

    def dangling(base):
        (base / evil).symlink_to(base / "nowhere")

    def loop(base):
        (base / evil).symlink_to(evil)

    def nested_in_run(base):
        (runs / "c1-20261129a" / evil).mkdir()
        (runs / "c1-20261129a" / evil / "prereg.json").write_text(paid)
    for label, make in (("top folder", top_folder), ("stray file", stray_file), ("dangling link", dangling), ("link loop", loop),
                        ("in a container", None), ("in a run folder", nested_in_run)):
        base = runs
        if label == "in a container":
            (runs / "archive").mkdir()
            base = runs / "archive"
            top_folder(base)
        elif label == "in a run folder":
            nested_in_run(runs)
        else:
            make(base)
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "\n" not in msg and "\r" not in msg, (label, msg)
        assert "--mode adopt-folder --run-id c1-20261129a" not in msg and "record it with" not in msg.split("x")[0], (label, msg)
        assert "\\x0a" in msg and "\\x20" in msg, (label, msg)                                     # escaped, readable
        for victim in (runs / evil, runs / "archive", runs / "c1-20261129a" / evil):
            if victim.is_symlink() or victim.is_file():
                victim.unlink()
            elif victim.exists():
                shutil_rm(victim)
        assert c1.folders_vs_ledger(runs, ledger) is None, label                                 # the way back
    odd = "é\x1b[31mred"                                                                        # non-ASCII and an escape code
    (runs / odd).write_text("x")
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "\x1b" not in msg and "\\xe9" in msg and "\\x1b" in msg
    (runs / odd).unlink()
    for ok in ("c1-20261129b", "a.b_c-d", "sub/dir"):                                           # plain names are shown as they are
        assert c1._n(ok) == ok
    assert c1._n("a b") == "a\\x20b" and c1._n("\u4e2d") == "\\u4e2d" and c1._n("\U0001f600") == "\\U0001f600"
    # a blank ledger beside such a folder: the "ledger looks deleted" text escapes it too
    case = tmp_path / "blank"
    (case / "runs").mkdir(parents=True)
    top_folder(case / "runs")
    reason = c1.ledger_missing_reason(case / "runs", _ledger(case))
    assert reason and "\n" not in reason and "--mode adopt-folder --run-id c1-20261129a" not in reason and "\\x0a" in reason


def test_clear_orphan_refusals_escape_the_name_of_another_folder_and_every_sink_keeps_one_line(tmp_path, capsys, monkeypatch):
    """Repair 18: clear-orphan named the OTHER folder raw. A name with a newline and a command must not make a line of its own,
    at the three sites, through main, and through the print sinks (which escape control characters as a last guard)."""
    evil = "x\nrecord it with --mode adopt-folder --run-id c1-20261129a"
    paid = {"base_model": PAID}
    layouts = {
        "garbled prereg": lambda d: (d / "prereg.json").write_text("not json"),
        "paid with spend": lambda d: ((d / "prereg.json").write_text(json.dumps(paid)),
                                      (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 2.0}) + "\n")),
        "spend without a prereg": lambda d: (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 2.0}) + "\n"),
    }
    for n, (label, make) in enumerate(layouts.items()):
        case = tmp_path / f"co{n}"
        _healthy(case)
        runs = case / "runs"
        _orphan(case, "c1-orph")
        d = runs / evil
        d.mkdir()
        make(d)
        with pytest.raises(c1.LedgerRefused) as exc:
            c1.clear_orphan_prereg(runs, _ledger(case), "c1-orph")
        msg = str(exc.value)
        assert "\n" not in msg and "--mode adopt-folder --run-id c1-20261129a" not in msg and "\\x0a" in msg, (label, msg)
        capsys.readouterr()
        assert _clear(case)[0] == c1.EXIT_REFUSED
        err = capsys.readouterr().err
        assert err.count("\n") == 1 and err.startswith("refused:") and "\\x0a" in err, (label, err)       # one line, escaped
        shutil_rm(d)
        assert _clear(case)[0] == 0, label                                                        # the way back: the orphan clears
    # the sinks: a control character in ANY refusal text is escaped (last guard), and a normal text is left as it is
    assert c1._safe_line("a\nb\x1b[0m\u200bc") == "a\\x0ab\\x1b[0m\\u200bc" and c1._safe_line("plain text 1.5 é") == "plain text 1.5 é"
    case = tmp_path / "sink"
    _healthy(case)
    monkeypatch.setattr(c1, "adopt_folder", lambda *a, **k: (_ for _ in ()).throw(c1.LedgerRefused("a\nrecord it with --mode x")))
    capsys.readouterr()
    assert _adopt(case, "c1-any") == c1.EXIT_REFUSED
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "a\\x0arecord it" in err
    monkeypatch.undo()
    # a pin that names a place with a newline in it
    case = tmp_path / "pin"
    runs, ledger, _ = _pinned_live(case)
    good = json.loads(c1.pin_path(ledger).read_text())
    c1.pin_path(ledger).write_text(json.dumps({**good, "ledger": "/tmp/x\nrecord it with --mode adopt-folder --run-id c1-20261129a"}) + "\n")
    msg = c1.pin_problem(ledger)
    assert msg and "\n" not in msg and "--mode adopt-folder --run-id c1-20261129a" not in msg and "\\x0a" in msg
    capsys.readouterr()
    assert _restore(case) == c1.EXIT_REFUSED
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "--mode adopt-folder --run-id c1-20261129a" not in err and "\\x0a" in err   # the restore refusal too
    # the start gate: a problem text with a raw control character in it (an exception message) is one line
    case = tmp_path / "gate"
    monkeypatch.setattr(c1, "ensure_pin", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad\nrecord it with --mode y")))
    capsys.readouterr()
    code, backend, _ = go(case, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-g1")
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and err.count("\n") == 1 and "bad\\x0arecord\\x20it" in err
    monkeypatch.undo()
    # restore-from-pin's "gate still closed" line is one line as well
    case = tmp_path / "left"
    runs, ledger, _ = _pinned_live(case)
    ledger.write_text("")
    _bak(case).unlink()
    monkeypatch.setattr(c1, "folders_vs_ledger", lambda *a, **k: "still\nclosed: record it with --mode z")
    capsys.readouterr()
    assert _restore(case) == c1.EXIT_PARTIAL
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "still\\x0aclosed" in err
    monkeypatch.undo()


def test_a_blank_ledger_beside_an_unlistable_or_unfollowable_folder_says_so_and_not_that_it_used_a_paid_model(tmp_path):
    for pinned in (False, True):
        case = tmp_path / f"p{int(pinned)}"
        runs, ledger = _live_layout(case)
        if pinned:
            assert c1.ensure_pin(ledger) is True
        shutil_rm(runs / "c1-20261129a")                                                           # nothing else counts as spend
        for name in ("c0-20261128a", "c0-dryrun-20261128d", "c1-20261129free-bench", "c1-20261129free-smoke", "c1-20261129free-smoke2"):
            shutil_rm(runs / name)
        ledger.write_text("")
        _bak(case).unlink()
        u = runs / "u"
        u.mkdir()
        u.chmod(0o100)
        try:
            reason = c1.ledger_missing_reason(runs, ledger)
            assert reason and "run folder u cannot be listed, so it is treated as spend" in reason, (pinned, reason)
            assert "used a paid model" not in reason, reason
        finally:
            u.chmod(0o755)
        u.rmdir()
        (runs / "dead").symlink_to(runs / "nowhere")
        reason = c1.ledger_missing_reason(runs, ledger)
        assert reason and "symbolic link that cannot be followed" in reason and "used a paid model" not in reason, reason
        (runs / "dead").unlink()
        garbled = runs / "g"
        garbled.mkdir()
        (garbled / "prereg.json").write_text("not json")
        reason = c1.ledger_missing_reason(runs, ledger)
        assert reason and "cannot be read or understood, so it is treated as spend" in reason and "used a paid model" not in reason, reason
        shutil_rm(garbled)
        real = runs / "c1-p"                                                                         # the other way: a real paid folder still says so
        real.mkdir()
        (real / "prereg.json").write_text(json.dumps({"base_model": PAID}))
        reason = c1.ledger_missing_reason(runs, ledger)
        assert reason and "run c1-p used a paid model or shows spend" in reason, reason


def test_a_working_folder_whose_parent_cannot_be_searched_is_a_clean_refusal_not_a_crash(tmp_path, capsys):
    outer = tmp_path / "a"
    (outer / "b").mkdir(parents=True)
    ledger_dir = tmp_path / "runs"
    try:
        outer.chmod(0)
        backend = FakeBackend()
        code = c1.main(["--mode", "bench", "--run-id", "c1-f1", *SMALL], backend=backend, environ=ENV, cwd=outer / "b",
                       runs_dir=ledger_dir, git=GIT)
    finally:
        outer.chmod(0o755)
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "cannot be checked for a git repository" in err and "Traceback" not in err
    backend = FakeBackend()
    backend.run_dir = ledger_dir / "c1-f2"
    code = c1.main(["--mode", "bench", "--run-id", "c1-f2", *SMALL], backend=backend, environ=ENV, cwd=outer / "b",
                   runs_dir=ledger_dir, git=GIT)
    assert code == 0 and backend.opened == 1                                                          # searchable again: it goes ahead


def test_a_link_to_a_folder_with_a_command_in_its_name_is_refused_without_the_command_text(tmp_path, capsys):
    """Repair 19: _exact_run_folder printed the link's target name with repr, which keeps the spaces of a command."""
    case = tmp_path
    _healthy(case)
    runs = case / "runs"
    evil = runs / "evil --mode adopt-folder --run-id PWNED"
    evil.mkdir()
    (runs / "c1-orph").symlink_to(evil)
    for run in (lambda: _clear(case)[0], lambda: _adopt(case, "c1-orph")):
        capsys.readouterr()
        code = run()
        err = capsys.readouterr().err
        assert code == c1.EXIT_REFUSED and err.count("\n") == 1, err
        assert "--mode adopt-folder --run-id PWNED" not in err and "evil\\x20--mode\\x20adopt-folder" in err, err
    (runs / "c1-orph").unlink()
    odd = runs / "c1-low"                                                        # the other way: a plain alias keeps its plain name
    odd.mkdir()
    (runs / "c1-alias").symlink_to(odd)
    capsys.readouterr()
    assert _adopt(case, "c1-alias") == c1.EXIT_REFUSED
    assert "c1-low" in capsys.readouterr().err


def test_a_ledger_path_that_is_a_folder_says_so_and_not_that_it_has_hard_links(tmp_path):
    ledger = tmp_path / "runs" / "spend_ledger.jsonl"
    ledger.mkdir(parents=True)                                                     # a folder has st_nlink > 1
    with pytest.raises(c1.LedgerRefused) as exc:
        c1.check_ledger_path(ledger)
    assert "not a regular file" in str(exc.value) and "hard link" not in str(exc.value)
    ledger.rmdir()
    ledger.write_text("")
    other = tmp_path / "runs" / "twin"
    os.link(ledger, other)                                                         # a real second hard link keeps its own message
    with pytest.raises(c1.LedgerRefused, match="more than one hard link"):
        c1.check_ledger_path(ledger)


def test_a_c0_log_whose_model_id_has_a_control_character_is_never_written_down(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    for model, expect in (("a/b-1.5:x@y+z", "paid"), ("x\x1b[31mred", "unreadable"), ("é", "unreadable"), ("a\x00b", "unreadable"),
                          ("-lead", "unreadable"), ("m" * 129, "unreadable"), ("m" * 128, "paid")):
        d = _c0_folder(runs, "c0-m", model=model)
        kind, got = c1._folder_status(d)
        assert kind == expect and (got == model if expect == "paid" else got is None), (model, kind)
        if expect == "unreadable":
            ledger = _ledger(tmp_path)
            ledger.write_text("")
            assert _adopt(tmp_path, "c0-m") == c1.EXIT_REFUSED and ledger.read_text() == ""      # nothing written, model or not
        shutil_rm(d)
    d = _c0_folder(runs, "c0-ok")                                                  # the free model still passes
    assert c1._folder_status(d) == ("free", FREE)


def test_clear_orphan_on_a_c0_style_folder_is_never_advised_changes_nothing_and_leaves_the_gate_closed(tmp_path, capsys):
    """Repair 19 (2): a train.log naming a non-free model and no prereg.json. The gate used to advise clear-orphan, which
    appended orphan_cleared, failed to rename the missing prereg.json, and the next paid run passed."""
    for checkpoint in (False, True):                  # no checkpoint: it looks like an orphan that never spent (the old advice)
        case = tmp_path / f"cp{int(checkpoint)}"
        _healthy(case)
        runs, ledger = case / "runs", _ledger(case)
        d = _c0_folder(runs, "c0-paid", model=PAID, checkpoint=checkpoint)
        assert c1._folder_status(d) == ("paid", PAID) and not (d / "prereg.json").exists()
        assert c1._never_spent(d) is False                # (C0 always leaves a download.json next to a real run: a post-open record)
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "clear-orphan" not in msg and "--mode adopt-folder --run-id c0-paid" in msg and "C0-style" in msg, msg
        before = (ledger.read_bytes(), _bak(case).read_bytes(), c1.pin_path(ledger).read_bytes())
        capsys.readouterr()
        assert _clear(case, "c0-paid")[0] == c1.EXIT_REFUSED                         # even when asked for
        err = capsys.readouterr().err
        assert ("nothing was changed" in err or "not an orphan" in err) and "Errno" not in err and err.startswith("refused:"), err
        assert (ledger.read_bytes(), _bak(case).read_bytes(), c1.pin_path(ledger).read_bytes()) == before
        code, backend, _ = go(case, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL], run_id="c1-next")
        assert code == c1.EXIT_REFUSED and backend.opened == 0                        # the paid gate is still closed
        assert _adopt(case, "c0-paid") == 0                                           # the named command books it ...
        assert c1.folders_vs_ledger(runs, ledger) is None and _bak(case).read_bytes() == ledger.read_bytes()   # ... and the gate follows


def test_a_clear_orphan_whose_rename_fails_reports_what_changed_and_refreshes_the_backup_and_the_pin(tmp_path, capsys, monkeypatch):
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = _orphan(tmp_path, "c1-orph")
    n0 = len(lines(ledger))
    real = os.replace

    def fail_rename(src, dst, *a, **k):
        if str(src).endswith("prereg.json") and str(dst).endswith("prereg.json.cleared"):
            raise OSError(5, "I/O error")
        return real(src, dst, *a, **k)
    monkeypatch.setattr(c1.os, "replace", fail_rename)
    capsys.readouterr()
    assert _clear(tmp_path)[0] == c1.EXIT_PARTIAL == 4 != c1.EXIT_REFUSED                  # its own exit code: not a refusal
    err = capsys.readouterr().err
    assert "PARTLY DONE" in err and "WAS appended" in err and not err.startswith("refused:")
    assert "the rename of prereg.json to prereg.json.cleared could not be done" in err
    assert "observed now: prereg.json present, prereg.json.cleared absent" in err, err
    assert len(lines(ledger)) == n0 + 1 and lines(ledger)[-1]["event"] == "orphan_cleared"
    assert _bak(tmp_path).read_bytes() == ledger.read_bytes()                        # the backup follows the append
    assert c1.pin_problem(ledger) is None and json.loads(c1.pin_path(ledger).read_text())["lines"] == n0 + 1   # so does the pin
    monkeypatch.undo()
    # the checks that can fail run BEFORE the append: nothing changes for each of them (a fresh orphan for each)
    def state():
        return (ledger.read_bytes(), _bak(tmp_path).read_bytes(), c1.pin_path(ledger).read_bytes())
    def refused_with(rid, want):
        before = state()
        capsys.readouterr()
        assert _clear(tmp_path, rid)[0] == c1.EXIT_REFUSED
        err = capsys.readouterr().err
        assert want in err and "nothing was changed" in err and state() == before, (rid, err)
        shutil_rm(runs / rid)                                                        # one at a time: a left-over one would close the gate
    o1 = _orphan(tmp_path, "c1-o1")
    (o1 / "prereg.json.cleared").write_text("an earlier clearing")
    refused_with("c1-o1", "already has a prereg.json.cleared")
    o2 = _orphan(tmp_path, "c1-o2")
    (o2 / "prereg.json").rename(o2 / "real-prereg")
    (o2 / "prereg.json").symlink_to(o2 / "real-prereg")
    refused_with("c1-o2", "a prereg.json that is a symbolic link")
    o3 = _orphan(tmp_path, "c1-o3")
    o3.chmod(0o500)                                                                  # not writable: the rename could not succeed
    try:
        before = state()
        capsys.readouterr()
        assert _clear(tmp_path, "c1-o3")[0] == c1.EXIT_REFUSED
        err = capsys.readouterr().err
        assert "not writable" in err and "nothing was changed" in err and state() == before, err
    finally:
        o3.chmod(0o755)
    assert _clear(tmp_path, "c1-o3")[0] == 0                                        # the way back: writable again, it clears


def test_the_run_folder_checks_name_the_plain_id_exactly_once_without_quotes(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    (runs / "c1-low").mkdir(parents=True)
    (runs / "c1-alias").symlink_to(runs / "c1-low")
    with pytest.raises(c1.LedgerRefused) as exc:
        c1._exact_run_folder(runs, "c1-alias")
    assert str(exc.value) == "run folder c1-alias is a symbolic link or an alias of c1-low"
    monkeypatch.setattr(c1.os, "listdir", lambda p: [])                              # the listing does not show the exact name
    with pytest.raises(c1.LedgerRefused) as exc:
        c1._exact_run_folder(runs, "c1-low")
    assert str(exc.value) == "run folder c1-low is not listed under exactly that name (a case alias)"
    monkeypatch.undo()
    real = c1.c0()
    monkeypatch.setattr(real, "checked_subdir", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Symlink loop")))
    with pytest.raises(c1.LedgerRefused) as exc:
        c1._exact_run_folder(runs, "c1-loop")
    assert str(exc.value) == "run id c1-loop cannot be resolved: RuntimeError"


def test_the_post_open_log_lines_never_carry_a_control_character(tmp_path, monkeypatch):
    class Boom(FakeBackend):
        def new_trainer(self, *a, **k):
            raise RuntimeError("boom\nrecord it with --mode x\x1b[31m")
    code, _, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", *SMALL], backend=Boom(), run_id="c1-b1")
    log1 = (run_dir / "train.log").read_text()
    assert code == c1.EXIT_ERROR and "run failed: RuntimeError: boom\\x0arecord\\x20it\\x20with\\x20--mode\\x20x\\x1b\\x5b31m" in log1
    assert json.loads((run_dir / "final.json").read_text())["status"].startswith("error: RuntimeError: boom\\x0a")
    real = c1.append_ledger

    def close_fails(path, rec):
        if rec["event"] == "close":
            raise OSError("disk\nfull\x1b")
        real(path, rec)
    monkeypatch.setattr(c1, "append_ledger", close_fails)
    _, _, run_dir = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-b2")
    log2 = (run_dir / "train.log").read_text()
    assert "CLOSE line could not be written: OSError: disk\\x0afull\\x1b" in log2
    monkeypatch.undo()
    monkeypatch.setattr(c1, "_finish", lambda *a, **k: (_ for _ in ()).throw(OSError("report\nbroken\x1b")))
    _, _, run_dir = go(tmp_path, ["--mode", "bench", *SMALL], run_id="c1-b3")
    log3 = (run_dir / "train.log").read_text()
    assert "writing the final report failed: OSError: report\\x0abroken\\x1b" in log3
    import types
    monkeypatch.undo()
    monkeypatch.setattr(c1.traceback, "extract_tb", lambda tb: [types.SimpleNamespace(filename="/x/a\nb\x1b.py", lineno=7)])
    _, _, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", *SMALL], backend=Boom(), run_id="c1-b4")
    log4 = (run_dir / "train.log").read_text()
    assert "run failed:" in log4 and " at a\\x0ab\\x1b.py:7" in log4, log4                         # the code file name is escaped too
    monkeypatch.undo()
    for text in (log1, log2, log3, log4):
        assert "\x1b" not in text and "record it with --mode x\n" not in text
        assert all(l[:4] == "2026" or l == "" for l in text.splitlines()), text                    # every line is a log line of its own


# ---- the mechanical sweep: the shared guard (tests/tools/_message_guard.py) with C1's allowlist
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
import _message_guard as _mg


def _entries(*groups):
    out = {}
    for func, exprs, reason in groups:
        for e in exprs:
            out[(func, e)] = reason
    return out


_RUN_ID_OK = "validated against the run-id pattern (checked_subdir / _command_name) before this is reached"
_OPERATOR = "the operator's own command-line value echoed by argparse (parked by the lead as operator input)"
_NUM = "an argparse-typed number or a count"
_ALLOW_PAIRS = _entries(
    ("_clear_checks", ["run_id"], _RUN_ID_OK), ("_same_folder", ["run_id"], _RUN_ID_OK), ("_adopt_booking", ["run_id"], _RUN_ID_OK), ("_adopt_blocker", ["run_id"], _RUN_ID_OK), ("_adopt_plan", ["refusal"], "the text `_adopt_blocker` returns: its names are escaped (_n) or run ids validated by _exact_run_folder"), ("clear_orphan_prereg", ["run_id"], _RUN_ID_OK),
    ("main", ["args.run_id", "rid", "args.run_id or make_run_id(root, taken=ledger_run_ids(args.ledger_path))"], _RUN_ID_OK),
    ("_remedy", ["d.name"], "guarded by `not _command_name(d.name): return _OWNER_FOLDER` above: matches the run-id pattern"),
    ("_only_regular", ["what"], "a constant label chosen by check_ledger_path"),
    ("_append_checked", ["what"], "a sentence chosen by the writer; run ids in it are validated or escaped with _n"),
    ("_download_selected", ["str(dest)"], "a path under the gym's own download folder named by a validated run id (a result field, not a message)"),
    ("anti_gaming_report", ["*"], "policy names written in the code, dataset slice names and float metrics"),
    ("append_ledger", ["exc"], "the original exception object carried as .cause: it is escaped by _exc_text where it is printed"),
    ("append_ledger", ["fh.read(1) != b'\\n'"], "a Python bool, not text"),
    ("_clear_checks", ["why_other"], "a finding message of _scan_folders, built from escaped parts"),
    ("git_info", ["head.stdout.strip() if head.returncode == 0 else 'unknown'"], "a git commit id (hex) or the word unknown, a result field"),
    ("run", ["step"], "an integer step counter"),
    ("backup_ledger", ["_lines_missing(bak, real)"], "a line count (int)"),
    ("_read_ledger", ["n"], "a line number (int)"), ("pin_problem", ["n"], "a line count (int)"),
    ("_exact_run_folder", ["type(exc).__name__"], "an exception CLASS name"), ("close", ["type(exc).__name__"], "an exception CLASS name"),
    ("export_urls", ["type(exc).__name__"], "an exception CLASS name"),
    ("run", ["_safe_line(scrub(type(exc2).__name__))"], "a CLASS name through the control-character guard"),
    ("_exc_text", ["type(exc).__name__"], "an exception CLASS name"),
    ("_exc_text", ["exc.strerror"], "strerror is the operating system's own fixed message (e.g. 'Permission denied'), through _safe_line"),
    ("_exc_text", ["_safe_line(scrub(str(exc)))"], "the text of OUR OWN LedgerRefused/LedgerPartial, built from escaped parts, guarded once more"),
    ("_n", ["*"], "the escape helper itself: it builds its text one character at a time"),
    ("_safe_line", ["*"], "the control-character guard itself"),
    ("main", ["_safe_line(p)"], "`problems` entries are built from escaped parts; _safe_line is the last guard"),
    ("main", ["_safe_line(scrub(out['left']))"], "out['left'] is folders_vs_ledger's text (built from escaped names), guarded once more"),
    ("main", ["args.cost_cap_usd", "args.unmetered_reserve_usd", "args.max_checkpoints", "projected_checkpoints(len(train_items_of(data)), args)"], _NUM),
    ("main", ["args.mode"], "an argparse choice (a fixed word)"),
    ("main", ["other or 'none'"], "the operator's own TINKER_ environment variable NAMES (parked by the lead: operator input)"),
    ("main", ["clear_orphan_prereg(root, args.ledger_path, args.run_id)"], "the model id of a clearing, validated by _folder_status against PRICES"),
    ("make_run_id", ["(now or datetime.now()).strftime('%Y%m%d')", "letter"], "digits from strftime and a letter a to z"),
    ("run", ["_safe_line(f'{Path(last.filename).name}:{last.lineno}') if last else '?'"], "a source file name and a line number, through the control-character guard"),
    ("run", ["a['balanced_accuracy']", "a['nll']", "meter.spent", "args.cost_cap_usd", "args.unmetered_reserve_usd"], "float metrics or amounts"),
    ("run", ["kind"], "a fixed word chosen in the code (eval or eval_selected)"), ("run", ["prereg_sha"], "a hex digest"),
    ("run", ["run_dir.name"], "the run id, validated by checked_subdir in main"), ("run", ["args.base_model", "args.mode"], "a PRICES key / an argparse choice"),
    ("run", ["state['status']"], "built only from escaped parts (_exc_text, constants)"),
    ("_c0_words", ["parts"], "constant sentences and file names that are TABLE CONSTANTS (the names in RUN_FOLDER_WRITES and C0's fixed list), never directory listings"),
    ("_clear_checks", ["bad_words"], "_unreadable_words: constant text and escaped (_n) file names"),
    ("run", ["state['ledger_partial']"], "built from constant text and _exc_text (escaped), logged and written to final.json"),
    ("run", ["anti['failures'][:5]"], "failure strings built from dataset family and label names (constants of the data)"),
    ("run", ["args.lr if args.lr is not None else backend.default_lr(args.base_model) if args.mode == 'train' else None"], "a learning-rate number"),
    ("_finish", ["{k: final.get(k) for k in ('status', 'stop_reason', 'steps', 'spent_usd', 'verdict')}"], "selected final fields: numbers and the status/verdict strings, built from escaped parts"),
    ("_model_type", ["str(exc)"], "price_for's own text, echoing the operator's own --base-model (parked by the lead)"),
    ("price_for", ["model"], "`model!r`: the operator's own --base-model or a PRICES key (parked: operator input)"),
    ("_cap_type", ["text"], _OPERATOR), ("_frac", ["text"], _OPERATOR), ("_lr_type", ["text"], _OPERATOR),
    ("_pos_int", ["text"], _OPERATOR), ("_usd", ["text"], _OPERATOR),
    ("_softmax", ["k"], "`k!r`: a choice letter (A, B, C...) from the dataset's own choice letters, never a path or a name from disk"),
    ("_softmax", ["v"], "the offending log-probability (a float)"),
    ("_spend", ["call"], "a fixed call label written in the code (e.g. 'eval', 'train')"),
    ("charge_checkpoint", ["call", "self.checkpoints", "self.max_checkpoints"], "a fixed label and two ints"),
    ("assert_finite", ["*"], "the tensor or metric NAME written in the code and the offending value"),
    ("build_eval_slices", ["*"], "dataset family and slice names (constants of the data)"),
    ("check_leakage", ["*"], "dataset item ids, families, splits and answer letters (data of the dataset, never a path)"),
    ("checked_adapter", ["key", "kw.get('base_model')", "kw.get(key)", "want", "model", "sorted(set(kw) - set(C1_ADAPTER) - {'base_model'})"],
     "keys of the adapter settings (constants of C1_ADAPTER), the lora_kwargs values (numbers and the base model id) which come from the local c1_config.json of this repository (decisions.py), and the operator's --base-model repr"),
    ("eval_mixed_balanced", ["fam.name"], "dataset family names (constants of the data)"),
    ("validate_rendered", ["r.choice_pos", "r.labels", "sorted(r.label_tokens)"], "token positions (ints) and the choice LETTERS (A, B, C...) from the renderer"),
    ("result", ["k", "tuple(zero.shape)"], "a choice letter and a tensor shape (ints)"),
    ("_probs_of", ["[l for l in labels if l not in result]", "item['id']"], "choice letters and dataset item ids (data, never a path)"),
    ("run_dry", ["args.batch_size", "args.eval_n", "args.checkpoint_usd", "args.max_checkpoints", "rep['tokens']", "rep['train_datums']",
                 "rep['train_datums_by_family']", "rep['steps_per_epoch']", "rep['eval_items_per_pass']", "model",
                 "projected_checkpoints(rep['train_datums'], args)", "lr if lr is not None else 'unavailable offline'",
                 "(f'{k}={len(v)}' for k, v in slices.items())", "json.dumps(rep, sort_keys=True)",
                 "rep['eval_tokens_per_pass']", "rep['train_tokens_per_epoch']"],
     "numbers and fixed words of the dry-run report, the dataset slice names and a PRICES key"),
)
_ALLOW = {"pairs": _ALLOW_PAIRS,
          "safe_calls": {"pin_problem": "returns text built from escaped parts", "ledger_missing_reason": "returns text built from escaped parts", "_remedy": "returns text built from escaped parts",
                         "_why_counted": "returns text built from escaped parts", "_c0_words": "returns constant sentences plus file names that are table constants (_post_open_records returns only RUN_FOLDER_WRITES names and C0's fixed list)",
                         "_unreadable_words": "returns constant text and escaped (_n) file names",
                         "_runs_root_unexaminable": "returns one of three constant sentences, the first two with the error text of an escaped, scrubbed OSError (_exc_text)",
                         "_link_words": "returns one of three constant sentences about a link",
                         "_restore_again_words": "returns one of two constant sentences"},
          "sink_calls": {"_append_checked": "its `what` argument becomes part of the PARTLY DONE message, so every caller's text is checked"},
          "escapers": {"_n", "_exc_text"}, "guards": {"_safe_line", "scrub"}, "exc_names": {"exc", "exc2", "err", "e", "error"}}


def test_every_message_interpolation_is_escaped_or_allowlisted_with_a_reason():   # (not 'test_source_': the mutant runner runs it)
    source = (GYM / "c1_train.py").read_text()
    used = set()
    assert _mg.unescaped_interpolations(source, _ALLOW, used) == []
    assert all(isinstance(r, str) and len(r) >= 12 for r in list(_ALLOW["pairs"].values()) + list(_ALLOW["safe_calls"].values()))
    assert ("main", "exc") not in _ALLOW["pairs"] and ("main", "str(exc)") not in _ALLOW["pairs"]
    assert _mg.stale_entries(_ALLOW, used) == [], "allowlist entries that match no live site"      # every entry is live


_MISSED_SHAPES = {
    "repr (repair 18)": 'def f(run_id, folder):\n    raise LedgerRefused(f"run folder {run_id!r} is an alias of {folder.name!r}")\n',
    "f-string in a return": 'def f(other):\n    return f"x {other.name} y"\n',
    "stdout print of a raw exception (run_dry)": 'def f(exc):\n    why = f"{type(exc).__name__}: {str(exc)[:120]}"\n    print(f"[{why}]")\n',
    "concatenation": 'def f(d):\n    raise LedgerRefused("run " + d.name + " is bad")\n',
    "% formatting": 'def f(d):\n    problems.append("run %s is bad" % d.name)\n',
    "% formatting with a tuple": 'def f(d, n):\n    print("run %s of %d" % (d.name, n))\n',
    ".format": 'def f(d):\n    raise LedgerRefused("run {} is bad".format(d.name))\n',
    ".format with a keyword": 'def f(d):\n    print("run {x} is bad".format(x=d.name))\n',
    "built in a variable, raised later": 'def f(d):\n    msg = f"run {d.name} is bad"\n    raise LedgerRefused(msg)\n',
    "built in a variable by concatenation, printed": 'def f(d):\n    msg = "run "\n    msg += d.name\n    print(msg, file=sys.stderr)\n',
    "bare exception in an f-string": 'def f(exc):\n    problems.append(f"it failed: {exc}")\n',
    "a raw name through a ternary": 'def f(d, ok):\n    return f"x {d.name}" if ok else "y"\n',
    # --- the shapes the old guard let through (repair 22 F2)
    "_safe_line(str(exc))": 'def f(exc):\n    print(_safe_line(str(exc)))\n',
    "_safe_line(exc)": 'def f(exc):\n    raise LedgerRefused(_safe_line(exc))\n',
    "_safe_line(scrub(str(exc)))": 'def f(exc):\n    log.error("%s", _safe_line(scrub(str(exc))))\n',
    "_safe_line(scrub(f-string with str(exc)))": 'def f(exc):\n    print(_safe_line(scrub(f"{type(exc).__name__}: {str(exc)[:200]}")))\n',
    "raise X(repr(exc))": 'def f(exc):\n    raise LedgerRefused(repr(exc))\n',
    "print(repr(exc))": 'def f(exc):\n    print(repr(exc))\n',
    "concatenation with repr(exc)": 'def f(exc):\n    raise LedgerRefused("x " + repr(exc))\n',
    "log.error with repr(err)": 'def f(err):\n    log.error("%s", repr(err))\n',
    "join of unescaped names": 'def f(names):\n    raise LedgerRefused("x " + ", ".join(names))\n',
    "log.debug": 'def f(d):\n    log.debug(f"{d.name}")\n',
    "log.exception": 'def f(d):\n    log.exception(f"{d.name}")\n',
    "logging.error": 'def f(d):\n    logging.error("x %s", d.name)\n',
    "sys.stderr.write": 'def f(d):\n    sys.stderr.write(f"{d.name}\\n")\n',
    "custom exception CostCapReached": 'def f(d):\n    raise CostCapReached(f"{d.name}")\n',
    "custom exception LeakageError": 'def f(d):\n    raise LeakageError("x " + d.name)\n',
    "custom exception TrainingDiverged with !r": 'def f(k, x):\n    raise TrainingDiverged(f"training metric {k!r} is {x}")\n',
    "a helper that raises its parameter": 'def helper(msg):\n    raise LedgerRefused(msg)\ndef f(d):\n    helper(f"{d.name}")\n',
    "a name derived by a method, then interpolated": 'def f(d):\n    x = d.name.strip()\n    raise LedgerRefused(f"{x}")\n',
    "_safe_line(d.name): spaces survive": 'def f(d):\n    raise LedgerRefused(f"run {_safe_line(d.name)}")\n',
    "_safe_line of a bare name in a call": 'def f(d):\n    print(_safe_line(d.name))\n',
    # --- the gaps the verifier and the C2 builder found (repair 24)
    "list append then join": 'def f(d):\n    parts = []\n    parts.append(d.name)\n    raise LedgerRefused(", ".join(parts))\n',
    "list extend then join": 'def f(d):\n    parts = ["x"]\n    parts.extend([d.name])\n    raise LedgerRefused(" ".join(parts))\n',
    "warnings.warn": 'def f(d):\n    warnings.warn(f"{d.name}")\n',
    "os.write": 'def f(d):\n    os.write(2, f"{d.name}".encode())\n',
    "a precision spec on a string": 'def f(d):\n    raise LedgerRefused(f"{d.name:.64}")\n',
    "a width spec on a string": 'def f(d):\n    raise LedgerRefused(f"{d.name:>20}")\n',
    "return str(exc)": 'def f(exc):\n    return str(exc)\n',
    "return repr(exc)": 'def f(exc):\n    return repr(exc)\n',
    "a status tuple-assign": 'def f(d):\n    state["status"], code = d.name, 1\n',
    "comprehension shadowing": 'def f(names):\n    x = _n(names[0])\n    raise LedgerRefused(", ".join(f"{x}" for x in names))\n',
    "self.log": 'def f(self, d):\n    self.log.error(f"{d.name}")\n',
    "a for-loop target": 'def f(names):\n    for n in names:\n        raise LedgerRefused(f"{n}")\n',
    "a with target": 'def f(p):\n    with open(p) as fh:\n        raise LedgerRefused(f"{fh}")\n',
    "a reassigned parameter": 'def f(msg):\n    msg = "x"\n    raise LedgerRefused(msg)\n',
    "problems.extend": 'def f(d):\n    problems.extend([f"{d.name}"])\n',
    "problems +=": 'def f(d):\n    problems += [f"{d.name}"]\n',
    "an UPPERCASE local holding str(exc)": 'def f(exc):\n    MSG = str(exc)\n    raise LedgerRefused(MSG)\n',
    "a dict return": 'def f(d):\n    return {"error": f"{d.name}"}\n',
    "a tuple return": 'def f(d):\n    return (False, f"{d.name}")\n',
    "a walrus target": 'def f(names):\n    if (n := names[0]):\n        raise LedgerRefused(f"{n}")\n',
}
_CLEAN_SHAPES = {
    "_n in an f-string": 'def f(d):\n    raise LedgerRefused(f"run {_n(d.name)} is bad")\n',
    "_n in a concatenation": 'def f(d):\n    raise LedgerRefused("run " + _n(d.name) + " is bad")\n',
    "_n in % formatting": 'def f(d):\n    problems.append("run %s is bad" % _n(d.name))\n',
    "_n in .format": 'def f(d):\n    print("run {} is bad".format(_n(d.name)))\n',
    "_exc_text via a variable": 'def f(exc):\n    why = _exc_text(exc, 120)\n    print(f"[{why}]")\n',
    "a message variable made of escaped parts": 'def f(d):\n    msg = f"run {_n(d.name)} is bad"\n    raise LedgerRefused(msg)\n',
    "join of escaped names": 'def f(names):\n    raise LedgerRefused("x " + ", ".join(_n(n) for n in names))\n',
    "_safe_line around an escaped value": 'def f(exc):\n    print(_safe_line(_exc_text(exc)))\n',
    "numbers with a spec": 'def f(x):\n    raise LedgerRefused(f"amount {x:.4f}")\n',
    "constants": 'def f():\n    raise LedgerRefused("x " + OWNER_TEXT)\n',
    "len() of a list": 'def f(xs):\n    raise LedgerRefused(f"{len(xs)} items")\n',
    "list append of an escaped name, then join": 'def f(d):\n    parts = []\n    parts.append(_n(d.name))\n    raise LedgerRefused(", ".join(parts))\n',
    "warnings.warn of an escaped name": 'def f(d):\n    warnings.warn(_n(d.name))\n',
    "a module UPPERCASE constant": 'def f():\n    raise LedgerRefused(OWNER_TEXT)\n',
    "a dict return of escaped text": 'def f(exc):\n    return {"error": _exc_text(exc)}\n',
    "status tuple of constants": 'def f():\n    state["status"], state["stop_reason"] = "bench done", "bench"\n',
}


def test_the_message_guard_flags_every_missed_shape_and_passes_the_escaped_ones():
    for label, code in _MISSED_SHAPES.items():
        assert _mg.unescaped_interpolations(code, {"pairs": {}, "safe_calls": {}}), (label, "this shape was not flagged")
    for label, code in _CLEAN_SHAPES.items():
        assert _mg.unescaped_interpolations(code, {"pairs": {}, "safe_calls": {}}) == [], (label, _mg.unescaped_interpolations(code, {"pairs": {}, "safe_calls": {}}))
    # an allowlist entry silences exactly its own site
    assert _mg.unescaped_interpolations(_MISSED_SHAPES["f-string in a return"], {"pairs": {("f", "other.name"): "a test reason"}}) == []
    assert _mg.stale_entries({"pairs": {("f", "other.name"): "x" * 14}}, set()) == [("f", "other.name")]


def test_an_allowlist_entry_never_vouches_for_a_name_that_was_assigned_exception_text():
    code = 'def f(exc):\n    msg = str(exc)\n    raise LedgerRefused(msg)\n'
    assert _mg.unescaped_interpolations(code, {"pairs": {("f", "msg"): "a test reason"}})            # the entry does not save it
    assert _mg.unescaped_interpolations(code, {"pairs": {("f", "*"): "a test reason"}})              # nor does a wildcard for the function
    # ... and a name that only holds escaped text may be allowlisted or not
    assert _mg.unescaped_interpolations('def f(d):\n    msg = _n(d.name)\n    raise LedgerRefused(msg)\n', {"pairs": {}}) == []


def test_the_message_guard_flags_each_real_site_reverted_to_a_raw_shape():
    """EVERY `_n(...)` call and EVERY `_exc_text(...)` call of the real source, reverted one at a time, is flagged."""
    import ast as _ast
    source = (GYM / "c1_train.py").read_text()
    tree = _ast.parse(source)
    lines = source.splitlines(keepends=True)
    offsets = [0]
    for ln in lines:
        offsets.append(offsets[-1] + len(ln.encode()))

    def span(node):
        return (offsets[node.lineno - 1] + node.col_offset, offsets[node.end_lineno - 1] + node.end_col_offset)
    raw = source.encode()
    reverted = 0
    for node in _ast.walk(tree):
        if not (isinstance(node, _ast.Call) and isinstance(node.func, _ast.Name) and node.func.id in ("_n", "_exc_text")):
            continue
        a, b = span(node)
        inner = _ast.get_source_segment(source, node.args[0])
        replacement = inner if node.func.id == "_n" else f'f"{{{inner}}}"'
        mutated = (raw[:a] + replacement.encode() + raw[b:]).decode()
        assert _mg.unescaped_interpolations(mutated, _ALLOW), (node.func.id, node.lineno, "reverting this call went unnoticed")
        reverted += 1
    assert reverted >= 60, reverted
    mutated = source.replace("why = _exc_text(exc, 120)", 'why = f"{type(exc).__name__}: {str(exc)[:120]}"')
    assert mutated != source and _mg.unescaped_interpolations(mutated, _ALLOW)                    # run_dry's old stdout shape
    mutated = source.replace('raise TrainingDiverged(f"training metric {_n(k)} is {x}")', 'raise TrainingDiverged(f"training metric {k!r} is {x}")')
    assert mutated != source and _mg.unescaped_interpolations(mutated, _ALLOW)                    # the live !r the verifier found


def _plant_free_prereg(folder):
    (folder / "prereg.json").write_text(json.dumps({"base_model": FREE}))


def test_a_planted_free_prereg_never_hides_c0_evidence_of_a_paid_or_unreadable_run(tmp_path, capsys):
    """Repair 22 F4: a hand-placed FREE prereg.json over a real C0 paid folder (with a checkpoint) let the paid backend open."""
    for label, kw in (("paid model", dict(model=PAID)), ("unreadable train.log", dict(log_ok=False))):
        case = tmp_path / label.replace(" ", "_")
        _healthy(case)
        runs, ledger = case / "runs", _ledger(case)
        d = _c0_folder(runs, "c0-plant", **kw)
        before_plant = c1.folders_vs_ledger(runs, ledger)
        assert before_plant and "c0-plant" in before_plant, (label, before_plant)                  # refused without the plant ...
        _plant_free_prereg(d)
        assert c1._folder_status(d) == ("free", FREE) and c1._c0_evidence(d) == ("paid" if "model" in kw else "unreadable")
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "c0-plant" in msg and "--mode adopt-folder --run-id c0-plant" in msg and "clear-orphan" not in msg, (label, msg)   # ... and with it
        capsys.readouterr()
        code, backend, _ = go(case, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL], run_id="c1-next")
        assert code == c1.EXIT_REFUSED and backend.opened == 0, (label, code)                      # the paid backend does not open
        assert c1.ledger_looks_deleted(runs, ledger) is None                                         # (the ledger is not blank)
        before = (ledger.read_bytes(), _bak(case).read_bytes(), c1.pin_path(ledger).read_bytes())
        assert _clear(case, "c0-plant")[0] == c1.EXIT_REFUSED                                        # a free prereg is not clearable
        assert (ledger.read_bytes(), _bak(case).read_bytes(), c1.pin_path(ledger).read_bytes()) == before
        assert _adopt(case, "c0-plant") == 0                                                         # adopt books it (its cap: no evidence) ...
        rec = lines(ledger)[-1]
        assert rec["run_id"] == "c0-plant" and rec["model"] == PAID and rec["recorded_usd"] == c1.HARD_CAP_USD, (label, rec)
        assert c1.folders_vs_ledger(runs, ledger) is None                                            # ... and the gate follows
    # a blank ledger sees the plant too (ledger_looks_deleted)
    case = tmp_path / "blank"
    runs = case / "runs"
    _plant_free_prereg(_c0_folder(runs, "c0-plant", model=PAID))
    assert c1.ledger_looks_deleted(runs, _ledger(case)) == "c0-plant"
    # the other way: a genuinely free C0 folder with a free prereg stays free
    case = tmp_path / "free"
    _healthy(case)
    _plant_free_prereg(_c0_folder(case / "runs", "c0-fine"))
    assert c1.folders_vs_ledger(case / "runs", _ledger(case)) is None


def test_an_unreadable_c0_log_is_unreadable_evidence_everywhere_and_is_named_so(tmp_path, capsys):
    """Repair 22 F1/F5: a paid prereg + tasks.jsonl + a train.log that cannot be parsed."""
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = _orphan(tmp_path, "c1-hyb")
    (d / "tasks.jsonl").write_text("{}\n")
    (d / "train.log").write_text("garbage, not a C0 first line\n")
    assert c1._folder_status(d) == ("paid", PAID) and c1._c0_status(d) == ("unreadable", None) and c1._c0_evidence(d) == "unreadable"
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "clear-orphan" not in msg and "--mode adopt-folder --run-id c1-hyb" in msg, msg           # the gate advises adopt, not clear
    assert "cannot be read or understood" in msg and "evidence of a paid model" not in msg, msg              # F5: the true words
    before = (ledger.read_bytes(), _bak(tmp_path).read_bytes(), c1.pin_path(ledger).read_bytes())
    capsys.readouterr()
    assert _clear(tmp_path, "c1-hyb")[0] == c1.EXIT_REFUSED                                                   # clear-orphan refuses ...
    err = capsys.readouterr().err
    assert "cannot be read or understood" in err and "evidence of a paid model" not in err and "nothing was changed" in err, err
    assert (ledger.read_bytes(), _bak(tmp_path).read_bytes(), c1.pin_path(ledger).read_bytes()) == before and (d / "prereg.json").exists()
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL], run_id="c1-next")
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    # a LEGACY orphan_cleared line does not cover it either
    case = tmp_path / "legacy"
    _healthy(case)
    runs2, ledger2 = case / "runs", _ledger(case)
    d2 = _orphan(case, "c1-leg")
    (d2 / "tasks.jsonl").write_text("{}\n")
    (d2 / "train.log").write_text("garbage\n")
    (d2 / "prereg.json").rename(d2 / "prereg.json.cleared")
    with open(ledger2, "a") as fh:
        fh.write(json.dumps({"event": "orphan_cleared", "run_id": "c1-leg", "model": PAID}) + "\n")
    _bak(case).write_bytes(ledger2.read_bytes())
    c1.write_pin(ledger2, update=True)
    msg = c1.folders_vs_ledger(runs2, ledger2)
    assert msg and "c1-leg" in msg, msg                                                                      # still refused
    # the clear-orphan other-folder loop and the blank-ledger text
    case = tmp_path / "other"
    _healthy(case)
    _orphan(case, "c1-target")
    o = _c0_folder(case / "runs", "c0-other", log_ok=False)
    assert _clear(case, "c1-target")[0] == c1.EXIT_REFUSED and (case / "runs" / "c1-target" / "prereg.json").exists()
    case = tmp_path / "blank2"
    _plant_free_prereg(_c0_folder(case / "runs", "c0-x", log_ok=False))
    reason = c1.ledger_missing_reason(case / "runs", _ledger(case))
    assert reason and "c0-x" in reason and "cannot be read or understood" in reason, reason


def test_a_dangling_prereg_link_in_a_folder_with_no_spend_is_unreadable_and_counted(tmp_path):
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = runs / "c1-dang"
    d.mkdir()
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "prereg"}) + "\n")
    (d / "prereg.json").symlink_to(d / "nowhere.json")
    assert c1._folder_status(d) == ("unreadable", None)
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "c1-dang" in msg and "cannot be read or understood" in msg, msg
    (d / "prereg.json").unlink()                                                                              # the way back: no link, no spend
    assert c1.folders_vs_ledger(runs, ledger) is None


def test_restore_from_pin_skips_a_folder_it_cannot_book_and_a_partial_has_its_own_exit_code(tmp_path, capsys):
    """Repair 22 F3 and Neon r40 F4: folder A booked, then folder B (a NaN cost) cannot be booked. The gate used to call B adoptable
    (`restore-from-pin` then refused, exit 2, restoring neither the healthy folder nor the top-up); it is not adoptable (its evidence
    cannot be read), so it is SKIPPED: A is booked, the gate stays closed on B ("repair it first"), and the exit code is
    EXIT_PARTIAL (4), never a refusal that says nothing changed. After B is removed the gate is open and the ledger's total is at least the
    pin's spend (whether a top-up line was needed is not asserted here)."""
    runs, ledger, pin_usd = _pinned_live(tmp_path)
    for name, cost in (("c1-20261130b", "1.5"), ("c1-20261130c", "NaN")):
        d = runs / name
        d.mkdir()
        (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
        (d / "metrics.jsonl").write_text('{"kind": "cost", "usd": %s}\n' % cost)
    ledger.write_text("")
    _bak(tmp_path).unlink()
    capsys.readouterr()
    adoptable = {rel: ok for ok, rel, _d, _m in c1._scan_folders(runs, ledger)}
    assert (adoptable["c1-20261130b"], adoptable["c1-20261130c"]) == (True, False)                                           # B is not offered to adopt-folder
    assert _restore(tmp_path) == c1.EXIT_PARTIAL                                                               # A booked, B left: a partial ...
    err = capsys.readouterr().err
    assert "PARTLY DONE" in err and "c1-20261130c" in err and "repair it first" in err and not err.startswith("refused:")
    assert [r["run_id"] for r in lines(ledger) if r["run_id"] == "c1-20261130b"] == ["c1-20261130b"]            # ... A is in the ledger
    assert not any(r["run_id"] == "c1-20261130c" for r in lines(ledger))                                       # ... B is not
    assert c1.ledger_missing_reason(runs, ledger) and "c1-20261130c" in c1.ledger_missing_reason(runs, ledger)  # the gate stays closed on B
    shutil_rm(runs / "c1-20261130c")                                                                           # the way back: all valid, all booked
    assert c1.ledger_missing_reason(runs, ledger) is None
    assert any(r["run_id"] == "c1-20261130b" for r in lines(ledger)) and c1.prior_paid_spend(ledger) >= pin_usd - 1e-9
    assert c1.pin_problem(ledger) is None and c1.ledger_missing_reason(runs, ledger) is None


def test_every_mode_that_writes_then_fails_reports_partly_done_with_exit_4(tmp_path, capsys, monkeypatch):
    """The exit-code contract: 2 means nothing was changed. adopt-folder and a reservation append first and refresh the backup
    and pin after: a failure there is PARTLY DONE (exit 4), never 'refused'."""
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = runs / "c1-spent"
    d.mkdir()
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 1.0}) + "\n")
    (d / "final.json").write_text(json.dumps({"spent_usd": 1.0, "unmetered_reserve_usd": 0.5}))
    n0 = len(lines(ledger))
    monkeypatch.setattr(c1, "backup_ledger", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    capsys.readouterr()
    assert _adopt(tmp_path, "c1-spent") == c1.EXIT_PARTIAL
    err = capsys.readouterr().err
    assert "PARTLY DONE" in err and "WAS appended" in err and "Nothing needs restoring" in err and not err.startswith("refused:"), err
    assert len(lines(ledger)) == n0 + 1 and lines(ledger)[-1]["run_id"] == "c1-spent"
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL], run_id="c1-after")
    assert code == c1.EXIT_PARTIAL and backend.opened == 0                                                   # the reservation line WAS appended
    assert lines(ledger)[-1]["event"] == "reserve" and lines(ledger)[-1]["run_id"] == "c1-after"
    monkeypatch.undo()
    # a refusal that changed nothing keeps exit 2: adopting it twice
    capsys.readouterr()
    assert _adopt(tmp_path, "c1-spent") == c1.EXIT_REFUSED and capsys.readouterr().err.startswith("refused:")


def test_the_clear_orphan_message_names_the_rename_when_the_backup_refresh_fails_too(tmp_path, capsys, monkeypatch):
    _healthy(tmp_path)
    _orphan(tmp_path, "c1-orph")
    real = os.replace

    def fail_rename(src, dst, *a, **k):
        if str(src).endswith("prereg.json") and str(dst).endswith("prereg.json.cleared"):
            raise OSError(5, "I/O error")
        return real(src, dst, *a, **k)
    monkeypatch.setattr(c1.os, "replace", fail_rename)
    monkeypatch.setattr(c1, "backup_ledger", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    capsys.readouterr()
    assert _clear(tmp_path)[0] == c1.EXIT_PARTIAL
    err = capsys.readouterr().err
    assert "WAS appended" in err and "No space left on device" in err
    assert "ALSO the rename of prereg.json to prereg.json.cleared could not be done" in err and "observed now: prereg.json present" in err, err


def test_exc_text_gives_one_escaped_line_for_every_kind_of_exception():
    evil = "/runs/box/x --mode adopt-folder --run-id c1-evil"
    text = c1._exc_text(PermissionError(13, "Permission denied", evil))
    assert text == "PermissionError: Permission denied: /runs/box/x\\x20--mode\\x20adopt-folder\\x20--run-id\\x20c1-evil"
    assert c1._exc_text(OSError(2, "No such file", evil, None, evil + "2")).endswith("-> /runs/box/x\\x20--mode\\x20adopt-folder\\x20--run-id\\x20c1-evil2")
    assert c1._exc_text(OSError("disk\nfull\x1b")) == "OSError: disk\\x0afull\\x1b"                 # no strerror, no file name
    assert c1._exc_text(ValueError("a b\nc")) == "ValueError: a\\x20b\\x0ac"
    assert c1._exc_text(RuntimeError("boom https://signed.example/x?X-Amz-Signature=SECRET")) == "RuntimeError: boom\\x20\\x3curl\\x3e"
    assert c1._exc_text(ValueError("x" * 500), 20) == "ValueError: " + "x" * 20
    assert c1._exc_text(c1.LedgerRefused("run c1-x is bad")) == "run c1-x is bad"                   # our own text: built from escaped parts
    assert c1._exc_text(c1.LedgerRefused("a\nb")) == "a\\x0ab"                                       # ... and still guarded
    assert c1._exc_text(c1.LedgerPartial("PARTLY DONE x")) == "PARTLY DONE x"


def test_an_oserror_text_that_reaches_a_message_is_escaped_in_every_command_and_the_gate(tmp_path, capsys, monkeypatch):
    evil = "/runs/box/x --mode adopt-folder --run-id c1-evil"
    err = PermissionError(13, "Permission denied", evil)

    def boom(*a, **k):
        raise err
    runs, ledger, _ = _pinned_live(tmp_path)
    cases = (("gate", "ledger_missing_reason", lambda: go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-g1")[0]),
             ("restore-from-pin", "restore_from_pin", lambda: _restore(tmp_path)),
             ("adopt-folder", "adopt_folder", lambda: _adopt(tmp_path, "c1-x")),
             ("clear-orphan", "clear_orphan_prereg", lambda: _clear(tmp_path, "c1-x")[0]))
    for label, fn, run in cases:
        monkeypatch.setattr(c1, fn, boom)
        capsys.readouterr()
        assert run() == c1.EXIT_REFUSED, label
        out = capsys.readouterr().err
        assert out.count("\n") == 1 and "--mode adopt-folder --run-id c1-evil" not in out and "x\\x20--mode\\x20adopt-folder" in out, (label, out)
        assert "PermissionError: Permission denied: " in out, (label, out)
        monkeypatch.undo()


def test_a_folder_that_can_be_read_but_not_searched_is_refused_with_its_name_escaped(tmp_path, capsys):
    """Repair 20 A: Path.is_dir() raises PermissionError below a 0o400 folder; the old gate printed the raw exception, which
    carries the whole path (and a name with a command in it)."""
    runs, ledger = _live_layout(tmp_path)
    assert c1.ensure_pin(ledger) is True
    box = runs / "box"
    box.mkdir()
    evil = "x --mode adopt-folder --run-id c1-evil"
    (box / evil).mkdir()
    (box / evil / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    host = runs / "c1-20261129a" / "inner"                                                      # the same below a run folder (_holds_run)
    (host / evil).mkdir(parents=True)
    (host / evil / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    try:
        box.chmod(0o400)
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "cannot be examined" in msg and "owner" in msg and "\n" not in msg
        assert "--mode adopt-folder --run-id c1-evil" not in msg and "x\\x20--mode\\x20adopt-folder" in msg, msg
        capsys.readouterr()
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL], run_id="c1-20261130a")
        err = capsys.readouterr().err
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and err.count("\n") == 1, err
        assert "--mode adopt-folder --run-id c1-evil" not in err and "Traceback" not in err
        ledger.write_text("")                                                                    # restore-from-pin: the same layout
        _bak(tmp_path).unlink()
        out = c1.restore_from_pin(runs, ledger)
        assert out["left"] and "cannot be examined" in out["left"] and "--mode adopt-folder --run-id c1-evil" not in out["left"]
        capsys.readouterr()
        assert _restore(tmp_path) in (c1.EXIT_REFUSED,)
        assert "--mode adopt-folder --run-id c1-evil" not in capsys.readouterr().err
        box.chmod(0o755)
        (runs / "box").rename(runs / "boxed")
        (host / "inner2").mkdir()
        host.chmod(0o400)                                                                        # _holds_run: the nested folder itself
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "\n" not in msg and "--mode adopt-folder --run-id c1-evil" not in msg, msg
    finally:
        for p in (box, host, runs / "boxed"):
            if p.exists():
                p.chmod(0o755)


def test_clear_orphan_refuses_a_hybrid_folder_with_c0_paid_evidence_and_the_gate_does_not_open(tmp_path, capsys):
    """Repair 20 B: a paid prereg.json AND a C0 train.log + tasks.jsonl naming a paid model. A clear used to open the gate."""
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = _orphan(tmp_path, "c1-hyb")
    (d / "tasks.jsonl").write_text("{}\n")
    (d / "train.log").write_text(f"2026-11-28 18:36:56,658 INFO run c1-hyb; dry_run=False; model={PAID}; other TINKER_ variable names present: none\n")
    assert c1._folder_status(d) == ("paid", PAID) and c1._c0_status(d) == ("paid", PAID)
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "clear-orphan" not in msg and "--mode adopt-folder --run-id c1-hyb" in msg and "evidence of a paid model" in msg, msg
    before = (ledger.read_bytes(), _bak(tmp_path).read_bytes(), c1.pin_path(ledger).read_bytes())
    capsys.readouterr()
    assert _clear(tmp_path, "c1-hyb")[0] == c1.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "holds evidence of a paid model" in err and "nothing was changed" in err and "adopt-folder" in err, err
    assert (ledger.read_bytes(), _bak(tmp_path).read_bytes(), c1.pin_path(ledger).read_bytes()) == before and (d / "prereg.json").exists()
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL], run_id="c1-next")
    assert code == c1.EXIT_REFUSED and backend.opened == 0                                       # the bench is refused
    assert _adopt(tmp_path, "c1-hyb") == 0                                                       # adopt books it ...
    assert lines(ledger)[-1]["run_id"] == "c1-hyb" and c1.folders_vs_ledger(runs, ledger) is None   # ... and the gate follows
    # a LEGACY clearing (an orphan_cleared line for a folder that holds C0 paid evidence) does not cover it, and adopt may book it
    case = tmp_path / "legacy"
    _healthy(case)
    runs2, ledger2 = case / "runs", _ledger(case)
    d2 = _orphan(case, "c1-leg")
    (d2 / "tasks.jsonl").write_text("{}\n")
    (d2 / "train.log").write_text(f"2026-11-28 18:36:56,658 INFO run c1-leg; dry_run=False; model={PAID}; other TINKER_ variable names present: none\n")
    (d2 / "prereg.json").rename(d2 / "prereg.json.cleared")
    with open(ledger2, "a") as fh:
        fh.write(json.dumps({"event": "orphan_cleared", "run_id": "c1-leg", "model": PAID}) + "\n")
    _bak(case).write_bytes(ledger2.read_bytes())
    c1.write_pin(ledger2, update=True)
    msg = c1.folders_vs_ledger(runs2, ledger2)
    assert msg and "c1-leg" in msg and "adopt-folder --run-id c1-leg" in msg, msg                # not covered by a mere clearing
    assert _adopt(case, "c1-leg") == 0 and c1.folders_vs_ledger(runs2, ledger2) is None
    # a plain orphan (no C0 evidence) is still cleared and covered
    case = tmp_path / "plain"
    _healthy(case)
    _orphan(case, "c1-plain")
    assert _clear(case, "c1-plain")[0] == 0 and c1.folders_vs_ledger(case / "runs", _ledger(case)) is None


def test_a_prereg_that_is_a_symbolic_link_gets_true_advice_and_a_true_message(tmp_path, capsys, monkeypatch):
    """Repair 20 C: _remedy advised clear-orphan, which then said 'has no prereg.json to clear' (false: the link exists)."""
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = _orphan(tmp_path, "c1-lnk")
    (d / "prereg.json").rename(d / "real-prereg")
    (d / "prereg.json").symlink_to(d / "real-prereg")
    assert c1._folder_status(d) == ("paid", PAID) and c1._never_spent(d)
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "clear-orphan" not in msg and "prereg.json is a symbolic link" in msg and "--mode adopt-folder --run-id c1-lnk" in msg, msg
    capsys.readouterr()
    assert _clear(tmp_path, "c1-lnk")[0] == c1.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "has a prereg.json that is a symbolic link" in err and "has no prereg.json" not in err and "nothing was changed" in err, err
    # the other way: a prereg that VANISHES after the status check (a race) keeps its own, true words
    (d / "prereg.json").unlink()
    (d / "real-prereg").unlink()
    monkeypatch.setattr(c1, "_folder_status", lambda f: ("paid", PAID))
    capsys.readouterr()
    assert _clear(tmp_path, "c1-lnk")[0] == c1.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "has no prereg.json to clear (perhaps a C0-style folder)" in err and "symbolic link" not in err, err


def test_the_dry_run_prints_a_codec_exception_escaped_on_one_line(tmp_path, capsys):
    backend = FakeBackend(codec_error=RuntimeError("no tokenizer\nrecord it with --mode x https://a.example/b?sig=SECRET\x1b[31m"))
    code, _, _ = go(tmp_path, ["--mode", "dry", *SMALL], backend=backend)
    out = capsys.readouterr().out
    assert code == 0
    token_lines = [l for l in out.splitlines() if l.startswith("token counts:")]
    assert len(token_lines) == 1 and "no\\x20tokenizer\\x0arecord" in token_lines[0] and "SECRET" not in out and "\x1b" not in out, out
    assert all(l[:1] != "r" or not l.startswith("record it") for l in out.splitlines())            # no line of its own for the injected text


def test_the_partial_exit_code_is_its_own_and_documented(tmp_path, capsys):
    assert c1.EXIT_PARTIAL == 4 and len({c1.EXIT_OK, c1.EXIT_ERROR, c1.EXIT_REFUSED, c1.EXIT_COST_CAP, c1.EXIT_PARTIAL}) == 5
    assert "4 partly done" in (GYM / "c1_train.py").read_text().split('"""')[1]                      # the module docstring
    with pytest.raises(SystemExit):
        c1.parse_args(["--help"])
    helped = " ".join(capsys.readouterr().out.split())
    assert "4 partly done" in helped                                                             # --help
    for where, text in (("the module docstring", " ".join((GYM / "c1_train.py").read_text().split('"""')[1].split())), ("--help", helped)):
        assert "something was written but not everything" in text, where                          # one plain sentence, no case list (Neon r45 F2)


def test_a_failed_backup_refresh_after_a_clear_says_nothing_needs_restoring_and_the_note_survives_scrub(tmp_path, capsys, monkeypatch):
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    _orphan(tmp_path, "c1-orph")
    monkeypatch.setattr(c1, "backup_ledger", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    capsys.readouterr()
    assert _clear(tmp_path)[0] == c1.EXIT_PARTIAL
    err = capsys.readouterr().err
    assert "WAS appended" in err and "Nothing needs restoring" in err and "restore-from-pin" not in err, err
    assert "OSError: No space left on device" in err
    monkeypatch.undo()
    assert lines(ledger)[-1]["event"] == "orphan_cleared"
    # N3: scrub must leave the "no prereg" note intact (it used to turn "(a C0-style folder?)" into "folder?<scrubbed>)")
    case = tmp_path / "n3"
    _healthy(case)
    (case / "runs" / "c1-bare").mkdir()
    (case / "runs" / "c1-bare" / "metrics.jsonl").write_text(json.dumps({"kind": "prereg"}) + "\n")
    d = _orphan(case, "c1-nop")
    (d / "prereg.json").unlink()                                                                 # (it vanished after the status check)
    real_status = c1._folder_status
    monkeypatch.setattr(c1, "_folder_status", lambda f: ("paid", PAID) if Path(f).name == "c1-nop" else real_status(f))
    capsys.readouterr()
    assert _clear(case, "c1-nop")[0] == c1.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "(perhaps a C0-style folder)" in err and "<scrubbed>" not in err and "folder?" not in err, err
    assert c1.scrub("a (perhaps a C0-style folder): b") == "a (perhaps a C0-style folder): b"


def test_a_self_looping_run_id_symlink_is_a_clean_refusal_through_main(tmp_path, capsys):
    """Repair 21: Path.resolve() raises RuntimeError("Symlink loop") on Python 3.12; main must refuse, never crash."""
    runs = tmp_path / "runs"
    runs.mkdir()
    os.symlink("c1-loop", runs / "c1-loop")                                                  # c1-loop -> c1-loop
    backend = FakeBackend()
    capsys.readouterr()
    code = c1.main(["--mode", "bench", "--run-id", "c1-loop", *SMALL], backend=backend, environ=ENV, cwd=tmp_path, runs_dir=runs, git=GIT)
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED == 2 and backend.opened == 0
    assert err.count("\n") == 1 and err.startswith("refused: RuntimeError: Symlink") and "Traceback" not in err, err
    (runs / "c1-loop").unlink()                                                              # the way back: a plain run id goes ahead
    backend = FakeBackend()
    backend.run_dir = runs / "c1-ok"
    assert c1.main(["--mode", "bench", "--run-id", "c1-ok", *SMALL], backend=backend, environ=ENV, cwd=tmp_path, runs_dir=runs, git=GIT) == 0


def test_a_readable_but_unsearchable_folder_is_judged_by_the_helpers_not_skipped(tmp_path):
    """Repair 21 and 41: _isdir_or_unknown and _holds_run must treat an error from is_dir() (or a Python that swallows it) as 'a folder
    we cannot look into' (spend), never as 'not a folder' and never as a crash; nested_runs does the same for a link below a run
    folder (the last block: a link into a folder that cannot be searched is named as a link, never as 'cannot be listed')."""
    box = tmp_path / "box"
    (box / "child").mkdir(parents=True)
    try:
        box.chmod(0o400)
        assert c1._isdir_or_unknown(box / "child") is True                                    # is_dir() would raise here
        assert c1._holds_run(box) is True                                                     # listable, children unsearchable: refused
        with pytest.MonkeyPatch.context() as mp:                                             # a Python whose is_dir swallows the error (3.15): the same answer
            mp.setattr(Path, "is_dir", lambda self, *a, **k: os.path.isdir(self))
            assert c1._isdir_or_unknown(box / "child") is True and c1._holds_run(box) is True
    finally:
        box.chmod(0o755)
    assert c1._isdir_or_unknown(box / "child") is True and c1._isdir_or_unknown(box / "nothing") is False
    (tmp_path / "afile").write_text("x")
    assert c1._isdir_or_unknown(tmp_path / "afile" / "below") is False                         # a path below a plain file is no folder (ENOTDIR)
    assert c1._holds_run(box) is False                                                        # the way back: searchable and empty of run files
    runs, ledger = _live_layout(tmp_path / "live")
    assert c1.ensure_pin(ledger) is True
    host = runs / "c1-20261129a"
    (host / "inner" / "deeper").mkdir(parents=True)
    try:
        host.chmod(0o400)                                                                     # the run folder itself: readable, not searchable
        found = [m for _a, _r, _d, m in c1._scan_folders(runs, ledger)]
        assert found and "cannot be read or understood" in found[0] and "treated as spend" in found[0], found   # the true line (repair 41), first
        assert not any("nested folder" in m or "adopt-folder" in m for m in found), found               # never the false "nested folder ... adopt" advice
    finally:
        host.chmod(0o755)
    outside = tmp_path / "outside400"                                                         # F4 (Neon r41): a free run folder holding a link into a folder that cannot be searched
    (outside / "secret_paid_run").mkdir(parents=True)
    (outside / "secret_paid_run" / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    runs2, ledger2 = _live_layout(tmp_path / "live2")
    assert c1.ensure_pin(ledger2) is True
    free = runs2 / "c1-free"
    free.mkdir()
    (free / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    (free / "lnk").symlink_to(outside / "secret_paid_run")
    try:
        outside.chmod(0o400)
        for swallow in (False, True):                                                         # this Python's pathlib, and one that swallows the error (3.15)
            with pytest.MonkeyPatch.context() as mp:
                if swallow:
                    mp.setattr(Path, "is_dir", lambda self, *a, **k: os.path.isdir(self))
                found = [m for _a, rel, _d, m in c1._scan_folders(runs2, ledger2) if rel.startswith("c1-free")]
            assert found and any("holds lnk" in m and "symbolic link" in m for m in found), (swallow, found)
            assert not any("cannot be listed" in m for m in found), (swallow, found)          # the link is named as a link
    finally:
        outside.chmod(0o755)


def test_a_failed_rename_reports_a_cleared_prereg_that_is_present_and_a_prereg_that_is_gone(tmp_path, capsys, monkeypatch):
    _healthy(tmp_path)
    ledger = _ledger(tmp_path)
    d = _orphan(tmp_path, "c1-orph")
    real = os.replace

    def rename_then_fail(src, dst, *a, **k):
        if str(src).endswith("prereg.json") and str(dst).endswith("prereg.json.cleared"):
            real(src, dst, *a, **k)                                                           # the rename happened, then something failed
            raise OSError(5, "I/O error after the rename")
        return real(src, dst, *a, **k)
    monkeypatch.setattr(c1.os, "replace", rename_then_fail)
    capsys.readouterr()
    assert _clear(tmp_path)[0] == c1.EXIT_PARTIAL
    err = capsys.readouterr().err
    assert "observed now: prereg.json absent, prereg.json.cleared present" in err, err
    assert (d / "prereg.json.cleared").exists() and not (d / "prereg.json").exists()
    assert lines(ledger)[-1]["event"] == "orphan_cleared"


def test_clear_orphan_refuses_when_another_folder_holds_unbooked_c0_evidence_whatever_else_it_shows(tmp_path, capsys):
    """Repair 23: the other-folder loop must see C0 evidence that no other check sees (no checkpoint, so it 'never spent',
    or a free prereg planted over it), and a legacy clearing line must not count as a booking."""
    layouts = {
        "C0 paid, no prereg, no checkpoint": lambda runs: _c0_folder(runs, "c0-other", model=PAID, checkpoint=False),
        "C0 paid under a planted free prereg": lambda runs: _plant_free_prereg(_c0_folder(runs, "c0-other", model=PAID, checkpoint=False)),
        "C0 unreadable log under a planted free prereg": lambda runs: _plant_free_prereg(_c0_folder(runs, "c0-other", log_ok=False)),
    }
    for n, (label, make) in enumerate(layouts.items()):
        case = tmp_path / f"c{n}"
        _healthy(case)
        orph = _orphan(case, "c1-target")
        make(case / "runs")
        before = (_ledger(case).read_bytes(), _bak(case).read_bytes(), c1.pin_path(_ledger(case)).read_bytes())
        capsys.readouterr()
        assert _clear(case, "c1-target")[0] == c1.EXIT_REFUSED, label
        err = capsys.readouterr().err
        assert "c0-other" in err and "which is not booked in the ledger" in err and "nothing is cleared" in err, (label, err)
        assert (_ledger(case).read_bytes(), _bak(case).read_bytes(), c1.pin_path(_ledger(case)).read_bytes()) == before
        assert (orph / "prereg.json").exists()
        # the way back: once that folder is BOOKED (adopt), the orphan clears
        assert _adopt(case, "c0-other") == 0, label
        assert _clear(case, "c1-target")[0] == 0, label
    # a folder whose only ledger line is a legacy orphan_cleared: the GATE does not count it as a booking and stays closed, so the
    # clearing of another orphan refuses too (the loop skips folders with ledger lines, but the gate scan after it does not)
    case = tmp_path / "legacy"
    _healthy(case)
    _orphan(case, "c1-target")
    _c0_folder(case / "runs", "c0-leg", model=PAID, checkpoint=False)
    with open(_ledger(case), "a") as fh:
        fh.write(json.dumps({"event": "orphan_cleared", "run_id": "c0-leg", "model": PAID}) + "\n")
    _bak(case).write_bytes(_ledger(case).read_bytes())
    c1.write_pin(_ledger(case), update=True)
    capsys.readouterr()
    before = (_ledger(case).read_bytes(), _bak(case).read_bytes(), c1.pin_path(_ledger(case)).read_bytes())
    assert _clear(case, "c1-target")[0] == c1.EXIT_REFUSED                                          # Repair 24: whenever the gate is closed
    err = capsys.readouterr().err
    assert "c0-leg" in err and "nothing is cleared" in err and "adopt-folder --run-id c0-leg" in err, err
    assert (_ledger(case).read_bytes(), _bak(case).read_bytes(), c1.pin_path(_ledger(case)).read_bytes()) == before
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
    assert msg and "c0-leg" in msg and "adopt-folder --run-id c0-leg" in msg, msg                    # closed on the legacy folder
    assert _adopt(case, "c0-leg") == 0
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
    assert msg and "c0-leg" not in msg and "c1-target" in msg                                        # only the plain orphan is left
    assert _clear(case, "c1-target")[0] == 0 and c1.folders_vs_ledger(case / "runs", _ledger(case)) is None   # the way back


def _c0_line(model, name="x"):
    return f"2026-11-28 18:36:56,658 INFO run {name}; dry_run=False; model={model}; other TINKER_ variable names present: none\n"


_PRESETS = {  # the signals of a folder: every value is one way a hand or a crash can leave it
    "prereg": ["absent", "free", "paid", "garbage", "dangling", "cleared", "planted_free"],
    "log": ["absent", "free", "paid", "free_then_paid", "paid_then_free", "nothing_named", "two_free", "dir", "link",
            "free_then_padded_paid", "free_then_tabbed_paid"],
    "tasks": [False, True],
    "ckpt": ["absent", "checkpoint", "download", "step0", "step0_anti", "free_log_file", "anti_alone"],
    "money": ["none", "cost", "final_spent", "eval_spent", "train_spent", "final_negative", "eval_plain", "train_plain", "final_steps",
              "metrics_prereg", "final_refused"],
    "booking": ["none", "paid_line", "free_line", "cleared_line"],
    "nested": [False, True],
}


def _build_layout(runs, name, lay):
    d = runs / name
    d.mkdir(parents=True)
    pre = lay["prereg"]
    if pre in ("free", "planted_free"):
        (d / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    elif pre == "paid":
        (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
    elif pre == "garbage":
        (d / "prereg.json").write_text("not json")
    elif pre == "dangling":
        (d / "prereg.json").symlink_to(d / "nowhere.json")
    elif pre == "cleared":
        (d / "prereg.json.cleared").write_text(json.dumps({"base_model": PAID}))
    log = lay["log"]
    if log == "free":
        (d / "train.log").write_text(_c0_line(FREE, name))
    elif log == "paid":
        (d / "train.log").write_text(_c0_line(PAID, name))
    elif log == "free_then_paid":
        (d / "train.log").write_text(_c0_line(FREE, name) + "2026 INFO more\n" + _c0_line(PAID, name))
    elif log == "paid_then_free":
        (d / "train.log").write_text(_c0_line(PAID, name) + _c0_line(FREE, name))
    elif log == "nothing_named":
        (d / "train.log").write_text("2026 INFO a log that names no model\n")
    elif log == "free_then_padded_paid":                                       # "model= <paid>": spaces after the equals sign
        (d / "train.log").write_text(_c0_line(FREE, name) + _c0_line(PAID, name).replace("model=", "model=   "))
    elif log == "free_then_tabbed_paid":
        (d / "train.log").write_text(_c0_line(FREE, name) + _c0_line(PAID, name).replace("model=", "model=\t"))
    elif log == "two_free":
        (d / "train.log").write_text(_c0_line(FREE, name) + _c0_line(FREE, name))
    elif log == "dir":
        (d / "train.log").mkdir()
    elif log == "link":
        (d / "other.log").write_text(_c0_line(FREE, name))
        (d / "train.log").symlink_to(d / "other.log")
    if lay["tasks"]:
        (d / "tasks.jsonl").write_text("{}\n")
    if lay["ckpt"] == "checkpoint":
        (d / "checkpoint_path.txt").write_text("tinker://x\n")
    elif lay["ckpt"] == "download":
        (d / "download.json").write_text("{}")
    elif lay["ckpt"] in ("step0", "step0_anti"):                                  # c1_train.py writes these only after backend.open()
        mdl = FREE if lay["log"] in ("free", "two_free") else PAID                    # a free run's report names its free model
        (d / "bench_step0.json").write_text(json.dumps({"run_id": name, "model": mdl, "spent_usd": 0.0, "step": 0}))
        if lay["ckpt"] == "step0_anti":
            (d / "anti_gaming.json").write_text(json.dumps({"pass": True}))
    elif lay["ckpt"] == "anti_alone":                                            # written before the open: proves nothing
        (d / "anti_gaming.json").write_text(json.dumps({"pass": True}))
    elif lay["ckpt"] == "free_log_file":
        (d / "free_log.jsonl").write_text(json.dumps({"event": "close", "model": FREE}) + "\n")
    if lay["money"] == "cost":
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 1.5}) + "\n")
    elif lay["money"] == "final_spent":
        (d / "final.json").write_text(json.dumps({"spent_usd": 1.5, "unmetered_reserve_usd": 0.5}))
    elif lay["money"] == "eval_spent":                                           # eval lines carry spent_usd and there is NO cost line
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "eval", "step": 0, "spent_usd": 2.0}) + "\n")
    elif lay["money"] == "train_spent":
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "train_step", "step": 1, "spent_usd": 3.0}) + "\n")
    elif lay["money"] == "final_negative":
        (d / "final.json").write_text(json.dumps({"spent_usd": -1.5}))
    elif lay["money"] == "eval_plain":                                           # what the writer really writes: no money field at all
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "eval", "step": 0}) + "\n")
    elif lay["money"] == "train_plain":
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "train_step", "step": 1, "epoch": 0, "n": 4, "tokens": 10,
                                                      "metrics": {"loss:sum": 1.0}}) + "\n")
    elif lay["money"] == "metrics_prereg":                                       # the exempt pre-open shapes
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "prereg", "sha256": "x", "learning_rate": 1e-4}) + "\n")
    elif lay["money"] == "final_refused":
        (d / "final.json").write_text(json.dumps({"status": "refused: spend ledger: killed", "spent_usd": 0.0, "steps": 0, "eval_points": 0}))
    elif lay["money"] == "final_steps":                                          # spent 0 but the run got past the open
        (d / "final.json").write_text(json.dumps({"spent_usd": 0.0, "steps": 2, "eval_points": 1}))
    if lay["nested"]:
        (d / "inner").mkdir()
        (d / "inner" / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    return d


def _expected_refusal(lay):
    """The oracle, written from the SIGNALS and not from the source: must the gate refuse this folder?"""
    prereg_bad = lay["prereg"] in ("garbage", "dangling")                          # an unreadable prereg refuses whatever the ledger says
    log = lay["log"]
    log_free = log in ("free", "two_free")
    log_paid = log in ("paid", "free_then_paid", "paid_then_free", "free_then_padded_paid", "free_then_tabbed_paid")
    log_unknown = log in ("nothing_named", "dir", "link")
    log_present = log != "absent"
    plain = lay["money"] in ("eval_plain", "train_plain", "final_steps")           # post-open files with no money field in them
    exempt = lay["ckpt"] == "anti_alone"                                           # (pre-open: not evidence by itself)
    unreadable = (log_unknown or (lay["tasks"] and not log_present)
                  or (((lay["ckpt"] != "absent" and not exempt) or plain) and not log_free and not log_paid))
    paid_signal = lay["prereg"] == "paid" or log_paid or lay["money"] not in (
        "none", "eval_plain", "train_plain", "final_steps", "metrics_prereg", "final_refused")
    evidence = paid_signal or unreadable or lay["nested"]
    booked = lay["booking"] == "paid_line"
    if prereg_bad or lay["nested"]:
        return True
    cleared_clean = (lay["booking"] == "cleared_line" and log in ("absent", "paid") and not lay["tasks"]
                     and lay["ckpt"] in ("absent", "anti_alone") and lay["money"] in ("none", "metrics_prereg", "final_refused")
                     and lay["prereg"] in ("cleared", "paid"))                 # (a paid log and NO prereg is never cleared: c1_train.py rule)
    return evidence and not booked and not cleared_clean              # (a clearing covers a clean never-spent run: its own paid log, its prereg line)


def test_property_no_folder_layout_with_paid_or_unreadable_evidence_opens_the_backend_unbooked(tmp_path):
    """Repair 24: examples were patching one layout at a time. This generates folders from the combinations of every signal a folder
    can carry (prereg, train.log, tasks.jsonl, checkpoint records, cost lines, a booking, a nested run folder) and asserts ONE
    invariant over every layout: with any paid or unreadable signal and no paid booking, the gate refuses (and bench never opens
    the backend); with every signal provably free the gate passes. The oracle is written from the signals, not from the code."""
    import itertools
    import random
    keys = list(_PRESETS)
    space = list(itertools.product(*[_PRESETS[k] for k in keys]))
    rng = random.Random(24)
    layouts = rng.sample(space, 700)
    named = [                                                                                    # the verifier's layouts and the old holes
        dict(prereg="absent", log="free_then_paid", tasks=True, ckpt="checkpoint", money="none", booking="none", nested=False),   # (e)
        dict(prereg="planted_free", log="paid", tasks=False, ckpt="checkpoint", money="none", booking="none", nested=False),      # (d)
        dict(prereg="planted_free", log="absent", tasks=True, ckpt="checkpoint", money="none", booking="none", nested=False),     # (r)
        dict(prereg="planted_free", log="absent", tasks=False, ckpt="checkpoint", money="none", booking="none", nested=False),
        dict(prereg="absent", log="paid", tasks=True, ckpt="checkpoint", money="none", booking="free_line", nested=False),        # (l)
        dict(prereg="cleared", log="absent", tasks=False, ckpt="checkpoint", money="none", booking="cleared_line", nested=False),  # (p)
        dict(prereg="free", log="free", tasks=True, ckpt="checkpoint", money="none", booking="none", nested=False),                # fine
        dict(prereg="absent", log="absent", tasks=False, ckpt="absent", money="none", booking="none", nested=False),               # fine
        dict(prereg="absent", log="absent", tasks=False, ckpt="step0", money="none", booking="none", nested=False),                # repair 26 (A)
        dict(prereg="absent", log="absent", tasks=False, ckpt="step0_anti", money="none", booking="none", nested=False),
        dict(prereg="planted_free", log="absent", tasks=False, ckpt="step0", money="none", booking="none", nested=False),
        dict(prereg="free", log="free", tasks=False, ckpt="step0", money="none", booking="none", nested=False),                    # a free run's own report: fine
        dict(prereg="free", log="free", tasks=False, ckpt="absent", money="eval_spent", booking="free_line", nested=False),
        dict(prereg="absent", log="free_then_padded_paid", tasks=False, ckpt="absent", money="none", booking="none", nested=False),
        dict(prereg="free", log="free", tasks=False, ckpt="absent", money="final_negative", booking="none", nested=False),
    ]
    base = dict(prereg="absent", log="absent", tasks=False, ckpt="absent", money="none", booking="none", nested=False)
    alone = [dict(tasks=True), dict(ckpt="checkpoint"), dict(ckpt="download"), dict(ckpt="step0"), dict(ckpt="free_log_file"),
             dict(money="eval_plain"), dict(money="train_plain"), dict(money="final_steps"),
             dict(ckpt="anti_alone"), dict(money="metrics_prereg"), dict(money="final_refused")]  # EACH signal alone (the last three are exempt) ...
    named += [{**base, **a} for a in alone] + [{**base, **a, "prereg": "planted_free"} for a in alone]    # ... and under a planted free prereg
    named += [{**base, **a, "log": "free"} for a in alone if "tasks" not in a]                            # a free log vouches for all of them
    named += [dict(prereg=pre, log=lg, tasks=False, ckpt=ck, money=mo, booking="cleared_line", nested=False)    # the clearing layouts
              for pre, lg in (("paid", "absent"), ("paid", "paid"), ("cleared", "paid"), ("cleared", "absent"), ("absent", "paid"))
              for ck in ("absent", "anti_alone") for mo in ("none", "metrics_prereg", "final_refused")]
    layouts = [dict(zip(keys, v)) for v in layouts] + named
    layouts += [dict(zip(keys, v)) for v in random.Random(2026).sample(space, 500)]                      # a second sampled pass, another seed
    runs = tmp_path / "runs"
    ledger = _ledger(tmp_path)
    refused = passed = benched = 0
    for n, lay in enumerate(layouts):
        if runs.exists():
            shutil_rm(runs)
        runs.mkdir()
        (tmp_path / "spend_ledger.pin").unlink(missing_ok=True)
        rows = [{**_reserve("c1-base", 5.0), "token": "b" * 32}, {**_close("c1-base", 1.0), "token": "b" * 32}]
        if lay["booking"] == "paid_line":
            rows.append({**_close("c0-prop", 0.0, 0.5, PAID), "token": "p" * 32})
        elif lay["booking"] == "free_line":
            rows.append({**_close("c0-prop", 0.0, 0.0, FREE), "token": "f" * 32})
        elif lay["booking"] == "cleared_line":
            rows.append({"event": "orphan_cleared", "run_id": "c0-prop", "model": PAID})
        _seed(tmp_path, *rows)
        _pin_seeded(tmp_path)
        _build_layout(runs, "c0-prop", lay)
        msg = c1.folders_vs_ledger(runs, ledger)
        want = _expected_refusal(lay)
        if want:
            assert msg and "c0-prop" in msg, (n, lay, msg)
            refused += 1
            if n % 7 == 0 or n >= len(layouts) - len(named):                                     # a bench through main for a spread of layouts
                backend = FakeBackend()
                backend.run_dir = runs / "c1-bench"
                code = c1.main(["--mode", "bench", "--run-id", "c1-bench", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL],
                               backend=backend, environ=ENV, cwd=tmp_path, runs_dir=runs, git=GIT)
                assert code != 0 and backend.opened == 0, (n, lay, code)
                benched += 1
        else:
            assert msg is None, (n, lay, msg)
            passed += 1
    assert refused > 100 and passed > 10 and benched > 30, (refused, passed, benched)           # the sample really exercises both sides
    assert len(layouts) >= 1200


def test_a_train_log_over_the_size_bound_or_with_the_model_on_a_late_line_is_judged_whole(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    runs.mkdir()
    d = runs / "c0-big"
    d.mkdir()
    (d / "train.log").write_text(_c0_line(FREE) + ("2026 INFO filler line\n" * 40) + _c0_line(PAID))     # the paid line is far below line 5
    assert c1._c0_status(d) == ("paid", PAID)
    (d / "train.log").write_text(_c0_line(FREE) + ("2026 INFO filler line\n" * 40))
    assert c1._c0_status(d) == ("free", FREE)
    monkeypatch.setattr(c1, "LOG_MAX_BYTES", 200)                                                # too large to read whole: unreadable
    assert c1._c0_status(d) == ("unreadable", None) and c1._c0_evidence(d) == "unreadable"


def _hook_failing(stage_to_fail, cut=None):
    """An APPEND_TEST_HOOK that fails at `stage_to_fail` (optionally after cutting `cut` bytes off the end: a half line)."""
    def hook(stage, path):
        if stage == stage_to_fail:
            if cut:
                with open(path, "r+b") as fh:                          # not os.truncate: the writer's own cut-back uses that
                    fh.truncate(os.path.getsize(path) - cut)
            raise OSError(5, "I/O error (injected)")
    return hook


def _writers(tmp_path, monkeypatch):
    """The four commands that append to the ledger, each set up fresh in its own folder: (name, run, expect_line_added)."""
    def adopt_case(case):
        _healthy(case)
        d = case / "runs" / "c1-spent"
        d.mkdir()
        (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 1.0}) + "\n")
        (d / "final.json").write_text(json.dumps({"spent_usd": 1.0, "unmetered_reserve_usd": 0.5}))
        return lambda: _adopt(case, "c1-spent")

    def clear_case(case):
        _healthy(case)
        _orphan(case, "c1-orph")
        return lambda: _clear(case)[0]

    def restore_case(case):
        runs, ledger, _ = _pinned_live(case)
        ledger.write_text("")
        _bak(case).unlink()
        return lambda: _restore(case)

    def bench_case(case):
        _healthy(case)
        return lambda: go(case, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL], run_id="c1-after")[0]
    return {"adopt-folder": adopt_case, "clear-orphan": clear_case, "restore-from-pin": restore_case, "bench reservation": bench_case}


def test_every_writer_that_fails_after_its_bytes_landed_says_what_changed_and_exits_4_or_changes_nothing_and_exits_2(tmp_path, monkeypatch, capsys):
    """Repair 24 (2): append_ledger now reports whether the ledger CHANGED. A failure at write, flush, fsync or close (also after
    half a line) is exit 2 only when the ledger is byte-identical afterwards (the bytes were taken back); otherwise it is PARTLY
    DONE, exit 4, and a half line is named as such."""
    n = 0
    for name, setup in _writers(tmp_path, monkeypatch).items():
        for stage in ("write", "flush", "fsync", "close"):
            for cut, truncate_works in ((None, True), (None, False), (7, True), (7, False)):
                if cut and stage in ("write", "flush"):
                    continue                                                                     # (nothing to cut yet before the fsync stage)
                n += 1
                case = tmp_path / f"w{n}"
                run = setup(case)
                ledger = _ledger(case)
                before = ledger.read_bytes()
                monkeypatch.setattr(c1, "APPEND_TEST_HOOK", _hook_failing(stage, cut))
                if not truncate_works:
                    monkeypatch.setattr(c1.os, "truncate", lambda *a, **k: (_ for _ in ()).throw(OSError(5, "cannot truncate (injected)")))
                capsys.readouterr()
                code = run()
                err = capsys.readouterr().err
                monkeypatch.undo()
                after = ledger.read_bytes()
                label = (name, stage, cut, truncate_works)
                if truncate_works:
                    assert after == before and code == c1.EXIT_REFUSED, (label, code, err)         # the bytes were taken back: a true refusal
                    assert "PARTLY DONE" not in err, (label, err)
                else:
                    assert after != before and code == c1.EXIT_PARTIAL, (label, code, err)
                    log = err
                    if name == "bench reservation":
                        log = ((case / "runs" / "c1-after" / "train.log").read_text() + (case / "runs" / "c1-after" / "final.json").read_text())
                    assert "PARTLY DONE" in log and "DIFFERENT from before" in log, (label, log)
                    assert ("half line" in log) == bool(cut), (label, log)
    assert n >= 28


def test_a_restore_that_only_moved_the_pin_says_exactly_that(tmp_path, capsys):
    runs, ledger, pin_usd = _pinned_live(tmp_path)
    (runs / "c1-20261129a" / "final.json").unlink()                                              # the open reservation covers it: nothing to adopt
    ledger.write_text(ledger.read_text().splitlines(keepends=True)[0])
    _bak(tmp_path).write_text(ledger.read_text())
    (runs / "archive").mkdir()
    (runs / "archive" / "notes.zip").write_bytes(b"PK\x03\x04" + b"\x00" * 20)                   # a stray archive keeps the gate closed
    capsys.readouterr()
    assert _restore(tmp_path) == c1.EXIT_PARTIAL
    err = capsys.readouterr().err
    assert "nothing was booked and nothing was topped up ($0.000000): only the pin was moved" in err, err
    assert "the ledger was changed (as printed above)" not in err
    assert c1.pin_problem(ledger) is None


def test_the_gate_words_for_unreadable_evidence_and_a_legacy_clearing_are_true(tmp_path):
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = _c0_folder(runs, "c0-x", log_ok=False)
    _plant_free_prereg(d)
    msg = c1.folders_vs_ledger(runs, ledger)
    assert "cannot be read or understood or tied to a free model" in msg and "shows a paid run or real spend" not in msg, msg
    case = tmp_path / "blank"
    _plant_free_prereg(_c0_folder(case / "runs", "c0-y", log_ok=False))
    reason = c1.ledger_missing_reason(case / "runs", _ledger(case))
    assert "holds C0-style evidence" in reason and "used a paid model or shows spend" not in reason, reason
    case = tmp_path / "legacy"
    _healthy(case)
    d2 = _c0_folder(case / "runs", "c0-leg", model=PAID, checkpoint=False)
    with open(_ledger(case), "a") as fh:
        fh.write(json.dumps({"event": "orphan_cleared", "run_id": "c0-leg", "model": PAID}) + "\n")
    _bak(case).write_bytes(_ledger(case).read_bytes())
    c1.write_pin(_ledger(case), update=True)
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
    assert "only line for it is a clearing or a free-model line" in msg and "has no line for it" not in msg, msg


def test_a_free_model_line_or_a_clearing_never_covers_paid_evidence_and_a_later_checkpoint_is_not_covered(tmp_path):
    for label, line in (("a free-model close line", {"event": "close", "run_id": "c0-z", "model": FREE, "metered_spent_usd": 0.0}),
                        ("a free-model reservation", {"event": "reserve", "run_id": "c0-z", "model": FREE, "reserved_usd": 0.0})):
        case = tmp_path / label.replace(" ", "_")
        _healthy(case)
        _c0_folder(case / "runs", "c0-z", model=PAID)
        with open(_ledger(case), "a") as fh:
            fh.write(json.dumps(line) + "\n")
        _bak(case).write_bytes(_ledger(case).read_bytes())
        c1.write_pin(_ledger(case), update=True)
        msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
        assert msg and "c0-z" in msg, (label, msg)                                                # (a paid line would cover it: see adopt below)
        assert _adopt(case, "c0-z") == c1.EXIT_REFUSED or c1.folders_vs_ledger(case / "runs", _ledger(case)) is None
    # a paid prereg folder covered only by a free-model line is not covered either
    case = tmp_path / "paidprereg"
    _healthy(case)
    d = _orphan(case, "c1-pp")
    with open(_ledger(case), "a") as fh:
        fh.write(json.dumps({"event": "close", "run_id": "c1-pp", "model": FREE, "metered_spent_usd": 0.0}) + "\n")
    _bak(case).write_bytes(_ledger(case).read_bytes())
    c1.write_pin(_ledger(case), update=True)
    assert "c1-pp" in (c1.folders_vs_ledger(case / "runs", _ledger(case)) or "")
    # a cleared orphan passes only while NOTHING appeared after the clearing: a checkpoint planted later is judged by `booked`
    case = tmp_path / "cleared"
    _healthy(case)
    d = _orphan(case, "c1-late")
    assert _clear(case, "c1-late")[0] == 0 and c1.folders_vs_ledger(case / "runs", _ledger(case)) is None
    (d / "checkpoint_path.txt").write_text("tinker://planted\n")
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
    assert msg and "c1-late" in msg, msg
    code, backend, _ = go(case, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL], run_id="c1-next")
    assert code == c1.EXIT_REFUSED and backend.opened == 0


def test_clear_orphan_refuses_whenever_the_gate_would_on_any_other_entry(tmp_path, capsys):
    makers = {
        "a symlink loop": lambda runs: (runs / "loop").symlink_to("loop"),
        "a dangling link": lambda runs: (runs / "dead").symlink_to(runs / "nowhere"),
        "a stray archive": lambda runs: (runs / "stray.zip").write_bytes(b"PK\x03\x04" + b"\x00" * 20),
        "a nested run folder": lambda runs: ((runs / "free-run" / "inner").mkdir(parents=True),
                                              (runs / "free-run" / "prereg.json").write_text(json.dumps({"base_model": FREE})),
                                              (runs / "free-run" / "inner" / "prereg.json").write_text(json.dumps({"base_model": PAID}))),
        "a too-deep folder": lambda runs: (runs / "a" / "b" / "c" / "d" / "e" / "f" / "g" / "h" / "i" / "j").mkdir(parents=True),
    }
    for n, (label, make) in enumerate(makers.items()):
        case = tmp_path / f"o{n}"
        _healthy(case)
        orph = _orphan(case, "c1-target")
        make(case / "runs")
        before = (_ledger(case).read_bytes(), _bak(case).read_bytes(), c1.pin_path(_ledger(case)).read_bytes())
        capsys.readouterr()
        assert _clear(case, "c1-target")[0] == c1.EXIT_REFUSED, label
        err = capsys.readouterr().err
        assert "the gate is closed on another entry, so nothing is cleared" in err, (label, err)
        assert (_ledger(case).read_bytes(), _bak(case).read_bytes(), c1.pin_path(_ledger(case)).read_bytes()) == before and (orph / "prereg.json").exists()
    # the other way: an orphan with only harmless neighbours still clears
    case = tmp_path / "fine"
    _healthy(case)
    _orphan(case, "c1-target")
    (case / "runs" / "free-run").mkdir()
    (case / "runs" / "free-run" / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    assert _clear(case, "c1-target")[0] == 0


def test_an_oserror_file_name_is_scrubbed_before_it_is_escaped():
    text = c1._exc_text(PermissionError(13, "Permission denied", "/runs/x?sig=SECRET"))
    assert "SECRET" not in text and "scrubbed" in text
    assert "SECRET" not in c1._exc_text(OSError(2, "No such file", "/a", None, "/b?X-Amz-Signature=SECRET"))


def test_a_bench_refused_over_the_cap_creates_no_pin_and_a_good_one_does(tmp_path, capsys):
    """Repair 24 (6): exit 2 means nothing changed on disk, so ensure_pin must not run before the refusals."""
    runs = tmp_path / "runs"
    runs.mkdir()
    _seed(tmp_path, {**_reserve("c1-big", 25.0), "token": "b" * 32}, {**_close("c1-big", 64.5, 0.5), "token": "b" * 32})
    _bak(tmp_path).write_bytes(_ledger(tmp_path).read_bytes())                                    # a healthy ledger, no pin
    assert not (tmp_path / "spend_ledger.pin").exists()
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "25", *RES0, *SMALL], run_id="c1-over")
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "over the owner's" in capsys.readouterr().err
    assert not (tmp_path / "spend_ledger.pin").exists() and not (runs / "c1-over").exists()       # nothing on disk changed
    case = tmp_path / "good"
    _seed(case, {**_reserve("c1-ok", 5.0), "token": "b" * 32}, {**_close("c1-ok", 1.0, 0.5), "token": "b" * 32})
    _bak(case).write_bytes(_ledger(case).read_bytes())
    code, backend, _ = go(case, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL], run_id="c1-good")
    assert code == 0 and (case / "spend_ledger.pin").exists()                                    # a run that goes ahead pins the ledger


def test_a_free_spend_ledger_behind_a_symlink_to_runs_or_a_run_folder_is_refused(tmp_path):
    runs = tmp_path / "runs"
    (runs / "c1-x" / "sub").mkdir(parents=True)
    for target in (runs, runs / "c1-x", runs / "c1-x" / "sub"):
        link = tmp_path / f"link-{target.name}"
        link.symlink_to(target)
        assert c1._sits_inside(link / "x.jsonl", runs), target
        assert c1._sits_inside(link / "deeper" / "x.jsonl", runs), target
    other = tmp_path / "other"
    other.mkdir()
    (tmp_path / "link-other").symlink_to(other)
    assert not c1._sits_inside(tmp_path / "link-other" / "x.jsonl", runs)
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", FREE, "--spend-ledger", str(tmp_path / "link-sub" / "x.jsonl"), *SMALL],
                          run_id="c1-f2")
    assert code == c1.EXIT_REFUSED and backend.opened == 0


def test_an_incomplete_free_folder_with_only_a_checkpoint_is_not_counted_as_spend_and_a_cap_lock_says_the_owner_decides(tmp_path, capsys):
    runs = tmp_path / "runs"
    free = runs / "c1-freeckpt"
    free.mkdir(parents=True)
    (free / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    (free / "train.log").write_text(_c0_line(FREE))                                         # its own log vouches that the model is free
    (free / "checkpoint_path.txt").write_text("tinker://x\n")                              # a free run's checkpoint costs nothing
    assert c1.close_evidence(free, "free") == {"metered": 0.0, "unmetered": 0.0, "recorded": 0.0}
    assert _adopt(tmp_path, "c1-freeckpt") == 0 and lines(_ledger(tmp_path))[-1]["recorded_usd"] == 0.0
    # F7: a folder holding only a checkpoint is booked at the hard cap ($25): one leaves $64 of the owner's $89, two leave $39, three leave
    # $14, four lock the install, and then the message says who decides
    for name in ("c1-only-ckpt", "c1-only-ckpt2", "c1-only-ckpt3", "c1-only-ckpt4"):
        only = runs / name
        only.mkdir()
        (only / "checkpoint_path.txt").write_text("tinker://x\n")
        assert _adopt(tmp_path, name) == 0
    assert c1.prior_paid_spend(_ledger(tmp_path)) == pytest.approx(4 * c1.HARD_CAP_USD) and 4 * c1.HARD_CAP_USD > c1.OWNER_C1_CAP_USD
    capsys.readouterr()
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", PAID, *SMALL], run_id="c1-after")
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "over the owner's" in err
    assert "the owner must decide" in err and "restore spend_ledger.jsonl from its backup" in err and "No command books lower" in err
    with pytest.raises(c1.LedgerRefused, match="the owner must decide"):
        c1.reserve_spend(_ledger(tmp_path), "c1-direct", PAID, 1.0)


def test_adopting_two_paid_runs_after_a_cut_restores_exactly_their_prior(tmp_path):
    runs = tmp_path / "runs"
    for name in ("c1-a", "c1-b"):
        d = runs / name
        d.mkdir(parents=True)
        (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 4.5}) + "\n" + json.dumps({"kind": "cost", "usd": 5.0}) + "\n")
        (d / "final.json").write_text(json.dumps({"spent_usd": 9.5, "unmetered_reserve_usd": 0.5, "exit_code": 0}))
    ledger = _ledger(tmp_path)
    ledger.write_text("".join(json.dumps(r) + "\n" for r in (
        {**_reserve("c1-a", 10.0), "token": "a" * 32}, {**_close("c1-a", 9.5, 0.5), "token": "a" * 32, "recorded_usd": 10.0},
        {**_reserve("c1-b", 10.0), "token": "b" * 32}, {**_close("c1-b", 9.5, 0.5), "token": "b" * 32, "recorded_usd": 10.0})))
    assert c1.prior_paid_spend(ledger) == pytest.approx(20.0)
    ledger.write_text("")                                                   # cut: nothing left
    for name in ("c1-a", "c1-b"):
        before = c1.prior_paid_spend(ledger)
        assert _adopt(tmp_path, name) == 0
        assert c1.prior_paid_spend(ledger) >= before                        # never lowered at any step
    assert c1.prior_paid_spend(ledger) == pytest.approx(20.0)               # exactly what the real closes recorded
    assert c1.folders_vs_ledger(runs, ledger) is None


def test_adopting_a_paid_run_with_no_cost_evidence_books_its_run_cap(tmp_path):
    runs = tmp_path / "runs"
    d = runs / "c1-quiet"
    d.mkdir(parents=True)
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 7.0, "unmetered_reserve_usd": 0.5}}))
    assert _adopt(tmp_path, "c1-quiet") == 0
    assert c1.prior_paid_spend(_ledger(tmp_path)) == pytest.approx(7.0)    # no evidence: the cap, never less than a real close
    f = runs / "c1-checkpoint"                                              # no prereg, no cost, only a checkpoint: counted spend
    f.mkdir()
    (f / "checkpoint_path.txt").write_text("tinker://x\n")
    before = c1.prior_paid_spend(_ledger(tmp_path))
    assert _adopt(tmp_path, "c1-checkpoint") == 0
    rec = lines(_ledger(tmp_path))[-1]
    assert rec["model"] == PAID                                              # a folder without a prereg is never booked as free
    assert rec["recorded_usd"] == c1.HARD_CAP_USD                            # its cap is lost: the largest cap the trainer allows
    assert c1.prior_paid_spend(_ledger(tmp_path)) == pytest.approx(before + c1.HARD_CAP_USD)


def test_adopt_uses_the_larger_of_the_cost_lines_and_the_final_spend_and_books_unknown_folders_as_paid(tmp_path):
    runs = tmp_path / "runs"
    for name, cost, final in (("c1-lines", 3.0, 1.0), ("c1-final", 1.0, 3.0)):
        d = runs / name
        d.mkdir(parents=True)
        (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"unmetered_reserve_usd": 0.5}}))
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": cost}) + "\n")
        (d / "final.json").write_text(json.dumps({"spent_usd": final}))
        before = c1.prior_paid_spend(_ledger(tmp_path))
        assert _adopt(tmp_path, name) == 0
        assert c1.prior_paid_spend(_ledger(tmp_path)) == pytest.approx(before + 3.5), name        # 3.0 either way, + its reserve
    free = runs / "c1-freeish"                                              # a FREE prereg that nevertheless shows spend
    free.mkdir()
    (free / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    (free / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.4}) + "\n")
    (free / "final.json").write_text(json.dumps({"spent_usd": 0.4}))
    before = c1.prior_paid_spend(_ledger(tmp_path))
    assert _adopt(tmp_path, "c1-freeish") == 0
    assert lines(_ledger(tmp_path))[-1]["model"] == PAID                    # booked as paid: a free line would count for nothing
    assert c1.prior_paid_spend(_ledger(tmp_path)) == pytest.approx(before + 0.4 + 0.25)
    # shared formula
    assert c1.close_recorded_usd(4.416810749999987, 0.5) == pytest.approx(LIVE_PRIOR)


def test_adopt_checks_the_pin_so_it_never_adopts_into_a_cut_ledger_with_a_matching_backup(tmp_path):
    ledger, _ = _two_real_runs(tmp_path)
    runs = tmp_path / "runs"
    lost = runs / "c1-lost"
    lost.mkdir()
    (lost / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.5}) + "\n")
    _cut(tmp_path, 2)                                                       # ledger AND backup cut together: the backup agrees
    pin_before, cut = (tmp_path / "spend_ledger.pin").read_bytes(), ledger.read_bytes()
    assert not c1._lines_missing(_bak(tmp_path), ledger)                    # so only the pin can tell
    assert _adopt(tmp_path, "c1-lost") == c1.EXIT_REFUSED
    assert ledger.read_bytes() == cut and (tmp_path / "spend_ledger.pin").read_bytes() == pin_before    # nothing re-pinned


def test_an_unreadable_c0_log_counts_as_spend_and_a_nested_folder_is_not_the_askers(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    ledger = _ledger(tmp_path)
    c1.reserve_spend(ledger, "c1-known", PAID, 1.0)
    d = _c0_folder(runs, "c0-locked")
    (d / "train.log").chmod(0)
    try:
        assert c1._folder_status(d) == ("unreadable", None)
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "c0-locked" in msg
    finally:
        (d / "train.log").chmod(0o644)
    assert c1._folder_status(d) == ("free", FREE) and c1.folders_vs_ledger(runs, ledger) is None
    nested = runs / "archive" / "c1-x"                                      # a fresh paid prereg, but NOT at the top level
    nested.mkdir(parents=True)
    (nested / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    msg = c1.folders_vs_ledger(runs, ledger, skip="c1-x")
    assert msg and "archive/c1-x" in msg                                     # only the asker's top-level folder is skipped
    shutil_rm(runs / "archive")
    top = runs / "c1-x"
    top.mkdir()
    (top / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    assert c1.folders_vs_ledger(runs, ledger, skip="c1-x") is None


def test_refusal_messages_never_name_an_action_that_drops_spend_and_each_named_command_never_lowers_the_prior(tmp_path):
    """Follow every action a refusal names. No message advises deleting or removing any record (the pin, an archive, a run
    folder, a reservation line); each named command only adds; a state with no safe self-service cure stays closed and says
    to restore from the backup or ask the owner."""
    import re
    words = ("move it out", "remove it", "delete", "or remove", "move out", "rm ", "removing it")
    scenarios = {}

    def zipped(runs, ledger):                                                # R8: the folder was replaced by a zip
        shutil.make_archive(str(runs / "c1-20261129a"), "zip", runs / "c1-20261129a")
        shutil.rmtree(runs / "c1-20261129a")

    def archived(runs, ledger):                                              # R7b: the folder was moved into archive/
        (runs / "archive").mkdir()
        (runs / "c1-20261129a").rename(runs / "archive" / "c1-20261129a")

    def locked(runs, ledger):                                                # the folder cannot be read
        (runs / "c1-20261129a").chmod(0)

    def dangling(runs, ledger):                                              # the folder is a link to nowhere
        shutil.rmtree(runs / "c1-20261129a")
        (runs / "c1-20261129a").symlink_to(runs / "elsewhere-gone")

    def plain(runs, ledger):
        pass

    def zipped_beside(runs, ledger):                                         # the folder is back, its archive is still there
        shutil.make_archive(str(runs / "c1-20261129a"), "zip", runs / "c1-20261129a")

    def folder_gone(runs, ledger):
        shutil.rmtree(runs / "c1-20261129a")
    scenarios = {"zip": (zipped, False), "archive": (archived, False), "unreadable": (locked, False), "dangling": (dangling, False),
                 "plain": (plain, False), "pin kept, ledger cut": (plain, True), "pin kept, cut to one line": (plain, True),
                 "pin kept, folder gone": (folder_gone, True), "zip beside the folder": (zipped_beside, False),
                 "pin kept, archived": (archived, True)}
    owner_closed = {"zip", "zip beside the folder"}                         # an archive: the owner decides, the gate stays closed

    def restore_permissions(base):                                           # a failing step must not leave unreadable folders behind
        for root_, dirs_, files_ in os.walk(base):
            for n_ in dirs_ + files_:
                try:
                    os.chmod(os.path.join(root_, n_), 0o755 if n_ in dirs_ else 0o644)
                except OSError:
                    pass
    for n, (name, (damage, pinned)) in enumerate(scenarios.items()):
        case = tmp_path / f"case{n}"
        runs, ledger = _live_layout(case)
        request_cleanup = lambda base=case: restore_permissions(base)
        truth = c1.prior_paid_spend(ledger)
        pin_usd = None
        if pinned:
            assert c1.ensure_pin(ledger) is True and (case / "spend_ledger.pin").exists()
            pin_usd = json.loads((case / "spend_ledger.pin").read_text())["recorded_usd"]
        one = ledger.read_text().splitlines(keepends=True)[0]
        ledger.write_text(one if name.endswith("one line") else "")         # the ledger is cut empty (or to its reservation); no backup
        _bak(case).unlink()
        damage(runs, ledger)
        prior = c1.prior_paid_spend(ledger)
        import atexit
        atexit.register(request_cleanup)
        last = None
        for step in range(8):
            msg = c1.ledger_missing_reason(runs, ledger)
            if msg is None or msg == last:
                break
            last = msg
            low = msg.lower().replace("never advises moving it out or removing it", "").replace("do not remove it", "")
            assert not any(w in low for w in words), (name, msg)
            m = re.search(r"--mode (clear-orphan|adopt-folder) --run-id (\S+?)[\s;,)]", msg + " ")
            where = {k: msg.find(k) for k in ("extract an archive back into runs/", "Move it back into runs/", "repair it",
                                               "restore its target", "--mode restore-from-pin")}
            where = {k: v for k, v in where.items() if v >= 0}
            if m:
                where["--mode"] = m.start()
            if not where:
                break
            first = min(where, key=where.get)                               # the first action the message names is the one to take
            if first == "--mode restore-from-pin":
                code = c1.main(["--mode", "restore-from-pin"], backend=FakeBackend(), environ=ENV, cwd=case, runs_dir=runs, git=GIT)
                assert code in (0, c1.EXIT_REFUSED, c1.EXIT_PARTIAL), (name, msg)
            elif first == "--mode":
                code = c1.main(["--mode", m.group(1), "--run-id", m.group(2)], backend=FakeBackend(), environ=ENV, cwd=case,
                               runs_dir=runs, git=GIT)
                assert code == 0, (name, msg)
            elif first.startswith("extract"):
                for z in list(runs.glob("*.zip")):                           # the archive stays: only the owner removes it
                    if not (runs / z.stem).exists():
                        shutil.unpack_archive(z, runs / z.stem)
            elif first.startswith("Move it back"):
                for sub in list(runs.iterdir()):
                    if sub.is_dir() and sub.name == "archive":
                        for inner in list(sub.iterdir()):
                            inner.rename(runs / inner.name)
                        sub.rmdir()
            elif first == "repair it":
                for p in runs.iterdir():
                    if p.is_dir() and not os.access(p, os.R_OK):
                        p.chmod(0o755)
            else:                                                           # restore its target
                (runs / "c1-20261129a").unlink()
                shutil.copytree(_live_layout(case / "re")[0] / "c1-20261129a", runs / "c1-20261129a")
            now = c1.prior_paid_spend(ledger)
            assert now >= prior - 1e-12, (name, msg)                          # following the named command never lowers it
            prior = now
        final = c1.ledger_missing_reason(runs, ledger)
        if name in owner_closed:
            assert final and "owner" in final and not any(w in final.lower().replace("never advises moving it out or removing it", "")
                                                          .replace("do not remove it", "") for w in words), (name, final)
        else:
            assert final is None, (name, final)
            assert c1.prior_paid_spend(ledger) >= truth - 1e-12, name              # and the gate only opens at the true prior or more
            if pin_usd is not None:
                assert c1.prior_paid_spend(ledger) >= pin_usd - 1e-9, name


def test_ordinary_files_do_not_block_the_gate_but_data_archives_and_links_do(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    ledger = _ledger(tmp_path)
    c1.reserve_spend(ledger, "c1-known", PAID, 1.0)
    for name in (".DS_Store", ".localized", "Icon\r", "._AppleDouble", "nohup.out", "a.console.log", "run.log", "x.y.log"):
        (runs / name).write_text("x")
        assert c1.folders_vs_ledger(runs, ledger) is None, repr(name)
        (runs / name).unlink()
    for name in ("c1-a.zip", "b.tar", "c.tar.gz", "d.tgz", "e.log.gz", "f.jsonl", "g.json", "h.txt", "i.bak", "j.tmp", "k.db",
                 "l.csv", "m.7z", "n", "o.out", "run.log.zip"):
        (runs / name).write_text("x")
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and name in msg and "restore it" in msg, repr(name)
        (runs / name).unlink()
    target = tmp_path / "target.log"
    target.write_text("x")
    for name in (".DS_Store", "plain.log", "nohup.out", "spend_ledger.jsonl.bak.tmp"):
        (runs / name).symlink_to(target)                                    # a link is never ordinary or a known ledger file
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and name in msg, name
        (runs / name).unlink()
    (runs / "sub").mkdir()                                                  # a container: ignorable names only inside it
    (runs / "sub" / ".DS_Store").write_text("x")
    assert c1.folders_vs_ledger(runs, ledger) is None
    (runs / "sub" / "spend_ledger.jsonl").write_text("x")                   # a ledger-named file below the top is a stray
    assert "sub/spend_ledger.jsonl" in c1.folders_vs_ledger(runs, ledger)
    (runs / "sub" / "spend_ledger.jsonl").unlink()
    (runs / "Icon\r").mkdir()                                               # a DIRECTORY with an ignorable name is still judged
    (runs / "Icon\r" / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "no line for it" in msg


def test_a_free_spend_ledger_inside_the_runs_folder_is_refused_at_the_start(tmp_path, capsys):
    runs = tmp_path / "runs"
    runs.mkdir()
    for target in (runs / "free.jsonl", runs / "sub" / "free.jsonl", runs / ".." / "runs" / "free.jsonl"):
        code, backend, _ = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(target), *SMALL], run_id="c1-fi")
        err = capsys.readouterr().err
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and "inside the runs folder" in err, target
    code, _, _ = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(tmp_path / "outside.jsonl"), *SMALL], run_id="c1-fo")
    assert code == 0                                                        # outside runs/ is fine, and a paid gate is not blocked by it
    c1.reserve_spend(_ledger(tmp_path), "c1-known", PAID, 1.0)
    assert c1.folders_vs_ledger(runs, _ledger(tmp_path)) is None


def test_adopt_refuses_a_c0_folder_with_an_unreadable_log_and_prefers_the_finals_own_reserve(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    bad = _c0_folder(runs, "c0-garbled", log_ok=False)                        # no prereg, a log that names no model
    assert c1._folder_status(bad) == ("unreadable", None)
    assert _adopt(tmp_path, "c0-garbled") == c1.EXIT_REFUSED and not _ledger(tmp_path).exists()
    d = runs / "c1-two-reserves"                                               # prereg says 0.25, final.json says 0.75
    d.mkdir()
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 5.0, "unmetered_reserve_usd": 0.25}}))
    (d / "final.json").write_text(json.dumps({"spent_usd": 1.0, "unmetered_reserve_usd": 0.75}))
    assert c1.close_evidence(d, "paid")["recorded"] == pytest.approx(1.75)    # the run's own final.json wins
    (d / "final.json").write_text(json.dumps({"spent_usd": 1.0}))
    assert c1.close_evidence(d, "paid")["recorded"] == pytest.approx(1.25)    # without it, the prereg's


def test_same_path_treats_case_variants_as_one_file_only_where_the_volume_folds_case_even_when_neither_exists(tmp_path):
    assert c1.same_path(tmp_path / "Spend_Ledger.jsonl", tmp_path / "spend_ledger.jsonl") is _case_insensitive(tmp_path)
    assert not c1.same_path(tmp_path / "a.jsonl", tmp_path / "b.jsonl")
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "._x.zip").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 8)          # real AppleDouble metadata is ignorable whatever it names
    c1.reserve_spend(_ledger(tmp_path), "c1-known", PAID, 1.0)
    assert c1.folders_vs_ledger(runs, _ledger(tmp_path)) is None


def test_a_negative_cost_line_counts_as_money_and_a_zero_one_does_not(tmp_path):
    d = tmp_path / "c1-m"
    d.mkdir()
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": -0.5}) + "\n")
    assert c1._shows_money(d, free=True) is True                                      # a refund-like line is still a charge to explain
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.0}) + "\n")
    assert c1._shows_money(d, free=True) is False
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 1e-9}) + "\n")
    assert c1._shows_money(d, free=True) is True


# ------------------------------------------------------------------ source-text tests (not counted as kills by the mutant runner)

def test_source_selection_never_names_slice_b():
    import inspect
    src = inspect.getsource(c1.select_checkpoint)
    assert "SLICE_B" not in src and "b_call1" not in src


def test_source_has_no_old_pin_ttl_or_create_it_empty_wording():
    text = (GYM / "c1_train.py").read_text()
    assert "7 * 24" not in text and "create it empty" not in text
    assert "create it empty" not in (GYM / "README.md").read_text()


def test_source_free_path_cannot_reach_the_paid_helpers():
    import inspect
    free_src = inspect.getsource(c1.append_free_log)
    assert "ledger_lock" not in free_src and "backup_ledger" not in free_src and "update_pin" not in free_src


# ---------------------------------------------------------- the real cookbook (gym venv, offline)

VENV_SCRIPT = r"""
import importlib.util, json, math, sys
import torch, tinker
spec = importlib.util.spec_from_file_location("c1t", sys.argv[1]); c1 = importlib.util.module_from_spec(spec)
sys.modules["c1t"] = c1; spec.loader.exec_module(c1)
items = json.load(sys.stdin)
MODEL = "thinkingmachines/Inkling-2-Mini:peft:65536:free"
codec = c1.CookbookCodec(MODEL)

def lp(i, j):                                  # a different known value in EVERY (row, column) cell
    return -0.2 - 0.03 * (((i * 13 + 5) * (j + 1) + i * i * 3 + j * j * 11) % 97)

def softmax(xs):
    m = max(xs); e = [math.exp(x - m) for x in xs]; z = sum(e)
    return [v / z for v in e]

class Fut:
    def __init__(self, resp): self.resp = resp
    def result(self, timeout=None): return self.resp
class Resp:
    def __init__(self, td): self.target_prompt_logprobs = td
class Client:
    mode = "full"
    def sample(self, prompt, num_samples, sampling_params, target_prompt_logprobs):
        ids = target_prompt_logprobs.to_torch(pad_value=-1)
        rows = (ids >= 0).any(dim=1).nonzero().flatten().tolist()
        assert len(rows) == 1, rows                                    # exactly one row is asked for
        self.asked_row, self.asked_ids = rows[0], ids[rows[0]].tolist()
        n, k = ids.shape
        full = torch.tensor([[lp(i, j) for j in range(k)] for i in range(n)], dtype=torch.float32)
        if self.mode == "nan":
            full[rows[0]] = float("nan")
        if self.mode == "sparse_wrong_row":                              # only some OTHER row is listed: ours is missing
            t = torch.full((n, k), -1.0); other = (rows[0] + 1) % n; t[other] = full[other]
            return Fut(Resp(tinker.TensorData.from_torch_sparse(t, pad_value=-1)))
        if self.mode == "sparse_right_row":
            t = torch.full((n, k), -1.0); t[rows[0]] = full[rows[0]]
            return Fut(Resp(tinker.TensorData.from_torch_sparse(t, pad_value=-1)))
        return Fut(Resp(tinker.TensorData.from_torch(full)))

for it in items:
    r = codec.render(it)
    row, k = r.choice_pos - 1, len(r.labels)
    cl = Client(); got = c1.TinkerScorer(cl).start(it, r).result()
    assert cl.asked_row == row and cl.asked_ids == [r.label_tokens[l] for l in r.labels], (cl.asked_row, row)
    expect = [lp(row, j) for j in range(k)]
    assert list(got) == r.labels and all(abs(got[l] - e) < 1e-4 for l, e in zip(r.labels, expect)), (got, expect)
    p = c1._softmax(got); want = softmax(expect)
    assert all(abs(p[l] - w) < 1e-4 for l, w in zip(r.labels, want))      # the exact probabilities of the right row
    n_rows = len(r.tokens) - 1
    diffs = [max(abs(a - b) for a, b in zip(softmax([lp(o, j) for j in range(k)]), want))
             for o in (row - 2, row - 1, row + 1) if 0 <= o < n_rows]
    assert max(diffs) > 1e-3, diffs                                       # a neighbouring row would give other numbers
    cl = Client(); cl.mode = "nan"
    try:
        c1._softmax(c1.TinkerScorer(cl).start(it, r).result()); raise SystemExit("a NaN row was accepted")
    except ValueError:
        pass
    cl = Client(); cl.mode = "sparse_wrong_row"
    try:
        c1.TinkerScorer(cl).start(it, r).result(); raise SystemExit("a missing cell was accepted")
    except RuntimeError as exc:
        assert "missing" in str(exc)
    cl = Client(); cl.mode = "sparse_right_row"
    got2 = c1.TinkerScorer(cl).start(it, r).result()
    assert all(abs(got2[l] - e) < 1e-4 for l, e in zip(r.labels, expect))

tok = codec.decision_renderer.tokenizer
calls = []
orig = codec.decision_renderer.render
codec.decision_renderer.render = lambda d: (calls.append(1), orig(d))[1]
for n, it in enumerate(items):
    r = codec.render(it); calls.clear()
    datum, ntok = codec.train_example(it)
    assert len(calls) == 1, calls                                          # one rendering per training item
    ref = codec.train_datum(it)                                            # the cookbook's decision_choice_datums
    assert datum.model_input.to_ints() == ref.model_input.to_ints()
    for key in ("weights", "target_tokens"):
        assert torch.equal(datum.loss_fn_inputs[key].to_torch(), ref.loss_fn_inputs[key].to_torch()), key
    w = datum.loss_fn_inputs["weights"].to_torch(); at = r.choice_pos - 1
    assert w.nonzero().flatten().tolist() == [at] and float(w[at]) == 1.0
    assert int(datum.loss_fn_inputs["target_tokens"].to_torch()[at]) == r.label_tokens[it["answer"]]
    assert ntok == max(datum.model_input.length, len(r.tokens)) == len(r.tokens)
    codec.verify_datum(it)
    text = tok.decode(datum.model_input.to_ints())
    assert "Thinking effort level: 0<|end_message|>" in text and "level: 0.9" not in text, text[:300]
assert codec.effort == 0.0
print(len(items), "ok")
"""


def test_real_codec_scorer_and_datum_in_the_gym_venv(tmp_path, data):
    """In the gym venv's own process (bundled tokenizer, no network): the scorer asks for, and reads back, exactly row
    `choice_pos - 1` of a response whose every row holds different values, and returns the exact probabilities of that
    row (cookbook `sample_decision`, decision.py:34/:45); a NaN row and a missing cell are errors; the training datum
    is the cookbook's own, with weight 1.0 solely on the answer-token position, rendered once, at thinking effort 0.
    Skips without the gym venv."""
    if not GYM_PYTHON.exists():
        pytest.skip("gym venv not present")
    items = [i for s in c1.build_eval_slices(data, 4, 0).values() for i in s[:2]]
    env = {"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "TINKER_TELEMETRY": "0", "PYTHONNOUSERSITE": "1"}
    r = subprocess.run([str(GYM_PYTHON), "-I", "-B", "-c", VENV_SCRIPT, str(GYM / "c1_train.py")], input=json.dumps(items),
                       capture_output=True, text=True, env=env, timeout=240, cwd=str(tmp_path))
    if r.returncode != 0 and "ModuleNotFoundError" in r.stderr:
        pytest.skip("tinker / cookbook not importable in the gym venv: " + r.stderr[-200:])
    assert r.returncode == 0, r.stderr[-1500:]
    assert r.stdout.strip().endswith("ok")


# ---- Repair 25: tests for the survivors of the full mutant run on 706ac1a ----

def test_a_folder_with_only_a_download_record_is_c0_evidence_that_needs_a_booking(tmp_path):
    """Survivor c0_evidence_download_record_ignored: download.json alone (no checkpoint_path.txt, no log) is a checkpoint record."""
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = runs / "c0-dl"
    d.mkdir()
    (d / "download.json").write_text("{}")
    assert c1._c0_evidence(d) == "post_open"
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "c0-dl" in msg and "paid backend opened (download.json)" in msg, msg
    backend = FakeBackend()
    backend.run_dir = runs / "c1-b"
    code = c1.main(["--mode", "bench", "--run-id", "c1-b", "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL],
                   backend=backend, environ=ENV, cwd=tmp_path, runs_dir=runs, git=GIT)
    assert code == c1.EXIT_REFUSED and backend.opened == 0                                  # the paid backend never opens
    (d / "train.log").write_text(_c0_line(FREE))                                             # a free log vouches for the record: the way back
    assert c1._c0_evidence(d) is None and c1.folders_vs_ledger(runs, ledger) is None


def test_a_checkpoint_only_folder_closes_the_gate_and_cannot_be_cleared_past(tmp_path, capsys):
    """Pins the behaviour behind the equivalent survivors folders_none_checkpoint_ignored and money_checkpoint_ignored: a folder
    with only checkpoint_path.txt is closed by the C0 evidence rule, in the gate, the clear loop and the never-spent test."""
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = runs / "c1-ck"
    d.mkdir()
    (d / "checkpoint_path.txt").write_text("tinker://x\n")
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "c1-ck" in msg and "paid backend opened (checkpoint_path.txt)" in msg, msg
    orph = _orphan(tmp_path, "c1-target")
    capsys.readouterr()
    assert _clear(tmp_path, "c1-target")[0] == c1.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "c1-ck" in err and "which is not booked in the ledger" in err and "nothing is cleared" in err, err
    assert (orph / "prereg.json").exists()
    (orph / "checkpoint_path.txt").write_text("tinker://y\n")                               # a checkpoint next to the target itself
    assert c1._only_a_never_spent_run(orph, PAID) is False and c1._never_spent(orph) is False


def test_a_planted_free_prereg_over_c0_paid_evidence_gets_the_next_to_its_prereg_remedy(tmp_path):
    """Survivor remedy_hybrid_paid_prereg_only: the hybrid remedy covers a FREE (planted) prereg too, not only a paid one."""
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = _c0_folder(runs, "c0-hy", model=PAID)
    _plant_free_prereg(d)
    assert c1._folder_status(d)[0] == "free"
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "next to its prereg.json, so it cannot be cleared as an orphan" in msg, msg
    assert "adopt-folder --run-id c0-hy" in msg and "clear-orphan" not in msg, msg


def test_a_train_log_that_is_not_a_plain_file_is_unreadable_and_is_never_opened(tmp_path):
    """Survivor c0_status_not_a_file_ok: a FIFO named train.log must be judged unreadable from its type alone. The writer thread
    would hand a free model line to anyone who opened it, so the old code (which opened it) would call the folder free."""
    import threading
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = runs / "c0-fifo"
    d.mkdir()
    (d / "tasks.jsonl").write_text("{}\n")
    os.mkfifo(d / "train.log")

    errors = []
    ready = threading.Event()

    def feeder():
        try:
            ready.set()                                                                      # (the next line blocks in open())
            with open(d / "train.log", "w") as fh:                                          # blocks until somebody opens the read end
                fh.write(_c0_line(FREE))
        except BaseException as exc:                                                         # (a reader that opened and closed: BrokenPipe)
            errors.append(exc)
    t = threading.Thread(target=feeder, daemon=True)
    t.start()
    assert ready.wait(5)
    time.sleep(0.3)                                                                          # the writer is now parked inside open()
    try:
        assert c1._c0_status(d) == ("unreadable", None)
        msg = c1.folders_vs_ledger(runs, ledger)
        assert msg and "c0-fifo" in msg, msg
        t.join(0.5)
        assert t.is_alive() and not errors, ("the log was opened (a waiting writer was released or broken)", errors)
    finally:
        fd = os.open(d / "train.log", os.O_RDONLY | os.O_NONBLOCK)                           # release the feeder if nothing opened it
        t.join(10)
        os.read(fd, 4096)
        os.close(fd)
    assert not t.is_alive()


def test_a_free_model_that_only_the_price_table_knows_is_free_in_a_c0_log(tmp_path, monkeypatch):
    """Survivor free_ids_c0_only: the free list is C0's allowlist PLUS every free row of the price table. (Today the two are the
    same set, so the table gets a second free row here.)"""
    monkeypatch.setitem(c1.PRICES, "acme/free-extra", c1.Price(prefill=0.0, cached=0.0, sample=0.0, train=0.0))
    assert "acme/free-extra" not in c1.c0().FREE_MODEL_IDS and not c1.is_paid("acme/free-extra")
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = _c0_folder(runs, "c0-fx", model="acme/free-extra")
    assert c1._c0_status(d) == ("free", "acme/free-extra") and c1._c0_evidence(d) is None
    assert c1.folders_vs_ledger(runs, ledger) is None
    (d / "train.log").write_text(_c0_line("acme/unknown-paid"))                              # a model nobody lists is not free
    assert c1._c0_status(d)[0] == "paid" and c1.folders_vs_ledger(runs, ledger)


def test_a_nested_run_folder_inside_the_clear_target_closes_clear_orphan_at_any_depth(tmp_path, capsys):
    """Survivor clear_scan_skips_nested_below_target, and the real gap behind it: a FRESH orphan (nothing but its prereg) was skipped
    whole by the gate scan, so a run folder nested inside it let the clearing go ahead and left the gate closed on the next
    command. clear-orphan refuses whenever the gate would, for what sits inside the target too, at any depth, with nothing written."""
    def fresh(orph):
        pass

    def finished(orph):                                                       # not "fresh own" any more: a final.json (spent 0)
        (orph / "final.json").write_text(json.dumps({"status": "refused: spend ledger: killed", "spent_usd": 0.0, "steps": 0, "eval_points": 0}))

    def paid_inner(inner):
        (inner / "prereg.json").write_text(json.dumps({"base_model": PAID}))

    def deep_inner(inner):                                                    # the run files are two folders further down
        (inner / "a" / "b").mkdir(parents=True)
        (inner / "a" / "b" / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 3.0}) + "\n")

    def hostile_inner(inner):                                                 # a name with control characters: escaped in the message
        paid_inner(inner)
    layouts = (("fresh orphan, paid prereg nested", fresh, "inner", paid_inner),
               ("finished orphan, paid prereg nested", finished, "inner", paid_inner),
               ("fresh orphan, cost line three folders down", fresh, "inner", deep_inner),
               ("fresh orphan, nested folder with an odd name", fresh, "in ner;x", hostile_inner))
    for n, (label, shape, name, make_inner) in enumerate(layouts):
        case = tmp_path / f"n{n}"
        _healthy(case)
        orph = _orphan(case, "c1-target")
        shape(orph)
        inner = orph / name
        inner.mkdir()
        make_inner(inner)
        ledger = _ledger(case)
        before = (ledger.read_bytes(), _bak(case).read_bytes(), c1.pin_path(ledger).read_bytes())
        capsys.readouterr()
        assert _clear(case, "c1-target")[0] == c1.EXIT_REFUSED, label
        err = capsys.readouterr().err
        assert "the gate is closed on another entry" in err and "nested folder" in err and "nothing is cleared" in err, (label, err)
        assert "in ner;x" not in err and "\n" not in err.rstrip("\n"), (label, err)                   # escaped, one line
        assert (ledger.read_bytes(), _bak(case).read_bytes(), c1.pin_path(ledger).read_bytes()) == before, label
        assert (orph / "prereg.json").exists() and not (orph / "prereg.json.cleared").exists(), label
        assert c1.folders_vs_ledger(case / "runs", ledger), label                                     # the gate agrees: it is closed
        shutil_rm(inner)                                                                              # the way back
        assert _clear(case, "c1-target")[0] == 0 and c1.folders_vs_ledger(case / "runs", ledger) is None, label


def test_clear_orphan_scan_does_not_skip_the_targets_own_folder_so_a_link_to_it_inside_another_folder_is_a_second_path(tmp_path, capsys):
    """Survivor clear_scan_skips_the_targets_own_insides (full mutant run on e229f9a): the clear-orphan scan looks at the target's own fresh
    folder like any other one (only the filter `rel != run_id` ignores the target's own scan entry). Layout: runs/d-archive/lnk -> ../c1-target. The scan
    reaches c1-target first and records it, so lnk is "a folder already reached by another path"; if the scan skipped the target
    (skip=run_id) nothing would be recorded and lnk would be judged as a paid run with no line instead. Either way nothing is cleared
    (a nested entry always blocks); the words differ, and the real one is the second-path sentence. With the link gone the clearing goes
    ahead. (A link directly in runs/ does not tell them apart: a link to a never-spent orphan counts as another plain orphan.)"""
    _healthy(tmp_path)
    runs = tmp_path / "runs"
    orph = _orphan(tmp_path, "c1-target")
    (runs / "d-archive").mkdir()
    (runs / "d-archive" / "lnk").symlink_to(orph)
    ledger = _ledger(tmp_path)
    before = (ledger.read_bytes(), _bak(tmp_path).read_bytes(), c1.pin_path(ledger).read_bytes())
    capsys.readouterr()
    assert _clear(tmp_path, "c1-target")[0] == c1.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "the gate is closed on another entry" in err and "already reached by another path" in err and "nothing is cleared" in err, err
    assert (ledger.read_bytes(), _bak(tmp_path).read_bytes(), c1.pin_path(ledger).read_bytes()) == before
    assert (orph / "prereg.json").exists() and not (orph / "prereg.json.cleared").exists()
    (runs / "d-archive" / "lnk").unlink()                                                         # the way back
    assert _clear(tmp_path, "c1-target")[0] == 0 and (orph / "prereg.json.cleared").exists()


def test_the_clear_orphan_loop_names_each_other_folder_problem_before_the_gate_scan_does(tmp_path, capsys):
    """Survivors co_other_paid_folder_ignored, co_other_money_ignored, co_unreadable_other_ignored. The loop and the gate scan both
    refuse, so only the loop's own wording tells them apart: each layout must be refused by the loop's check, with nothing changed."""
    def paid_spent(runs):                                  # (a free-looking log vouches for the file: only the paid-prereg rule decides)
        d = runs / "c1-spent"
        d.mkdir()
        (d / "prereg.json").write_text(json.dumps({"base_model": PAID}))
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 1.0}) + "\n")
        (d / "train.log").write_text(_c0_line(FREE, "c1-spent"))
        return d

    def none_money(runs):                                  # (a free log vouches for the file, so only the money rule decides)
        d = runs / "c1-money"
        d.mkdir()
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 1.0}) + "\n")
        (d / "train.log").write_text(_c0_line(FREE, "c1-money"))
        return d

    def free_money(runs):
        d = runs / "c1-fmoney"
        d.mkdir()
        (d / "prereg.json").write_text(json.dumps({"base_model": FREE}))
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 1.0}) + "\n")
        (d / "train.log").write_text(_c0_line(FREE, "c1-fmoney"))
        return d

    def garbled(runs):
        d = runs / "c1-garbled"
        d.mkdir()
        (d / "prereg.json").write_text("{not json")
        return d
    cases = (("a paid folder with spend, not in the ledger", paid_spent, "used a paid model, shows spend and is not in the ledger"),
             ("a folder without a prereg that shows real spend", none_money, "shows real spend and is not in the ledger"),
             ("a free-prereg folder that shows real spend", free_money, "shows real spend and is not in the ledger"),
             ("a folder whose prereg cannot be parsed", garbled, "cannot be read or listed (an unreadable prereg or folder)"))
    for n, (label, make, want) in enumerate(cases):
        case = tmp_path / f"l{n}"
        _healthy(case)
        orph = _orphan(case, "c1-target")
        other = make(case / "runs")
        ledger = _ledger(case)
        before = (ledger.read_bytes(), _bak(case).read_bytes(), c1.pin_path(ledger).read_bytes())
        capsys.readouterr()
        assert _clear(case, "c1-target")[0] == c1.EXIT_REFUSED, label
        err = capsys.readouterr().err
        assert want in err and other.name in err and "nothing is cleared" in err, (label, err)
        assert "the gate is closed on another entry" not in err, (label, err)                # the LOOP refused, not the later scan
        assert (ledger.read_bytes(), _bak(case).read_bytes(), c1.pin_path(ledger).read_bytes()) == before and (orph / "prereg.json").exists(), label


def test_a_reservation_that_is_partly_done_says_so_in_the_run_status_and_log_not_refused(tmp_path, monkeypatch, capsys):
    """Survivor partial_reservation_status_says_refused: when the reservation's append landed but could not be taken back, the run's
    final.json status and train.log say 'partly done', never 'refused' (the exception text alone says PARTLY DONE in capitals)."""
    _healthy(tmp_path)
    monkeypatch.setattr(c1, "APPEND_TEST_HOOK", _hook_failing("fsync"))
    monkeypatch.setattr(c1.os, "truncate", lambda *a, **k: (_ for _ in ()).throw(OSError(5, "cannot truncate (injected)")))
    code, backend, run_dir = go(tmp_path, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL], run_id="c1-after")
    monkeypatch.undo()
    capsys.readouterr()
    assert code == c1.EXIT_PARTIAL and backend.opened == 0
    status = json.loads((run_dir / "final.json").read_text())["status"]
    assert status.startswith("partly done: spend ledger: ") and "refused" not in status.split("PARTLY DONE")[0], status
    log = (run_dir / "train.log").read_text()
    assert "partly done: spend ledger: " in log and "refused: spend ledger" not in log, log
    # and a plain refusal (the bytes were taken back) still says refused
    case = tmp_path / "plain"
    _healthy(case)
    monkeypatch.setattr(c1, "APPEND_TEST_HOOK", _hook_failing("fsync"))
    code, backend, run_dir = go(case, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL], run_id="c1-after")
    monkeypatch.undo()
    assert code == c1.EXIT_REFUSED
    assert json.loads((run_dir / "final.json").read_text())["status"].startswith("refused: spend ledger: ")


# ---- Repair 26: the evidence table, case-insensitive markers, regular-file reads, the close writer, the pin order ----

@contextlib.contextmanager
def _within(seconds):
    """Fail (instead of hanging the suite) when the body takes longer than `seconds`: a FIFO read blocks forever."""
    import signal

    def boom(*_a):
        raise AssertionError(f"timed out after {seconds}s: a run-folder read blocked")
    old = signal.signal(signal.SIGALRM, boom)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_every_file_the_trainer_writes_into_a_run_folder_is_in_the_evidence_table():
    """Repair 26 (A): the evidence rules read RUN_FOLDER_WRITES. Walk the trainer's source (ast) for every `run_dir / "<name>"`
    and fail if a written name is missing from the table, or a table entry is never written."""
    import ast
    tree = ast.parse(Path(c1.__file__).read_text(encoding="utf-8"))
    written = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and isinstance(node.left, ast.Name)
                and node.left.id == "run_dir" and isinstance(node.right, ast.Constant) and isinstance(node.right.value, str)):
            written.add(node.right.value)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "run_dir"):
            written.update(a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str))
    assert written, "the walk found no run-folder file at all"
    assert written <= set(c1.RUN_FOLDER_WRITES), f"written but not in RUN_FOLDER_WRITES: {sorted(written - set(c1.RUN_FOLDER_WRITES))}"
    assert set(c1.RUN_FOLDER_WRITES) <= written, f"in the table but never written: {sorted(set(c1.RUN_FOLDER_WRITES) - written)}"
    assert {k for k, _p in c1.RUN_FOLDER_WRITES.values()} <= {"prereg", "log", "money", "spend", "inert"}
    assert all(isinstance(p, bool) for _k, p in c1.RUN_FOLDER_WRITES.values())
    # the post_open flag of every entry matches where its write site sits relative to backend.open() in `run`
    run_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run")
    open_line = next(n.lineno for n in ast.walk(run_fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                     and n.func.attr == "open" and isinstance(n.func.value, ast.Name) and n.func.value.id == "backend")
    after = set()
    for node in ast.walk(run_fn):
        if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and isinstance(node.left, ast.Name) and node.left.id == "run_dir"
                and isinstance(node.right, ast.Constant) and node.right.value in c1.RUN_FOLDER_WRITES and node.lineno > open_line):
            after.add(node.right.value)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "write"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "metrics" and node.lineno > open_line):
            after.add("metrics.jsonl")                                                    # the metrics file is written line by line
    finish_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_finish")      # run() calls it last
    for node in ast.walk(finish_fn):
        if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and isinstance(node.left, ast.Name) and node.left.id == "run_dir"
                and isinstance(node.right, ast.Constant) and node.right.value == "final.json"):          # (_finish only READS the prereg)
            after.add(node.right.value)
    assert {n for n, (_k, p) in c1.RUN_FOLDER_WRITES.items() if p} == after, (
        "post_open flags disagree with the source order", sorted(after), sorted(n for n, (_k, p) in c1.RUN_FOLDER_WRITES.items() if p))
    assert "anti_gaming.json" not in after and {"bench_step0.json", "checkpoint_path.txt", "final.json", "metrics.jsonl"} <= after
    assert set(c1.RUN_FOLDER_MONEY_FIELDS) <= set(c1.RUN_FOLDER_WRITES) and all(
        c1.RUN_FOLDER_WRITES[n][0] in ("money", "spend") for n in c1.RUN_FOLDER_MONEY_FIELDS)
    assert set(c1.RUN_FOLDER_WRITES) <= set(c1.RUN_MARKERS)                             # every written name marks a run folder


def _bench_main(case, run_id="c1-b"):
    runs = case / "runs"
    backend = FakeBackend()
    backend.run_dir = runs / run_id
    code = c1.main(["--mode", "bench", "--run-id", run_id, "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL],
                   backend=backend, environ=ENV, cwd=case, runs_dir=runs, git=GIT)
    return code, backend


def test_a_paid_step0_record_or_money_on_eval_lines_keeps_the_gate_closed_and_the_backend_shut(tmp_path):
    """Repair 26 (A): bench_step0.json is written only after backend.open() and a paid eval; metrics eval / train_step lines carry
    spent_usd with no cost line; a negative final.json spend is still money. None of these may open the paid backend."""
    def write(d, name, obj):
        (d / name).write_text(json.dumps(obj))

    def step0(d):
        write(d, "bench_step0.json", {"model": PAID})

    def step0_anti(d):
        step0(d)
        write(d, "anti_gaming.json", {"pass": True})

    def step0_planted_free(d):
        step0(d)
        write(d, "prereg.json", {"base_model": FREE})

    def eval_spent(d):
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "eval", "step": 0, "spent_usd": 2.0}) + "\n")

    def eval_spent_free_prereg(d):
        eval_spent(d)
        write(d, "prereg.json", {"base_model": FREE})

    def train_spent(d):
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "train_step", "step": 1, "spent_usd": 3.0}) + "\n")

    def final_negative(d):
        write(d, "final.json", {"spent_usd": -1.0})

    def metrics_negative(d):
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": -1.0}) + "\n")
    layouts = {"bench_step0.json alone": (step0, True), "step0 next to anti_gaming.json": (step0_anti, True),
               "step0 under a planted free prereg": (step0_planted_free, True), "eval line with spent_usd, no cost line": (eval_spent, True),
               "eval spend under a free prereg": (eval_spent_free_prereg, True), "train_step line with spent_usd": (train_spent, True),
               "a negative final.json spend": (final_negative, False), "a negative cost line": (metrics_negative, False)}
    for n, (label, (make, adoptable)) in enumerate(layouts.items()):
        case = tmp_path / f"a{n}"
        _healthy(case)
        d = case / "runs" / "c1-x"
        d.mkdir()
        make(d)
        msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
        assert msg and "c1-x" in msg, (label, msg)
        code, backend = _bench_main(case)
        assert code == c1.EXIT_REFUSED and backend.opened == 0, (label, code)
        if adoptable:                                                                     # the way back: book it, the gate opens
            assert _adopt(case, "c1-x") == 0, label
            assert c1.folders_vs_ledger(case / "runs", _ledger(case)) is None, label
    # a FREE run's own step-0 report is vouched for by its free log: no booking needed
    case = tmp_path / "free"
    _healthy(case)
    d = case / "runs" / "c1-free"
    d.mkdir()
    (d / "train.log").write_text(_c0_line(FREE, "c1-free"))
    write(d, "prereg.json", {"base_model": FREE})
    write(d, "bench_step0.json", {"model": FREE, "spent_usd": 0.0, "step": 0})
    assert c1.folders_vs_ledger(case / "runs", _ledger(case)) is None


def test_clear_orphan_refuses_an_orphan_that_holds_a_paid_step0_record(tmp_path, capsys):
    _healthy(tmp_path)
    orph = _orphan(tmp_path, "c1-target")
    (orph / "bench_step0.json").write_text(json.dumps({"model": PAID}))
    ledger = _ledger(tmp_path)
    before = (ledger.read_bytes(), _bak(tmp_path).read_bytes(), c1.pin_path(ledger).read_bytes())
    capsys.readouterr()
    assert _clear(tmp_path, "c1-target")[0] == c1.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "shows spend or a checkpoint: not an orphan" in err, err
    assert (ledger.read_bytes(), _bak(tmp_path).read_bytes(), c1.pin_path(ledger).read_bytes()) == before
    assert c1._only_a_never_spent_run(orph, PAID) is False and c1._never_spent(orph) is False


def test_run_file_names_are_matched_without_regard_to_case(tmp_path):
    """Repair 26 (A): APFS is case-insensitive. A folder holding only `Train.log` naming the paid model is a run folder."""
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    d = runs / "c1-x"
    d.mkdir()
    (d / "Train.log").write_text(_c0_line(PAID, "c1-x"))
    if not os.path.lexists(d / "train.log"):
        pytest.skip("a case-sensitive file system: Train.log is not train.log here")
    assert c1._has_run_marker(["Train.log"]) and c1._has_run_marker(["PREREG.JSON"]) and not c1._has_run_marker(["notes.txt"])
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "c1-x" in msg and "paid model" in msg, msg
    code, backend = _bench_main(tmp_path)
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    shutil_rm(d)
    inner = runs / "c1-y" / "Inner"                                                    # and a nested folder with an upper-case marker
    inner.mkdir(parents=True)
    (inner / "Prereg.JSON").write_text(json.dumps({"base_model": PAID}))
    (runs / "c1-y" / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    msg = c1.folders_vs_ledger(runs, ledger)
    assert msg and "c1-y" in msg and "nested folder" in msg, msg


def test_a_model_value_padded_with_spaces_or_tabs_is_still_the_model(tmp_path):
    d = tmp_path / "c0-pad"
    d.mkdir()
    for pad in ("   ", "\t", " \t "):
        (d / "train.log").write_text(_c0_line(FREE) + _c0_line(PAID).replace("model=", "model=" + pad))
        assert c1._c0_status(d) == ("paid", PAID), repr(pad)
    (d / "train.log").write_text(_c0_line(FREE) + _c0_line(PAID).replace("model=" + PAID, "model="))   # an empty value
    assert c1._c0_status(d) == ("unreadable", None)


def test_a_fifo_named_like_a_run_file_never_hangs_a_reader_and_counts_as_spend(tmp_path):
    """Repair 26 (E): every read of a run-folder file checks for a regular file first (the descriptor is opened O_NONBLOCK)."""
    for name in ("metrics.jsonl", "final.json", "prereg.json", "train.log"):
        case = tmp_path / name.replace(".", "_")
        _healthy(case)
        d = case / "runs" / "c1-fifo"
        d.mkdir()
        if name != "prereg.json":
            (d / "prereg.json").write_text(json.dumps({"base_model": FREE}))
        os.mkfifo(d / name)
        with _within(20):
            if name in ("metrics.jsonl", "final.json"):
                assert c1._shows_money(d) is True and c1._never_spent(d) is False
            elif name == "prereg.json":
                assert c1._folder_status(d)[0] == "unreadable"
            else:                                                                        # a FIFO log: the free prereg must not vouch for it
                assert c1._c0_status(d)[0] == "unreadable" and c1._c0_evidence(d) == "unreadable"
            assert c1._final_status(d) is None
            msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
            assert msg and "c1-fifo" in msg, (name, msg)
            code, backend = _bench_main(case)
            assert code == c1.EXIT_REFUSED and backend.opened == 0
            assert c1.close_evidence(d, "free") is None or name == "train.log"            # (a log is not part of the close evidence)
    # a FIFO train.log in a CLEARED folder: the clean-orphan test must not read it before it knows it is a plain file
    case = tmp_path / "cleared"
    _healthy(case)
    d = _orphan(case, "c1-cl")
    (d / "prereg.json").rename(d / "prereg.json.cleared")
    os.mkfifo(d / "train.log")
    with open(_ledger(case), "a") as fh:
        fh.write(json.dumps({"event": "orphan_cleared", "run_id": "c1-cl", "model": PAID}) + "\n")
    _bak(case).write_bytes(_ledger(case).read_bytes())
    c1.write_pin(_ledger(case), update=True)
    with _within(20):
        assert c1._only_a_never_spent_run(d, PAID) is False
        msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
    assert msg and "c1-cl" in msg


def test_a_negative_amount_is_money_and_a_second_paid_model_in_a_cleared_log_is_not_covered(tmp_path, capsys):
    """Repair 26 (D): the verifier's two surviving mutants. `spent != 0` must not become `spent > 0`; a train.log naming the
    cleared model AND another paid id is not a clean never-spent run (`ids <= {model}`, not `ids & {model}`)."""
    d = tmp_path / "c1-neg"
    d.mkdir()
    (d / "final.json").write_text(json.dumps({"spent_usd": -2.5}))
    assert c1._shows_money(d, free=True) is True and c1._never_spent(d) is False
    (d / "final.json").write_text(json.dumps({"status": "refused: spend ledger: x", "spent_usd": 0.0, "steps": 0, "eval_points": 0}))
    assert c1._shows_money(d, free=True) is False and c1._never_spent(d) is True
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "prereg", "usd": -0.5}) + "\n")
    assert c1._shows_money(d, free=True) is True
    # two paid ids in the log of the clear target
    _healthy(tmp_path / "two")
    case = tmp_path / "two"
    orph = _orphan(case, "c1-target")
    (orph / "train.log").write_text(_c0_line(PAID, "c1-target") + _c0_line("acme/other-paid", "c1-target"))
    ledger = _ledger(case)
    before = (ledger.read_bytes(), _bak(case).read_bytes(), c1.pin_path(ledger).read_bytes())
    assert c1._only_a_never_spent_run(orph, PAID) is False
    capsys.readouterr()
    assert _clear(case, "c1-target")[0] == c1.EXIT_REFUSED
    assert "nothing was changed" in capsys.readouterr().err
    assert (ledger.read_bytes(), _bak(case).read_bytes(), c1.pin_path(ledger).read_bytes()) == before
    # and a legacy clearing line does not cover such a folder at the gate
    with open(ledger, "a") as fh:
        fh.write(json.dumps({"event": "orphan_cleared", "run_id": "c1-target", "model": PAID}) + "\n")
    _bak(case).write_bytes(ledger.read_bytes())
    c1.write_pin(ledger, update=True)
    msg = c1.folders_vs_ledger(case / "runs", ledger)
    assert msg and "c1-target" in msg, msg


def test_a_close_that_landed_but_whose_backup_or_pin_step_failed_is_partly_done_exit_4(tmp_path, monkeypatch, capsys):
    """Repair 26 (B): once the close line is in the ledger the run is PARTLY DONE (exit 4), never 'could not be written' + INVALID."""
    for n, (patch_name, wording) in enumerate((("backup_ledger", "CLOSE line WAS written"), ("update_pin", "CLOSE line WAS written"))):
        case = tmp_path / f"b{n}"
        _healthy(case)
        real = getattr(c1, patch_name)
        calls = []

        def failing(*a, **k):
            calls.append(1)
            if len(calls) >= 2:                                                       # the close's own call (the reservation's came first)
                raise OSError(5, "I/O error (injected)")
            return real(*a, **k)
        monkeypatch.setattr(c1, patch_name, failing)
        code, backend, run_dir = go(case, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL], run_id="c1-after")
        monkeypatch.undo()
        err = capsys.readouterr().err
        assert "PARTLY DONE" in err and wording in err, (patch_name, err)                  # the exit-4 wording also goes to stderr
        recs = lines(_ledger(case))
        assert recs[-1]["event"] == "close" and recs[-1]["run_id"] == "c1-after", (patch_name, recs[-1])     # the line IS there
        assert code == c1.EXIT_PARTIAL == 4, (patch_name, code)
        final = json.loads((run_dir / "final.json").read_text())
        assert final["exit_code"] == 4 and wording in final["ledger_partial"] and "PARTLY DONE" in final["ledger_partial"], final
        assert final["status"] != "INVALID_LEDGER" and not final.get("ledger_failed") and final["verdict"] == "BENCH ONLY: no gates", final
        log = (run_dir / "train.log").read_text()
        assert "PARTLY DONE" in log and "could not be written" not in log, log
    # a close whose bytes land as a half line: exit 4, and the wording says so
    case = tmp_path / "half"
    _healthy(case)
    n_writes = []

    def hook(stage, path):
        if stage == "write":
            n_writes.append(1)
        if stage == "fsync" and len(n_writes) >= 2:
            with open(path, "r+b") as fh:
                fh.truncate(os.path.getsize(path) - 7)
            raise OSError(5, "I/O error (injected)")
    monkeypatch.setattr(c1, "APPEND_TEST_HOOK", hook)
    monkeypatch.setattr(c1.os, "truncate", lambda *a, **k: (_ for _ in ()).throw(OSError(5, "cannot truncate (injected)")))
    code, backend, run_dir = go(case, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL], run_id="c1-after")
    monkeypatch.undo()
    assert code == c1.EXIT_PARTIAL
    assert "half line" in json.loads((run_dir / "final.json").read_text())["ledger_partial"]
    # and a close that fails BEFORE anything landed is still exit 1 / INVALID (the old, true wording)
    case = tmp_path / "before"
    _healthy(case)
    seen_writes = []

    def hook_before(stage, path):
        if stage == "write":
            seen_writes.append(1)
            if len(seen_writes) >= 2:                                                  # the close's append: nothing landed
                raise OSError(5, "I/O error (injected)")
    monkeypatch.setattr(c1, "APPEND_TEST_HOOK", hook_before)
    code, backend, run_dir = go(case, ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL], run_id="c1-after")
    monkeypatch.undo()
    assert code == c1.EXIT_ERROR and json.loads((run_dir / "final.json").read_text())["status"] == "INVALID_LEDGER"


def _tree(root):
    """Every file and folder under `root` with its bytes: what a refusal must leave exactly as it found it."""
    out = {}
    for p in sorted(Path(root).rglob("*")):
        rel = str(p.relative_to(root))
        out[rel] = None if p.is_dir() else p.read_bytes()
    return out


def test_no_refusal_path_writes_a_pin_a_lock_or_a_temp_file(tmp_path, monkeypatch, capsys):
    """Repair 26 (C): a live install with a healthy, UNPINNED ledger. Every refusal leaves the whole tree byte-identical."""
    ledger = _ledger(tmp_path)
    _seed(tmp_path, _close("old", 64.5, 0.5))
    (tmp_path / "runs" / "c1-dup").mkdir()
    (tmp_path / "runs" / "c1-dup" / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    base = ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "1", *RES0, *SMALL]
    refusals = {
        "an existing run folder": (base, "c1-dup"),
        "over the owner's cap": (["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "25", *RES0, *SMALL], "c1-new"),
        "a bad run id": (base, "../escape"),
        "the default ledger named explicitly": ([*base, "--spend-ledger", str(ledger)], "c1-new"),
    }
    for label, (argv, run_id) in refusals.items():
        before = _tree(tmp_path)
        capsys.readouterr()
        backend = FakeBackend()
        code = c1.main(["--run-id", run_id, *argv], backend=backend, environ=ENV, cwd=tmp_path, runs_dir=tmp_path / "runs", git=GIT)
        assert code == c1.EXIT_REFUSED and backend.opened == 0, (label, code)
        assert _tree(tmp_path) == before, label
        assert not (tmp_path / "spend_ledger.pin").exists() and not list(tmp_path.rglob("*.lock")) and not list(tmp_path.rglob("*.tmp")), label
    # a pin that cannot be renamed into place: a refusal that leaves no .pin.tmp and no run folder behind
    before = _tree(tmp_path)
    real = os.replace
    monkeypatch.setattr(c1.os, "replace", lambda src, dst, *a, **k: (_ for _ in ()).throw(OSError(5, "I/O error (injected)"))
                        if str(dst).endswith(".pin") else real(src, dst, *a, **k))
    capsys.readouterr()
    code, backend, run_dir = go(tmp_path, base, run_id="c1-new")
    monkeypatch.undo()
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "refused:" in err, (code, err)
    assert not list(tmp_path.rglob("*.pin.tmp")) and not run_dir.exists() and not (tmp_path / "spend_ledger.pin").exists()
    after = _tree(tmp_path)
    assert {k: v for k, v in after.items() if not k.endswith(".lock")} == before              # byte-identical, but for an EMPTY lock file at most
    assert all(v == b"" for k, v in after.items() if k.endswith(".lock"))


# ---- Repair 27: post-open files are spend by presence, whatever they hold ----

def test_a_metrics_or_final_file_with_no_money_field_is_still_spend_after_the_open(tmp_path):
    """Repair 27 (1): the writer's real train_step line carries no spend field, an eval line may not either. Every file written after
    backend.open() is a spend record by its presence; only a prereg metrics line and the report of a run refused before the open
    are proven to be from before it."""
    train_line = {"kind": "train_step", "step": 1, "epoch": 0, "n": 4, "tokens": 10, "metrics": {"loss:sum": 1.0}}

    def metrics(*recs):
        return lambda d: (d / "metrics.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs))
    layouts = {
        "a train_step line, the way the writer writes it": metrics(train_line),
        "an eval line with no spend field": metrics({"kind": "eval", "step": 0}),
        "an eval_selected line": metrics({"kind": "eval_selected", "step": 0}),
        "a prereg line and then an eval line": metrics({"kind": "prereg", "sha256": "x"}, {"kind": "eval", "step": 0}),
        "a line of an unknown kind": metrics({"kind": "mystery"}),
        "a line that is not an object": lambda d: (d / "metrics.jsonl").write_text("[1, 2]\n"),
        "a final.json with an eval point and no spend": lambda d: (d / "final.json").write_text(json.dumps({"spent_usd": 0.0, "eval_points": 1})),
        "a final.json with steps and no spend": lambda d: (d / "final.json").write_text(json.dumps({"spent_usd": 0.0, "steps": 3})),
        "a free_log.jsonl alone": lambda d: (d / "free_log.jsonl").write_text(json.dumps({"event": "close"}) + "\n"),
        "a bench_step0.json alone": lambda d: (d / "bench_step0.json").write_text(json.dumps({"model": FREE, "spent_usd": 0.0})),
    }
    for n, (label, make) in enumerate(layouts.items()):
        case = tmp_path / f"p{n}"
        _healthy(case)
        d = case / "runs" / "c1-x"
        d.mkdir()
        make(d)
        assert c1._post_open_records(d), label
        msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
        assert msg and "c1-x" in msg, (label, msg)
        code, backend = _bench_main(case)
        assert code == c1.EXIT_REFUSED and backend.opened == 0, (label, code)
        if "not an object" not in label:                                                         # (an unreadable line cannot be booked, only repaired)
            assert _adopt(case, "c1-x") == 0 and c1.folders_vs_ledger(case / "runs", _ledger(case)) is None, label   # booked: the way back
        # ... or vouched for by a free train.log (a free run writes all of them)
        free = tmp_path / f"pf{n}"
        _healthy(free)
        d2 = free / "runs" / "c1-x"
        d2.mkdir()
        make(d2)
        (d2 / "train.log").write_text(_c0_line(FREE, "c1-x"))
        (d2 / "prereg.json").write_text(json.dumps({"base_model": FREE}))
        if "not an object" not in label:                                              # (a line that is no object is spend even then)
            assert c1.folders_vs_ledger(free / "runs", _ledger(free)) is None, label
    # what is proven to be from BEFORE the open is not spend
    d = tmp_path / "pre"
    d.mkdir()
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "prereg", "sha256": "x"}) + "\n")
    (d / "final.json").write_text(json.dumps({"status": "refused: spend ledger: killed", "spent_usd": 0.0, "steps": 0, "eval_points": 0}))
    (d / "anti_gaming.json").write_text(json.dumps({"pass": True}))
    assert c1._post_open_records(d) == [] and c1._never_spent(d) is True and c1._shows_money(d) is False


def test_a_money_field_that_is_not_exactly_zero_or_a_line_that_is_not_an_object_is_spend_even_under_a_free_log(tmp_path):
    """Repair 27 (3): the money fields are checked on top of the presence rule. With a free log vouching, only the money rules decide."""
    bad = {"a string amount": {"kind": "prereg", "usd": "0.5"}, "a string spend": {"kind": "prereg", "spent_usd": "0"},
           "a boolean amount": {"kind": "prereg", "usd": True}, "a null amount": {"kind": "prereg", "usd": None},
           "a negative amount": {"kind": "prereg", "usd": -0.5}, "a positive amount": {"kind": "prereg", "spent_usd": 0.5}}
    for n, (label, rec) in enumerate(list(bad.items()) + [("a line that is not an object", [0.5])]):
        case = tmp_path / f"m{n}"
        _healthy(case)
        d = case / "runs" / "c1-v"
        d.mkdir()
        (d / "prereg.json").write_text(json.dumps({"base_model": FREE}))
        (d / "train.log").write_text(_c0_line(FREE, "c1-v"))
        (d / "metrics.jsonl").write_text(json.dumps(rec) + "\n")
        assert c1._shows_money(d, free=True) is True and c1._never_spent(d) is False, label
        msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
        assert msg and "c1-v" in msg, (label, msg)
    case = tmp_path / "zero"                                                                      # the control: exact zeros pass
    _healthy(case)
    d = case / "runs" / "c1-v"
    d.mkdir()
    (d / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    (d / "train.log").write_text(_c0_line(FREE, "c1-v"))
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.0, "spent_usd": 0}) + "\n")
    assert c1.folders_vs_ledger(case / "runs", _ledger(case)) is None


def test_a_pin_refusal_never_unlinks_the_lock_file(tmp_path, monkeypatch, capsys):
    """Repair 27 (3, 4): lock ownership comes from the creating open (O_EXCL), never from an earlier existence check."""
    base = ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "1", *RES0, *SMALL]
    real = os.replace
    fail_pin = lambda src, dst, *a, **k: ((_ for _ in ()).throw(OSError(5, "I/O error (injected)")) if str(dst).endswith(".pin")
                                           else real(src, dst, *a, **k))
    for label, pre_existing in (("a lock that was already there", True), ("no lock before", False)):
        case = tmp_path / ("had" if pre_existing else "none")
        _seed(case, _close("old", 20.0, 0.5))
        lock = case / "runs" / "spend_ledger.lock"
        if pre_existing:
            lock.write_text("someone's lock")
        before = _tree(case)
        monkeypatch.setattr(c1.os, "replace", fail_pin)
        capsys.readouterr()
        code, backend, run_dir = go(case, base, run_id="c1-new")
        monkeypatch.undo()
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and not run_dir.exists(), (label, code)
        after = _tree(case)
        if pre_existing:
            assert after == before and lock.read_text() == "someone's lock", label                 # never unlinked, never touched
        else:
            assert {k: v for k, v in after.items() if not k.endswith(".lock")} == before, label
            assert all(v == b"" for k, v in after.items() if k.endswith(".lock")), label            # at most an EMPTY lock file


def test_a_failed_backup_rename_leaves_no_temp_file(tmp_path, monkeypatch):
    """Repair 27 (notes): backup_ledger removes its .bak.tmp when the rename fails."""
    _healthy(tmp_path)
    ledger = _ledger(tmp_path)
    real = os.replace
    monkeypatch.setattr(c1.os, "replace", lambda src, dst, *a, **k: ((_ for _ in ()).throw(OSError(5, "I/O error (injected)"))
                                                                      if str(dst).endswith(".bak") else real(src, dst, *a, **k)))
    with pytest.raises(OSError):
        c1.backup_ledger(ledger)
    monkeypatch.undo()
    assert not list(tmp_path.rglob("*.bak.tmp"))


# ---- Repair 28 ----

def _dir_with(tmp_path, name, files, run_id="c1-x"):
    case = tmp_path / name
    _healthy(case)
    d = case / "runs" / run_id
    d.mkdir()
    for fname, content in files.items():
        (d / fname).write_text(content if isinstance(content, str) else json.dumps(content))
    return case, d


def test_each_reason_for_unbooked_evidence_has_its_own_true_wording_at_every_site(tmp_path, capsys):
    """Repair 28 (1): post-open record / unreadable log / C0 pair / paid log. The words name what is really there; 'cannot be read'
    is said only for a real read failure. Sites: the gate, the blank-ledger reason (`ledger_missing_reason`) and clear-orphan."""
    kinds = {
        "post_open": ({"metrics.jsonl": {"kind": "train_step", "step": 1, "epoch": 0, "n": 4, "tokens": 10, "metrics": {"loss:sum": 1.0}}},
                      "metrics.jsonl", ["cannot be read"], "paid backend opened"),
        "post_open_final": ({"final.json": {"spent_usd": 0, "steps": 3, "eval_points": 1, "status": "bench done"}},
                            "final.json", ["cannot be read"], "paid backend opened"),
        "unreadable": ({"tasks.jsonl": "{}\n", "train.log": "garbage\n"}, None, [], "cannot be read or understood or tied to a free model"),
        "pair": ({"tasks.jsonl": "{}\n"}, None, ["cannot be read", "checkpoint record"], "tasks.jsonl without its train.log"),
        "paid": ({"tasks.jsonl": "{}\n", "train.log": _c0_line(PAID, "c1-x")}, None, ["cannot be read"], "evidence of a paid model"),
    }
    for n, (label, (files, named, never, want)) in enumerate(kinds.items()):
        case, d = _dir_with(tmp_path, f"w{n}", {k: v for k, v in files.items()})
        runs, ledger = case / "runs", _ledger(case)
        if label.startswith("post_open"):
            assert c1._c0_evidence(d) == "post_open"
        else:
            assert c1._c0_evidence(d) == label
        gate = c1.folders_vs_ledger(runs, ledger)
        assert gate and want in gate and all(w not in gate for w in never), (label, gate)
        if named:
            assert named in gate, (label, gate)                                       # the actual file is named
        # the blank-ledger reason
        blank, _bd = _dir_with(tmp_path, f"b{n}", {k: v for k, v in files.items()})
        (blank / "runs" / "spend_ledger.jsonl").write_text("")
        (blank / "runs" / "spend_ledger.jsonl.bak").unlink()
        why = c1.ledger_missing_reason(blank / "runs", _ledger(blank))
        assert why and want in why and all(w not in why for w in never), (label, why)
        # clear-orphan: the evidence in ANOTHER folder (the loop's wording) ...
        case2 = tmp_path / f"c{n}"
        _healthy(case2)
        _orphan(case2, "c1-target")
        other = case2 / "runs" / "c1-x"
        other.mkdir()
        for fname, content in files.items():
            (other / fname).write_text(content if isinstance(content, str) else json.dumps(content))
        capsys.readouterr()
        assert _clear(case2, "c1-target")[0] == c1.EXIT_REFUSED
        err = capsys.readouterr().err
        assert "c1-x" in err and want in err and all(w not in err for w in never), (label, err)
        # ... and in the target itself (a post-open file there is refused earlier, as "shows spend": not an orphan)
        if not label.startswith("post_open"):
            case3 = tmp_path / f"t{n}"
            _healthy(case3)
            orph = _orphan(case3, "c1-target")
            for fname, content in files.items():
                (orph / fname).write_text(content if isinstance(content, str) else json.dumps(content))
            capsys.readouterr()
            assert _clear(case3, "c1-target")[0] == c1.EXIT_REFUSED
            err = capsys.readouterr().err
            assert want in err and all(w not in err for w in never), (label, err)


def test_a_free_log_does_not_vouch_for_a_step0_report_that_names_a_paid_model_or_carries_money(tmp_path):
    """Repair 28 (2): bench_step0.json is read for its model and its money fields, like metrics.jsonl and final.json."""
    for label, rec in {"a paid model": {"model": PAID, "spent_usd": 0.0}, "money under a free model": {"model": FREE, "spent_usd": 3.0},
                       "nested money": {"model": FREE, "spent_usd": 0.0, "slices": {"a": {"cost": {"spent_usd": 0.5}}}},
                       "no model at all": {"spent_usd": 0.0}}.items():
        case, d = _dir_with(tmp_path, label.replace(" ", "_"), {"train.log": _c0_line(FREE, "c1-x"), "bench_step0.json": rec})
        assert c1._c0_evidence(d) is None and c1._shows_money(d, free=True) is True and c1._never_spent(d) is False, label
        msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
        assert msg and "c1-x" in msg, (label, msg)
        code, backend = _bench_main(case)
        assert code == c1.EXIT_REFUSED and backend.opened == 0, label
    case, d = _dir_with(tmp_path, "fine", {"train.log": _c0_line(FREE, "c1-x"), "bench_step0.json": {"model": FREE, "spent_usd": 0.0, "step": 0}})
    assert c1.folders_vs_ledger(case / "runs", _ledger(case)) is None                 # a real free run's report is fine


def test_nested_money_duplicate_keys_and_a_final_that_omits_its_proof_are_all_spend(tmp_path):
    """Repair 28 (3): money at any depth, a duplicate key, and a final.json that is pre-open only on explicit proof."""
    vouched = {"train.log": _c0_line(FREE, "c1-x"), "prereg.json": {"base_model": FREE}}
    lines = {
        "nested money": '{"kind": "prereg", "cost": {"usd": 5}}\n',
        "nested money in a list": '{"kind": "prereg", "rows": [{"spent_usd": 2}]}\n',
        "duplicate keys": '{"kind": "eval", "kind": "prereg", "usd": 2, "usd": 0}\n',
        "a duplicate prereg key": '{"kind": "prereg", "x": 1, "x": 2}\n',
    }
    for n, (label, text) in enumerate(lines.items()):
        case, d = _dir_with(tmp_path, f"l{n}", {**vouched, "metrics.jsonl": text})
        assert c1._shows_money(d, free=True) is True and c1._never_spent(d) is False, label
        assert c1.folders_vs_ledger(case / "runs", _ledger(case)), label
    pre = {"spent_usd": 0.0, "steps": 0, "eval_points": 0}
    finals = {"bench done without counters": {"status": "bench done", "spent_usd": 0}, "selected with zero spend": {"status": "selected", **pre},
              "download with zero spend": {"status": "download", **pre}, "done with zero counters": {"status": "done", **pre},
              "a refusal without its counters": {"status": "refused: anti-gaming precheck failed", "spent_usd": 0.0},
              "a refusal with a step": {"status": "refused: spend ledger: x", "spent_usd": 0.0, "steps": 1, "eval_points": 0},
              "no status": dict(pre), "a duplicate key": None}
    for n, (label, rec) in enumerate(finals.items()):
        text = '{"status": "refused: x", "status": "done", "spent_usd": 0, "steps": 0, "eval_points": 0}' if rec is None else json.dumps(rec)
        case, d = _dir_with(tmp_path, f"f{n}", {**vouched, "final.json": text})
        assert c1._post_open_records(d) == ["final.json"] or c1._shows_money(d, free=True), label
        assert c1._never_spent(d) is False, label
    for label, rec in {"an anti-gaming refusal": {"status": "refused: anti-gaming precheck failed", **pre},
                       "a ledger refusal": {"status": "refused: spend ledger: killed", **pre},
                       "a partial reservation": {"status": "partly done: spend ledger: PARTLY DONE x", **pre}}.items():
        _case, d = _dir_with(tmp_path, label.replace(" ", "_"), {"final.json": rec})
        assert c1._post_open_records(d) == [] and c1._never_spent(d) is True, label


def test_a_line_without_a_kind_a_dangling_symlink_and_an_unreadable_file_all_count_as_post_open(tmp_path):
    """Repair 28 (5): the three mutants the verifier could not run."""
    d = tmp_path / "nokind"
    d.mkdir()
    (d / "metrics.jsonl").write_text(json.dumps({"step": 0, "note": "no kind"}) + "\n")
    assert c1._post_open_records(d) == ["metrics.jsonl"]
    for name in ("bench_step0.json", "checkpoint_path.txt", "metrics.jsonl", "final.json", "free_log.jsonl"):
        d = tmp_path / ("dangling_" + name.replace(".", "_"))
        d.mkdir()
        (d / name).symlink_to(d / "nowhere")
        assert c1._post_open_records(d) == [name], name
        assert c1._never_spent(d) is False, name
    for label, name, content in (("a directory", "metrics.jsonl", None), ("garbled JSON", "metrics.jsonl", "{not json\n"),
                                 ("a line that is no object", "metrics.jsonl", "7\n"), ("garbled final", "final.json", "{"),
                                 ("final that is no object", "final.json", "[]")):
        d = tmp_path / label.replace(" ", "_")
        d.mkdir()
        if content is None:
            (d / name).mkdir()
        else:
            (d / name).write_text(content)
        assert c1._post_open_records(d) == [name], label
    d = tmp_path / "badutf8"
    d.mkdir()
    (d / "metrics.jsonl").write_bytes(b'{"kind": "prereg", "x": "\xff\xfe"}\n')
    assert c1._post_open_records(d) == ["metrics.jsonl"]


# ---- Repair 29 ----

def test_c0s_samples_and_metrics_files_are_post_open_records(tmp_path):
    """Finding 8: train.py writes samples.jsonl and metrics.json after its client sampled and stepped."""
    for name in ("samples.jsonl", "metrics.json"):
        case, d = _dir_with(tmp_path, name.replace(".", "_"), {name: '{"stepped": true}\n'}, run_id="c0-post")
        assert c1._post_open_records(d) == [name] and c1._never_spent(d) is False
        msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
        assert msg and "c0-post" in msg and name in msg, (name, msg)
        code, backend = _bench_main(case)
        assert code == c1.EXIT_REFUSED and backend.opened == 0, name
    case, d = _dir_with(tmp_path, "vouched", {"samples.jsonl": "", "metrics.json": "{}", "train.log": _c0_line(FREE, "c0-post")}, run_id="c0-post")
    assert c1.folders_vs_ledger(case / "runs", _ledger(case)) is None                     # a free C0 run is fine


def test_a_reused_run_id_is_refused_before_anything_is_written_and_a_partial_reservation_is_loud(tmp_path, monkeypatch, capsys):
    """Finding 1: --run-id already in the ledger -> exit 2 on stderr, nothing written; an open reservation's id is never reused (so no
    refused final.json can poison the gate); a reservation LedgerPartial prints PARTLY DONE on stderr, exits 4, and the gate does not
    call that run's final.json a finished paid run with a cut ledger."""
    base = ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL]
    case = tmp_path / "reuse"
    _seed(case, _close("c1-old", 1.0, 0.5))                                             # healthy but UNPINNED: a pin would show
    before = _tree(case)
    capsys.readouterr()
    code, backend, _rd = go(case, base, run_id="c1-old")
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "c1-old" in err and "already in the spend ledger" in err, (code, err)
    assert _tree(case) == before                                                          # no pin, no lock, no run folder
    case = tmp_path / "open"
    _seed(case, {**_reserve("c1-open", 5.0), "token": "o" * 32})
    _pin_seeded(case)
    code, backend, _rd = go(case, base, run_id="c1-open")
    assert code == c1.EXIT_REFUSED and not (case / "runs" / "c1-open").exists()
    assert c1.folders_vs_ledger(case / "runs", _ledger(case)) is None
    # a reservation that lands and then fails to refresh its backup
    case = tmp_path / "partial"
    _healthy(case)
    real = c1.backup_ledger
    monkeypatch.setattr(c1, "backup_ledger", lambda *a, **k: (_ for _ in ()).throw(OSError(5, "I/O error (injected)")))
    capsys.readouterr()
    code, backend, run_dir = go(case, base, run_id="c1-part")
    monkeypatch.setattr(c1, "backup_ledger", real)
    err = capsys.readouterr().err
    assert code == c1.EXIT_PARTIAL and "PARTLY DONE" in err and "c1-part" in err, (code, err)
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
    assert msg is None or "finished paid run" not in msg, msg
    # a refused final.json beside an OPEN reservation is no sign of a cut ledger either
    (run_dir / "final.json").write_text(json.dumps({"status": "refused: spend ledger: x", "spent_usd": 0.0, "steps": 0, "eval_points": 0}))
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
    assert msg is None or "finished paid run" not in msg, msg
    (run_dir / "final.json").write_text(json.dumps({"status": "done", "spent_usd": 1.0, "steps": 1, "eval_points": 1}))
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
    assert msg and "finished paid run" in msg                                              # a real finished run without its close still is


def test_unreadable_money_files_are_called_unreadable_not_paid_and_the_ledger_is_blamed_when_it_fails(tmp_path, capsys):
    """Finding 4: cases 1-5 of the verifier."""
    # 1/2: an unreadable metrics.jsonl under a free log, and with no prereg and no log
    for label, extra in (("free log", {"train.log": _c0_line(FREE, "c1-x"), "prereg.json": {"base_model": FREE}}), ("nothing else", {})):
        case, d = _dir_with(tmp_path, label.replace(" ", "_"), {**extra, "metrics.jsonl": "{truncated"})
        runs, ledger = case / "runs", _ledger(case)
        gate = c1.folders_vs_ledger(runs, ledger)
        assert gate and "cannot be read or understood (metrics.jsonl)" in gate and "shows a paid run" not in gate and "after the paid" not in gate, (label, gate)
        assert "repair it first" in gate and "do not remove it" in gate, (label, gate)
        blank, _bd = _dir_with(tmp_path, "blank_" + label.replace(" ", "_"), {**extra, "metrics.jsonl": "{truncated"})
        (blank / "runs" / "spend_ledger.jsonl").write_text("")
        (blank / "runs" / "spend_ledger.jsonl.bak").unlink()
        why = c1.ledger_missing_reason(blank / "runs", _ledger(blank))
        assert why and "cannot be read or understood (metrics.jsonl)" in why and "paid model" not in why, (label, why)
        other, _od = _dir_with(tmp_path, "clr_" + label.replace(" ", "_"), {**extra, "metrics.jsonl": "{truncated"})
        _orphan(other, "c1-target")
        capsys.readouterr()
        assert _clear(other, "c1-target")[0] == c1.EXIT_REFUSED
        err = capsys.readouterr().err
        assert "cannot be read or understood (metrics.jsonl)" in err and "paid backend opened" not in err and "real spend" not in err, (label, err)
    # 3: an unreadable LEDGER beside a valid pin blames the ledger, not the pin
    case = tmp_path / "pin"
    _healthy(case)
    _ledger(case).write_text("not json\n")
    problem = c1.pin_problem(_ledger(case))
    assert problem and "spend ledger" in problem and "spend_ledger.pin cannot be read" not in problem, problem
    # 4: the remedy text does not promise the whole run cap
    case = tmp_path / "cap"
    _healthy(case)
    _orphan(case, "c1-o")
    (case / "runs" / "spend_ledger.jsonl.bak").unlink()
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case)) or ""
    assert "whole run cap" not in msg and "books its whole" not in msg, msg


def test_two_real_refused_paid_orphans_can_be_cleared_one_after_the_other(tmp_path, capsys):
    """Finding 3: a real refused paid run leaves prereg + train.log naming the paid model + a pre-open metrics line + a refused final.json."""
    _healthy(tmp_path)
    for rid in ("c1-orph1", "c1-orph2"):
        d = _orphan(tmp_path, rid)
        (d / "train.log").write_text(_c0_line(PAID, rid))
        (d / "anti_gaming.json").write_text(json.dumps({"pass": True}))
        (d / "final.json").write_text(json.dumps({"status": "refused: spend ledger: killed", "spent_usd": 0.0, "steps": 0, "eval_points": 0}))
    capsys.readouterr()
    assert _clear(tmp_path, "c1-orph1")[0] == 0, capsys.readouterr().err
    assert _clear(tmp_path, "c1-orph2")[0] == 0
    assert c1.folders_vs_ledger(tmp_path / "runs", _ledger(tmp_path)) is None


def test_adopt_folder_books_at_least_what_the_gate_counts(tmp_path):
    """Finding 2: close_evidence reads bench_step0.json, uses strict JSON, finds money at any depth, counts eval spent_usd lines,
    and a final.json without its spend is incomplete (booked at the run cap), never 'spent 0'."""
    free_log = {"train.log": _c0_line(FREE, "c1-x"), "prereg.json": {"base_model": FREE}}
    cases = {
        "a step-0 report with spend": ({**free_log, "bench_step0.json": {"model": PAID, "spent_usd": 5.0}, "final.json": {"spent_usd": 0.0, "status": "done"}}, 5.0),
        "an eval line with spent_usd and a final without spend": ({"metrics.jsonl": json.dumps({"kind": "eval", "step": 0, "spent_usd": 8.0}) + "\n",
                                                                    "final.json": {"status": "bench done"}}, 8.0),
        "nested money": ({**free_log, "metrics.jsonl": json.dumps({"kind": "prereg", "cost": {"spent_usd": 6.0}}) + "\n"}, 6.0),
    }
    for n, (label, (files, at_least)) in enumerate(cases.items()):
        case, d = _dir_with(tmp_path, f"a{n}", files, run_id="c1-f2")
        ev = c1.close_evidence(d, "free" if "train.log" in files else "none")
        assert ev is not None and ev["recorded"] >= at_least, (label, ev)
        assert _adopt(case, "c1-f2") == 0 and lines(_ledger(case))[-1]["recorded_usd"] >= at_least, label
        assert c1.folders_vs_ledger(case / "runs", _ledger(case)) is None, label
    # duplicate keys are unreadable evidence, in prereg.json and final.json too
    case, d = _dir_with(tmp_path, "dup", {"prereg.json": '{"base_model": "%s", "base_model": "%s"}' % (PAID, FREE)}, run_id="c1-dup")
    assert c1._folder_status(d)[0] == "unreadable" and c1.folders_vs_ledger(case / "runs", _ledger(case))
    code, backend = _bench_main(case)
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    _c, d2 = _dir_with(tmp_path, "dupfinal", {"final.json": '{"status": "done", "status": "INVALID_LEDGER"}'}, run_id="c1-df")
    assert c1._final_status(d2) is None


def test_a_paid_log_with_no_prereg_is_never_covered_by_a_clearing(tmp_path):
    """Finding 5: c1_train.py's rule: a folder with a non-free model and NO prereg is never cleared."""
    case, d = _dir_with(tmp_path, "nopre", {"train.log": _c0_line(PAID, "c0-nopre")}, run_id="c0-nopre")
    with open(_ledger(case), "a") as fh:
        fh.write(json.dumps({"event": "orphan_cleared", "run_id": "c0-nopre", "model": PAID}) + "\n")
    _bak(case).write_bytes(_ledger(case).read_bytes())
    c1.write_pin(_ledger(case), update=True)
    assert c1._only_a_never_spent_run(d, PAID) is False
    assert c1.folders_vs_ledger(case / "runs", _ledger(case))
    code, backend = _bench_main(case)
    assert code == c1.EXIT_REFUSED and backend.opened == 0
    (d / "prereg.json.cleared").write_text(json.dumps({"base_model": PAID}))             # with its renamed prereg it IS a cleared orphan
    assert c1._only_a_never_spent_run(d, PAID) is True and c1.folders_vs_ledger(case / "runs", _ledger(case)) is None


def test_the_verifiers_proposed_mutants_have_tests(tmp_path):
    """Statuses that only a post-open path writes, a final without its spend, duplicate keys through _post_open_records, an unknown model."""
    pre = {"spent_usd": 0.0, "steps": 0, "eval_points": 0}
    for status in ("error: boom", "bench done", "done", "cost cap reached"):
        _c, d = _dir_with(tmp_path, "st_" + status.split()[0].strip(":"), {"final.json": {"status": status, **pre}})
        assert c1._post_open_records(d) == ["final.json"], status
    _c, d = _dir_with(tmp_path, "nospend", {"final.json": {"status": "refused: x", "steps": 0, "eval_points": 0}})
    assert c1._post_open_records(d) == ["final.json"]                                      # no explicit spend: not proof
    _c, d = _dir_with(tmp_path, "dupmetrics", {"metrics.jsonl": '{"kind": "eval", "kind": "prereg"}\n'})
    assert c1._post_open_records(d) == ["metrics.jsonl"]
    _c, d = _dir_with(tmp_path, "unknownmodel", {"train.log": _c0_line(FREE, "c1-x"), "bench_step0.json": {"model": "acme/unknown-paid", "spent_usd": 0.0}})
    assert c1._shows_money(d, free=True) is True


# ---- Repair 30 ----

_ZERO_FINAL = {"status": "done", "spent_usd": 0.0, "steps": 1, "eval_points": 1}
_FREE_FILES = {"train.log": _c0_line(FREE, "c1-x"), "prereg.json": {"base_model": FREE}}


def test_close_evidence_finds_the_same_money_the_gate_finds_and_books_it_exactly(tmp_path):
    """Finding 1: one money finder. Nested spent_usd in final.json, usd on any metrics line kind, a step-0 report that is no object
    or names a paid model with no money. Exact amounts, so a weaker finder fails."""
    D = c1.HARD_CAP_USD
    layouts = {
        "nested spend in final.json": ({**_FREE_FILES, "final.json": {**_ZERO_FINAL, "selected": {"spent_usd": 7.5}}}, "metered", 7.5),
        "nested usd on a prereg line": ({**_FREE_FILES, "final.json": _ZERO_FINAL,
                                         "metrics.jsonl": json.dumps({"kind": "prereg", "cost": {"usd": 5.0}}) + "\n"}, "metered", 5.0),
        "usd on an eval line": ({**_FREE_FILES, "final.json": _ZERO_FINAL,
                                 "metrics.jsonl": json.dumps({"kind": "eval", "step": 0, "usd": 6.0}) + "\n"}, "metered", 6.0),
        "spent_usd on an eval line": ({**_FREE_FILES, "final.json": _ZERO_FINAL,
                                       "metrics.jsonl": json.dumps({"kind": "eval", "step": 0, "spent_usd": 8.0}) + "\n"}, "metered", 8.0),
        "nested spend in a step-0 report": ({**_FREE_FILES, "final.json": _ZERO_FINAL,
                                             "bench_step0.json": {"model": FREE, "slices": {"a": {"spent_usd": 4.0}}}}, "metered", 4.0),
        "a paid step-0 report with no money": ({**_FREE_FILES, "final.json": _ZERO_FINAL,
                                                "bench_step0.json": {"model": PAID, "spent_usd": 0.0}}, "recorded", D),
        "a final.json without its spend and an eval line": ({"metrics.jsonl": json.dumps({"kind": "eval", "step": 0, "spent_usd": 8.0}) + "\n",
                                                             "final.json": {"status": "bench done"}}, "recorded", D),
    }
    for n, (label, (files, key, want)) in enumerate(layouts.items()):
        case, d = _dir_with(tmp_path, f"e{n}", files, run_id="c1-x")
        ev = c1.close_evidence(d, "free" if "train.log" in files else "none")
        assert ev is not None and ev[key] == pytest.approx(want), (label, ev)
        assert c1.folders_vs_ledger(case / "runs", _ledger(case)), label                   # the gate counts it too
        assert _adopt(case, "c1-x") == 0 and lines(_ledger(case))[-1]["recorded_usd"] >= want, label
        assert c1.folders_vs_ledger(case / "runs", _ledger(case)) is None, label
    # unreadable evidence is refused, never booked as zero
    for n, (label, files) in enumerate({
            "a step-0 report that is no object": {**_FREE_FILES, "final.json": _ZERO_FINAL, "bench_step0.json": "[1, 2]\n"},
            "a non-numeric nested spend": {**_FREE_FILES, "final.json": {**_ZERO_FINAL, "selected": {"spent_usd": "x"}}},
            "duplicate keys in final.json": {**_FREE_FILES, "final.json": '{"status": "done", "spent_usd": 10.0, "spent_usd": 0.0}'},
            "duplicate keys in a step-0 report": {**_FREE_FILES, "final.json": _ZERO_FINAL,
                                                  "bench_step0.json": '{"model": "%s", "spent_usd": 10.0, "spent_usd": 0.0}' % PAID},
            "duplicate keys on a metrics line": {**_FREE_FILES, "final.json": _ZERO_FINAL,
                                                 "metrics.jsonl": '{"kind": "cost", "usd": 9.0, "usd": 0.0}\n'}}.items()):
        case, d = _dir_with(tmp_path, f"u{n}", files, run_id="c1-x")
        assert c1.close_evidence(d, "free") is None, label
        before = _tree(case)
        assert _adopt(case, "c1-x") == c1.EXIT_REFUSED and _tree(case) == before, label
        msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
        assert msg and (("cannot be read or understood" in msg and "repair it first" in msg) or "non-numeric" in label), (label, msg)
    # a bench report with a nested spend inside the gate's own files does not slip past the strict reader either
    case, d = _dir_with(tmp_path, "nested_bench", {**_FREE_FILES, "final.json": _ZERO_FINAL,
                                                   "bench_step0.json": {"model": FREE, "a": [{"b": {"spent_usd": 3.0}}]}})
    assert c1.close_evidence(d, "free")["metered"] == 3.0


def test_a_restore_that_fails_with_a_half_line_after_a_first_booking_does_not_say_run_it_again(tmp_path, monkeypatch, capsys):
    """Finding 2 (case 5 of the verifier): LedgerPartial carries the half-line flag through _append_checked."""
    _healthy(tmp_path)
    runs, ledger = tmp_path / "runs", _ledger(tmp_path)
    for name, usd in (("c1-a", 1.0), ("c1-b", 2.0)):
        d = runs / name
        d.mkdir()
        (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
        (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": usd}) + "\n")
        (d / "final.json").write_text(json.dumps({"spent_usd": usd, "unmetered_reserve_usd": 0.5, "status": "done", "steps": 1, "eval_points": 1}))
    ledger.write_text("")
    _bak(tmp_path).unlink()
    seen = []

    def hook(stage, path):
        if stage == "write":
            seen.append(1)
        if stage == "fsync" and len(seen) == 2:
            with open(path, "r+b") as fh:
                fh.truncate(os.path.getsize(path) - 7)
            raise OSError(5, "I/O error (injected)")
    monkeypatch.setattr(c1, "APPEND_TEST_HOOK", hook)
    monkeypatch.setattr(c1.os, "truncate", lambda *a, **k: (_ for _ in ()).throw(OSError(5, "cannot truncate (injected)")))
    capsys.readouterr()
    assert _restore(tmp_path) == c1.EXIT_PARTIAL
    err = capsys.readouterr().err
    monkeypatch.undo()
    assert "half line" in err and "restore spend_ledger.jsonl from its backup first" in err and "can be run again" not in err, err
    assert _restore(tmp_path) == c1.EXIT_REFUSED                                           # and indeed it cannot simply be run again
    assert "cannot be read" in capsys.readouterr().err
    assert c1._restore_again_words(True) != c1._restore_again_words(False)


def test_refused_recovery_commands_write_nothing_not_even_a_lock_or_a_runs_folder(tmp_path):
    """Finding 3."""
    argv = {"restore": ["--mode", "restore-from-pin"], "clear": ["--mode", "clear-orphan", "--run-id", "c1-orph"],
            "adopt": ["--mode", "adopt-folder", "--run-id", "c1-bad"]}

    def run(case, which):
        return c1.main(argv[which], backend=FakeBackend(), environ=ENV, cwd=case, runs_dir=case / "runs", git=GIT)
    case = tmp_path / "bare"
    case.mkdir()
    assert run(case, "restore") == c1.EXIT_REFUSED and not (case / "runs").exists()           # nothing at all, runs/ included
    case = tmp_path / "unpinned"
    _seed(case, _close("old", 1.0, 0.5))                                                      # a ledger and no pin, no lock
    before = _tree(case)
    assert run(case, "restore") == c1.EXIT_REFUSED and _tree(case) == before
    case = tmp_path / "clear"
    d = case / "runs" / "c1-orph"
    d.mkdir(parents=True)
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    before = _tree(case)
    assert run(case, "clear") == c1.EXIT_REFUSED and _tree(case) == before and not list(case.rglob("*.lock"))
    case = tmp_path / "adopt"
    d = case / "runs" / "c1-bad"
    d.mkdir(parents=True)
    (d / "prereg.json").write_text("not json")
    before = _tree(case)
    assert run(case, "adopt") == c1.EXIT_REFUSED and _tree(case) == before and not list(case.rglob("*.lock"))
    case = tmp_path / "adopt2"                                                                # a healthy ledger: the lock may be taken only to book
    _healthy(case)
    (case / "runs" / "c1-bad").mkdir()
    (case / "runs" / "c1-bad" / "prereg.json").write_text("not json")
    before = _tree(case)
    assert run(case, "adopt") == c1.EXIT_REFUSED and _tree(case) == before


def test_clear_orphan_on_an_unpinned_ledger_does_not_promise_the_whole_run_cap(tmp_path, capsys):
    """Finding 4: the second site of the claim."""
    case = tmp_path / "u"
    _seed(case, _close("old", 1.0, 0.5))
    _orphan(case, "c1-orph")
    capsys.readouterr()
    assert _clear(case, "c1-orph")[0] == c1.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "adopt-folder --run-id c1-orph" in err and "whole cap" not in err and "own files show" in err, err


def test_post_open_names_are_table_constants_even_when_the_files_on_disk_are_upper_case(tmp_path):
    """Finding 5: no directory listing reaches the words; _c0_words prints names from the table only."""
    d = tmp_path / "c1-x"
    d.mkdir()
    (d / "METRICS.JSONL").write_text(json.dumps({"kind": "eval", "step": 0}) + "\n")
    if not os.path.lexists(d / "metrics.jsonl"):
        pytest.skip("a case-sensitive file system")
    names = c1._post_open_records(d)
    assert names == ["metrics.jsonl"] and set(names) <= set(c1.RUN_FOLDER_WRITES) | {"download.json", "samples.jsonl", "metrics.json"}
    assert "METRICS" not in c1._c0_words(d) and "metrics.jsonl" in c1._c0_words(d)


def test_the_verifiers_second_round_of_mutants_have_tests(tmp_path):
    """Duplicate keys in metrics.jsonl are worded as unreadable; an errored post-open run without its close line is a cut ledger."""
    case, d = _dir_with(tmp_path, "dupwords", {**_FREE_FILES, "metrics.jsonl": '{"kind": "cost", "usd": 0, "usd": 9}\n'})
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
    assert msg and "cannot be read or understood (metrics.jsonl)" in msg and "shows a paid run" not in msg, msg
    case = tmp_path / "errored"
    _healthy(case)
    d = case / "runs" / "c1-e"
    d.mkdir()
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (d / "final.json").write_text(json.dumps({"status": "error: boom", "spent_usd": 1.0, "steps": 1, "eval_points": 1}))
    with open(_ledger(case), "a") as fh:
        fh.write(json.dumps({**_reserve("c1-e", 5.0), "token": "e" * 32}) + "\n")
    _bak(case).write_bytes(_ledger(case).read_bytes())
    c1.write_pin(_ledger(case), update=True)
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
    assert msg and "finished paid run" in msg, msg                                          # "error: " is NOT a pre-open status
    assert c1._final_is_exempt(d) is False


# ---- Repair 31 ----

def _on_lock_enter(monkeypatch, action):
    """Run `action` the moment a command takes the ledger lock: what a concurrent process could do while it waited for the flock."""
    real = c1.ledger_lock

    @contextlib.contextmanager
    def lock(ledger):
        with real(ledger):
            action()
            yield
    monkeypatch.setattr(c1, "ledger_lock", lock)


def _spent_folder(case, name="c1-spent", usd=10.0):
    d = case / "runs" / name
    d.mkdir()
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 20.0, "unmetered_reserve_usd": 0.5}}))
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": usd}) + "\n")
    (d / "final.json").write_text(json.dumps({"spent_usd": usd, "unmetered_reserve_usd": 0.5, "status": "done", "steps": 1, "eval_points": 1}))
    return d


def test_adopt_and_clear_recheck_the_run_folder_under_the_lock(tmp_path, monkeypatch, capsys):
    """Repair 31 (1) / 32 (1): the folder the read-only checks saw must be the same real folder under the lock, for BOTH commands.
    Nothing is skipped wholesale: only the case-rename case is left out on a case-sensitive file system (it has no alias)."""
    (tmp_path / "Aa").mkdir()
    insensitive = (tmp_path / "aA").exists()                                                  # APFS folds case
    ran = set()

    def swaps(runs, name, outside):
        d = runs / name
        return {
            "vanished": lambda: shutil.move(str(d), str(outside / "moved")),
            "replaced by a link": lambda: (shutil.move(str(d), str(outside / "moved")), d.symlink_to(outside / "target")),
            "replaced by a new folder": lambda: (shutil.move(str(d), str(outside / "moved")), d.mkdir(),
                                                  (d / "prereg.json").write_text(json.dumps({"base_model": FREE}))),
            "renamed by case": lambda: d.rename(runs / name.upper()),
        }
    for mode in ("adopt", "clear"):
        for label in ("vanished", "replaced by a link", "replaced by a new folder", "renamed by case"):
            if label == "renamed by case" and not insensitive:
                continue
            case = tmp_path / f"{mode}_{label.replace(' ', '_')}"
            _healthy(case)
            outside = tmp_path / f"out_{mode}_{label.replace(' ', '_')}"
            (outside / "target").mkdir(parents=True)
            (outside / "target" / "prereg.json").write_text(json.dumps({"base_model": PAID}))
            name = "c1-spent" if mode == "adopt" else "c1-orph"
            if mode == "adopt":
                _spent_folder(case, name)
            else:
                _orphan(case, name)
            ledger = _ledger(case)
            before = (ledger.read_bytes(), _bak(case).read_bytes(), c1.pin_path(ledger).read_bytes())
            _on_lock_enter(monkeypatch, swaps(case / "runs", name, outside)[label])
            capsys.readouterr()
            code = _adopt(case, name) if mode == "adopt" else _clear(case, name)[0]
            monkeypatch.undo()
            err = capsys.readouterr().err
            assert code == c1.EXIT_REFUSED and "changed while this command waited" in err, (mode, label, code, err)
            assert (ledger.read_bytes(), _bak(case).read_bytes(), c1.pin_path(ledger).read_bytes()) == before, (mode, label)
            assert not (outside / "target" / "prereg.json.cleared").exists(), (mode, label)       # nothing was renamed outside runs/
            ran.add((mode, label))
    assert {m for m, _l in ran} == {"adopt", "clear"} and len(ran) >= 6, ran


def test_restore_and_clear_rerun_their_checks_under_the_lock(tmp_path, monkeypatch, capsys):
    """Neon's mutants ver30_restore_no_under_lock_recheck / ver30_clear_no_under_lock_recheck: what changes between the read-only
    check and the lock is seen by the checks that run under it."""
    case = tmp_path / "clear"
    _healthy(case)
    orph = _orphan(case, "c1-target")
    ledger = _ledger(case)
    before = (ledger.read_bytes(), _bak(case).read_bytes())
    _on_lock_enter(monkeypatch, lambda: (orph / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 3.0}) + "\n"))
    capsys.readouterr()
    assert _clear(case, "c1-target")[0] == c1.EXIT_REFUSED
    monkeypatch.undo()
    assert (ledger.read_bytes(), _bak(case).read_bytes()) == before and (orph / "prereg.json").exists()
    case = tmp_path / "restore"
    _healthy(case)
    _spent_folder(case, "c1-a", 1.0)
    ledger = _ledger(case)
    ledger.write_text("")
    _bak(case).unlink()
    _on_lock_enter(monkeypatch, lambda: _spent_folder(case, "c1-late", 2.0))
    assert _restore(case) in (0, c1.EXIT_PARTIAL)
    monkeypatch.undo()
    assert {r["run_id"] for r in lines(ledger) if r.get("run_id")} >= {"c1-a", "c1-late"}      # the late folder is booked too


def test_an_adopt_refused_for_the_pin_writes_no_lock(tmp_path):
    """Neon's mutant ver30_adopt_prelock_pin_check_removed: the pin test is made BEFORE the lock."""
    case = tmp_path / "pin"
    _healthy(case)
    _spent_folder(case)
    first = _ledger(case).read_text().splitlines(keepends=True)[0]
    _ledger(case).write_text(first)
    _bak(case).write_text(first)
    for lock in case.rglob("*.lock"):
        lock.unlink()
    assert _adopt(case, "c1-spent") == c1.EXIT_REFUSED and not list(case.rglob("*.lock"))


def test_a_run_folder_that_is_a_link_outside_runs_gets_true_words_and_no_useless_advice(tmp_path, capsys):
    """Repair 31 (2): not 'not a plain run id'; the gate does not advise adopt-folder for it; restore-from-pin does not either."""
    case = tmp_path / "link"
    _healthy(case)
    outside = tmp_path / "outside" / "spent"
    outside.mkdir(parents=True)
    (outside / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 20.0, "unmetered_reserve_usd": 0.5}}))
    (outside / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 3.0}) + "\n")
    (outside / "final.json").write_text(json.dumps({"spent_usd": 3.0, "unmetered_reserve_usd": 0.5, "status": "done", "steps": 1, "eval_points": 1}))
    (case / "runs" / "c1-link").symlink_to(outside)
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
    assert msg and "c1-link" in msg and "adopt-folder --run-id c1-link" not in msg and "move the real folder into runs/" in msg, msg
    capsys.readouterr()
    assert _adopt(case, "c1-link") == c1.EXIT_REFUSED
    err = capsys.readouterr().err
    assert "plain run id" not in err and "symbolic link to a folder outside runs/" in err, err
    assert c1.folders_vs_ledger(case / "runs", _ledger(case))                                 # still counted as spend
    _ledger(case).write_text("")
    _bak(case).unlink()
    capsys.readouterr()
    assert _restore(case) == c1.EXIT_PARTIAL                       # the top-up is booked; the link is NOT adopted (that would refuse: exit 2)
    err = capsys.readouterr().err
    assert "plain run id" not in err and "adopt-folder --run-id c1-link" not in err, err
    with pytest.raises(c1.LedgerRefused, match="is not a real folder"):
        c1._identity(case / "runs" / "c1-link")
    with pytest.raises(c1.LedgerRefused, match="does not exist"):
        c1._exact_run_folder(case / "runs", "c1-nothing")                                    # and a missing folder is not "a case alias"


def test_a_step0_report_with_no_model_and_no_spend_is_a_paid_report_that_books_the_cap(tmp_path):
    """Neon's mutant ver30_close_evidence_bench_no_model_not_paid."""
    _case, d = _dir_with(tmp_path, "nomodel", {**_FREE_FILES, "final.json": _ZERO_FINAL, "bench_step0.json": {"spent_usd": 0.0}})
    assert c1.close_evidence(d, "free")["recorded"] == c1.HARD_CAP_USD


def test_the_asking_runs_own_folder_is_skipped_only_while_it_is_fresh(tmp_path):
    """Survivor fresh_own_ignores_final: a final.json (even a pre-open refusal's) makes the folder a finished one, judged like any other."""
    case = tmp_path / "fresh"
    _healthy(case)
    d = case / "runs" / "c1-x"
    d.mkdir()
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "prereg", "sha256": "x"}) + "\n")
    assert c1._fresh_own(d) is True and c1.folders_vs_ledger(case / "runs", _ledger(case), "c1-x") is None
    (d / "final.json").write_text(json.dumps({"status": "refused: spend ledger: x", "spent_usd": 0.0, "steps": 0, "eval_points": 0}))
    assert c1._never_spent(d) is True and c1._fresh_own(d) is False                       # (never spent, but no longer fresh)
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case), "c1-x")
    assert msg and "c1-x" in msg, msg


# ---- Repair 32 ----

def test_every_kind_of_link_gets_only_true_words_and_the_finished_run_advice_follows_the_same_rules(tmp_path, capsys):
    """Findings 2 and 4: where a link really leads decides the words (outside / inside runs/ / nowhere); the finished-run branch of the
    gate goes through the same advice and never advises adopt-folder for a link or a nested folder without 'move it back'."""
    case = tmp_path / "links"
    _healthy(case)
    runs, ledger = case / "runs", _ledger(case)
    real = runs / "c1-real"
    real.mkdir()
    (real / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    (real / "train.log").write_text(_c0_line(FREE, "c1-real"))
    (runs / "zarchive").mkdir()
    sub = runs / "zarchive" / "c1-deep"
    sub.mkdir()
    (sub / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    (sub / "train.log").write_text(_c0_line(FREE, "c1-deep"))
    (runs / "c1-a").symlink_to(real)                                  # a sibling link
    (runs / "c1-sub").symlink_to(sub)                                 # a link into a subfolder
    (runs / "c1-self").symlink_to(runs)                               # a link to runs/ itself
    (runs / "c1-dang").symlink_to(tmp_path / "nowhere")               # a dangling link
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (runs / "c1-out").symlink_to(outside)                             # a link that really leads outside
    want = {"c1-sub": "inside runs/", "c1-self": "inside runs/", "c1-dang": "target is gone", "c1-out": "outside runs/"}
    for name, words in want.items():
        with pytest.raises(c1.LedgerRefused) as exc:
            c1._exact_run_folder(runs, name)
        assert words in str(exc.value) and (name == "c1-out" or "outside runs/" not in str(exc.value)), (name, str(exc.value))
        assert c1._link_kind(runs / name, runs) == {"inside runs/": "inside", "target is gone": "gone", "outside runs/": "outside"}[words]
    allmsgs = {rel: m for _a, rel, _d, m in c1._scan_folders(runs, ledger)}
    assert "outside runs/" in allmsgs["c1-out"]                      # only the one that really leads outside says so
    assert all("outside runs/" not in m for rel, m in allmsgs.items() if rel != "c1-out"), allmsgs
    for name in ("c1-sub", "c1-self", "c1-a"):
        words = c1._remedy(runs / name, ledger)
        assert "outside runs/" not in words and "inside runs/" in words, (name, words)
    assert "outside runs/" in c1._remedy(runs / "c1-out", ledger)
    # the finished-run branch: an open reservation, a final.json, no close line, for a link and for a nested folder
    case = tmp_path / "finished"
    _seed(case, {**_reserve("c1-link", 10.0), "token": "l" * 32}, {**_reserve("c1-nest", 10.0), "token": "n" * 32})
    _pin_seeded(case)
    out2 = tmp_path / "out2" / "spent"
    out2.mkdir(parents=True)
    (out2 / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (out2 / "final.json").write_text(json.dumps({"status": "done", "spent_usd": 3.0, "steps": 1, "eval_points": 1}))
    (case / "runs" / "c1-link").symlink_to(out2)
    nest = case / "runs" / "archive" / "c1-nest"
    nest.mkdir(parents=True)
    (nest / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (nest / "final.json").write_text(json.dumps({"status": "done", "spent_usd": 3.0, "steps": 1, "eval_points": 1}))
    msgs = {rel: m for _a, rel, _d, m in c1._scan_folders(case / "runs", _ledger(case))}
    link_msg, nest_msg = msgs["c1-link"], msgs["archive/c1-nest"]
    assert "finished paid run" in link_msg and "finished paid run" in nest_msg
    assert "adopt-folder --run-id c1-link" not in link_msg and "move the real folder into runs/" in link_msg, link_msg
    assert "move it back into runs/ first" in nest_msg, nest_msg


def test_a_metrics_line_that_is_no_object_is_worded_as_unreadable(tmp_path):
    """Neon's mutant ver30_unreadable_files_metrics_nondict_ok."""
    case, d = _dir_with(tmp_path, "nonobj", {**_FREE_FILES, "metrics.jsonl": "[1, 2]\n"})
    assert c1._unreadable_files(d) == ["metrics.jsonl"]
    msg = c1.folders_vs_ledger(case / "runs", _ledger(case))
    assert msg and "cannot be read or understood (metrics.jsonl)" in msg, msg


# ---- Repair 33 ----

def test_nested_links_and_case_variant_links_get_only_true_words(tmp_path):
    """Neon r32 #1-#3: no 'move it back' for a nested link; a link is judged by identity (a case variant is still inside runs/);
    a run folder that holds a link gets link words and no adopt advice. Also the survivors ver31_*."""
    (tmp_path / "Aa").mkdir()
    insensitive = (tmp_path / "aA").exists()
    case = tmp_path / "n"
    _healthy(case)
    runs, ledger = case / "runs", _ledger(case)
    outside = tmp_path / "outside" / "spent"
    outside.mkdir(parents=True)
    (outside / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    zreal = runs / "zreal"
    zreal.mkdir()
    (zreal / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (runs / "archive").mkdir()
    (runs / "archive" / "c1-nl-out").symlink_to(outside)
    (runs / "archive" / "c1-nl-in").symlink_to(zreal)
    (runs / "c1-base").mkdir()                                                                  # booked below: a run folder holding a link
    (runs / "c1-base" / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    (runs / "c1-base" / "train.log").write_text(_c0_line(FREE, "c1-base"))
    (runs / "c1-base" / "c1-held").symlink_to(outside)
    msgs = {rel: m for _a, rel, _d, m in c1._scan_folders(runs, ledger)}
    for rel, words in (("archive/c1-nl-out", "outside runs/"), ("archive/c1-nl-in", "inside runs/")):
        assert rel in msgs and words in msgs[rel] and "Move it back into runs/ first" not in msgs[rel], (rel, msgs.get(rel))
    held = msgs["c1-base/c1-held"]
    assert "symbolic link" in held and "adopt-folder --run-id c1-held" not in held and "move it out to its own folder" not in held, held
    if insensitive:
        (runs / "c1-case-sub").symlink_to("../RUNS/zreal")
        (runs / "c1-case-self").symlink_to("../RUNS")
        assert c1._link_kind(runs / "c1-case-sub", runs) == "inside" and c1._link_kind(runs / "c1-case-self", runs) == "inside"
        for name in ("c1-case-sub", "c1-case-self"):
            with pytest.raises(c1.LedgerRefused) as exc:
                c1._exact_run_folder(runs, name)
            assert "outside runs/" not in str(exc.value), str(exc.value)
    # the survivors: identity is (device, inode); a non-command name is not given link words; a finished link is not adoptable
    real = runs / "zreal"
    st = os.lstat(real)
    assert c1._identity(real) == (st.st_dev, st.st_ino)                                          # (the full pair, not the inode alone)
    assert c1._same_folder(runs, "zreal", (st.st_dev, st.st_ino)) is None                      # the positive case: the same folder passes
    with pytest.raises(c1.LedgerRefused, match="changed while this command waited"):
        c1._same_folder(runs, "zreal", (st.st_dev + 1, st.st_ino))
    with pytest.raises(c1.LedgerRefused, match="changed while this command waited"):
        c1._same_folder(runs, "zreal", (st.st_dev, st.st_ino + 1))
    gone_link = tmp_path / "somewhere" / "lnk"                                                  # an unexaminable runs/ root: "gone", never "outside"
    gone_link.parent.mkdir()
    gone_link.symlink_to(outside)
    assert c1._link_kind(gone_link, tmp_path / "no-such-runs-root") == "gone"
    words = c1._link_words("inside")                                                            # the inside wording never advises removing it
    assert "leave the link" in words and "never advises removing it" in words and "remove the link" not in words, words
    (runs / "c1-clean").mkdir()                                                                 # a clean, unlinked, unbooked paid folder IS adoptable
    (runs / "c1-clean" / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    assert {rel: a for a, rel, _d, _m in c1._scan_folders(runs, ledger)}.get("c1-clean") is True
    (runs / "bad name").symlink_to(outside)
    with pytest.raises(c1.LedgerRefused, match="not a plain run id"):
        c1._exact_run_folder(runs, "bad name")
    with pytest.raises(TypeError):
        c1._remedy(runs / "zreal")                                                              # the ledger is required, never guessed
    flags = {rel: a for a, rel, _d, _m in c1._scan_folders(case / "runs", _ledger(case))}
    assert flags.get("archive/c1-nl-out") is False and flags.get("archive/c1-nl-in") is False


def test_a_finished_link_is_not_adoptable(tmp_path):
    """Neon's ver31_finished_link_is_adoptable: the finished-run branch marks a link not adoptable."""
    case = tmp_path / "finished"
    _seed(case, {**_reserve("c1-link", 10.0), "token": "l" * 32})
    _pin_seeded(case)
    out2 = tmp_path / "out2" / "spent"
    out2.mkdir(parents=True)
    (out2 / "prereg.json").write_text(json.dumps({"base_model": PAID}))
    (out2 / "final.json").write_text(json.dumps({"status": "done", "spent_usd": 3.0, "steps": 1, "eval_points": 1}))
    (case / "runs" / "c1-link").symlink_to(out2)
    rows = [(a, m) for a, rel, _d, m in c1._scan_folders(case / "runs", _ledger(case)) if rel == "c1-link"]
    assert rows and rows[0][0] is False and "finished paid run" in rows[0][1]


# ------------------------------------------------------------------ repair 37: Neon's five surviving mutants, the direct caller, `_sits_inside`

def _unpinned_healthy(case, prior=83.5):
    """A healthy ledger with room-limited prior spend and no pin (a legacy install): the paid gate pins it only when a run goes ahead."""
    _seed(case, {**_reserve("c1-old", 25.0), "token": "d" * 32}, {**_close("c1-old", prior - 0.5, 0.5), "token": "d" * 32})
    _bak(case).write_bytes(_ledger(case).read_bytes())
    assert not (case / "spend_ledger.pin").exists()
    return _ledger(case)


def test_reserve_spend_accepts_a_whole_number_cap_as_c2_passes_it(tmp_path):
    """Neon's ver36_reserve_cap_int_rejected: an int is a number. C2 books 13 (or 13.0) after a closed 15.1603."""
    for n, cap in enumerate((13, 25)):
        case = tmp_path / f"int{cap}"
        token = c1.reserve_spend(_ledger(case), f"c1-int{n}", PAID, cap)
        rec = lines(_ledger(case))[-1]
        assert token and rec["reserved_usd"] == cap and rec["run_id"] == f"c1-int{n}" and rec["token"] == token, cap
    for cap in (13, 13.0):
        case = tmp_path / f"c2-{cap!r}"
        _seed(case, _close("c2-prior", 15.1603, 0.0))
        c1.reserve_spend(_ledger(case), "c2-run", PAID, cap)                         # 15.1603 + 13 = 28.1603 <= 89
        assert lines(_ledger(case))[-1]["reserved_usd"] == cap, cap


def test_a_refused_cap_on_an_unpinned_ledger_leaves_no_pin_and_no_lock(tmp_path):
    """Neon's ver36_reserve_cap_pins_unpinned_ledger_before_refusal: the single-run cap is checked before anything is written."""
    ledger = _unpinned_healthy(tmp_path)
    before = _dir_state(tmp_path)
    for bad in (30.0, 25.01, 0, -1.0, float("nan"), float("inf"), True, None, "13.0", 10**400):
        with pytest.raises(c1.LedgerRefused, match="a run's cap must be a finite number"):
            c1.reserve_spend(ledger, "c1-bad", PAID, bad)
        assert _dir_state(tmp_path) == before, bad
        assert not (tmp_path / "spend_ledger.pin").exists() and not (tmp_path / "runs" / "spend_ledger.lock").exists(), bad
    c1.reserve_spend(ledger, "c1-good", PAID, 1.0)                                      # the control: a cap that passes DOES pin this ledger
    assert (tmp_path / "spend_ledger.pin").exists()


def test_reserve_spend_refuses_a_huge_int_without_crashing_and_names_the_type_of_a_value_that_is_no_number(tmp_path):
    ledger = _unpinned_healthy(tmp_path)
    before = _dir_state(tmp_path)
    for huge in (10**400, -10**400, 10**5000, -10**5000):                                # (10**400 has no float: math.isfinite alone would raise)
        with pytest.raises(c1.LedgerRefused, match="a run's cap must be a finite number above 0 and not above \\$25") as ei:
            c1.reserve_spend(ledger, "c1-huge", PAID, huge)
        assert "\n" not in str(ei.value) and _dir_state(tmp_path) == before
    assert c1._n(10**5000) == f"int-of-{(10**5000).bit_length()}-bits" and c1._n(10**400) == str(10**400)     # _n itself never crashes
    assert c1._n([10**5000]) == "list-too-long-to-print" and c1._n((10**5000,)) == "tuple-too-long-to-print"
    assert c1._n({"k": 10**5000}) == "dict-too-long-to-print"                               # (not an int: no bit_length to ask for)
    with pytest.raises(c1.LedgerRefused, match="a run's cap must be a finite number") as ei:
        c1.reserve_spend(ledger, "c1-huge", PAID, [10**5000])
    assert "list '" in str(ei.value) and "\n" not in str(ei.value) and _dir_state(tmp_path) == before
    import decimal
    for bad, shown in (("13.0", "str '13.0'"), (None, "NoneType 'None'"), (True, "bool 'True'"), (decimal.Decimal("13.0"), "Decimal '13.0'"), (False, "bool 'False'"),
                       ("5\nrecord it", "str '5\\x0arecord\\x20it'")):
        with pytest.raises(c1.LedgerRefused) as ei:
            c1.reserve_spend(ledger, "c1-bad", PAID, bad)
        assert f"(this one is {shown})" in str(ei.value), (bad, str(ei.value))
        assert "\n" not in str(ei.value)
    for bad, shown in ((26, "26"), (0, "0"), (-0.5, "-0.5"), (float("nan"), "nan"), (float("inf"), "inf")):    # a number is shown as itself, no type
        with pytest.raises(c1.LedgerRefused) as ei:
            c1.reserve_spend(ledger, "c1-bad", PAID, bad)
        assert f"(this one is {shown})" in str(ei.value), (bad, str(ei.value))
    assert _dir_state(tmp_path) == before


def test_reserve_spend_refuses_a_run_id_or_model_that_would_corrupt_or_not_count_and_writes_nothing(tmp_path):
    """A run id that is no string would be written to the ledger as it is: 123 or ["c1-x"] leave the ledger (and its backup, which
    is copied from it) unreadable on the next read; None and "" are readable but are skipped by the run-id reuse check; b"c1-x"
    is written as its text (default=str), another id than the one passed. A model that is none or unknown cannot be priced, and
    a FREE model books $0, so a reservation for it would count nothing. Each is refused before the lock, with one true line."""
    ledger = _unpinned_healthy(tmp_path)
    before = _dir_state(tmp_path)
    for run_id in ("", None, 123, b"c1-x", ["c1-x"]):
        with pytest.raises(c1.LedgerRefused, match="a run id must be a non-empty string") as ei:
            c1.reserve_spend(ledger, run_id, PAID, 1.0)
        assert not isinstance(ei.value, c1.LedgerPartial) and "\n" not in str(ei.value), run_id
        assert f"(this one is {type(run_id).__name__} '{c1._n(run_id)}')" in str(ei.value), (run_id, str(ei.value))     # the type is named
        assert _dir_state(tmp_path) == before, run_id
    for model, words in (("", "needs the name of a paid model"), (None, "needs the name of a paid model"), (123, "needs the name of a paid model"),
                         ("someone/else-1T", "is not a known model id"), (FREE, "is free: only a paid model's cap is reserved"),
                         ("bad\nname", "is not a known model id")):
        with pytest.raises(c1.LedgerRefused, match=words) as ei:
            c1.reserve_spend(ledger, "c1-new", model, 1.0)
        assert not isinstance(ei.value, c1.LedgerPartial) and "\n" not in str(ei.value), model
        if words.startswith("needs"):                                                    # a model that is no name: its type is named
            assert f"(this one is {type(model).__name__} '{c1._n(model)}')" in str(ei.value), (model, str(ei.value))
        assert _dir_state(tmp_path) == before, model
    prior = c1.prior_paid_spend(ledger)
    token = c1.reserve_spend(ledger, "c1-new", PAID, 1.0)                              # the real caller shapes still pass: C1 main and C2
    assert token and c1.prior_paid_spend(ledger) == pytest.approx(prior + 1.0)
    assert lines(ledger)[-1]["model"] == PAID and lines(ledger)[-1]["run_id"] == "c1-new"


def test_a_paid_train_run_over_the_total_or_on_a_damaged_ledger_is_refused_by_the_gate_with_nothing_made(tmp_path, capsys):
    """Neon's ver36_paid_train_skips_main_ledger_and_cap_gate: --mode train gets the same read-only gate as bench (no run folder,
    no pin, no prereg), not a refusal from inside the run after the folder, the pin and the prereg exist."""
    argv = ["--mode", "train", "--base-model", PAID, "--cost-cap-usd", "10", *RES0, *SMALL]
    _unpinned_healthy(tmp_path)                                                         # 83.5 + 10 > 89
    before = _dir_state(tmp_path)
    capsys.readouterr()
    code, backend, run_dir = go(tmp_path, argv, run_id="c1-over")
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "over the owner's" in capsys.readouterr().err
    assert not run_dir.exists() and not (tmp_path / "spend_ledger.pin").exists() and _dir_state(tmp_path) == before
    assert not list(tmp_path.rglob("prereg.json"))
    damaged = tmp_path / "damaged"                                                      # a ledger that lacks lines its backup holds
    _seed(damaged, {**_reserve("c1-old", 5.0), "token": "e" * 32}, {**_close("c1-old", 1.0, 0.5), "token": "e" * 32})
    _bak(damaged).write_bytes(_ledger(damaged).read_bytes())
    _ledger(damaged).write_text(_ledger(damaged).read_text().splitlines()[0] + "\n")
    before = _dir_state(damaged)
    code, backend, run_dir = go(damaged, ["--mode", "train", "--base-model", PAID, "--cost-cap-usd", "1", *RES0, *SMALL], run_id="c1-dmg")
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and capsys.readouterr().err.startswith("refused")
    assert not run_dir.exists() and not (damaged / "spend_ledger.pin").exists() and _dir_state(damaged) == before
    assert not list(damaged.rglob("prereg.json"))


def test_a_paid_train_run_with_a_reused_run_id_is_refused_before_any_folder_or_pin(tmp_path, capsys):
    """Neon's ver36_paid_train_skips_main_runid_reuse_gate: the pre-mkdir refusal covers --mode train as it covers bench."""
    for mode in ("bench", "train"):
        case = tmp_path / mode
        _unpinned_healthy(case)
        before = _dir_state(case)
        capsys.readouterr()
        code, backend, run_dir = go(case, ["--mode", mode, "--base-model", PAID, "--cost-cap-usd", "1", *RES0, *SMALL], run_id="c1-old")
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and "already in the spend ledger" in capsys.readouterr().err, mode
        assert not run_dir.exists() and not (case / "spend_ledger.pin").exists() and _dir_state(case) == before, mode
        assert not list(case.rglob("prereg.json")), mode


def test_a_paid_train_run_that_stops_before_it_reserves_still_pins_a_healthy_ledger_and_a_failed_pin_rolls_the_folder_back(tmp_path, monkeypatch):
    """Neon's ver36_ensure_pin_skips_train_mode: main pins after every refusal, for train as for bench (a run that stops in run()
    before its reservation leaves the ledger pinned), and a pin that cannot be written leaves no run folder behind."""
    argv = ["--cost-cap-usd", "1", *RES0, *SMALL]
    for mode in ("bench", "train"):
        case = tmp_path / f"abort-{mode}"
        _unpinned_healthy(case)
        with monkeypatch.context() as mp:
            mp.setattr(c1, "run", lambda *a, **k: c1.EXIT_ERROR)                          # the run stops at once, before any reservation
            code, backend, run_dir = go(case, ["--mode", mode, "--base-model", PAID, *argv], run_id="c1-abort")
        assert code == c1.EXIT_ERROR and (case / "spend_ledger.pin").exists() and run_dir.is_dir() and backend.opened == 0, mode
        assert len(lines(_ledger(case))) == 2, mode                                       # no reservation was made
        case = tmp_path / f"nopin-{mode}"
        _unpinned_healthy(case)
        with monkeypatch.context() as mp:
            mp.setattr(c1, "ensure_pin", lambda *a, **k: (_ for _ in ()).throw(OSError("the disk said no")))
            code, backend, run_dir = go(case, ["--mode", mode, "--base-model", PAID, *argv], run_id="c1-nopin")
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and not run_dir.exists(), mode      # the empty folder this call made is gone
        assert not (case / "spend_ledger.pin").exists(), mode


def test_sits_inside_collapses_a_dotdot_so_runs_slash_dotdot_is_outside_and_a_dotdot_back_in_is_inside(tmp_path, monkeypatch):
    """C2 verifier RF-02: `runs/../x` and (from inside runs/) `../x` are OUTSIDE runs/; a `..` that returns into it is inside."""
    runs = tmp_path / "runs"
    (runs / "sub").mkdir(parents=True)
    assert not c1._sits_inside(runs / ".." / "x.jsonl", runs)
    assert not c1._sits_inside(runs / "sub" / ".." / ".." / "x.jsonl", runs)
    assert not c1._sits_inside(str(runs) + "/../x.jsonl", runs)
    assert c1._sits_inside(runs / "sub" / ".." / "x.jsonl", runs) and c1._sits_inside(runs / ".." / "runs" / "x.jsonl", runs)
    monkeypatch.chdir(runs)
    assert not c1._sits_inside("../x.jsonl", runs) and not c1._sits_inside(Path("..") / "x.jsonl", runs)
    assert not c1._sits_inside("..", runs)                                              # a path that ends in `..` is the folder it names
    assert c1._sits_inside("x.jsonl", runs) and c1._sits_inside("./sub/../x.jsonl", runs) and c1._sits_inside("../runs/x.jsonl", runs)
    assert c1._sits_inside("sub/x.jsonl", runs) and c1._sits_inside("sub/..", runs)
    monkeypatch.chdir(tmp_path)
    assert c1._sits_inside("runs/x.jsonl", runs) and not c1._sits_inside("x.jsonl", runs) and not c1._sits_inside("runs/../x.jsonl", runs)


def test_sits_inside_knows_a_path_that_will_be_inside_a_folder_that_is_not_made_yet(tmp_path, monkeypatch):
    """C2 verifier RF-01: with no runs/ folder yet, a path that WILL be inside it is inside now (it used to be judged outside)."""
    runs = tmp_path / "home" / "runs"
    assert not runs.exists() and not runs.parent.exists()
    assert c1._sits_inside(runs / "x.jsonl", runs) and c1._sits_inside(runs / "a" / "b" / "x.jsonl", runs)
    assert c1._sits_inside(runs / "a" / ".." / "x.jsonl", runs) and c1._sits_inside(runs / "x" / "..", runs)
    assert not c1._sits_inside(runs / ".." / "x.jsonl", runs) and not c1._sits_inside(tmp_path / "home" / "other" / "x.jsonl", runs)
    assert not c1._sits_inside(tmp_path / "x.jsonl", runs) and not c1._sits_inside(tmp_path / "home" / "runsx" / "x.jsonl", runs)
    runs.parent.mkdir()                                                                  # the parent exists, runs/ still does not
    assert c1._sits_inside(runs / "x.jsonl", runs) and not c1._sits_inside(runs.parent / "x.jsonl", runs)
    monkeypatch.chdir(runs.parent)
    assert c1._sits_inside("runs/x.jsonl", runs) and not c1._sits_inside("x.jsonl", runs) and not c1._sits_inside("runs/../x.jsonl", runs)
    assert not runs.exists()                                                             # judging a path made nothing
    later = tmp_path / "later"                                                           # a link to a folder that is not there yet
    (tmp_path / "dangling").symlink_to(later)
    assert c1._sits_inside(tmp_path / "dangling" / "x.jsonl", later) and c1._sits_inside(later / "x.jsonl", tmp_path / "dangling")
    assert not c1._sits_inside(tmp_path / "x.jsonl", later) and not later.exists()
    deep = tmp_path / "a" / "a"                                                          # missing names are compared in order and with repeats
    pq = tmp_path / "p" / "q"
    assert not (tmp_path / "a").exists() and not (tmp_path / "p").exists() and not (tmp_path / "q").exists()
    assert c1._sits_inside(deep / "x.jsonl", deep) and not c1._sits_inside(tmp_path / "a" / "x.jsonl", deep)
    assert c1._sits_inside(pq / "x.jsonl", pq) and not c1._sits_inside(tmp_path / "q" / "p" / "x.jsonl", pq)
    assert c1._sits_inside(str(tmp_path / "dangling") + "/", later)                      # a path that names the missing folder (through a link)
    assert c1._anchor(str(tmp_path / "NoSuchFolder" / "Deeper")) == c1._anchor(str(tmp_path / "nosuchfolder" / "deeper"))   # a name below the deepest part that exists: case does not tell two apart


def test_sits_inside_counts_a_path_as_inside_when_its_spelling_or_its_real_place_or_a_link_in_runs_reaches_it(tmp_path):
    """Inside runs/ if the path as spelled (`..` collapsed by name, no link followed), or as it really is (links on the way
    followed), or the folder it really sits in is one the runs scan reaches through a link INSIDE runs/ (however it was walked to,
    `into_sub/../out/f` included) is. A `..` that really leaves runs/ and is spelled outside too stays outside, and so does a
    folder no link in runs/ leads to; the last name of the path itself is not followed."""
    runs = tmp_path / "runs"
    (runs / "sub").mkdir(parents=True)
    other = tmp_path / "other"
    outside = tmp_path / "outside"
    other.mkdir()
    outside.mkdir()
    (tmp_path / "into").symlink_to(runs)                                                 # a link outside that leads in
    (tmp_path / "into_sub").symlink_to(runs / "sub")
    (other / "back").symlink_to(runs)
    (runs / "out").symlink_to(other)                                                     # a link in runs/ that leads out
    (tmp_path / "away").symlink_to(outside)                                              # a link outside that leads to a folder no link in runs/ reaches
    assert c1._sits_inside(tmp_path / "into" / "x.jsonl", runs) and c1._sits_inside(tmp_path / "into" / "d" / "x.jsonl", runs)
    assert c1._sits_inside(other / "back" / "x.jsonl", runs) and c1._sits_inside(other / "back" / "sub" / ".." / "x.jsonl", runs)
    assert c1._sits_inside(runs / "out" / "x.jsonl", runs) and c1._sits_inside(runs / "out" / "deeper" / "x.jsonl", runs)   # spelled inside
    assert c1._sits_inside(tmp_path / "into" / "out" / "x.jsonl", runs)                  # an inbound link, then an outbound one: inside (stat, not lstat)
    assert c1._sits_inside(runs / "out" / ".." / "x.jsonl", runs)                       # spelled runs/x (really tmp/x): inside by spelling
    # F1 (Neon r39): inbound link, `..`, outbound link: the runs scan reaches `other` through runs/out, so a file there is seen
    for f1 in (tmp_path / "into_sub" / ".." / "out" / "f", tmp_path / "into_sub" / ".." / "f", tmp_path / "into_sub" / ".." / "out" / "d" / "f",
               tmp_path / "into_sub" / ".." / "sub" / ".." / "out" / "f"):
        assert c1._sits_inside(f1, runs), f1
    assert c1._sits_inside(other / "x.jsonl", runs)                                      # the folder a link in runs/ leads to is seen by the scan
    assert not c1._sits_inside(tmp_path / "away" / "x.jsonl", runs) and not c1._sits_inside(outside / "x.jsonl", runs)
    assert not c1._sits_inside(tmp_path / "into" / ".." / "x.jsonl", runs)              # `into/..` is spelled tmp and really is tmp: the parent of runs/
    assert not c1._sits_inside(tmp_path / "away" / ".." / "x.jsonl", runs)
    # a path that names a folder (ends in `..`, `.` or a slash) is judged as that folder, spelled and real
    assert c1._sits_inside(tmp_path / "into_sub" / "..", runs)                           # really runs/ (spelled tmp)
    assert c1._sits_inside(runs / "out" / "..", runs)                                    # spelled runs/ (really tmp)
    assert c1._sits_inside(str(tmp_path / "into") + "/", runs) and c1._sits_inside(str(runs / "sub") + "/.", runs)
    assert not c1._sits_inside(runs / "..", runs) and not c1._sits_inside(runs / "sub" / ".." / "..", runs)
    assert not c1._sits_inside(str(runs) + "/..", runs) and not c1._sits_inside(str(tmp_path / "away") + "/", runs)
    # the plain two-reading answer (what `_link_kind` asks about a path already resolved) does not count the scan's folders
    assert not c1._sits_inside(other / "x.jsonl", runs, scan_links=False) and c1._sits_inside(runs / "out" / "x.jsonl", runs, scan_links=False)
    # the last name of the path itself is not followed: a file is judged by the folder it sits in
    (other / "leaf.jsonl").symlink_to(runs / "free.jsonl")
    (outside / "leaf.jsonl").symlink_to(runs / "free.jsonl")
    (runs / "outleaf.jsonl").symlink_to(outside / "free.jsonl")
    assert not c1._sits_inside(outside / "leaf.jsonl", runs) and c1._sits_inside(runs / "outleaf.jsonl", runs)


def test_a_free_spend_ledger_is_judged_where_it_really_is_by_the_command_line(tmp_path, capsys):
    """The command line's caller of _sits_inside: `runs/../x` is a legitimate place outside runs/; a path in a runs/ that does
    not exist yet is still inside it (the refusal does not wait for the folder)."""
    runs = tmp_path / "runs"
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", FREE, "--spend-ledger", str(runs / "free.jsonl"), *SMALL], run_id="c1-f1")
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and "may not be the runs folder or sit inside the runs folder" in capsys.readouterr().err
    assert not runs.exists()                                                             # nothing was made by the refusal
    runs.mkdir()
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", FREE, "--spend-ledger", str(runs / ".." / "outside.jsonl"), *SMALL],
                          run_id="c1-f2")
    assert code == 0 and backend.opened == 1 and lines(tmp_path / "outside.jsonl")
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", FREE, "--spend-ledger", str(runs / "sub" / ".." / "inside.jsonl"), *SMALL],
                          run_id="c1-f3")
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and not (runs / "inside.jsonl").exists()


def test_a_free_spend_ledger_that_is_the_runs_folder_or_behind_a_link_in_it_is_refused_at_the_gate_with_nothing_written(tmp_path, capsys):
    """N6: the runs folder itself, spelled with or without a slash, is no place for a free log (it used to pass the gate and fail at
    the close); N2: a link INSIDE runs/ that leads out is still inside it (the folder scan follows it), so a free log behind it
    would poison the paid gate."""
    runs = tmp_path / "runs"
    outside = tmp_path / "outside"
    outside.mkdir()
    runs.mkdir()
    (runs / "out").symlink_to(outside)
    before = _dir_state(tmp_path)
    for n, spelled in enumerate((str(runs), str(runs) + "/", str(runs) + "/.", str(runs / "sub" / ".."), str(runs / "out" / "free.jsonl"),
                                 str(runs / "out" / ".." / "x.jsonl"))):
        capsys.readouterr()
        code, backend, run_dir = go(tmp_path, ["--mode", "bench", "--base-model", FREE, "--spend-ledger", spelled, *SMALL], run_id=f"c1-r{n}")
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and "may not be the runs folder or sit inside the runs folder" in capsys.readouterr().err, spelled
        assert not run_dir.exists() and _dir_state(tmp_path) == before, spelled              # exit 2: nothing written
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", FREE, "--spend-ledger", str(tmp_path / "free.jsonl"), *SMALL], run_id="c1-ok")
    assert code == 0 and backend.opened == 1 and lines(tmp_path / "free.jsonl")        # the control: a path really outside is allowed
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--base-model", FREE, "--spend-ledger", str(outside / "free.jsonl"), *SMALL], run_id="c1-ok2")
    assert code == c1.EXIT_REFUSED and backend.opened == 0                              # the folder a link in runs/ leads to is seen by the runs scan


def _firmlink_spelling(path):
    """The /System/Volumes/Data spelling of a folder (the same place, but no symbolic link: realpath keeps it), or skip."""
    data = Path("/System/Volumes/Data")
    spelled = data / str(Path(path).resolve()).lstrip("/")
    if not data.exists() or not spelled.exists():
        pytest.skip("no /System/Volumes/Data spelling of the temp folder on this system")
    assert str(spelled) != str(Path(path).resolve())
    return spelled


def test_same_path_knows_a_firmlink_spelling_of_a_file_that_does_not_exist_yet(tmp_path):
    """Neon r38 F1: samefile cannot tell for a file that is not made yet, so two spellings of it were judged two files."""
    spelled = _firmlink_spelling(tmp_path)
    for name in ("spend_ledger.pin", "spend_ledger.pin.tmp", "runs", "runs/spend_ledger.jsonl.bak"):
        assert not (tmp_path / name).exists()
        assert c1.same_path(spelled / name, tmp_path / name) and c1.same_path(tmp_path / name, spelled / name), name
        assert c1.same_path(spelled / name.upper(), tmp_path / name) is _case_insensitive(tmp_path), name     # (only where the volume folds case: APFS does)
    assert not c1.same_path(spelled / "spend_ledger.pin", tmp_path / "spend_ledger.pin.tmp")      # a clean other path is not the same
    assert not c1.same_path(spelled / "runs" / "x", tmp_path / "x") and not c1.same_path(spelled / "a" / "b", tmp_path / "b" / "a")
    assert not c1.same_path(spelled / "nothing", tmp_path)                                  # a missing name is not the existing folder
    (tmp_path / "there").write_text("x")
    assert c1.same_path(spelled / "there", tmp_path / "there") and not c1.same_path(spelled / "there", tmp_path / "there2")


def test_a_free_run_may_not_create_the_pin_its_temp_or_the_runs_folder_through_a_firmlink_spelling(tmp_path):
    spelled = _firmlink_spelling(tmp_path)
    for name in ("spend_ledger.pin", "spend_ledger.pin.tmp", "runs", "runs/spend_ledger.jsonl", "runs/spend_ledger.jsonl.bak"):
        code, backend, run_dir = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(spelled / name), *SMALL], run_id="c1-fl")
        assert code == c1.EXIT_REFUSED and backend.opened == 0, name
        assert not run_dir.exists() and not (tmp_path / "runs").exists() and not (tmp_path / "spend_ledger.pin").exists(), name
        assert not (tmp_path / "spend_ledger.pin.tmp").exists(), name                      # exit 2: nothing was created
    code, backend, _ = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(spelled / "elsewhere.jsonl"), *SMALL], run_id="c1-fk")
    assert code == 0 and backend.opened == 1 and lines(tmp_path / "elsewhere.jsonl")      # the control: a clean outside path still works


def test_pin_problem_and_restore_checks_read_a_firmlink_spelling_of_a_missing_ledger_as_the_pinned_one(tmp_path):
    """The pin names its ledger by path; a missing ledger (nothing for samefile to compare) in another spelling is still that ledger,
    so the diagnosis is the true one (lines are missing), not "pinned to X, not Y"."""
    runs, ledger, _ = _pinned_live(tmp_path)
    spelled = _firmlink_spelling(tmp_path)
    ledger.unlink()
    _bak(tmp_path).unlink()
    other = spelled / "runs" / "spend_ledger.jsonl"
    for msg in (c1.pin_problem(other), c1.ledger_missing_reason(spelled / "runs", other)):
        assert msg and "is pinned to" not in msg and "restore-from-pin" in msg, msg
    plan = c1._restore_checks(spelled / "runs", other)                                    # restore-from-pin plans from the pin: it is not refused as "pinned to"
    assert plan[0] > 0


def test_a_free_spend_ledger_that_names_the_runs_folder_by_a_link_or_before_it_exists_is_refused(tmp_path, capsys):
    """Neon r38 N1: the runs folder itself, named without a slash, through a link or while it is not made yet (same_path, not
    the spelling alone, and not only once the folder exists)."""
    runs = tmp_path / "runs"
    code, backend, run_dir = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(runs), *SMALL], run_id="c1-m1")
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and not runs.exists() and not run_dir.exists()        # runs/ is not made yet
    runs.mkdir()
    (tmp_path / "into").symlink_to(runs)
    code, backend, run_dir = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(tmp_path / "into"), *SMALL], run_id="c1-m2")
    assert code == c1.EXIT_REFUSED and backend.opened == 0 and not run_dir.exists()


# ------------------------------------------------------------------ the path guards, one table each (every spelling x every existence state)
#
# same_path(a, b, unsure)  -- is it one place?
#   State: two path spellings, and a file system where any part may be missing, linked (also in a loop), a case variant, a firmlink
#     spelling, or on a volume that does or does not fold case.
#   Transitions: none; it only reads (it never makes a folder, a file or a lock).
#   Preconditions: any two str or PathLike; no refusal: it answers True or False (an embedded NUL answers `unsure`). It raises OSError
#     only for a RELATIVE path when the working folder is gone or cannot be searched (main turns that into a refusal: exit 2, one
#     line, nothing written).
#   Postconditions: True exactly when both name one place: equal real paths, one inode, or (a part missing) the same deepest
#     existing part and the same names below it in the same order, ignoring case and canonical form ONLY where the volume folds
#     case (`_folds_case`; when it cannot be asked the answer is `unsure`: True for a gate that refuses on a match, False for a
#     check that refuses on a mismatch).
#   Invariants: symmetric; transitive over the table; the same answer before and after the place is made; the file system is
#     unchanged by asking.
#   Liveness: it returns on every row (a link loop, an unreadable parent, a missing root, a dangling link, an embedded NUL).
#
# _sits_inside(path, folder)  -- is it in the folder or below it?
#   State: a path, a folder, a file system as above (the folder, its parent or both may be missing or unreadable), with links
#     inside the folder that lead out and links outside that lead in.
#   Transitions: none; it only reads.
#   Preconditions: any str or PathLike; no refusal: True or False. It raises OSError (ELOOP) when a link loop is on the way (the
#     path cannot be judged: the gate refuses, closed) and for a relative path from a gone working folder; ValueError for an
#     embedded NUL (the gate refuses the same way).
#   Postconditions: True exactly when the spelled reading (`..` collapsed by name), or the real reading (links followed), of the
#     folder the path sits in is the folder or below it, or that real folder is one the runs scan reaches through a link inside
#     the folder; a path that names a folder (ends in `.`, `..` or `/`) is judged as that folder; the folder itself without a
#     slash is not inside itself; the last name is not followed (hard links and leaf links are judged by the folder they sit in).
#   Invariants: the answer does not depend on how the FOLDER is spelled (real, link, firmlink, case, trailing slash, `..`), on
#     whether the folder or its parent exists yet (a link INSIDE the folder that leads out counts only while it exists), or on
#     /tmp versus /private/tmp; MONOTONE: if P is inside, so are P/f, P/out/f and P/../runs/f; the file system is unchanged.
#   Liveness: it returns or raises OSError/ValueError on every row, and never hangs.

def _world(tmp_path, name, build=None):
    """W/home/runs is the root R and W/home/d/t the target T. W/l2r and W/o/back lead to R, W/into_sub to R/sub, W/l2b to W/home,
    W/l2d to W/home/d, W/leaf to T (all may dangle), W/loopa and W/loopb lead to each other, W/o is a real folder outside (which
    R/out leads to when R is built), W/other/d another, W/outside a third. `build(home)` makes what exists of home/."""
    W = tmp_path / name
    B = W / "home"
    (W / "o").mkdir(parents=True)
    (W / "other" / "d").mkdir(parents=True)
    (W / "outside").mkdir()
    if build:
        build(B)
    (W / "l2r").symlink_to(B / "runs")
    (W / "into_sub").symlink_to(B / "runs" / "sub")
    (W / "l2b").symlink_to(B)
    (W / "l2d").symlink_to(B / "d")
    (W / "leaf").symlink_to(B / "d" / "t")
    (W / "o" / "back").symlink_to(B / "runs")
    (W / "loopa").symlink_to(W / "loopb")
    (W / "loopb").symlink_to(W / "loopa")
    return W, B


def _case_insensitive(tmp_path):
    probe = tmp_path / "CaseProbe"
    if not probe.exists():
        probe.write_text("x")
    return (tmp_path / "CASEPROBE").exists()


def _firmlink(path, tmp_path):
    """The /System/Volumes/Data spelling of a path (a firmlink: realpath keeps it), or None where this host has none."""
    data = Path("/System/Volumes/Data")
    return Path(str(data) + str(path)) if os.path.isdir(str(data) + str(Path(tmp_path).resolve())) else None


def _tmp_spelling(path):
    """/tmp/x for /private/tmp/x and /var/x for /private/var/x (macOS links), or None where this host has none."""
    s = str(path)
    if s.startswith("/private/") and os.path.islink("/" + s.split("/")[2]):
        return Path("/" + s[len("/private/"):])
    return None


def _other_spellings(path, tmp_path):
    """Every other way to write the place `path`. A spelling this host cannot make is dropped LOUDLY (a warning that names it): the
    table never shrinks without saying so, and test_this_host_makes_every_special_spelling... fails on macOS if one is missing."""
    import warnings
    p = Path(path)
    ci = _case_insensitive(tmp_path)
    rel = str(p)[len(str(tmp_path)):]
    out = {"canon": p, "dot": str(p.parent) + "/./" + p.name, "dslash": str(p.parent) + "//" + p.name,     # (strings: a Path drops `.`, `//` and a final slash)
           "dotdot": p.parent / ".." / p.parent.name / p.name, "firmlink": _firmlink(p, tmp_path), "private_tmp": _tmp_spelling(p),
           "case": Path(str(tmp_path) + rel.upper()) if ci else None}
    for k, v in out.items():
        if v is None:
            warnings.warn(f"table spelling '{k}' dropped: this host has no such spelling of {tmp_path}")
    return {k: v for k, v in out.items() if v is not None}


def _fs_snapshot(root):
    return sorted((str(q), os.readlink(q) if q.is_symlink() else None) for q in Path(root).rglob("*"))


def test_this_host_makes_every_special_spelling_the_tables_use(tmp_path):
    if sys.platform != "darwin":
        pytest.skip("the firmlink, /private/tmp and case-insensitive spellings exist on macOS (the owner's host); "
                    "the tables run without them elsewhere, and say so with a warning per dropped spelling")
    got = _other_spellings(tmp_path / "x", tmp_path)
    assert {"firmlink", "private_tmp", "case", "dot", "dslash", "dotdot"} <= set(got), set(got)


def _same_path_table(W, B, label, monkeypatch, tmp_path):
    T = B / "d" / "t"
    _case_insensitive(tmp_path)
    spell = _other_spellings(T, tmp_path)
    spell.update({"link_dir": W / "l2d" / "t", "link_home": W / "l2b" / "d" / "t", "leaf_link": W / "leaf",
                  "trailing_slash": str(T) + "/", "slash_dot": str(T) + "/."})
    other = {"sibling": B / "d" / "u", "parent": B / "d", "child": T / "c", "other_dir": B / "d2" / "t", "swapped_names": B / "t" / "d",
             "other_base": W / "other" / "d" / "t", "longer_name": B / "d" / "tt", "a_real_folder": W / "o"}
    before = _fs_snapshot(tmp_path)
    for a, sa in spell.items():
        for b, sb in spell.items():                                                      # every spelling of T is T, both orders
            assert c1.same_path(sa, sb) and c1.same_path(sa, sb, unsure=False), (label, "same", a, b)
        for n, neg in other.items():                                                     # nothing else is T, whatever the spelling of either
            for v, sn in _other_spellings(neg, tmp_path).items():
                assert not c1.same_path(sa, sn) and not c1.same_path(sn, sa), (label, "different", a, n, v)
        loopy = W / "loopa" / "t"                                                        # a link loop: it returns, and it is no other place
        assert not c1.same_path(sa, loopy) and not c1.same_path(loopy, sa), (label, "loop", a)
    assert c1.same_path(W / "loopa" / "t", W / "loopa" / "t"), label
    assert c1.same_path("a\x00b", "c") is True and c1.same_path("a\x00b", "c", unsure=False) is False, label    # an embedded NUL: `unsure`
    monkeypatch.chdir(W)
    assert c1.same_path("home/d/t", T) and c1.same_path(T, "./home/../home/d/t") and not c1.same_path("home/d/u", T), label
    monkeypatch.chdir(W / "o")
    assert c1.same_path("../home/d/t", T) and c1.same_path("../l2d/t", T) and not c1.same_path("../home/t", T), label
    monkeypatch.chdir(tmp_path)
    assert _fs_snapshot(tmp_path) == before, (label, "asking changed the file system")


def test_same_path_is_symmetric_stable_and_pure_over_every_spelling_and_every_existence_state(tmp_path, monkeypatch):
    def file_exists(B):
        (B / "d").mkdir(parents=True)
        (B / "d" / "t").write_text("x")
    states = {"file_exists": file_exists, "t_missing": lambda B: (B / "d").mkdir(parents=True), "d_missing": lambda B: B.mkdir(parents=True),
              "home_missing": None}
    for name, build in states.items():
        W, B = _world(tmp_path, name, build)
        _same_path_table(W, B, name, monkeypatch, tmp_path)
    W, B = _world(tmp_path, "made_meanwhile", lambda B: (B / "d").mkdir(parents=True))        # the place comes into being: no verdict changes
    _same_path_table(W, B, "t_missing(before)", monkeypatch, tmp_path)
    (B / "d" / "t").write_text("x")
    _same_path_table(W, B, "t_missing(after)", monkeypatch, tmp_path)
    W, B = _world(tmp_path, "d_made_meanwhile", lambda B: B.mkdir(parents=True))
    _same_path_table(W, B, "d_missing(before)", monkeypatch, tmp_path)
    (B / "d").mkdir()
    _same_path_table(W, B, "d_missing(after d)", monkeypatch, tmp_path)
    if os.geteuid() != 0:
        W, B = _world(tmp_path, "unreadable", lambda B: (B / "d").mkdir(parents=True))
        (B / "d").chmod(0)
        try:
            _same_path_table(W, B, "unreadable_parent", monkeypatch, tmp_path)
        finally:
            (B / "d").chmod(0o755)


def test_same_path_folds_case_only_where_the_volume_does_and_says_what_it_does_for_unicode_names(tmp_path, monkeypatch):
    base = tmp_path / "vol"
    base.mkdir()
    a, b = base / "Missing" / "x", base / "missing" / "x"
    for answer in (True, False):                                                         # the volume's answer, injected: both volumes
        monkeypatch.setattr(c1, "_folds_case", lambda folder, answer=answer: answer)
        assert c1.same_path(a, b) is answer and c1.same_path(a, b, unsure=False) is answer, answer
        assert c1.same_path(a, a) and not c1.same_path(a, base / "other" / "x")
    monkeypatch.setattr(c1, "_folds_case", lambda folder: None)                          # it cannot be asked: `unsure` decides, per caller
    assert c1.same_path(a, b) is True and c1.same_path(a, b, unsure=False) is False
    monkeypatch.setattr(c1, "_folds_case", lambda folder: True)                          # a volume that folds case, whatever this host is (Neon r40 F16)
    assert c1.same_path(base / "caf\u00e9", base / "cafe\u0301") and c1.same_path(base / "CAF\u00c9", base / "caf\u00e9")      # NFC = NFD, case folded
    assert c1.same_path(base / "ss", base / "\u00df") and not c1.same_path(base / "caf\u00e9", base / "cafo\u0301")
    monkeypatch.undo()
    assert c1._folds_case("/") is None                                                   # no name with letters up to the top
    assert c1._folds_case(base) is _case_insensitive(tmp_path)                          # the real answer, from the real volume
    (tmp_path / "Zz").mkdir()
    assert c1._folds_case(tmp_path / "Zz") is _case_insensitive(tmp_path)
    # what it does for names that are not plain ASCII, where the volume folds case (APFS): two missing names compare by canonical form
    # and full case folding, so NFC and NFD are one name, and `ss` and `ß` are one name, which is what the owner's APFS does too
    # (probed below: the answer is the same before and after one of them exists)
    if c1._folds_case(base):
        assert c1.same_path(base / "caf\u00e9", base / "cafe\u0301") and c1.same_path(base / "CAF\u00c9", base / "caf\u00e9")
        before_made = c1.same_path(base / "ss", base / "\u00df")
        (base / "ss").write_text("x")
        volume_says_one = (base / "\u00df").exists()
        after_made = c1.same_path(base / "ss", base / "\u00df")
        assert before_made is True and after_made is volume_says_one, (before_made, after_made, volume_says_one)    # (Neon r40 F15: AFTER is compared too)
        if not volume_says_one:                                                           # a volume that folds case but keeps ss and ß apart: the reading ahead of creation over-matches, as `_fold` says
            import warnings
            warnings.warn("this volume folds case but keeps ss and the eszett apart: before creation they read as one name, after it as two")


def test_same_path_from_a_working_folder_under_an_unsearchable_ancestor_is_true_or_an_oserror_never_a_wrong_false(tmp_path, monkeypatch):
    """Where getcwd works under an unsearchable ancestor (Linux), samefile answers a relative pair that the anchor reading alone would
    call two places; where it does not (macOS), realpath raises OSError, which main turns into a refusal. Either way no wrong False."""
    if os.geteuid() == 0:
        pytest.skip("root searches every folder")
    outer = tmp_path / "outer"
    inner = outer / "b"
    inner.mkdir(parents=True)
    (inner / "file").write_text("x")
    (inner / "sym").symlink_to("file")
    monkeypatch.chdir(inner)
    outer.chmod(0)
    try:
        try:
            assert c1.same_path("file", "sym")
        except OSError:
            pass
    finally:
        outer.chmod(0o755)


def test_a_removed_working_folder_is_one_true_line_and_nothing_is_written_from_the_real_command_line(tmp_path, monkeypatch, capsys):
    """F5 (Neon r39): the real path, cwd=None (not an injected folder). The working folder is gone: one line that says so, exit 2,
    nothing written, whatever --spend-ledger says (an absolute path cannot cure a gone working folder, so none is advised)."""
    for spend_ledger in ("free.jsonl", str(tmp_path / "elsewhere.jsonl"), None):
        gone = tmp_path / "gone"
        gone.mkdir()
        monkeypatch.chdir(gone)
        gone.rmdir()
        argv = ["--run-id", "c1-rm", "--mode", "bench", *(["--spend-ledger", spend_ledger] if spend_ledger else []), *SMALL]
        try:
            capsys.readouterr()
            code = c1.main(argv, backend=FakeBackend(), environ=ENV, runs_dir=tmp_path / "runs", git=GIT)
            err = capsys.readouterr().err
        finally:
            monkeypatch.chdir(tmp_path)
        assert code == c1.EXIT_REFUSED and err.count("\n") == 1 and "working folder cannot be found" in err, (spend_ledger, err)
        assert "parent folder cannot be searched" not in err and "absolute path" not in err, (spend_ledger, err)
        assert not (tmp_path / "runs").exists() and not (tmp_path / "elsewhere.jsonl").exists(), spend_ledger


def test_a_spend_ledger_that_cannot_be_judged_is_one_line_and_nothing_is_written(tmp_path, monkeypatch, capsys):
    """An injected, existing working folder with the process's own folder gone (a relative path cannot be made absolute), a link loop and
    an embedded NUL: the gate says it cannot judge the path, with the reason and the cure that works, exit 2, nothing written."""
    (tmp_path / "loopa").symlink_to(tmp_path / "loopb")
    (tmp_path / "loopb").symlink_to(tmp_path / "loopa")
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    try:
        for spelled in ("free.jsonl", str(tmp_path / "loopa" / "free.jsonl"), "a\x00b"):
            capsys.readouterr()
            code = c1.main(["--run-id", "c1-rm", "--mode", "bench", "--spend-ledger", spelled, *SMALL], backend=FakeBackend(), environ=ENV,
                           cwd=tmp_path, runs_dir=tmp_path / "runs", git=GIT)
            err = capsys.readouterr().err
            assert code == c1.EXIT_REFUSED and err.count("\n") == 1 and "cannot be judged" in err and "absolute path" in err, (spelled, err)
            assert not (tmp_path / "runs").exists(), spelled
        capsys.readouterr()
        ok_backend = FakeBackend()
        ok_backend.run_dir = tmp_path / "runs" / "c1-ok"
        code = c1.main(["--run-id", "c1-ok", "--mode", "bench", "--spend-ledger", str(tmp_path / "abs.jsonl"), *SMALL], backend=ok_backend,
                       environ=ENV, cwd=tmp_path, runs_dir=tmp_path / "runs", git=GIT)
        assert code == 0 and lines(tmp_path / "abs.jsonl")                                  # the cure it names works from here
    finally:
        monkeypatch.chdir(tmp_path)


# _sits_inside rows: (label, the path, expected, needs R to exist). expected: True, False, "OSError" (a link loop on the way) or
# "scan" (True exactly while R exists and can be read, because R/out leads to W/o and the runs scan reaches it)
def _sits_rows(W, B, R, tmp_path):
    rows = [
        ("R/f", R / "f", True, False), ("R/sub/f", R / "sub" / "f", True, False), ("R/sub/sub2/f", R / "sub" / "sub2" / "f", True, False),
        ("R/./f", str(R) + "/./f", True, False), ("R//f", str(R) + "//f", True, False), ("R/sub/../f", R / "sub" / ".." / "f", True, False),
        ("R/../runs/f", R / ".." / "runs" / "f", True, False), ("R/x/", str(R / "x") + "/", True, False),
        ("R/.", str(R) + "/.", True, False), ("R/", str(R) + "/", True, False), ("R/sub/..", R / "sub" / "..", True, False),
        ("link->R/f", W / "l2r" / "f", True, False), ("link->R/sub/f", W / "l2r" / "sub" / "f", True, False),
        ("o/back->R/f", W / "o" / "back" / "f", True, False), ("o/back/sub/../f", W / "o" / "back" / "sub" / ".." / "f", True, False),
        ("R/out->o/f (a link inside R that leads out)", R / "out" / "f", True, True), ("R/out/deeper/f", R / "out" / "deeper" / "f", True, True),
        ("R/out/../f (spelled R/f)", R / "out" / ".." / "f", True, True), ("R/out/..", R / "out" / "..", True, True),
        ("l2r/out/../f (spelled through a link to R: inside by spelling, really W/f)", W / "l2r" / "out" / ".." / "f", True, True),
        ("R/out/../.", str(R) + "/out/../.", True, True), ("R/out/../", str(R) + "/out/../", True, True),
        # F1 (Neon r39): inbound link, `..`, outbound link, in every combination: inside, whether or not R/out exists yet
        ("into_sub/../out/f", W / "into_sub" / ".." / "out" / "f", True, False), ("into_sub/..", W / "into_sub" / "..", True, False),
        ("into_sub/../f", W / "into_sub" / ".." / "f", True, False), ("into_sub/../out/d/f", W / "into_sub" / ".." / "out" / "d" / "f", True, False),
        ("into_sub/../sub/../out/f", W / "into_sub" / ".." / "sub" / ".." / "out" / "f", True, False),
        ("l2r/out/f (inbound link then outbound)", W / "l2r" / "out" / "f", True, False),
        ("o/f (the folder R/out leads to)", W / "o" / "f", "scan", False),
        ("R/hl (a hard link to an outside file)", R / "hl", True, False), ("other/d/hl (a hard link to a file in R)", W / "other" / "d" / "hl", False, False),
        ("R", R, False, False), ("R/..", R / "..", False, False), ("R/sub/../..", R / "sub" / ".." / "..", False, False),
        ("R/../f", R / ".." / "f", False, False), ("B/f", B / "f", False, False), ("B/", str(B) + "/", False, False),
        ("B/runsx/f", B / "runsx" / "f", False, False), ("B/run/f", B / "run" / "f", False, False), ("B/other/f", B / "other" / "f", False, False),
        ("outside/f", W / "outside" / "f", False, False), ("other/d/f", W / "other" / "d" / "f", False, False),
        ("link->B/f (is B/f)", W / "l2b" / "f", False, False), ("link->B/runs/f", W / "l2b" / "runs" / "f", True, False),
        ("link->B/..", W / "l2b" / "..", False, False), ("link->R/../f", W / "l2r" / ".." / "f", False, False),
        ("link->R/..", W / "l2r" / "..", False, False), ("into_sub/../..", W / "into_sub" / ".." / "..", False, False),
        ("loop/f (a link loop on the way)", W / "loopa" / "f", "OSError", False), ("loop/..", W / "loopa" / "..", "OSError", False),
        ("loop/../f", W / "loopa" / ".." / "f", "OSError", False)]
    for k, spelled in _other_spellings(R / "f", tmp_path).items():
        if k != "canon":
            rows.append((f"R/f as {k}", spelled, True, False))
    for k, spelled in _other_spellings(B / "f", tmp_path).items():
        if k != "canon":
            rows.append((f"B/f as {k}", spelled, False, False))
    return rows


def _sits_inside_table(W, B, R, label, monkeypatch, tmp_path):
    _case_insensitive(tmp_path)
    exists = os.path.exists(R)                                                           # (False too when home/ cannot be searched)
    roots = {"canon": R, "trailing_slash": str(R) + "/", "link": W / "l2r", "dotdot_spelled": B / "x" / ".." / "runs"}
    roots.update({f"R as {k}": v for k, v in _other_spellings(R, tmp_path).items() if k != "canon"})
    before = _fs_snapshot(tmp_path)
    for rname, root in roots.items():                                                   # the folder may be written in any of these ways
        for row, path, expected, needs_R in _sits_rows(W, B, R, tmp_path):
            if needs_R and not exists:
                continue                                                                 # (a link inside R needs R)
            expected = exists if expected == "scan" else expected
            if expected == "OSError":
                with pytest.raises(OSError):
                    c1._sits_inside(path, root)
                continue
            got = c1._sits_inside(path, root)
            assert got is expected, (label, rname, row, "expected", expected, "got", got)
            if expected:                                                                 # MONOTONE: what is below an inside path is inside
                for x in ("f", "out/f", "../runs/f"):
                    assert c1._sits_inside(str(path).rstrip("/") + "/" + x, root), (label, rname, row, "below it:", x)
    monkeypatch.chdir(W)
    assert c1._sits_inside("home/runs/f", R) and not c1._sits_inside("home/f", R) and not c1._sits_inside("home/runs/../f", R), label
    if exists:
        monkeypatch.chdir(R)
        assert c1._sits_inside("f", R) and c1._sits_inside("./sub/../f", R) and c1._sits_inside("../runs/f", R), label
        assert not c1._sits_inside("../f", R) and not c1._sits_inside("..", R) and not c1._sits_inside("../other/f", R), label
        assert c1._sits_inside(".", R) and c1._sits_inside("sub", R) is True and not c1._sits_inside("../x/..", R), label
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError):
        c1._sits_inside("a\x00b/f", R)                                                  # an embedded NUL cannot be judged: main refuses
    assert _fs_snapshot(tmp_path) == before, (label, "asking changed the file system")


def test_sits_inside_is_right_for_every_path_spelling_folder_spelling_and_existence_state(tmp_path, monkeypatch):
    def with_runs(B):
        (B / "runs" / "sub" / "sub2").mkdir(parents=True)
        (B / "runs" / "out").symlink_to(B.parent / "o")
        (B / "runs" / "hfile").write_text("x")
        os.link(B / "runs" / "hfile", B.parent / "other" / "d" / "hl")
        os.link(B / "runs" / "hfile", B / "runs" / "hl")
    for name, build in {"runs_exists": with_runs, "runs_missing": lambda B: B.mkdir(parents=True), "home_missing": None}.items():
        W, B = _world(tmp_path, name, build)
        _sits_inside_table(W, B, B / "runs", name, monkeypatch, tmp_path)
    if os.geteuid() != 0:                                                                # N7: home/ cannot be searched, so runs/ cannot be examined
        W, B = _world(tmp_path, "home_unreadable", with_runs)
        B.chmod(0)
        try:
            _sits_inside_table(W, B, B / "runs", "home_unreadable", monkeypatch, tmp_path)
        finally:
            B.chmod(0o755)
    W, B = _world(tmp_path, "runs_made_meanwhile", lambda B: B.mkdir(parents=True))        # the folder comes into being: no verdict changes
    _sits_inside_table(W, B, B / "runs", "runs_missing(before)", monkeypatch, tmp_path)
    (B / "runs" / "sub" / "sub2").mkdir(parents=True)
    (B / "runs" / "out").symlink_to(W / "o")
    _sits_inside_table(W, B, B / "runs", "runs_made(after)", monkeypatch, tmp_path)
    W, B = _world(tmp_path, "home_made_meanwhile", None)
    _sits_inside_table(W, B, B / "runs", "home_missing(before)", monkeypatch, tmp_path)
    B.mkdir()
    _sits_inside_table(W, B, B / "runs", "home_made(after)", monkeypatch, tmp_path)


# ------------------------------------------------------------------ what a refusal says: the README, the named command, the folder left behind
#
# _remedy(d, ledger)  -- the sentence a refusal gives for a blocking run folder
#   State: a blocking entry in runs/: a plain folder, a folder whose name is no run id, a live link inside or outside runs/, a link
#     whose target is gone, a link loop.
#   Transitions: none (it only reads).   Preconditions: any entry the scan flags; no refusal.
#   Postconditions: the order of the checks is loop, target gone, name that is not a plain run id, live link (inside, outside), and each
#     case names the phrase the README quotes for it; a command is named only for a plain run id that is not a link.
#   Invariants: no case advises removing or moving a link; the README sentence and the code say the same.   Liveness: it returns.

def _without_the_allowed_removal_words(text):
    """`text` with the only sentences that may mention removing something taken out (each says the gate never advises it, or why a link
    is not removed); what is left must not contain "remov". (Repair 43, Neon r40 F13: the old check looked for "remove", which none of
    the three exemptions contains, so a regressed "try removing the link" passed.) Longest phrase first."""
    for allowed in ("never advises moving or removing", "never advises removing", "removing the link would hide", "not removing"):
        text = text.replace(allowed, "")
    return text


def test_the_removal_check_of_the_remedy_test_sees_a_regressed_advice(tmp_path):
    assert "remov" in _without_the_allowed_removal_words("restore its target (try removing the link)")
    assert "remov" in _without_the_allowed_removal_words("it is gone; never advises removing it, but remove it anyway")
    assert "remov" not in _without_the_allowed_removal_words("restore its target (removing the link would hide whatever it led to); this gate never advises moving or removing it")


def test_the_readme_quotes_what_remedy_says_for_every_kind_of_blocking_folder_in_the_order_it_checks(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    ledger = runs / "spend_ledger.jsonl"
    paid = json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}})
    outside = tmp_path / "outside_paid"
    outside.mkdir()
    (outside / "prereg.json").write_text(paid)
    (runs / "c1-real").mkdir()
    (runs / "c1-real" / "prereg.json").write_text(paid)
    (runs / "-dash").mkdir()
    (runs / "-dash" / "prereg.json").write_text(paid)
    for name, target in {"c1-dangling": tmp_path / "nowhere", ".baddangling": tmp_path / "nowhere", "c1-in": runs / "c1-real",
                         "c1-out": outside, ".badlink": outside, "c1-loop1": runs / "c1-loop2", "c1-loop2": runs / "c1-loop1"}.items():
        (runs / name).symlink_to(target)
    gone, loop = "restore its target", "the owner decides what it led to"
    inside, out = "address the real folder by its own name and leave the link", "move the real folder into runs/ under its own name"
    plain = "its name cannot be given to a command"
    adopt = "--mode adopt-folder --run-id"
    table = {"c1-dangling": (gone, (loop, plain, inside, out, adopt)), ".baddangling": (gone, (plain, adopt)),      # a gone target is said first
             "c1-loop1": (loop, (gone, plain, inside, out, adopt)), "c1-in": (inside, (gone, loop, plain, out, adopt)),
             "c1-out": (out, (gone, loop, plain, inside, adopt)), ".badlink": (plain, (gone, loop, inside, out, adopt)),   # the name is checked BEFORE a live link
             "-dash": (plain, (gone, loop, inside, out, adopt))}
    readme = " ".join((GYM / "README.md").read_text().split())
    for name, (says, never) in table.items():
        text = c1._remedy(runs / name, ledger)
        assert says in text and not any(x in text for x in never), (name, text)
        assert says in readme, (name, says, "the README does not quote it")
        assert "remov" not in _without_the_allowed_removal_words(text), (name, text)
    assert adopt in c1._remedy(runs / "c1-real", ledger) and readme.count(adopt) >= 1                          # a plain folder IS given the command
    order = [readme.index(q) for q in (loop, gone, plain, inside, out)]
    assert order == sorted(order), "the README names the cases in the order _remedy checks them"


def test_a_command_a_refusal_names_is_accepted_and_a_pin_that_cannot_be_used_says_so_instead(tmp_path, capsys):
    """Over every state of a ledger that is gone, emptied, cut or edited x every state of the pin (none, valid, legacy v1, corrupt, for
    another place, a /System/Volumes/Data spelling of the right place): the refusal names exactly the command in the table, running it
    in a fresh copy of the same state is accepted (exit 0), and where no command is named the pin's own error is said and
    restore-from-pin does refuse (so the gate was right to keep quiet). A command named and then refused for the pin's own reason is the
    defect this table exists to catch."""
    import re

    def world(root, pin_kind, ledger_state):
        runs = root / "runs"
        runs.mkdir(parents=True)
        led = runs / "spend_ledger.jsonl"
        for rid in ("c1-r1", "c1-r2"):
            (runs / rid).mkdir()
            (runs / rid / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 5.0, "unmetered_reserve_usd": 0.5}}))
            c1.reserve_spend(led, rid, PAID, 5.0)
        pin, bak, rows = root / "spend_ledger.pin", Path(str(led) + ".bak"), led.read_text().splitlines()
        rec = json.loads(pin.read_text())
        {"gone": lambda: (led.unlink(), bak.unlink()), "empty": lambda: (led.write_text(""), bak.unlink()),
         "cut": lambda: (led.write_text(rows[0] + "\n"), bak.unlink()),
         "edited": lambda: (led.write_text(rows[0].replace("c1-r1", "c1-rX") + "\n" + rows[1] + "\n"), bak.unlink())}[ledger_state]()
        real = os.path.realpath(led)
        if pin_kind == "none":
            pin.unlink()
        elif pin_kind == "v1":
            pin.write_text(json.dumps({"ledger": real, "created_at": "2026-01-01T00:00:00+00:00"}))
        elif pin_kind == "v1_with_spend":
            pin.write_text(json.dumps({"ledger": real, "recorded_usd": 12.0, "version": 1}))
        elif pin_kind == "corrupt":
            pin.write_text("not json")
        elif pin_kind == "wrong_place":
            pin.write_text(json.dumps({**rec, "ledger": "/tmp/elsewhere/spend_ledger.jsonl"}))
        elif pin_kind == "firmlink":
            assert _firmlink(real, root) is not None                                      # (the rows below are built only where this host has one)
            pin.write_text(json.dumps({**rec, "ledger": str(_firmlink(real, root))}))
        return runs, led

    restore, adopt1, adopt2 = ("restore-from-pin", None), ("adopt-folder", "c1-r1"), ("adopt-folder", "c1-r2")
    named = {("gone", "none"): adopt1, ("empty", "none"): adopt1, ("cut", "none"): adopt2, ("edited", "none"): adopt1}
    import warnings
    has_firmlink = _firmlink(os.path.realpath(tmp_path / "probe"), tmp_path) is not None
    if not has_firmlink:                                                                  # never a pytest.skip: it would abort every row after it (Neon r40 F14)
        warnings.warn("this host has no /System/Volumes/Data spelling: the four 'firmlink' rows of this table are not built here")
    for ledger_state in ("gone", "empty", "cut", "edited"):
        for pin_kind in (("valid", "firmlink") if has_firmlink else ("valid",)):
            named[(ledger_state, pin_kind)] = restore
        for pin_kind in ("v1", "v1_with_spend", "corrupt", "wrong_place"):
            named[(ledger_state, pin_kind)] = None
    n = 0
    for (ledger_state, pin_kind), want in named.items():
        n += 1
        case = tmp_path / f"case{n}"
        runs, led = world(case, pin_kind, ledger_state)
        msg = c1.ledger_missing_reason(runs, led)
        cmds = {(m.group(1), m.group(2)) for m in re.finditer(r"--mode ([a-z-]+)(?: --run-id ([\w.-]+))?", msg or "")}
        assert cmds == ({want} if want else set()), (ledger_state, pin_kind, msg)
        if want:
            fresh, _ = world(tmp_path / f"fresh{n}", pin_kind, ledger_state)
            argv = ["--mode", want[0]] + (["--run-id", want[1]] if want[1] else [])
            capsys.readouterr()
            code = c1.main(argv, backend=FakeBackend(), environ=ENV, cwd=tmp_path, runs_dir=fresh, git=GIT)
            assert code == 0, (ledger_state, pin_kind, argv, capsys.readouterr().err)
        else:
            fresh, _ = world(tmp_path / f"fresh{n}", pin_kind, ledger_state)
            capsys.readouterr()
            code = c1.main(["--mode", "restore-from-pin"], backend=FakeBackend(), environ=ENV, cwd=tmp_path, runs_dir=fresh, git=GIT)
            assert code == c1.EXIT_REFUSED, (ledger_state, pin_kind, "restore-from-pin was accepted, so the gate should have named it")
            assert "ask the owner" in msg or "put it back" in msg, (ledger_state, pin_kind, msg)
            own_words = {"v1": ("old-format pin", "cannot be used to restore"), "v1_with_spend": ("old-format pin", "cannot be used to restore"),
                         "corrupt": ("cannot be read", "cannot be used to restore"), "wrong_place": ("is pinned to",)}[pin_kind]
            assert any(w in msg for w in own_words), (ledger_state, pin_kind, "the pin's own error is not said", msg)


def test_every_refusal_of_a_reservation_leaves_a_folder_with_no_lock_byte_identical(tmp_path):
    """Neon-lead item 9: reserve_spend takes the lock only after a read-only look has found nothing to refuse, so a refusal on a ledger
    folder that has no spend_ledger.lock leaves no lock, no pin, no folder. Every refusal of it is a row."""
    def seed(name, *recs, bak=True, pin=False):
        case = tmp_path / name
        _seed(case, *recs)
        if bak:
            _bak(case).write_bytes(_ledger(case).read_bytes())
        if pin:
            c1.write_pin(_ledger(case))
        return case

    def folder(case, rid, prereg=True):
        (case / "runs" / rid).mkdir(parents=True)
        if prereg:
            (case / "runs" / rid / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 5.0, "unmetered_reserve_usd": 0.5}}))
    rows = []
    rows.append(("cap too big, folder not made", tmp_path / "c0", None, ("c1-a", PAID, 30.0), c1.LedgerRefused, "a run's cap"))
    rows.append(("bad run id, folder not made", tmp_path / "c1x", None, ("", PAID, 1.0), c1.LedgerRefused, "run id"))
    rows.append(("free model, folder not made", tmp_path / "c2x", None, ("c1-a", FREE, 1.0), c1.LedgerRefused, "is free"))
    over_unpinned = seed("over_unpinned", _close("old", 88.5, 0.5))
    rows.append(("over the total, unpinned healthy", over_unpinned, None, ("c1-n", PAID, 1.0), c1.LedgerRefused, "over the owner's"))
    over_pinned = seed("over_pinned", _close("old", 88.5, 0.5), pin=True)
    rows.append(("over the total, pinned", over_pinned, None, ("c1-n", PAID, 1.0), c1.LedgerRefused, "over the owner's"))
    prior = seed("prior_76", _close("old", 75.51, 0.5))
    rows.append(("$76.01 prior + $13.00", prior, None, ("c1-n", PAID, 13.0), c1.LedgerRefused, "over the owner's"))
    reused = seed("reused", _close("c1-used", 1.0, 0.5))
    rows.append(("run id already in the ledger", reused, None, ("c1-used", PAID, 1.0), c1.LedgerRefused, "already in the ledger"))
    cut = seed("cut", _close("c1-a", 1.0, 0.5), _close("c1-b", 1.0, 0.5))
    _ledger(cut).write_text(_ledger(cut).read_text().splitlines()[0] + "\n")
    rows.append(("ledger cut, backup knows more", cut, None, ("c1-n", PAID, 1.0), c1.LedgerRefused, "lacks lines"))
    gone = tmp_path / "gone"
    folder(gone, "c1-old")
    rows.append(("ledger gone, a paid folder shows spend", gone, None, ("c1-n", PAID, 1.0), c1.LedgerRefused, "missing or empty"))
    stray = seed("stray", _close("old", 1.0, 0.5))
    (stray / "runs" / "stray.zip").write_bytes(b"PK\x03\\x04" + b"\x00" * 20)
    rows.append(("a stray archive in runs/", stray, None, ("c1-n", PAID, 1.0), c1.LedgerRefused, "stray"))
    wrong = seed("wrong", _close("old", 1.0, 0.5), pin=True)
    pin_rec = json.loads((wrong / "spend_ledger.pin").read_text())
    (wrong / "spend_ledger.pin").write_text(json.dumps({**pin_rec, "ledger": "/tmp/elsewhere/spend_ledger.jsonl"}))
    rows.append(("pin names another place", wrong, None, ("c1-n", PAID, 1.0), c1.LedgerRefused, "pinned to"))
    bad = seed("unreadable", _close("old", 1.0, 0.5), bak=False)
    _ledger(bad).write_text("not json\n")
    rows.append(("ledger unreadable", bad, None, ("c1-n", PAID, 1.0), ValueError, ""))
    linked = tmp_path / "linked"
    (linked / "real").mkdir(parents=True)
    (linked / "runs").symlink_to(linked / "real")
    rows.append(("the runs folder is a link", linked, None, ("c1-n", PAID, 1.0), c1.LedgerRefused, "symbolic link"))
    for label, case, _x, (rid, model, cap), exc, words in rows:
        for stale in (case / "runs" / "spend_ledger.lock", case / "spend_ledger.lock"):
            if stale.exists() and not stale.is_symlink():
                stale.unlink()                                                           # (a folder with no lock is the state under test)
        ledger = _ledger(case)
        before = _dir_state(case) if case.exists() else None
        with pytest.raises(exc, match=words or None):
            c1.reserve_spend(ledger, rid, model, cap)
        assert (_dir_state(case) if case.exists() else None) == before, (label, "a refusal changed the folder")
        assert not (case / "runs" / "spend_ledger.lock").exists(), label
    # the one refusal that CAN leave the lock: decided inside the lock because the state changed between the two looks
    case = seed("race", _close("old", 20.0, 0.5))
    ledger = _ledger(case)
    c1.RESERVE_TEST_HOOK = lambda: c1.append_ledger(ledger, _close("other", 68.0, 0.5))
    try:
        with pytest.raises(c1.LedgerRefused, match="over the owner's"):
            c1.reserve_spend(ledger, "c1-n", PAID, 1.0)
    finally:
        c1.RESERVE_TEST_HOOK = None
    assert (case / "runs" / "spend_ledger.lock").exists() and (case / "spend_ledger.pin").exists()    # the lock stays, and the healthy ledger was pinned first
    case = seed("race_unhealthy", _close("old", 1.0, 0.5))                                # the ledger turns unhealthy between the looks: not pinned
    ledger = _ledger(case)
    c1.RESERVE_TEST_HOOK = lambda: _bak(case).write_text(ledger.read_text() * 2)
    try:
        with pytest.raises(c1.LedgerRefused, match="lacks lines"):
            c1.reserve_spend(ledger, "c1-n", PAID, 1.0)
    finally:
        c1.RESERVE_TEST_HOOK = None
    assert (case / "runs" / "spend_ledger.lock").exists() and not (case / "spend_ledger.pin").exists()
    case = seed("race_folder", _close("old", 1.0, 0.5))                                   # a paid folder with no ledger line appears between the looks: not pinned
    ledger = _ledger(case)
    ghost = case / "runs" / "c1-ghost"

    def ghost_appears():
        ghost.mkdir()
        (ghost / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 5.0, "unmetered_reserve_usd": 0.5}}))
    c1.RESERVE_TEST_HOOK = ghost_appears
    try:
        with pytest.raises(c1.LedgerRefused, match="c1-ghost"):
            c1.reserve_spend(ledger, "c1-n", PAID, 1.0)
    finally:
        c1.RESERVE_TEST_HOOK = None
    assert (case / "runs" / "spend_ledger.lock").exists() and not (case / "spend_ledger.pin").exists()


def test_a_free_run_may_not_name_the_pin_or_its_temp_or_a_dangling_runs_folder_through_a_case_variant_a_link_or_a_hard_link(tmp_path, capsys):
    """Neon r39: every way to name a protected file or the runs folder is refused at the gate (exit 2, nothing written), not just the
    spelling of its own name; and a link to a runs folder that is not made yet is that folder."""
    _two_reservations(tmp_path)
    pin = tmp_path / "spend_ledger.pin"
    pin_bytes = pin.read_bytes()
    (tmp_path / "lnk.jsonl").symlink_to(pin)
    os.link(pin, tmp_path / "hard.jsonl")
    (tmp_path / "lnk_tmp.jsonl").symlink_to(tmp_path / "spend_ledger.pin.tmp")            # (the temp does not exist: a dangling link to a protected name)
    targets = [tmp_path / "lnk.jsonl", tmp_path / "hard.jsonl", tmp_path / "lnk_tmp.jsonl", tmp_path / "spend_ledger.pin.tmp"]
    if _case_insensitive(tmp_path):
        targets += [tmp_path / "SPEND_LEDGER.PIN", tmp_path / "Spend_Ledger.Pin.Tmp"]
    for n, target in enumerate(targets):
        before = _fs_snapshot(tmp_path)
        code, backend, run_dir = go(tmp_path, ["--mode", "bench", "--spend-ledger", str(target), *SMALL], run_id=f"c1-p{n}")
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and not run_dir.exists(), target.name
        assert pin.read_bytes() == pin_bytes and not (tmp_path / "spend_ledger.pin.tmp").exists() and _fs_snapshot(tmp_path) == before, target.name
    other = tmp_path / "gone-runs"
    (other / "elsewhere").mkdir(parents=True)
    (other / "dang").symlink_to(other / "runs")                                            # a link to a runs folder that is not made yet
    code, backend, run_dir = c1.main(["--run-id", "c1-d", "--mode", "bench", "--spend-ledger", str(other / "dang"), *SMALL],
                                     backend=FakeBackend(), environ=ENV, cwd=other, runs_dir=other / "runs", git=GIT), None, None
    assert code == c1.EXIT_REFUSED and not (other / "runs").exists()


def test_an_unjudgeable_spend_ledger_says_why_in_its_own_words(tmp_path, capsys):
    (tmp_path / "loopa").symlink_to(tmp_path / "loopb")
    (tmp_path / "loopb").symlink_to(tmp_path / "loopa")
    for spelled, reason in ((str(tmp_path / "loopa" / "f.jsonl"), "symbolic links"), ("a\x00b", "null")):
        capsys.readouterr()
        code = c1.main(["--run-id", "c1-u", "--mode", "bench", "--spend-ledger", spelled, *SMALL], backend=FakeBackend(), environ=ENV,
                       cwd=tmp_path, runs_dir=tmp_path / "runs", git=GIT)
        err = capsys.readouterr().err
        assert code == c1.EXIT_REFUSED and err.count("\n") == 1 and reason in err and "cannot be judged" in err, (spelled, err)


def test_folds_case_asks_the_volume_and_a_refused_pin_is_the_cautious_way_when_it_cannot_be_asked(tmp_path, monkeypatch):
    folder = tmp_path / "Zz"
    folder.mkdir()
    variant = str(tmp_path / "zZ")
    real_stat = os.stat
    other = tmp_path / "Other"
    other.mkdir()
    def stat_with(variant_answer):
        def fake(p, *a, **k):
            if str(p) == variant:
                if variant_answer == "missing":
                    raise FileNotFoundError(2, "no such file", str(p))
                if variant_answer == "other":
                    return real_stat(other)
                if variant_answer == "denied":
                    raise PermissionError(13, "denied", str(p))
            return real_stat(p, *a, **k)
        return fake
    for answer, expect in (("missing", False), ("other", False), ("denied", None)):    # a case-sensitive volume, another entry, cannot be told
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(c1.os, "stat", stat_with(answer))
            assert c1._folds_case(folder) is expect, answer
    with pytest.MonkeyPatch.context() as mp:                                           # the variant is the same entry: the volume folds case
        mp.setattr(c1.os, "stat", lambda p, *a, **k: real_stat(folder) if str(p) == variant else real_stat(p, *a, **k))
        assert c1._folds_case(folder) is True
    # the pin check refuses on a mismatch, so when the volume cannot be asked a case-different place is another place
    runs, ledger, _ = _pinned_live(tmp_path / "live")
    rec = json.loads(c1.pin_path(ledger).read_text())
    upper = str(ledger).replace("/live/", "/LIVE/")
    ledger.unlink()
    _bak(tmp_path / "live").unlink()
    c1.pin_path(ledger).write_text(json.dumps({**rec, "ledger": upper.replace("spend_ledger.jsonl", "Spend_Ledger_Moved.jsonl")}))
    monkeypatch.setattr(c1, "_folds_case", lambda folder: None)
    assert "is pinned to" in c1.pin_problem(ledger)
    with pytest.raises(c1.LedgerRefused, match="is pinned to"):
        c1._pin_for_restore(ledger)
    c1.pin_path(ledger).write_text(json.dumps({**rec, "ledger": str(ledger).replace("spend_ledger.jsonl", "SPEND_LEDGER.jsonl")}))
    assert "is pinned to" in c1.pin_problem(ledger)                                    # the same place spelled with other case, volume unknown: refused
    with pytest.raises(c1.LedgerRefused, match="is pinned to"):
        c1._pin_for_restore(ledger)                                                    # restore-from-pin refuses the same way (its own call, same `unsure`)
    monkeypatch.undo()
    assert ("is pinned to" not in (c1.pin_problem(ledger) or "")) is _case_insensitive(tmp_path)       # asked of the real volume: the same place only where it folds case (APFS does)


def test_link_kind_judges_the_target_itself_not_the_folders_the_scan_reaches(tmp_path):
    """`_link_kind` says "inside" only for a target in or below runs/; a target below a folder that ANOTHER link in runs/ leads to is still
    "outside" (the free-ledger gate counts such a folder as inside because the scan reaches it; the words about a link must not)."""
    runs = tmp_path / "runs"
    runs.mkdir()
    (tmp_path / "away" / "x" / "leaf").mkdir(parents=True)
    (runs / "c1-a").symlink_to(tmp_path / "away" / "x")
    (runs / "c1-b").symlink_to(tmp_path / "away" / "x" / "leaf")
    (runs / "c1-in").symlink_to(runs)
    assert c1._link_kind(runs / "c1-a", runs) == "outside" and c1._link_kind(runs / "c1-b", runs) == "outside"
    assert c1._link_kind(runs / "c1-in", runs) == "inside"
    assert c1._sits_inside(tmp_path / "away" / "x" / "f", runs) and not c1._sits_inside(tmp_path / "away" / "x" / "f", runs, scan_links=False)


# ------------------------------------------------------------------ a run folder that can be listed but not searched counts as spend
#
# _examinable(folder) and every judge of a run folder's entries  (repair 41; the six properties)
#   State: a run folder with a mode (0o755, 0o555, 0o444 = listable but not searchable, 0o000, 0o311 = searchable but not listable, 0o711
#     with an unreadable file inside) and contents (spent: a cost line and a final.json; never-spent free: a free prereg; the asking
#     run's own fresh folder: a fresh paid prereg), in a ledger folder with a closed $2 ledger, its backup and its pin.
#   Transitions: none for the judges (they only read); reserve_spend and the paid gate may append a reservation.
#   Preconditions: any folder; a refusal is LedgerRefused (reserve_spend) or exit 2 + one line (the gate); no judge raises.
#   Postconditions: a folder that cannot be listed, or whose listed names cannot all be examined (lstat), is UNREADABLE and counts as
#     spend wherever a run folder is judged; a readable, searchable folder counts exactly when it shows spend; the asking run's own
#     folder is skipped only when it is a real directory holding nothing but the files of a run that has not opened its client yet,
#     with a readable paid prereg and a log that names that model (see the own-folder table below).
#   Invariants: what is refused leaves the ledger, backup, pin and folder names byte-identical and creates no lock; the verdict does
#     not depend on whether the Python in use raises or swallows the error that os.path.lexists/exists/is_dir meet in such a folder.
#   Liveness: every judge returns on every row.

def _run_folder_world(root, kind, mode, name, pinned=True):
    runs = root / "runs"
    runs.mkdir(parents=True)
    ledger = runs / "spend_ledger.jsonl"
    c1.append_ledger(ledger, _close("c1-old", 2.0, 0.0))
    shutil.copy(ledger, str(ledger) + ".bak")
    if pinned:
        c1.write_pin(ledger)
    folder = runs / name
    folder.mkdir()
    paid_prereg = json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 5.0, "unmetered_reserve_usd": 0.5}})

    def spent_files(where):
        (where / "prereg.json").write_text(paid_prereg)
        (where / "metrics.jsonl").write_text(json.dumps({"kind": "train", "cost_usd": 4.0}) + "\n")
        (where / "final.json").write_text(json.dumps({"status": "done", "spent_usd": 4.0}))
    if kind == "container":                                                            # an archive folder (no run marker)
        (folder / "c1-y").mkdir()
        if mode != "0o711+unreadable file":                                            # (that row holds an unreadable ignorable log only: nothing else refuses it)
            spent_files(folder / "c1-y")
    elif kind == "spent":
        spent_files(folder)
    elif kind == "free":
        (folder / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    else:                                                                              # the asking run's own fresh folder
        (folder / "prereg.json").write_text(paid_prereg)
    if mode == "0o711+unreadable file":
        hidden = folder / ("a.log" if kind == "container" else "metrics.jsonl")      # (a.log is an ignorable name: only its mode can refuse it)
        hidden.write_text(hidden.read_text() if hidden.exists() else "")
        hidden.chmod(0)
        folder.chmod(0o711)
    else:
        folder.chmod(int(mode, 8))
    return runs, ledger, folder


def _open_up(folder):
    folder.chmod(0o755)
    for q in folder.iterdir():
        q.chmod(0o755 if q.is_dir() else 0o644)
        if q.is_dir():
            _open_up(q)


def _ledger_folder_state(runs, folder):
    """What a refusal must leave exactly as it was: the ledger, its backup, its pin and every name in runs/ (not the folder under test)."""
    out = {n: (runs / n).read_bytes() for n in sorted(os.listdir(runs)) if (runs / n).is_file()}
    pin = runs.parent / "spend_ledger.pin"
    out["pin"] = pin.read_bytes() if pin.exists() else None                              # (None: an unpinned ledger must stay unpinned)
    out["names"] = sorted(os.listdir(runs))
    out["beside runs/"] = sorted(os.listdir(runs.parent))                                # (no .pin.tmp or other leftover)
    out["lock"] = (runs / "spend_ledger.lock").exists()
    return out


def _judges(label, runs, ledger, folder, kind, blocked, hidden, spend, own, asking):
    """The read-only judges of one run folder (kind: spent, free or own), each with its stated verdict."""
    counted = spend and not (own and not hidden)                                       # the asking run's own fresh folder is skipped only when it is readable
    assert c1._shows_money(folder) is counted, label
    assert c1._shows_money(folder, free=True) is counted, label                        # (a free run's own records cost nothing, but nothing unreadable is free)
    assert bool(c1._post_open_records(folder)) is (kind == "spent" or hidden), label
    assert bool(c1._unreadable_files(folder)) is hidden, label
    assert c1._prereg_or_folder_unreadable(folder) is True, label                       # (every kind here has a prereg.json: it is seen, or its absence cannot be trusted)
    assert c1._never_spent(folder) is (kind != "spent" and not hidden), label
    assert c1._fresh_own(folder) is (own and not hidden), label                          # only the asking run's own fresh, readable, paid folder
    assert c1._only_a_never_spent_run(folder, PAID) is (own and not hidden), label
    status = c1._folder_status(folder)
    assert status == (("unreadable", None) if blocked else (("free", FREE) if kind == "free" else ("paid", PAID))), (label, status)
    assert (c1._c0_status(folder)[0] == "unreadable") is blocked, label
    assert (c1.close_evidence(folder, "paid") is None) is hidden, label                  # nothing is booked from files that cannot be read
    said = c1.folders_vs_ledger(runs, ledger, skip=asking)
    assert (said is not None) is counted, (label, said)
    if blocked:
        assert "cannot be" in said and "treated as spend" in said and "nested folder" not in said and "adopt-folder" not in said, (label, said)


def _judge_table(tmp_path, capsys, behaviour):
    for kind in ("spent", "free", "own", "container"):
        for mode in ("0o755", "0o555", "0o444", "0o000", "0o311", "0o711+unreadable file"):
            label = f"{behaviour}/{kind}/{mode}"
            blocked = mode in ("0o444", "0o000", "0o311")                                # folder-level: cannot be listed or searched
            hidden = blocked or mode == "0o711+unreadable file"                           # something in it cannot be read
            container = kind == "container"
            own = kind == "own"
            spend = container or kind == "spent" or hidden                                # the verdict every guard must reach
            counted = spend and not (own and not hidden)
            name = "c1-asking" if own else "c1-x"
            asking = name if own else "other-run"
            tag = f"{kind}-{mode}".replace("+", "_").replace(" ", "_")
            runs, ledger, folder = _run_folder_world(tmp_path / f"j-{tag}", kind, mode, name)       # the read-only judges
            try:
                if container:                                                           # only the scan sees the run inside an archive folder
                    said = c1.folders_vs_ledger(runs, ledger)
                    assert said is not None, (label, "a container that holds spend (or cannot be examined) was passed")
                    if blocked:                                                         # the true line: it cannot be examined (not "a stray file")
                        words = "cannot be examined" if mode == "0o444" else "cannot be listed"        # (listable but not searchable / not listable)
                        assert words in said and "treated as spend" in said and "not a run folder" not in said, (label, said)
                        mine = [m for _a, rel, _d, m in c1._scan_folders(runs, ledger) if rel.startswith("c1-x")]
                        assert len(mine) == 1 and "never advises moving it out or removing it" in mine[0], (label, mine)      # one line, and it never advises moving or removing
                else:
                    _judges(label, runs, ledger, folder, kind, blocked, hidden, spend, own, asking)
            finally:
                _open_up(folder)
            if not container:                                                           # ledger_looks_deleted: a blank ledger beside the folder
                runs, ledger, folder = _run_folder_world(tmp_path / f"d-{tag}", kind, mode, name)
                try:
                    ledger.write_text("")
                    assert c1.ledger_looks_deleted(runs, ledger, skip=asking) == (name if counted else None), label
                finally:
                    _open_up(folder)
            for pinned in (True, False):                                                # reserve_spend, on a pinned and on an unpinned ledger
                runs, ledger, folder = _run_folder_world(tmp_path / f"r-{tag}-{pinned}", kind, mode, name, pinned=pinned)
                try:
                    before = _ledger_folder_state(runs, folder)
                    if counted:
                        with pytest.raises(c1.LedgerRefused) as ei:
                            c1.reserve_spend(ledger, asking, PAID, 5.0)
                        assert not isinstance(ei.value, c1.LedgerPartial), label
                        assert _ledger_folder_state(runs, folder) == before, (label, pinned, "a refusal changed the folder (no pin, no lock, no leftover)")
                    else:
                        c1.reserve_spend(ledger, asking, PAID, 5.0)
                        assert lines(ledger)[-1]["event"] == "reserve", label
                finally:
                    _open_up(folder)
            if not own:                                                                 # the paid gate (the asking run's own folder is made by the gate itself)
                runs, ledger, folder = _run_folder_world(tmp_path / f"g-{tag}", kind, mode, name)
                try:
                    before = _ledger_folder_state(runs, folder)
                    capsys.readouterr()
                    code, backend, run_dir = go(tmp_path / f"g-{tag}", ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", "5", *RES0, *SMALL],
                                                run_id="c1-new")
                    err = capsys.readouterr().err
                    if counted:
                        assert code == c1.EXIT_REFUSED and backend.opened == 0 and err.count("\n") == 1, (label, code, err)
                        assert not run_dir.exists() and _ledger_folder_state(runs, folder) == before, (label, "a refusal changed the folder")
                    else:
                        assert code == 0 and backend.opened == 1, (label, code, err)
                finally:
                    _open_up(folder)


def test_every_judge_of_a_run_folder_counts_one_that_cannot_be_searched_as_spend_over_every_mode_and_content(tmp_path, capsys, monkeypatch):
    """The table, run twice: with this Python's pathlib, and with pathlib made to SWALLOW the permission error the way Python 3.15's
    exists/is_dir/is_file do (the verdict must not depend on which)."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder: the modes under test change nothing for it")
    _judge_table(tmp_path / "as-is", capsys, "this-python")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "exists", lambda self, *a, **k: os.path.exists(self))
        mp.setattr(Path, "is_dir", lambda self, *a, **k: os.path.isdir(self))
        mp.setattr(Path, "is_file", lambda self, *a, **k: os.path.isfile(self))
        _judge_table(tmp_path / "swallow", capsys, "pathlib-swallows-errors")


# ------------------------------------------------------------------ the asking run's own folder is skipped only when it is exactly a fresh run's
#
# _fresh_own(folder) and the three places that skip it  (repair 42; the six properties)
#   State: runs/<asking-id> in one of the own-folder states below, in a ledger folder with a closed ledger (and its pin).
#   Transitions: none for the judges; reserve_spend may append one reservation.
#   Preconditions: any state; a refusal is LedgerRefused (reserve_spend) or exit 2 (the gate); nothing raises.
#   Postconditions: the folder is skipped (as if it were not there) ONLY when it is a real directory that can be examined and holds
#     nothing but prereg.json, train.log, anti_gaming.json and metrics.jsonl (regular files), a readable prereg for a paid model, a
#     train.log (if any) that can be read and names only that model, no final.json and no sign of spend. Anything else is judged like
#     every other folder (hidden spend, a link, a nested folder, an unreadable or garbled file, anti_gaming.json included, a C0 pair, another model's log).
#   Invariants: a refusal changes nothing (ledger, backup, pin or no pin, run-folder names); an accepted reservation of a fresh or
#     missing own folder fits the owner's total ($38.4961 + $19.5 fits); the verdict is the same with or without pathlib raising.
#   Liveness: every row returns.

def _own_world(root, state, prior):
    runs = root / "runs"
    runs.mkdir(parents=True)
    ledger = runs / "spend_ledger.jsonl"
    c1.append_ledger(ledger, _close("c1-old", prior, 0.0))
    shutil.copy(ledger, str(ledger) + ".bak")
    c1.write_pin(ledger)
    own = runs / "c1-asking"
    paid_prereg = json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 5.0, "unmetered_reserve_usd": 0.5}})
    spent = json.dumps({"kind": "train", "cost_usd": 20.0}) + "\n"
    outside = root / "outside"
    cleanup = []
    if state == "missing":
        return runs, ledger, own, cleanup
    if state in ("fresh", "fresh+log+anti_gaming+prereg line"):
        own.mkdir()
        (own / "prereg.json").write_text(paid_prereg)
        if state != "fresh":
            (own / "train.log").write_text(_c0_line(PAID, "c1-asking"))
            (own / "anti_gaming.json").write_text("{}\n")
            (own / "metrics.jsonl").write_text(json.dumps({"kind": "prereg"}) + "\n")
    elif state == "link to an outside paid orphan":
        (outside / "orphan").mkdir(parents=True)
        (outside / "orphan" / "prereg.json").write_text(paid_prereg)
        own.symlink_to(outside / "orphan")
    elif state == "link to runs/":
        own.symlink_to(runs)
    else:
        own.mkdir()
        (own / "prereg.json").write_text(paid_prereg)
        if state == "prereg unreadable (0o000)":
            (own / "prereg.json").chmod(0)
        elif state == "prereg garbled":
            (own / "prereg.json").write_text("not json")
        elif state == "prereg names a free model":
            (own / "prereg.json").write_text(json.dumps({"base_model": FREE}))
        elif state == "train.log unreadable (0o000)":
            (own / "train.log").write_text(_c0_line(PAID, "c1-asking"))
            (own / "train.log").chmod(0)
        elif state == "train.log empty (readable)":                       # a readable log that names no model proves nothing about the run (Neon r42 mutant 1)
            (own / "train.log").write_text("")
        elif state == "train.log garbled (names no model)":
            (own / "train.log").write_text("not a log line\n")
        elif state == "anti_gaming.json is a JSON list":
            (own / "anti_gaming.json").write_text("[]\n")
        elif state == "train.log names another model":
            (own / "train.log").write_text(_c0_line(FREE, "c1-asking"))
        elif state == "C0 tasks.jsonl beside the prereg":
            (own / "tasks.jsonl").write_text("{}\n")
        elif state == "nested spent run":
            (own / "c1-spent").mkdir()
            (own / "c1-spent" / "prereg.json").write_text(paid_prereg)
            (own / "c1-spent" / "metrics.jsonl").write_text(spent)
        elif state == "nested non-empty 0o444 folder":
            (own / "inner").mkdir()
            (own / "inner" / "x").write_text("x")
            (own / "inner").chmod(0o444)
        elif state == "nested non-empty 0o000 folder":
            (own / "inner").mkdir()
            (own / "inner" / "x").write_text("x")
            (own / "inner").chmod(0)
        elif state == "final.json present":
            (own / "final.json").write_text(json.dumps({"status": "done", "spent_usd": 0.0, "steps": 0, "eval_points": 0}))
        elif state == "pre-open final.json (a refusal's report)":
            (own / "final.json").write_text(json.dumps({"status": "refused: no", "spent_usd": 0.0, "steps": 0, "eval_points": 0}))
        elif state == "cost line in metrics.jsonl":
            (own / "metrics.jsonl").write_text(spent)
        elif state == "unreadable metrics.jsonl (0o000)":
            (own / "metrics.jsonl").write_text(json.dumps({"kind": "prereg"}) + "\n")
            (own / "metrics.jsonl").chmod(0)
        elif state == "a stray file":
            (own / "notes.txt").write_text("x")
        elif state == "anti_gaming.json unreadable (0o000)":              # inert, but a file that cannot be read is judged like every other folder (Neon r42 F3)
            (own / "anti_gaming.json").write_text("{}\n")
            (own / "anti_gaming.json").chmod(0)
        elif state == "anti_gaming.json garbled":
            (own / "anti_gaming.json").write_text("not json")
        elif state == "anti_gaming.json is a link":
            (root / "elsewhere.json").write_text("{}\n")
            (own / "anti_gaming.json").symlink_to(root / "elsewhere.json")
        elif state == "metrics.jsonl is a folder":
            (own / "metrics.jsonl").mkdir()
        elif state == "train.log only (no prereg.json)":
            (own / "prereg.json").unlink()
            (own / "train.log").write_text(_c0_line(PAID, "c1-asking"))
        elif state == "folder 0o444":
            own.chmod(0o444)
        elif state == "folder 0o000":
            own.chmod(0)
    return runs, ledger, own, cleanup


_OWN_SKIPPED = ("fresh", "fresh+log+anti_gaming+prereg line", "missing")                 # skipped (or absent): the states a fresh run has
_OWN_NOT_SPEND = _OWN_SKIPPED + ("prereg names a free model",)                           # (a free prereg is not skipped, but it holds no spend either)
_OWN_LOOKS_EMPTY = ("link to runs/",)      # ledger_looks_deleted shows nothing for this one (runs/ itself holds no run file); the scan and reserve_spend still refuse it
_OWN_STATES = _OWN_SKIPPED + ("prereg unreadable (0o000)", "prereg garbled", "prereg names a free model", "train.log unreadable (0o000)",
                              "train.log names another model", "C0 tasks.jsonl beside the prereg", "nested spent run",
                              "nested non-empty 0o444 folder", "nested non-empty 0o000 folder", "link to an outside paid orphan",
                              "link to runs/", "final.json present", "pre-open final.json (a refusal's report)", "cost line in metrics.jsonl", "unreadable metrics.jsonl (0o000)",
                              "a stray file", "anti_gaming.json is a link", "anti_gaming.json unreadable (0o000)", "anti_gaming.json garbled", "anti_gaming.json is a JSON list", "train.log empty (readable)", "train.log garbled (names no model)", "metrics.jsonl is a folder", "train.log only (no prereg.json)",
                              "folder 0o444", "folder 0o000")


def _own_table(tmp_path, capsys, behaviour):
    for n, state in enumerate(_OWN_STATES):
        label = f"{behaviour}/{state}"
        skipped = state in _OWN_NOT_SPEND
        prior, cap = (38.4961, 19.5) if skipped else (2.0, 5.0)                             # a clean fitting run is accepted: 38.4961 + 19.5 <= 89
        # --- the judges, read only
        runs, ledger, own, _c = _own_world(tmp_path / f"j{n}", state, prior)
        try:
            said = c1.folders_vs_ledger(runs, ledger, skip="c1-asking")
            assert (said is None) is skipped, (label, said)
            assert c1._fresh_own(own) is (state in _OWN_SKIPPED and state != "missing"), label
            blank = ledger
            blank.write_text("")
            found = c1.ledger_looks_deleted(runs, blank, skip="c1-asking")
            assert (found is None) is (skipped or state in _OWN_LOOKS_EMPTY), (label, found)
        finally:
            _unlock_tree(runs)
        # --- reserve_spend direct: refused with nothing written, or accepted
        for pinned in (True, False):
            runs, ledger, own, _c = _own_world(tmp_path / f"r{n}{pinned}", state, prior)
            if not pinned:
                (runs.parent / "spend_ledger.pin").unlink()
            try:
                before = _ledger_folder_state(runs, own) if own.exists() or own.is_symlink() else _ledger_folder_state(runs, runs)
                if skipped:
                    c1.reserve_spend(ledger, "c1-asking", PAID, cap)
                    assert lines(ledger)[-1]["event"] == "reserve" and lines(ledger)[-1]["reserved_usd"] == cap, label
                else:
                    with pytest.raises(c1.LedgerRefused) as ei:
                        c1.reserve_spend(ledger, "c1-asking", PAID, cap)
                    assert not isinstance(ei.value, c1.LedgerPartial), label
                    assert (_ledger_folder_state(runs, own) if own.exists() or own.is_symlink() else _ledger_folder_state(runs, runs)) == before, (label, pinned)
            finally:
                _unlock_tree(runs)
        # --- the paid gate: the folder is made by the gate itself, so any existing own folder refuses it; a missing one is accepted
        runs, ledger, own, _c = _own_world(tmp_path / f"g{n}", state, prior)
        try:
            capsys.readouterr()
            code, backend, run_dir = go(tmp_path / f"g{n}", ["--mode", "bench", "--base-model", PAID, "--cost-cap-usd", str(cap), *RES0, *SMALL],
                                        run_id="c1-asking")
            err = capsys.readouterr().err
            if state == "missing":
                assert code == 0 and backend.opened == 1, (label, code, err)
            else:
                assert code == c1.EXIT_REFUSED and backend.opened == 0 and err.count("\n") == 1, (label, code, err)
        finally:
            _unlock_tree(runs)


def _unlock_tree(root):
    for dirpath, dirnames, filenames in os.walk(root):
        for q in [dirpath] + [os.path.join(dirpath, d) for d in dirnames]:
            if not os.path.islink(q):
                os.chmod(q, 0o755)
        for f in filenames:
            q = os.path.join(dirpath, f)
            if not os.path.islink(q):
                os.chmod(q, 0o644)


def test_the_asking_runs_own_folder_is_skipped_only_when_it_is_exactly_a_fresh_runs_over_every_state_and_caller(tmp_path, capsys):
    """F1 (Neon r41, spend safety): a direct reserve_spend must not be told "nothing here" by a folder that holds hidden spend."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder: the modes under test change nothing for it")
    _own_table(tmp_path / "as-is", capsys, "this-python")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "exists", lambda self, *a, **k: os.path.exists(self))
        mp.setattr(Path, "is_dir", lambda self, *a, **k: os.path.isdir(self))
        mp.setattr(Path, "is_file", lambda self, *a, **k: os.path.isfile(self))
        _own_table(tmp_path / "swallow", capsys, "pathlib-swallows-errors")


def test_clear_orphan_names_a_sibling_that_cannot_be_read_as_unreadable_not_as_c0_log_evidence(tmp_path, capsys):
    """Neon r41 F2: a C1 sibling folder (no train.log) that is 0o000, 0o311, 0o111, 0o200 or a non-empty 0o444 is refused with the
    true line (it cannot be read or listed), never with the false "holds C0-style evidence (a train.log ...)"."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    for n, mode in enumerate((0o000, 0o311, 0o111, 0o200, 0o444)):
        case = tmp_path / f"m{n}"
        _healthy(case)
        _orphan(case, "c1-target")
        sib = _orphan(case, "c1-locked")
        try:
            sib.chmod(mode)
            capsys.readouterr()
            code, _ = _clear(case, "c1-target")
            err = capsys.readouterr().err
        finally:
            sib.chmod(0o755)
        assert code == c1.EXIT_REFUSED and err.count("\n") == 1, (oct(mode), err)
        assert "cannot be read or listed" in err and "C0-style" not in err and "train.log" not in err, (oct(mode), err)
        assert (case / "runs" / "c1-target" / "prereg.json").exists() and not (case / "runs" / "c1-target" / "prereg.json.cleared").exists()


def test_a_runs_folder_or_its_parent_that_cannot_be_searched_is_never_read_as_empty_or_as_having_no_pin(tmp_path):
    """Neon r41 F5, F6, F7 and r42 F1, F2, F7 (fail-closed), 2 pathlib behaviours x runs/ or GYM_HOME at 0o444 / 0o000 x 7 judges, each
    ASSERTED here: folders_vs_ledger refuses and says what is true (listed-not-searched, cannot be listed, cannot be searched);
    prior_paid_spend raises (never 0.0); pin_problem is never None and never counts 0 lines; ledger_looks_deleted never returns None;
    ledger_missing_reason (beside a blank ledger) says runs/ cannot be examined and blames no run folder and names no command;
    write_pin / update_pin / ensure_pin change nothing; and with the permissions back the same state is judged as the real spend."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    for swallow in (False, True):
        for target, mode in (("runs", 0o444), ("runs", 0o000), ("home", 0o444), ("home", 0o000)):
            label = f"{'swallow' if swallow else 'as-is'}/{target}/{oct(mode)}"
            root = tmp_path / f"{'s' if swallow else 'a'}-{target}-{oct(mode)}"
            runs = root / "home" / "runs"
            runs.mkdir(parents=True)
            ledger = runs / "spend_ledger.jsonl"
            c1.append_ledger(ledger, _close("c1-old", 2.0, 0.0))
            shutil.copy(ledger, str(ledger) + ".bak")
            c1.write_pin(ledger)
            paid = runs / "c1-paid"
            paid.mkdir()
            (paid / "prereg.json").write_text(json.dumps({"base_model": PAID}))
            (paid / "metrics.jsonl").write_text(json.dumps({"kind": "train", "cost_usd": 4.0}) + "\n")
            ext = root / "ext"                                                             # a blank ledger beside runs/ (the F5 layout)
            ext.mkdir()
            ext_ledger = ext / "spend_ledger.jsonl"
            ext_ledger.write_text("")
            pin = c1.pin_path(ledger)
            pin_before = pin.read_bytes()
            ledger_before = ledger.read_bytes()
            locked = runs if target == "runs" else root / "home"
            try:
                locked.chmod(mode)
                with pytest.MonkeyPatch.context() as mp:
                    if swallow:                                                            # a Python whose pathlib reads every error as "no"
                        mp.setattr(Path, "exists", lambda self, *a, **k: os.path.exists(self))
                        mp.setattr(Path, "is_dir", lambda self, *a, **k: os.path.isdir(self))
                        mp.setattr(Path, "is_file", lambda self, *a, **k: os.path.isfile(self))
                    said = c1.folders_vs_ledger(runs, ledger)
                    assert said and "treated as spend" in said and ("cannot be examined" in said or "cannot be listed" in said), (label, said)
                    if target == "runs" and mode == 0o444:
                        assert "can be read but not searched" in said, (label, said)       # TRUE: it lists, it does not search
                    if target == "runs" and mode == 0o000:
                        assert "cannot be listed" in said and "read but not searched" not in said, (label, said)
                    if target == "home":
                        assert "cannot be examined" in said and "PermissionError" in said and "read but not searched" not in said, (label, said)
                    with pytest.raises(OSError):                                           # never 0.0
                        c1.prior_paid_spend(ledger)
                    problem = c1.pin_problem(ledger)
                    assert problem and "0 lines" not in problem and "restore-from-pin" not in problem, (label, problem)
                    assert c1.ledger_looks_deleted(runs, ext_ledger), label               # never None: runs/ cannot be shown to hold no spend
                    why = c1.ledger_missing_reason(runs, ext_ledger)
                    assert why and "runs/ cannot be examined" in why and "owner decides" in why, (label, why)
                    assert "adopt-folder" not in why and "run runs" not in why and "--run-id" not in why, (label, why)
                    for writer in (lambda: c1.write_pin(ledger, update=True), lambda: c1.update_pin(ledger)):
                        with pytest.raises((OSError, c1.LedgerRefused)):
                            writer()
                    if target == "home":
                        with pytest.raises(OSError):
                            c1.ensure_pin(ledger)
                    if target == "home":                                                   # the pin sits beside runs/, in the folder that cannot be searched
                        assert "cannot be examined" in (c1.pin_problem(ledger) or ""), label
                        with pytest.raises(c1.LedgerRefused, match="cannot be examined"):
                            c1._pin_for_restore(ledger)
                        assert "cannot be examined" in (c1.ledger_missing_reason(runs, ledger) or ""), label
            finally:
                locked.chmod(0o755)
            assert pin.read_bytes() == pin_before and ledger.read_bytes() == ledger_before, label     # nothing was written
            assert c1.prior_paid_spend(ledger) == 2.0, label                                         # the way back: the real answers
            back = c1.folders_vs_ledger(runs, ledger)
            assert back and "c1-paid" in back and "cannot be examined" not in back, (label, back)
            assert c1.ledger_looks_deleted(runs, ext_ledger) == "c1-paid", label


def test_an_empty_run_folder_that_cannot_be_searched_is_unreadable_to_every_judge(tmp_path):
    """Neon r41 F3: an EMPTY 0o444 (or 0o400) folder lists nothing to examine, yet it cannot be searched: it must read the same as
    0o000 to every judge, `_holds_run` (the nested-folder judge) and the scan included (no judge says "clear" while another says
    "unreadable"; Neon r42 F4), at the top of runs/ and nested inside a free run folder, and in the message that names it."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    for mode in (0o444, 0o400, 0o000, 0o311):
        runs, ledger = _live_layout(tmp_path / f"m{mode}")
        assert c1.ensure_pin(ledger) is True
        empty = runs / "c1-empty"
        empty.mkdir()
        try:
            empty.chmod(mode)
            assert c1._examinable(empty) is False, oct(mode)
            assert c1._folder_status(empty) == ("unreadable", None), oct(mode)
            assert c1._shows_money(empty) is True and c1._never_spent(empty) is False and c1._fresh_own(empty) is False, oct(mode)
            assert c1._c0_status(empty)[0] == "unreadable", oct(mode)
            assert c1._holds_run(empty) is True, oct(mode)
            rels = [rel for _ok, rel, _d, _m in c1._scan_folders(runs, ledger)]
            assert rels == ["c1-empty"], (oct(mode), rels)                                  # it names itself ONCE, never "c1-empty/c1-empty"
            said = c1.folders_vs_ledger(runs, ledger)
            assert said and "c1-empty" in said and "treated as spend" in said, (oct(mode), said)
            if mode in (0o444, 0o400):                                              # it lists (so it is not "cannot be listed") and it is the folder ITSELF
                assert "(it can be read but not searched)" in said and "a folder above it" not in said, (oct(mode), said)
            else:
                assert "cannot be listed" in said, (oct(mode), said)
        finally:
            empty.chmod(0o755)
        shutil_rm(empty)
        free = runs / "c1-free"                                                       # the same folder NESTED inside a free run folder
        free.mkdir()
        _plant_free_prereg(free)
        inner = free / "inner"
        inner.mkdir()
        assert c1.folders_vs_ledger(runs, ledger) is None and c1._holds_run(inner) is False       # (readable and empty: nothing to hide)
        try:
            inner.chmod(mode)
            assert c1._holds_run(inner) is True, oct(mode)
            said = c1.folders_vs_ledger(runs, ledger)
            assert said and "c1-free" in said and "inner/" in said and "treated as spend" in said, (oct(mode), said)
            link = runs / "c1-free" / "viainner"                                       # a link inside the run folder to such a folder
            link.symlink_to(inner)
            assert c1._holds_run(link) is True, oct(mode)
        finally:
            inner.chmod(0o755)
        assert c1._holds_run(inner) is False and c1._holds_run(link) is False                  # the way back: readable and empty again, both read as nothing
        link.unlink()
        assert c1.folders_vs_ledger(runs, ledger) is None


def test_ledger_looks_deleted_names_a_runs_folder_it_cannot_search_and_a_link_into_one(tmp_path):
    """Neon r41 F5: with the ledger blank (kept OUTSIDE runs/, so it can be read), runs/ at 0o444 holding spend is named, and so is a link
    into a folder that cannot be searched, with this Python's pathlib and with one that swallows the error."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    for swallow in (False, True):
        root = tmp_path / ("s" if swallow else "a")
        (root / "ext").mkdir(parents=True)
        ledger = root / "ext" / "spend_ledger.jsonl"
        ledger.write_text("")
        runs = root / "runs"
        (runs / "c1-paid").mkdir(parents=True)
        (runs / "c1-paid" / "prereg.json").write_text(json.dumps({"base_model": PAID}))
        secret = root / "secret444"
        (secret / "c1-paid").mkdir(parents=True)
        (secret / "c1-paid" / "prereg.json").write_text(json.dumps({"base_model": PAID}))
        with pytest.MonkeyPatch.context() as mp:
            if swallow:
                mp.setattr(Path, "exists", lambda self, *a, **k: os.path.exists(self))
                mp.setattr(Path, "is_dir", lambda self, *a, **k: os.path.isdir(self))
            try:
                runs.chmod(0o444)
                assert c1.ledger_looks_deleted(runs, ledger) == "runs", swallow            # runs/ itself cannot be searched
            finally:
                runs.chmod(0o755)
            (runs / "c1-paid" / "prereg.json").unlink()                                      # now runs/ is clean but for a link into a folder that cannot be searched
            (runs / "c1-paid").rmdir()
            (runs / "c1-link").symlink_to(secret / "c1-paid")
            try:
                secret.chmod(0o444)
                assert c1.ledger_looks_deleted(runs, ledger) == "c1-link", swallow
            finally:
                secret.chmod(0o755)


# ======================================================================================== repair 43 (full bar: Neon r40 F1-F16, r41 leftovers, r42 F1-F7)
#
# 100x properties for the guards touched in repair 43 (each has a table below and a mutant in tools/c1_mutants.py):
#   _stat_strict / _exists_strict / _is_file_strict   Transitions: none (read only). Preconditions: any path. Postconditions: None/False
#     only for "no such file" (ENOENT, ENOTDIR); every other error (EACCES from a folder above, a link loop, a name too long) RAISES
#     OSError. Invariants: the answer is the same with pathlib raising or swallowing. Liveness: returns or raises.
#   _folds_case / _swap_ascii_case   Postconditions: the answer is the one of the volume holding the NAMES (a mount point is asked through
#     a name inside it, never through its own name, which the volume above reads); only ASCII letters change case (a dotless i stays).
#   _runs_root_unexaminable / ledger_looks_deleted / ledger_missing_reason   runs/ (or a folder above it) that cannot be searched, a loop,
#     a runs/ that cannot be listed, one that lists but does not search: ALL "cannot be examined", never None, and said as what each is;
#     no run folder is blamed and no command is named for runs/ itself.
#   _holds_run   an empty folder that cannot be searched holds a run (it cannot be shown not to).
#   judge adoptability   a folder is adoptable only if adopt-folder would accept it (readable kind, readable cost evidence).

def test_exists_strict_answers_only_no_such_file_and_raises_every_other_error_on_both_pathlib_behaviours(tmp_path):
    """The strict primitives over a table of paths, as-is and with pathlib patched to swallow errors (a Python 3.15 behaviour)."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    (tmp_path / "file").write_text("x")
    (tmp_path / "dir").mkdir()
    (tmp_path / "loop").symlink_to("loop")
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    (sealed / "inner").write_text("x")
    rows = (  # (path, exists, is_file, raises)
        (tmp_path / "file", True, True, False), (tmp_path / "dir", True, False, False), (tmp_path / "nowhere", False, False, False),
        (tmp_path / "file" / "below", False, False, False),                                      # ENOTDIR: absent
        (tmp_path / "dangling", False, False, False),                                           # ENOENT through a link: absent
        (tmp_path / "loop", None, None, True),                                                  # ELOOP: an error, never "absent"
        (sealed / "inner", None, None, True), (sealed / "none", None, None, True),              # EACCES from the folder above
    )
    try:
        sealed.chmod(0o444)
        for swallow in (False, True):
            with pytest.MonkeyPatch.context() as mp:
                if swallow:
                    mp.setattr(Path, "exists", lambda self, *a, **k: os.path.exists(self))
                    mp.setattr(Path, "is_file", lambda self, *a, **k: os.path.isfile(self))
                for path, exists, is_file, raises in rows:
                    label = (swallow, str(path.relative_to(tmp_path)))
                    if raises:
                        with pytest.raises(OSError):
                            c1._exists_strict(path)
                        with pytest.raises(OSError):
                            c1._is_file_strict(path)
                    else:
                        assert c1._exists_strict(path) is exists and c1._is_file_strict(path) is is_file, label
    finally:
        sealed.chmod(0o755)


def test_the_ledger_and_pin_readers_never_read_an_error_as_absent_on_either_pathlib(tmp_path):
    """Neon r41 F6/F7 and r42 N1: write_pin / update_pin refuse a ledger the guard refuses (a link, a folder, a ledger that cannot be
    examined) and change nothing; prior_paid_spend, _ledger_lines, _lines_missing and check_ledger_path RAISE on an error (never 0.0 /
    [] / 0 / "not there") and `_blank` is never True for one; with a symlinked ledger folder the pin is not rewritten.
    `ledger_run_ids` is documented best effort (an error gives the empty set: the start checks refuse separately), asserted as that."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    for swallow in (False, True):
        root = tmp_path / ("s" if swallow else "a")
        runs = root / "home" / "runs"
        runs.mkdir(parents=True)
        ledger = runs / "spend_ledger.jsonl"
        c1.append_ledger(ledger, _close("c1-old", 2.0, 0.0))
        bak = Path(str(ledger) + ".bak")
        shutil.copy(ledger, bak)
        c1.write_pin(ledger)
        pin = c1.pin_path(ledger)
        pin_before = pin.read_bytes()
        link_home = root / "linked"                                                              # a symlink where the ledger's folder should be
        link_home.symlink_to(runs)
        try:
            with pytest.MonkeyPatch.context() as mp:
                if swallow:
                    mp.setattr(Path, "exists", lambda self, *a, **k: os.path.exists(self))
                    mp.setattr(Path, "is_dir", lambda self, *a, **k: os.path.isdir(self))
                    mp.setattr(Path, "is_file", lambda self, *a, **k: os.path.isfile(self))
                runs.chmod(0o444)                                                                # lists, does not search
                for what, call in (("prior_paid_spend", lambda: c1.prior_paid_spend(ledger)),
                                   ("_ledger_lines", lambda: c1._ledger_lines(ledger)),
                                   ("_lines_missing", lambda: c1._lines_missing(bak, ledger)),
                                   ("write_pin", lambda: c1.write_pin(ledger, update=True)),
                                   ("update_pin", lambda: c1.update_pin(ledger)),
                                   ("check_ledger_path", lambda: c1.check_ledger_path(ledger))):
                    with pytest.raises(OSError):
                        call()
                assert c1.ledger_run_ids(ledger) == set()                                        # (documented: best effort; the start checks refuse separately)
                assert c1._blank(ledger) is False and c1._blank(bak) is False                    # an error is not "blank" (never "nothing to restore")
                runs.chmod(0o755)
                assert pin.read_bytes() == pin_before
                # a refused ledger (through a symlinked folder) is never pinned over
                with pytest.raises(c1.LedgerRefused):
                    c1.write_pin(link_home / "spend_ledger.jsonl", update=True)
                with pytest.raises(c1.LedgerRefused):
                    c1.update_pin(link_home / "spend_ledger.jsonl")
                assert pin.read_bytes() == pin_before and not (root / "spend_ledger.pin").exists()      # (nor another pin made beside the link)
                ledger.unlink()
                ledger.mkdir()                                                                   # a folder where the ledger should be
                with pytest.raises(c1.LedgerRefused):
                    c1.write_pin(ledger, update=True)
                assert pin.read_bytes() == pin_before
        finally:
            runs.chmod(0o755)


def test_pin_problem_says_a_ledger_that_cannot_be_read_is_unreadable_before_it_compares_counts_or_hashes(tmp_path):
    """Neon r40 F5: a half-line ledger (a failed restore-from-pin) beside a .bak and a 2-line pin said "lines pinned ... restore-from-pin"
    while restore-from-pin refused it. An unreadable ledger is named first; a readable one that disagrees keeps the pin's cure."""
    runs, ledger, _usd = _pinned_live(tmp_path, second=True)
    lines_ok = ledger.read_text().splitlines()
    assert len(lines_ok) >= 2 and c1.pin_problem(ledger) is None
    table = (  # (label, ledger text, unreadable?)
        ("a half line at the end", "\n".join(lines_ok[:-1]) + "\n" + lines_ok[-1][:20], True),
        ("one garbage line (shorter than the pin)", "not json\n", True),
        ("a garbage line after the pinned lines", "\n".join(lines_ok) + "\nnot json\n", True),
        ("a valid ledger cut to one line", lines_ok[0] + "\n", False),
        ("a valid ledger with the first line edited", lines_ok[0].replace("c1-", "c1x") + "\n" + "\n".join(lines_ok[1:]) + "\n", False),
    )
    for label, text, unreadable in table:
        ledger.write_text(text)
        problem = c1.pin_problem(ledger)
        assert problem, label
        if unreadable:
            assert "cannot be read against the pin" in problem and "restore-from-pin" not in problem, (label, problem)
        else:
            assert "restore-from-pin" in problem and "cannot be read against the pin" not in problem, (label, problem)


def test_ledger_missing_reason_never_blames_a_run_folder_for_runs_itself_and_names_no_command(tmp_path):
    """Neon r42 F1 (live): runs/ at 0o311 / 0o111 (searchable, not listable) with a missing or blank default ledger said "run runs used a
    paid model" and "--mode adopt-folder --run-id runs" (a folder runs/runs that does not exist). It says what is true, names no command."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    for mode in (0o311, 0o111, 0o444, 0o000):
        for blank in ("missing", "empty"):
            case = tmp_path / f"{oct(mode)}-{blank}"
            runs = case / "runs"
            runs.mkdir(parents=True)
            ledger = runs / "spend_ledger.jsonl"
            if blank == "empty":
                ledger.write_text("")
            try:
                runs.chmod(mode)
                if mode in (0o444, 0o000):                                                       # the ledger inside cannot be examined: the gate refuses at once
                    with pytest.raises(OSError):
                        c1.check_ledger_path(ledger)
                    continue
                c1.check_ledger_path(ledger)                                                      # (searchable: the ledger can be examined)
                why = c1.ledger_missing_reason(runs, ledger)
                assert why and "runs/ cannot be examined" in why and "cannot be listed" in why, (oct(mode), blank, why)
                assert "run runs" not in why and "adopt-folder" not in why and "--run-id" not in why, (oct(mode), blank, why)
                assert c1.ledger_looks_deleted(runs, ledger) == "runs"                           # (the name stays a name; the reason does not join it to runs/)
                with pytest.raises(c1.LedgerRefused, match="runs/ cannot be examined"):
                    c1.reserve_spend(ledger, "c1-new", PAID, 5.0)
            finally:
                runs.chmod(0o755)
    case = tmp_path / "ok"                                                                       # the way back: a readable empty runs/ is just a missing ledger
    (case / "runs").mkdir(parents=True)
    assert c1.ledger_missing_reason(case / "runs", case / "runs" / "spend_ledger.jsonl") is None
    assert c1._runs_root_unexaminable(case / "nowhere") is None and c1._runs_root_unexaminable(case / "runs") is None
    (case / "afile").write_text("x")
    assert c1._runs_root_unexaminable(case / "afile") is None and c1._runs_root_unexaminable(case / "afile" / "x") is None
    (case / "loop").symlink_to("loop")
    assert "cannot be searched" in (c1._runs_root_unexaminable(case / "loop") or "")             # a link loop is an error, never "no folder"
    assert c1.ledger_looks_deleted(case / "loop", case / "blank.jsonl") == "loop"


def test_scan_folders_words_each_unexaminable_runs_root_as_what_it_is(tmp_path):
    """Neon r42 F2: runs/ at 0o311 cannot be listed (it CAN be searched), at 0o444 it lists but does not search, and a link loop or a
    folder above it that cannot be searched is neither "read but not searched" nor "cannot be listed"."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    runs, ledger = _live_layout(tmp_path / "w")
    assert c1.ensure_pin(ledger) is True
    expect = {0o311: ("cannot be listed", "read but not searched"), 0o444: ("read but not searched", "cannot be listed"),
              0o000: ("cannot be listed", "read but not searched")}
    for mode, (yes, no) in expect.items():
        try:
            runs.chmod(mode)
            said = c1.folders_vs_ledger(runs, ledger)
            assert said and yes in said and no not in said and "treated as spend" in said, (oct(mode), said)
            assert "never advises moving it out or removing it" in said and "advises moving it out or removing it" not in said.replace("never advises", ""), said
        finally:
            runs.chmod(0o755)
    home = runs.parent
    try:
        home.chmod(0o444)                                                                        # a folder ABOVE runs/ that cannot be searched
        said = c1.folders_vs_ledger(runs, ledger)
        assert said and "PermissionError" in said and "read but not searched" not in said and "cannot be listed" not in said, said
        assert "never advises moving it out or removing it" in said, said
    finally:
        home.chmod(0o755)
    loop = tmp_path / "loop"
    loop.symlink_to("loop")
    said = c1.folders_vs_ledger(loop, ledger)
    assert said and "Too many levels of symbolic links" in said and "read but not searched" not in said, said
    assert "never advises moving it out or removing it" in said, said
    assert c1.folders_vs_ledger(runs, ledger) is None                                           # the way back


def test_a_path_that_is_too_long_for_one_listed_name_is_not_read_as_absent(tmp_path, monkeypatch):
    """Neon r42 F6 (deterministic, no race): a run folder whose OWN path fits but whose longest file name does not lists, passes the
    lstat of `.` and fails the lstat of `metrics.jsonl` with ENAMETOOLONG; os.path.lexists would read that as "absent" and hide $20.
    `_examinable` asks every listed name, so the folder is unreadable to close_evidence, adopt_folder and ledger_looks_deleted."""
    path_max = os.pathconf(tmp_path, "PC_PATH_MAX")
    cur = Path(os.path.realpath(tmp_path)) / "long"
    cur.mkdir()
    rid = "c1-" + "a" * 61
    parent_len = (path_max - 14) - 1 - len(rid) - len("/runs")                                       # the folder's own path is path_max - 14 long
    need = parent_len - len(str(cur))
    assert need >= 2, need
    while need:
        take = min(need, 201)
        if need - take == 1:
            take -= 1
        cur = cur / ("d" * (take - 1))
        cur.mkdir()
        need -= take
    runs = cur / "runs"
    runs.mkdir()
    ledger = runs / "spend_ledger.jsonl"
    c1.append_ledger(ledger, _close("c1-old", 2.0, 0.0))
    shutil.copy(ledger, str(ledger) + ".bak")
    c1.write_pin(ledger)
    folder = runs / rid
    folder.mkdir()
    assert len(str(folder)) == path_max - 14
    monkeypatch.chdir(folder)                                                                     # (the files are made by relative names: the full ones are too long)
    Path("prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 25.0, "unmetered_reserve_usd": 0.5}}))
    Path("final.json").write_text(json.dumps({"status": "done", "spent_usd": 0.0, "unmetered_reserve_usd": 0.5}))
    Path("metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 20.0}) + "\n")
    monkeypatch.chdir(tmp_path)
    assert len(os.listdir(folder)) == 3
    with pytest.raises(OSError):
        os.lstat(folder / "metrics.jsonl")                                                        # too long for this volume: ENAMETOOLONG
    assert c1._examinable(folder) is False
    assert c1.close_evidence(folder, "paid") is None
    before = ledger.read_bytes()
    with pytest.raises(c1.LedgerRefused):
        c1.adopt_folder(runs, ledger, rid)                                                        # never books $0.50 and hides the $20
    assert ledger.read_bytes() == before
    blank = cur / "blank.jsonl"
    blank.write_text("")
    monkeypatch.chdir(folder)
    Path("prereg.json").write_text(json.dumps({"base_model": FREE}))
    Path("final.json").unlink()
    monkeypatch.chdir(tmp_path)
    assert c1.ledger_looks_deleted(runs, blank) == rid                                           # a free prereg with $20 of metrics is still spend
    shutil_rm(Path(os.path.realpath(tmp_path)) / "long")


def test_folds_case_asks_the_volume_that_holds_the_names_and_changes_only_ascii_case(tmp_path):
    """Neon r40 F1 and F2. (F1) a mount point is asked through a name INSIDE it: the volume above reads the mount's own name, and may fold
    case differently from the mount; the table fakes each volume's answers through os.stat / os.lstat. (F2) str.swapcase turns a dotless
    i into an I, which no volume that folds case reads as the same name: only ASCII letters change case."""
    assert c1._swap_ascii_case("Yılmaz") == "yıLMAZ" and c1._swap_ascii_case("Straße") == "sTRAßE" and c1._swap_ascii_case("12-_") == "12-_"
    assert c1._swap_ascii_case("É") == "É"
    real_stat, real_lstat = os.stat, os.lstat
    mount = tmp_path / "Mnt"
    (mount / "Zz").mkdir(parents=True)
    (mount / "2026").mkdir()                                                                      # a name with no letters sorts first: it must be skipped (Neon r43 mutant 2)

    def fake_stat_for(parent_folds: bool, mount_folds: bool, real):
        def as_mount(st):                                                                         # everything under the mount is on device 999
            return os.stat_result((st.st_mode, st.st_ino, 999, st.st_nlink, st.st_uid, st.st_gid, st.st_size, 0, 0, 0))

        def fake(p, *a, **k):
            s = str(p)
            if s == str(tmp_path / "mNT"):                                                        # the mount's name, read by the volume ABOVE it
                if parent_folds:
                    return real(mount)
                raise FileNotFoundError(2, "no such file", s)
            if s == str(mount / "zZ"):                                                            # a name inside it, read by the mount's own volume
                if mount_folds:
                    return as_mount(real(mount / "Zz"))
                raise FileNotFoundError(2, "no such file", s)
            st = real(p, *a, **k)
            return as_mount(st) if s == str(mount) or s.startswith(str(mount) + "/") else st
        return fake
    for parent_folds, mount_folds in ((False, True), (True, False), (True, True), (False, False)):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(c1.os, "stat", fake_stat_for(parent_folds, mount_folds, real_stat))
            mp.setattr(c1.os, "lstat", fake_stat_for(parent_folds, mount_folds, real_lstat))
            assert c1._folds_case(mount) is mount_folds, (parent_folds, mount_folds)
            assert c1._folds_case(mount / "Zz") is mount_folds, (parent_folds, mount_folds)       # a folder inside it: same volume as the mount
    with pytest.MonkeyPatch.context() as mp:                                                      # a mount that cannot be listed: not told (Neon r43 mutant 3)
        mp.setattr(c1.os, "stat", fake_stat_for(False, True, real_stat))
        mp.setattr(c1.os, "lstat", fake_stat_for(False, True, real_lstat))
        real_listdir = os.listdir
        def deny(p, *a, **k):
            if str(p) == str(mount):
                raise PermissionError(13, "denied", str(p))
            return real_listdir(p, *a, **k)
        mp.setattr(c1.os, "listdir", deny)
        assert c1._folds_case(mount) is None
    empty_mount = tmp_path / "Empty"
    empty_mount.mkdir()
    with pytest.MonkeyPatch.context() as mp:                                                      # a mount with no name to ask through: not told
        def as_other_device(p, *a, **k):
            st = real_stat(p, *a, **k)
            return os.stat_result((st.st_mode, st.st_ino, 998, st.st_nlink, st.st_uid, st.st_gid, st.st_size, 0, 0, 0)) if str(p) == str(empty_mount) else st
        mp.setattr(c1.os, "stat", as_other_device)
        assert c1._folds_case(empty_mount) is None
    ci = _case_insensitive(tmp_path)                                                              # the real volume, a name with a dotless i (F2)
    turkish = tmp_path / "Yılmaz"
    turkish.mkdir()
    assert c1._folds_case(turkish) is ci


def test_dry_and_the_recovery_modes_never_enter_the_free_spend_ledger_branch(tmp_path, capsys):
    """Neon r40 F3: `elif args.spend_ledger:` was not limited to bench/train, so a dry run with a ledger inside runs/ was refused as "a free
    run" (a dry run never touches a ledger) and a recovery mode printed three contradictory refusals with a false cure."""
    runs = tmp_path / "runs"
    runs.mkdir()
    inside = str(runs / "spend_ledger.jsonl")
    for model in (PAID, FREE):
        capsys.readouterr()
        code, _b, _d = go(tmp_path, ["--mode", "dry", "--base-model", model, "--spend-ledger", inside, *SMALL], run_id="c1-d")
        assert code == 0, (model, capsys.readouterr().err)                                        # dry never touches a ledger
    for mode, extra in (("restore-from-pin", []), ("adopt-folder", ["--run-id", "c1-x"]), ("clear-orphan", ["--run-id", "c1-x"])):
        capsys.readouterr()
        code = c1.main(["--mode", mode, *extra, "--spend-ledger", inside], backend=FakeBackend(), environ=ENV, cwd=tmp_path, runs_dir=runs, git=GIT)
        err = capsys.readouterr().err
        assert code == c1.EXIT_REFUSED and err.count("refused:") == 1, (mode, err)                # ONE refusal, the true one
        assert f"--mode {mode} always uses the default ledger" in err and "a free" not in err and "use the default (the run's" not in err, (mode, err)
    capsys.readouterr()                                                                           # a free bench run is still refused for a ledger inside runs/
    code, _b, _d = go(tmp_path, ["--mode", "bench", "--spend-ledger", inside, *SMALL], run_id="c1-f")
    err = capsys.readouterr().err
    assert code == c1.EXIT_REFUSED and "a free --spend-ledger may not be the runs folder or sit inside" in err


def test_a_run_folder_the_gate_calls_adoptable_is_one_adopt_folder_would_accept(tmp_path):
    """Neon r40 F4 and F6, table: every state of a top-level run folder the gate does not cover; `adoptable` (the first field of the scan)
    must equal "adopt-folder would accept it" (it books it), and a folder that it would refuse says "repair it", whether its
    evidence is a truncated metrics line, a 0-byte or cut final.json, a bench_step0.json that is no object, or a C0 folder with no
    prereg.json (an empty train.log that names no model, a lone tasks.jsonl). (The ENOSPC shape with an OPEN RESERVATION is the next test.)"""
    states = {
        "truncated metrics line": lambda d: (d / "metrics.jsonl").write_text('{"kind": "cost", "usd": 1.0}\n{"kind": "co'),
        "0-byte final.json (ENOSPC)": lambda d: (d / "final.json").write_text(""),
        "truncated final.json": lambda d: (d / "final.json").write_text('{"status": "done", "spent_u'),
        "bench_step0.json that is a list": lambda d: (d / "bench_step0.json").write_text("[1]"),
        "readable cost line": lambda d: (d / "metrics.jsonl").write_text('{"kind": "cost", "usd": 1.5}\n'),
        "readable finished run": lambda d: (d / "final.json").write_text(json.dumps({"status": "done", "spent_usd": 3.0, "unmetered_reserve_usd": 0.5})),
        "C0 folder: empty train.log, no prereg": lambda d: ((d / "prereg.json").unlink(), (d / "train.log").write_text("")),
        "C0 folder: lone tasks.jsonl, no prereg": lambda d: ((d / "prereg.json").unlink(), (d / "tasks.jsonl").write_text("{}\n")),
    }
    for label, plant in states.items():
        case = tmp_path / label.replace(" ", "_").replace("(", "").replace(")", "")
        runs, ledger, _usd = _pinned_live(case)
        folder = runs / "c1-20261201a"
        folder.mkdir()
        (folder / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
        plant(folder)
        scan = [(ok, rel, msg) for ok, rel, _d, msg in c1._scan_folders(runs, ledger) if rel == "c1-20261201a"]
        assert len(scan) == 1, (label, scan)
        ok, _rel, msg = scan[0]
        try:
            booked = c1.adopt_folder(runs, ledger, "c1-20261201a")
            accepted = True
        except c1.LedgerRefused:
            accepted = False
        assert ok is accepted, (label, ok, accepted, msg)
        if not accepted:
            assert "repair it" in msg, (label, msg)
            assert "--mode adopt-folder" not in msg.split("repair it")[0], (label, msg)             # the gate never advises a command that refuses first
        else:
            assert "adopt-folder --run-id c1-20261201a" in msg and booked > 0, (label, msg)


def test_a_finished_run_whose_close_was_cut_is_adoptable_only_when_its_evidence_can_be_read(tmp_path):
    """Neon r40 F6 (the ENOSPC shape): a healthy pinned ledger holds the run's open reservation and its final.json is cut (0 bytes or
    truncated): the gate must say "repair it first" and not offer adopt-folder, which refuses; a readable final.json offers it."""
    for label, text, readable in (("0 bytes", "", False), ("truncated", '{"status": "do', False),
                                  ("readable", json.dumps({"status": "done", "spent_usd": 3.0, "unmetered_reserve_usd": 0.5}), True)):
        runs, ledger, _usd = _pinned_live(tmp_path / label.replace(" ", "_"))
        rid = "c1-20261201b"
        folder = runs / rid
        folder.mkdir()
        (folder / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
        c1.reserve_spend(ledger, rid, PAID, 10.0)
        (folder / "final.json").write_text(text)
        scan = [(ok, msg) for ok, rel, _d, msg in c1._scan_folders(runs, ledger) if rel == rid]
        assert len(scan) == 1, (label, scan)
        ok, msg = scan[0]
        assert "no close line" in msg, (label, msg)
        assert ok is readable, (label, ok, msg)
        if readable:
            assert f"--mode adopt-folder --run-id {rid}" in msg and "repair it first" not in msg, (label, msg)
            assert c1.adopt_folder(runs, ledger, rid) > 0
        else:
            assert "repair it first" in msg, (label, msg)
            with pytest.raises(c1.LedgerRefused):
                c1.adopt_folder(runs, ledger, rid)


def test_a_run_folder_that_lists_but_does_not_search_is_said_so_and_no_file_in_it_is_advised_as_a_run_id(tmp_path):
    """Neon r40 F7 (spend-safe since repair 41, the words fixed in 43): a 0o444 / 0o400 run folder (free or paid, with files) is counted as
    spend and SAID to be listed but not searched: never "used a paid model or shows spend" for a free one, never an `adopt-folder
    --run-id <a file inside it>` (its files read as folders), and `_never_spent` is False for a spent paid one."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    for mode in (0o444, 0o400):
        for kind in ("free", "paid"):
            case = tmp_path / f"{kind}{oct(mode)}"
            runs, ledger = _live_layout(case)
            assert c1.ensure_pin(ledger) is True
            d = runs / "c1-sealed"
            d.mkdir()
            (d / "prereg.json").write_text(json.dumps({"base_model": PAID if kind == "paid" else FREE}))
            (d / "anti_gaming.json").write_text("{}\n")
            (d / "final.json").write_text(json.dumps({"status": "done", "spent_usd": 3.0 if kind == "paid" else 0.0, "unmetered_reserve_usd": 0.5}))
            try:
                d.chmod(mode)
                said = c1.folders_vs_ledger(runs, ledger)
                assert said and "c1-sealed" in said and "treated as spend" in said, (kind, oct(mode), said)
                assert not any(f"--run-id {n}" in said for n in ("prereg.json", "anti_gaming.json", "final.json", "metrics.jsonl")), said
                assert "inner/" not in said and "nested folder" not in said, said
                assert c1._never_spent(d) is False and c1._shows_money(d) is True, (kind, oct(mode))
                why = c1._why_counted(d)
                assert "can be listed but not searched" in why and "used a paid model" not in why, (kind, oct(mode), why)
            finally:
                d.chmod(0o755)
            assert "can be read but not searched" not in (c1.folders_vs_ledger(runs, ledger) or "")   # the way back: judged on what it holds
            assert "not searched" not in c1._why_counted(d)


def test_blank_reads_only_a_missing_or_empty_file_as_blank_never_an_error_on_either_pathlib(tmp_path):
    """Neon r42 mutant 2 and N1: `_blank` is how a missing or emptied ledger / backup is recognised, so an error (a link loop, a folder
    above that cannot be searched) must never read as "blank" (that would say "nothing to restore"). Table x both pathlib behaviours."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    (tmp_path / "empty").write_text("")
    (tmp_path / "spaces").write_text("  \n\t\n")
    (tmp_path / "full").write_text('{"a": 1}\n')
    (tmp_path / "dir").mkdir()
    (tmp_path / "loop").symlink_to("loop")
    sealed = tmp_path / "sealed"
    sealed.mkdir()
    (sealed / "inner").write_text("x")
    rows = ((tmp_path / "empty", True), (tmp_path / "spaces", True), (tmp_path / "full", False), (tmp_path / "missing", True),
            (tmp_path / "full" / "below", True), (tmp_path / "dir", False), (tmp_path / "loop", False), (sealed / "inner", False))
    try:
        sealed.chmod(0o444)
        for swallow in (False, True):
            with pytest.MonkeyPatch.context() as mp:
                if swallow:
                    mp.setattr(Path, "exists", lambda self, *a, **k: os.path.exists(self))
                for path, blank in rows:
                    assert c1._blank(path) is blank, (swallow, str(path.relative_to(tmp_path)))
    finally:
        sealed.chmod(0o755)


def _pinned_world(case, *extra_lines):
    """A pinned, backed-up ledger with one closed paid run (c1-old, $2) and `extra_lines` appended; returns (runs, ledger)."""
    runs = case / "runs"
    runs.mkdir(parents=True)
    ledger = runs / "spend_ledger.jsonl"
    c1.append_ledger(ledger, _close("c1-old", 2.0, 0.0))
    for rec in extra_lines:
        c1.append_ledger(ledger, rec)
    c1.backup_ledger(ledger)
    c1.write_pin(ledger)
    return runs, ledger


def _paid_folder(runs, name, cost=1.5, final=None):
    d = runs / name
    d.mkdir()
    (d / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
    (d / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": cost}) + "\n")
    if final is not None:
        (d / "final.json").write_text(json.dumps(final))
    return d


def test_the_gate_marks_a_folder_adoptable_only_when_adopt_folder_would_book_it_over_every_ledger_line_state(tmp_path):
    """Neon r43 F2, table over the ledger lines a top-level paid run folder can have (one source of truth, `_adopt_blocker`): none; a
    free-model line (books no paid spend, so the scan lists the folder, but adopt-folder refuses a folder that has a line); a paid close
    under ANOTHER CASE (the scan's exact-case sets do not cover it, same_run does); a clearing (books nothing, adoptable); an open
    reservation of a finished run (adoptable) and of an unfinished one (covered: not listed). For each: `adoptable` equals what
    adopt_folder does, a refused one never advises adopt-folder and says the owner decides, an accepted one names the command."""
    rid = "c1-20261201a"
    finished = {"status": "done", "spent_usd": 1.5, "unmetered_reserve_usd": 0.5}
    table = (  # (label, ledger lines, folder name, final.json, listed by the scan, adoptable)
        ("no line", [], rid, None, True, True),
        ("free-model close line", [_close(rid, 0.0, 0.0, model=FREE)], rid, None, True, False),
        ("free-model reservation line", [_reserve(rid, 0.0, model=FREE)], rid, None, True, False),
        ("paid close in another case", [_close(rid, 1.0)], rid.upper(), None, True, False),
        ("paid close in another case, a finished folder", [_close(rid, 1.0)], rid.upper(), finished, True, False),
        ("a clearing", [{"event": "orphan_cleared", "run_id": rid, "model": PAID}], rid, None, True, True),
        ("open reservation, finished run", [_reserve(rid, 10.0)], rid, finished, True, True),
        ("open reservation in another case, finished run", [_reserve(rid, 10.0)], rid.upper(), finished, True, True),
        ("open reservation + a free-model line, finished run", [_reserve(rid, 10.0), _close(rid, 0.0, 0.0, model=FREE)], rid, finished, True, False),
        ("open reservation, unfinished run", [_reserve(rid, 10.0)], rid, None, False, False),
        ("paid close", [_close(rid, 1.5)], rid, None, False, False),
    )
    for n, (label, lines_, name, final, listed, adoptable) in enumerate(table):
        runs, ledger = _pinned_world(tmp_path / f"c{n}", *lines_)
        _paid_folder(runs, name, final=final)
        scan = [(ok, msg) for ok, rel, _d, msg in c1._scan_folders(runs, ledger) if rel == name]
        assert len(scan) == (1 if listed else 0), (label, scan)
        if not listed:
            continue
        ok, msg = scan[0]
        assert ok is adoptable, (label, ok, msg)
        if label.startswith("paid close in another case"):
            assert "under that exact name" in msg, (label, msg)                        # not "no line" followed by "already has a line" (Neon r45 M1)
        if label.startswith("open reservation + a free-model line"):
            assert "shows a finished paid run" in msg, (label, msg)                    # the FINISHED branch says the owner decides too (Neon r44 M1)
        try:
            c1.adopt_folder(runs, ledger, name)
            booked = True
        except c1.LedgerRefused:
            booked = False
        assert booked is ok, (label, "the gate and adopt-folder disagree", msg)
        if ok:
            assert f"--mode adopt-folder --run-id {name}" in msg, (label, msg)
        else:
            assert f"--mode adopt-folder --run-id {name}" not in msg and "the owner decides what it cost" in msg, (label, msg)


def test_restore_from_pin_skips_a_folder_a_ledger_line_blocks_and_ends_in_exit_4_not_a_refusal(tmp_path, capsys):
    """Neon r43 F2: a case-variant folder of a booked run (and a free-model line) sits beside a cut ledger; the gate called it adoptable
    and restore-from-pin aborted with exit 2, restoring nothing. The blocked folders are skipped: the readable folder (c1-cut, which has
    no final.json) is booked at its $10 run cap, the pin moves to the restored ledger, the gate stays closed on the blocked ones, exit 4
    (PARTLY DONE). Nothing is topped up here (the cap already passes the pin's spend); a top-up is asserted by the archive/ test."""
    runs, ledger = _pinned_world(tmp_path, _close("c1-cut", 3.0, 0.0), _close("c1-fr", 0.0, 0.0, model=FREE))
    first = ledger.read_text().splitlines()[0] + "\n"
    ledger.write_text(first)
    Path(str(ledger) + ".bak").write_text(first)
    _paid_folder(runs, "C1-OLD", cost=2.0)
    _paid_folder(runs, "c1-cut", cost=3.0)
    ledger.write_text(first + json.dumps(_close("c1-fr", 0.0, 0.0, model=FREE)) + "\n")                # a free-model line for a paid folder
    Path(str(ledger) + ".bak").write_text(ledger.read_text())
    _paid_folder(runs, "c1-fr", cost=1.0)
    capsys.readouterr()
    code = _restore(tmp_path)
    err = capsys.readouterr().err
    assert code == c1.EXIT_PARTIAL and "PARTLY DONE" in err, (code, err)
    recs = lines(ledger)
    assert [r["recorded_usd"] for r in recs if r["run_id"] == "c1-cut" and r["event"] == "close" and r.get("adopted")] == [10.0]   # booked at its run cap
    assert not any(str(r["run_id"]).startswith("pin-restore") for r in recs)                                # and nothing was topped up
    assert not any(r["run_id"] in ("C1-OLD",) for r in recs) and sum(1 for r in recs if r["run_id"] == "c1-fr") == 1   # the blocked ones were not
    assert "C1-OLD" in err and "the owner decides what it cost" in err and "--mode adopt-folder --run-id C1-OLD" not in err, err
    assert c1.pin_problem(ledger) is None                                                                   # the pin moved to the restored ledger


def test_restore_from_pin_checks_every_plan_before_it_writes_the_first_line(tmp_path, monkeypatch):
    """Repair 22 F3, kept as its own test: two adoptable folders, the SECOND plan refuses; nothing is written (ledger, backup and pin are
    byte-identical) and the refusal is a LedgerRefused (which main prints as exit 2), never a partly done restore."""
    runs, ledger = _pinned_world(tmp_path, _close("c1-a", 1.0, 0.0), _close("c1-b", 1.0, 0.0))
    first = ledger.read_text().splitlines()[0] + "\n"
    ledger.write_text(first)
    Path(str(ledger) + ".bak").write_text(first)
    _paid_folder(runs, "c1-a", cost=1.0)
    _paid_folder(runs, "c1-b", cost=1.0)
    real = c1._adopt_plan
    def second_refuses(runs_root, led, folder, run_id):
        if run_id == "c1-b":
            raise c1.LedgerRefused("the second plan refuses")
        return real(runs_root, led, folder, run_id)
    monkeypatch.setattr(c1, "_adopt_plan", second_refuses)
    before = (ledger.read_bytes(), Path(str(ledger) + ".bak").read_bytes(), c1.pin_path(ledger).read_bytes())
    with pytest.raises(c1.LedgerRefused, match="the second plan refuses"):
        c1.restore_from_pin(runs, ledger)
    assert (ledger.read_bytes(), Path(str(ledger) + ".bak").read_bytes(), c1.pin_path(ledger).read_bytes()) == before


def test_a_free_run_on_a_runs_folder_that_cannot_be_examined_says_so_not_26_runs_today(tmp_path, capsys):
    """Neon r43 F3: an empty runs/ at 0o444 or 0o000 made every automatic id look taken ("26 runs today already"), and --run-id crashed at
    mkdir. A free bench or train run on runs/ at 0o444, 0o000 or 0o311 is refused once, saying runs/ cannot be examined, with or without
    --run-id; make_run_id itself RAISES the same thing at 0o444 and 0o000 (not 0o311, which can be searched) on both pathlib behaviours;
    with the permissions back the run goes."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    for mode in (0o444, 0o000, 0o311):
        case = tmp_path / oct(mode)
        runs = case / "runs"
        runs.mkdir(parents=True)
        try:
            runs.chmod(mode)
            for swallow in ((False, True) if mode != 0o311 else ()):                        # (0o311 can be searched: only main sees it cannot be listed)
                with pytest.MonkeyPatch.context() as mp:
                    if swallow:
                        mp.setattr(Path, "exists", lambda self, *a, **k: os.path.exists(self))
                    with pytest.raises(c1.LedgerRefused, match="cannot be examined"):
                        c1.make_run_id(runs)
            for extra, run_mode in itertools.product(([], ["--run-id", "c1-chosen"]), ("bench", "train")):         # (train too: Neon r44 M3)
                capsys.readouterr()
                backend = FakeBackend()
                code = c1.main([*extra, "--mode", run_mode, *SMALL], backend=backend, environ=ENV, cwd=case, runs_dir=runs, git=GIT)
                err = capsys.readouterr().err
                assert code == c1.EXIT_REFUSED and backend.opened == 0 and err.count("\n") == 1, (oct(mode), extra, run_mode, err)
                assert "runs/ cannot be examined" in err and "26 runs" not in err and "Traceback" not in err, (oct(mode), extra, run_mode, err)
        finally:
            runs.chmod(0o755)
    code, backend, _d = go(tmp_path / "ok", ["--mode", "bench", *SMALL], run_id="c1-chosen")             # the way back
    assert code == 0 and backend.opened == 1
    assert c1.make_run_id(tmp_path / "ok" / "runs").startswith("c1-")


def test_a_link_into_a_folder_that_cannot_be_searched_and_an_empty_one_are_runs_at_depth_one_too(tmp_path):
    """Neon r43 F1 and mutant 1: inside a free run folder, `notes/` (0o755) holds a link to a paid run inside an outside folder at 0o400
    (nothing in it can be told from absent), or an empty folder at 0o444: both are runs (`_holds_run`, one level below the run folder,
    through `_isdir_or_unknown` and `_examinable`), with this pathlib and one that swallows the error; with the permissions back the
    empty folder holds nothing again, while the link still holds a run (it leads to a readable paid run: that is the other direction)."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    for swallow in (False, True):
        for what in ("link", "empty444"):
            case = tmp_path / f"{'s' if swallow else 'a'}-{what}"
            runs, ledger = _pinned_world(case)
            free = runs / "c1-free"
            free.mkdir()
            _plant_free_prereg(free)
            notes = free / "notes"
            notes.mkdir()
            outside = case / "outside400"
            if what == "link":
                outside.mkdir()
                _paid_folder(outside, "secret", cost=20.0)
                (notes / "lnk").symlink_to(outside / "secret")
                locked = outside
                mode = 0o400
            else:
                (notes / "empty444").mkdir()
                locked = notes / "empty444"
                mode = 0o444
            if what == "empty444":
                assert c1.folders_vs_ledger(runs, ledger) is None and c1._holds_run(notes) is False        # readable and empty: nothing to hide
            try:
                locked.chmod(mode)
                with pytest.MonkeyPatch.context() as mp:
                    if swallow:
                        mp.setattr(Path, "is_dir", lambda self, *a, **k: os.path.isdir(self))
                    assert c1._holds_run(notes) is True, (swallow, what)
                    said = c1.folders_vs_ledger(runs, ledger)
                    assert said and "c1-free" in said and "treated as spend" in said, (swallow, what, said)
            finally:
                locked.chmod(0o755)
            if what == "empty444":
                assert c1._holds_run(notes) is False and c1.folders_vs_ledger(runs, ledger) is None, (swallow, what)
            else:
                assert c1._holds_run(notes) is True and c1.folders_vs_ledger(runs, ledger), (swallow, what)


def test_a_pinned_install_with_a_runs_folder_that_cannot_be_listed_says_so_and_names_no_run_folder(tmp_path):
    """Neon r43 mutant 5 (r42 F1 on a PINNED install): runs/ at 0o311 / 0o111 with the ledger and its backup gone and a pin beside it
    said "run runs used a paid model" and advised restore-from-pin on a folder nothing can list. It says runs/ cannot be examined, names
    no run folder and no command, to the gate and to reserve_spend; with the permissions back the pin's own cure is named."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    for mode in (0o311, 0o111):
        case = tmp_path / oct(mode)
        runs, ledger, _usd = _pinned_live(case)
        ledger.unlink()
        _bak(case).unlink()
        assert c1.pin_path(ledger).exists()
        try:
            runs.chmod(mode)
            why = c1.ledger_missing_reason(runs, ledger)
            assert why and "runs/ cannot be examined" in why and "owner decides" in why, (oct(mode), why)
            assert "run runs" not in why and "restore-from-pin" not in why and "adopt-folder" not in why, (oct(mode), why)
            with pytest.raises(c1.LedgerRefused, match="runs/ cannot be examined"):
                c1.reserve_spend(ledger, "c1-new", PAID, 5.0)
        finally:
            runs.chmod(0o755)
        back = c1.ledger_missing_reason(runs, ledger)
        assert back and "runs/ cannot be examined" not in back and "restore-from-pin" in back, (oct(mode), back)


def test_a_nested_run_folder_is_advised_adopt_folder_only_when_adopt_folder_accepts_it_once_moved_back(tmp_path):
    """Neon r44 F1, table: a run folder nested in a container folder (runs/old/NAME) or inside a free run folder (runs/c1-host/NAME) x
    every ledger-line state x readable or unreadable cost evidence. The advice is "move it back, then adopt-folder", so it must hold AFTER the
    move: a message that names the adopt-folder command (and does not say to repair first) is followed by an adopt-folder that books it;
    one that says the owner decides, or to repair first, is followed by a refusal (and, once repaired, by a booking)."""
    rid = "c1-20261201a"
    finished = {"status": "done", "spent_usd": 1.5, "unmetered_reserve_usd": 0.5}
    states = (  # (label, ledger lines, folder name, final.json, planted cut metrics)
        ("no line", [], rid, None, False),
        ("free-model close line", [_close(rid, 0.0, 0.0, model=FREE)], rid, None, False),
        ("paid close in another case", [_close(rid, 1.0)], rid.upper(), None, False),
        ("a clearing", [{"event": "orphan_cleared", "run_id": rid, "model": PAID}], rid, None, False),
        ("open reservation, finished run", [_reserve(rid, 10.0)], rid, finished, False),
        ("open reservation, unfinished run", [_reserve(rid, 10.0)], rid, None, False),
        ("open reservation in another case, finished run", [_reserve(rid, 10.0)], rid.upper(), finished, False),
        ("cut cost evidence", [], rid, None, True),
    )
    for layout in ("container", "inside a run folder"):
        for n, (label, lines_, name, final, cut) in enumerate(states):
            runs, ledger = _pinned_world(tmp_path / f"{layout[:3]}{n}", *lines_)
            parent = runs / ("old" if layout == "container" else "c1-host")
            parent.mkdir()
            if layout != "container":
                _plant_free_prereg(parent)
            _paid_folder(parent, name, final=final)
            if cut:
                (parent / name / "metrics.jsonl").write_text('{"kind": "cost", "usd": 1.0}\n{"kind": "co')
            rel = f"{parent.name}/{name}"
            msgs = [msg for _ok, r, _d, msg in c1._scan_folders(runs, ledger) if r == rel]
            if not msgs:                                                                     # covered by an exact paid booking: nothing to advise
                continue
            msg = msgs[0]
            cmd = f"--mode adopt-folder --run-id {name}"
            shutil.move(str(parent / name), str(runs / name))                                # what the advice says to do
            if cmd in msg and "repair it" not in msg:
                assert c1.adopt_folder(runs, ledger, name) > 0, (layout, label, "advised, then refused", msg)
            else:
                assert "the owner decides what it cost" in msg or "repair it" in msg, (layout, label, msg)
                with pytest.raises(c1.LedgerRefused):
                    c1.adopt_folder(runs, ledger, name)
                if cut:
                    (runs / name / "metrics.jsonl").write_text('{"kind": "cost", "usd": 1.0}\n')           # repaired: now it books
                    assert c1.adopt_folder(runs, ledger, name) > 0, (layout, label)


def test_the_pin_cure_says_what_restore_from_pin_really_does(tmp_path):
    """Neon r44 F2 and r46 F1: the cure shown on every pin refusal says restore-from-pin books each top-level run folder THE GATE COUNTS
    that adopt-folder would accept, and skips the others. Asserted: the text; that it is shown on the refusal; and three folders beside a
    cut ledger: a readable paid one is booked, a NaN one (adopt-folder refuses it) is skipped with exit 4, and a finished FREE run (adopt-folder
    would accept it, but the gate does not count a folder that shows no money) is not booked."""
    cure = " ".join(c1._CURE_PINNED.split())
    assert "books every run folder" not in cure and "the gate counts that adopt-folder would accept" in cure and "skips the others" in cure
    runs, ledger = _pinned_world(tmp_path, _close("c1-cut", 3.0, 0.0))
    first = ledger.read_text().splitlines()[0] + "\n"
    ledger.write_text(first)
    Path(str(ledger) + ".bak").write_text(first)
    problem = c1.pin_problem(ledger)
    assert problem and "skips the others" in " ".join(problem.split())                      # shown on the refusal itself
    _paid_folder(runs, "c1-cut", cost=3.0)
    nan = _paid_folder(runs, "c1-nan", cost=1.0)
    (nan / "metrics.jsonl").write_text('{"kind": "cost", "usd": NaN}\n')
    free = _mkdir(runs / "c1-free")                                                         # a finished free run: what every free run leaves
    (free / "prereg.json").write_text(json.dumps({"base_model": FREE}))
    (free / "metrics.jsonl").write_text(json.dumps({"kind": "cost", "usd": 0.0}) + "\n")
    (free / "final.json").write_text(json.dumps({"status": "done", "spent_usd": 0.0, "unmetered_reserve_usd": 0.0}))
    (free / "train.log").write_text(_c0_line(FREE, "c1-free"))
    kind, _m = c1._folder_status(free)
    assert c1._adopt_blocker(runs, lines(ledger), free, "c1-free", kind)[2] is None            # adopt-folder's own test accepts it ...
    code = c1.main(["--mode", "restore-from-pin"], backend=FakeBackend(), environ=ENV, cwd=tmp_path, runs_dir=runs, git=GIT)
    recs = lines(ledger)
    assert code == c1.EXIT_PARTIAL and any(r["run_id"] == "c1-cut" for r in recs) and not any(r["run_id"] == "c1-nan" for r in recs)
    assert not any(r["run_id"] == "c1-free" for r in recs)                                  # ... yet restore books only what the gate counts


def test_adopt_folder_refuses_a_run_that_already_has_its_close_and_one_that_is_not_a_paid_run(tmp_path):
    """Neon r44 M4 and M5: a folder with lines is booked only if it is a paid run with a final.json and reservation lines only (a
    clearing is not a line). A finished run with its reservation AND its close is never booked twice, and a finished run that is not a paid run (a free prereg)
    with reservation-only lines is refused, with nothing written."""
    rid = "c1-20261201a"
    finished = {"status": "done", "spent_usd": 1.5, "unmetered_reserve_usd": 0.5}
    for label, lines_, prereg_model in (("reserve + close, paid", [_reserve(rid, 10.0), _close(rid, 1.5)], PAID),
                                        ("reserve only, free prereg", [_reserve(rid, 10.0)], FREE)):
        runs, ledger = _pinned_world(tmp_path / label.replace(" ", "_").replace(",", ""), *lines_)
        d = _paid_folder(runs, rid, final=finished)
        (d / "prereg.json").write_text(json.dumps({"base_model": prereg_model, "caps": {"cost_cap_usd": 10.0, "unmetered_reserve_usd": 0.5}}))
        before = ledger.read_bytes()
        with pytest.raises(c1.LedgerRefused, match="already has a line"):
            c1.adopt_folder(runs, ledger, rid)
        assert ledger.read_bytes() == before, label


def test_a_free_run_on_a_runs_that_is_a_file_or_cannot_be_written_is_refused_once_and_writes_nothing(tmp_path, capsys):
    """Neon r44 C12: runs/ that is a regular file, or a folder at 0o555, ended in an uncaught FileExistsError / PermissionError (exit 1).
    Exit 2, one true line, nothing written (the file is as it was; the folder is still empty), for bench and train."""
    if os.geteuid() == 0:
        pytest.skip("root writes everywhere")
    for what in ("a file", "0o555"):
        for run_mode in ("bench", "train"):
            case = tmp_path / f"{what[:2]}{run_mode}"
            case.mkdir()
            runs = case / "runs"
            if what == "a file":
                runs.write_text("not a folder")
            else:
                runs.mkdir()
                runs.chmod(0o555)
            try:
                capsys.readouterr()
                backend = FakeBackend()
                code = c1.main(["--run-id", "c1-chosen", "--mode", run_mode, *SMALL], backend=backend, environ=ENV, cwd=case, runs_dir=runs, git=GIT)
                err = capsys.readouterr().err
                assert code == c1.EXIT_REFUSED and backend.opened == 0 and err.count("\n") == 1, (what, run_mode, code, err)
                assert "cannot be made" in err and "nothing was written" in err and "Traceback" not in err, (what, run_mode, err)
                assert (runs.read_text() == "not a folder") if what == "a file" else (os.listdir(runs) == []), (what, run_mode)
            finally:
                if runs.is_dir():
                    runs.chmod(0o755)


def _cut_world(case, *extra, cost=3.0, final=None, folder="c1-cut"):
    """A pinned ledger of c1-old ($2) and `extra` lines, cut back to its first line (ledger and .bak), with a paid folder `folder`."""
    runs, ledger = _pinned_world(case, *extra)
    first = ledger.read_text().splitlines()[0] + "\n"
    ledger.write_text(first)
    Path(str(ledger) + ".bak").write_text(first)
    d = _paid_folder(runs, folder, cost=cost, final=final)
    return runs, ledger, d


def test_restore_from_pin_ends_in_exit_4_not_a_refusal_when_the_gate_cannot_be_examined_after_the_booking(tmp_path, capsys):
    """Neon r45 N1: a nested copy of a folder restore books has a final.json that is a symlink loop; it is not looked at before the
    booking, and after it the gate's finished branch raises. The ledger and the pin already changed, so it is exit 4 (PARTLY DONE) with a
    true message, never "refused:" and exit 2. Both pathlib behaviours."""
    if os.geteuid() == 0:
        pytest.skip("root reads and searches every folder")
    finished = {"status": "done", "spent_usd": 3.0, "unmetered_reserve_usd": 0.5}
    for swallow in (False, True):
        case = tmp_path / ("s" if swallow else "a")
        runs, ledger, _d = _cut_world(case, _close("c1-cut", 3.0, 0.0), final=finished)
        copy = _paid_folder(_mkdir(runs / "old"), "c1-cut", final=finished)
        (copy / "final.json").unlink()
        (copy / "final.json").symlink_to("final.json")                                          # a link loop
        pin_before = c1.pin_path(ledger).read_bytes()
        capsys.readouterr()
        with pytest.MonkeyPatch.context() as mp:
            if swallow:
                mp.setattr(Path, "exists", lambda self, *a, **k: os.path.exists(self))
                mp.setattr(Path, "is_dir", lambda self, *a, **k: os.path.isdir(self))
                mp.setattr(Path, "is_file", lambda self, *a, **k: os.path.isfile(self))
            code = _restore(case)
        err = capsys.readouterr().err
        assert code == c1.EXIT_PARTIAL and "PARTLY DONE" in err and "refused" not in err.split("PARTLY DONE")[0], (swallow, code, err)
        assert "could not be examined afterwards" in err and "the folder gate has not been shown open" in err, (swallow, err)
        assert "appended c1-cut" in err, (swallow, err)                                        # the message names what WAS written (Neon r46 M1)
        assert any(r["run_id"] == "c1-cut" and r.get("adopted") for r in lines(ledger)) and c1.pin_path(ledger).read_bytes() != pin_before


def _mkdir(p):
    p.mkdir()
    return p


def test_a_nested_c0_style_folder_with_an_unreadable_log_is_told_to_be_repaired_first(tmp_path):
    """Neon r45 M2: inside a run folder, a C0-style folder (a paid train.log, no prereg) whose log cannot be read has kind "unreadable":
    the advice says repair it first, not just "move it out, then adopt-folder" (adopt-folder would refuse it)."""
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    runs, ledger = _pinned_world(tmp_path)
    host = _mkdir(runs / "c1-host")
    _plant_free_prereg(host)
    x = _mkdir(host / "c1-20261201a")
    (x / "train.log").write_text(_c0_line(PAID, "c1-20261201a"))
    (x / "train.log").chmod(0)
    try:
        msgs = [m for _ok, rel, _d, m in c1._scan_folders(runs, ledger) if rel == "c1-host/c1-20261201a"]
        assert len(msgs) == 1 and "repair it first" in msgs[0], msgs
        with pytest.raises(c1.LedgerRefused):
            shutil.move(str(x), str(runs / "c1-20261201a"))
            c1.adopt_folder(runs, ledger, "c1-20261201a")
    finally:
        for q in tmp_path.rglob("train.log"):
            q.chmod(0o644)


def test_restore_from_pin_that_books_a_folder_and_tops_up_nothing_still_says_the_ledger_changed(tmp_path, capsys):
    """Neon r45 M3: the folder is booked at its evidence, the total then passes the pin's, nothing is topped up, and the gate stays closed
    on a folder it cannot book: exit 4 and "the ledger was changed", never "nothing was booked"."""
    finished = {"status": "done", "spent_usd": 3.0, "unmetered_reserve_usd": 0.5}
    runs, ledger, _d = _cut_world(tmp_path, _close("c1-cut", 3.0, 0.0), final=finished)
    nan = _paid_folder(runs, "c1-nan", cost=1.0)
    (nan / "metrics.jsonl").write_text('{"kind": "cost", "usd": NaN}\n')
    capsys.readouterr()
    assert _restore(tmp_path) == c1.EXIT_PARTIAL
    err = capsys.readouterr().err
    assert "the ledger was changed (as printed above)" in err and "nothing was booked" not in err, err
    assert [r["recorded_usd"] for r in lines(ledger) if r["run_id"] == "c1-cut" and r.get("adopted")] == [3.5]


def test_restore_from_pin_tops_up_a_gap_under_one_cent(tmp_path):
    """Neon r45 M5: the booked folder brings the total to $5.00 and the pin says $5.005: the half cent is topped up (the restored total
    is never below the pin's)."""
    runs, ledger, _d = _cut_world(tmp_path, _close("c1-cut", 3.005, 0.0),
                                  final={"status": "done", "spent_usd": 3.0, "unmetered_reserve_usd": 0.0})
    out = c1.restore_from_pin(runs, ledger)
    assert out["topped_up"] == pytest.approx(0.005, abs=1e-9) and out["total"] >= out["pin_usd"] - 1e-12, out


def test_a_free_run_with_no_runs_folder_under_an_unwritable_parent_is_refused_once(tmp_path, capsys):
    """Neon r45 M4: runs/ is absent and its parent is at 0o555, so the parent mkdir fails with PermissionError (not FileExistsError):
    exit 2, one true line, nothing written."""
    if os.geteuid() == 0:
        pytest.skip("root writes everywhere")
    parent = _mkdir(tmp_path / "home")
    parent.chmod(0o555)
    try:
        backend = FakeBackend()
        code = c1.main(["--run-id", "c1-chosen", "--mode", "bench", *SMALL], backend=backend, environ=ENV, cwd=tmp_path,
                       runs_dir=parent / "runs", git=GIT)
        err = capsys.readouterr().err
        assert code == c1.EXIT_REFUSED and backend.opened == 0 and err.count("\n") == 1 and "cannot be made" in err, (code, err)
        assert os.listdir(parent) == []
    finally:
        parent.chmod(0o755)


def test_restore_from_pin_writes_no_top_up_line_when_the_bookings_bring_the_total_exactly_to_the_pin(tmp_path):
    """Neon r46 M2: the booked folder brings the total to exactly the pin's recorded spend ($2 kept + $3 booked = $5): no pin-restore line."""
    runs, ledger, _d = _cut_world(tmp_path, _close("c1-cut", 3.0, 0.0),
                                  final={"status": "done", "spent_usd": 3.0, "unmetered_reserve_usd": 0.0})
    out = c1.restore_from_pin(runs, ledger)
    assert out["total"] == out["pin_usd"] == 5.0 and out["topped_up"] == 0.0, out
    assert not any(str(r["run_id"]).startswith("pin-restore") for r in lines(ledger))


def test_the_asking_runs_name_skips_only_a_top_level_folder_never_a_nested_copy(tmp_path):
    """Neon r48 mutant 4: the scan skips the asking run's own FRESH folder only at the top of runs/. A nested copy of that name with a paid
    prereg and no booking (runs/archive/c1-asking) is spend nobody booked: the scan names it and reserve_spend refuses; moved to the
    top it is the asking run's own fresh folder and the reservation goes ahead."""
    runs, ledger = _pinned_world(tmp_path)
    nested = _mkdir(_mkdir(runs / "archive") / "c1-asking")
    (nested / "prereg.json").write_text(json.dumps({"base_model": PAID, "caps": {"cost_cap_usd": 5.0, "unmetered_reserve_usd": 0.5}}))
    said = c1.folders_vs_ledger(runs, ledger, skip="c1-asking")
    assert said and "archive/c1-asking" in said, said
    before = ledger.read_bytes()
    with pytest.raises(c1.LedgerRefused, match="archive/c1-asking"):
        c1.reserve_spend(ledger, "c1-asking", PAID, 5.0)
    assert ledger.read_bytes() == before
    shutil.move(str(nested), str(runs / "c1-asking"))                                            # the way back: the asking run's own fresh folder
    assert c1.folders_vs_ledger(runs, ledger, skip="c1-asking") is None
    assert c1.reserve_spend(ledger, "c1-asking", PAID, 5.0)


def test_a_final_json_is_a_pre_open_report_only_if_it_says_zero_spend_zero_eval_points_and_zero_steps(tmp_path):
    """Survivor final_before_open_ignores_eval_points (full mutant run on e229f9a): `_final_before_the_open` clears a final.json of being a
    spend record only when its status is a pre-open one AND spent_usd, eval_points and steps are all present and zero. Table over the
    three counters (zero, positive, missing, a bool, a string): a final.json with a pre-open status and zero spend and steps but with
    eval points above zero, or none, or a non-number, is a post-open record of a free run folder with no vouching log (the gate counts the folder); with
    all three zero it is not."""
    zero = {"status": "refused: no", "spent_usd": 0.0, "steps": 0, "eval_points": 0}
    rows = (("all three zero", zero, False),
            ("eval_points 2", {**zero, "eval_points": 2}, True), ("eval_points missing", {k: v for k, v in zero.items() if k != "eval_points"}, True),
            ("eval_points a string", {**zero, "eval_points": "0"}, True), ("eval_points true", {**zero, "eval_points": True}, True),
            ("steps 3", {**zero, "steps": 3}, True), ("steps missing", {k: v for k, v in zero.items() if k != "steps"}, True),
            ("spent_usd 0.5", {**zero, "spent_usd": 0.5}, True), ("spent_usd missing", {k: v for k, v in zero.items() if k != "spent_usd"}, True),
            ("a status of a finished run", {**zero, "status": "done"}, True))
    for n, (label, final, post_open) in enumerate(rows):
        runs, ledger = _pinned_world(tmp_path / f"f{n}")
        d = _mkdir(runs / "c1-free")
        _plant_free_prereg(d)                                                                 # (no free train.log: a log that names the free model would vouch for a post-open file)
        (d / "final.json").write_text(json.dumps(final))
        assert (c1._post_open_records(d) == ["final.json"]) is post_open, (label, c1._post_open_records(d))
        said = c1.folders_vs_ledger(runs, ledger)
        assert (said is not None) is post_open, (label, said)
        if post_open:
            assert "c1-free" in said and "after the paid backend opened" in said, (label, said)
