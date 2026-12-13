"""Run 5 of C2 (Carbon tinker-run5-design-2, the FINAL design, items 8-16; Neon neon-run5-plan-1): the three-arm Stage-1 bake-off, the Dev-LOFO
calibration, the Dev Stop Gate, the winner rule, plan B and the single heldout_run5 read. On fake data and a fake client only: no network, no
credentials, no cost, no real runs folder."""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import math
import os
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_gym_c2_run5_test_{name}", GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


TR = _load("c2_train")
R5 = TR.r5
CFG = json.loads((GYM / "c2_config.json").read_text(encoding="utf-8"))
C1_FAKE = "tinker://fake/weights/c1"


# ----------------------------------------------------------------------------------------------------- fake data (the run-5 data contract)

CODE = "import pandas as pd\n\n\ndef feature(df):\n    x = df['close']\n    out = x.shift(-1)\n    return out.to_frame('out')\n"
SCOPE_OF = {}


def c2item(iid, split, family, truth, scope="win", twin=None, pair=None, meta=None):
    return {"id": iid, "split": split, "family": family, "template": f"{family}-t", "truth": truth, "question": f"Audit {iid}.\n```python\n{CODE}```",
            "code": CODE, "detector": "feature", "leaky_line": "out = x.shift(-1)" if truth == "LEAK" else None, "pair": pair, "twin": twin, "decoy": False,
            "meta": {"scope": scope} if meta is None else meta}


def twins(split, family, n, scope="win", start=0):
    out = []
    for k in range(start, start + n):
        a, b = f"{split}-{family}-{k}-L", f"{split}-{family}-{k}-C"
        out += [c2item(a, split, family, "LEAK", scope, twin=b, pair=k), c2item(b, split, family, "CLEAN", scope, twin=a, pair=k)]
    return out


def unclear(split, family, n, scope="glob"):
    return [c2item(f"{split}-{family}-u{k}", split, family, "UNCLEAR", scope) for k in range(n)]


HARD6 = ["hd_a", "hd_b", "hd_c", "hd_d", "hd_e"]


def build_items():
    train = twins("train", "tr_a", 4, "row") + twins("train", "tr_b", 4, "win") + twins("train", "tr_c", 3, "grp") + unclear("train", "tr_u", 4)
    dev = [x for f in HARD6 for x in twins("dev", f, 2, "win")] + twins("dev", "dv_x", 2, "grp") + unclear("dev", "dv_u1", 3) + unclear("dev", "dv_u2", 3)
    held = twins("heldout", "ho_a", 2, "row") + twins("heldout", "ho_b", 2, "win") + unclear("heldout", "ho_u", 3)
    return train, dev, held


def small_c1(cfg):
    return {"c1_seed": 0, "c1_train_count": 100, "c1_eval_count": 100, "eval_n": 20}


def _jsonl(path, items):
    path.write_text("".join(json.dumps(i) + "\n" for i in items), encoding="utf-8")


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


_C1CACHE = {}


def c1_items():
    """C1 replay (its train mix) and the C1-dev slice (slice a), built offline once; slice b is C1's held-out Call-1 slice."""
    if not _C1CACHE:
        f = small_c1(None)
        data = TR.c1.build_data(f["c1_seed"], f["c1_train_count"], f["c1_eval_count"])
        slices = TR.c1.build_eval_slices(data, f["eval_n"], f["c1_seed"])
        replay = TR.tasks().replay_items(12)                            # (c2_tasks' own builder of the C1 replay mix: C1 train items, call 1 and call 2)
        _C1CACHE.update(replay=replay, a=slices[TR.c1.SLICE_A], b=slices[TR.c1.SLICE_B])
    return _C1CACHE


def make_data(tmp, *, train=None, dev=None, held=None, c1_dev=None, heldout_text=None, writable=False):
    d = Path(tmp) / "data"
    d.mkdir(parents=True, exist_ok=True)
    t0, d0, h0 = build_items()
    c1 = c1_items()
    files = {"train.jsonl": train or t0, "dev.jsonl": dev or d0, "replay.jsonl": c1["replay"], "c1_dev.jsonl": c1_dev or c1["a"]}
    for name, items in files.items():
        _jsonl(d / name, items)
    (d / "manifest.json").write_text(json.dumps({"files": {n: {"sha256": _sha(d / n)} for n in files}}), encoding="utf-8")
    hp = d / "heldout_run5.jsonl"
    if hp.exists():
        os.chmod(hp, 0o644)
    if heldout_text is None:
        _jsonl(hp, held or h0)
    else:
        hp.write_text(heldout_text, encoding="utf-8")
    os.chmod(hp, 0o644 if writable else 0o600)
    return d, _sha(hp)


def cfg5(pin, **over):
    """A small run-5 config: the committed one with small arms (steps), a small batch and grid, the fake Dev-Hard6 families and the fake pin."""
    c = json.loads(json.dumps(CFG))
    c["forgetting_eval"] = small_c1(c)
    r = c["run5"]
    for a, n in (("A", 12), ("B", 12), ("C", 14)):
        r["arms"][a]["steps"] = n
    r.update(sft_batch=4, replay_per_step=1, dev_hard6=list(HARD6), heldout={"file": "heldout_run5.jsonl", "sha256": pin})
    r["calibration"]["t_points"] = 41
    r["planb"].update(steps=5, pairs_sampled=20)
    for k, v in over.items():
        sec, key = k.split("__")
        r[sec][key] = v
    return c


@contextlib.contextmanager
def stubbed_git(M, cfg_path):
    """This test's config stands in for the committed one and the working copy of every code file for HEAD's (as the c2 tests' own rig does)."""
    names = ("CONFIG_PATH", "committed_config_bytes", "git_show", "git_head", "repo_root")
    saved = {n: getattr(M, n) for n in names}
    M.CONFIG_PATH = cfg_path
    M.committed_config_bytes, M.git_show = (lambda: cfg_path.read_bytes()), (lambda rel: (GYM / rel).read_bytes())
    M.git_head, M.repo_root = (lambda: "a" * 40), (lambda: GYM.parents[1])
    try:
        yield
    finally:
        for n, v in saved.items():
            setattr(M, n, v)


# ----------------------------------------------------------------------------------------------------- a fake client that answers in run-5 formats

class R5Sampler:
    def __init__(self, b, path):
        self.b, self.path, self.item = b, path, None

    def submit(self, prompt, n, max_tokens, temperature, item=None, stop=None):
        self.item = item
        self.b.sample_calls.append((self.path, n, max_tokens, temperature))
        out = []
        for j in range(n):
            toks = self.b._codec.encode_answer(self.b.answer(item, j))[:max_tokens]
            out.append(TR.Seq(toks, [-0.5] * len(toks), True))
        return TR._Done(out)

    def logprobs(self, tokens, last_n):
        self.b.logprob_calls.append((self.path, len(tokens), last_n))
        text = "".join(self.b._codec.token_text(t) for t in tokens[-last_n:])
        v = next(v for v in R5.VERDICTS3 if v in text)
        z = self.b.logit(self.item, v)
        return TR._Done([z / last_n] * last_n)


class R5Backend(TR.FakeBackend):
    """The fake service for run 5: answers in `fmt` (bare or trace), right for an item when its (id, sample) hash falls under skill_of[truth];
    Arm A's verdict logits 0 for the right verdict and -3 for the others when right. Like the real client, a trainer comes from a state at its own rank."""

    def __init__(self, fmt="bare", skill_of=None, invalid=0.0, **kw):
        super().__init__(skill=0.97, **kw)
        self.fmt, self.skill_of, self.invalid = fmt, skill_of or {"LEAK": 1.0, "CLEAN": 1.0, "UNCLEAR": 1.0}, invalid

    def _u(self, item, j):
        return int(hashlib.sha256(f"{item['id']}/{j}".encode()).hexdigest()[:8], 16) / 2 ** 32

    def right(self, item, j=0):
        return self._u(item, j) < self.skill_of[item["truth"]]

    def answer(self, item, j):
        if self.invalid and self._u(item, 1000 + j) < self.invalid:
            return "oops"
        v = item["truth"] if self.right(item, j) else {"LEAK": "CLEAN", "CLEAN": "LEAK", "UNCLEAR": "CLEAN"}[item["truth"]]
        return R5.answer5(self.fmt, v, 0.9, R5.trace_fields(item) if self.fmt == "trace" else None)

    def logit(self, item, v):
        good = self.right(item, 0)
        want = item["truth"] if good else {"LEAK": "CLEAN", "CLEAN": "LEAK", "UNCLEAR": "CLEAN"}[item["truth"]]
        return 0.0 if v == want else -3.0

    def sampler(self, path):
        self.call_log.append(("sampler", path))
        self.loaded.append(("sampler", path, self._holds(path)))
        return R5Sampler(self, path)


def run_main(tmp, cfg, backend, *extra, run_id="c2-r5-a", runs=None, data_dir=None, free=True):
    tmp = Path(tmp)
    cfg_path = tmp / f"cfg-{run_id}.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    runs = runs or tmp / "runs"
    argv = ["--data-dir", str(data_dir or tmp / "data"), "--config", str(cfg_path), "--run-id", run_id, "--c1-checkpoint", C1_FAKE, *extra]
    if free:
        argv.append("--free-tier")
    err = io.StringIO()
    with stubbed_git(TR, cfg_path), contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(err):
        code = TR.main(argv, backend=backend, environ={"TINKER_TELEMETRY": "0", "HOME": str(tmp)}, cwd=tmp, runs_dir=runs)
    return code, runs / run_id, _plain(err.getvalue()), out.getvalue()


def _plain(text):
    """stderr with the escapers' \\xNN undone (every refusal line goes through c1's _safe_line)."""
    import re
    return re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), text)


def _final(d):
    return json.loads((Path(d) / "final.json").read_text(encoding="utf-8"))


# ----------------------------------------------------------------------------------------------------- item 8: the WSD schedule

def test_the_wsd_schedule_warms_up_over_ten_percent_holds_the_peak_and_cools_over_fifteen_percent_to_a_tenth():
    """Input table (total, warmup steps, cooldown steps): 230 -> 23, 35; 310 -> 31, 47 (ceil, exact decimals); 20 -> 2, 3."""
    for total, w, c in ((230, 23, 35), (310, 31, 47), (20, 2, 3)):
        lrs = [R5.wsd_lr(i, total, 1.0, 0.1, 0.15, 0.1) for i in range(total)]
        assert lrs[0] == pytest.approx(1.0 / w) and lrs[w - 1] == 1.0
        assert all(lrs[i] < lrs[i + 1] for i in range(w - 1))
        assert all(x == 1.0 for x in lrs[w:total - c])
        assert lrs[total - c] < 1.0 and lrs[total - c - 1] == 1.0
        assert all(lrs[i] > lrs[i + 1] for i in range(total - c, total - 1))
        assert lrs[-1] == pytest.approx(0.1) and min(lrs[w:]) == pytest.approx(0.1)


def test_the_wsd_schedule_refuses_a_step_outside_the_run_and_overlapping_phases():
    for step, total in ((-1, 10), (10, 10), (0, 0)):
        with pytest.raises(ValueError):
            R5.wsd_lr(step, total, 1.0, 0.1, 0.15, 0.1)
    with pytest.raises(ValueError):
        R5.wsd_lr(0, 10, 1.0, 0.6, 0.5, 0.1)


# ----------------------------------------------------------------------------------------------------- items 9-11: the arms

def test_the_committed_arms_are_the_rulings():
    """Input table: arm -> (format, rank, steps, peak lr, all linear, scoring method)."""
    want = {"A": ("bare", 16, 230, 3.5e-05, False, "logprobs"), "B": ("trace", 16, 230, 3.5e-05, False, "votes"), "C": ("trace", 16, 310, 3e-05, False, "votes")}
    for arm, (fmt, rank, steps, lr, lin, method) in want.items():
        s = R5.arm_spec(CFG, arm)
        assert (s["format"], s["lora_rank"], s["steps"], s["peak_lr"], s["all_linear"], s["method"]) == (fmt, rank, steps, lr, lin, method), arm
        assert s["rank_mult"] == 1, arm                             # (RUN5_DESIGN.md Lead amendment: every arm at the Run-4 rank)
    assert R5.config_problem(CFG) is None
    with pytest.raises(ValueError):
        R5.arm_spec(CFG, "D")


def test_the_committed_run5_numbers_are_the_rulings():
    r = CFG["run5"]
    assert r["wsd"] == {"warmup_frac": 0.1, "cooldown_frac": 0.15, "floor_mult": 0.1}
    assert r["gates"] == {"valid_json_min": 0.99, "call1_margin": 0.01, "dev_ba_min": 0.91, "hard6_ba_min": 0.86, "worst3_ba_min": 0.82, "min_family_ba_min": 0.72,
                          "recall_gap_max": 0.07, "recall_each_min": 0.87, "dev_abstain_min": 0.82, "lofo_ece_max": 0.045, "lofo_brier_below": 0.17}
    assert r["score"] == {"w_hard6": 0.45, "w_worst3": 0.35, "w_abstain": 0.2, "w_ece": 0.5, "tie_within": 0.003, "worst_k": 3}
    assert {k: r["planb"][k] for k in ("margin", "steps", "k", "anchor_share")} == {"margin": 0.04, "steps": 60, "k": 8, "anchor_share": 0.1}
    assert (r["calibration"]["k"], r["calibration"]["temperature"]) == (5, 1.0) and r["bakeoff_arms"] == ["A", "B", "C"]
    assert r["dev_hard6"] == ["label_rolling", "visible_callable", "qcut_bucket", "self_join_key_offset", "resample_closed_label"] and r["dev_hard6_size"] == 5
    assert R5.call1_floor(CFG) == 0.88 and CFG["gates"]["call1_heldout_ba_min"] == 0.87
    assert "tinker-run5-design-2" in r["amendment"]["ruling"] and "neon-run5-plan-1" in r["amendment"]["plan"]
    assert r["heldout"] == {"file": "~/valedia-data/tinker_gym/sealed_c2_run5/out/heldout_run5.jsonl",      # (the seal ticket's pin: the file is only hashed, by the trainer)
                            "sha256": "32aa960cd3696e38a3198ce713ece1dcbc6e02e6a4297b22598ed438d3a0d43a"}


def test_a_run5_mode_takes_its_caps_from_run5_caps_usd():
    out = TR.apply_mode(CFG, "run5-arm")
    c = CFG["run5"]["caps_usd"]
    assert (out["caps_usd"]["total"], out["caps_usd"]["stage1_sft"], out["caps_usd"]["rl_arm"], out["caps_usd"]["unmetered_reserve"]) == (c["total"], c["arm"], 0.0, c["unmetered_reserve"])
    assert CFG["caps_usd"]["total"] != c["total"]


# ----------------------------------------------------------------------------------------------------- the targets, the parser, the data contract

def test_the_trace_is_derived_from_meta_scope_and_the_truth():
    """Input table: (truth, meta) -> trace or refusal."""
    ok = [("LEAK", {"scope": "row"}, {"miss": False, "scope": "row", "off": ">0"}), ("CLEAN", {"scope": "win"}, {"miss": False, "scope": "win", "off": "<=0"}),
          ("UNCLEAR", {"scope": "grp"}, {"miss": True, "scope": "grp", "off": "?"}), ("UNCLEAR", {"scope": "glob", "miss": False}, {"miss": False, "scope": "glob", "off": "?"})]
    for truth, meta, want in ok:
        assert R5.trace_fields(c2item("x", "train", "f", truth, meta=meta)) == want
    bad = [("LEAK", {}), ("LEAK", {"scope": "rows"}), ("CLEAN", {"scope": "row", "miss": True}), ("UNCLEAR", {"scope": "row", "miss": "yes"}), ("MAYBE", {"scope": "row"})]
    for truth, meta in bad:
        with pytest.raises(ValueError):
            R5.trace_fields(c2item("x", "train", "f", truth, meta=meta))


def test_each_target_parses_back_to_its_truth_and_trace_and_the_bare_one_begins_with_the_verdict():
    t, d, _ = build_items()
    for it in t + d:
        for fmt in R5.FORMATS:
            text = R5.sft_target5(it, fmt, CFG)
            obj = R5.parse5(text, fmt)
            assert obj["verdict"] == it["truth"] and obj["probability"] == CFG["run5"]["sft_probability"][it["truth"]]
            assert list(json.loads(text)) == list(R5.KEYS[fmt])
            if fmt == "trace":
                assert {k: obj[k] for k in ("miss", "scope", "off")} == R5.trace_fields(it)
            else:
                assert text.startswith(R5.VERDICT_PREFIX)


def test_the_parser_takes_only_the_formats_own_answers():
    """Input table of answers per format: valid ones and one invalid case per rule."""
    good = {"bare": ['{"verdict": "LEAK", "probability": 0.9}', '{"probability": 0, "verdict": "UNCLEAR"}'],
            "trace": ['{"miss": false, "scope": "row", "off": ">0", "verdict": "LEAK", "probability": 1}']}
    bad = {"bare": ['{"verdict": "LEAK"}', '{"verdict": "LEAK", "probability": 0.9, "x": 1}', '{"verdict": "PASS", "probability": 0.9}',
                    '{"verdict": "LEAK", "probability": 1.5}', '{"verdict": "LEAK", "probability": -0.1}', '{"verdict": "LEAK", "probability": true}',
                    '{"verdict": "LEAK", "verdict": "CLEAN", "probability": 0.5}', '[1]', 'oops', None, '{"verdict": "LEAK", "probability": NaN}'],
           "trace": ['{"miss": 0, "scope": "row", "off": ">0", "verdict": "LEAK", "probability": 1}', '{"miss": false, "scope": "rows", "off": ">0", "verdict": "LEAK", "probability": 1}',
                     '{"miss": false, "scope": "row", "off": "0", "verdict": "LEAK", "probability": 1}', '{"verdict": "LEAK", "probability": 0.9}']}
    for fmt, texts in good.items():
        for x in texts:
            R5.parse5(x, fmt)
    for fmt, texts in bad.items():
        for x in texts:
            with pytest.raises(ValueError):
                R5.parse5(x, fmt)


def test_the_data_contract_refuses_each_broken_twin_link_and_a_missing_scope():
    """Input table: one break per row (a dangling twin, a twin that does not name back, two LEAKs, two families, two scopes, no scope)."""
    a, b = twins("train", "f", 1, "win")
    assert R5.item_contract_problem([a, b], "train") is None
    cases = {"dangling": [dict(a, twin="nope"), b], "no_back": [a, dict(b, twin=None)], "two_leaks": [a, dict(b, truth="LEAK", leaky_line="x")],
             "two_families": [a, dict(b, family="g")], "two_scopes": [a, dict(b, meta={"scope": "row"})], "no_scope": [dict(a, meta={}), b]}
    for name, items in cases.items():
        assert R5.item_contract_problem(items, "train") is not None, name


# ----------------------------------------------------------------------------------------------------- item 5: twin co-packing

def test_twins_always_land_in_the_same_micro_batch_and_every_unit_comes_once_an_epoch():
    t, _, _ = build_items()
    for batch, steps, seed in ((4, 40, 5), (5, 30, 1), (6, 17, "x"), (24, 3, 0)):
        if len(t) < batch:
            continue
        bs = R5.twin_batches(t, batch, steps, seed)
        assert len(bs) == steps and all(1 <= len(x) <= batch for x in bs)
        for x in bs:
            ids = {i["id"] for i in x}
            for it in x:
                if it["twin"] is not None:
                    assert it["twin"] in ids, (batch, it["id"])
        first = [i["id"] for x in bs for i in x][:len(t)]
        assert len(set(first)) == len(first)
    assert R5.twin_batches(t, 4, 9, 5) == R5.twin_batches(t, 4, 9, 5)
    with pytest.raises(ValueError):
        R5.twin_batches(t[:3], 4, 2, 0)


def test_the_arm_run_trains_the_packed_batches_at_the_wsd_rates_with_c1_replay_beside_each_step(tmp_path):
    data_dir, pin = make_data(tmp_path)
    cfg = TR.apply_mode(cfg5(pin), "run5-arm")
    data = R5.load_data5(TR, data_dir, cfg)
    seen = {}

    def spy(TR_, ctx, trainer, batches, lrs, fmt, meter, reserve, name, replay_per_step):
        seen.update(batches=batches, lrs=lrs, fmt=fmt, replay=replay_per_step)
        raise _Halt()
    b = R5Backend(fmt="trace")
    ctx = _ctx(tmp_path, cfg, data, b, "run5-arm", {"spec": R5.arm_spec(cfg, "B")})
    old = R5.train_sft
    R5.train_sft = spy
    try:
        with pytest.raises(_Halt):
            R5.run_arm(TR, ctx, C1_FAKE, {})
    finally:
        R5.train_sft = old
    spec = R5.arm_spec(cfg, "B")
    assert len(seen["batches"]) == spec["steps"] and seen["lrs"] == R5.schedule(cfg, spec) and seen["fmt"] == "trace" and seen["replay"] == 1
    for batch in seen["batches"]:
        ids = {it["id"] for it, _ in batch}
        assert all(it["twin"] is None or it["twin"] in ids for it, _ in batch)
        assert all(R5.parse5(text, "trace")["verdict"] == it["truth"] for it, text in batch)


class _Halt(Exception):
    pass


def _ctx(tmp, cfg, data, backend, mode, rec, est=None):
    run_meter, meters = TR.build_meters(cfg)
    rd = Path(tmp) / "runs" / "rundir"          # one-shot records go beside the runs folder: inside tmp, never the shared pytest root
    rd.mkdir(parents=True, exist_ok=True)
    w = TR.c1.MetricsWriter(rd / "metrics.jsonl")
    run_meter.sink = w.write
    backend.model = backend.model or "m"
    est = est or {"dev_scoring": 0.0, "c1dev": 0.0, "saves": 0.0, "train": 0.0}
    state = {"mode": mode, "run_id": "r", "run5": {"rec": rec, "est": est}}
    ctx = TR.make_ctx(cfg, data, backend, backend.codec("m"), run_meter, meters, w, rd, state)
    ctx.run5 = {"c1_dev": data["c1_dev"]}
    return ctx


# ----------------------------------------------------------------------------------------------------- item 12: the calibration

def test_votes_are_smoothed_shares_and_an_exact_tie_abstains():
    s = R5.vote_scores([5, 0, 0], 5, 0.5, 1e-6)
    assert s == pytest.approx([math.log(5.5 / 6.5 + 1e-6), math.log(0.5 / 6.5 + 1e-6), math.log(0.5 / 6.5 + 1e-6)])
    assert R5.argmax3(R5.softmax(R5.vote_scores([0, 0, 0], 5, 0.5, 1e-6), 1.0)) == "UNCLEAR"
    assert R5.argmax3([0.4, 0.4, 0.2]) == "LEAK" and R5.argmax3([0.2, 0.4, 0.4]) == "UNCLEAR" and R5.argmax3([0.3, 0.5, 0.2]) == "CLEAN"


def test_the_temperature_fit_takes_the_least_nll_and_the_dev_lofo_uses_the_other_families_temperature():
    grid = R5.t_grid({"t_min": 0.05, "t_max": 20.0, "t_points": 201})
    sharp = [{"id": f"s{i}", "family": "fs", "truth": "LEAK", "scores": [2.0, 0.0, 0.0]} for i in range(20)]
    t = R5.fit_t(sharp, grid)
    assert R5.nll(sharp, t) == min(R5.nll(sharp, g) for g in grid) < R5.nll(sharp, 1.0) and t < 0.1      # always right: a sharp T (NLL ties at 0 go to the T nearest 1)
    noisy = [{"id": f"n{i}", "family": "fn", "truth": "LEAK" if i % 2 else "CLEAN", "scores": [2.0, 0.0, 0.0]} for i in range(20)]
    tn = R5.fit_t(noisy, grid)
    assert tn > 1.0 and all(R5.nll(noisy, tn) <= R5.nll(noisy, g) for g in grid)
    fit = R5.lofo(sharp + noisy, grid)
    assert fit["t_folds"]["fs"] == R5.fit_t(noisy, grid) and fit["t_folds"]["fn"] == R5.fit_t(sharp, grid)
    assert fit["oof"]["s0"] == R5.softmax([2.0, 0.0, 0.0], fit["t_folds"]["fs"]) and fit["t_lofo"] == R5.fit_t(sharp + noisy, grid)
    with pytest.raises(ValueError):
        R5.lofo(sharp, grid)


class _Ctx5(types.SimpleNamespace):
    pass


def test_arm_a_scores_are_the_summed_verdict_logprobs_and_votes_are_k_answers_at_the_calibration_temperature(tmp_path):
    """Item 12: Arm A reads z_v (the sum over the verdict's tokens) after one greedy answer; B and C send k answers at T=1.0 and count the valid ones."""
    data_dir, pin = make_data(tmp_path)
    cfg = TR.apply_mode(cfg5(pin), "run5-arm")
    data = R5.load_data5(TR, data_dir, cfg)
    items = data["dev"][:6]
    b = R5Backend(fmt="bare")
    ctx = _ctx(tmp_path, cfg, data, b, "run5-arm", {"spec": R5.arm_spec(cfg, "A")})
    rows, valid = R5.score_items(TR, ctx, "fake://sampler/x", items, {"format": "bare", "method": "logprobs"}, ctx.meters["stage1"], 0.0, "t")
    assert valid == 1.0 and [r["scores"] for r in rows] == [[0.0 if v == it["truth"] else -3.0 for v in R5.VERDICTS3] for it in items]
    assert len(b.logprob_calls) == 3 * len(items) and all(c[3] == 0.0 for c in b.sample_calls)
    b2 = R5Backend(fmt="trace", invalid=0.3)
    ctx2 = _ctx(tmp_path, cfg, data, b2, "run5-arm", {"spec": R5.arm_spec(cfg, "B")})
    rows2, valid2 = R5.score_items(TR, ctx2, "fake://sampler/y", items, {"format": "trace", "method": "votes"}, ctx2.meters["stage1"], 0.0, "t")
    k = cfg["run5"]["calibration"]["k"]
    assert all(c[1] == k and c[3] == cfg["run5"]["calibration"]["temperature"] == 1.0 for c in b2.sample_calls) and not b2.logprob_calls
    n_valid = sum(sum(r["votes"]) for r in rows2)
    assert valid2 == n_valid / (k * len(items)) and valid2 < 1.0
    for r in rows2:
        assert r["scores"] == R5.vote_scores(r["votes"], k, 0.5, 1e-6)


# ----------------------------------------------------------------------------------------------------- items 13-15

def rep(**kw):
    base = {"valid_json": 0.995, "call1_c1dev": 0.9, "dev_ba": 0.93, "hard6_ba": 0.9, "worst3_ba": 0.85, "min_family_ba": 0.8, "recall_leak": 0.93,
            "recall_clean": 0.93, "dev_abstain": 0.9, "lofo_ece": 0.03, "lofo_brier": 0.1}
    base.update(kw)
    return base


GATE_EDGE = {"valid_json": ("valid_json", 0.99, 0.989), "call1": ("call1_c1dev", 0.88, 0.879), "dev_ba": ("dev_ba", 0.91, 0.909), "hard6_ba": ("hard6_ba", 0.86, 0.859),
             "worst3_ba": ("worst3_ba", 0.82, 0.819), "min_family_ba": ("min_family_ba", 0.72, 0.719), "dev_abstain": ("dev_abstain", 0.82, 0.819),
             "lofo_ece": ("lofo_ece", 0.045, 0.0451), "lofo_brier": ("lofo_brier", 0.1699, 0.17)}


@pytest.mark.parametrize("part", sorted(GATE_EDGE))
def test_each_dev_gate_part_passes_at_its_threshold_and_fails_just_past_it(part):
    key, at, past = GATE_EDGE[part]
    g = R5.dev_gate(rep(**{key: at}), CFG)
    assert g["gates"][part]["pass"] and g["all_pass"], part
    g = R5.dev_gate(rep(**{key: past}), CFG)
    assert not g["gates"][part]["pass"] and not g["all_pass"], part
    g = R5.dev_gate(rep(**{key: None}), CFG)
    assert not g["gates"][part]["pass"], part


def test_the_recall_balance_needs_both_recalls_and_a_gap_of_at_most_seven_points():
    """Input table: (recall_leak, recall_clean) -> pass."""
    for rl, rc, ok in ((0.94, 0.87, True), (0.95, 0.87, False), (0.87, 0.94, True), (0.869, 0.9, False), (0.9, 0.869, False), (None, 0.9, False)):
        assert R5.dev_gate(rep(recall_leak=rl, recall_clean=rc), CFG)["gates"]["recall_balance"]["pass"] is ok, (rl, rc)


def test_the_score_is_the_rulings_weighted_sum():
    r = rep(hard6_ba=0.9, worst3_ba=0.8, dev_abstain=0.85, lofo_ece=0.02)
    assert R5.score_s(r, CFG) == pytest.approx(0.45 * 0.9 + 0.35 * 0.8 + 0.20 * 0.85 - 0.50 * 0.02)
    assert R5.score_s(rep(worst3_ba=None), CFG) is None


def test_the_winner_is_the_best_score_and_near_ties_go_to_the_lower_brier_then_the_simpler_arm():
    hi, lo = rep(hard6_ba=0.95), rep(hard6_ba=0.9)
    assert R5.best_arm({"A": lo, "C": hi}, CFG) == "C"                           # 0.0225 apart: the higher S
    near = rep(hard6_ba=0.95 - 0.002 / 0.45)                                     # 0.002 under the top: a tie
    assert R5.best_arm({"A": dict(near, lofo_brier=0.12), "C": dict(hi, lofo_brier=0.11)}, CFG) == "C"
    assert R5.best_arm({"A": dict(near, lofo_brier=0.10), "C": dict(hi, lofo_brier=0.11)}, CFG) == "A"
    assert R5.best_arm({"B": dict(hi), "A": dict(hi), "C": dict(hi)}, CFG) == "A"
    assert R5.best_arm({"C": dict(hi), "B": dict(hi)}, CFG) == "B"
    far = rep(hard6_ba=0.95 - 0.004 / 0.45)
    assert R5.best_arm({"A": dict(far, lofo_brier=0.05), "C": dict(hi, lofo_brier=0.11)}, CFG) == "C"


def test_only_an_arm_that_clears_the_gate_can_win():
    d = R5.decide({"A": rep(), "B": rep(hard6_ba=0.99, dev_ba=0.5)}, CFG)
    assert d["outcome"] == "WINNER" and d["winner"] == "A" and R5.score_s(rep(hard6_ba=0.99), CFG) > R5.score_s(rep(), CFG)


PLANB_ROWS = [  # (report changes for the top arm, outcome)
    ({"hard6_ba": 0.83}, "PLAN_B"), ({"worst3_ba": 0.78}, "PLAN_B"), ({"hard6_ba": 0.82, "worst3_ba": 0.80}, "PLAN_B"),
    ({"hard6_ba": 0.8199}, "STOP"), ({"worst3_ba": 0.7799}, "STOP"), ({"hard6_ba": 0.83, "valid_json": 0.98}, "STOP"),
    ({"hard6_ba": 0.83, "call1_c1dev": 0.87}, "STOP"), ({"hard6_ba": 0.83, "dev_abstain": 0.8}, "STOP"), ({"lofo_ece": 0.05}, "STOP"),
    ({"hard6_ba": 0.83, "lofo_ece": 0.05}, "PLAN_B")]


def test_plan_b_runs_only_when_the_top_arm_clears_json_call1_and_abstention_and_misses_hard6_or_worst3_by_at_most_four_points():
    for change, want in PLANB_ROWS:
        d = R5.decide({"A": rep(**change)}, CFG)
        assert d["outcome"] == want, (change, d["outcome"])
        assert d["winner"] is None


def test_plan_b_looks_at_the_top_arm_by_score_only():
    top, other = rep(hard6_ba=0.85, lofo_ece=0.05), rep(hard6_ba=0.5, worst3_ba=0.5)
    assert R5.decide({"A": other, "B": top}, CFG)["top"] == "B"


def test_the_held_out_gates_are_the_unchanged_ones_and_valid_json():
    m = {"balanced_accuracy": 0.9, "confident_miss_rate": 0.0, "ece": 0.02, "brier": 0.1, "abstain_unclear": 0.9, "abstain_clear": 0.0}
    g6 = {"pass": True, "diff_mean": 0.5, "diff_ci_low": 0.4, "best_constant": "x"}
    ok = R5.heldout_gates(TR, m, 0.9, g6, 0.995, CFG)
    assert ok["all_pass"] and set(ok["gates"]) == {"heldout_ba", "confident_miss", "calibration", "call1_no_forgetting", "abstention", "beats_best_constant", "valid_json"}
    assert not R5.heldout_gates(TR, m, 0.9, g6, 0.98, CFG)["all_pass"]
    assert not R5.heldout_gates(TR, dict(m, balanced_accuracy=0.87), 0.9, g6, 0.995, CFG)["all_pass"]
    assert not R5.heldout_gates(TR, m, 0.86, g6, 0.995, CFG)["all_pass"]


