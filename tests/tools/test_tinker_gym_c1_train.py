"""Offline tests for the C1 trainer (tools/tinker_gym/c1_train.py). Fake codec, fake sampling and training clients are
injected by parameter: no tinker import, no network, no credentials. Each test pins one rule and can fail (several run the
check in both directions). The one test that needs the real cookbook runs in the gym venv's own process and skips
without it."""
import ast
import copy
import importlib.util
import json
import math
import subprocess
import sys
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


# ------------------------------------------------------------------------------------------------ fakes

class FakeCodec:
    """Tokens are a made-up function of the text; no tokenizer."""

    def render(self, item):
        n = 40 + len(item["question"]) // 8
        labels = [c[0] for c in item["choices"]]
        return c1.Rendered(tokens=list(range(n)), choice_pos=n - 1,
                           label_tokens={l: 1000 + i for i, l in enumerate(labels)}, labels=labels)

    def train_datum(self, item):
        return ("datum", item["id"])


def slice_key(item):
    if item["call"] == 1:
        return "b" if item["holdout"] else "a"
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
        if not b.prereg_seen:
            b.prereg_seen.append((b.run_dir / "prereg.json").exists())
        return c1._Done(logprobs_for(item, b.quality(self.step, slice_key(item))))


class FakeTrainer:
    def __init__(self, backend):
        self.b, self.steps = backend, 0

    def train_step(self, datums, lr):
        self.b.events.append(("train_step", len(datums)))
        self.steps += 1
        return {"loss:sum": 1.0}

    def save_state(self, name):
        self.b.events.append(("save_state", name))
        return f"tinker://fake-run/weights/{name}"

    def scorer(self):
        return FakeScorer(self.b, self.steps)

    def export_urls(self, state_path, live):
        self.b.events.append(("export", state_path, live))
        return {"adapter.bin": "fake://u"}, lambda: self.b.events.append(("cleanup",))


class FakeBackend:
    def __init__(self, run_dir=None, quality=None, codec_error=None):
        self.events, self.prereg_seen, self.run_dir = [], [], run_dir
        self.quality = quality or (lambda step, key: 0.5 if step == 0 else 0.9)
        self.codec_error, self.closed, self.opened, self.trainers = codec_error, [], 0, []

    def codec(self, model):
        if self.codec_error:
            raise self.codec_error
        return FakeCodec()

    def default_lr(self, model):
        return 1e-4

    def open(self):
        self.opened += 1
        self.events.append(("open",))

    def base_scorer(self, model):
        return FakeScorer(self, 0)

    def new_trainer(self, adapter, run_id, seed):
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
    return [json.loads(l) for l in Path(path).read_text().splitlines()]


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
    assert all(i["holdout"] and i["call"] == 1 for i in slices[c1.SLICE_B])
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
    assert set(step0["slices"]) == set(c1.SLICES) and step0["step"] == 0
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


def _costs(data, tc_args):
    codec, slices = FakeCodec(), c1.build_eval_slices(data, 20, 0)
    uniq = {i["id"]: i for s in slices.values() for i in s}.values()
    meter = c1.CostMeter(c1.price_for(PAID), 1e9)
    eval_pass = meter.project(prefill=sum(len(codec.render(i).tokens) for i in uniq), sample=len(uniq))
    order = dec.epoch_order(c1.train_items_of(data), 0, 0)
    steps = [meter.project(train=sum(len(codec.render(i).tokens) for i in order[k:k + 8])) for k in range(0, len(order), 8)]
    return eval_pass, steps, len(uniq)


def test_the_cost_cap_stops_before_the_over_cap_call(tmp_path, capsys, data):
    eval_pass, steps, _ = _costs(data, None)
    # room for the step-0 eval, two train steps, and the reserve for the last eval - but not a third step
    cap = eval_pass + steps[0] + steps[1] + eval_pass + 0.5 * steps[2]
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--base-model", PAID, "--cost-cap-usd", repr(cap), *SMALL])
    assert code == c1.EXIT_COST_CAP
    assert "cost cap reached" in capsys.readouterr().out
    assert backend.trainers[0].steps == 2                          # the third step was refused BEFORE it was made
    final = json.loads((run_dir / "final.json").read_text())
    assert final["stop_reason"] == "cost_cap_reached" and final["spent_usd"] <= cap
    cost_lines = [l for l in lines(run_dir / "metrics.jsonl") if l["kind"] == "cost"]
    assert cost_lines[-1]["spent_usd"] == final["spent_usd"] <= cap
    assert final["spent_usd"] + steps[2] > cap                     # the refused call really would have gone over
    # the reserve paid for one last eval of the 2 trained steps, so the run still reports on what it trained
    assert final["spent_usd"] == pytest.approx(2 * eval_pass + steps[0] + steps[1])
    assert [p["step"] for p in lines(run_dir / "metrics.jsonl") if p["kind"] == "eval"] == [0, 2]
    assert final["selected"]["step"] == 2 and backend.closed == ["cost_cap"]
    # two-way: with room for a third step the run goes on
    cap2 = eval_pass + sum(steps[:3]) + eval_pass + 0.5 * steps[3]
    _, b2, _ = go(tmp_path, ["--mode", "train", "--base-model", PAID, "--cost-cap-usd", repr(cap2), *SMALL], run_id="c1-t2")
    assert b2.trainers[0].steps == 3


