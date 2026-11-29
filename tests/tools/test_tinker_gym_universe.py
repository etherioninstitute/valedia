"""Offline tests for the C1 task universe (universe.py), the default training config, and the "no network, no tinker"
rule for the new gym modules."""
import ast
import hashlib
import importlib.util
import itertools
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GYM = REPO / "tools" / "tinker_gym"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"_gym_uni_test_{name}", GYM / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


uni = _load("universe")
dec = uni._decisions()


@pytest.fixture(scope="module")
def universe():
    return uni.build_all(0)


def test_every_family_has_enough_items_in_both_splits(universe):
    assert set(universe) == set(dec.FAMILIES) == {"pit_audit", "kalshi_traps"}
    for fam, splits in universe.items():
        for split, floor in uni.MIN_COUNTS.items():
            parts = splits[split]
            assert len(parts["tasks"]) >= floor and len(parts["call1"]) == len(parts["tasks"]), (fam, split)
            assert len(parts["call2"]) == len(parts["tasks"]) // 2


def test_no_item_repeats_within_an_epoch_and_none_is_in_both_splits(universe):
    for fam, splits in universe.items():
        for kind in ("call1", "call2"):
            keys = {s: [(i["question"], json.dumps(i["choices"])) for i in splits[s][kind]] for s in splits}
            for s, k in keys.items():
                assert len(set(k)) == len(k), (fam, s, kind)                    # no repeat in one pass over the list
            assert not set(keys["train"]) & set(keys["eval"]), (fam, kind)
            assert not {i["question"] for i in splits["train"][kind]} & {i["question"] for i in splits["eval"][kind]}
            for s in splits:
                order = dec.epoch_order(splits[s][kind], 1, 0)
                assert sorted(i["id"] for i in order) == sorted(i["id"] for i in splits[s][kind])


def test_the_answer_label_is_never_in_the_prompt_text(universe):
    for fam, splits in universe.items():
        f = dec.family(fam)
        labels = {f.positive, f.negative, *f.all_classes}
        for s, parts in splits.items():
            for it in itertools.chain(parts["call1"], parts["call2"]):
                text = (it["question"] + " " + " ".join(d for _, d in it["choices"])).lower()
                for label in labels:
                    assert label not in text and label.replace("_", " ") not in text, (fam, it["id"], label)


def test_written_files_are_deterministic_and_match_the_manifest(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    ma, mb = uni.write_all(a, 3), uni.write_all(b, 3)
    assert ma == mb and ma["files"]["pit_audit-eval-call1.jsonl"]["items"] >= 1000
    assert len(ma["files"]) == 2 * 2 * 3
    for name, meta in ma["files"].items():
        assert hashlib.sha256((a / name).read_bytes()).hexdigest() == meta["sha256"]
        assert (a / name).read_bytes() == (b / name).read_bytes()
    assert uni.write_all(tmp_path / "c", 4)["files"]["kalshi_traps-eval-call1.jsonl"]["sha256"] != \
        ma["files"]["kalshi_traps-eval-call1.jsonl"]["sha256"]
    assert uni.main(["--seed", "3", "--out-dir", str(tmp_path / "d")]) == 0
    assert json.loads((tmp_path / "d" / "manifest.json").read_text()) == ma


# --------------------------------------------------------------------------------- the default training config

def test_default_config_is_attention_only_rank_16():
    cfg = dec.load_training_config()
    assert cfg["adapter"] == {"rank": 16, "train_mlp": False, "train_attn": True, "train_unembed": False}
    assert json.loads(dec.CONFIG_PATH.read_text())["adapter"] == cfg["adapter"]
    assert dec.lora_kwargs("some/base-model") == {"base_model": "some/base-model", "rank": 16, "train_mlp": False,
                                                  "train_attn": True, "train_unembed": False}


DRIFTS = [("rank", 64), ("rank", 32), ("rank", 8), ("rank", 0), ("rank", 16.0), ("rank", True), ("rank", "16"),
          ("train_mlp", True), ("train_mlp", "no"), ("train_mlp", 0),
          ("train_attn", False), ("train_attn", 1), ("train_attn", None),
          ("train_unembed", True), ("train_unembed", 0)]


@pytest.mark.parametrize("field,value", DRIFTS)
def test_each_single_field_drift_is_refused_naming_the_field(tmp_path, field, value):
    cfg = json.loads(dec.CONFIG_PATH.read_text())
    assert dec.load_training_config(dec.CONFIG_PATH)["adapter"] == dec.DEFAULT_ADAPTER      # the default passes
    cfg["adapter"][field] = value
    p = tmp_path / "c.json"
    p.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match=f"adapter.{field}"):
        dec.load_training_config(p)
    with pytest.raises(ValueError):
        dec.lora_kwargs("some/base-model", p)