def test_the_plan_b_anchor_is_at_least_a_tenth_of_each_step():
    for batch, want in ((24, 3), (10, 2), (9, 1), (18, 2)):
        c = json.loads(json.dumps(CFG))
        c["run5"]["sft_batch"] = batch
        n = R5.planb_anchor_n(c)
        assert n == want and n / (batch + n) >= 0.1 and (n - 1) / (batch + n - 1) < 0.1, batch


# ----------------------------------------------------------------------------------------------------- the dev report

def test_the_dev_report_measures_hard6_worst3_and_the_lowest_family_on_the_leak_families_only(tmp_path):
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    data = R5.load_data5(TR, data_dir, cfg)
    items = {i["id"]: i for i in data["dev"]}
    wrong = {"hd_a": 1, "dv_x": 2}                                        # wrong pairs per family (each family has 2 pairs)
    raw = []
    for it in data["dev"]:
        bad = it["truth"] == "LEAK" and int(it["id"].split("-")[2]) < wrong.get(it["family"], 0)
        want = "CLEAN" if bad else it["truth"]
        raw.append({"id": it["id"], "truth": it["truth"], "family": it["family"], "scores": [2.0 if v == want else 0.0 for v in R5.VERDICTS3]})
    r = R5.dev_report(TR, raw, items, cfg, TR.rw.reward_config(cfg["reward"]), 1.0, 0.95)
    assert r["family_ba"]["hd_a"] == 0.75 and r["family_ba"]["dv_x"] == 0.5 and set(r["family_ba"]) == set(HARD6) | {"dv_x"}
    assert r["hard6_ba"] == pytest.approx((9 / 10 + 1.0) / 2) and r["worst3_ba"] == pytest.approx((0.5 + 0.75 + 1.0) / 3) and r["min_family_ba"] == 0.5
    assert r["dev_abstain"] == 1.0 and r["valid_json"] == 1.0 and r["call1_c1dev"] == 0.95
    fit = R5.lofo(raw, R5.t_grid(cfg["run5"]["calibration"]))
    oof = [R5.calibrated_row(TR, x, fit["oof"][x["id"]], items[x["id"]], TR.rw.reward_config(cfg["reward"])) for x in raw]
    assert r["lofo_brier"] == pytest.approx(TR.eval_metrics(oof, 0.2)["brier"]) and r["t_lofo"] == fit["t_lofo"]
    ins = [R5.calibrated_row(TR, x, R5.softmax(x["scores"], fit["t_lofo"]), items[x["id"]], TR.rw.reward_config(cfg["reward"])) for x in raw]
    assert TR.eval_metrics(ins, 0.2)["brier"] != pytest.approx(r["lofo_brier"])


# ----------------------------------------------------------------------------------------------------- the CLI and the data checks

def _err_has(err, text):
    return text in err


def test_every_run5_mode_refuses_paid_and_a_dry_run(tmp_path):
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    for mode, extra in (("run5-arm", ["--arm", "A"]), ("run5-pick", ["--arm-runs", "A=a,B=b,C=c"]), ("run5-planb", ["--pick-run", "p"])):
        b = R5Backend()
        code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", mode, *extra, "--paid", free=False)
        assert code == TR.EXIT_REFUSED and "--paid is refused" in err and not b.opened and not d.exists(), mode
        b = R5Backend()
        code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", mode, *extra, free=False)
        assert code == TR.EXIT_REFUSED and "a dry run is refused" in err and not b.opened, mode


def test_the_run5_flags_go_with_their_modes():
    """Input table: argv -> a refusal of arg_problems."""
    ap = TR.build_parser()
    cases = [(["--mode", "run5-arm"], True), (["--mode", "run5-arm", "--arm", "A"], False), (["--mode", "run4", "--arm", "A"], True),
             (["--mode", "run5-pick"], True), (["--mode", "run5-pick", "--arm-runs", "A=a", "--planb-run", "p"], True), (["--mode", "run5-pick", "--planb-run", "p"], False),
             (["--mode", "run5-planb"], True), (["--mode", "run5-planb", "--pick-run", "p"], False), (["--mode", "run5-arm", "--arm", "A", "--pick-run", "p"], True),
             (["--mode", "run5-arm", "--arm", "A", "--lr-rl", "1e-5"], True)]
    for argv, refused in cases:
        args = ap.parse_args(["--data-dir", "x", "--free-tier", *argv])
        assert bool(R5.arg_problems(args)) is refused, argv


def test_an_unsealed_or_changed_or_writable_held_out_file_refuses_every_run5_run(tmp_path):
    data_dir, pin = make_data(tmp_path)
    for name, cfg in (("no pin", cfg5("")), ("other hash", cfg5("0" * 64))):
        b = R5Backend()
        code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-" + name.replace(" ", ""))
        assert code == TR.EXIT_REFUSED and not b.opened and not d.exists(), name
        assert ("seal ticket" if name == "no pin" else "is not the pin") in err, name
    make_data(tmp_path, writable=True)
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg5(pin), b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-w")
    assert code == TR.EXIT_REFUSED and "writable" in err and not b.opened


def test_data_without_the_contract_or_without_dev_hard6_is_refused(tmp_path):
    t, dv, _ = build_items()
    data_dir, pin = make_data(tmp_path, train=[dict(i, meta={}) for i in t])
    b = R5Backend()
    code, _, err, _ = run_main(tmp_path, cfg5(pin), b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-c")
    assert code == TR.EXIT_REFUSED and "data contract" in err and not b.opened
    data_dir, pin = make_data(tmp_path / "h")
    c = cfg5(pin)
    c["run5"]["dev_hard6"] = HARD6[:4] + ["nope"]
    code, _, err, _ = run_main(tmp_path / "h", c, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-h")
    assert code == TR.EXIT_REFUSED and "Dev-Hard6" in err


def test_the_c1_dev_slice_must_lie_apart_from_c1s_held_out_call1_slice(tmp_path):
    data_dir, pin = make_data(tmp_path, c1_dev=c1_items()["b"])
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg5(pin), b, "--mode", "run5-arm", "--arm", "A")
    assert code == TR.EXIT_REFUSED and "slice b" in err and not b.opened and not d.exists()


def test_a_config_asking_for_another_rank_or_other_modules_is_refused_before_anything_opens(tmp_path):
    """The Lead amendment (RUN5_DESIGN.md): every arm trains from the C1 state, whose LoRA a from-state client cannot widen. Input table: arm C with
    rank_mult 2, rank_mult 1 with all_linear true, and arm A with rank_mult 2 -> refused by the config check, nothing opened; the committed Arm C at
    rank 1x (trace, its own steps) trains from the C1 state."""
    data_dir, pin = make_data(tmp_path)
    for n, (arm, key, value, words) in enumerate((("C", "rank_mult", 2, "rank_mult must be 1"), ("C", "all_linear", True, "all_linear must be false"),
                                                  ("A", "rank_mult", 2, "rank_mult must be 1"))):
        cfg = cfg5(pin)
        cfg["run5"]["arms"][arm][key] = value
        assert R5.config_problem(cfg) is not None, (arm, key)
        b = R5Backend(fmt="trace")
        code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "C", run_id=f"c2-r5-x{n}")
        assert code != TR.EXIT_OK and words in err and not b.opened and not d.exists() and b.steps == [], (arm, key, err[-300:])
    assert R5.config_problem(cfg5(pin)) is None
    b = R5Backend(fmt="trace")
    code, d, err, _ = run_main(tmp_path, cfg5(pin), b, "--mode", "run5-arm", "--arm", "C", run_id="c2-r5-c")
    assert code == TR.EXIT_OK, err
    assert len(b.steps) == cfg5(pin)["run5"]["arms"]["C"]["steps"] and _final(d)["run5"]["spec"]["lora_rank"] == CFG["run5"]["run4_lora_rank"]


# ----------------------------------------------------------------------------------------------------- end to end: the arms, the pick, the read

def test_an_arm_run_trains_scores_dev_and_c1_dev_only_and_never_parses_the_held_out_file(tmp_path):
    """Item 8 end to end on the fake client, with a held-out file that is NOT JSON (pinned): the arm hashes it and never parses it; no one-shot record."""
    data_dir, pin = make_data(tmp_path, heldout_text="this is not json\n")
    cfg = cfg5(pin)
    b = R5Backend(fmt="bare")
    code, d, err, out = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A")
    assert code == TR.EXIT_OK, err
    f, pre = _final(d), json.loads((d / "prereg.json").read_text())
    spec = R5.arm_spec(TR.apply_mode(cfg, "run5-arm"), "A")
    assert [s["lr"] for s in b.steps] == R5.schedule(cfg, spec) and len(b.steps) == spec["steps"]
    n_dev = len((data_dir / "dev.jsonl").read_text().splitlines())
    steps = [json.loads(x) for x in (d / "metrics.jsonl").read_text().splitlines() if '"run5_step"' in x]
    assert len(steps) == spec["steps"] and all(x["replay"] == cfg["run5"]["replay_per_step"] == 1 and 1 <= x["n"] <= cfg["run5"]["sft_batch"] for x in steps)
    assert all(s["n"] == x["n"] + x["replay"] for s, x in zip(b.steps, steps))
    assert all(x["loss"] == 0.1 for x in steps)                          # (the fake client's step returns {"loss": 0.1}: the log has it)
    r = f["run5"]
    assert r["arm"] == "A" and r["report"]["n"] == n_dev
    assert r["report"]["valid_json"] == 1.0 and r["report"]["call1_c1dev"] is not None and r["t_lofo"] > 0 and r["dev_gate"]["all_pass"] is True
    assert f["verdict"].startswith("RUN5 ARM A done") and f["spent_usd"] == 0.0 and f["free_tier"] is True
    assert not list((tmp_path).glob("c2_heldout_read_*")) and not (d / "heldout_rows_run5.json").exists()
    p5 = pre["run5"]
    assert p5["arm"] == "A" and p5["spec"]["lora_rank"] == 16 and p5["schedule"]["warmup_steps"] == 2 and p5["schedule"]["cooldown_steps"] == 2
    assert p5["t_lofo_method"]["arm_a_method"] == "logprobs" and p5["dev_gate"]["call1_floor"] == 0.88 and p5["heldout"]["sha256"] == pin
    assert "tinker-run5-design-2" in p5["amendment"]["ruling"] and p5["heldout_gates"]["heldout_ba_min"] == 0.88
    plan = json.loads(out.splitlines()[0])["plan"]
    assert {"arm_A_usd", "arm_B_usd", "arm_C_usd"} <= set(plan["estimate_usd"]) and plan["estimate_usd"]["arm_C_usd"] > plan["estimate_usd"]["arm_A_usd"]
    assert len(b.logprob_calls) == 3 * n_dev


def _three_arms(tmp_path, cfg, skill=None):
    ids = {}
    for arm, fmt in (("A", "bare"), ("B", "trace"), ("C", "trace")):
        b = R5Backend(fmt=fmt, skill_of=(skill or {}).get(arm))
        code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", arm, run_id=f"c2-r5-arm{arm.lower()}")
        assert code == TR.EXIT_OK, err
        ids[arm] = d.name
    return ids


def test_the_pick_reads_the_three_arm_runs_takes_the_winner_and_reads_heldout_run5_once(tmp_path):
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    weak = {"LEAK": 1.0, "CLEAN": 1.0, "UNCLEAR": 0.5}                         # B and C abstain less: A wins on S, whatever the gate says of them
    ids = _three_arms(tmp_path, cfg, skill={"B": weak, "C": weak})
    reps = {a: _final(tmp_path / "runs" / i)["run5"]["report"] for a, i in ids.items()}
    passing = {a: r for a, r in reps.items() if R5.dev_gate(r, cfg)["all_pass"]}
    assert R5.best_arm(passing, cfg) == "A"
    spec = ",".join(f"{a}={i}" for a, i in ids.items())
    b = R5Backend(fmt="bare")
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-pick")
    assert code == TR.EXIT_OK, err
    f = _final(d)
    pk = f["run5"]["pick"]
    assert pk["outcome"] == "WINNER" and pk["winner"] == "A" and pk["reads_heldout"] and f["run5"]["heldout"]["all_pass"] in (True, False)
    rec = list(tmp_path.glob("c2_heldout_read_*.json"))
    assert len(rec) == 1 and json.loads(rec[0].read_text())["heldout_sha256"] == pin and b.steps == []
    rows = json.loads((d / "heldout_rows_run5.json").read_text())
    arm_a = _final(tmp_path / "runs" / ids["A"])["run5"]
    assert pk["t_lofo"] == arm_a["t_lofo"] and all(abs(sum(r["p"]) - 1) < 1e-9 for r in rows)
    t = arm_a["t_lofo"]
    for r in rows:
        z = [0.0 if v == r["truth"] else -3.0 for v in R5.VERDICTS3]
        assert r["p"] == pytest.approx(R5.softmax(z, t))                       # the frozen T_LOFO, never refitted on held-out
    assert f["verdict"].startswith("RUN5 PICK: winner A")
    b2 = R5Backend(fmt="bare")
    code, d2, err, _ = run_main(tmp_path, cfg, b2, "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-pick2")
    assert code == TR.EXIT_REFUSED and "already read once" in err and not b2.opened


def test_the_pick_stops_with_heldout_run5_unspent_when_no_arm_clears_the_gate(tmp_path):
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    bad = {"LEAK": 0.5, "CLEAN": 0.5, "UNCLEAR": 0.2}
    ids = _three_arms(tmp_path, cfg, skill={"A": bad, "B": bad, "C": bad})
    spec = ",".join(f"{a}={i}" for a, i in ids.items())
    loaded = []
    old = R5.load_heldout5
    R5.load_heldout5 = lambda *a, **k: loaded.append(1) or old(*a, **k)
    try:
        b = R5Backend()
        code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-stop")
    finally:
        R5.load_heldout5 = old
    assert code == TR.EXIT_OK, err
    f = _final(d)
    assert f["run5"]["pick"]["outcome"] == "STOP" and "NOT read" in f["verdict"] and loaded == [] and not list(tmp_path.glob("c2_heldout_read_*"))
    assert b.sample_calls == [] and b.steps == []


def _fake_arm(runs, rid, arm, report, cfg, pin, code=("a" * 40, "s"), cfg_sha=None, mode="run5-arm", manifest_sha=None, data_files=None):
    d = runs / rid
    d.mkdir(parents=True)
    spec = R5.arm_spec(cfg, arm)
    run5 = {"arm": arm, "spec": spec, "state": f"tinker://fake/{rid}/state", "sampler": f"tinker://fake/{rid}/sampler", "report": report, "t_lofo": 0.5}
    if manifest_sha:
        run5["data_manifest_sha256"] = manifest_sha
    (d / "final.json").write_text(json.dumps({"exit_code": 0, "mode": mode, "free_tier": True, "run_id": rid, "run5": run5}))
    pre5 = {"heldout": cfg["run5"]["heldout"]}
    if manifest_sha:
        pre5["data_manifest_sha256"] = manifest_sha
    (d / "prereg.json").write_text(json.dumps({"config_sha256": cfg_sha, "code": {"git_head": code[0], "sha256": code[1]},
                                               "data_manifest_files": {"x": 1} if data_files is None else data_files,
                                               "c1_checkpoint": C1_FAKE, "run5": pre5}))
    (d / "train.log").write_text("run " + rid + " mode=c2-free model=" + TR.FREE_TIER_MODEL + "\n")
    (d / "state.json").write_text(json.dumps({"run_id": rid}), encoding="utf-8")
    if cfg_sha and manifest_sha and mode == "run5-arm":
        canon = R5._content_sha_text(json.dumps(cfg))
        recp = R5.arm_done_path(runs, pin, arm)
        if not recp.exists() and isinstance(canon, str):
            recp.write_text(json.dumps({"arm": arm, "run_id": rid, "config_sha256": canon, "data_manifest_sha256": manifest_sha,
                                        "heldout_sha256": pin}), encoding="utf-8")
    return rid


def _strip_pin(run_dir):
    """Drop heldout pins from a run folder so pin-history does not match it. Bake-off keys stay."""
    for name in ("final.json", "prereg.json", "state.json"):
        path = Path(run_dir) / name
        if not path.is_file() or path.is_symlink():
            continue
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        r5 = obj.get("run5")
        if isinstance(r5, dict) and "heldout" in r5:
            r5 = dict(r5)
            r5.pop("heldout", None)
            obj["run5"] = r5
            path.write_text(json.dumps(obj), encoding="utf-8")


def test_the_pick_refuses_arm_runs_that_are_not_one_bake_off(tmp_path):
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    cfg_path = tmp_path / "c.json"
    cfg_path.write_text(json.dumps(cfg))
    sha = TR.rw.config_sha256(cfg_path)
    runs = tmp_path / "runs"
    for arm in "ABC":
        _fake_arm(runs, f"ok{arm}", arm, rep(), cfg, pin, cfg_sha=sha)
    good = "A=okA,B=okB,C=okC"
    recs, why = R5.read_arm_runs(TR, runs, good, cfg, sha)
    assert why is None and set(recs) == {"A", "B", "C"}
    _fake_arm(runs, "codeC", "C", rep(), cfg, pin, code=("b" * 40, "s"), cfg_sha=sha)
    _fake_arm(runs, "planC", "C", rep(), cfg, pin, cfg_sha=sha, mode="run5-planb")
    cases = {"A=okA,B=okB,C=codeC": "code version", "A=okA,B=okB,C=planC": "run5-arm", "A=okA,B=okB": "exactly once", "A=okA,B=okA,C=okC": "twice"}
    for spec, words in cases.items():
        recs, why = R5.read_arm_runs(TR, runs, spec, cfg, sha)
        assert recs is None and words in why, spec
    recs, why = R5.read_arm_runs(TR, runs, good, cfg, "f" * 64)
    assert recs is None and "another config" in why


def test_plan_b_runs_once_from_the_top_arm_and_the_pick_reads_its_single_retest(tmp_path):
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    cfg_path = tmp_path / "cfg-c2-r5-pick.json"
    cfg_path.write_text(json.dumps(cfg))
    sha = TR.rw.config_sha256(cfg_path)
    runs = tmp_path / "runs"
    top = rep(hard6_ba=0.83, lofo_ece=0.05)
    msha = R5.manifest_content_sha(data_dir)
    for arm, r in (("A", rep(hard6_ba=0.5, worst3_ba=0.5)), ("B", top), ("C", rep(hard6_ba=0.5, worst3_ba=0.5))):
        _fake_arm(runs, f"pb{arm}", arm, r, cfg, pin, cfg_sha=sha, manifest_sha=msha)
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", "A=pbA,B=pbB,C=pbC", run_id="c2-r5-pick")
    assert code == TR.EXIT_OK, err
    f = _final(d)
    assert f["run5"]["pick"]["outcome"] == "PLAN_B" and f["run5"]["pick"]["top"] == "B" and "PLAN B" in f["verdict"] and not list(tmp_path.glob("c2_heldout_read_*"))
    b = R5Backend(fmt="trace")
    code, dp, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "c2-r5-pick", run_id="c2-r5-planb")
    assert code == TR.EXIT_OK, err
    fp = _final(dp)
    spec = R5.arm_spec(cfg, "B")
    assert b.started_from == ["tinker://fake/pbB/state"] and len(b.steps) == cfg["run5"]["planb"]["steps"]
    assert all(s["lr"] == pytest.approx(spec["peak_lr"] * cfg["run5"]["planb"]["lr_mult"]) for s in b.steps)
    assert all(s["n"] <= cfg["run5"]["sft_batch"] + R5.planb_anchor_n(cfg) for s in b.steps)
    k8 = [c for c in b.sample_calls if c[1] == cfg["run5"]["planb"]["k"]]
    assert k8 and all(c[3] == cfg["run5"]["planb"]["temperature"] for c in k8) and fp["run5"]["pairs_kept"] > 0
    assert fp["run5"]["dev_gate"]["all_pass"] is True and (tmp_path / "c2_run5_planb_c2-r5-pick.json").exists()
    b2 = R5Backend(fmt="trace")
    code, _, err, _ = run_main(tmp_path, cfg, b2, "--mode", "run5-planb", "--pick-run", "c2-r5-pick", run_id="c2-r5-planb2")
    assert code == TR.EXIT_REFUSED and "ONE pass" in err and not b2.opened
    b3 = R5Backend(fmt="trace")
    code, dw, err, _ = run_main(tmp_path, cfg, b3, "--mode", "run5-pick", "--planb-run", "c2-r5-planb", run_id="c2-r5-final")
    assert code == TR.EXIT_OK, err
    fw = _final(dw)
    assert fw["run5"]["pick"]["outcome"] == "WINNER" and fw["run5"]["pick"]["winner_rec"]["source"] == "planb" and len(list(tmp_path.glob("c2_heldout_read_*"))) == 1


def test_plan_b_keeps_a_twin_pair_only_when_both_members_match_their_truths(tmp_path):
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    runs = tmp_path / "runs"
    cfg_path = tmp_path / "cfg-c2-r5-p.json"
    cfg_path.write_text(json.dumps(cfg))
    sha = TR.rw.config_sha256(cfg_path)
    msha = R5.manifest_content_sha(data_dir)
    for arm in "ABC":
        _fake_arm(runs, f"q{arm}", arm, rep(hard6_ba=0.83, lofo_ece=0.05) if arm == "A" else rep(hard6_ba=0.5, worst3_ba=0.5), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    code, _, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", "A=qA,B=qB,C=qC", run_id="c2-r5-p")
    assert code == TR.EXIT_OK, err
    b = R5Backend(fmt="bare", skill_of={"LEAK": 1.0, "CLEAN": 0.0, "UNCLEAR": 1.0})      # every CLEAN twin answered wrong
    code, dp, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "c2-r5-p", run_id="c2-r5-pb")
    assert code == TR.EXIT_OK, err
    fp = _final(dp)
    assert fp["run5"]["pairs_kept"] == 0 and b.steps == [] and "STOP" in fp["verdict"]


def test_plan_b_refuses_a_pick_that_did_not_end_in_plan_b(tmp_path):
    make_data(tmp_path)
    runs = tmp_path / "runs"
    d = runs / "stoppick"
    d.mkdir(parents=True)
    (d / "final.json").write_text(json.dumps({"exit_code": 0, "mode": "run5-pick", "free_tier": True, "run5": {"pick": {"outcome": "STOP", "top_rec": {"state": "s", "spec": {}}}}}))
    (d / "prereg.json").write_text("{}")
    rec, why = R5.read_pick_run(TR, runs, "stoppick")
    assert rec is None and "PLAN_B" in why


# ----------------------------------------------------------------------------------------------------- message safety (the c2 guard, applied to c2_run5.py)

R5_MSG_SAFE_CALLS = {       # c2_train's own message builders (allowlisted in test_tinker_gym_c2's _C2_SAFE_CALLS with the same reasons) and run 5's, each checked here
    "_audit_item_problem": "c2_train's: returns fixed words and its own literal key names",
    "_replay_item_problem": "c2_train's: returns fixed words and its own literal key names",
    "heldout5_problem": "returns fixed words and an exception class name (its pair below)",
    "item_contract_problem": "returns fixed words, `:d` line numbers and trace_fields' fixed words (its pairs below)",
    "arm_run_problem": "returns fixed words only",
}
R5_MSG_PAIRS = {
    ("heldout5_problem", "type(exc).__name__"): "an exception class name: a Python identifier",
    ("item_contract_problem", "exc"): "trace_fields' ValueError: each of its four texts is fixed words",
    ("item_contract_problem", "split"): "the split name: load_data5, its only caller, passes the literal 'train' or 'dev'",
    ("arg_problems", "flag"): "a flag name from the loop's own literal tuple",
    ("read_arm_runs", "what"): "a fixed phrase from the loop's own literal tuple",
    ("arm_spec", "*"): "returns the arm's spec, not a message (the method is checked to be logprobs or votes the line after)",
    ("prompt_text", "*"): "returns the model's prompt, not a message",
    ("verdict_text", "v"): "a verdict a run body recorded: every value stored under a `verdict` key is checked as a message by this test",
}


def _verdicts_as_sinks(src: str) -> str:
    """The source with, at the end of each function, `status = V` added for every value V stored under a `verdict` key (`x.update(..., verdict=V)`,
    `x["verdict"] = V`): the shared guard checks an assignment to a target named `status` as a message sink."""
    import ast
    tree = ast.parse(src)
    for fn in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
        vals = []
        for node in ast.walk(fn):
            if isinstance(node, ast.keyword) and node.arg == "verdict":
                vals.append(node.value)
            elif isinstance(node, ast.Assign):
                vals += [node.value for t in node.targets if isinstance(t, ast.Subscript) and isinstance(t.slice, ast.Constant) and t.slice.value == "verdict"]
        fn.body.extend(ast.Assign(targets=[ast.Name(id="status", ctx=ast.Store())], value=v) for v in vals)
    ast.fix_missing_locations(tree)
    return ast.unparse(tree)


def test_every_message_of_c2_run5_is_escaped_or_allowlisted_with_a_reason():
    """The shared message guard over c2_run5.py (a mutant's own source when one is applied): every value that reaches a refusal, a raise or a returned
    message is escaped (`_n`, `_exc_text`), a number, fixed words, or a pair above with its reason; and no allowlist entry is stale."""
    import ast
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import _message_guard as mg
    src = getattr(R5, "__mutant_source__", None) or (GYM / "c2_run5.py").read_text(encoding="utf-8")
    names = {"exc", "exc2", "err", "e", "ex", "error"} | {h.name for h in ast.walk(ast.parse(src)) if isinstance(h, ast.ExceptHandler) and h.name}
    allow = {"pairs": R5_MSG_PAIRS, "safe_calls": R5_MSG_SAFE_CALLS, "escapers": {"_n", "_exc_text"}, "guards": {"_safe_line", "scrub", "_ascii"},
             "exc_names": names, "sink_calls": {}}
    used: set = set()
    assert mg.unescaped_interpolations(_verdicts_as_sinks(src), allow, used) == []
    assert mg.stale_entries(allow, used) == []


# ----------------------------------------------------------------------------------------------------- the mutants (the 100x method: one per property, named killers)

def _mutant(file, old, new):
    path = GYM / f"{file}.py"
    src = path.read_text(encoding="utf-8")
    assert src.count(old) == 1, (file, old)
    mod = types.ModuleType(f"_mut_run5_{file}_{abs(hash(old))}")
    mod.__file__ = str(path)
    sys.modules[mod.__name__] = mod
    mod.__mutant_source__ = src.replace(old, new, 1)
    exec(compile(mod.__mutant_source__, str(path), "exec"), mod.__dict__)
    return mod


def _apply(monkeypatch, file, old, new):
    me = sys.modules[__name__]
    if file == "c2_config":
        text = (GYM / "c2_config.json").read_text(encoding="utf-8")
        assert text.count(old) == 1, old
        monkeypatch.setattr(me, "CFG", json.loads(text.replace(old, new, 1)))
    elif file == "c2_run5":
        mut = _mutant(file, old, new)
        monkeypatch.setattr(me, "R5", mut)
        monkeypatch.setattr(TR, "r5", mut)
        monkeypatch.setattr(TR, "RUN5_MODES", mut.RUN5_MODES)
    else:
        mut = _mutant(file, old, new)
        mut.r5 = R5
        monkeypatch.setattr(me, "TR", mut)
    return me


def _kill(me, killers, tmp_path):
    for k in killers:
        fn = getattr(me, k[0])
        args = list(k[1:])
        try:
            if "tmp_path" in fn.__code__.co_varnames[:fn.__code__.co_argcount]:
                sub = tmp_path / f"k{abs(hash(k)) % 10 ** 8}"
                sub.mkdir()
                fn(*args, sub) if args else fn(sub)
            else:
                fn(*args)
        except BaseException as exc:                                    # noqa: BLE001 - a failing test, or the mutant breaking the call, is a kill
            if isinstance(exc, KeyboardInterrupt):
                raise
            return k[0]
    return None


K_WSD = [("test_the_wsd_schedule_warms_up_over_ten_percent_holds_the_peak_and_cools_over_fifteen_percent_to_a_tenth",)]
K_ARMS = [("test_the_committed_arms_are_the_rulings",)]
K_TRACE = [("test_the_trace_is_derived_from_meta_scope_and_the_truth",)]
K_PARSE = [("test_the_parser_takes_only_the_formats_own_answers",)]
K_CONTRACT = [("test_the_data_contract_refuses_each_broken_twin_link_and_a_missing_scope",)]
K_PACK = [("test_twins_always_land_in_the_same_micro_batch_and_every_unit_comes_once_an_epoch",)]
K_ARMRUN = [("test_the_arm_run_trains_the_packed_batches_at_the_wsd_rates_with_c1_replay_beside_each_step",)]
K_VOTE = [("test_votes_are_smoothed_shares_and_an_exact_tie_abstains",)]
K_FIT = [("test_the_temperature_fit_takes_the_least_nll_and_the_dev_lofo_uses_the_other_families_temperature",)]
K_SCORE12 = [("test_arm_a_scores_are_the_summed_verdict_logprobs_and_votes_are_k_answers_at_the_calibration_temperature",)]
K_REPORT = [("test_the_dev_report_measures_hard6_worst3_and_the_lowest_family_on_the_leak_families_only",)]
K_S = [("test_the_score_is_the_rulings_weighted_sum",)]
K_TIE = [("test_the_winner_is_the_best_score_and_near_ties_go_to_the_lower_brier_then_the_simpler_arm",)]
K_ONLYPASS = [("test_only_an_arm_that_clears_the_gate_can_win",)]
K_PLANB = [("test_plan_b_runs_only_when_the_top_arm_clears_json_call1_and_abstention_and_misses_hard6_or_worst3_by_at_most_four_points",)]
K_HELD = [("test_the_held_out_gates_are_the_unchanged_ones_and_valid_json",)]
K_ANCHOR = [("test_the_plan_b_anchor_is_at_least_a_tenth_of_each_step",)]
K_FLAGS = [("test_every_run5_mode_refuses_paid_and_a_dry_run",)]
K_SEAL = [("test_an_unsealed_or_changed_or_writable_held_out_file_refuses_every_run5_run",)]
K_DATA = [("test_data_without_the_contract_or_without_dev_hard6_is_refused",)]
K_C1DEV = [("test_the_c1_dev_slice_must_lie_apart_from_c1s_held_out_call1_slice",)]
K_ARMC = [("test_a_config_asking_for_another_rank_or_other_modules_is_refused_before_anything_opens",)]
K_E2E = [("test_an_arm_run_trains_scores_dev_and_c1_dev_only_and_never_parses_the_held_out_file",)]
K_PICK = [("test_the_pick_reads_the_three_arm_runs_takes_the_winner_and_reads_heldout_run5_once",)]
K_STOP = [("test_the_pick_stops_with_heldout_run5_unspent_when_no_arm_clears_the_gate",)]
K_BASIS = [("test_the_pick_refuses_arm_runs_that_are_not_one_bake_off",)]
K_PLANBRUN = [("test_plan_b_runs_once_from_the_top_arm_and_the_pick_reads_its_single_retest",)]
K_PLANBKEEP = [("test_plan_b_keeps_a_twin_pair_only_when_both_members_match_their_truths",)]
K_PLANBFROM = [("test_plan_b_refuses_a_pick_that_did_not_end_in_plan_b",)]
K_RULING = [("test_the_committed_run5_numbers_are_the_rulings",)]
K_CAPS = [("test_a_run5_mode_takes_its_caps_from_run5_caps_usd",)]
K_MSG = [("test_every_message_of_c2_run5_is_escaped_or_allowlisted_with_a_reason",)]


def _gate(part):
    return [("test_each_dev_gate_part_passes_at_its_threshold_and_fails_just_past_it", part)]