def test_a_cap_too_small_for_the_step_0_eval_stops_during_it(tmp_path, capsys, data):
    eval_pass, _, n_items = _costs(data, None)
    cap = 0.5 * eval_pass
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--base-model", PAID, "--cost-cap-usd", repr(cap), *SMALL])
    assert code == c1.EXIT_COST_CAP and "cost cap reached" in capsys.readouterr().out
    final = json.loads((run_dir / "final.json").read_text())
    assert 0 < final["spent_usd"] <= cap and backend.trainers == []
    assert 0 < sum(e[0] == "score" for e in backend.events) < n_items
    assert final["verdict"].startswith("NO RESULT")


def test_the_free_model_run_spends_nothing_and_the_paid_one_does(tmp_path):
    _, _, free_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", *SMALL])
    _, _, paid_dir = go(tmp_path, ["--mode", "train", "--max-steps", "2", "--base-model", PAID, *SMALL], run_id="c1-paid")
    assert json.loads((free_dir / "final.json").read_text())["spent_usd"] == 0.0
    assert json.loads((paid_dir / "final.json").read_text())["spent_usd"] > 0.0


def test_every_call_has_a_cost_line_with_its_real_token_count(tmp_path):
    _, _, run_dir = go(tmp_path, ["--mode", "train", "--base-model", PAID, "--max-steps", "1", "--batch-size", "4", *SMALL[:4], "--eval-n", "20"])
    cost = [l for l in lines(run_dir / "metrics.jsonl") if l["kind"] == "cost"]
    evals = [l for l in cost if l["call"] == "eval_sample"]
    assert len(evals) == 2 * len({i["id"] for s in c1.build_eval_slices(c1.build_data(0, 100, 100), 20, 0).values() for i in s})
    assert all(l["sample_tokens"] == 1 and l["prefill_tokens"] > 0 for l in evals)
    assert evals[0]["usd"] == pytest.approx((evals[0]["prefill_tokens"] * 0.15 + 0.5) / 1e6)
    trains = [l for l in cost if l["call"] == "train_step"]
    assert len(trains) == 1 and trains[0]["usd"] == pytest.approx(trains[0]["train_tokens"] * 0.75 / 1e6)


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
    src = inspect.getsource(c1.select_checkpoint)
    assert "SLICE_B" not in src and "b_call1" not in src


def test_a_full_run_selects_by_slice_a_even_when_slice_b_prefers_another_checkpoint(tmp_path):
    def quality(step, key):                      # a is best at step 2; b is best at step 4 and worst at step 2
        if step == 0:
            return 0.5
        return {2: {"a": 0.95, "b": 0.51}, 4: {"a": 0.80, "b": 0.99}}.get(step, {"a": 0.6, "b": 0.6}).get(key, 0.7)
    code, backend, run_dir = go(tmp_path, ["--mode", "train", "--max-steps", "4", "--eval-every", "2", "--batch-size", "4",
                                           "--train-count", "100", "--eval-count", "100", "--eval-n", "20"],
                                backend=FakeBackend(quality=quality))
    assert code == 0
    assert (run_dir / "checkpoint_path.txt").read_text().strip() == "tinker://fake-run/weights/c1-test-step00002"
    final = json.loads((run_dir / "final.json").read_text())
    assert final["selected"]["step"] == 2 and final["heldout_slice_reported_once"] == final["selected"]["slices"][c1.SLICE_B]
    assert "slice b is reported, never used" in final["selection_rule"]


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

    def sel(b, ff):
        return {"slices": {c1.SLICE_B: {"balanced_accuracy": b}}, "false_flag": {"all": {"rate": ff}}}
    step0 = sel(0.50, 0.10)
    ok = {"pass": True}
    assert c1.compute_gates(prereg, step0, sel(0.55, 0.12), ok)["training_gates_pass"]
    assert not c1.compute_gates(prereg, step0, sel(0.549, 0.12), ok)["training_gates_pass"]
    assert not c1.compute_gates(prereg, step0, sel(0.60, 0.121), ok)["training_gates_pass"]
    assert not c1.compute_gates(prereg, step0, sel(0.60, 0.10), {"pass": False})["training_gates_pass"]
    assert not c1.compute_gates(prereg, step0, None, ok)["training_gates_pass"]
    assert c1.compute_gates(prereg, step0, sel(0.60, 0.10), ok)["verdict"] == "TRAINING-GATES PASS, C1 PENDING PARITY"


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


