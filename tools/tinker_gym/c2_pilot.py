"""The C2 run-4 pilot pick (Carbon, run-4 ruling R1/R2/R5; the coordinator's decision 1). READ-ONLY: it calls no client and books nothing. The Stage-1 seed and the two RL pilots are ordinary c2_train.py runs
(`--mode seed`, `--mode pilot`), each with its own run id, booking and cap; this file reads their final.json, applies the seed's stop rules (`seed_filters`), the RL filters (`rl_filters`) and the pick (`rl_pick`), and prints the
`--pilot-winner` / `--pilot-kl` that run 4 takes (`run4_plan` is the shape and KL coefficient they give it).

    seed     composition dev BA, Call-1, valid JSON, groups kept (any miss stops the pilots and run 4).
    pilots   Call-1, valid JSON, CM < 0.03, the 10-step mean KL at the last step in [kl_lo, kl_hi], the min over all dev families >= the seed's - min8_margin, run to its last step (no collapse stop); then the untargeted-family score, near-ties to the within-PASS AUC.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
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
    pilot.call1_ba_min, valid JSON under pilot.valid_json_min or measured on fewer than pilot.valid_json_probe_n answers (`valid_json_n`; Carbon tinker-run4-seedstop-2: at n = 60 the 0.99 floor was 60/60), groups kept under
    pilot.groups_kept_min of pilot.groups_probe."""
    out = []
    if not (_num(r.get("composition_ba")) and r["composition_ba"] >= t["stage1_dev_ba_min"]):
        out.append("composition")
    if not (_num(r.get("call1_ba")) and r["call1_ba"] >= pf["call1_ba_min"]):
        out.append("call1")
    n = r.get("valid_json_n")
    if not (_num(r.get("valid_json")) and r["valid_json"] >= pf["valid_json_min"] and type(n) is int and n >= pf["valid_json_probe_n"]):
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
    if r.get("stop", "max_steps") != "max_steps":
        out.append("stopped")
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


# ------------------------------------------------------------------------------------------------ reading the runs

EXIT_STOP = 3