MUT5 = {
    # item 8: WSD
    "W1_warmup_from_step_one": ("c2_run5", "return peak * (step + 1) / w", "return peak * step / w", K_WSD),
    "W2_cooldown_rounded_up": ("c2_run5", "w, c = _ceil(warmup_frac, total), _ceil(cooldown_frac, total)", "w, c = _ceil(warmup_frac, total), int(cooldown_frac * total)", K_WSD),
    "W3_cooldown_ends_at_floor": ("c2_run5", "0.5 * (1.0 + math.cos(math.pi * u))", "0.5 * (1.0 + math.cos(math.pi * u * 0.5))", K_WSD),
    "W4_arm_uses_wsd": ("c2_run5", "saved = train_sft(TR, ctx, trainer, batches, schedule(cfg, spec),", "saved = train_sft(TR, ctx, trainer, batches, [spec[\"peak_lr\"]] * spec[\"steps\"],", K_ARMRUN),
    # items 9-11: the arms
    "A1_rank_change_refused": ("c2_run5", 'if any(r5["arms"][a]["rank_mult"] != 1 for a in ARMS):', "if False:", K_ARMC),
    "A2_arm_a_logits": ("c2_run5", 'method = r5["calibration"]["arm_a_method"] if a["format"] == "bare" else "votes"', 'method = "votes"', K_ARMS),
    "A3_module_change_refused": ("c2_run5", 'if any(r5["arms"][a]["all_linear"] is not False for a in ARMS):', "if False:", K_ARMC),
    "A4_arm_steps": ("c2_run5", 'batches = [[(it, sft_target5(it, spec["format"], cfg)) for it in b] for b in twin_batches(ctx.train, r5["sft_batch"], spec["steps"], r5["seed"])]',
                     'batches = [[(it, sft_target5(it, spec["format"], cfg)) for it in b] for b in twin_batches(ctx.train, r5["sft_batch"], spec["steps"] - 1, r5["seed"])]', K_ARMRUN),
    "A5_replay_beside": ("c2_run5", "rep = TR.replay_batch(ctx, 1000 + i, replay_per_step) if replay_per_step else []", "rep = []", K_E2E),
    # the targets and the parser
    "T1_off_from_truth": ("c2_run5", 'OFF_OF = {"LEAK": ">0", "CLEAN": "<=0", "UNCLEAR": "?"}', 'OFF_OF = {"LEAK": "<=0", "CLEAN": ">0", "UNCLEAR": "?"}', K_TRACE),
    "T2_miss_default": ("c2_run5", 'miss = meta.get("miss", truth == "UNCLEAR")', 'miss = meta.get("miss", False)', K_TRACE),
    "T3_decidable_never_misses": ("c2_run5", 'if miss and truth != "UNCLEAR":', "if False:", K_TRACE),
    "P1_exact_keys": ("c2_run5", "if not isinstance(obj, dict) or sorted(obj) != sorted(KEYS[fmt]):", "if not isinstance(obj, dict) or not set(obj) >= set(KEYS[fmt]):", K_PARSE),
    "P2_probability_range": ("c2_run5", "if not (_num(p) and 0.0 <= p <= 1.0):", "if not (_num(p) and 0.0 <= p):", K_PARSE),
    "P3_no_duplicate_key": ("c2_run5", "obj = json.loads(text.strip(), object_pairs_hook=_no_dup)", "obj = json.loads(text.strip())", K_PARSE),
    # the data contract and the seal
    "D1_twin_same_scope": ("c2_run5", 'if trace_fields(other)["scope"] != f["scope"]:', "if False:", K_CONTRACT),
    "D2_contract_enforced": ("c2_run5", "        why = item_contract_problem(out[name], name)\n", "        why = None\n", K_DATA),
    "D3_hard6_in_dev": ("c2_run5", 'if set(hard) - fams["dev"]:', "if False:", K_DATA),
    "D4_hash_pin": ("c2_run5", "    if got != sha:\n", "    if False:\n", K_SEAL),
    "D5_read_only": ("c2_run5", "if p.stat().st_mode & 0o077:", "if False:", K_SEAL),
    "D6_pin_required": ("c2_run5", 'if not (h["file"] and isinstance(sha, str) and len(sha) == 64', 'if h["file"] == 1 and not (h["file"] and isinstance(sha, str) and len(sha) == 64', K_SEAL),
    "D7_heldout_never_parsed_by_an_arm": ("c2_run5", '"replay": parsed["replay.jsonl"], "c1_dev": parsed[cfg["run5"]["c1_dev_file"]], "heldout": []}',
                                          '"replay": parsed["replay.jsonl"], "c1_dev": parsed[cfg["run5"]["c1_dev_file"]], "heldout": _jsonl_bytes(heldout5_path(data_dir, cfg).read_bytes())}', K_E2E),
    "D8_c1dev_apart_from_b": ("c2_run5", 'if b_ids & {i["id"] for i in data["c1_dev"]}:', "if False:", K_C1DEV),
    # item 5: twin co-packing
    "K1_pairs_are_units": ("c2_run5", 'if tw is not None and tw != it["id"] and tw in by_id and tw not in seen:', "if False:", K_PACK),
    # item 12: the calibration
    "C1_vote_smoothing": ("c2_run5", "return [math.log((c + alpha) / (k + 3 * alpha) + eps) for c in counts]", "return [math.log(c / k + eps) for c in counts]", K_VOTE),
    "C2_tie_abstains": ("c2_run5", 'TIE_ORDER = ("UNCLEAR", "LEAK", "CLEAN")', 'TIE_ORDER = ("LEAK", "CLEAN", "UNCLEAR")', K_VOTE),
    "C3_least_nll": ("c2_run5", "return min(grid, key=lambda t: (nll(rows, t), abs(math.log(t))))", "return min(grid, key=lambda t: (-nll(rows, t), abs(math.log(t))))", K_FIT),
    "C4_out_of_fold": ("c2_run5", 'tf = fit_t([r for r in rows if r["family"] != f], grid)', "tf = fit_t(rows, grid)", K_FIT),
    "C5_logprob_sum": ("c2_run5", "scores = [math.fsum(f.result()) for f in lps]", "scores = [f.result()[0] for f in lps]", K_SCORE12),
    "C6_vote_temperature": ("c2_run5", 'pending.append((it, sampler.submit(pr, cal["k"], t["max_tokens"], cal["temperature"], item=it, **kw), None))',
                            'pending.append((it, sampler.submit(pr, cal["k"], t["max_tokens"], 0.0, item=it, **kw), None))', K_SCORE12),
    "C7_lofo_metrics_out_of_fold": ("c2_run5", 'rows = [calibrated_row(TR, r, fit["oof"][r["id"]], items[r["id"]], rcfg) for r in raw_rows]',
                                    'rows = [calibrated_row(TR, r, softmax(r["scores"], fit["t_lofo"]), items[r["id"]], rcfg) for r in raw_rows]', K_REPORT),
    "C8_frozen_t_on_heldout": ("c2_run5", 'rows = [calibrated_row(TR, r, softmax(r["scores"], w["t_lofo"]), items[r["id"]], ctx.rcfg) for r in raw]',
                               'rows = [calibrated_row(TR, r, softmax(r["scores"], 1.0), items[r["id"]], ctx.rcfg) for r in raw]', K_PICK),
    # item 13: the gate (one mutant per part)
    "G1_valid_json": ("c2_run5", '"valid_json": {"pass": ge(rep.get("valid_json"), g["valid_json_min"])', '"valid_json": {"pass": ge(rep.get("valid_json"), g["valid_json_min"] + 1e-9)', _gate("valid_json")),
    "G2_call1_margin": ("c2_run5", 'return _add(cfg["gates"]["call1_heldout_ba_min"], cfg["run5"]["gates"]["call1_margin"])', 'return cfg["gates"]["call1_heldout_ba_min"]', _gate("call1")),
    "G3_dev_ba": ("c2_run5", '"dev_ba": {"pass": ge(rep.get("dev_ba"), g["dev_ba_min"])', '"dev_ba": {"pass": ge(rep.get("dev_ba"), g["dev_ba_min"] - 0.01)', _gate("dev_ba")),
    "G4_hard6": ("c2_run5", '"hard6_ba": {"pass": ge(rep.get("hard6_ba"), g["hard6_ba_min"])', '"hard6_ba": {"pass": ge(rep.get("hard6_ba"), g["hard6_ba_min"] - 0.01)', _gate("hard6_ba")),
    "G5_worst3": ("c2_run5", '"worst3_ba": {"pass": ge(rep.get("worst3_ba"), g["worst3_ba_min"])', '"worst3_ba": {"pass": ge(rep.get("worst3_ba"), g["worst3_ba_min"] - 0.01)', _gate("worst3_ba")),
    "G6_min_family": ("c2_run5", '"min_family_ba": {"pass": ge(rep.get("min_family_ba"), g["min_family_ba_min"])', '"min_family_ba": {"pass": ge(rep.get("min_family_ba"), g["min_family_ba_min"] - 0.01)', _gate("min_family_ba")),
    "G7_recall_gap": ("c2_run5", 'abs(rl - rc) <= g["recall_gap_max"]', 'abs(rl - rc) <= g["recall_gap_max"] + 0.01', [("test_the_recall_balance_needs_both_recalls_and_a_gap_of_at_most_seven_points",)]),
    "G8_recall_each": ("c2_run5", 'rl >= g["recall_each_min"] and rc >= g["recall_each_min"]', 'rl >= g["recall_each_min"]', [("test_the_recall_balance_needs_both_recalls_and_a_gap_of_at_most_seven_points",)]),
    "G9_dev_abstain": ("c2_run5", '"dev_abstain": {"pass": ge(rep.get("dev_abstain"), g["dev_abstain_min"])', '"dev_abstain": {"pass": ge(rep.get("dev_abstain"), g["dev_abstain_min"] - 0.01)', _gate("dev_abstain")),
    "G10_lofo_ece": ("c2_run5", 'rep["lofo_ece"] <= g["lofo_ece_max"]', 'rep["lofo_ece"] <= g["lofo_ece_max"] + 0.001', _gate("lofo_ece")),
    "G11_lofo_brier_strict": ("c2_run5", 'rep["lofo_brier"] < g["lofo_brier_below"]', 'rep["lofo_brier"] <= g["lofo_brier_below"]', _gate("lofo_brier")),
    # the Dev report
    "R1_hard6_subset": ("c2_run5", 'mh = TR.eval_metrics([r for r in rows if r["family"] in hard], below)', "mh = TR.eval_metrics(rows, below)", K_REPORT),
    "R2_worst3_lowest": ("c2_run5", "low = sorted(fam.values())[:k]", "low = sorted(fam.values())[-k:]", K_REPORT),
    # item 14
    "S1_weights": ("c2_run5", 'w["w_worst3"] * w3', 'w["w_worst3"] * h', K_S),
    "S2_tie_window": ("c2_run5", 'near = [a for a, s in scored.items() if top - s <= cfg["run5"]["score"]["tie_within"] + 1e-12]', "near = [a for a, s in scored.items() if s == top]", K_TIE),
    "S3_simpler_arm": ("c2_run5", "math.inf, ARM_ORDER[a]))", "math.inf, -ARM_ORDER[a]))", K_TIE),
    "S4_only_passing_win": ("c2_run5", 'return {"outcome": "WINNER", "winner": best_arm(passing, cfg)', 'return {"outcome": "WINNER", "winner": best_arm(reps, cfg)', K_ONLYPASS),
    # item 15
    "B1_three_must_pass": ("c2_run5", 'if not (G["valid_json"]["pass"] and G["call1"]["pass"] and G["dev_abstain"]["pass"]):', 'if not (G["valid_json"]["pass"] and G["call1"]["pass"]):', K_PLANB),
    "B2_margin": ("c2_run5", "lo - v <= m + 1e-12 for v, lo in missed", "lo - v <= 2 * m + 1e-12 for v, lo in missed", K_PLANB),
    "B3_needs_a_hard6_or_worst3_miss": ("c2_run5", "return bool(missed) and all(", "return all(", K_PLANB),
    "B4_no_read_without_a_winner": ("c2_run5", '    out["reads_heldout"] = out["outcome"] == "WINNER"\n    return out\n\n\ndef pick_from_planb',
                                    '    out["reads_heldout"] = out["outcome"] in ("WINNER", "STOP")\n    return out\n\n\ndef pick_from_planb', K_STOP),
    "B5_planb_once": ("c2_run5", "if os.path.lexists(planb_record_path(root, args.pick_run)):", "if False:", K_PLANBRUN),
    "B6_planb_only_after_plan_b": ("c2_run5", 'if pk.get("outcome") != "PLAN_B" or not', 'if pk.get("outcome") not in ("PLAN_B", "STOP") or not', K_PLANBFROM),
    "B7_both_twins_match": ("c2_run5", "if all(g is not None for g in got):", "if any(g is not None for g in got):", K_PLANBKEEP),
    "B8_anchor_share": ("c2_run5", "return int((s * b / (1 - s)).to_integral_value(rounding=ROUND_CEILING))", "return int((s * b).to_integral_value(rounding=ROUND_CEILING))", K_ANCHOR),
    "B9_planb_lr": ("c2_run5", 'lr = spec["peak_lr"] * pb["lr_mult"]', 'lr = spec["peak_lr"]', K_PLANBRUN),
    "B10_planb_steps": ("c2_run5", 'r5["sft_batch"], pb["steps"], f"planb/{r5[\'seed\']}")', 'r5["sft_batch"], pb["steps"] + 1, f"planb/{r5[\'seed\']}")', K_PLANBRUN),
    # item 16 and the pick's records
    "H1_valid_json_gate": ("c2_run5", 'vmin = cfg["pilot"]["valid_json_min"]', "vmin = 0.0", K_HELD),
    "H2_heldout_once": ("c2_run5", 'if pick["reads_heldout"] and os.path.lexists(TR.heldout_read_path(root, cfg["run5"]["heldout"]["sha256"])):', "if False:", K_PICK),
    "H3_same_basis": ("c2_run5", "if basis[0][key] in (None, (None, None)) or any(b[key] != basis[0][key] for b in basis):", "if basis[0][key] in (None, (None, None)):", K_BASIS),
    "H4_same_config_as_pick": ("c2_run5", 'if basis[0]["config_sha256"] != config_sha:', "if False:", K_BASIS),
    "H5_arm_runs_are_arm_runs": ("c2_run5", 'or final.get("mode") != "run5-arm" or', 'or final.get("mode") not in RUN5_MODES or', K_BASIS),
    # item 6-7 of the ticket: free tier only, prereg, the estimate, the caps
    "F1_paid_refused": ("c2_run5", '    if args.paid:\n        out.append("the run-5 modes are free-tier only', '    if False:\n        out.append("the run-5 modes are free-tier only', K_FLAGS),
    "F2_dry_refused": ("c2_run5", '    if not getattr(args, "free_tier", False):\n        out.append("the run-5 modes are --free-tier runs', '    if False:\n        out.append("the run-5 modes are --free-tier runs', K_FLAGS),
    "F3_estimate_per_arm": ("c2_run5", "        for a in ARMS:\n            s = arm_spec(cfg, a)", "        for a in ARMS[:1]:\n            s = arm_spec(cfg, a)", K_E2E),
    "F4_prereg_run5": ("c2_train", '**({"run5": r5.prereg_block(cfg, args)} if getattr(args, "mode", "run4") in RUN5_MODES else {})', "**({})", K_E2E),
    "F5_run5_caps": ("c2_train", "        out = r5.run5_cfg(cfg)\n        check_config(out)\n", "        out = cfg\n        check_config(out)\n", K_CAPS),
    # message safety
    "M1_exception_text_unescaped": ("c2_run5", 'with this codec (" + TR._exc_text(exc, 160) + ")', 'with this codec (" + str(exc) + ")', K_MSG),
    "M3_verdict_arm_unescaped": ("c2_run5", "{TR._n(w['source'])}) read ONCE", "{w['source']}) read ONCE", K_MSG),
    "M2_run_id_unescaped": ("c2_run5", 'return None, f"--arm-runs: run {TR._n(rid)}: {why}"', 'return None, f"--arm-runs: run {rid}: {why}"', K_MSG),
    # the committed numbers
    "N1_gate_values": ("c2_config", '"hard6_ba_min": 0.86', '"hard6_ba_min": 0.85', K_RULING),
    "N2_arm_c_steps": ("c2_config", '"steps": 310', '"steps": 300', K_ARMS),
    "N4_arm_c_rank": ("c2_config", '"rank_mult": 1,\n        "all_linear": false,\n        "steps": 310', '"rank_mult": 2,\n        "all_linear": false,\n        "steps": 310', K_ARMS),
    "N3_score_weights": ("c2_config", '"w_worst3": 0.35', '"w_worst3": 0.3', K_RULING),
    "X1_arm_trains_on_dev": ("c2_run5", 'twin_batches(ctx.train, r5["sft_batch"], spec["steps"], r5["seed"])',
                             'twin_batches(ctx.train + ctx.dev, r5["sft_batch"], spec["steps"], r5["seed"])',
                             [("test_an_arm_trains_on_the_train_set_only",)]),
    "X2_planb_samples_dev": ("c2_run5", "pairs = [u for u in units_of(ctx.train) if len(u) == 2]",
                             "pairs = [u for u in units_of(ctx.dev) if len(u) == 2]",
                             [("test_plan_b_samples_its_pairs_from_train_not_dev",)]),
    "X16_retest_always_wins": ("c2_run5", '{"outcome": "WINNER" if gate["all_pass"] else "STOP", "gates": {"planb": gate}, "planb_run": rec["run_id"]}',
                               '{"outcome": "WINNER", "gates": {"planb": gate}, "planb_run": rec["run_id"]}',
                               [("test_the_planb_retest_stops_when_the_dev_gate_fails",)]),
    "X3_planb_config_hash": ("c2_run5",
                             "        if rec[\"config_sha256\"] != sha:\n            return \"--pick-run: the pick was made with another config than this run's\", None",
                             "        if False:\n            return \"--pick-run: the pick was made with another config than this run's\", None",
                             [("test_plan_b_refuses_a_pick_from_another_config",)]),
    "X4_retest_config_hash": ("c2_run5",
                              "        if rec[\"config_sha256\"] != sha:\n            return \"--planb-run: the plan-B run was made with another config than this run's\", None",
                              "        if False:\n            return \"--planb-run: the plan-B run was made with another config than this run's\", None",
                              [("test_the_retest_pick_refuses_a_planb_run_from_another_config",)]),
    "X5_heldout_family": ("c2_run5",
                          'if {i["family"] for i in items} & {i["family"] for name in ("train", "dev") for i in data[name]}:\n        raise ValueError("a heldout_run5 family is a train or dev family")',
                          'if False:\n        raise ValueError("a heldout_run5 family is a train or dev family")',
                          [("test_heldout_refuses_a_family_shared_with_train_or_dev",)]),
    "X6_heldout_id": ("c2_run5",
                      'if len({i["id"] for i in items}) != len(items) or seen & {i["id"] for i in items}:\n        raise ValueError("a heldout_run5 id is repeated or is a train/dev id")',
                      'if False:\n        raise ValueError("a heldout_run5 id is repeated or is a train/dev id")',
                      [("test_heldout_refuses_an_id_shared_with_train_or_dev",)]),
    "X13_heldout_split": ("c2_run5",
                          'if item["split"] != "heldout":\n            raise ValueError(f"heldout_run5 item {n:d} is not a held-out item")',
                          'if False:\n            raise ValueError(f"heldout_run5 item {n:d} is not a held-out item")',
                          [("test_heldout_refuses_an_item_that_is_not_split_heldout",)]),
    "X12_heldout_sha_recheck": ("c2_run5",
                                "    why = heldout5_problem(Path(data_dir), cfg)\n    if why:\n        raise ValueError(why)\n    items = TR.tasks().load_jsonl(heldout5_path(Path(data_dir), cfg))",
                                "    why = None\n    if why:\n        raise ValueError(why)\n    items = TR.tasks().load_jsonl(heldout5_path(Path(data_dir), cfg))",
                                [("test_heldout_sha_is_checked_again_right_before_the_load",)]),
    "X7_train_dev_families": ("c2_run5", 'if fams["train"] & fams["dev"]:', "if False:",
                             [("test_train_and_dev_cannot_share_a_family",)]),
    "X15_c1dev_call1": ("c2_run5", 'if any(i.get("split") != "eval" or i.get("call") != 1 for i in out["c1_dev"]):', "if False:",
                        [("test_c1_dev_items_must_be_eval_call1",)]),
    "X8_estimate_fits": ("c2_run5", 'out["fits"] = {"run5": total <= caps["stage1_sft"], "total": total + caps["unmetered_reserve"] <= caps["total"]}',
                         'out["fits"] = {"run5": True, "total": True}',
                         [("test_the_shadow_estimate_does_not_claim_a_fit_over_the_cap",)]),
    "X9_vote_charge_before_call": ("c2_run5", 'meter.charge(call, prefill=len(pr) * cal["k"], sample=cal["k"] * t["max_tokens"], reserve_usd=reserve)',
                                   "None", [("test_vote_scoring_charges_the_meter_before_the_client_call",)]),
    "X10_step_charge_before_call": ("c2_run5", 'meter.charge(name + "_step", train=toks, reserve_usd=reserve)',
                                    "None", [("test_a_training_step_is_charged_before_the_client_call",)]),
    "X14_planb_charge_before_call": ("c2_run5", 'meter.charge("run5_planb_sample", prefill=len(pr) * pb["k"], sample=pb["k"] * t["max_tokens"], reserve_usd=reserve)',
                                     "None", [("test_plan_b_sampling_charges_the_meter_before_the_client_call",)]),
    "X17_shared_data_manifest": ("c2_run5",
                                 '("config_sha256", "config hash"), ("code", "code version"), ("data", "data manifest"), ("c1_checkpoint", "C1 checkpoint"), ("heldout", "heldout_run5 pin")',
                                 '("config_sha256", "config hash"), ("code", "code version"), ("c1_checkpoint", "C1 checkpoint"), ("heldout", "heldout_run5 pin")',
                                 [("test_arm_runs_must_share_one_data_manifest",)]),
    "R2_typed_id": ("c2_run5", "        if not isinstance(recorded, str) or recorded != rid:", "        if False:",
                    [("test_typed_arm_run_id_case_and_symlinked_alias_are_refused",)]),
    "R2_symlink_alias": ("c2_run5", "        if candidate.is_symlink() or os.path.dirname(os.path.realpath(candidate)) != os.path.realpath(root):", "        if False:",
                         [("test_typed_arm_run_id_case_and_symlinked_alias_are_refused",)]),
    "R2_arm_done_id": ("c2_run5", '    if not isinstance(done, dict) or done.get("run_id") != run_id:', "    if False:",
                       [("test_pick_refuses_an_arm_run_absent_from_the_completed_arm_record",)]),
    "R2_arm_not_recorded": ("c2_run5",
                            '        raise RuntimeError("another run of this arm showed its Dev results first: this run\'s Dev results were discarded unseen") from None',
                            "        return",
                            [("test_pick_refuses_an_arm_run_absent_from_the_completed_arm_record",)]),
    "R2_manifest_sha": ("c2_run5", "    if manifest_sha is None:", "    if False:",
                        [("test_missing_or_symlinked_manifest_refuses_arm_pick_and_planb",)]),
    "R2_pick_scan": ("c2_run5",
                     "    if pick_hist:",
                     "    if False:",
                     [("test_deleting_one_shot_records_does_not_reopen_pick_or_plan_b",)]),
    "R2_planb_scan": ("c2_run5",
                      "        if planb_hist:",
                      "        if False:",
                      [("test_deleting_one_shot_records_does_not_reopen_pick_or_plan_b",)]),
    "R2_manifest_shas": ("c2_run5", "    if len(shas) > 1:", "    if False:",
                         [("test_arm_runs_with_different_manifest_shas_are_refused",)]),
    "R3_content_sha": ("c2_run5",
                       '    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")',
                       '    canonical = text.encode("utf-8")',
                       [("test_one_decision_chain_per_heldout_pin",)]),
    "R3_manifest_once": ("c2_run5", "    if key in _MANIFEST_ONCE:", "    if False and key in _MANIFEST_ONCE:",
                         [("test_one_decision_chain_per_heldout_pin",)]),
    "R3_history_closed": ("c2_run5", 'def _history_unreadable() -> str:\n    return "the history cannot be read"', 'def _history_unreadable() -> str:\n    return None',
                          [("test_history_scan_fails_closed_when_it_cannot_be_read",)]),
    "R3_dev_seen_first": ("c2_run5", "        _record_dev_shown(TR, ctx, spec)", "        None",
                          [("test_dev_seen_record_is_written_before_dev_rows",)]),
    "R3_recorded_id": ("c2_run5",
                       "        if ids and (len(set(ids)) != 1 or any(i != canonical for i in ids)):",
                       "        if False:",
                       [("test_recorded_run_id_refuses_when_ids_disagree_with_the_folder",)]),
    "R3_pin_gate": ("c2_run5", "    if pin_gate:", "    if False:",
                    [("test_one_decision_chain_per_heldout_pin",)]),
    "R3_pin_planb": ("c2_run5", "        if pin_planb:", "        if False:",
                     [("test_one_decision_chain_per_heldout_pin",)]),
    "R4_empty_heldout": ("c2_run5", 'raise ValueError("heldout_run5 has no items")', "return items",
                         [("test_empty_heldout_is_refused",)]),
    "R4_arm_respell": ("c2_run5", "if pin and os.path.lexists(arm_done_path(root, pin, args.arm)):",
                       "if False and pin and os.path.lexists(arm_done_path(root, pin, args.arm)):",
                       [("test_arm_rerun_under_respelled_config_is_refused",)]),
    "R4_arm_after_stop": ("c2_run5", 'return "an arm does not run after a decision on this held-out pin"', "return None",
                          [("test_arm_after_stop_is_refused",)]),
    "R4_symlink_history": ("c2_run5", "if history_link:", "if False:",
                           [("test_symlinked_history_folder_is_refused",)]),
    "R4_missing_root": ("c2_run5", "        if not os.path.lexists(root):",
                        "        if False and not os.path.lexists(root):",
                        [("test_a_missing_runs_folder_is_an_empty_history",)]),
    "R4_first_pick_tie": ("c2_run5", 'if not (isinstance(rec, dict) and rec.get("run_id") == named):', "if False:",
                          [("test_planb_and_retest_must_name_the_pins_first_pick",)]),
    "R4_history_pin": ("c2_run5", "if got_pin == pin and _history_pin_blocks(kind, got_kind, entry):", "if False:",
                       [("test_history_matches_heldout_pin_after_pin_records_are_deleted",)]),
    "R4_canon_config": ("c2_run5", 'if agreement == "differ":', "if False:",
                        [("test_pick_refuses_arms_that_recorded_different_canonical_configs",)]),
    "R5_single_read": ("c2_run5", "parsed = {name: _jsonl_bytes(raw_of[name]) for name in names}",
                       "parsed = {name: T.load_jsonl(data_dir / name) for name in names}",
                       [("test_load_data5_parses_the_bytes_that_were_hashed",)]),
    "R5_arm_history": ("c2_run5", 'return _history_pin_problem(root, pin, "arm")', "return None",
                       [("test_arm_history_blocks_after_pin_records_are_deleted",)]),
    "R5_planb_arms_done": ("c2_run5",
                           'why = _arms_match_done(TR, root, pin, arm_sha, _pick_arm_runs(rec), rec.get("data_manifest_sha256"))',
                           "why = None",
                           [("test_plan_b_refuses_arms_absent_from_the_completed_arm_record",)]),
    "R5_planb_pin_hist": ("c2_run5", 'pin_hist = _history_pin_problem(root, pin, "planb")', "pin_hist = None",
                          [("test_plan_b_history_pin_blocks_a_stop_the_bakeoff_scan_misses",)]),
    "R5_arm_folder": ("c2_run5", "prior = _prior_arm_run_problem(root, pin, args.arm)", "prior = None",
                      [("test_deleting_the_beside_arm_record_does_not_reopen_the_arm",)]),
    "R5_dev_marker": ("c2_run5", "_write_dev_seen_marker(ctx.run_dir, body)", "None",
                      [("test_deleting_the_beside_arm_record_does_not_reopen_the_arm",)]),
    "R5_canon_config": ("c2_run5", "agreement = _arm_record_config_agreement(TR, root, cfg, [p[0] for p in pairs], [p[1] for p in pairs])",
                        'agreement = "missing"',
                        [("test_arm_runs_that_share_a_canonical_config_are_one_bakeoff",)]),
    "R5_retest_named": ("c2_run5", "named_pb = _named_planb_run_problem(root, pin, args.planb_run)", "named_pb = None",
                        [("test_retest_must_name_the_planb_run_in_the_pin_record",)]),
    "R6_dev_rescan": ("c2_run5",
                      'raced = _marker_scan_problem(ctx.run_dir.parent, pin, spec["arm"], ctx.run_dir)',
                      "raced = None",
                      [("test_a_second_racer_makes_no_dev_calls_when_the_first_already_showed_dev",)]),
    "R6_retest_arms": ("c2_run5",
                       'why = _arms_match_done(TR, root, pin, arm_sha, _planb_arm_runs(TR, root, rec), rec.get("data_manifest_sha256"))',
                       "why = None",
                       [("test_retest_refuses_when_named_arms_have_no_completed_record",)]),
    "R6_retest_tie": ("c2_run5",
                      'tied = _named_first_pick_problem(root, pin, rec.get("from_pick") if isinstance(rec, dict) else None)',
                      "tied = None",
                      [("test_retest_first_pick_tie_refuses_before_anything_opens",)]),
    "R6_marker_shape": ("c2_run5",
                        'if marker is not None and (marker.get("dev_seen") is not True or _record_arm(marker) is None or _record_pin(marker) is None):',
                        "if False:",
                        [("test_a_malformed_dev_marker_refuses_the_arm",)]),
    "R6_arm_mode": ("c2_run5",
                    'completed = (isinstance(final, dict) and final.get("exit_code") == 0 and mode == "run5-arm"',
                    'completed = (isinstance(final, dict) and final.get("exit_code") == 0 and True',
                    [("test_exit_zero_of_another_mode_does_not_block_the_arm",)]),
    "R6_evidence_symlink": ("c2_run5",
                            "        if os.path.islink(path) or not path.is_file():",
                            "        if not path.is_file():",
                            [("test_a_symlinked_dev_marker_refuses_the_arm",)]),
    "R6_planb_bakeoff": ("c2_run5",
                         "        if isinstance(bkey, str) and bkey and os.path.lexists(planb_bakeoff_path(root, bkey)):",
                         "        if False:",
                         [("test_plan_b_bakeoff_record_refuses_a_second_pass_without_a_history_folder",)]),
    "R6_retest_hist": ("c2_run5",
                       'retest_hist = _earlier_same_bakeoff(root, bkey, "retest") if isinstance(bkey, str) and bkey else False',
                       "retest_hist = False",
                       [("test_retest_history_refuses_after_the_retest_record_is_deleted",)]),
    "R6_canon_hex": ("c2_run5",
                     'elif not (isinstance(got, str) and len(got) == 64 and all(c in "0123456789abcdef" for c in got)):',
                     "elif False:",
                     [("test_pick_refuses_an_arm_record_whose_config_sha_is_not_hex",)]),
    "R6_planb_load": ("c2_run5",
                      "    rec, why = _load_decision(pin_planb_path(root, pin))",
                      "    rec, why = None, None",
                      [("test_named_planb_run_problem_refuses_an_unreadable_pin_record",)]),
    "R7_write_then_check": ("c2_run5",
                            '        TR.write_heldout_read(path, body)\n    except FileExistsError:\n        raise RuntimeError("another run of this arm showed its Dev results first: this run\'s Dev results were discarded unseen") from None\n    _write_dev_seen_marker(ctx.run_dir, body)\n    raced = _marker_scan_problem(ctx.run_dir.parent, pin, spec["arm"], ctx.run_dir)',
                            '        raced = _marker_scan_problem(ctx.run_dir.parent, pin, spec["arm"], ctx.run_dir)\n        if raced == "the history cannot be read":\n            raise RuntimeError("the history cannot be read")\n        if raced:\n            raise RuntimeError("this arm was already used on this held-out pin (an earlier run of it showed its Dev results or finished): it does not run again; run5-pick counts a used arm that crashed as failed")\n        TR.write_heldout_read(path, body)\n    except FileExistsError:\n        raise RuntimeError("another run of this arm showed its Dev results first: this run\'s Dev results were discarded unseen") from None\n    _write_dev_seen_marker(ctx.run_dir, body)\n    raced = None',
                            [("test_write_then_check_refuses_the_racer_paused_at_its_marker",)]),
    "R8_shown_after_compute": ("c2_run5",
                               '        dev = _dev_compute(TR, ctx, saved["sampler"], spec, meter, est["c1dev"], "arm" + spec["arm"])',
                               '        _record_dev_shown(TR, ctx, spec); dev = _dev_compute(TR, ctx, saved["sampler"], spec, meter, est["c1dev"], "arm" + spec["arm"])',
                               [("test_crash_inside_dev_compute_leaves_the_arm_rerunnable",)]),
    "R9_persist_after_shown": ("c2_run5",
                               "        _record_dev_shown(TR, ctx, spec)",
                               "        dev = _dev_persist(TR, ctx, dev); _record_dev_shown(TR, ctx, spec)",
                               [("test_the_race_loser_discards_dev_unseen",)]),
    "R10_beside_is_arbiter": ("c2_run5",
                              '        raise RuntimeError("another run of this arm showed its Dev results first: this run\'s Dev results were discarded unseen") from None',
                              "        pass",
                              [("test_the_race_loser_discards_dev_unseen",)]),
    "R11_failed_arm_accepted": ("c2_run5",
                                "def failed_arm_run(TR, root, rid, arm, pin, cfg=None):",
                                "def failed_arm_run(TR, root, rid, arm, pin, cfg=None):\n    return None, \"no\"\n\ndef _failed_arm_run_off(TR, root, rid, arm, pin, cfg=None):",
                                [("test_crash_after_dev_shown_counts_as_a_failed_arm",)]),
    "R12_dead_needs_free_lock": ("c2_run5",
                                 "def alive_lock_free(run_dir) -> bool:",
                                 "def alive_lock_free(run_dir) -> bool:\n    return True\n\ndef _alive_lock_free_off(run_dir) -> bool:",
                                 [("test_a_hard_kill_is_failed_when_the_lock_is_free_and_refused_when_held",)]),
    "R13_retired_record_blocks": ("c2_run5",
                                  '            return "its retirement record is beside the runs folder"',
                                  "            return None",
                                  [("test_a_finished_pin_is_retired_for_good",)]),
    "R14_pre_dev_check": ("c2_run5",
                          "        _pre_dev_check(TR, ctx, spec)",
                          "        None",
                          [("test_pre_dev_check_refuses_a_used_arm_before_any_dev_call",)]),
    "R15_marker_only_rescan": ("c2_run5",
                               'raced = _marker_scan_problem(ctx.run_dir.parent, pin, spec["arm"], ctx.run_dir)',
                               'raced = _prior_arm_run_problem(ctx.run_dir.parent, pin, spec["arm"])',
                               [("test_a_half_written_sibling_does_not_use_up_the_arm",)]),
    "R16_decision_needs_marker": ("c2_run5",
                                  '    marker = _load_decision_marker(run_dir)\n    if marker is None:\n        return None, None\n    return marker["kind"], marker["heldout_sha256"]',
                                  '    pre = _load_json_file(Path(run_dir) / "prereg.json")\n    pin = _record_pin(pre)\n    mode = _record_mode(pre)\n    if not isinstance(pin, str) or mode not in ("run5-pick", "run5-planb"):\n        return None, None\n    if mode == "run5-planb":\n        return "planb", pin\n    pk = pre.get("run5", {}).get("pick") if isinstance(pre, dict) else None\n    if isinstance(pk, dict) and isinstance(pk.get("planb_run"), str) and pk["planb_run"]:\n        return "retest", pin\n    return "pick", pin',
                                  [("test_a_run_that_ends_before_its_decision_marker_does_not_block_the_next",)]),
    "R17_retired_from_history": ("c2_run5",
                                 "return _retirement_from_markers(root, pin)",
                                 "return None",
                                 [("test_a_crash_after_the_decision_marker_stays_retired_without_beside_records",)]),
    "R18_failed_arm_names_this_run": ("c2_run5",
                                      'if not isinstance(done, dict) or done.get("run_id") != recorded:',
                                      "if not isinstance(done, dict):",
                                      [("test_failed_arm_whose_beside_record_names_another_run_is_refused",)]),
    "R19_pin_record_first": ("c2_run5",
                             "    _write_pin_step_record(TR, ctx, pk)\n    _link_pick_marker(ctx, pk, pin)",
                             "    _link_pick_marker(ctx, pk, pin)\n    _write_pin_step_record(TR, ctx, pk)",
                             [("test_a_pick_race_loser_does_not_retire_the_pin",)]),
    "R20_planb_pin_record_first": ("c2_run5",
                                   '    if pin:\n        TR.write_heldout_read(pin_planb_path(ctx.run_dir.parent, pin), {"heldout_sha256": pin, "pick_run": rec["pick_run"], "planb_run": ctx.state["run_id"], "outcome": "PLAN_B", "bakeoff_key": rec.get("bakeoff_key")})\n    _link_planb_marker(ctx, rec, pin)',
                                   '    _link_planb_marker(ctx, rec, pin)\n    if pin:\n        TR.write_heldout_read(pin_planb_path(ctx.run_dir.parent, pin), {"heldout_sha256": pin, "pick_run": rec["pick_run"], "planb_run": ctx.state["run_id"], "outcome": "PLAN_B", "bakeoff_key": rec.get("bakeoff_key")})',
                                   [("test_a_planb_race_loser_does_not_retire_the_pin",)]),
    "R21_verdict_only_for_refusals": ("c2_run5",
                                      "elif text == ARM_USED:",
                                      "else:",
                                      [("test_a_cost_cap_during_dev_does_not_mark_the_arm_used",)]),
    "L1_loss_logged": ("c2_run5", '"spent_usd": meter.spent, "loss": loss})', '"spent_usd": meter.spent, "loss": None})',
                       [("test_each_run5_step_logs_the_loss_its_call_returned",), ("test_an_arm_run_trains_scores_dev_and_c1_dev_only_and_never_parses_the_held_out_file",)]),
    "L2_loss_finite_only": ("c2_run5", "            if math.isfinite(x):\n                return x\n", "            if True:\n                return x\n",
                            [("test_step_loss_is_the_loss_the_call_returned_as_a_finite_float_else_none",)]),
    "L4_loss_numpy_dropped": ("c2_run5", "if isinstance(v, bool) or not isinstance(v, numbers.Real):", "if isinstance(v, bool) or type(v) not in (int, float):",
                              [("test_step_loss_is_the_loss_the_call_returned_as_a_finite_float_else_none",)]),
    "L5_loss_bool_taken": ("c2_run5", "if isinstance(v, bool) or not isinstance(v, numbers.Real):", "if not isinstance(v, numbers.Real):",
                           [("test_step_loss_is_the_loss_the_call_returned_as_a_finite_float_else_none",)]),
    "L6_loss_overflow_raises": ("c2_run5", "            except Exception:                                          # noqa: BLE001", "            except ZeroDivisionError:                                  # noqa: BLE001",
                               [("test_step_loss_never_raises_and_a_value_that_does_not_convert_is_none",)]),
    "L7_loss_foreign_dict_raises": ("c2_run5", "    except Exception:                                                  # noqa: BLE001\n        return None\n",
                                    "    except ZeroDivisionError:                                          # noqa: BLE001\n        return None\n",
                                    [("test_step_loss_returns_none_for_a_dict_whose_get_or_a_key_whose_startswith_raises",)]),
    "L3_loss_name_order": ("c2_run5", 'for key in ("loss", *sorted(k for k in out if isinstance(k, str) and k.startswith("loss") and k != "loss")):',
                           'for key in ("loss", *(k for k in out if isinstance(k, str) and k.startswith("loss") and k != "loss")):',
                           [("test_step_loss_is_the_loss_the_call_returned_as_a_finite_float_else_none",)]),
    "R22_marker_stands_in": ("c2_run5",
                             "marker, why = _read_json_evidence(_dev_seen_marker_path(Path(root) / rid))",
                             "marker, why = None, None",
                             [("test_a_deleted_beside_arm_record_stands_in_from_the_named_runs_marker",)]),
    "R23_refused_winner_cleans_up": ("c2_run5",
                                     "        _drop_refused_winner(ctx, pin, spec[\"arm\"])\n",
                                     "",
                                     [("test_a_refused_winner_cleans_up_so_only_the_completed_run_counts",),
                                      ("test_mutual_refusal_cleans_up_and_the_arm_can_run",)]),
    "R24_completed_run_precedence": ("c2_run5",
                                    "            completed, cwhy = _completed_arm_run(root, pin, arm)\n            if cwhy:\n                return None, cwhy\n            if isinstance(completed, str) and completed != rid:\n                return None, f\"--arm-runs: run {TR._n(rid)} is not this arm's completed run on this held-out pin\"\n            frec, refuse = _take_failed_arm(TR, root, rid, arm, pin, cfg)\n",
                                    "            frec, refuse = _take_failed_arm(TR, root, rid, arm, pin, cfg)\n",
                                    [("test_a_stale_beside_record_cannot_displace_the_completed_run",)]),
}