def test_the_driver_never_names_the_credential_file_or_opens_the_sdk_home():
    path = GYM / "c1_train.py"
    text = path.read_text()
    assert "credentials.json" not in text
    tree = ast.parse(text)
    strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert not any("credentials" in s and ".json" in s for s in strings)
    assert not any(".tinker" in s for s in strings if "tinker.noindex" not in s)
    for node in ast.walk(tree):                                  # no open()/Path() call whose arguments mention the SDK home
        if isinstance(node, ast.Call):
            src = ast.unparse(node)
            if src.startswith(("open(", "Path(", "os.path.expanduser(")) or ".expanduser" in src:
                assert ".tinker" not in src and "credential" not in src.lower(), src
    # it also does not read any environment VALUE except through the C0 preflight (names only are logged)
    assert "os.environ[" not in text and "getenv(" not in text


def test_tinker_is_imported_lazily_only_inside_functions():
    tree = ast.parse((GYM / "c1_train.py").read_text())
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
            assert not any(n.split(".")[0] in ("tinker", "tinker_cookbook", "torch") for n in names), names


# ---------------------------------------------------------- the real cookbook (gym venv, offline)

def test_real_codec_scorer_and_datum_in_the_gym_venv(tmp_path, data):
    """Renders items with the cookbook's DecisionRenderer (bundled tokenizer, no network), builds the cross-entropy
    datum, and runs TinkerScorer against a fake sampling client: checks the tensor it asks for, the row it reads back
    and that its token count equals the datum's length. Skips without the gym venv."""
    if not GYM_PYTHON.exists():
        pytest.skip("gym venv not present")
    items = [i for s in c1.build_eval_slices(data, 4, 0).values() for i in s[:2]]
    code = r'''
import importlib.util, json, math, sys
import torch, tinker
spec = importlib.util.spec_from_file_location("c1t", sys.argv[1]); c1 = importlib.util.module_from_spec(spec)
sys.modules["c1t"] = c1; spec.loader.exec_module(c1)
items = json.load(sys.stdin)
codec = c1.CookbookCodec("thinkingmachines/Inkling-2-Mini:peft:65536:free")
asked = []
class Fut:
    def __init__(self, resp): self.resp = resp
    def result(self, timeout=None): return self.resp
class Resp:
    def __init__(self, t): self.target_prompt_logprobs = tinker.TensorData.from_torch(t)
class Client:
    def sample(self, prompt, num_samples, sampling_params, target_prompt_logprobs):
        ids = target_prompt_logprobs.to_torch()
        asked.append(ids)
        k = ids.shape[1]
        out = torch.full(ids.shape, -50.0)
        row = int((ids >= 0).any(dim=1).nonzero()[0])          # the one scored row
        out[row] = torch.log_softmax(torch.arange(k, dtype=torch.float32), dim=0)   # label j gets weight j
        return Fut(Resp(out))
scorer = c1.TinkerScorer(Client())
res = []
for it in items:
    r = codec.render(it)
    assert r.labels == [c[0] for c in it["choices"]] and len(r.tokens) == r.choice_pos + 1
    datum = codec.train_datum(it)
    n_in = datum.model_input.length
    assert n_in == len(r.tokens) - 1, (n_in, len(r.tokens))          # the datum is the rendering shifted by one
    ids = scorer.start(it, r).result()
    labs = r.labels
    # the scorer read the scored row back, in label order: the last label has the largest log-probability
    assert list(ids) == labs and ids[labs[-1]] == max(ids.values()), ids
    res.append(1)
t = asked[0]
assert t.dtype == torch.int64 and t.shape[0] == len(codec.render(items[0]).tokens) - 1
print(len(res), "ok")
'''
    env = {"HOME": str(Path.home()), "PATH": "/usr/bin:/bin", "TINKER_TELEMETRY": "0", "PYTHONNOUSERSITE": "1"}
    r = subprocess.run([str(GYM_PYTHON), "-I", "-B", "-c", code, str(GYM / "c1_train.py")], input=json.dumps(items),
                       capture_output=True, text=True, env=env, timeout=240, cwd=str(tmp_path))
    if r.returncode != 0 and "ModuleNotFoundError" in r.stderr:
        pytest.skip("tinker / cookbook not importable in the gym venv: " + r.stderr[-200:])
    assert r.returncode == 0, r.stderr[-1500:]
    assert r.stdout.strip().endswith("ok")
