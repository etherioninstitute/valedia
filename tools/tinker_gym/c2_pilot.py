"""The C2 run-4 micro-pilot (Carbon, run-4 ruling R1/R2/R5): one Stage-1 seed and two short RL pilots that pick `lr_rl` and run 4's shape and KL coefficient before the run-4 money is booked. This build is CODE AND DRY RUN ONLY: `--paid` is refused,
a paid pilot waits for the owner's yes.

    Stage-1 seed  Stage 1 at `train.lr_sft` (no SFT sweep), scored on the composition check, the dev slice, C1's Call-1 slice and a $-small probe of how many groups of 6 samples (32 train prompts, T = 1.0) carry a gradient;
                  any of `seed_filters` stops the pilots.
    RL pilots     from the seed, `pilot.rl_steps` RL steps at each `pilot.lr_rl_grid` rate (batch 6 x 48 from `pilot.lr_rl_big_batch_from`, else 6 x 32), dev slice and Call-1 slice at the last step.
    The held-out set is never opened here: a pilot reads the train and dev splits and C1's own evaluation slice, nothing else.

The pick is a pure function of the numbers a pilot returns (`rl_pick`), tested on its own: hard filters first, then the untargeted-family score with near-ties to the within-PASS p_leak AUC; `run4_plan` turns it into run 4's shape.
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
    """The two numbers a pick compares (Carbon, run-4 ruling R2): `primary` = 0.5 x the mean + 0.5 x the minimum of the balanced accuracies of the 3 UNTARGETED dev families only (a targeted family never enters it), and `auc` the within-PASS
    AUC (None counts as 0.5: no signal). `primary` is -1 when any untargeted family has no balanced accuracy."""
    fams = metrics.get("by_family", {})
    unt = [fams[f]["balanced_accuracy"] for f in tr.UNTARGETED_DEV if f in fams and _num(fams[f].get("balanced_accuracy"))]
    auc = metrics.get("within_pass_auc")
    auc = auc if _num(auc) else 0.5
    if len(unt) != len(tr.UNTARGETED_DEV):
        return {"primary": -1.0, "auc": auc}
    return {"primary": 0.5 * (math.fsum(unt) / len(unt)) + 0.5 * min(unt), "auc": auc}


def min_family_ba(metrics: dict) -> float | None:
    """The lowest balanced accuracy over ALL dev families of an evaluation (None when there is none, or when a family has no finite one)."""
    bas = [f.get("balanced_accuracy") for f in metrics.get("by_family", {}).values()]
    return min(bas) if bas and all(_num(b) for b in bas) else None


def seed_filters(r: dict, pf: dict, t: dict) -> list[str]:
    """The stop rules of the pilots' Stage-1 seed (one run at train.lr_sft; ruling R1): the reasons it stops the pilots (empty: they go on). Composition dev macro BA under train.stage1_dev_ba_min, Call-1 under
    pilot.call1_ba_min, valid JSON under pilot.valid_json_min, groups kept under pilot.groups_kept_min of pilot.groups_probe."""
    out = []
    if not (_num(r.get("composition_ba")) and r["composition_ba"] >= t["stage1_dev_ba_min"]):
        out.append("composition")
    if not (_num(r.get("call1_ba")) and r["call1_ba"] >= pf["call1_ba_min"]):
        out.append("call1")
    if not (_num(r.get("valid_json")) and r["valid_json"] >= pf["valid_json_min"]):
        out.append("valid_json")
    if not (_num(r.get("groups_kept")) and r["groups_kept"] >= pf["groups_kept_min"]):
        out.append("groups_kept")
    return out


def rl_filters(r: dict, pf: dict, stage1_min8: float | None) -> list[str]:
    """The hard filters of an RL pilot at its last step: Call-1, valid JSON, a confident-miss rate strictly under pilot.dev_cm_max, the 10-step mean KL inside [kl_lo, kl_hi], and the lowest balanced accuracy over all dev families at least
    the Stage-1 seed's lowest minus pilot.min8_margin (ruling R2; no Stage-1 figure: the filter fails)."""
    out = []
    if not (_num(r.get("call1_ba")) and r["call1_ba"] >= pf["call1_ba_min"]):
        out.append("call1")
    if not (_num(r.get("valid_json")) and r["valid_json"] >= pf["valid_json_min"]):
        out.append("valid_json")
    cm = r.get("metrics", {}).get("confident_miss_rate")
    if not (_num(cm) and cm < pf["dev_cm_max"]):
        out.append("confident_miss")
    kl = r.get("kl")
    if not (_num(kl) and pf["kl_lo"] <= kl <= pf["kl_hi"]):
        out.append("kl")
    m8 = min_family_ba(r.get("metrics", {}))
    if not (_num(stage1_min8) and m8 is not None and m8 >= stage1_min8 - pf["min8_margin"]):
        out.append("min8")
    return out