@pytest.mark.parametrize("mid", sorted(MUT5))
def test_each_run5_mutant_is_killed(mid, monkeypatch, tmp_path):
    file, old, new, killers = MUT5[mid]
    me = _apply(monkeypatch, file, old, new)
    assert _kill(me, killers, tmp_path) is not None, f"mutant {mid} survived"


@pytest.mark.parametrize("mid", sorted(MUT5))
def test_a_no_op_edit_of_each_run5_mutant_site_survives_every_killer(mid, monkeypatch, tmp_path):
    file, old, new, killers = MUT5[mid]
    me = _apply(monkeypatch, file, old, old)
    assert _kill(me, killers, tmp_path) is None


def _cfg_sha(tmp, cfg, name):
    path = Path(tmp) / name
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return TR.rw.config_sha256(path)


def test_an_arm_trains_on_the_train_set_only(tmp_path):
    """X1: Dev items must not enter the arm's packed batches."""
    data_dir, pin = make_data(tmp_path)
    cfg = TR.apply_mode(cfg5(pin), "run5-arm")
    data = R5.load_data5(TR, data_dir, cfg)
    spec = R5.arm_spec(cfg, "B")
    assert spec["steps"] * cfg["run5"]["sft_batch"] > len(data["train"])
    seen = {}

    def spy(TR_, ctx, trainer, batches, lrs, fmt, meter, reserve, name, replay_per_step):
        seen["items"] = [it for batch in batches for it, _ in batch]
        raise _Halt()
    ctx = _ctx(tmp_path, cfg, data, R5Backend(fmt="trace"), "run5-arm", {"spec": spec})
    old = R5.train_sft
    R5.train_sft = spy
    try:
        with pytest.raises(_Halt):
            R5.run_arm(TR, ctx, C1_FAKE, {})
    finally:
        R5.train_sft = old
    train_ids = {it["id"] for it in data["train"]}
    dev_ids = {it["id"] for it in data["dev"]}
    assert seen["items"] and all(it["id"] in train_ids and it["id"] not in dev_ids for it in seen["items"])


def _planb_ctx(tmp, cfg, data, backend, spec):
    rec = {"pick_run": "p", "top_rec": {"arm": "A", "state": "tinker://fake/s", "sampler": "tinker://fake/sampler", "spec": spec},
           "config_sha256": "a" * 64, "bakeoff_key": "k" * 64, "data_manifest_sha256": "b" * 64}
    est = {"train": 0.0, "dev_scoring": 0.0, "c1dev": 0.0, "saves": 0.0, "planb_sampling": 0.0}
    return _ctx(tmp, cfg, data, backend, "run5-planb", rec, est)


def test_plan_b_samples_its_pairs_from_train_not_dev(tmp_path):
    """X2: plan B's sampled pairs are Train twins, never Dev."""
    data_dir, pin = make_data(tmp_path)
    cfg = TR.apply_mode(cfg5(pin), "run5-planb")
    cfg["run5"]["planb"]["pairs_sampled"] = 2
    cfg["run5"]["planb"]["steps"] = 1
    data = R5.load_data5(TR, data_dir, cfg)
    items = []

    class B(R5Backend):
        def sampler(self, path):
            s = super().sampler(path)
            orig = s.submit
            def submit(prompt, n, max_tokens, temperature, item=None, stop=None):
                if last[0] == "run5_planb_sample":
                    items.append(item)
                return orig(prompt, n, max_tokens, temperature, item=item, stop=stop)
            s.submit = submit
            return s
    ctx = _planb_ctx(tmp_path, cfg, data, B(fmt="bare"), R5.arm_spec(cfg, "A"))
    last, oc = [None], ctx.meters["stage1"].charge
    ctx.meters["stage1"].charge = lambda label, *a, **k: (last.__setitem__(0, label), oc(label, *a, **k))[1]
    try:
        R5.run_planb(TR, ctx, {})
    except Exception:
        pass
    train_ids = {it["id"] for it in data["train"]}
    dev_ids = {it["id"] for it in data["dev"]}
    assert items and all(it is not None and it["id"] in train_ids and it["id"] not in dev_ids for it in items)


def test_the_planb_retest_stops_when_the_dev_gate_fails():
    """X16: a plan-B re-test that misses the Dev gate is STOP, and does not read held-out."""
    rec = {"run_id": "pb-fail", "report": rep(hard6_ba=0.5), "t_lofo": 0.5}
    d = R5.pick_from_planb(rec, CFG)
    assert d["outcome"] == "STOP" and d["reads_heldout"] is False and "winner_rec" not in d


def _hand_run(runs, rid, final, prereg):
    d = Path(runs) / rid
    d.mkdir(parents=True)
    (d / "final.json").write_text(json.dumps(final), encoding="utf-8")
    (d / "prereg.json").write_text(json.dumps(prereg), encoding="utf-8")
    (d / "train.log").write_text("run " + rid + " mode=c2-free model=" + TR.FREE_TIER_MODEL + "\n", encoding="utf-8")
    return rid


def test_plan_b_refuses_a_pick_from_another_config(tmp_path):
    """X3: run5-planb refuses a pick whose config hash is not this run's, before anything opens."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    runs = tmp_path / "runs"
    msha = R5.manifest_content_sha(data_dir)
    cfg_path = tmp_path / "cfg-x3-direct.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sha = TR.rw.config_sha256(cfg_path)
    for arm in "ABC":
        report = rep(hard6_ba=0.83, lofo_ece=0.05) if arm == "A" else rep(hard6_ba=0.5, worst3_ba=0.5)
        _fake_arm(runs, f"x3{arm}", arm, report, cfg, pin, cfg_sha=sha, manifest_sha=msha)
    arm_runs = {"A": "x3A", "B": "x3B", "C": "x3C"}
    top = {"state": "tinker://fake/x3A/state", "sampler": "tinker://fake/x3A/sampler", "spec": {"format": "bare", "method": "votes"}, "arm": "A", "run_id": "x3A"}
    R5.pin_pick_path(runs, pin).write_text(json.dumps({"outcome": "PLAN_B", "run_id": "other-pick", "heldout_sha256": pin,
                                                       "arm_runs": arm_runs, "data_manifest_sha256": msha}), encoding="utf-8")
    _hand_run(runs, "other-pick",
              {"exit_code": 0, "mode": "run5-pick", "free_tier": True, "run_id": "other-pick",
               "run5": {"pick": {"outcome": "PLAN_B", "top_rec": top, "arm_runs": arm_runs, "data_manifest_sha256": msha}}},
              {"config_sha256": "f" * 64, "run5": {"data_manifest_sha256": msha, "heldout": cfg["run5"]["heldout"],
                                                    "pick": {"arm_runs": arm_runs, "outcome": "PLAN_B"}}})
    args = types.SimpleNamespace(mode="run5-planb", pick_run="other-pick", planb_run=None, arm_runs=None, arm=None,
                                 config=cfg_path, data_dir=str(data_dir), paid=False, free_tier=True)
    why, rec = R5.start_check(TR, runs, args, cfg)
    assert why == "--pick-run: the pick was made with another config than this run's" and rec is None
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "other-pick", run_id="c2-r5-x3")
    assert code == TR.EXIT_REFUSED and "another config" in err and not b.opened and not d.exists()
    assert not list(tmp_path.glob("c2_run5_pin_planb_*.json"))


def test_the_retest_pick_refuses_a_planb_run_from_another_config(tmp_path):
    """X4: run5-pick --planb-run refuses a plan-B run whose config hash is not this run's, before anything opens."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    runs = tmp_path / "runs"
    msha = R5.manifest_content_sha(data_dir)
    cfg_path = tmp_path / "cfg-x4-direct.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sha = TR.rw.config_sha256(cfg_path)
    for arm in "ABC":
        _fake_arm(runs, f"x4{arm}", arm, rep(), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    bkey = "ab" * 32
    arm_runs = {"A": "x4A", "B": "x4B", "C": "x4C"}
    R5.pin_pick_path(runs, pin).write_text(json.dumps({"outcome": "PLAN_B", "run_id": "the-pick", "heldout_sha256": pin, "arm_runs": arm_runs}), encoding="utf-8")
    R5.pin_planb_path(runs, pin).write_text(json.dumps({"outcome": "PLAN_B", "pick_run": "the-pick", "heldout_sha256": pin}), encoding="utf-8")
    R5.bakeoff_pick_path(runs, bkey).write_text(json.dumps({"outcome": "PLAN_B", "bakeoff_key": bkey}), encoding="utf-8")
    _hand_run(runs, "other-pb",
              {"exit_code": 0, "mode": "run5-planb", "free_tier": True, "run_id": "other-pb",
               "run5": {"report": rep(), "spec": {"format": "bare", "method": "votes"}, "arm": "A", "t_lofo": 0.5,
                        "state": "tinker://fake/x4A/state", "sampler": "tinker://fake/x4A/sampler",
                        "from_pick": "the-pick", "bakeoff_key": bkey, "data_manifest_sha256": msha, "arm_runs": arm_runs}},
              {"config_sha256": "f" * 64, "run5": {"bakeoff_key": bkey, "data_manifest_sha256": msha, "arm_runs": arm_runs, "from_pick": "the-pick"}})
    args = types.SimpleNamespace(mode="run5-pick", planb_run="other-pb", pick_run=None, arm_runs=None, arm=None,
                                 config=cfg_path, data_dir=str(data_dir), paid=False, free_tier=True)
    why, rec = R5.start_check(TR, runs, args, cfg)
    assert why == "--planb-run: the plan-B run was made with another config than this run's" and rec is None
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--planb-run", "other-pb", run_id="c2-r5-x4")
    assert code == TR.EXIT_REFUSED and "another config" in err and not b.opened and not d.exists()
    assert not list(tmp_path.glob("c2_heldout_read_*.json"))


def test_heldout_refuses_a_family_shared_with_train_or_dev(tmp_path):
    """X5: a held-out family that is also a train or dev family is refused."""
    t, d, h = build_items()
    bad = [dict(h[0], family="tr_a")] + h[1:]
    data_dir, pin = make_data(tmp_path, held=bad)
    cfg = cfg5(pin)
    data = R5.load_data5(TR, data_dir, cfg)
    with pytest.raises(ValueError, match="train or dev family"):
        R5.load_heldout5(TR, data_dir, cfg, data)


def test_heldout_refuses_an_id_shared_with_train_or_dev(tmp_path):
    """X6: a held-out id that is a train or dev id is refused."""
    t, d, h = build_items()
    bad = [dict(h[0], id=t[0]["id"])] + h[1:]
    data_dir, pin = make_data(tmp_path, held=bad)
    cfg = cfg5(pin)
    data = R5.load_data5(TR, data_dir, cfg)
    with pytest.raises(ValueError, match="train/dev id"):
        R5.load_heldout5(TR, data_dir, cfg, data)


def test_heldout_refuses_an_item_that_is_not_split_heldout(tmp_path):
    """X13: a held-out file item whose split is not heldout is refused."""
    t, d, h = build_items()
    bad = [dict(h[0], split="dev")] + h[1:]
    data_dir, pin = make_data(tmp_path, held=bad)
    cfg = cfg5(pin)
    data = R5.load_data5(TR, data_dir, cfg)
    with pytest.raises(ValueError, match="not a held-out item"):
        R5.load_heldout5(TR, data_dir, cfg, data)


def test_heldout_sha_is_checked_again_right_before_the_load(tmp_path):
    """X12: the pin is checked again in load_heldout5, after the start-up hash, immediately before the items are read."""
    t, d, h = build_items()
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    data = R5.load_data5(TR, data_dir, cfg)
    hp = data_dir / "heldout_run5.jsonl"
    extra = twins("heldout", "ho_z", 1, "row", start=9)
    hp.write_text("".join(json.dumps(i) + "\n" for i in h + extra), encoding="utf-8")
    os.chmod(hp, 0o600)
    with pytest.raises(ValueError, match="not the pin"):
        R5.load_heldout5(TR, data_dir, cfg, data)


def test_train_and_dev_cannot_share_a_family(tmp_path):
    """X7: a family in both train and dev is refused."""
    t, d, h = build_items()
    extra = twins("dev", "tr_a", 1, "row", start=90)
    data_dir, pin = make_data(tmp_path, dev=list(d) + extra)
    with pytest.raises(ValueError, match="both train and dev"):
        R5.load_data5(TR, data_dir, cfg5(pin))


def test_c1_dev_items_must_be_eval_call1(tmp_path):
    """X15: the C1-dev slice is Call-1 items of C1's eval split, nothing else."""
    bad = [dict(i, call=2) for i in c1_items()["a"]]
    data_dir, pin = make_data(tmp_path, c1_dev=bad)
    with pytest.raises(ValueError, match="Call-1"):
        R5.load_data5(TR, data_dir, cfg5(pin))


def test_the_shadow_estimate_does_not_claim_a_fit_over_the_cap(tmp_path):
    """X8: fits is false when the shadow cost is over the run-5 cap."""
    data_dir, pin = make_data(tmp_path)
    cfg = TR.apply_mode(cfg5(pin), "run5-arm")
    cfg["caps_usd"]["stage1_sft"] = 0.0
    cfg["caps_usd"]["total"] = 0.0
    cfg["caps_usd"]["unmetered_reserve"] = 0.0
    cfg["train"]["checkpoint_usd"] = 1.0
    cfg["price_usd_per_mtok"] = {"prefill": 1.0, "sample": 1.0, "train": 1.0}
    cfg["run5"]["replay_per_step"] = 0
    data = R5.load_data5(TR, data_dir, cfg)

    class Codec:
        def encode_text(self, text):
            return [1, 2]
        def encode_answer(self, text):
            return [3]
        def token_text(self, tok):
            return "x"
        def replay_datum(self, it):
            return ({}, 1)
    class Renders:
        def get(self, it):
            return types.SimpleNamespace(tokens=[1])
    state = {"mode": "run5-arm", "run5": {"rec": {"spec": R5.arm_spec(cfg, "A")}}}
    est = R5.estimate5(TR, cfg, data, Codec(), {"renders": Renders(), "tokens": 1, "n": 1}, state)
    assert est["total"] > 0 and est["fits"]["run5"] is False and est["fits"]["total"] is False


def test_vote_scoring_charges_the_meter_before_the_client_call(tmp_path):
    """X9: vote scoring charges the meter before sampler.submit."""
    data_dir, pin = make_data(tmp_path)
    cfg = TR.apply_mode(cfg5(pin), "run5-arm")
    data = R5.load_data5(TR, data_dir, cfg)
    b = R5Backend(fmt="trace")
    ctx = _ctx(tmp_path, cfg, data, b, "run5-arm", {"spec": R5.arm_spec(cfg, "B")})
    order = []
    meter = ctx.meters["stage1"]
    orig_charge = meter.charge
    def charge(*a, **k):
        order.append("charge")
        return orig_charge(*a, **k)
    meter.charge = charge
    orig_sampler = b.sampler
    def sampler(path):
        s = orig_sampler(path)
        orig_submit = s.submit
        def submit(*a, **k):
            order.append("call")
            return orig_submit(*a, **k)
        s.submit = submit
        return s
    b.sampler = sampler
    R5.score_items(TR, ctx, "fake://sampler/y", data["dev"][:2], {"format": "trace", "method": "votes"}, meter, 0.0, "t")
    calls = [i for i, x in enumerate(order) if x == "call"]
    assert calls and all(order[i - 1] == "charge" for i in calls)


def test_step_loss_is_the_loss_the_call_returned_as_a_finite_float_else_none():
    """A step's returned loss is logged as it came (`loss`, else the first `loss...` metric: Tinker's `loss:sum` / `loss:mean`); a missing, non-numeric or
    non-finite one is None, never made up."""
    assert R5.step_loss({"loss": 0.25}) == 0.25 and R5.step_loss({"loss:sum": 3.0}) == 3.0 and R5.step_loss({"loss": 1, "loss:mean": 9.0}) == 1.0
    assert R5.step_loss({"loss:sum": 5.0, "loss:mean": 2.0}) == 2.0                      # (the metrics are tried in name order: loss:mean before loss:sum)
    assert R5.step_loss({"loss": float("nan"), "loss:mean": 2.0}) == 2.0 and R5.step_loss({"loss": float("inf")}) is None
    assert R5.step_loss({"lr": 1.0}) is None and R5.step_loss({}) is None and R5.step_loss(None) is None and R5.step_loss([0.5]) is None
    assert R5.step_loss({"loss": True}) is None and R5.step_loss({"loss": "0.5"}) is None
    import numpy as np                                                                      # (what a trainer returns: numpy numbers are real numbers, not bool)
    for v in (np.float32(0.5), np.float64(0.5), np.int64(1), np.int32(1), np.float16(0.5)):
        got = R5.step_loss({"loss": v})
        assert type(got) is float and got == float(v), (type(v), got)
    assert R5.step_loss({"loss:sum": np.float64(3.0)}) == 3.0 and R5.step_loss({"loss": np.float32("nan"), "loss:mean": np.float64(2.0)}) == 2.0
    assert R5.step_loss({"loss": np.float64("inf")}) is None and R5.step_loss({"loss": np.bool_(True)}) is None


def test_step_loss_never_raises_and_a_value_that_does_not_convert_is_none():
    """10**400 (an int no float holds: float() raises OverflowError), a Decimal, a 0-d array, inf and nan are no loss; the next metric is tried; nothing is raised."""
    import decimal
    import numpy as np
    for v in (10 ** 400, -10 ** 400, decimal.Decimal("1.5"), decimal.Decimal("NaN"), np.array(0.5), float("inf"), float("-inf"), float("nan"), np.float64("nan"), None, "x", [1.0]):
        assert R5.step_loss({"loss": v}) is None, v
        assert R5.step_loss({"loss": v, "loss:mean": 2.5}) == 2.5, v
    assert R5.step_loss({"loss": 10 ** 400, "loss:mean": 2.5}) == 2.5 and R5.step_loss({"loss": 10 ** 300}) == 1e300
    assert R5.step_loss({"loss": 10 ** 400, "loss:sum": 10 ** 400}) is None


def test_step_loss_returns_none_for_a_dict_whose_get_or_a_key_whose_startswith_raises():
    class BadGet(dict):
        def get(self, *a, **k):
            raise RuntimeError("no get")

    class BadKey(str):
        def startswith(self, *a, **k):
            raise RuntimeError("no startswith")

    assert R5.step_loss(BadGet({"loss": 1.5})) is None and R5.step_loss({BadKey("loss:mean"): 2.0}) is None
    assert R5.step_loss(dict(BadGet({"loss": 1.5}))) == 1.5                                                   # (the same values in a plain dict are a loss)


def test_the_held_out_path_of_the_config_is_home_relative_and_expanded():
    cfg = {"run5": {"heldout": {"file": "~/x/heldout.jsonl"}}}
    assert R5.heldout5_path(Path("/data"), cfg) == Path.home() / "x" / "heldout.jsonl"
    assert R5.heldout5_path(Path("/data"), {"run5": {"heldout": {"file": "h.jsonl"}}}) == Path("/data") / "h.jsonl"


def test_each_run5_step_logs_the_loss_its_call_returned(tmp_path):
    data_dir, pin = make_data(tmp_path)
    cfg = TR.apply_mode(cfg5(pin), "run5-arm")
    data = R5.load_data5(TR, data_dir, cfg)
    ctx = _ctx(tmp_path, cfg, data, R5Backend(), "run5-arm", {"spec": R5.arm_spec(cfg, "A")})
    written = []
    orig = ctx.writer.write
    ctx.writer.write = lambda rec: (written.append(rec), orig(rec))[1]
    returns = iter([{"loss": 1.5}, {"loss:mean": 0.75}, {"lr": 1e-5}])

    class T:
        def step(self, *a, **k):
            return next(returns)

        def save_state(self, name):
            return "st"

        def save_sampler(self, name):
            return "sa"
    batch = [(it, R5.sft_target5(it, "bare", cfg)) for it in data["train"][:2]]
    R5.train_sft(TR, ctx, T(), [batch, batch, batch], [1e-5] * 3, "bare", ctx.meters["stage1"], 0.0, "probe", 0)
    steps = [r for r in written if r.get("kind") == "run5_step"]
    assert [r["step"] for r in steps] == [1, 2, 3] and [r["loss"] for r in steps] == [1.5, 0.75, None]


def test_a_training_step_is_charged_before_the_client_call(tmp_path):
    """X10: a training step is charged before trainer.step."""
    data_dir, pin = make_data(tmp_path)
    cfg = TR.apply_mode(cfg5(pin), "run5-arm")
    data = R5.load_data5(TR, data_dir, cfg)
    ctx = _ctx(tmp_path, cfg, data, R5Backend(), "run5-arm", {"spec": R5.arm_spec(cfg, "A")})
    order = []
    meter = ctx.meters["stage1"]
    orig_charge = meter.charge
    def charge(*a, **k):
        order.append("charge")
        return orig_charge(*a, **k)
    meter.charge = charge

    class T:
        def step(self, *a, **k):
            order.append("step")
            raise RuntimeError("stop after the call")
        def save_state(self, name):
            return "st"
        def save_sampler(self, name):
            return "sa"
    batch = [(it, R5.sft_target5(it, "bare", cfg)) for it in data["train"][:2]]
    try:
        R5.train_sft(TR, ctx, T(), [batch], [1e-5], "bare", meter, 0.0, "probe", 0)
    except Exception:
        pass
    assert "charge" in order and "step" in order and order.index("charge") < order.index("step")


def test_plan_b_sampling_charges_the_meter_before_the_client_call(tmp_path):
    """X14: plan-B sampling charges the meter before sampler.submit."""
    data_dir, pin = make_data(tmp_path)
    cfg = TR.apply_mode(cfg5(pin), "run5-planb")
    cfg["run5"]["planb"]["pairs_sampled"] = 1
    cfg["run5"]["planb"]["steps"] = 1
    data = R5.load_data5(TR, data_dir, cfg)
    order = []

    class B(R5Backend):
        def sampler(self, path):
            s = super().sampler(path)
            orig = s.submit
            def submit(*a, **k):
                order.append("call")
                return orig(*a, **k)
            s.submit = submit
            return s
    ctx = _planb_ctx(tmp_path, cfg, data, B(fmt="bare"), R5.arm_spec(cfg, "A"))
    meter = ctx.meters["stage1"]
    orig_charge = meter.charge
    def charge(*a, **k):
        order.append("charge")
        return orig_charge(*a, **k)
    meter.charge = charge
    try:
        R5.run_planb(TR, ctx, {})
    except Exception:
        pass
    assert order and order[0] == "charge" and "call" in order and order.index("charge") < order.index("call")


def test_arm_runs_must_share_one_data_manifest(tmp_path):
    """X17: the arm-runs basis includes the data manifest; a mismatch is not one bake-off."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    cfg_path = tmp_path / "c.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sha = TR.rw.config_sha256(cfg_path)
    runs = tmp_path / "runs"
    for arm in "AB":
        _fake_arm(runs, f"ok{arm}", arm, rep(), cfg, pin, cfg_sha=sha)
    _fake_arm(runs, "dataC", "C", rep(), cfg, pin, cfg_sha=sha, data_files={"x": 2})
    recs, why = R5.read_arm_runs(TR, runs, "A=okA,B=okB,C=dataC", cfg, sha)
    assert recs is None and "data manifest" in why


def test_one_plan_b_pass_per_bake_off(tmp_path):
    """F1: pick -> PLAN_B, a second first-round pick is refused; plan B once per bake-off whatever pick id; the re-test once, and only after that PLAN_B record."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    sha = _cfg_sha(tmp_path, cfg, "cfg-f1.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    top = rep(hard6_ba=0.83, lofo_ece=0.05)
    for arm, r in (("A", rep(hard6_ba=0.5, worst3_ba=0.5)), ("B", top), ("C", rep(hard6_ba=0.5, worst3_ba=0.5))):
        _fake_arm(runs, f"f1{arm}", arm, r, cfg, pin, cfg_sha=sha, manifest_sha=msha)
    spec = "A=f1A,B=f1B,C=f1C"
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-f1pick")
    assert code == TR.EXIT_OK, err
    assert _final(d)["run5"]["pick"]["outcome"] == "PLAN_B"
    assert list(tmp_path.glob("c2_run5_bakeoff_*.json"))
    b2 = R5Backend()
    code, d2, err, _ = run_main(tmp_path, cfg, b2, "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-f1pick2")
    assert code == TR.EXIT_REFUSED and "already picked once" in err and not b2.opened and not d2.exists()
    b = R5Backend(fmt="trace")
    code, dp, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "c2-r5-f1pick", run_id="c2-r5-f1planb")
    assert code == TR.EXIT_OK, err
    src = _final(d)["run5"]["pick"]
    _hand_run(runs, "c2-r5-f1other",
              {"exit_code": 0, "mode": "run5-pick", "free_tier": True,
               "run5": {"pick": {"outcome": "PLAN_B", "top_rec": src["top_rec"], "arm_runs": src["arm_runs"],
                                 "data_manifest_sha256": src["data_manifest_sha256"]}}},
              {"config_sha256": sha})
    b3 = R5Backend(fmt="trace")
    code, d3, err, _ = run_main(tmp_path, cfg, b3, "--mode", "run5-planb", "--pick-run", "c2-r5-f1other", run_id="c2-r5-f1planb2")
    assert code == TR.EXIT_REFUSED and "bake-off" in err and not b3.opened and not d3.exists()
    b4 = R5Backend(fmt="trace")
    code, dw, err, _ = run_main(tmp_path, cfg, b4, "--mode", "run5-pick", "--planb-run", "c2-r5-f1planb", run_id="c2-r5-f1re")
    assert code == TR.EXIT_OK, err
    b5 = R5Backend(fmt="trace")
    code, d5, err, _ = run_main(tmp_path, cfg, b5, "--mode", "run5-pick", "--planb-run", "c2-r5-f1planb", run_id="c2-r5-f1re2")
    assert code == TR.EXIT_REFUSED and "re-tested once" in err and not b5.opened and not d5.exists()
    _hand_run(runs, "orphan-pb",
              {"exit_code": 0, "mode": "run5-planb", "free_tier": True,
               "run5": {"report": rep(), "spec": {"format": "bare", "method": "votes"}, "arm": "A", "t_lofo": 0.5,
                        "bakeoff_key": "e" * 64, "data_manifest_sha256": msha}},
              {"config_sha256": sha, "run5": {"bakeoff_key": "e" * 64, "data_manifest_sha256": msha}})
    b6 = R5Backend()
    code, d6, err, _ = run_main(tmp_path, cfg, b6, "--mode", "run5-pick", "--planb-run", "orphan-pb", run_id="c2-r5-f1orphan")
    assert code == TR.EXIT_REFUSED and "PLAN_B" in err and not b6.opened and not d6.exists()


