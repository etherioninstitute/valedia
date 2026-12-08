"""The C2 run-4 micro-pilot: a 2 x 2 of short runs that picks `lr_sft` and `lr_rl` before the run-4 money is booked. This build is CODE AND DRY RUN ONLY: `--paid` is refused, a paid pilot waits for the owner's yes.

    SFT pilots   Stage 1 at each `pilot.lr_sft_grid` rate (a Stage-1-only run), scored on the dev slice, on C1's Call-1 slice and by a $-small probe of how many groups of 6 samples (32 train prompts, T = 1.0) carry a gradient.
    RL pilots    from the picked Stage 1, `pilot.rl_steps` RL steps at each `pilot.lr_rl_grid` rate (batch 6 x 48 from `pilot.lr_rl_big_batch_from`, else 6 x 32), dev slice and Call-1 slice at the end.
    The held-out set is never opened here: a pilot reads the train and dev splits and C1's own evaluation slice, nothing else.

The two picks are pure functions of the numbers a pilot returns (`sft_pick`, `rl_pick`), tested on their own: hard filters first, then the untargeted-family macro / worst-family balanced accuracy and the within-PASS p_leak AUC, lexicographically.
"""
from __future__ import annotations

import argparse
import copy
import importlib.util
import json
import math
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_gym_c2pilot_{name}", HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


tr = _load("c2_train")
rw = tr.rw
c1 = tr.c1

EXIT_OK, EXIT_ERROR, EXIT_REFUSED = 0, 1, 2


def batch_for(cfg: dict, lr_rl: float) -> int:
    """The RL batch rule: 48 prompts per step from `pilot.lr_rl_big_batch_from`, else 32 (the rule `check_config` also holds the committed config to)."""
    pf = cfg["pilot"]
    return pf["prompts_big"] if lr_rl >= pf["lr_rl_big_batch_from"] else pf["prompts_small"]


within_pass_auc = tr.within_pass_auc


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def quality(metrics: dict) -> dict:
    """The two numbers a pick compares: `primary` the mean of the untargeted-family macro and the worst-family balanced accuracy, `auc` the within-PASS AUC (None counts as 0.5: no signal)."""
    fams = metrics.get("by_family", {})
    bas = [f["balanced_accuracy"] for f in fams.values() if _num(f.get("balanced_accuracy"))]
    unt = [fams[f]["balanced_accuracy"] for f in tr.UNTARGETED_DEV if f in fams and _num(fams[f].get("balanced_accuracy"))]
    if not bas or not unt:
        return {"primary": -1.0, "auc": 0.5 if metrics.get("within_pass_auc") is None else metrics["within_pass_auc"]}
    auc = metrics.get("within_pass_auc")
    return {"primary": (math.fsum(unt) / len(unt) + min(bas)) / 2, "auc": auc if _num(auc) else 0.5}


def sft_filters(r: dict, pf: dict) -> list[str]:
    """The hard filters of an SFT pilot (the reasons it is out; empty: it stays)."""
    out = []
    if not (_num(r.get("call1_ba")) and r["call1_ba"] >= pf["call1_ba_min"]):
        out.append("call1")
    if not (_num(r.get("valid_json")) and r["valid_json"] >= pf["valid_json_min"]):
        out.append("valid_json")
    if not (_num(r.get("groups_kept")) and r["groups_kept"] >= pf["groups_kept_min"]):
        out.append("groups_kept")
    return out