def test_the_named_bad_configs_are_refused(tmp_path):
    """The three the verifier passed through the old reader, and an all-false adapter."""
    base = json.loads(dec.CONFIG_PATH.read_text())
    for adapter in ({"rank": 64, "train_mlp": True, "train_attn": True, "train_unembed": False},
                    {"rank": 32, "train_mlp": False, "train_attn": True, "train_unembed": False},
                    {"rank": 16, "train_mlp": False, "train_attn": False, "train_unembed": False}):
        p = tmp_path / "c.json"
        p.write_text(json.dumps({**base, "adapter": adapter}))
        with pytest.raises(ValueError):
            dec.load_training_config(p)


@pytest.mark.parametrize("mutate", [lambda a: a.update(extra=1), lambda a: a.pop("train_unembed"),
                                    lambda a: a.pop("rank")])
def test_extra_and_missing_adapter_keys_are_refused(tmp_path, mutate):
    cfg = json.loads(dec.CONFIG_PATH.read_text())
    mutate(cfg["adapter"])
    p = tmp_path / "c.json"
    p.write_text(json.dumps(cfg))
    with pytest.raises(ValueError, match="adapter"):
        dec.load_training_config(p)
    p.write_text(json.dumps({**cfg, "adapter": [1]}))
    with pytest.raises(ValueError):
        dec.load_training_config(p)


# --------------------------------------------------------------------------------- no network, no tinker

NEW_MODULES = ("decisions", "kalshi_traps", "universe", "pit_audit")
FORBIDDEN = {"tinker", "tinker_cookbook", "socket", "urllib", "requests", "http", "httpx", "aiohttp", "ssl", "ftplib",
             "smtplib", "subprocess", "asyncio"}


@pytest.mark.parametrize("name", NEW_MODULES)
def test_modules_import_nothing_that_could_reach_the_network(name):
    """Only decisions.to_cookbook_decision imports tinker_cookbook, inside the function and at call time."""
    tree = ast.parse((GYM / f"{name}.py").read_text())
    top = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            top |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            top.add(node.module.split(".")[0])
    inside_function = set()
    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
        for node in ast.walk(fn):
            if isinstance(node, ast.ImportFrom) and node.module:
                inside_function.add(node.module.split(".")[0])
    bad = (top & FORBIDDEN) - ({"tinker_cookbook"} if name == "decisions" else set())
    assert not bad, (name, bad)
    module_level = {n.module.split(".")[0] for n in tree.body if isinstance(n, ast.ImportFrom) and n.module}
    assert "tinker_cookbook" not in module_level and "tinker" not in module_level


def test_the_import_check_can_fail(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("import socket\nfrom tinker import ServiceClient\n")
    tree = ast.parse(bad.read_text())
    names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert names & FORBIDDEN == {"socket", "tinker"}


# --------------------------------------------------------------------------------- the cutoff-probe format stub

def test_cutoff_probe_stub_states_the_plan_counts_and_holds_no_question():
    import re
    text = (GYM / "CUTOFF_PROBE.md").read_text()
    rows = re.findall(r"^\| (A|B|C)[^|]*\|[^|]*\|[^|]*\|\s*(\d+)\s*\|$", text, flags=re.M)
    counts = {k: int(v) for k, v in rows}
    assert counts == {"A": 68, "B": 208, "C": 16} and sum(counts.values()) == 292
    assert "four-way" in text and "<one sentence, no answer in it>" in text
    assert "N_global" in text and "2026-11-20" in text
    assert not re.search(r"\bWill\b[^\n]*\?", text)                                 # no real-looking question


# --------------------------------------------------------------------------------- held-out names stay out of train

def _held_out_forms():
    """family -> every form of every held-out label that must not appear in a train file: the name, the spaced name
    and the meaning string (also as it is JSON-escaped in a JSONL file)."""
    forms = {}
    for fam in dec.FAMILIES:
        f = dec.family(fam)
        held = sorted(set(f.all_classes) - set(f.train_classes))
        assert held
        out = set()
        for c in held:
            plain = getattr(f.module, "_MEANING", {}).get(c)                  # the JSON-form guide's wording too
            for form in (c, c.replace("_", " "), f.class_descriptions[c], *([plain] if plain else [])):
                out |= {form, json.dumps(form)[1:-1]}
        forms[fam] = out
    return forms


def test_no_held_out_name_or_meaning_is_in_any_train_file(tmp_path):
    forms = _held_out_forms()
    all_forms = set().union(*forms.values())
    uni.write_all(tmp_path, 0)
    train_files = sorted(tmp_path.glob("*-train-*.jsonl"))
    assert len(train_files) == 6                                     # 2 families x tasks, call1, call2
    for path in train_files:
        text = path.read_text().lower()
        for form in all_forms:                                       # either family's held-out names, in either file
            assert form.lower() not in text, (path.name, form)
    # two-way: the same scan finds them where they belong, so it can fail
    for fam in dec.FAMILIES:
        ev = (tmp_path / f"{fam}-eval-call2.jsonl").read_text().lower()
        assert any(form.lower() in ev for form in forms[fam]), fam
    assert any(form.lower() in (tmp_path / "pit_audit-eval-tasks.jsonl").read_text().lower()
               for form in forms["pit_audit"])                       # the eval guide lists every mechanism