def test_run4_lora_rank_must_be_the_c1_adapter_rank(tmp_path):
    """F3: a run4_lora_rank other than the C1 adapter rank is refused before anything opens; a pick records that rank."""
    data_dir, pin = make_data(tmp_path)
    bad = cfg5(pin)
    bad["run5"]["run4_lora_rank"] = bad["run5"]["run4_lora_rank"] + 16
    assert R5.config_problem(bad)
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, bad, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-rank")
    assert code == TR.EXIT_REFUSED and "C1 adapter rank" in err and not b.opened and not d.exists()
    cfg = cfg5(pin)
    assert R5.config_problem(cfg) is None
    sha = _cfg_sha(tmp_path, cfg, "cfg-rank.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    for arm in "ABC":
        _fake_arm(runs, f"rk{arm}", arm, rep(hard6_ba=0.5, worst3_ba=0.5, dev_abstain=0.5), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", "A=rkA,B=rkB,C=rkC", run_id="c2-r5-rankpick")
    assert code == TR.EXIT_OK, err
    rank = cfg["run5"]["run4_lora_rank"]
    f = _final(d)
    pre = json.loads((d / "prereg.json").read_text(encoding="utf-8"))
    assert f["run5"]["lora_rank"] == rank and f["run5"]["run4_lora_rank"] == rank
    assert pre["run5"]["lora_rank"] == rank and pre["run5"]["run4_lora_rank"] == rank


def test_pick_and_planb_refuse_a_data_manifest_the_arms_did_not_train_on(tmp_path):
    """F4: both pick rounds and plan B refuse, before anything opens, when the current manifest sha is not the arms'."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    sha = _cfg_sha(tmp_path, cfg, "cfg-man.json")
    man = data_dir / "manifest.json"
    raw = man.read_bytes()
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    top = rep(hard6_ba=0.83, lofo_ece=0.05)
    for arm, r in (("A", rep(hard6_ba=0.5, worst3_ba=0.5)), ("B", top), ("C", rep(hard6_ba=0.5, worst3_ba=0.5))):
        _fake_arm(runs, f"mn{arm}", arm, r, cfg, pin, cfg_sha=sha, manifest_sha=msha)
    spec = "A=mnA,B=mnB,C=mnC"
    code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-mpick")
    assert code == TR.EXIT_OK, err
    man.write_text(json.dumps({"files": json.loads(raw)["files"], "mutated": True}), encoding="utf-8")
    assert _sha(man) != msha
    b = R5Backend()
    code, d2, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-mpick2")
    assert code == TR.EXIT_REFUSED and "data manifest" in err and not b.opened and not d2.exists()
    b = R5Backend(fmt="trace")
    code, d3, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "c2-r5-mpick", run_id="c2-r5-mplanb")
    assert code == TR.EXIT_REFUSED and "data manifest" in err and not b.opened and not d3.exists()
    man.write_bytes(raw)
    code, dp, err, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-planb", "--pick-run", "c2-r5-mpick", run_id="c2-r5-mplanb-ok")
    assert code == TR.EXIT_OK, err
    man.write_text(json.dumps({"files": json.loads(raw)["files"], "mutated": True}), encoding="utf-8")
    b = R5Backend(fmt="trace")
    code, d4, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--planb-run", "c2-r5-mplanb-ok", run_id="c2-r5-mre")
    assert code == TR.EXIT_REFUSED and "data manifest" in err and not b.opened and not d4.exists()


def test_the_sealed_heldout_file_must_be_owner_only(tmp_path):
    """F5: 0600 is accepted; any group or other bit (0640, 0604) is refused. The sha pin stays."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    hp = data_dir / "heldout_run5.jsonl"
    os.chmod(hp, 0o600)
    assert R5.heldout5_problem(data_dir, cfg) is None
    for mode in (0o640, 0o604):
        os.chmod(hp, mode)
        why = R5.heldout5_problem(data_dir, cfg)
        assert why and "writable" in why, oct(mode)
    os.chmod(hp, 0o640)
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-perm")
    assert code == TR.EXIT_REFUSED and "writable" in err and not b.opened and not d.exists()
    os.chmod(hp, 0o600)
    assert R5.heldout5_problem(data_dir, cfg) is None and _sha(hp) == pin


def test_a_completed_arm_is_not_rerun_and_a_crashed_arm_can_be(tmp_path):
    """F6: a second completed arm run of the same config and manifest is refused before anything opens; a run that crashed first can be re-run."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)

    class Boom(R5Backend):
        def trainer_from_state(self, *a, **k):
            raise RuntimeError("crash before completion")
    code, _, err, _ = run_main(tmp_path, cfg, Boom(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-crash")
    assert code != TR.EXIT_OK and "already completed" not in err
    b = R5Backend()
    code, _, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-retry")
    assert code == TR.EXIT_OK, err
    b2 = R5Backend()
    code, d2, err, _ = run_main(tmp_path, cfg, b2, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-again")
    assert code == TR.EXIT_REFUSED and "already completed" in err and not b2.opened and not d2.exists()
    b3 = Boom()
    code, _, err, _ = run_main(tmp_path, cfg, b3, "--mode", "run5-arm", "--arm", "B", run_id="c2-r5-b")
    assert code != TR.EXIT_OK and "already completed" not in err


def _arm_trio(runs, cfg, pin, sha, msha, ids, report=None):
    report = rep() if report is None else report
    for arm, rid in ids.items():
        _fake_arm(runs, rid, arm, report, cfg, pin, cfg_sha=sha, manifest_sha=msha)
    return ",".join(f"{arm}={rid}" for arm, rid in ids.items())


def test_typed_arm_run_id_case_and_symlinked_alias_are_refused(tmp_path):
    """F-1: a typed id whose letter case is not the run's recorded id is refused; a symlinked alias is refused. Nothing opens."""
    case = tmp_path / "case"
    case.mkdir()
    data_dir, pin = make_data(case)
    cfg = cfg5(pin)
    sha = _cfg_sha(case, cfg, "cfg-f1case.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = case / "runs"
    _arm_trio(runs, cfg, pin, sha, msha, {"A": "F1A", "B": "f1B", "C": "f1C"})
    for name in ("final.json", "state.json"):
        path = runs / "F1A" / name
        obj = json.loads(path.read_text(encoding="utf-8"))
        obj["run_id"] = "f1A"
        path.write_text(json.dumps(obj), encoding="utf-8")
    recp = R5.arm_done_path(runs, pin, "A")
    done = json.loads(recp.read_text(encoding="utf-8"))
    done["run_id"] = "f1A"
    recp.write_text(json.dumps(done), encoding="utf-8")
    recs, why = R5.read_arm_runs(TR, runs, "A=F1A,B=f1B,C=f1C", cfg, sha)
    assert recs is None and why is not None
    b = R5Backend()
    code, d, err, _ = run_main(case, cfg, b, "--mode", "run5-pick", "--arm-runs", "A=F1A,B=f1B,C=f1C", run_id="c2-r5-f1case")
    assert code == TR.EXIT_REFUSED and "recorded id" in err and not b.opened and not d.exists()
    link = tmp_path / "link"
    link.mkdir()
    data_dir, pin = make_data(link)
    cfg = cfg5(pin)
    sha = _cfg_sha(link, cfg, "cfg-f1link.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = link / "runs"
    _arm_trio(runs, cfg, pin, sha, msha, {"A": "f1A", "B": "f1B", "C": "f1C"})
    outside = link / "outside"
    outside.mkdir()
    (runs / "f1A").rename(outside / "f1A")
    (runs / "f1A").symlink_to(outside / "f1A", target_is_directory=True)
    assert R5._direct_folder_problem(runs, "f1A") == "the resolved folder is not directly inside the runs folder"
    b = R5Backend()
    code, d, err, _ = run_main(link, cfg, b, "--mode", "run5-pick", "--arm-runs", "A=f1A,B=f1B,C=f1C", run_id="c2-r5-f1link")
    assert code == TR.EXIT_REFUSED and "the history cannot be read" in err and not b.opened and not d.exists()


def test_pick_refuses_an_arm_run_absent_from_the_completed_arm_record(tmp_path):
    """F-2: two finished runs of one arm; the pick that names the run the completed-arm record does not name is refused. A second finish does not swallow the existing record."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    sha = _cfg_sha(tmp_path, cfg, "cfg-f2.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    _fake_arm(runs, "unA", "A", rep(), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    _fake_arm(runs, "recA", "A", rep(hard6_ba=0.99), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    _fake_arm(runs, "f2B", "B", rep(), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    _fake_arm(runs, "f2C", "C", rep(), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    recp = R5.arm_done_path(runs, pin, "A")
    done = json.loads(recp.read_text(encoding="utf-8"))
    done["run_id"] = "recA"
    recp.write_text(json.dumps(done), encoding="utf-8")
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", "A=unA,B=f2B,C=f2C", run_id="c2-r5-f2")
    assert code == TR.EXIT_REFUSED and "completed-arm record" in err and not b.opened and not d.exists()
    data = R5.load_data5(TR, data_dir, cfg)
    ctx = _ctx(tmp_path, cfg, data, R5Backend(), "run5-arm",
               {"spec": R5.arm_spec(cfg, "A"), "config_sha256": sha, "data_manifest_sha256": msha})
    with pytest.raises(RuntimeError, match="discarded unseen"):
        R5._record_dev_shown(TR, ctx, ctx.state["run5"]["rec"]["spec"])


def test_missing_or_symlinked_manifest_refuses_arm_pick_and_planb(tmp_path):
    """F-3: a missing or symlinked manifest.json is refused for run5-arm, run5-pick and run5-planb before anything opens."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    sha = _cfg_sha(tmp_path, cfg, "cfg-f3.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    top = rep(hard6_ba=0.83, lofo_ece=0.05)
    for arm, report in (("A", rep(hard6_ba=0.5, worst3_ba=0.5)), ("B", top), ("C", rep(hard6_ba=0.5, worst3_ba=0.5))):
        _fake_arm(runs, f"f3{arm}", arm, report, cfg, pin, cfg_sha=sha, manifest_sha=msha)
    spec = "A=f3A,B=f3B,C=f3C"
    code, _, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-f3pick")
    assert code == TR.EXIT_OK, err
    man = data_dir / "manifest.json"
    raw = man.read_bytes()
    for kind in ("missing", "symlink"):
        if man.is_symlink() or man.exists():
            man.unlink()
        if kind == "symlink":
            target = data_dir / "manifest_target.json"
            target.write_bytes(raw)
            man.symlink_to(target.name)
        R5._manifest_cache_begin()
        assert R5._no_manifest_sha(data_dir) is True
        for mode, extra, rid in (("run5-arm", ["--arm", "A"], f"c2-r5-f3a-{kind}"),
                                 ("run5-pick", ["--arm-runs", spec], f"c2-r5-f3p-{kind}"),
                                 ("run5-planb", ["--pick-run", "c2-r5-f3pick"], f"c2-r5-f3b-{kind}")):
            b = R5Backend()
            code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", mode, *extra, run_id=rid)
            assert code == TR.EXIT_REFUSED and "cannot be computed" in err and not b.opened and not d.exists(), (kind, mode, err[-300:])
        if man.is_symlink() or man.exists():
            man.unlink()
        man.write_bytes(raw)


def test_deleting_one_shot_records_does_not_reopen_pick_or_plan_b(tmp_path):
    """F-4: deleting the bake-off record after a pick does not allow a second pick; deleting the plan-B records does not allow a second plan B."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    sha = _cfg_sha(tmp_path, cfg, "cfg-f4.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    top = rep(hard6_ba=0.83, lofo_ece=0.05)
    for arm, report in (("A", rep(hard6_ba=0.5, worst3_ba=0.5)), ("B", top), ("C", rep(hard6_ba=0.5, worst3_ba=0.5))):
        _fake_arm(runs, f"f4{arm}", arm, report, cfg, pin, cfg_sha=sha, manifest_sha=msha)
    spec = "A=f4A,B=f4B,C=f4C"
    code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-f4pick")
    assert code == TR.EXIT_OK and _final(d)["run5"]["pick"]["outcome"] == "PLAN_B", err
    for path in tmp_path.glob("c2_run5_bakeoff_*.json"):
        path.unlink()
    assert not list(tmp_path.glob("c2_run5_bakeoff_*.json"))
    saved_pin = [(p.name, p.read_text(encoding="utf-8")) for p in tmp_path.glob("c2_run5_pin_*.json")]
    for path in tmp_path.glob("c2_run5_pin_*.json"):
        path.unlink()
    _strip_pin(tmp_path / "runs" / "c2-r5-f4pick")
    b = R5Backend()
    code, d2, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-f4pick2")
    assert code == TR.EXIT_REFUSED and "earlier pick" in err and not b.opened and not d2.exists()
    assert not list(tmp_path.glob("c2_run5_pin_pick_*.json"))
    for name, text in saved_pin:
        (tmp_path / name).write_text(text, encoding="utf-8")
    code, _, err, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-planb", "--pick-run", "c2-r5-f4pick", run_id="c2-r5-f4planb")
    assert code == TR.EXIT_OK, err
    for path in tmp_path.glob("c2_run5_planb_*.json"):
        path.unlink()
    for path in tmp_path.glob("c2_run5_pin_planb_*.json"):
        path.unlink()
    assert not list(tmp_path.glob("c2_run5_planb_*.json"))
    _strip_pin(tmp_path / "runs" / "c2-r5-f4planb")
    b = R5Backend(fmt="trace")
    code, d3, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "c2-r5-f4pick", run_id="c2-r5-f4planb2")
    assert code == TR.EXIT_REFUSED and "earlier plan-B" in err and not b.opened and not d3.exists()
    assert not list(tmp_path.glob("c2_run5_pin_planb_*.json"))


def test_arm_runs_with_different_manifest_shas_are_refused(tmp_path):
    """F-5: arm runs that recorded different manifest shas are not one bake-off."""
    assert R5._different_manifest_shas({"a" * 64, "b" * 64}) is not None
    assert R5._different_manifest_shas({"a" * 64}) is None
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    sha = _cfg_sha(tmp_path, cfg, "cfg-f5.json")
    runs = tmp_path / "runs"
    _fake_arm(runs, "sA", "A", rep(), cfg, pin, cfg_sha=sha, manifest_sha="a" * 64)
    _fake_arm(runs, "sB", "B", rep(), cfg, pin, cfg_sha=sha, manifest_sha="a" * 64)
    _fake_arm(runs, "sC", "C", rep(), cfg, pin, cfg_sha=sha, manifest_sha="b" * 64)
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", "A=sA,B=sB,C=sC", run_id="c2-r5-f5")
    assert code == TR.EXIT_REFUSED and "not the one the arm runs trained on" in err and not b.opened and not d.exists()
    assert "recorded different manifest shas" in err


def test_one_decision_chain_per_heldout_pin(tmp_path):
    """F-A: content sha and the held-out pin, not raw manifest bytes. Re-indent does not reopen arms or a first-round pick.
    A second first-round pick on other arm runs, and plan B or a re-test after STOP, are refused on that pin."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    man = data_dir / "manifest.json"
    saved = man.read_text(encoding="utf-8")
    csha = hashlib.sha256(json.dumps(json.loads(saved), sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    R5._manifest_cache_begin()
    assert R5.manifest_content_sha(data_dir) == csha
    man.write_text(json.dumps({"swapped": True}), encoding="utf-8")
    assert R5.manifest_content_sha(data_dir) == csha
    man.write_text(saved, encoding="utf-8")
    R5._manifest_cache_begin()
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-fa-a")
    assert code == TR.EXIT_OK, err
    raw_before = _sha(man)
    man.write_text(json.dumps(json.loads(man.read_text(encoding="utf-8")), indent=2) + "\n", encoding="utf-8")
    assert _sha(man) != raw_before
    R5._manifest_cache_begin()
    assert R5.manifest_content_sha(data_dir) == csha
    b = R5Backend()
    code, d2, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-fa-a2")
    assert code == TR.EXIT_REFUSED and "already completed" in err and not b.opened and not d2.exists()
    for path in tmp_path.glob("c2_run5_arm_*.json"):
        path.unlink()
    sha = _cfg_sha(tmp_path, cfg, "cfg-fa.json")
    runs = tmp_path / "runs"
    bad = rep(hard6_ba=0.5, worst3_ba=0.5, dev_abstain=0.5)
    for arm in "ABC":
        _fake_arm(runs, f"fa{arm}", arm, bad, cfg, pin, cfg_sha=sha, manifest_sha=csha)
    spec = "A=faA,B=faB,C=faC"
    code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-fa-stop")
    assert code == TR.EXIT_OK and _final(d)["run5"]["pick"]["outcome"] == "STOP", err
    pin_recs = list(tmp_path.glob("c2_run5_pin_pick_*.json"))
    assert len(pin_recs) == 1 and json.loads(pin_recs[0].read_text(encoding="utf-8"))["outcome"] == "STOP"
    b = R5Backend()
    code, d2, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-fa-pick2")
    assert code == TR.EXIT_REFUSED and not b.opened and not d2.exists()
    b = R5Backend(fmt="trace")
    code, d3, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "c2-r5-fa-stop", run_id="c2-r5-fa-pbst")
    assert code == TR.EXIT_REFUSED and not b.opened and not d3.exists()
    pk = _final(d)["run5"]["pick"]
    top = {"state": "tinker://fake/s", "sampler": "tinker://fake/sa", "spec": {"format": "bare", "method": "votes"}, "arm": "A", "run_id": "faA"}
    _hand_run(runs, "fa-fake-planb-pick",
              {"exit_code": 0, "mode": "run5-pick", "free_tier": True, "run_id": "fa-fake-planb-pick",
               "run5": {"pick": {"outcome": "PLAN_B", "top_rec": top, "arm_runs": pk["arm_runs"],
                                 "data_manifest_sha256": pk["data_manifest_sha256"]}}},
              {"config_sha256": sha, "run5": {"data_manifest_sha256": csha, "pick": {"arm_runs": pk["arm_runs"]}}})
    b = R5Backend(fmt="trace")
    code, d4, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "fa-fake-planb-pick", run_id="c2-r5-fa-pbfake")
    assert code == TR.EXIT_REFUSED and "nothing further" in err and not b.opened and not d4.exists()
    bk = "e" * 64
    R5.bakeoff_pick_path(runs, bk).write_text(json.dumps({"outcome": "PLAN_B", "bakeoff_key": bk}), encoding="utf-8")
    _hand_run(runs, "fa-fake-pb",
              {"exit_code": 0, "mode": "run5-planb", "free_tier": True, "run_id": "fa-fake-pb",
               "run5": {"report": rep(hard6_ba=0.5), "spec": {"format": "bare", "method": "votes"}, "arm": "A", "t_lofo": 0.5,
                        "bakeoff_key": bk, "data_manifest_sha256": csha, "arm_runs": pk["arm_runs"],
                        "state": "tinker://fake/s", "sampler": "tinker://fake/sa"}},
              {"config_sha256": sha, "run5": {"bakeoff_key": bk, "data_manifest_sha256": csha, "arm_runs": pk["arm_runs"]}})
    b = R5Backend()
    code, d5, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--planb-run", "fa-fake-pb", run_id="c2-r5-fa-re")
    assert code == TR.EXIT_REFUSED and "nothing further" in err and not b.opened and not d5.exists()
    for path in list(tmp_path.glob("c2_run5_bakeoff_*.json")) + list(tmp_path.glob("c2_run5_arm_*.json")):
        path.unlink()
    for arm in "ABC":
        _fake_arm(runs, f"fa2{arm}", arm, bad, cfg, pin, cfg_sha=sha, manifest_sha=csha)
    b = R5Backend()
    code, d6, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", "A=fa2A,B=fa2B,C=fa2C", run_id="c2-r5-fa-alt")
    assert code == TR.EXIT_REFUSED and "held-out pin" in err and not b.opened and not d6.exists()


def test_history_scan_fails_closed_when_it_cannot_be_read(tmp_path):
    """F-B: unlistable runs folder, chmod-000 earlier pick folder, and truncated prereg.json each refuse. Skip chmod as root."""
    root = tmp_path / "runs"
    root.mkdir()
    bad = root / "earlier-pick"
    bad.mkdir()
    (bad / "final.json").write_text("{}", encoding="utf-8")
    (bad / "prereg.json").write_text("{", encoding="utf-8")
    assert R5._earlier_same_bakeoff(root, "a" * 64, "pick") == "the history cannot be read"
    assert R5._history_scan_problem(root) == "the history cannot be read"
    data_dir, pin = make_data(tmp_path / "sc")
    cfg = cfg5(pin)
    sc_runs = tmp_path / "sc" / "runs"
    sc_runs.mkdir()
    broken = sc_runs / "broken"
    broken.mkdir()
    (broken / "prereg.json").write_text("{", encoding="utf-8")
    args = types.SimpleNamespace(mode="run5-pick", arm_runs="A=a,B=b,C=c", planb_run=None, arm=None, pick_run=None,
                                 config=str(tmp_path / "nope.json"), data_dir=str(data_dir), paid=False, free_tier=True)
    why, rec = R5.start_check(TR, sc_runs, args, cfg)
    assert why == "the history cannot be read" and rec is None
    (bad / "prereg.json").write_text("{}", encoding="utf-8")
    assert R5._history_scan_problem(root) is None
    (bad / "run5_decision.json").write_text("{", encoding="utf-8")
    assert R5._history_scan_problem(root) == "the history cannot be read"
    (bad / "run5_decision.json").write_text(json.dumps({"kind": "nope"}), encoding="utf-8")
    assert R5._history_scan_problem(root) == "the history cannot be read"
    (bad / "run5_decision.json").unlink()
    assert R5._history_scan_problem(root) is None
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return
    hidden = root / "hidden-pick"
    hidden.mkdir()
    (hidden / "prereg.json").write_text("{}", encoding="utf-8")
    (hidden / "final.json").write_text("{}", encoding="utf-8")
    os.chmod(hidden, 0)
    try:
        assert R5._history_scan_problem(root) == "the history cannot be read"
        assert R5._earlier_same_bakeoff(root, "b" * 64, "planb") == "the history cannot be read"
    finally:
        os.chmod(hidden, 0o700)
    os.chmod(root, 0)
    try:
        assert R5._history_scan_problem(root) == "the history cannot be read"
        assert R5._earlier_same_bakeoff(root, "c" * 64, "retest") == "the history cannot be read"
    finally:
        os.chmod(root, 0o700)


def test_a_missing_runs_folder_is_an_empty_history(tmp_path):
    """A runs folder that does not exist (not lexists) is an empty history: an arm may start. Nothing is refused."""
    missing = tmp_path / "no-such-runs"
    assert not os.path.lexists(missing)
    assert R5._history_scan_problem(missing) is None
    assert R5._earlier_same_bakeoff(missing, "a" * 64, "pick") is False
    assert R5._history_pin_problem(missing, "b" * 64, "arm") is None
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-missroot", runs=missing)
    assert code == TR.EXIT_OK, err
    assert d.is_dir() and "the history cannot be read" not in err


def test_a_symlinked_runs_folder_is_refused(tmp_path):
    """A runs folder that is a symlink is refused, even when its target is a real folder. The client does not open."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    cfg_path = tmp_path / "cfg-linkroot.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    real = tmp_path / "real-runs"
    real.mkdir()
    link = tmp_path / "link-runs"
    link.symlink_to(real, target_is_directory=True)
    assert R5._history_scan_problem(link) == "the history cannot be read"
    assert R5._earlier_same_bakeoff(link, "a" * 64, "pick") == "the history cannot be read"
    assert R5._history_pin_problem(link, pin, "arm") == "the history cannot be read"
    args = types.SimpleNamespace(mode="run5-arm", arm="A", planb_run=None, arm_runs=None, pick_run=None,
                                 config=cfg_path, data_dir=str(data_dir), paid=False, free_tier=True)
    why, rec = R5.start_check(TR, link, args, cfg)
    assert why == "the history cannot be read" and rec is None
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-linkroot", runs=link)
    assert code == TR.EXIT_REFUSED and "the history cannot be read" in err and not b.opened and not d.exists()


def test_an_unlistable_runs_folder_is_refused(tmp_path):
    """A runs folder that exists but cannot be listed is refused. Skip chmod as root."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    cfg_path = tmp_path / "cfg-locked.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    root = tmp_path / "locked-runs"
    root.mkdir()
    os.chmod(root, 0)
    try:
        assert R5._history_scan_problem(root) == "the history cannot be read"
        assert R5._earlier_same_bakeoff(root, "c" * 64, "retest") == "the history cannot be read"
        assert R5._history_pin_problem(root, pin, "arm") == "the history cannot be read"
        args = types.SimpleNamespace(mode="run5-arm", arm="A", planb_run=None, arm_runs=None, pick_run=None,
                                     config=cfg_path, data_dir=str(data_dir), paid=False, free_tier=True)
        why, rec = R5.start_check(TR, root, args, cfg)
        assert why == "the history cannot be read" and rec is None
    finally:
        os.chmod(root, 0o700)


def test_dev_seen_record_is_written_before_dev_rows(tmp_path):
    """F-C: a kill after the dev-seen record blocks a re-run; a crash before that record does not."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)

    class Boom(R5Backend):
        def trainer_from_state(self, *a, **k):
            raise RuntimeError("crash before the dev record")

    code, _, err, _ = run_main(tmp_path, cfg, Boom(fmt="trace"), "--mode", "run5-arm", "--arm", "B", run_id="c2-r5-fc-early")
    assert code != TR.EXIT_OK and "already completed" not in err
    b = R5Backend(fmt="trace")
    code, _, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "B", run_id="c2-r5-fc-retry")
    assert code == TR.EXIT_OK, err
    real = R5._dev_persist

    def killed(*a, **k):
        raise RuntimeError("killed after the dev-seen record")

    R5._dev_persist = killed
    try:
        code, _, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-fc-kill")
    finally:
        R5._dev_persist = real
    assert code != TR.EXIT_OK
    b2 = R5Backend()
    code, d2, err, _ = run_main(tmp_path, cfg, b2, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-fc-again")
    assert code == TR.EXIT_REFUSED and R5.ARM_USED in err and not b2.opened and not d2.exists()


def test_deleted_beside_record_reopens_only_a_crash_before_dev(tmp_path):
    """Beside record deleted: a crash before Dev can be re-run; a crash after Dev (marker) is refused; a successful finish is refused."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)

    class Boom(R5Backend):
        def trainer_from_state(self, *a, **k):
            raise RuntimeError("crash before Dev")

    code, _, err, _ = run_main(tmp_path, cfg, Boom(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-pre")
    assert code != TR.EXIT_OK
    for path in tmp_path.glob("c2_run5_arm_A_*.json"):
        path.unlink()
    b = R5Backend()
    code, _, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-pre2")
    assert code == TR.EXIT_OK, err
    real = R5._dev_persist

    def killed(*a, **k):
        raise RuntimeError("crash after Dev")

    R5._dev_persist = killed
    try:
        code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "B", run_id="c2-r5-post")
    finally:
        R5._dev_persist = real
    assert code != TR.EXIT_OK and (d / "run5_dev_seen.json").is_file()
    for path in tmp_path.glob("c2_run5_arm_B_*.json"):
        path.unlink()
    b2 = R5Backend()
    code, d2, err, _ = run_main(tmp_path, cfg, b2, "--mode", "run5-arm", "--arm", "B", run_id="c2-r5-post2")
    assert code == TR.EXIT_REFUSED and R5.ARM_USED in err and not b2.opened and not d2.exists()
    code, d3, err, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "C", run_id="c2-r5-okc")
    assert code == TR.EXIT_OK, err
    assert (d3 / "run5_dev_seen.json").is_file()
    for path in tmp_path.glob("c2_run5_arm_C_*.json"):
        path.unlink()
    b3 = R5Backend(fmt="trace")
    code, d4, err, _ = run_main(tmp_path, cfg, b3, "--mode", "run5-arm", "--arm", "C", run_id="c2-r5-okc2")
    assert code == TR.EXIT_REFUSED and R5.ARM_USED in err and not b3.opened and not d4.exists()


def test_recorded_run_id_refuses_when_ids_disagree_with_the_folder(tmp_path):
    """F-D: recorded ids that disagree with each other or with the folder name yield None, not the folder name."""
    runs = tmp_path / "runs"
    d = runs / "runA"
    d.mkdir(parents=True)
    (d / "final.json").write_text(json.dumps({"run_id": "other"}), encoding="utf-8")
    (d / "state.json").write_text(json.dumps({"run_id": "other"}), encoding="utf-8")
    assert R5._recorded_run_id(runs, "runA", {"run_id": "other"}) is None
    (d / "state.json").write_text(json.dumps({"run_id": "runA"}), encoding="utf-8")
    assert R5._recorded_run_id(runs, "runA", {"run_id": "other"}) is None
    assert R5._recorded_run_id(runs, "runA", {"run_id": "runA"}) == "runA"
    (d / "state.json").write_text("{}", encoding="utf-8")
    assert R5._recorded_run_id(runs, "runA", {}) == "runA"
    assert "disagree" in R5._recorded_run_id.__doc__


def test_empty_heldout_is_refused(tmp_path):
    """An empty sealed held-out file is refused when the single read loads it. Nothing is opened."""
    data_dir, pin = make_data(tmp_path, heldout_text="")
    cfg = cfg5(pin)
    data = R5.load_data5(TR, data_dir, cfg)
    assert data["heldout"] == []
    with pytest.raises(ValueError, match="no items"):
        R5.load_heldout5(TR, data_dir, cfg, data)


def test_arm_rerun_under_respelled_config_is_refused(tmp_path):
    """A second arm run is refused when the config is re-spelled or re-indented. The client does not open and no second record is written."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    b = R5Backend()
    code, _, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-spell1")
    assert code == TR.EXIT_OK, err
    assert len(list(tmp_path.glob("c2_run5_arm_*.json"))) == 1
    indented = tmp_path / "indented.json"
    indented.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    args = types.SimpleNamespace(mode="run5-arm", arm="A", planb_run=None, arm_runs=None, pick_run=None,
                                 config=indented, data_dir=str(data_dir), paid=False, free_tier=True)
    why, rec = R5.start_check(TR, tmp_path / "runs", args, cfg)
    assert why is not None and rec is None
    spelled = json.loads(json.dumps(cfg))
    spelled["run5"]["heldout"]["file"] = "./heldout_run5.jsonl"
    b2 = R5Backend()
    code, d2, err, _ = run_main(tmp_path, spelled, b2, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-spell2")
    assert code == TR.EXIT_REFUSED and not b2.opened and not d2.exists()
    assert len(list(tmp_path.glob("c2_run5_arm_*.json"))) == 1


def test_arm_after_stop_is_refused(tmp_path):
    """An arm does not run after a STOP on that pin. The client does not open and no arm record is written."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    runs = tmp_path / "runs"
    runs.mkdir()
    R5.pin_pick_path(runs, pin).write_text(json.dumps({"outcome": "STOP", "run_id": "stop-pick", "heldout_sha256": pin}), encoding="utf-8")
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-after-stop")
    assert code == TR.EXIT_REFUSED and not b.opened and not d.exists()
    assert "an arm does not run after a decision on this held-out pin" in err
    assert not list(tmp_path.glob("c2_run5_arm_*.json"))


def test_symlinked_history_folder_is_refused(tmp_path):
    """A symlinked run folder is a refusal, not a skip. The pick does not open a client."""
    root = tmp_path / "runs"
    root.mkdir()
    real = tmp_path / "elsewhere"
    real.mkdir()
    (real / "final.json").write_text("{}", encoding="utf-8")
    (real / "prereg.json").write_text("{}", encoding="utf-8")
    (root / "notes.txt").write_text("x", encoding="utf-8")
    (root / "alias").symlink_to(real, target_is_directory=True)
    assert R5._history_scan_problem(root) == "the history cannot be read"
    assert R5._earlier_same_bakeoff(root, "a" * 64, "pick") == "the history cannot be read"
    data_dir, pin = make_data(tmp_path / "sc")
    cfg = cfg5(pin)
    args = types.SimpleNamespace(mode="run5-pick", arm_runs="A=a,B=b,C=c", planb_run=None, arm=None, pick_run=None,
                                 config=str(tmp_path / "nope.json"), data_dir=str(data_dir), paid=False, free_tier=True)
    why, rec = R5.start_check(TR, root, args, cfg)
    assert why == "the history cannot be read" and rec is None


def test_planb_and_retest_must_name_the_pins_first_pick(tmp_path):
    """Plan B and the re-test are refused when they name a run other than the pin's first pick. Nothing opens and no record is written."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    runs = tmp_path / "runs"
    msha = R5.manifest_content_sha(data_dir)
    cfg_path = tmp_path / "cfg-tie.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sha = TR.rw.config_sha256(cfg_path)
    for arm in "ABC":
        report = rep(hard6_ba=0.83, lofo_ece=0.05) if arm == "A" else rep(hard6_ba=0.5, worst3_ba=0.5)
        _fake_arm(runs, f"tie{arm}", arm, report, cfg, pin, cfg_sha=sha, manifest_sha=msha)
    arm_runs = {"A": "tieA", "B": "tieB", "C": "tieC"}
    top = {"state": "tinker://fake/tieA/state", "sampler": "tinker://fake/tieA/sampler", "spec": {"format": "bare", "method": "votes"}, "arm": "A", "run_id": "tieA"}
    R5.pin_pick_path(runs, pin).write_text(json.dumps({"outcome": "PLAN_B", "run_id": "real-pick", "heldout_sha256": pin,
                                                       "arm_runs": arm_runs, "data_manifest_sha256": msha}), encoding="utf-8")
    assert R5._named_first_pick_problem(runs, pin, "other-pick") is not None
    assert R5._named_first_pick_problem(runs, pin, "real-pick") is None
    _hand_run(runs, "other-pick",
              {"exit_code": 0, "mode": "run5-pick", "free_tier": True, "run_id": "other-pick",
               "run5": {"pick": {"outcome": "PLAN_B", "top_rec": top, "arm_runs": arm_runs, "data_manifest_sha256": msha}}},
              {"config_sha256": sha, "run5": {"data_manifest_sha256": msha, "heldout": cfg["run5"]["heldout"],
                                               "pick": {"arm_runs": arm_runs, "outcome": "PLAN_B"}}})
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "other-pick", run_id="c2-r5-tiepb")
    assert code == TR.EXIT_REFUSED and not b.opened and not d.exists()
    assert not list(tmp_path.glob("c2_run5_pin_planb_*.json"))
    bkey = "cd" * 32
    R5.pin_planb_path(runs, pin).write_text(json.dumps({"outcome": "PLAN_B", "pick_run": "real-pick", "heldout_sha256": pin}), encoding="utf-8")
    R5.bakeoff_pick_path(runs, bkey).write_text(json.dumps({"outcome": "PLAN_B", "bakeoff_key": bkey}), encoding="utf-8")
    _hand_run(runs, "other-pb",
              {"exit_code": 0, "mode": "run5-planb", "free_tier": True, "run_id": "other-pb",
               "run5": {"report": rep(), "spec": {"format": "bare", "method": "votes"}, "arm": "A", "t_lofo": 0.5,
                        "state": "tinker://fake/tieA/state", "sampler": "tinker://fake/tieA/sampler",
                        "from_pick": "other-pick", "bakeoff_key": bkey, "data_manifest_sha256": msha, "arm_runs": arm_runs}},
              {"config_sha256": sha, "run5": {"bakeoff_key": bkey, "data_manifest_sha256": msha, "arm_runs": arm_runs, "from_pick": "other-pick"}})
    b2 = R5Backend()
    code, d2, err, _ = run_main(tmp_path, cfg, b2, "--mode", "run5-pick", "--planb-run", "other-pb", run_id="c2-r5-tiere")
    assert code == TR.EXIT_REFUSED and not b2.opened and not d2.exists()
    assert not list(tmp_path.glob("c2_heldout_read_*.json"))


def test_history_matches_heldout_pin_after_pin_records_are_deleted(tmp_path):
    """Deleting the pin records does not reopen a pick when a run folder still records that pin. The client does not open."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    sha = _cfg_sha(tmp_path, cfg, "cfg-hpin.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    for arm in "ABC":
        _fake_arm(runs, f"hp{arm}", arm, rep(hard6_ba=0.5, worst3_ba=0.5, dev_abstain=0.5), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    _hand_run(runs, "old-stop",
              {"exit_code": 0, "mode": "run5-pick", "free_tier": True, "run_id": "old-stop",
               "run5": {"mode": "run5-pick", "pick": {"outcome": "STOP"}, "heldout": {"file": "heldout_run5.jsonl", "sha256": pin}}},
              {"config_sha256": sha, "run5": {"mode": "run5-pick", "bakeoff_key": "d" * 64,
                                               "heldout": {"file": "heldout_run5.jsonl", "sha256": pin}}})
    (runs / "old-stop" / "run5_decision.json").write_text(json.dumps({
        "kind": "pick", "heldout_sha256": pin, "outcome": "STOP", "run_id": "old-stop", "bakeoff_key": "d" * 64}), encoding="utf-8")
    assert not list(tmp_path.glob("c2_run5_pin_*.json"))
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", "A=hpA,B=hpB,C=hpC", run_id="c2-r5-hpin")
    assert code == TR.EXIT_REFUSED and not b.opened and not d.exists()
    assert "an earlier decision for this held-out pin already exists: deleting the pin records does not reopen it" in err, err
    assert not list(tmp_path.glob("c2_run5_pin_pick_*.json"))


def test_pick_refuses_arms_that_recorded_different_canonical_configs(tmp_path):
    """A pick is refused when the arm records do not share one canonical config sha. The client does not open and no pick record is written."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    sha = _cfg_sha(tmp_path, cfg, "cfg-canon.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    for arm in "ABC":
        _fake_arm(runs, f"cn{arm}", arm, rep(), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    recp = R5.arm_done_path(runs, pin, "C")
    done = json.loads(recp.read_text(encoding="utf-8"))
    done["config_sha256"] = "c" * 64
    recp.write_text(json.dumps(done), encoding="utf-8")
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", "A=cnA,B=cnB,C=cnC", run_id="c2-r5-canon")
    assert code == TR.EXIT_REFUSED and not b.opened and not d.exists()
    assert not list(tmp_path.glob("c2_run5_pin_pick_*.json"))


def test_load_data5_parses_the_bytes_that_were_hashed(tmp_path):
    """L4: load_data5 parses the bytes it hashed. A swap after that read must not be loaded."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    train = data_dir / "train.jsonl"
    original = train.read_bytes()
    want = [json.loads(line)["id"] for line in original.decode("utf-8").splitlines() if line.strip()]
    swapped = json.dumps({"id": "swapped", "split": "train", "truth": "LEAK"}) + "\n"
    real_read = Path.read_bytes

    def hooked(self, *a, **k):
        data = real_read(self, *a, **k)
        if Path(self).name == "train.jsonl" and Path(self).parent == data_dir:
            train.write_bytes(swapped.encode("utf-8"))
        return data

    Path.read_bytes = hooked
    try:
        data = R5.load_data5(TR, data_dir, cfg)
    finally:
        Path.read_bytes = real_read
    assert [it["id"] for it in data["train"]] == want
    assert "swapped" not in [it["id"] for it in data["train"]]


def test_arm_history_blocks_after_pin_records_are_deleted(tmp_path):
    """The arm history-pin call is the first refusal when pin records are gone but a run folder still records the pin."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    runs = tmp_path / "runs"
    _hand_run(runs, "old-stop",
              {"exit_code": 0, "mode": "run5-pick", "free_tier": True, "run_id": "old-stop",
               "run5": {"mode": "run5-pick", "pick": {"outcome": "STOP"}, "heldout": {"sha256": pin}}},
              {"config_sha256": "a" * 64, "run5": {"mode": "run5-pick", "heldout": {"file": "heldout_run5.jsonl", "sha256": pin}}})
    (runs / "old-stop" / "run5_decision.json").write_text(json.dumps({
        "kind": "pick", "heldout_sha256": pin, "outcome": "STOP", "run_id": "old-stop"}), encoding="utf-8")
    assert not list(tmp_path.glob("c2_run5_pin_*.json"))
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-armhist")
    assert code == TR.EXIT_REFUSED and "pin records does not reopen" in err and not b.opened and not d.exists()
    assert not list(tmp_path.glob("c2_run5_arm_*.json"))


def test_plan_b_refuses_arms_absent_from_the_completed_arm_record(tmp_path):
    """Plan B's _arms_match_done is the first refusal when the named arms have no completed-arm record. Nothing opens."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    run_id = "c2-r5-pbarm"
    cfg_path = tmp_path / f"cfg-{run_id}.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sha = TR.rw.config_sha256(cfg_path)
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    arm_runs = {"A": "pbA", "B": "pbB", "C": "pbC"}
    top = {"state": "tinker://fake/pbA/state", "sampler": "tinker://fake/pbA/sampler",
           "spec": {"format": "bare", "method": "votes"}, "arm": "A", "run_id": "pbA"}
    R5.pin_pick_path(runs, pin).write_text(json.dumps({
        "outcome": "PLAN_B", "run_id": "pb-pick", "heldout_sha256": pin,
        "arm_runs": arm_runs, "data_manifest_sha256": msha}), encoding="utf-8")
    _hand_run(runs, "pb-pick",
              {"exit_code": 0, "mode": "run5-pick", "free_tier": True, "run_id": "pb-pick",
               "run5": {"pick": {"outcome": "PLAN_B", "top_rec": top, "arm_runs": arm_runs,
                                 "data_manifest_sha256": msha, "bakeoff_key": "ab" * 32}}},
              {"config_sha256": sha, "run5": {"heldout": cfg["run5"]["heldout"], "data_manifest_sha256": msha,
                                               "pick": {"outcome": "PLAN_B", "arm_runs": arm_runs}}})
    b = R5Backend(fmt="trace")
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "pb-pick", run_id=run_id)
    assert code == TR.EXIT_REFUSED and "completed-arm record" in err and not b.opened and not d.exists()
    assert not list(tmp_path.glob("c2_run5_pin_planb_*.json"))


def test_plan_b_history_pin_blocks_a_stop_the_bakeoff_scan_misses(tmp_path):
    """Plan B pin_hist is not the bake-off scan: a STOP for this pin under another key is the first refusal."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    run_id = "c2-r5-pbpin"
    cfg_path = tmp_path / f"cfg-{run_id}.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sha = TR.rw.config_sha256(cfg_path)
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    for arm in "ABC":
        _fake_arm(runs, f"pin{arm}", arm, rep(), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    arm_runs = {"A": "pinA", "B": "pinB", "C": "pinC"}
    top = {"state": "tinker://fake/pinA/state", "sampler": "tinker://fake/pinA/sampler",
           "spec": {"format": "bare", "method": "votes"}, "arm": "A", "run_id": "pinA"}
    bkey = "cd" * 32
    R5.pin_pick_path(runs, pin).write_text(json.dumps({
        "outcome": "PLAN_B", "run_id": "pin-pick", "heldout_sha256": pin,
        "arm_runs": arm_runs, "data_manifest_sha256": msha, "bakeoff_key": bkey}), encoding="utf-8")
    _hand_run(runs, "pin-pick",
              {"exit_code": 0, "mode": "run5-pick", "free_tier": True, "run_id": "pin-pick",
               "run5": {"pick": {"outcome": "PLAN_B", "top_rec": top, "arm_runs": arm_runs,
                                 "data_manifest_sha256": msha, "bakeoff_key": bkey},
                        "heldout": {"file": "heldout_run5.jsonl", "sha256": pin}}},
              {"config_sha256": sha, "run5": {"heldout": cfg["run5"]["heldout"], "data_manifest_sha256": msha,
                                               "bakeoff_key": bkey, "pick": {"outcome": "PLAN_B", "arm_runs": arm_runs}}})
    _hand_run(runs, "pin-stop",
              {"exit_code": 0, "mode": "run5-pick", "free_tier": True, "run_id": "pin-stop",
               "run5": {"mode": "run5-pick", "pick": {"outcome": "STOP", "bakeoff_key": "e" * 64},
                        "heldout": {"file": "heldout_run5.jsonl", "sha256": pin}, "bakeoff_key": "e" * 64}},
              {"config_sha256": sha, "run5": {"mode": "run5-pick", "bakeoff_key": "e" * 64,
                                               "heldout": {"file": "heldout_run5.jsonl", "sha256": pin},
                                               "pick": {"outcome": "STOP"}}})
    (runs / "pin-stop" / "run5_decision.json").write_text(json.dumps({
        "kind": "pick", "heldout_sha256": pin, "outcome": "STOP", "run_id": "pin-stop", "bakeoff_key": "e" * 64}), encoding="utf-8")
    b = R5Backend(fmt="trace")
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "pin-pick", run_id=run_id)
    assert code == TR.EXIT_REFUSED and "pin records does not reopen" in err and not b.opened and not d.exists()
    assert not list(tmp_path.glob("c2_run5_pin_planb_*.json"))


def test_deleting_the_beside_arm_record_does_not_reopen_the_arm(tmp_path):
    """Deleting the beside arm record does not let that arm run again. A crash after the marker leaves no exit-0 finish, so only the marker blocks the rerun. The client does not open."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    real = R5._dev_persist

    def killed(*a, **k):
        raise RuntimeError("crash after the marker")

    R5._dev_persist = killed
    try:
        code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-keep")
    finally:
        R5._dev_persist = real
    assert code != TR.EXIT_OK
    assert (d / "run5_dev_seen.json").is_file()
    fin = d / "final.json"
    if fin.is_file() and not fin.is_symlink():
        obj = json.loads(fin.read_text(encoding="utf-8"))
        if isinstance(obj, dict) and obj.get("exit_code") == 0:
            obj["exit_code"] = 1
            fin.write_text(json.dumps(obj), encoding="utf-8")
    assert not fin.is_file() or json.loads(fin.read_text(encoding="utf-8")).get("exit_code") != 0
    for path in tmp_path.glob("c2_run5_arm_A_*.json"):
        path.unlink()
    b = R5Backend()
    code, d2, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-keep2")
    assert code == TR.EXIT_REFUSED and R5.ARM_USED in err and not b.opened and not d2.exists()
    b3 = R5Backend(fmt="trace")
    code, _, err, _ = run_main(tmp_path, cfg, b3, "--mode", "run5-arm", "--arm", "B", run_id="c2-r5-keepb")
    assert code == TR.EXIT_OK, err


def test_arm_folder_evidence_blocks_a_rerun_and_a_crash_does_not(tmp_path):
    """Exit 0 or the in-folder marker blocks; a nonzero exit or a crash before Dev does not. Match recorded pin and arm."""
    pin, other = "ab" * 32, "cd" * 32
    runs = tmp_path / "runs"
    runs.mkdir()
    crash = runs / "crashA"
    crash.mkdir()
    (crash / "prereg.json").write_text(json.dumps({
        "mode": "run5-arm", "run5": {"mode": "run5-arm", "arm": "A", "heldout": {"sha256": pin}}}), encoding="utf-8")
    assert R5._prior_arm_run_problem(runs, pin, "A") is None
    done = runs / "doneA"
    done.mkdir()
    (done / "prereg.json").write_text(json.dumps({
        "mode": "run5-arm", "run5": {"mode": "run5-arm", "arm": "A", "heldout": {"sha256": pin}}}), encoding="utf-8")
    (done / "final.json").write_text(json.dumps({"exit_code": 0, "mode": "run5-arm", "run5": {"arm": "A"}}), encoding="utf-8")
    why = R5._prior_arm_run_problem(runs, pin, "A")
    assert why == R5.ARM_USED
    nz = runs / "nzB"
    nz.mkdir()
    (nz / "prereg.json").write_text(json.dumps({
        "mode": "run5-arm", "run5": {"mode": "run5-arm", "arm": "B", "heldout": {"sha256": pin}}}), encoding="utf-8")
    (nz / "final.json").write_text(json.dumps({"exit_code": 1, "mode": "run5-arm", "run5": {"arm": "B"}}), encoding="utf-8")
    assert R5._prior_arm_run_problem(runs, pin, "B") is None
    assert R5._prior_arm_run_problem(runs, other, "A") is None
    named = runs / pin
    named.mkdir()
    (named / "final.json").write_text(json.dumps({"exit_code": 0, "mode": "run5-arm", "run5": {"arm": "C"}}), encoding="utf-8")
    (named / "prereg.json").write_text(json.dumps({
        "mode": "run5-arm", "run5": {"mode": "run5-arm", "arm": "C", "heldout": {"sha256": other}}}), encoding="utf-8")
    assert R5._prior_arm_run_problem(runs, pin, "C") is None
    seen = runs / "seenB"
    seen.mkdir()
    (seen / "prereg.json").write_text(json.dumps({
        "mode": "run5-arm", "run5": {"mode": "run5-arm", "arm": "B", "heldout": {"sha256": pin}}}), encoding="utf-8")
    (seen / "run5_dev_seen.json").write_text(json.dumps({"dev_seen": True, "arm": "B", "heldout_sha256": pin}), encoding="utf-8")
    assert R5._prior_arm_run_problem(runs, pin, "B") == R5.ARM_USED
    (seen / "run5_dev_seen.json").write_text("{", encoding="utf-8")
    assert R5._prior_arm_run_problem(runs, pin, "C") == "the history cannot be read"


def test_arm_runs_that_share_a_canonical_config_are_one_bakeoff(tmp_path):
    """Different raw config spellings are one bake-off when the arm records share one canonical config sha."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    cfg_path = tmp_path / "cfg-canon-spell.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sha = TR.rw.config_sha256(cfg_path)
    canon = R5._config_content_sha(cfg_path)
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    raws = {"A": "11" * 32, "B": "22" * 32, "C": "33" * 32}
    for arm in "ABC":
        _fake_arm(runs, f"sp{arm}", arm, rep(hard6_ba=0.5, worst3_ba=0.5, dev_abstain=0.5), cfg, pin,
                  cfg_sha=raws[arm], manifest_sha=msha)
    spec = "A=spA,B=spB,C=spC"
    recs, why = R5.read_arm_runs(TR, runs, spec, cfg, "ff" * 32, canon)
    assert why is None and set(recs) == {"A", "B", "C"}
    recs, why = R5.read_arm_runs(TR, runs, spec, cfg, raws["A"], "d" * 64)
    assert recs is None and "another config" in why
    code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-spellpick")
    assert code == TR.EXIT_OK, err
    assert "config hash" not in err and "another config" not in err
    assert _final(d)["run5"]["pick"]["outcome"] == "STOP"
    recp = R5.arm_done_path(runs, pin, "C")
    done = json.loads(recp.read_text(encoding="utf-8"))
    done["config_sha256"] = "c" * 64
    recp.write_text(json.dumps(done), encoding="utf-8")
    recs, why = R5.read_arm_runs(TR, runs, spec, cfg, sha, canon)
    assert recs is None and "config hash" in why


def test_retest_must_name_the_planb_run_in_the_pin_record(tmp_path):
    """The re-test is refused when it is not the planb_run named in the pin's plan-B record. Nothing opens."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    run_id = "c2-r5-renamed"
    cfg_path = tmp_path / f"cfg-{run_id}.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sha = TR.rw.config_sha256(cfg_path)
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    for arm in "ABC":
        _fake_arm(runs, f"re{arm}", arm, rep(), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    arm_runs = {"A": "reA", "B": "reB", "C": "reC"}
    bkey = "ef" * 32
    R5.pin_pick_path(runs, pin).write_text(json.dumps({
        "outcome": "PLAN_B", "run_id": "real-pick", "heldout_sha256": pin, "arm_runs": arm_runs}), encoding="utf-8")
    R5.pin_planb_path(runs, pin).write_text(json.dumps({
        "outcome": "PLAN_B", "pick_run": "real-pick", "planb_run": "the-real-pb", "heldout_sha256": pin}), encoding="utf-8")
    R5.bakeoff_pick_path(runs, bkey).write_text(json.dumps({"outcome": "PLAN_B", "bakeoff_key": bkey}), encoding="utf-8")
    assert R5._named_planb_run_problem(runs, pin, "the-real-pb") is None
    assert R5._named_planb_run_problem(runs, pin, "other-pb")
    _hand_run(runs, "other-pb",
              {"exit_code": 0, "mode": "run5-planb", "free_tier": True, "run_id": "other-pb",
               "run5": {"report": rep(hard6_ba=0.5), "spec": {"format": "bare", "method": "votes"}, "arm": "A", "t_lofo": 0.5,
                        "state": "tinker://fake/reA/state", "sampler": "tinker://fake/reA/sampler",
                        "from_pick": "real-pick", "bakeoff_key": bkey, "data_manifest_sha256": msha, "arm_runs": arm_runs}},
              {"config_sha256": sha, "run5": {"bakeoff_key": bkey, "data_manifest_sha256": msha, "arm_runs": arm_runs,
                                               "from_pick": "real-pick"}})
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--planb-run", "other-pb", run_id=run_id)
    assert code == TR.EXIT_REFUSED and "other than this held-out pin's plan B" in err and not b.opened and not d.exists()
    assert not list(tmp_path.glob("c2_heldout_read_*.json"))


def test_the_dev_marker_is_one_atomic_write(tmp_path):
    """The dev-seen marker appears with its full bytes via os.link, or not at all. A failed link leaves no marker and no temp."""
    run = tmp_path / "run"
    run.mkdir()
    body = {"arm": "A", "run_id": "r", "dev_seen": True, "heldout_sha256": "ab" * 32}
    raw = json.dumps(body).encode("utf-8")
    seen = {}
    real_link = os.link

    def spy(src, dst, *a, **k):
        seen["bytes"] = Path(src).read_bytes()
        seen["dst_before"] = os.path.lexists(dst)
        return real_link(src, dst, *a, **k)

    os.link = spy
    try:
        R5._write_dev_seen_marker(run, body)
    finally:
        os.link = real_link
    path = run / "run5_dev_seen.json"
    assert seen["bytes"] == raw and seen["dst_before"] is False
    assert path.is_file() and not path.is_symlink() and path.read_bytes() == raw
    assert not list(run.glob(".run5_dev_seen.json.*"))
    with pytest.raises(OSError):
        R5._write_dev_seen_marker(run, {"arm": "B", "dev_seen": True})
    assert path.read_bytes() == raw
    other = tmp_path / "other"
    other.mkdir()

    def boom(src, dst, *a, **k):
        seen["boom_bytes"] = Path(src).read_bytes()
        raise FileExistsError("exists")

    os.link = boom
    try:
        with pytest.raises(FileExistsError):
            R5._write_dev_seen_marker(other, body)
    finally:
        os.link = real_link
    assert seen["boom_bytes"] == raw
    assert not (other / "run5_dev_seen.json").exists()
    assert not list(other.glob(".run5_dev_seen.json.*"))


def test_the_rescan_excludes_the_racers_own_folder_by_resolved_path(tmp_path):
    """The dev-seen re-scan skips this racer by resolved path, including a differently named symlink to that folder."""
    pin = "ab" * 32
    runs = tmp_path / "runs"
    runs.mkdir()
    own = runs / "racer"
    own.mkdir()
    (own / "run5_dev_seen.json").write_text(json.dumps({"dev_seen": True, "arm": "A", "heldout_sha256": pin}), encoding="utf-8")
    alias = runs / "alias"
    alias.symlink_to(own, target_is_directory=True)
    assert R5._marker_scan_problem(runs, pin, "A", Path(os.path.realpath(own))) is None
    assert R5._marker_scan_problem(runs, pin, "A") == "the history cannot be read"


def test_a_second_racer_makes_no_dev_calls_when_the_first_already_showed_dev(tmp_path):
    """Both runs finish Dev compute. The first shows Dev; its beside record is deleted; the second, already past the pre-Dev check, loses the re-scan and persists no Dev.
    A 3-racer deletion does the same: at most one run per (pin, arm) persists Dev, and a refused run persists none."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    real = R5._record_dev_shown
    state = {"ran": False}

    def wrapped(TR_, ctx, spec):
        if not state["ran"] and Path(ctx.run_dir).name == "c2-r5-race2":
            state["ran"] = True
            code1, d1, err1, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-race1")
            state["c1"], state["d1"], state["e1"] = code1, d1, err1
            for path in tmp_path.glob("c2_run5_arm_A_*.json"):
                path.unlink()
        return real(TR_, ctx, spec)

    R5._record_dev_shown = wrapped
    try:
        code, d2, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-race2")
    finally:
        R5._record_dev_shown = real
    assert state["ran"] is True and state["c1"] == TR.EXIT_OK, state.get("e1")
    assert (state["d1"] / "run5_dev_rows_armA.json").is_file() and (state["d1"] / "run5_dev_seen.json").is_file()
    assert code != TR.EXIT_OK and R5.ARM_USED in err
    assert not (d2 / "run5_dev_seen.json").exists() and not (d2 / "run5_dev_rows_armA.json").exists()
    beside = R5.arm_done_path(tmp_path / "runs", pin, "A")
    assert not (beside.is_file() and not beside.is_symlink() and json.loads(beside.read_text(encoding="utf-8")).get("run_id") == "c2-r5-race2")
    text = (d2 / "metrics.jsonl").read_text(encoding="utf-8") if (d2 / "metrics.jsonl").is_file() else ""
    assert '"kind": "run5_dev"' not in text and '"kind":"run5_dev"' not in text
    if (d2 / "final.json").is_file():
        r = _final(d2).get("run5") or {}
        assert "report" not in r and "S" not in r and "dev_gate" not in r and "t_lofo" not in r
    assert len(list((tmp_path / "runs").glob("*/run5_dev_rows_armA.json"))) == 1
    tri = tmp_path / "tri"
    tri.mkdir()
    data_dir, pin = make_data(tri)
    cfg = cfg5(pin)
    results = {}

    def nested(TR_, ctx, spec):
        name = Path(ctx.run_dir).name
        child = {"c2-r5-r2": "c2-r5-r1", "c2-r5-r1": "c2-r5-r0"}.get(name)
        if child and child not in results:
            code_c, d_c, err_c, _ = run_main(tri, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id=child)
            results[child] = (code_c, d_c, err_c)
            for path in tri.glob("c2_run5_arm_A_*.json"):
                path.unlink()
        return real(TR_, ctx, spec)

    R5._record_dev_shown = nested
    try:
        code2, d2b, err2, _ = run_main(tri, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-r2")
    finally:
        R5._record_dev_shown = real
    results["c2-r5-r2"] = (code2, d2b, err2)
    c0, d0, e0 = results["c2-r5-r0"]
    assert c0 == TR.EXIT_OK, e0
    assert (d0 / "run5_dev_rows_armA.json").is_file()
    for name in ("c2-r5-r1", "c2-r5-r2"):
        c, d, e = results[name]
        assert c != TR.EXIT_OK, (name, e)
        assert not (d / "run5_dev_rows_armA.json").exists(), name
        blob = (d / "metrics.jsonl").read_text(encoding="utf-8") if (d / "metrics.jsonl").is_file() else ""
        assert '"kind": "run5_dev"' not in blob
    assert len(list((tri / "runs").glob("*/run5_dev_rows_armA.json"))) == 1


def test_write_then_check_refuses_the_racer_paused_at_its_marker(tmp_path):
    """The beside-record link is the arbiter and happens before the re-scan. run1 is inside that link while run0 shows Dev; the beside record is then deleted. run1's re-scan refuses and run1 persists no Dev. A check-then-link reorder lets run1 persist Dev too."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    real_write = TR.write_heldout_read
    state = {"ran": False, "code0": None, "err0": "", "d0": None}

    def wrapped(path, body):
        rid = body.get("run_id") if isinstance(body, dict) else None
        if not state["ran"] and Path(path).name.startswith("c2_run5_arm_A_") and rid == "c2-r5-wt1":
            state["ran"] = True
            code0, d0, err0, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-wt0")
            state["code0"], state["err0"], state["d0"] = code0, err0, d0
            for path in tmp_path.glob("c2_run5_arm_A_*.json"):
                path.unlink()
        return real_write(path, body)

    TR.write_heldout_read = wrapped
    try:
        code, d1, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-wt1")
    finally:
        TR.write_heldout_read = real_write
    assert state["ran"] is True
    assert state["code0"] == TR.EXIT_OK, state["err0"]
    assert (state["d0"] / "run5_dev_seen.json").is_file() and (state["d0"] / "run5_dev_rows_armA.json").is_file()
    assert code != TR.EXIT_OK and R5.ARM_USED in err, err
    assert not (d1 / "run5_dev_seen.json").exists() and not (d1 / "run5_dev_rows_armA.json").exists()
    beside = R5.arm_done_path(tmp_path / "runs", pin, "A")
    assert not (beside.is_file() and not beside.is_symlink() and json.loads(beside.read_text(encoding="utf-8")).get("run_id") == "c2-r5-wt1")
    text = (d1 / "metrics.jsonl").read_text(encoding="utf-8") if (d1 / "metrics.jsonl").is_file() else ""
    assert '"kind": "run5_dev"' not in text
    if (d1 / "final.json").is_file():
        r = _final(d1).get("run5") or {}
        assert "report" not in r and "dev_gate" not in r and "t_lofo" not in r
    assert len(list((tmp_path / "runs").glob("*/run5_dev_rows_armA.json"))) == 1


def test_retest_refuses_when_named_arms_have_no_completed_record(tmp_path):
    """The re-test's _arms_match_done is the first refusal when the named arms have no completed-arm record. Nothing opens."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    run_id = "c2-r5-rearms"
    cfg_path = tmp_path / f"cfg-{run_id}.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sha = TR.rw.config_sha256(cfg_path)
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    runs.mkdir()
    arm_runs = {"A": "raA", "B": "raB", "C": "raC"}
    bkey = "ab" * 32
    R5.pin_pick_path(runs, pin).write_text(json.dumps({
        "outcome": "PLAN_B", "run_id": "real-pick", "heldout_sha256": pin, "arm_runs": arm_runs}), encoding="utf-8")
    R5.pin_planb_path(runs, pin).write_text(json.dumps({
        "outcome": "PLAN_B", "pick_run": "real-pick", "planb_run": "the-pb", "heldout_sha256": pin}), encoding="utf-8")
    R5.bakeoff_pick_path(runs, bkey).write_text(json.dumps({"outcome": "PLAN_B", "bakeoff_key": bkey}), encoding="utf-8")
    _hand_run(runs, "the-pb",
              {"exit_code": 0, "mode": "run5-planb", "free_tier": True, "run_id": "the-pb",
               "run5": {"report": rep(hard6_ba=0.5), "spec": {"format": "bare", "method": "votes"}, "arm": "A", "t_lofo": 0.5,
                        "state": "tinker://fake/s", "sampler": "tinker://fake/sa",
                        "from_pick": "real-pick", "bakeoff_key": bkey, "data_manifest_sha256": msha, "arm_runs": arm_runs}},
              {"config_sha256": sha, "run5": {"bakeoff_key": bkey, "data_manifest_sha256": msha, "arm_runs": arm_runs,
                                               "from_pick": "real-pick", "heldout": cfg["run5"]["heldout"]}})
    args = types.SimpleNamespace(mode="run5-pick", planb_run="the-pb", pick_run=None, arm_runs=None, arm=None,
                                 config=cfg_path, data_dir=str(data_dir), paid=False, free_tier=True)
    why, rec = R5.start_check(TR, runs, args, cfg)
    assert why and "completed-arm record" in why and rec is None
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--planb-run", "the-pb", run_id=run_id)
    assert code == TR.EXIT_REFUSED and "completed-arm record" in err and not b.opened and not d.exists()


def test_retest_first_pick_tie_refuses_before_anything_opens(tmp_path):
    """The re-test's first-pick tie is the first refusal when from_pick is not this pin's first pick. Nothing opens."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    run_id = "c2-r5-retie"
    cfg_path = tmp_path / f"cfg-{run_id}.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sha = TR.rw.config_sha256(cfg_path)
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    for arm in "ABC":
        _fake_arm(runs, f"rt{arm}", arm, rep(), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    arm_runs = {"A": "rtA", "B": "rtB", "C": "rtC"}
    bkey = "cd" * 32
    R5.pin_pick_path(runs, pin).write_text(json.dumps({
        "outcome": "PLAN_B", "run_id": "real-pick", "heldout_sha256": pin, "arm_runs": arm_runs}), encoding="utf-8")
    R5.pin_planb_path(runs, pin).write_text(json.dumps({
        "outcome": "PLAN_B", "pick_run": "real-pick", "planb_run": "tie-pb", "heldout_sha256": pin}), encoding="utf-8")
    R5.bakeoff_pick_path(runs, bkey).write_text(json.dumps({"outcome": "PLAN_B", "bakeoff_key": bkey}), encoding="utf-8")
    _hand_run(runs, "tie-pb",
              {"exit_code": 0, "mode": "run5-planb", "free_tier": True, "run_id": "tie-pb",
               "run5": {"report": rep(hard6_ba=0.5), "spec": {"format": "bare", "method": "votes"}, "arm": "A", "t_lofo": 0.5,
                        "state": "tinker://fake/s", "sampler": "tinker://fake/sa",
                        "from_pick": "other-pick", "bakeoff_key": bkey, "data_manifest_sha256": msha, "arm_runs": arm_runs}},
              {"config_sha256": sha, "run5": {"bakeoff_key": bkey, "data_manifest_sha256": msha, "arm_runs": arm_runs,
                                               "from_pick": "other-pick", "heldout": cfg["run5"]["heldout"]}})
    args = types.SimpleNamespace(mode="run5-pick", planb_run="tie-pb", pick_run=None, arm_runs=None, arm=None,
                                 config=cfg_path, data_dir=str(data_dir), paid=False, free_tier=True)
    why, rec = R5.start_check(TR, runs, args, cfg)
    assert why and "first pick" in why and rec is None
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--planb-run", "tie-pb", run_id=run_id)
    assert code == TR.EXIT_REFUSED and "first pick" in err and not b.opened and not d.exists()


def test_a_malformed_dev_marker_refuses_the_arm(tmp_path):
    """A dev-seen marker that is not a finished shape is the first refusal. Nothing opens."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    runs = tmp_path / "runs"
    runs.mkdir()
    bad = runs / "partialA"
    bad.mkdir()
    (bad / "prereg.json").write_text(json.dumps({
        "mode": "run5-arm", "run5": {"mode": "run5-arm", "arm": "A", "heldout": {"sha256": pin}}}), encoding="utf-8")
    (bad / "run5_dev_seen.json").write_text(json.dumps({"dev_seen": True}), encoding="utf-8")
    assert R5._arm_folder_blocks(bad, pin, "A") == "the history cannot be read"
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-badmark")
    assert code == TR.EXIT_REFUSED and "the history cannot be read" in err and not b.opened and not d.exists()


def test_exit_zero_of_another_mode_does_not_block_the_arm(tmp_path):
    """An exit-0 folder that is not run5-arm does not block, even with this pin and arm. Only the mode term keeps it open."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    runs = tmp_path / "runs"
    runs.mkdir()
    other = runs / "not-an-arm"
    other.mkdir()
    (other / "final.json").write_text(json.dumps({
        "exit_code": 0, "mode": "run4", "run5": {"arm": "A", "heldout_sha256": pin}}), encoding="utf-8")
    (other / "prereg.json").write_text(json.dumps({
        "mode": "run4", "run5": {"arm": "A", "heldout": {"sha256": pin}}}), encoding="utf-8")
    assert R5._arm_folder_blocks(other, pin, "A") is None
    assert R5._prior_arm_run_problem(runs, pin, "A") is None
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-notarm")
    assert code == TR.EXIT_OK, err


def test_a_symlinked_dev_marker_refuses_the_arm(tmp_path):
    """A symlinked dev-seen marker is unreadable evidence. The arm does not open."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    runs = tmp_path / "runs"
    runs.mkdir()
    folder = runs / "linkmark"
    folder.mkdir()
    (folder / "prereg.json").write_text("{}", encoding="utf-8")
    target = tmp_path / "marker-target.json"
    target.write_text(json.dumps({"dev_seen": True, "arm": "B", "heldout_sha256": "cd" * 32}), encoding="utf-8")
    (folder / "run5_dev_seen.json").symlink_to(target)
    obj, why = R5._read_json_evidence(folder / "run5_dev_seen.json")
    assert obj is None and why == "the history cannot be read"
    assert R5._prior_arm_run_problem(runs, pin, "A") == "the history cannot be read"
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-linkmark")
    assert code == TR.EXIT_REFUSED and "the history cannot be read" in err and not b.opened and not d.exists()


def test_plan_b_bakeoff_record_refuses_a_second_pass_without_a_history_folder(tmp_path):
    """The plan-B bake-off record is the first refusal when no plan-B run folder remains. Nothing opens."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    run_id = "c2-r5-pbbake"
    cfg_path = tmp_path / f"cfg-{run_id}.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sha = TR.rw.config_sha256(cfg_path)
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    for arm in "ABC":
        _fake_arm(runs, f"bk{arm}", arm, rep(), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    arm_runs = {"A": "bkA", "B": "bkB", "C": "bkC"}
    bkey = R5.bakeoff_key(arm_runs, sha, msha)
    top = {"state": "tinker://fake/bkA/state", "sampler": "tinker://fake/bkA/sampler",
           "spec": {"format": "bare", "method": "votes"}, "arm": "A", "run_id": "bkA"}
    R5.pin_pick_path(runs, pin).write_text(json.dumps({
        "outcome": "PLAN_B", "run_id": "bake-pick", "heldout_sha256": pin,
        "arm_runs": arm_runs, "data_manifest_sha256": msha, "bakeoff_key": bkey}), encoding="utf-8")
    R5.planb_bakeoff_path(runs, bkey).write_text(json.dumps({"bakeoff_key": bkey, "outcome": "PLAN_B"}), encoding="utf-8")
    _hand_run(runs, "bake-pick",
              {"exit_code": 0, "mode": "run5-pick", "free_tier": True, "run_id": "bake-pick",
               "run5": {"pick": {"outcome": "PLAN_B", "top_rec": top, "arm_runs": arm_runs,
                                 "data_manifest_sha256": msha, "bakeoff_key": bkey}}},
              {"config_sha256": sha, "run5": {"heldout": cfg["run5"]["heldout"], "data_manifest_sha256": msha,
                                               "bakeoff_key": bkey, "pick": {"outcome": "PLAN_B", "arm_runs": arm_runs}}})
    assert not R5.planb_record_path(runs, "bake-pick").exists()
    args = types.SimpleNamespace(mode="run5-planb", pick_run="bake-pick", planb_run=None, arm_runs=None, arm=None,
                                 config=cfg_path, data_dir=str(data_dir), paid=False, free_tier=True)
    why, rec = R5.start_check(TR, runs, args, cfg)
    assert why and "bake-off" in why and "second pass" in why and rec is None
    b = R5Backend(fmt="trace")
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "bake-pick", run_id=run_id)
    assert code == TR.EXIT_REFUSED and "bake-off" in why and "second pass" in err and not b.opened and not d.exists()


def test_retest_history_refuses_after_the_retest_record_is_deleted(tmp_path):
    """retest_hist is the first refusal when an earlier re-test folder remains and the beside re-test record is gone. Nothing opens."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    run_id = "c2-r5-rehist"
    cfg_path = tmp_path / f"cfg-{run_id}.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    sha = TR.rw.config_sha256(cfg_path)
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    for arm in "ABC":
        _fake_arm(runs, f"rh{arm}", arm, rep(), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    arm_runs = {"A": "rhA", "B": "rhB", "C": "rhC"}
    bkey = "ef" * 32
    R5.pin_pick_path(runs, pin).write_text(json.dumps({
        "outcome": "PLAN_B", "run_id": "real-pick", "heldout_sha256": pin, "arm_runs": arm_runs}), encoding="utf-8")
    R5.pin_planb_path(runs, pin).write_text(json.dumps({
        "outcome": "PLAN_B", "pick_run": "real-pick", "planb_run": "fresh-pb", "heldout_sha256": pin}), encoding="utf-8")
    R5.bakeoff_pick_path(runs, bkey).write_text(json.dumps({"outcome": "PLAN_B", "bakeoff_key": bkey}), encoding="utf-8")
    _hand_run(runs, "old-retest",
              {"exit_code": 0, "mode": "run5-pick", "free_tier": True, "run_id": "old-retest",
               "run5": {"mode": "run5-pick", "bakeoff_key": bkey,
                        "pick": {"outcome": "STOP", "planb_run": "old-pb", "bakeoff_key": bkey}}},
              {"config_sha256": sha, "run5": {"mode": "run5-pick", "bakeoff_key": bkey,
                                               "pick": {"planb_run": "old-pb", "bakeoff_key": bkey}}})
    (runs / "old-retest" / "run5_decision.json").write_text(json.dumps({
        "kind": "retest", "heldout_sha256": pin, "outcome": "STOP", "run_id": "old-retest", "bakeoff_key": bkey}), encoding="utf-8")
    _hand_run(runs, "fresh-pb",
              {"exit_code": 0, "mode": "run5-planb", "free_tier": True, "run_id": "fresh-pb",
               "run5": {"report": rep(hard6_ba=0.5), "spec": {"format": "bare", "method": "votes"}, "arm": "A", "t_lofo": 0.5,
                        "state": "tinker://fake/s", "sampler": "tinker://fake/sa",
                        "from_pick": "real-pick", "bakeoff_key": bkey, "data_manifest_sha256": msha, "arm_runs": arm_runs}},
              {"config_sha256": sha, "run5": {"bakeoff_key": bkey, "data_manifest_sha256": msha, "arm_runs": arm_runs,
                                               "from_pick": "real-pick", "heldout": cfg["run5"]["heldout"]}})
    assert not R5.bakeoff_retest_path(runs, bkey).exists()
    args = types.SimpleNamespace(mode="run5-pick", planb_run="fresh-pb", pick_run=None, arm_runs=None, arm=None,
                                 config=cfg_path, data_dir=str(data_dir), paid=False, free_tier=True)
    why, rec = R5.start_check(TR, runs, args, cfg)
    assert why and "earlier re-test" in why and rec is None
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--planb-run", "fresh-pb", run_id=run_id)
    assert code == TR.EXIT_REFUSED and "earlier re-test" in err and not b.opened and not d.exists()


def test_pick_refuses_an_arm_record_whose_config_sha_is_not_hex(tmp_path):
    """When the canonical config is not the match key, a non-hex arm-record sha is the first refusal. Nothing opens."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    run_id = "c2-r5-hex"
    sha = _cfg_sha(tmp_path, cfg, f"cfg-{run_id}.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    for arm in "ABC":
        _fake_arm(runs, f"hx{arm}", arm, rep(hard6_ba=0.5, worst3_ba=0.5, dev_abstain=0.5), cfg, pin, cfg_sha=sha, manifest_sha=msha)
        recp = R5.arm_done_path(runs, pin, arm)
        done = json.loads(recp.read_text(encoding="utf-8"))
        done["config_sha256"] = "not-hex"
        recp.write_text(json.dumps(done), encoding="utf-8")
    assert R5._completed_arm_problem(TR, runs, pin, "a" * 64, msha, "A", "hxA", match_canon=False) == "the arm runs did not record one canonical config"
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", "A=hxA,B=hxB,C=hxC", run_id=run_id)
    assert code == TR.EXIT_REFUSED and "canonical config" in err and not b.opened and not d.exists()


def test_named_planb_run_problem_refuses_an_unreadable_pin_record(tmp_path):
    """The load-error branch of _named_planb_run_problem returns the history refusal, not the name mismatch. Start check hits the pin chain first."""
    runs = tmp_path / "runs"
    runs.mkdir()
    pin = "ab" * 32
    path = R5.pin_planb_path(runs, pin)
    path.write_text("{", encoding="utf-8")
    assert R5._named_planb_run_problem(runs, pin, "the-pb") == "the history cannot be read"
    path.unlink()
    path.symlink_to(tmp_path / "missing-planb.json")
    assert R5._named_planb_run_problem(runs, pin, "the-pb") == "the history cannot be read"


def _no_dev_persisted(run_dir, tag="armA"):
    run_dir = Path(run_dir)
    assert not (run_dir / f"run5_dev_rows_{tag}.json").exists()
    text = (run_dir / "metrics.jsonl").read_text(encoding="utf-8") if (run_dir / "metrics.jsonl").is_file() else ""
    assert '"kind": "run5_dev"' not in text and '"kind":"run5_dev"' not in text
    if (run_dir / "final.json").is_file() and not (run_dir / "final.json").is_symlink():
        r = _final(run_dir).get("run5") or {}
        assert "report" not in r and "S" not in r and "dev_gate" not in r and "t_lofo" not in r


def test_crash_inside_dev_compute_leaves_the_arm_rerunnable(tmp_path):
    """T1: a crash inside the Dev score call, after training, leaves no beside record, marker or rows. The same arm runs again and a pick naming it works."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    real = R5.score_items

    def boom(*a, **k):
        call = a[7] if len(a) > 7 else None
        if call == "run5_dev" and Path(a[1].run_dir).name == "c2-r5-t1a":
            raise RuntimeError("crash inside Dev compute")
        return real(*a, **k)

    R5.score_items = boom
    try:
        code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t1a")
    finally:
        R5.score_items = real
    assert code != TR.EXIT_OK
    assert '"run5_step"' in (d / "metrics.jsonl").read_text(encoding="utf-8")
    assert not list(tmp_path.glob("c2_run5_arm_A_*.json"))
    assert not (d / "run5_dev_seen.json").exists()
    _no_dev_persisted(d)
    code, d2, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t1b")
    assert code == TR.EXIT_OK, err
    assert (d2 / "run5_dev_rows_armA.json").is_file() and (d2 / "run5_dev_seen.json").is_file()
    code_b, _, err_b, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "B", run_id="c2-r5-t1-armb")
    assert code_b == TR.EXIT_OK, err_b
    code_c, _, err_c, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "C", run_id="c2-r5-t1-armc")
    assert code_c == TR.EXIT_OK, err_c
    code_p, dp, err_p, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs",
                                    "A=c2-r5-t1b,B=c2-r5-t1-armb,C=c2-r5-t1-armc", run_id="c2-r5-t1pick")
    assert code_p == TR.EXIT_OK, err_p
    assert _final(dp)["run5"]["pick"]["arm_runs"]["A"] == "c2-r5-t1b"


def test_crash_after_dev_shown_counts_as_a_failed_arm(tmp_path):
    """T2: a crash inside persist leaves the beside record and marker. A re-run is ARM_USED with zero Dev calls. A pick counts the crashed arm as failed, never winner or top. Three crashed arms stop."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    real = R5._dev_persist

    def boom(*a, **k):
        raise RuntimeError("crash after Dev shown")

    R5._dev_persist = boom
    try:
        code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t2a")
    finally:
        R5._dev_persist = real
    assert code != TR.EXIT_OK
    assert (d / "run5_dev_seen.json").is_file() and list(tmp_path.glob("c2_run5_arm_A_*.json"))
    assert not (d / "run5_dev_rows_armA.json").exists()
    calls = []
    real_score = R5.score_items

    def spy(*a, **k):
        if len(a) > 7 and a[7] == "run5_dev" and Path(a[1].run_dir).name == "c2-r5-t2again":
            calls.append(1)
        return real_score(*a, **k)

    R5.score_items = spy
    b = R5Backend()
    try:
        code, d2, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t2again")
    finally:
        R5.score_items = real_score
    assert code == TR.EXIT_REFUSED and R5.ARM_USED in err and calls == [] and b.sample_calls == [] and not b.opened and not d2.exists()
    code_b, _, err_b, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "B", run_id="c2-r5-t2B")
    assert code_b == TR.EXIT_OK, err_b
    code_c, _, err_c, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "C", run_id="c2-r5-t2C")
    assert code_c == TR.EXIT_OK, err_c
    code_p, dp, err_p, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs",
                                    "A=c2-r5-t2a,B=c2-r5-t2B,C=c2-r5-t2C", run_id="c2-r5-t2pick")
    assert code_p == TR.EXIT_OK, err_p
    pk = _final(dp)["run5"]["pick"]
    assert pk["failed_arms"] == ["A"]
    assert pk["S"]["A"] is None and pk["gates"]["A"]["all_pass"] is False
    assert all(not g["pass"] for g in pk["gates"]["A"]["gates"].values())
    assert pk.get("winner") != "A" and pk.get("top") != "A"
    tri = tmp_path / "three"
    tri.mkdir()
    data_dir, pin = make_data(tri)
    cfg = cfg5(pin)
    R5._dev_persist = boom
    try:
        for arm in "ABC":
            code, d, err, _ = run_main(tri, cfg, R5Backend(fmt="trace" if arm != "A" else "bare"), "--mode", "run5-arm", "--arm", arm, run_id=f"c2-r5-t2{arm}")
            assert code != TR.EXIT_OK, err
            assert (d / "run5_dev_seen.json").is_file()
    finally:
        R5._dev_persist = real
    code_s, ds, err_s, _ = run_main(tri, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs",
                                    "A=c2-r5-t2A,B=c2-r5-t2B,C=c2-r5-t2C", run_id="c2-r5-t2stop")
    assert code_s == TR.EXIT_OK, err_s
    pk = _final(ds)["run5"]["pick"]
    assert pk["outcome"] == "STOP" and pk["failed_arms"] == ["A", "B", "C"]
    assert pk.get("winner") is None and "winner_rec" not in pk and pk.get("top") is None


def test_a_hard_kill_is_failed_when_the_lock_is_free_and_refused_when_held(tmp_path):
    """T3: delete the crashed run's final.json. A free liveness lock is a failed arm; a held lock refuses with the not-finished text."""
    import fcntl
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    real = R5._dev_persist

    def boom(*a, **k):
        raise RuntimeError("crash after Dev shown")

    R5._dev_persist = boom
    try:
        code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t3a")
    finally:
        R5._dev_persist = real
    assert code != TR.EXIT_OK and list(tmp_path.glob("c2_run5_arm_A_*.json"))
    fin = d / "final.json"
    if fin.is_file() or fin.is_symlink():
        fin.unlink()
    assert not fin.exists()
    code_b, _, err_b, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "B", run_id="c2-r5-t3B")
    assert code_b == TR.EXIT_OK, err_b
    code_c, _, err_c, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "C", run_id="c2-r5-t3C")
    assert code_c == TR.EXIT_OK, err_c
    spec = "A=c2-r5-t3a,B=c2-r5-t3B,C=c2-r5-t3C"
    fd = os.open(d / R5.ALIVE_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert R5.alive_lock_free(d) is False
        b = R5Backend()
        code, dp, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-t3held")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert code == TR.EXIT_REFUSED and "has not finished" in err and "liveness cannot be told" in err and not b.opened and not dp.exists()
    code, dp, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-t3free")
    assert code == TR.EXIT_OK, err
    pk = _final(dp)["run5"]["pick"]
    assert pk["failed_arms"] == ["A"] and pk.get("winner") != "A" and pk.get("top") != "A"


def test_the_race_loser_discards_dev_unseen(tmp_path):
    """T4: both runs finish Dev compute. run0 wins the beside link and finishes. run1 then enters the record and is refused with ARM_LOST_RACE, persisting nothing."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    real = R5._record_dev_shown
    state = {"ran": False}

    def wrapped(TR_, ctx, spec):
        if not state["ran"] and Path(ctx.run_dir).name == "c2-r5-t4lose":
            state["ran"] = True
            code0, d0, err0, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t4win")
            state["c0"], state["d0"], state["e0"] = code0, d0, err0
        return real(TR_, ctx, spec)

    R5._record_dev_shown = wrapped
    try:
        code, d1, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t4lose")
    finally:
        R5._record_dev_shown = real
    assert state["ran"] is True and state["c0"] == TR.EXIT_OK, state.get("e0")
    assert (state["d0"] / "run5_dev_rows_armA.json").is_file() and (state["d0"] / "run5_dev_seen.json").is_file()
    assert code != TR.EXIT_OK and R5.ARM_LOST_RACE in err
    assert not (d1 / "run5_dev_seen.json").exists()
    _no_dev_persisted(d1)
    if (d1 / "final.json").is_file():
        final = _final(d1)
        assert final["verdict"].startswith("INVALID")
        if "run5" in final and isinstance(final["run5"], dict):
            assert not any(k in final["run5"] for k in ("report", "dev_gate", "S", "t_lofo"))


def test_a_finished_pin_is_retired_for_good(tmp_path):
    """T6: a STOP pick writes the retirement record. Deleting the pick and bake-off records does not reopen the pin. pin_retirement returns each reason, and None when that evidence is absent."""
    crafted = tmp_path / "craft"
    runs = crafted / "runs"
    runs.mkdir(parents=True)
    pin = "ab" * 32
    assert R5.pin_retirement(TR, runs, pin) is None
    retired = R5.pin_retired_path(runs, pin)
    retired.write_text("{}", encoding="utf-8")
    assert R5.pin_retirement(TR, runs, pin) == "its retirement record is beside the runs folder"
    retired.unlink()
    assert R5.pin_retirement(TR, runs, pin) is None
    held = TR.heldout_read_path(runs, pin)
    held.write_text("{}", encoding="utf-8")
    assert R5.pin_retirement(TR, runs, pin) == "heldout_run5 was read once"
    held.unlink()
    assert R5.pin_retirement(TR, runs, pin) is None
    R5.pin_pick_path(runs, pin).write_text(json.dumps({"outcome": "STOP", "run_id": "stop-1"}), encoding="utf-8")
    assert R5.pin_retirement(TR, runs, pin) == "its pick decided"
    R5.pin_pick_path(runs, pin).unlink()
    assert R5.pin_retirement(TR, runs, pin) is None
    R5.pin_retest_path(runs, pin).write_text(json.dumps({"outcome": "WINNER", "run_id": "re-1"}), encoding="utf-8")
    assert R5.pin_retirement(TR, runs, pin) == "its pick decided"
    R5.pin_retest_path(runs, pin).unlink()
    assert R5.pin_retirement(TR, runs, pin) is None
    crash = runs / "crash-pick"
    crash.mkdir()
    (crash / "final.json").write_text(json.dumps({"exit_code": 1}), encoding="utf-8")
    R5.pin_pick_path(runs, pin).write_text(json.dumps({"outcome": "PLAN_B", "run_id": "crash-pick"}), encoding="utf-8")
    assert R5.pin_retirement(TR, runs, pin) == "its PLAN_B pick crashed"
    (crash / "final.json").write_text(json.dumps({"exit_code": 0}), encoding="utf-8")
    assert R5.pin_retirement(TR, runs, pin) is None
    R5.pin_pick_path(runs, pin).unlink()
    assert R5.pin_retirement(TR, runs, pin) is None
    pb = runs / "crash-pb"
    pb.mkdir()
    (pb / "final.json").write_text(json.dumps({"exit_code": 2}), encoding="utf-8")
    R5.pin_planb_path(runs, pin).write_text(json.dumps({"planb_run": "crash-pb", "outcome": "PLAN_B"}), encoding="utf-8")
    assert R5.pin_retirement(TR, runs, pin) == "its plan-B pass crashed"
    (pb / "final.json").write_text(json.dumps({"exit_code": 0}), encoding="utf-8")
    assert R5.pin_retirement(TR, runs, pin) is None
    R5.pin_planb_path(runs, pin).unlink()
    assert R5.pin_retirement(TR, runs, pin) is None
    R5.pin_pick_path(runs, pin).write_text("{", encoding="utf-8")
    assert R5.pin_retirement(TR, runs, pin) == "the history cannot be read"
    R5.pin_pick_path(runs, pin).unlink()
    assert R5.pin_retirement(TR, runs, pin) is None
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    sha = _cfg_sha(tmp_path, cfg, "cfg-ret.json")
    msha = R5.manifest_content_sha(data_dir)
    live = tmp_path / "runs"
    for arm in "ABC":
        _fake_arm(live, f"ret{arm}", arm, rep(hard6_ba=0.5, worst3_ba=0.5, dev_abstain=0.5), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", "A=retA,B=retB,C=retC", run_id="c2-r5-retstop")
    assert code == TR.EXIT_OK and _final(d)["run5"]["pick"]["outcome"] == "STOP", err
    rec = R5.pin_retired_path(live, pin)
    assert rec.is_file() and not rec.is_symlink()
    body = json.loads(rec.read_text(encoding="utf-8"))
    assert body["heldout_sha256"] == pin and body["outcome"] == "STOP" and body["stage"] == "pick"
    for path in list(tmp_path.glob("c2_run5_pin_pick_*.json")) + list(tmp_path.glob("c2_run5_bakeoff_*.json")) + list(tmp_path.glob("c2_run5_pin_planb_*.json")) + list(tmp_path.glob("c2_run5_pin_retest_*.json")):
        path.unlink()
    if d.exists():
        for child in d.iterdir():
            if child.is_file() or child.is_symlink():
                child.unlink()
        d.rmdir()
    text = "this held-out pin is retired (its retirement record is beside the runs folder): no run-5 run uses it again; the next run needs a fresh held-out pin"
    b = R5Backend()
    code, d2, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs", "A=retA,B=retB,C=retC", run_id="c2-r5-retpick")
    assert code == TR.EXIT_REFUSED and text in err and not b.opened and not d2.exists()
    top = {"state": "tinker://fake/retA/state", "sampler": "tinker://fake/retA/sampler", "spec": {"format": "bare", "method": "votes"}, "arm": "A", "run_id": "retA"}
    arm_runs = {"A": "retA", "B": "retB", "C": "retC"}
    R5.pin_pick_path(live, pin).write_text(json.dumps({"outcome": "PLAN_B", "run_id": "ret-pb-pick", "heldout_sha256": pin, "arm_runs": arm_runs, "data_manifest_sha256": msha}), encoding="utf-8")
    _hand_run(live, "ret-pb-pick",
              {"exit_code": 0, "mode": "run5-pick", "free_tier": True, "run_id": "ret-pb-pick",
               "run5": {"pick": {"outcome": "PLAN_B", "top_rec": top, "arm_runs": arm_runs, "data_manifest_sha256": msha}}},
              {"config_sha256": sha, "run5": {"heldout": cfg["run5"]["heldout"], "data_manifest_sha256": msha, "pick": {"outcome": "PLAN_B", "arm_runs": arm_runs}}})
    b = R5Backend(fmt="trace")
    code, d3, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-planb", "--pick-run", "ret-pb-pick", run_id="c2-r5-retplanb")
    assert code == TR.EXIT_REFUSED and text in err and not b.opened and not d3.exists()
    for path in list(tmp_path.glob("c2_run5_pin_pick_*.json")) + list(tmp_path.glob("c2_run5_arm_*.json")):
        path.unlink()
    for rid in ("retA", "retB", "retC", "ret-pb-pick"):
        folder = live / rid
        if folder.is_dir() and not folder.is_symlink():
            for child in folder.iterdir():
                if child.is_file() or child.is_symlink():
                    child.unlink()
            folder.rmdir()
    b = R5Backend()
    code, d4, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-retarm")
    assert code == TR.EXIT_REFUSED and text in err and not b.opened and not d4.exists()
    assert rec.is_file()


def test_the_liveness_lock_is_held_during_the_run_and_freed_after(tmp_path):
    """T7: during run() the liveness lock is held; after main returns it is free."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    seen = {}
    real = R5.train_sft

    def spy(TR_, ctx, *a, **k):
        seen["free"] = R5.alive_lock_free(ctx.run_dir)
        seen["held"] = os.path.realpath(ctx.run_dir) in R5._ALIVE_HELD
        return real(TR_, ctx, *a, **k)

    R5.train_sft = spy
    try:
        code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t7")
    finally:
        R5.train_sft = real
    assert code == TR.EXIT_OK, err
    assert seen["free"] is False and seen["held"] is True
    assert R5.alive_lock_free(d) is True
    assert os.path.realpath(d) not in R5._ALIVE_HELD


def test_pre_dev_check_refuses_a_used_arm_before_any_dev_call(tmp_path):
    """T8: if another folder used the arm while this run trained, this run refuses with ARM_USED before any Dev score call."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    state = {"ran": False}
    calls = []
    real_score = R5.score_items

    def spy(*a, **k):
        if len(a) > 7 and a[7] == "run5_dev" and Path(a[1].run_dir).name == "c2-r5-t8b":
            calls.append(1)
        return real_score(*a, **k)

    class Racer(R5Backend):
        def trainer_from_state(self, *a, **k):
            if not state["ran"]:
                state["ran"] = True
                code1, d1, err1, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t8a")
                assert code1 == TR.EXIT_OK, err1
                assert (d1 / "run5_dev_seen.json").is_file()
            return super().trainer_from_state(*a, **k)

    R5.score_items = spy
    b = Racer()
    try:
        code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t8b")
    finally:
        R5.score_items = real_score
    assert state["ran"] is True
    assert code != TR.EXIT_OK and R5.ARM_USED in err
    assert calls == [] and b.sample_calls == [] and b.logprob_calls == []
    assert not (d / "run5_dev_rows_armA.json").exists()


def test_a_half_written_sibling_does_not_use_up_the_arm(tmp_path):
    """T9: a sibling mid-write of final.json and prereg.json does not use up this arm at pre-Dev or the Dev-shown re-scan. An unreadable dev-seen marker refuses before Dev is persisted."""
    ok = tmp_path / "ok"
    ok.mkdir()
    data_dir, pin = make_data(ok)
    cfg = cfg5(pin)

    def plant_mid(runs):
        sib = Path(runs) / "c2-r5-t9mid"
        sib.mkdir(exist_ok=True)
        (sib / "final.json").write_text("", encoding="utf-8")
        (sib / "prereg.json").write_text("{", encoding="utf-8")

    real_pre, real_marker = R5._pre_dev_check, R5._write_dev_seen_marker

    def pre(TR_, ctx, spec):
        plant_mid(ctx.run_dir.parent)
        return real_pre(TR_, ctx, spec)

    def marker(run_dir, body):
        plant_mid(Path(run_dir).parent)
        return real_marker(run_dir, body)

    R5._pre_dev_check, R5._write_dev_seen_marker = pre, marker
    try:
        code, d, err, _ = run_main(ok, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t9ok")
    finally:
        R5._pre_dev_check, R5._write_dev_seen_marker = real_pre, real_marker
    assert code == TR.EXIT_OK, err
    assert (d / "run5_dev_rows_armA.json").is_file() and (d / "run5_dev_seen.json").is_file()
    assert (ok / "runs" / "c2-r5-t9mid" / "prereg.json").read_text(encoding="utf-8") == "{"
    text = (d / "metrics.jsonl").read_text(encoding="utf-8")
    assert '"kind": "run5_dev"' in text or '"kind":"run5_dev"' in text
    bad = tmp_path / "bad"
    bad.mkdir()
    data_dir, pin = make_data(bad)
    cfg = cfg5(pin)

    def plant_bad(runs):
        sib = Path(runs) / "c2-r5-t9badmk"
        sib.mkdir(exist_ok=True)
        (sib / "run5_dev_seen.json").write_text("{", encoding="utf-8")

    def pre_bad(TR_, ctx, spec):
        plant_bad(ctx.run_dir.parent)
        return real_pre(TR_, ctx, spec)

    R5._pre_dev_check = pre_bad
    try:
        code, d, err, _ = run_main(bad, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t9bad")
    finally:
        R5._pre_dev_check = real_pre
    assert code != TR.EXIT_OK and "the history cannot be read" in err
    assert not (d / "run5_dev_rows_armA.json").exists()


def test_a_run_that_ends_before_its_decision_marker_does_not_block_the_next(tmp_path):
    """T10: a pick or plan-B that ends after prereg and before its decision marker leaves no marker and does not block the next run."""
    pick = tmp_path / "pick"
    pick.mkdir()
    data_dir, pin = make_data(pick)
    cfg = cfg5(pin)
    sha = _cfg_sha(pick, cfg, "cfg-t10.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = pick / "runs"
    for arm in "ABC":
        _fake_arm(runs, f"t10{arm}", arm, rep(hard6_ba=0.5, worst3_ba=0.5, dev_abstain=0.5), cfg, pin, cfg_sha=sha, manifest_sha=msha)
    spec = "A=t10A,B=t10B,C=t10C"
    real = R5.run_pick

    def boom(*a, **k):
        raise RuntimeError("crash before the decision marker")

    R5.run_pick = boom
    try:
        code, d, err, _ = run_main(pick, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-t10p1")
    finally:
        R5.run_pick = real
    assert code != TR.EXIT_OK and "crash before the decision marker" in err
    assert (d / "prereg.json").is_file() and not (d / "run5_decision.json").exists()
    code, d2, err, _ = run_main(pick, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-t10p2")
    assert code == TR.EXIT_OK, err
    assert (d2 / "run5_decision.json").is_file()
    pb = tmp_path / "planb"
    pb.mkdir()
    data_dir, pin = make_data(pb)
    cfg = cfg5(pin)
    sha = _cfg_sha(pb, cfg, "cfg-t10pb.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = pb / "runs"
    top = rep(hard6_ba=0.83, lofo_ece=0.05)
    for arm, report in (("A", rep(hard6_ba=0.5, worst3_ba=0.5)), ("B", top), ("C", rep(hard6_ba=0.5, worst3_ba=0.5))):
        _fake_arm(runs, f"tb{arm}", arm, report, cfg, pin, cfg_sha=sha, manifest_sha=msha)
    code, d, err, _ = run_main(pb, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", "A=tbA,B=tbB,C=tbC", run_id="c2-r5-t10pbpick")
    assert code == TR.EXIT_OK and _final(d)["run5"]["pick"]["outcome"] == "PLAN_B", err
    real_pb = R5.run_planb
    R5.run_planb = boom
    try:
        code, dpb, err, _ = run_main(pb, cfg, R5Backend(fmt="trace"), "--mode", "run5-planb", "--pick-run", "c2-r5-t10pbpick", run_id="c2-r5-t10pb1")
    finally:
        R5.run_planb = real_pb
    assert code != TR.EXIT_OK and "crash before the decision marker" in err
    assert (dpb / "prereg.json").is_file() and not (dpb / "run5_decision.json").exists()
    code, d2, err, _ = run_main(pb, cfg, R5Backend(fmt="trace"), "--mode", "run5-planb", "--pick-run", "c2-r5-t10pbpick", run_id="c2-r5-t10pb2")
    assert code == TR.EXIT_OK, err
    assert (d2 / "run5_decision.json").is_file()


def _wipe_beside(runs):
    base = Path(runs).parent
    for path in list(base.glob("c2_run5_*.json")) + list(base.glob("c2_heldout_read_*.json")):
        if path.is_file() or path.is_symlink():
            path.unlink()


def test_a_crash_after_the_decision_marker_stays_retired_without_beside_records(tmp_path):
    """T11: a crash right after the decision marker still retires the pin once every beside record is deleted. Arm, pick and plan B all refuse."""
    die = tmp_path / "pickcrash"
    die.mkdir()
    data_dir, pin = make_data(die)
    cfg = cfg5(pin)
    sha = _cfg_sha(die, cfg, "cfg-t11.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = die / "runs"
    top = rep(hard6_ba=0.83, lofo_ece=0.05)
    for arm, report in (("A", rep(hard6_ba=0.5, worst3_ba=0.5)), ("B", top), ("C", rep(hard6_ba=0.5, worst3_ba=0.5))):
        _fake_arm(runs, f"die{arm}", arm, report, cfg, pin, cfg_sha=sha, manifest_sha=msha)
    real = R5._write_pick_record

    def boom(*a, **k):
        raise RuntimeError("crash after the decision marker")

    R5._write_pick_record = boom
    try:
        code, d, err, _ = run_main(die, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", "A=dieA,B=dieB,C=dieC", run_id="c2-r5-t11die")
    finally:
        R5._write_pick_record = real
    assert code != TR.EXIT_OK and (d / "run5_decision.json").is_file()
    body = json.loads((d / "run5_decision.json").read_text(encoding="utf-8"))
    assert body["kind"] == "pick" and body["outcome"] == "PLAN_B"
    _wipe_beside(runs)
    assert R5.pin_retirement(TR, runs, pin) == "its PLAN_B pick crashed"
    b = R5Backend()
    code, d2, err, _ = run_main(die, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t11noarm")
    assert code == TR.EXIT_REFUSED and not b.opened and not d2.exists()
    b = R5Backend()
    code, d2, err, _ = run_main(die, cfg, b, "--mode", "run5-pick", "--arm-runs", "A=dieA,B=dieB,C=dieC", run_id="c2-r5-t11nopk")
    assert code == TR.EXIT_REFUSED and not b.opened and not d2.exists()
    b = R5Backend(fmt="trace")
    code, d2, err, _ = run_main(die, cfg, b, "--mode", "run5-planb", "--pick-run", "c2-r5-t11die", run_id="c2-r5-t11nopb")
    assert code == TR.EXIT_REFUSED and not b.opened and not d2.exists()
    pb = tmp_path / "pbcrash"
    pb.mkdir()
    data_dir, pin = make_data(pb)
    cfg = cfg5(pin)
    sha = _cfg_sha(pb, cfg, "cfg-t11pb.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = pb / "runs"
    for arm, report in (("A", rep(hard6_ba=0.5, worst3_ba=0.5)), ("B", top), ("C", rep(hard6_ba=0.5, worst3_ba=0.5))):
        _fake_arm(runs, f"pb{arm}", arm, report, cfg, pin, cfg_sha=sha, manifest_sha=msha)
    code, d, err, _ = run_main(pb, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", "A=pbA,B=pbB,C=pbC", run_id="c2-r5-t11pk")
    assert code == TR.EXIT_OK and _final(d)["run5"]["pick"]["outcome"] == "PLAN_B", err
    real_w = TR.write_heldout_read

    def boom_write(path, body):
        if Path(path).name.startswith("c2_run5_pin_planb_"):
            return real_w(path, body)
        raise RuntimeError("crash after the plan-B marker")

    TR.write_heldout_read = boom_write
    try:
        code, dpb, err, _ = run_main(pb, cfg, R5Backend(fmt="trace"), "--mode", "run5-planb", "--pick-run", "c2-r5-t11pk", run_id="c2-r5-t11pb")
    finally:
        TR.write_heldout_read = real_w
    assert code != TR.EXIT_OK and (dpb / "run5_decision.json").is_file()
    body = json.loads((dpb / "run5_decision.json").read_text(encoding="utf-8"))
    assert body["kind"] == "planb" and body["outcome"] == "PLAN_B"
    _wipe_beside(runs)
    assert R5.pin_retirement(TR, runs, pin) == "its plan-B pass crashed"
    b = R5Backend()
    code, d2, err, _ = run_main(pb, cfg, b, "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t11pbarm")
    assert code == TR.EXIT_REFUSED and not b.opened and not d2.exists()
    b = R5Backend()
    code, d2, err, _ = run_main(pb, cfg, b, "--mode", "run5-pick", "--arm-runs", "A=pbA,B=pbB,C=pbC", run_id="c2-r5-t11pbpk")
    assert code == TR.EXIT_REFUSED and not b.opened and not d2.exists()
    b = R5Backend(fmt="trace")
    code, d2, err, _ = run_main(pb, cfg, b, "--mode", "run5-planb", "--pick-run", "c2-r5-t11pk", run_id="c2-r5-t11pbb")
    assert code == TR.EXIT_REFUSED and not b.opened and not d2.exists()


def test_atomic_write_text_leaves_no_temp_and_run5_files_parse(tmp_path):
    """T12: atomic_write_text leaves no temp on success or on a failure before replace. A run-5 prereg and final still parse as what c2_train wrote."""
    folder = tmp_path / "atom"
    folder.mkdir()
    target = folder / "note.txt"
    target.write_text("old", encoding="utf-8")
    R5.atomic_write_text(target, "new\n")
    assert target.read_text(encoding="utf-8") == "new\n"
    assert [p.name for p in folder.iterdir()] == ["note.txt"]
    real = os.replace

    def boom(*a, **k):
        raise OSError("replace failed")

    os.replace = boom
    try:
        with pytest.raises(OSError, match="replace failed"):
            R5.atomic_write_text(target, "nope")
    finally:
        os.replace = real
    assert target.read_text(encoding="utf-8") == "new\n"
    assert [p.name for p in folder.iterdir()] == ["note.txt"]
    data_dir, pin = make_data(tmp_path)
    code, d, err, _ = run_main(tmp_path, cfg5(pin), R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t12")
    assert code == TR.EXIT_OK, err
    pre_text = (d / "prereg.json").read_text(encoding="utf-8")
    fin_text = (d / "final.json").read_text(encoding="utf-8")
    pre, fin = json.loads(pre_text), json.loads(fin_text)
    assert pre_text == json.dumps(pre, indent=1, sort_keys=True, default=str) + "\n"
    assert fin_text == json.dumps(fin, indent=1, sort_keys=True, default=str, allow_nan=False) + "\n"
    assert pre["run5"]["arm"] == "A" and fin["exit_code"] == 0 and fin["run_id"] == "c2-r5-t12"


def test_failed_arm_whose_beside_record_names_another_run_is_refused(tmp_path):
    """T13: failed_arm_run refuses a crashed used-looking run whose beside record names another run id."""
    pin = "ab" * 32
    rid, other = "c2-r5-t13crash", "c2-r5-t13other"
    runs = tmp_path / "runs"
    folder = runs / rid
    folder.mkdir(parents=True)
    (folder / "prereg.json").write_text(json.dumps({
        "mode": "run5-arm", "run_id": rid,
        "run5": {"mode": "run5-arm", "arm": "A", "heldout_sha256": pin, "spec": {"arm": "A", "format": "bare", "method": "votes"}},
    }), encoding="utf-8")
    (folder / "final.json").write_text(json.dumps({"exit_code": 1, "mode": "run5-arm", "run_id": rid, "run5": {"arm": "A"}}), encoding="utf-8")
    (folder / "state.json").write_text(json.dumps({"run_id": rid}), encoding="utf-8")
    R5.arm_done_path(runs, pin, "A").write_text(json.dumps({
        "run_id": other, "arm": "A", "heldout_sha256": pin, "config_sha256": "cd" * 32, "data_manifest_sha256": "ef" * 32}), encoding="utf-8")
    rec, why = R5.failed_arm_run(TR, runs, rid, "A", pin)
    assert rec is None and why is not None and "recorded id" in why


def _planb_arms(tmp, cfg, pin, sha, msha, prefix):
    runs = Path(tmp) / "runs"
    top = rep(hard6_ba=0.83, lofo_ece=0.05)
    reports = {"A": rep(hard6_ba=0.5, worst3_ba=0.5), "B": top, "C": rep(hard6_ba=0.5, worst3_ba=0.5)}
    for arm, report in reports.items():
        _fake_arm(runs, f"{prefix}{arm}", arm, report, cfg, pin, cfg_sha=sha, manifest_sha=msha)
    return "A={0}A,B={0}B,C={0}C".format(prefix)


def test_a_pick_race_loser_does_not_retire_the_pin(tmp_path):
    """T14 H1: the pin record is linked before the decision marker. A pick-race loser exits nonzero with no marker, pin_retirement stays None, and plan B on the winner starts. A re-test loser likewise has no marker; only the winner's WINNER/STOP outcome retires the pin."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    sha = _cfg_sha(tmp_path, cfg, "cfg-t14.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    spec = _planb_arms(tmp_path, cfg, pin, sha, msha, "t14")
    real_w = TR.write_heldout_read
    state = {"ran": False}

    def wrapped(path, body):
        rid = body.get("run_id") if isinstance(body, dict) else None
        if not state["ran"] and Path(path).name.startswith("c2_run5_pin_pick_") and rid == "c2-r5-t14lose":
            state["ran"] = True
            code_w, d_w, err_w, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec,
                                            run_id="c2-r5-t14win", runs=runs)
            state["win"] = (code_w, d_w, err_w)
        return real_w(path, body)

    TR.write_heldout_read = wrapped
    try:
        code_l, d_l, err_l, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec,
                                        run_id="c2-r5-t14lose", runs=runs)
    finally:
        TR.write_heldout_read = real_w
    assert state["ran"] is True
    code_w, d_w, err_w = state["win"]
    assert code_w == TR.EXIT_OK, err_w
    assert _final(d_w)["run5"]["pick"]["outcome"] == "PLAN_B"
    assert (d_w / "run5_decision.json").is_file()
    assert code_l != TR.EXIT_OK
    assert not (d_l / "run5_decision.json").exists()
    assert R5.pin_retirement(TR, runs, pin) is None
    code_b, d_b, err_b, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace", skill_of={"LEAK": 1.0, "CLEAN": 0.0, "UNCLEAR": 1.0}),
                                    "--mode", "run5-planb", "--pick-run", "c2-r5-t14win", run_id="c2-r5-t14pb", runs=runs)
    assert code_b == TR.EXIT_OK, err_b
    assert "retired" not in err_b and R5.pin_retirement(TR, runs, pin) is None
    real_w = TR.write_heldout_read
    state2 = {"ran": False}

    def wrapped_re(path, body):
        rid = body.get("run_id") if isinstance(body, dict) else None
        if not state2["ran"] and Path(path).name.startswith("c2_run5_pin_retest_") and rid == "c2-r5-t14rel":
            state2["ran"] = True
            code_rw, d_rw, err_rw, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--planb-run", "c2-r5-t14pb",
                                               run_id="c2-r5-t14rew", runs=runs)
            state2["win"] = (code_rw, d_rw, err_rw)
        return real_w(path, body)

    TR.write_heldout_read = wrapped_re
    try:
        code_rl, d_rl, err_rl, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--planb-run", "c2-r5-t14pb",
                                           run_id="c2-r5-t14rel", runs=runs)
    finally:
        TR.write_heldout_read = real_w
    assert state2["ran"] is True
    code_rw, d_rw, err_rw = state2["win"]
    assert code_rw == TR.EXIT_OK, err_rw
    assert code_rl != TR.EXIT_OK
    assert not (d_rl / "run5_decision.json").exists()
    assert (d_rw / "run5_decision.json").is_file()
    why = R5.pin_retirement(TR, runs, pin)
    assert why in ("its pick decided", "its retirement record is beside the runs folder")
    rec = json.loads(R5.pin_retest_path(runs, pin).read_text(encoding="utf-8"))
    assert rec["run_id"] == "c2-r5-t14rew" and rec["outcome"] in ("WINNER", "STOP")