def rl_pick(results: dict, pf: dict, stage1_min8: float | None) -> dict:
    """results: {lr_rl: {"call1_ba", "valid_json", "kl", "metrics"}}. The filters first; then the highest `primary`, where every rate within `tie_within` of the best is a tie that goes to the higher within-PASS AUC, then to the lower rate.
    Returns {"lr_rl", "kl", "why", "out"} (lr_rl None: no rate passes, run 4 is not booked)."""
    out = {lr: rl_filters(r, pf, stage1_min8) for lr, r in results.items()}
    ok = [lr for lr, why in out.items() if not why]
    if not ok:
        return {"lr_rl": None, "kl": None, "why": "no learning rate passes the filters", "out": out}
    q = {lr: quality(results[lr]["metrics"]) for lr in ok}
    top = max(q[lr]["primary"] for lr in ok)
    tied = [lr for lr in ok if top - q[lr]["primary"] <= pf["tie_within"]]
    best = max(tied, key=lambda lr: (q[lr]["auc"], -lr))
    return {"lr_rl": best, "kl": results[best]["kl"], "why": "best of those that pass" if len(tied) == 1 else f"tie within {pf['tie_within']:g}: the higher within-PASS AUC", "out": out}


def run4_plan(cfg: dict, pick: dict) -> dict | None:
    """Run 4's rate, batch, steps and KL coefficient from the RL pick (None: no pick, run 4 is not booked): the trainer's own `run4_shape` and `run4_kl_coef`."""
    if pick is None or pick.get("lr_rl") is None:
        return None
    return {**tr.run4_shape(cfg, pick["lr_rl"]), "kl_coef": tr.run4_kl_coef(pick["kl"], cfg)}


# ------------------------------------------------------------------------------------------------ the plan (cost)

def pilot_cfg(cfg: dict, **train) -> dict:
    out = copy.deepcopy(cfg)
    out["train"].update(train)
    return out


def plan(cfg: dict, data: dict, codec, c1s: dict) -> dict:
    """The money of the whole pilot from the real prompt lengths: every number an upper bound (every sample runs to `max_tokens`), the same formulas as `estimate`.
    {"sft": the Stage-1 seed, "rl": {lr_rl: per RL pilot}, "total", "budget", "fits", "per_pilot_cap": the cap each pilot would be booked at (1.15 x its estimate, to the cent),
    "run4": {lr_rl: run 4's estimate in the shape that rate would give it (`run4_shape`): steps, prompts, upper bound, with the reserve, whether it fits the caps}}."""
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
    total = sft + sum(rl.values())                                         # one Stage-1 seed (no SFT sweep) and the RL pilots
    cap = lambda x: math.ceil(x * 1.15 * 100) / 100
    run4 = {}
    for lr in pf["lr_rl_grid"]:
        e = tr.estimate(pilot_cfg(cfg, **tr.run4_shape(cfg, lr)), data, codec, c1s)
        run4[lr] = {**tr.run4_shape(cfg, lr), "upper_bound": e["total_upper_bound"], "with_reserve": e["total_with_unmetered_reserve"], "fits": e["fits"]}
    return {"sft": sft, "rl": rl, "total": total, "budget": pf["budget_usd"], "fits": total <= pf["budget_usd"], "run4": run4,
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
    return {"lr_sft": lr_sft, "call1_ba": call1, "valid_json": gate["valid_rate"], "composition_ba": gate.get("composition_ba"), "groups_kept": kept, "gate": gate, "metrics": m, "stage1": s1, "spent_usd": ctx.run_meter.spent}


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
    """The whole pilot against `backend` (the dry run's fake client here): the Stage-1 seed at train.lr_sft and its stop rules, the two RL pilots from it, the RL pick and run 4's plan."""
    pf = cfg["pilot"]
    seed = run_sft_pilot(cfg, data, backend, codec, c1s, out, cfg["train"]["lr_sft"])
    stops = seed_filters(seed, pf, cfg["train"])
    rl, rpick = {}, None
    if not stops:
        rl = {lr: run_rl_pilot(cfg, data, backend, codec, c1s, out, seed["stage1"], lr) for lr in pf["lr_rl_grid"]}
        rpick = rl_pick(rl, pf, min_family_ba(seed["metrics"]))
    return {"seed": {k: v for k, v in seed.items() if k != "stage1"}, "seed_stops": stops, "rl": rl, "rl_pick": rpick, "run4": run4_plan(cfg, rpick)}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="C2 run-4 micro-pilot: dry run only (a paid pilot waits for the owner's yes)")
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--config", default=str(tr.CONFIG_PATH))
    ap.add_argument("--paid", action="store_true", help="refused: a paid pilot waits for the owner's yes in chat")
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--run-id", default=None, help="a paid pilot's run id (a paid pilot is refused in this build)")
    ap.add_argument("--c1-checkpoint", default=None, help="a paid pilot's C1 state path, tinker://... (a paid pilot is refused in this build)")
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
    pick = {"seed_stops": res["seed_stops"], "rl_pick": res["rl_pick"], "run4": res["run4"]}
    (out / "pick.json").write_text(json.dumps(pick, sort_keys=True, default=str) + "\n", encoding="utf-8")      # what RUN4_PAID.sh reads for run 4's --pilot-winner and --pilot-kl
    print(json.dumps({"dry_run": pick}, sort_keys=True, default=str))
    return EXIT_OK if pl["fits"] else EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