def sft_pick(results: dict, default_lr: float, pf: dict) -> dict:
    """results: {lr_sft: {"call1_ba", "valid_json", "groups_kept", "metrics": the dev evaluation's metrics (with by_family and within_pass_auc)}}. The default rate wins unless another rate that passes the filters beats its `primary` by at least `lr_sft_default_gain`;
    when the default fails a filter the best passing rate wins; when none passes there is no pick (the run is not booked). Returns {"lr_sft", "why", "out"} (lr_sft None for no pick)."""
    out = {lr: sft_filters(r, pf) for lr, r in results.items()}
    ok = [lr for lr, why in out.items() if not why]
    if not ok:
        return {"lr_sft": None, "why": "no learning rate passes the filters", "out": out}
    key = lambda lr: (quality(results[lr]["metrics"])["primary"], quality(results[lr]["metrics"])["auc"], -lr)
    best = max(ok, key=key)
    if default_lr in ok:
        gain = quality(results[best]["metrics"])["primary"] - quality(results[default_lr]["metrics"])["primary"]
        if best != default_lr and gain >= pf["lr_sft_default_gain"]:
            return {"lr_sft": best, "why": f"beats the default by {gain:.3f}", "out": out}
        return {"lr_sft": default_lr, "why": "the default stands", "out": out}
    return {"lr_sft": best, "why": "the default fails a filter", "out": out}


def rl_filters(r: dict, pf: dict) -> list[str]:
    out = []
    if not (_num(r.get("call1_ba")) and r["call1_ba"] >= pf["call1_ba_min"]):
        out.append("call1")
    if not (_num(r.get("valid_json")) and r["valid_json"] >= pf["valid_json_min"]):
        out.append("valid_json")
    cm = r.get("metrics", {}).get("confident_miss_rate")
    if not (_num(cm) and cm <= pf["dev_cm_max"]):
        out.append("confident_miss")
    kl = r.get("kl")
    if not (_num(kl) and pf["kl_lo"] <= kl <= pf["kl_hi"]):
        out.append("kl")
    return out


def rl_pick(results: dict, pf: dict) -> dict:
    """results: {lr_rl: {"call1_ba", "valid_json", "kl", "metrics"}}. The filters (Call-1, valid JSON, confident misses, a KL inside [kl_lo, kl_hi] to the Stage-1 reference), then the higher `primary`, then the higher AUC, then the lower rate."""
    out = {lr: rl_filters(r, pf) for lr, r in results.items()}
    ok = [lr for lr, why in out.items() if not why]
    if not ok:
        return {"lr_rl": None, "why": "no learning rate passes the filters", "out": out}
    best = max(ok, key=lambda lr: (quality(results[lr]["metrics"])["primary"], quality(results[lr]["metrics"])["auc"], -lr))
    return {"lr_rl": best, "why": "best of those that pass", "out": out}


# ------------------------------------------------------------------------------------------------ the plan (cost)

def pilot_cfg(cfg: dict, **train) -> dict:
    out = copy.deepcopy(cfg)
    out["train"].update(train)
    return out


def plan(cfg: dict, data: dict, codec, c1s: dict) -> dict:
    """The money of the whole pilot from the real prompt lengths: every number an upper bound (every sample runs to `max_tokens`), the same formulas as `estimate`.
    {"sft": per SFT pilot, "rl": {lr_rl: per RL pilot}, "total", "budget", "fits", "per_pilot_cap": the cap each pilot would be booked at (1.15 x its estimate, to the cent)}."""
    pf, t = cfg["pilot"], cfg["train"]
    p = cfg["price_usd_per_mtok"]
    price = lambda prefill=0, sample=0, train=0: (prefill * p["prefill"] + sample * p["sample"] + train * p["train"]) / 1e6
    est = tr.estimate(cfg, data, codec, c1s)
    mean_prompt = est["mean_prompt_tokens"]
    call1 = price(prefill=c1s["tokens"], sample=c1s["n"])
    probe = price(prefill=pf["groups_probe"] * t["group_size"] * mean_prompt, sample=pf["groups_probe"] * t["group_size"] * t["max_tokens"])
    sft = est["stage1"] + est["stage1_gate"] + call1 + probe + 2 * t["checkpoint_usd"]
    rl = {}
    for lr in pf["lr_rl_grid"]:
        e = tr.estimate(pilot_cfg(cfg, lr_rl=lr, prompts_per_step=batch_for(cfg, lr), rl_max_steps=pf["rl_steps"]), data, codec, c1s)
        rl[lr] = e["rl_steps_total"] + e["rl_dev_and_saves"]               # (no held-out evaluation: a pilot never opens it)
    total = len(pf["lr_sft_grid"]) * sft + sum(rl.values())
    cap = lambda x: math.ceil(x * 1.15 * 100) / 100
    return {"sft": sft, "rl": rl, "total": total, "budget": pf["budget_usd"], "fits": total <= pf["budget_usd"],
            "per_pilot_cap": {"sft": cap(sft), "rl": {lr: cap(v) for lr, v in rl.items()}}, "sft_parts": {"stage1": est["stage1"], "gate": est["stage1_gate"], "call1": call1, "probe": probe}}