def test_a_planb_race_loser_does_not_retire_the_pin(tmp_path):
    """T15 H2: the pin plan-B record is linked before the marker. The loser has no marker. pin_retirement stays None while the winner is alive and after it exits 0. The re-test starts."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    sha = _cfg_sha(tmp_path, cfg, "cfg-t15.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    spec = _planb_arms(tmp_path, cfg, pin, sha, msha, "t15")
    code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-t15pk", runs=runs)
    assert code == TR.EXIT_OK and _final(d)["run5"]["pick"]["outcome"] == "PLAN_B", err
    real_w = TR.write_heldout_read
    state = {"ran": False}

    def wrapped(path, body):
        pb = body.get("planb_run") if isinstance(body, dict) else None
        name = Path(path).name
        if not state["ran"] and name.startswith("c2_run5_pin_planb_") and pb == "c2-r5-t15lose":
            state["ran"] = True
            code_w, d_w, err_w, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-planb", "--pick-run", "c2-r5-t15pk",
                                            run_id="c2-r5-t15win", runs=runs)
            state["win"] = (code_w, d_w, err_w)
            assert code_w == TR.EXIT_OK, err_w
            assert R5.pin_retirement(TR, runs, pin) is None
            return real_w(path, body)
        if name.startswith("c2_run5_pin_planb_") and pb == "c2-r5-t15win" and not state.get("alive"):
            state["alive"] = True
            real_w(path, body)
            assert os.path.realpath(runs / "c2-r5-t15win") in R5._ALIVE_HELD
            assert R5.pin_retirement(TR, runs, pin) is None
            return None
        return real_w(path, body)

    TR.write_heldout_read = wrapped
    try:
        code_l, d_l, err_l, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-planb", "--pick-run", "c2-r5-t15pk",
                                        run_id="c2-r5-t15lose", runs=runs)
    finally:
        TR.write_heldout_read = real_w
    assert state.get("alive") is True and state["ran"] is True
    assert code_l != TR.EXIT_OK
    assert not (d_l / "run5_decision.json").exists()
    assert (runs / "c2-r5-t15win" / "run5_decision.json").is_file()
    assert R5.pin_retirement(TR, runs, pin) is None
    code_r, d_r, err_r, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-pick", "--planb-run", "c2-r5-t15win",
                                    run_id="c2-r5-t15re", runs=runs)
    assert code_r == TR.EXIT_OK, err_r
    assert "retired" not in err_r and "plan-B pass crashed" not in err_r


def test_a_crash_between_pin_record_and_marker_retires_from_the_beside_record(tmp_path):
    """T16: a crash in the marker write, after the pin record, retires the pin from that beside record. A PLAN_B pick that ended nonzero is its PLAN_B pick crashed."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    sha = _cfg_sha(tmp_path, cfg, "cfg-t16.json")
    msha = R5.manifest_content_sha(data_dir)
    runs = tmp_path / "runs"
    spec = _planb_arms(tmp_path, cfg, pin, sha, msha, "t16")
    real = R5._write_once

    def boom(path, body):
        if Path(path).name == "run5_decision.json":
            raise RuntimeError("crash between the pin record and the marker")
        return real(path, body)

    R5._write_once = boom
    try:
        code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec, run_id="c2-r5-t16die", runs=runs)
    finally:
        R5._write_once = real
    assert code != TR.EXIT_OK and "crash between the pin record and the marker" in err
    assert not (d / "run5_decision.json").exists()
    rec = json.loads(R5.pin_pick_path(runs, pin).read_text(encoding="utf-8"))
    assert rec["outcome"] == "PLAN_B" and rec["run_id"] == "c2-r5-t16die"
    assert R5.pin_retirement(TR, runs, pin) == "its PLAN_B pick crashed"