def read_final(run_dir: Path) -> dict:
    """A run's final.json (a ValueError when it is missing or not a JSON object)."""
    try:
        data = json.loads((Path(run_dir) / "final.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"no readable final.json in the run folder ({type(exc).__name__})") from None
    if not isinstance(data, dict):
        raise ValueError("final.json is not a JSON object")
    return data


def pilot_shape_problem(cfg: dict, p: dict) -> str | None:
    """Why a pilot's record is not the ruling's shape (None: it is): planned for exactly pilot.rl_steps steps, the batch rule's prompts per step for its rate (32 at 1.5e-05, 48 at 3e-05), train.group_size samples a prompt, and exactly
    pilot.rl_steps steps taken, unless its collapse watch stopped it earlier (then fewer, and `rl_filters` fails it)."""
    n = cfg["pilot"]["rl_steps"]
    if p.get("planned_steps") != n:
        return "a pilot was not planned for exactly pilot.rl_steps steps"
    if p.get("batch") != batch_for(cfg, p["lr_rl"]) or p.get("group_size") != cfg["train"]["group_size"]:
        return "a pilot's batch is not the batch rule's prompts per step x train.group_size for its rate"
    steps = p.get("steps")
    if isinstance(steps, bool) or not isinstance(steps, int) or not (steps == n or (p.get("stop") == "collapse" and 0 <= steps < n)):
        return "a pilot did not take exactly pilot.rl_steps steps (and was not stopped early by its collapse watch)"
    return None


def seed_record(seed: dict, probe: dict | None = None, seed_name: str | None = None) -> dict:
    """What the seed's stop rules read: its own record, with the valid-JSON rate and its count (`valid_json_n`) from the seed probe when one is given (c2_train --mode seed-probe of THIS seed: its final.json names the seed run and its
    Stage-1 sampler, on the same model), else from the seed's own format check (`valid_json_n`, or the gate's n). A ValueError for a probe of another seed or one that did not end cleanly."""
    r = dict(seed["seed"])
    if probe is None:
        r["valid_json_n"] = r.get("valid_json_n", (seed.get("stage1_gate") or {}).get("n"))
        return r
    pr = probe.get("probe")
    if probe.get("mode") != "seed-probe" or type(probe.get("exit_code")) is not int or probe.get("exit_code") != 0 or not isinstance(pr, dict):
        raise ValueError("the seed probe did not end cleanly in --mode seed-probe (exit 0 with a probe record)")
    if pr.get("sampler") != r.get("stage1_sampler") or (seed_name is not None and pr.get("seed_run") != seed_name) or probe.get("base_model") != seed.get("base_model"):
        raise ValueError("the seed probe is not of this seed run (its seed run, Stage-1 sampler and model must be the seed's)")
    r["valid_json"], r["valid_json_n"] = pr.get("valid_json"), pr.get("n")
    return r


def seed_from_run(cfg: dict, seed: dict, probe: dict | None = None, seed_name: str | None = None) -> dict:
    """The seed alone (before any pilot is booked): a refusal (ValueError) when it did not end cleanly in --mode seed (or its probe is not of it); else {"stop": None or the reason, "seed_stops", "args": []}."""
    if seed.get("mode") != "seed" or seed.get("exit_code") != 0 or not isinstance(seed.get("seed"), dict):
        raise ValueError("the seed run did not end cleanly in --mode seed (exit 0 with a seed record)")
    stops = seed_filters(seed_record(seed, probe, seed_name), cfg["pilot"], cfg["train"])
    return {"stop": "the Stage-1 seed misses: " + ", ".join(stops) if stops else None, "seed_stops": stops, "args": []}


def pick_from_runs(cfg: dict, seed: dict, pilots: list[dict], probe: dict | None = None, seed_name: str | None = None) -> dict:
    """The pick from the seed's and the pilots' final.json. A run that did not end cleanly in its own mode is a refusal (ValueError); a seed that misses a stop rule, or pilots none of which passes, is a stop.
    Returns {"stop": None or the reason, "seed_stops", "rl_pick", "run4", "args"} (`args` the run-4 flags, None on a stop)."""
    pf = cfg["pilot"]
    first = seed_from_run(cfg, seed, probe, seed_name)
    rows = {}
    for f in pilots:
        if f.get("mode") != "pilot" or f.get("exit_code") != 0 or not isinstance(f.get("pilot"), dict):
            raise ValueError("a pilot run did not end cleanly in --mode pilot (exit 0 with a pilot record)")
        if (f.get("stage1_from") or {}).get("state") != seed["seed"].get("stage1_state"):
            raise ValueError("a pilot did not start from this seed's Stage-1 state")
        lr = f["pilot"].get("lr_rl")
        if lr not in pf["lr_rl_grid"] or lr in rows:
            raise ValueError("the pilots must be one run at each rate of pilot.lr_rl_grid")
        why = pilot_shape_problem(cfg, f["pilot"])
        if why:
            raise ValueError(why)
        rows[lr] = f["pilot"]
    if sorted(rows) != sorted(pf["lr_rl_grid"]):
        raise ValueError("the pilots must be one run at each rate of pilot.lr_rl_grid")
    if first["stop"]:
        return {**first, "rl_pick": None, "run4": None, "args": None}
    pick = rl_pick(rows, pf, min_family_ba(seed["seed"].get("metrics", {})))
    if pick["lr_rl"] is None:
        return {"stop": "neither RL pilot passes the filters", "seed_stops": [], "rl_pick": pick, "run4": None, "args": None}
    return {"stop": None, "seed_stops": [], "rl_pick": pick, "run4": run4_plan(cfg, pick), "args": ["--pilot-winner", repr(pick["lr_rl"]), "--pilot-kl", repr(pick["kl"])]}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="C2 run-4 pilot pick: reads the seed's and the pilots' final.json (read-only) and prints run 4's --pilot-winner / --pilot-kl")
    ap.add_argument("--config", default=str(tr.CONFIG_PATH))
    ap.add_argument("--seed-run", required=True, help="the seed run's folder (c2_train.py --mode seed)")
    ap.add_argument("--pilot-run", action="append", default=[], help="a pilot run's folder (c2_train.py --mode pilot); once per pilot")
    ap.add_argument("--seed-probe", default=None, help="the seed probe's run folder (c2_train.py --mode seed-probe of this seed): its valid-JSON rate and count replace the seed's own")
    ap.add_argument("--seed-only", action="store_true", help="judge the seed alone (before any pilot is booked): exit 0 when it passes its stop rules, 3 when it misses one")
    return ap


def main(argv: list[str] | None = None) -> int:
    """Exit 0 with the run-4 flags as the last line (--seed-only: the seed passes); 3 on a stop (the seed misses, or no pilot passes); 2 when the runs cannot be read or did not end cleanly."""
    args = build_parser().parse_args(argv)
    try:
        cfg = tr.load_config(args.config)
        if args.seed_only == bool(args.pilot_run):
            raise ValueError("give --seed-only or the pilots' --pilot-run folders, not both and not neither")
        seed = read_final(Path(args.seed_run))
        probe = None if args.seed_probe is None else read_final(Path(args.seed_probe))
        name = Path(args.seed_run).name
        res = seed_from_run(cfg, seed, probe, name) if args.seed_only else pick_from_runs(cfg, seed, [read_final(Path(p)) for p in args.pilot_run], probe, name)
    except (ValueError, KeyError, OSError) as exc:
        print(f"refused: {tr._exc_text(exc)}", file=sys.stderr)
        return EXIT_REFUSED
    print(json.dumps({k: v for k, v in res.items() if k != "args"}, sort_keys=True, default=str))
    if res["stop"]:
        print(f"STOP: {res['stop']}", file=sys.stderr)
        return EXIT_STOP
    if res["args"]:
        print(" ".join(res["args"]))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