# ------------------------------------------------------------------------------------------------ the pilots

class _ListWriter:
    def __init__(self):
        self.records: list[dict] = []

    def write(self, rec: dict) -> None:
        self.records.append(rec)


def groups_kept_probe(ctx, sampler, n: int) -> int:
    """How many of `n` train prompts, each answered `group_size` times at the training temperature, form a group that carries a gradient (the factored advantage is not all zero)."""
    t = ctx.cfg["train"]
    items = tr._batch_order(ctx.train, t["seed"], -2)[:n]
    stop = getattr(ctx.codec, "stop", None)
    kw = {"stop": stop} if stop is not None else {}
    futs = [(it, sampler.submit(ctx.prompt(it), t["group_size"], t["max_tokens"], t["temperature"], item=it, **kw)) for it in items]
    kept = 0
    for it, fut in futs:
        decs, cals, masks = [], [], []
        for s in fut.result():
            text, clean = ctx.codec.decode(s.tokens)
            g = tr.grade_text(ctx, text, it, clean)
            decs.append(g["decision"] + g["evidence"])
            cals.append(g["calibration"])
            masks.append(tr.p_token_mask([ctx.codec.token_text(x) for x in s.tokens]) if g["valid"] else [False] * len(s.tokens))
        if any(a != 0.0 for row in tr.factored_advantages(decs, cals, masks) for a in row):
            kept += 1
    return kept


def _ctx(cfg, data, backend, codec, c1s, out: Path, name: str):
    run_meter, meters = tr.build_meters(cfg)
    writer = _ListWriter()
    run_meter.sink = writer.write
    d = out / name
    d.mkdir(parents=True, exist_ok=True)
    ctx = tr.make_ctx(cfg, data, backend, codec, run_meter, meters, writer, d, {}, c1s)
    return ctx, writer


def run_sft_pilot(cfg, data, backend, codec, c1s, out: Path, lr_sft: float, c1_state: str = "fake://c1-state") -> dict:
    """One SFT pilot: Stage 1 at `lr_sft`, the format and composition checks, the dev slice, the Call-1 slice and the groups probe. Dev only: the held-out set is not touched."""
    pc = pilot_cfg(cfg, lr_sft=lr_sft)
    ctx, writer = _ctx(pc, data, backend, codec, c1s, out, f"sft_{lr_sft:g}")
    s1 = tr.run_stage1(ctx, c1_state)
    gate = tr.stage1_format_gate(ctx, s1)
    sampler = backend.sampler(s1["sampler"])
    meter = ctx.meters["stage1"]
    dev = tr.dev_slice(ctx.dev, pc["train"]["dev_n"], pc["train"]["dev_unclear_n"])
    res = tr.evaluate(ctx, sampler, dev, meter, 0.0, "pilot_dev")
    m = res["metrics"]
    m["within_pass_auc"] = within_pass_auc(res["rows"])
    call1 = tr.call1_heldout_ba(ctx, s1["sampler"], meter, 0.0)
    kept = groups_kept_probe(ctx, sampler, pc["pilot"]["groups_probe"])
    return {"lr_sft": lr_sft, "call1_ba": call1, "valid_json": gate["valid_rate"], "groups_kept": kept, "gate": gate, "metrics": m, "stage1": s1, "spent_usd": ctx.run_meter.spent}