def _dev_cap():
    cls = getattr(TR.c1, "CostCapReached", RuntimeError)
    if isinstance(cls, type) and issubclass(cls, BaseException):
        for args in ((1.0, 0.0), (0.0,), ("cost cap",), ()):
            try:
                exc = cls(*args)
            except TypeError:
                continue
            if isinstance(exc, RuntimeError) and str(exc) not in (R5.ARM_USED, R5.ARM_LOST_RACE, "the history cannot be read"):
                return exc
    return RuntimeError("cost cap during dev")


def test_a_cost_cap_during_dev_does_not_mark_the_arm_used(tmp_path):
    """T17 H3: a CostCapReached (or any non-refusal RuntimeError) inside the Dev score call does not write the ARM_USED verdict. No beside record or marker; the same arm re-runs."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    real = R5.score_items

    def boom(*a, **k):
        call = a[7] if len(a) > 7 else None
        ctx = a[1] if len(a) > 1 else None
        if call == "run5_dev" and ctx is not None and Path(ctx.run_dir).name == "c2-r5-t17":
            raise _dev_cap()
        return real(*a, **k)

    R5.score_items = boom
    try:
        code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t17")
    finally:
        R5.score_items = real
    assert code != TR.EXIT_OK
    assert (d / "final.json").is_file()
    blob = (d / "final.json").read_text(encoding="utf-8")
    assert R5.ARM_USED not in blob
    run5 = _final(d).get("run5") if isinstance(_final(d).get("run5"), dict) else {}
    assert run5.get("verdict") != R5.ARM_USED
    assert not (d / "run5_dev_seen.json").exists()
    assert not list(tmp_path.glob("c2_run5_arm_A_*.json"))
    code2, d2, err2, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t17b")
    assert code2 == TR.EXIT_OK, err2
    assert (d2 / "run5_dev_seen.json").is_file()
    res = {"run5": {}}
    R5._set_arm_refusal_verdict(res, _dev_cap())
    assert "verdict" not in res["run5"], res


def test_a_deleted_beside_arm_record_stands_in_from_the_named_runs_marker(tmp_path):
    """T18 H4: a deleted beside arm record stands in only from the named run's dev-seen marker. A crashed arm is a failed arm; an exit-0 arm is accepted; another run's marker is never the stand-in."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    runs = tmp_path / "runs"
    real = R5._dev_persist

    def boom(*a, **k):
        if Path(a[1].run_dir).name == "c2-r5-t18badB":
            raise RuntimeError("crash after Dev shown")
        return real(*a, **k)

    code_a, d_a, err_a, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t18okA")
    assert code_a == TR.EXIT_OK, err_a
    R5._dev_persist = boom
    try:
        code_b, d_b, err_b, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "B", run_id="c2-r5-t18badB")
    finally:
        R5._dev_persist = real
    assert code_b != TR.EXIT_OK and (d_b / "run5_dev_seen.json").is_file()
    code_c, d_c, err_c, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "C", run_id="c2-r5-t18okC")
    assert code_c == TR.EXIT_OK, err_c
    for arm in ("A", "B"):
        path = R5.arm_done_path(runs, pin, arm)
        assert path.is_file()
        path.unlink()
    decoy = runs / "c2-r5-t18decoy"
    decoy.mkdir()
    for child in (runs / "c2-r5-t18okA").iterdir():
        if child.name == "run5_dev_seen.json" or child.is_symlink() or not child.is_file():
            continue
        (decoy / child.name).write_bytes(child.read_bytes())
    for path in decoy.iterdir():
        if path.suffix != ".json" or path.is_symlink() or not path.is_file():
            continue
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if "run_id" in obj:
            obj["run_id"] = "c2-r5-t18decoy"
        r5 = obj.get("run5")
        if isinstance(r5, dict) and "run_id" in r5:
            r5["run_id"] = "c2-r5-t18decoy"
        path.write_text(json.dumps(obj), encoding="utf-8")
    assert not (decoy / "run5_dev_seen.json").exists()
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs",
                              "A=c2-r5-t18decoy,B=c2-r5-t18badB,C=c2-r5-t18okC", run_id="c2-r5-t18no")
    assert code == TR.EXIT_REFUSED and "the named arm run has no completed-arm record for this config and data manifest" in err
    assert not b.opened and not d.exists()
    code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs",
                              "A=c2-r5-t18okA,B=c2-r5-t18badB,C=c2-r5-t18okC", run_id="c2-r5-t18pk")
    assert code == TR.EXIT_OK, err
    pk = _final(d)["run5"]["pick"]
    assert pk["failed_arms"] == ["B"] or "B" in pk["failed_arms"]
    assert "A" not in pk["failed_arms"] and "C" not in pk["failed_arms"]
    assert pk["arm_runs"]["A"] == "c2-r5-t18okA" and pk["arm_runs"]["B"] == "c2-r5-t18badB"


def test_a_refused_winner_cleans_up_so_only_the_completed_run_counts(tmp_path):
    """T19: Y passes the pre-Dev check; X then exits 0 with Dev; the beside record is deleted; Y continues.
    Y exits nonzero with no marker and no beside record naming Y. Only A=X is acceptable, and still after the beside record is deleted again."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    state = {"ran": False}
    real_pre = R5._pre_dev_check

    def pre(TR_, ctx, spec):
        real_pre(TR_, ctx, spec)
        if not state["ran"] and Path(ctx.run_dir).name == "c2-r5-t19y":
            state["ran"] = True
            code_x, d_x, err_x, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t19x")
            state["x"] = (code_x, d_x, err_x)
            for path in tmp_path.glob("c2_run5_arm_A_*.json"):
                path.unlink()

    R5._pre_dev_check = pre
    try:
        code_y, d_y, err_y, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t19y")
    finally:
        R5._pre_dev_check = real_pre
    assert state["ran"] is True
    code_x, d_x, err_x = state["x"]
    assert code_x == TR.EXIT_OK, err_x
    assert (d_x / "run5_dev_rows_armA.json").is_file() and (d_x / "run5_dev_seen.json").is_file()
    assert code_y != TR.EXIT_OK and R5.ARM_USED in err_y
    assert not (d_y / "run5_dev_seen.json").exists()
    assert not (d_y / "run5_dev_rows_armA.json").exists()
    runs = tmp_path / "runs"
    beside = R5.arm_done_path(runs, pin, "A")
    assert not beside.exists()
    rec, why = R5.failed_arm_run(TR, runs, "c2-r5-t19y", "A", pin)
    assert rec is None and why and "is not this arm's completed run" in why
    code_b, _, err_b, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "B", run_id="c2-r5-t19b")
    assert code_b == TR.EXIT_OK, err_b
    code_c, _, err_c, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "C", run_id="c2-r5-t19c")
    assert code_c == TR.EXIT_OK, err_c
    spec_x, spec_y = "A=c2-r5-t19x,B=c2-r5-t19b,C=c2-r5-t19c", "A=c2-r5-t19y,B=c2-r5-t19b,C=c2-r5-t19c"
    code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec_x, run_id="c2-r5-t19pkx")
    assert code == TR.EXIT_OK, err
    pk = _final(d)["run5"]["pick"]
    xrep = _final(d_x)["run5"]["report"]
    assert "A" not in pk["failed_arms"] and pk["arm_runs"]["A"] == "c2-r5-t19x"
    assert pk["S"]["A"] == pytest.approx(R5.score_s(xrep, cfg))
    code, d_y_pick, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec_y, run_id="c2-r5-t19pky")
    assert code == TR.EXIT_REFUSED and "is not this arm's completed run" in err and not d_y_pick.exists()
    if beside.exists() or beside.is_symlink():
        beside.unlink()
    cfg_path = tmp_path / "cfg-c2-r5-t19x.json"
    sha = TR.rw.config_sha256(cfg_path)
    canon = R5._config_content_sha(cfg_path)
    recs, why = R5.read_arm_runs(TR, runs, spec_x, cfg, sha, canon)
    assert why is None and recs["A"].get("failed") is not True and recs["A"]["report"]["n"] == xrep["n"], why
    recs, why = R5.read_arm_runs(TR, runs, spec_y, cfg, sha, canon)
    assert recs is None and why and "is not this arm's completed run" in why
    code, d_again, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs", spec_y, run_id="c2-r5-t19pky2")
    assert code == TR.EXIT_REFUSED and "is not this arm's completed run" in err and not d_again.exists()


def test_a_stale_beside_record_cannot_displace_the_completed_run(tmp_path):
    """T20: completed run X exists, and the beside record is replaced by one naming crashed run Z. A=Z is refused; A=X is accepted; failed_arms is empty."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    code_x, d_x, err_x, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t20x")
    assert code_x == TR.EXIT_OK, err_x
    assert (d_x / "run5_dev_seen.json").is_file() and (d_x / "run5_dev_rows_armA.json").is_file()
    code_b, _, err_b, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "B", run_id="c2-r5-t20b")
    assert code_b == TR.EXIT_OK, err_b
    code_c, _, err_c, _ = run_main(tmp_path, cfg, R5Backend(fmt="trace"), "--mode", "run5-arm", "--arm", "C", run_id="c2-r5-t20c")
    assert code_c == TR.EXIT_OK, err_c
    runs = tmp_path / "runs"
    marker = json.loads((d_x / "run5_dev_seen.json").read_text(encoding="utf-8"))
    zid = "c2-r5-t20z"
    z = runs / zid
    z.mkdir()
    (z / "prereg.json").write_text(json.dumps({
        "mode": "run5-arm", "run_id": zid,
        "run5": {"mode": "run5-arm", "arm": "A", "run_id": zid, "heldout_sha256": pin,
                 "heldout": {"file": "heldout_run5.jsonl", "sha256": pin},
                 "spec": {"arm": "A", "format": "bare", "method": "logprobs"}},
    }), encoding="utf-8")
    (z / "final.json").write_text(json.dumps({
        "exit_code": 1, "mode": "run5-arm", "free_tier": True, "run_id": zid,
        "run5": {"arm": "A", "mode": "run5-arm", "run_id": zid},
    }), encoding="utf-8")
    (z / "state.json").write_text(json.dumps({"run_id": zid}), encoding="utf-8")
    (z / "run5_dev_seen.json").write_text(json.dumps({
        "dev_seen": True, "arm": "A", "run_id": zid, "heldout_sha256": pin,
        "config_sha256": marker.get("config_sha256"), "data_manifest_sha256": marker.get("data_manifest_sha256"),
    }), encoding="utf-8")
    R5.arm_done_path(runs, pin, "A").write_text(json.dumps({
        "arm": "A", "run_id": zid, "heldout_sha256": pin, "dev_seen": True,
        "config_sha256": marker.get("config_sha256"), "data_manifest_sha256": marker.get("data_manifest_sha256"),
    }), encoding="utf-8")
    b = R5Backend()
    code, d, err, _ = run_main(tmp_path, cfg, b, "--mode", "run5-pick", "--arm-runs",
                              "A=c2-r5-t20z,B=c2-r5-t20b,C=c2-r5-t20c", run_id="c2-r5-t20noz")
    assert code == TR.EXIT_REFUSED and "is not this arm's completed run" in err and not b.opened and not d.exists()
    code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-pick", "--arm-runs",
                              "A=c2-r5-t20x,B=c2-r5-t20b,C=c2-r5-t20c", run_id="c2-r5-t20pkx")
    assert code == TR.EXIT_OK, err
    pk = _final(d)["run5"]["pick"]
    assert pk["failed_arms"] == []
    assert pk["arm_runs"]["A"] == "c2-r5-t20x" and pk["S"]["A"] is not None


def test_mutual_refusal_cleans_up_and_the_arm_can_run(tmp_path):
    """T21: two racers both pass start_check and the pre-Dev check before either links a marker, then both link markers before either re-scans (beside deleted between the links). Both refuse and clean up. A third run shows Dev."""
    import threading
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    state = {
        "both": False,
        "a_pre": threading.Event(),
        "a_at_scan": threading.Event(),
        "b_at_scan": threading.Event(),
        "release": threading.Event(),
    }
    real_scan = R5._marker_scan_problem
    real_shown = R5._record_dev_shown
    real_pre = R5._pre_dev_check

    def pre(TR_, ctx, spec):
        real_pre(TR_, ctx, spec)
        if Path(ctx.run_dir).name == "c2-r5-t21a":
            state["a_pre"].set()

    def shown(TR_, ctx, spec):
        if Path(ctx.run_dir).name == "c2-r5-t21b" and "a_thread" not in state:
            def run_a():
                try:
                    code_a, d_a, err_a, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t21a")
                    state["a"] = (code_a, d_a, err_a)
                except BaseException:
                    state["a_pre"].set()
                    state["a_at_scan"].set()
                    state["release"].set()
                    raise
            t = threading.Thread(target=run_a, daemon=True)
            state["a_thread"] = t
            t.start()
            if not state["a_pre"].wait(60):
                raise AssertionError("a did not pass the pre-Dev check")
            if not state["a_at_scan"].wait(60):
                raise AssertionError("a did not reach its post-link re-scan")
            beside = R5.arm_done_path(ctx.run_dir.parent, pin, spec["arm"])
            if os.path.lexists(beside):
                os.unlink(beside)
        return real_shown(TR_, ctx, spec)

    def scan(root, pin_s, arm, skip=None):
        own = Path(skip) if skip is not None else None
        name = own.name if own is not None else ""
        linked = False
        if own is not None:
            try:
                linked = os.path.lexists(R5._dev_seen_marker_path(own))
            except OSError:
                linked = False
        if name == "c2-r5-t21a" and linked and not state.get("a_scanned"):
            state["a_at_scan"].set()
            if not state["b_at_scan"].wait(60):
                raise AssertionError("b did not reach its post-link re-scan")
            state["both"] = (Path(root) / "c2-r5-t21a" / "run5_dev_seen.json").is_file() and (Path(root) / "c2-r5-t21b" / "run5_dev_seen.json").is_file()
            state["a_raced"] = real_scan(root, pin_s, arm, own)
            state["b_raced"] = real_scan(root, pin_s, arm, Path(root) / "c2-r5-t21b")
            state["a_scanned"] = True
            state["release"].set()
            return state["a_raced"]
        if name == "c2-r5-t21b" and linked and not state.get("b_scanned"):
            state["b_at_scan"].set()
            if not state["release"].wait(60):
                raise AssertionError("a did not finish the mutual re-scan")
            state["b_scanned"] = True
            state["a_thread"].join(60)
            return state["b_raced"]
        return real_scan(root, pin_s, arm, skip)

    R5._pre_dev_check = pre
    R5._record_dev_shown = shown
    R5._marker_scan_problem = scan
    try:
        code_b, d_b, err_b, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t21b")
    finally:
        state["b_at_scan"].set()
        state["release"].set()
        thr = state.get("a_thread")
        if thr is not None:
            thr.join(60)
        R5._pre_dev_check = real_pre
        R5._record_dev_shown = real_shown
        R5._marker_scan_problem = real_scan
    code_a, d_a, err_a = state["a"]
    assert state["both"] is True
    assert code_a != TR.EXIT_OK and R5.ARM_USED in err_a
    assert code_b != TR.EXIT_OK and R5.ARM_USED in err_b
    runs = tmp_path / "runs"
    assert not (d_a / "run5_dev_seen.json").exists() and not (d_b / "run5_dev_seen.json").exists()
    assert not (d_a / "run5_dev_rows_armA.json").exists() and not (d_b / "run5_dev_rows_armA.json").exists()
    beside = R5.arm_done_path(runs, pin, "A")
    assert not beside.exists()
    code_c, d_c, err_c, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t21c")
    assert code_c == TR.EXIT_OK, err_c
    assert (d_c / "run5_dev_seen.json").is_file() and (d_c / "run5_dev_rows_armA.json").is_file()


def test_an_unreadable_rescan_cleans_up_the_refused_winner(tmp_path):
    """T22: a sibling with a malformed dev-seen marker appears between the beside link and the re-scan. The run refuses, and its marker and beside record are gone."""
    data_dir, pin = make_data(tmp_path)
    cfg = cfg5(pin)
    real_marker = R5._write_dev_seen_marker

    def marker(run_dir, body):
        real_marker(run_dir, body)
        if Path(run_dir).name == "c2-r5-t22":
            sib = Path(run_dir).parent / "c2-r5-t22sib"
            sib.mkdir()
            (sib / "run5_dev_seen.json").write_text("{", encoding="utf-8")

    R5._write_dev_seen_marker = marker
    try:
        code, d, err, _ = run_main(tmp_path, cfg, R5Backend(), "--mode", "run5-arm", "--arm", "A", run_id="c2-r5-t22")
    finally:
        R5._write_dev_seen_marker = real_marker
    assert code != TR.EXIT_OK and "the history cannot be read" in err
    assert not (d / "run5_dev_seen.json").exists()
    assert not (d / "run5_dev_rows_armA.json").exists()
    assert not R5.arm_done_path(tmp_path / "runs", pin, "A").exists()