def run_rl_pilot(cfg, data, backend, codec, c1s, out: Path, stage1: dict, lr_rl: float) -> dict:
    """One RL pilot from `stage1`: `pilot.rl_steps` steps at `lr_rl` in the batch the rule gives, the dev slice and the Call-1 slice at the last step (the periodic evaluations of `run_rl` read the same ones)."""
    pf = cfg["pilot"]
    pc = pilot_cfg(cfg, lr_rl=lr_rl, prompts_per_step=batch_for(cfg, lr_rl), rl_max_steps=pf["rl_steps"], no_stop_before_step=pf["rl_steps"])
    ctx, writer = _ctx(pc, data, backend, codec, c1s, out, f"rl_{lr_rl:g}")
    result = tr.run_rl(ctx, stage1)
    devs = [r for r in writer.records if r.get("kind") == "dev_eval"]
    steps = [r for r in writer.records if r.get("kind") == "rl_step" and _num(r.get("kl_policy_ref"))]
    last = devs[-1]["metrics"] if devs else {}
    w = int(pc["collapse"]["kl_rise_window"])
    kl = math.fsum(r["kl_policy_ref"] for r in steps[-w:]) / len(steps[-w:]) if steps else None
    return {"lr_rl": lr_rl, "batch": pc["train"]["prompts_per_step"], "call1_ba": last.get("call1_ba"), "valid_json": last.get("valid_rate"), "kl": kl, "metrics": last,
            "stop": result["stop"], "steps": result["steps"], "collapse": result["collapse"], "spent_usd": ctx.run_meter.spent}


def run_all(cfg, data, backend, codec, c1s, out: Path) -> dict:
    """The whole pilot against `backend` (the dry run's fake client here): the two SFT pilots, the SFT pick, the two RL pilots from the picked Stage 1, the RL pick."""
    pf = cfg["pilot"]
    sft = {lr: run_sft_pilot(cfg, data, backend, codec, c1s, out, lr) for lr in pf["lr_sft_grid"]}
    pick = sft_pick(sft, cfg["train"]["lr_sft"], pf)
    rl, rpick = {}, None
    if pick["lr_sft"] is not None:
        rl = {lr: run_rl_pilot(cfg, data, backend, codec, c1s, out, sft[pick["lr_sft"]]["stage1"], lr) for lr in pf["lr_rl_grid"]}
        rpick = rl_pick(rl, pf)
    return {"sft": {lr: {k: v for k, v in r.items() if k not in ("stage1",)} for lr, r in sft.items()}, "sft_pick": pick, "rl": rl, "rl_pick": rpick}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="C2 run-4 micro-pilot: dry run only (a paid pilot waits for the owner's yes)")
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--config", default=str(tr.CONFIG_PATH))
    ap.add_argument("--paid", action="store_true", help="refused: a paid pilot waits for the owner's yes in chat")
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--skill", type=float, default=0.55)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.paid:
        print("refused: a paid pilot waits for the owner's yes in chat; this build plans and dry-runs only", file=sys.stderr)
        return EXIT_REFUSED
    try:
        cfg = tr.load_config(args.config)
        tr.check_config(cfg)
        data = tr.load_data(Path(args.data_dir), cfg["heldout_pin"]["sha256"])
    except (ValueError, KeyError, OSError) as exc:
        print(f"refused: {tr._exc_text(exc)}", file=sys.stderr)
        return EXIT_REFUSED
    backend = tr.FakeBackend(skill=args.skill)
    codec = backend.codec(cfg["train"]["base_model"])
    c1s = tr.build_c1_call1(cfg, codec, tr.build_c1_slices(cfg))
    pl = plan(cfg, data, codec, c1s)
    print(json.dumps({"plan": pl}, sort_keys=True, default=str))
    out = Path(args.out_dir) if args.out_dir else Path(tempfile.mkdtemp(prefix="c2-pilot-dry-"))
    backend.open()
    res = run_all(cfg, data, backend, codec, c1s, out)
    print(json.dumps({"dry_run": {"sft_pick": res["sft_pick"], "rl_pick": res["rl_pick"]}}, sort_keys=True, default=str))
    return EXIT_OK if pl["fits"] else EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
