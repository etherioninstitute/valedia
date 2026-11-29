"""The C1 task universe: both families, both splits, both calls, from one seed. No network, no tinker import.

    python universe.py --seed 0 --out-dir out/      # JSONL files and manifest.json (counts and SHA-256 of each file)

Per family: at least 5,000 train and 1,000 eval tasks (call 1), and one call-2 item for every flagged task; seeded and
deterministic; no repeated item within a list (so none within an epoch); the answer label is never in an item's
question or choice descriptions; no item is in both splits. Held-out leak mechanisms and trap classes are never a
choice in a train item (decisions.py). tests/tools/test_tinker_gym_universe.py checks each of these.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MIN_COUNTS = {"train": 5000, "eval": 1000}


def _decisions():
    spec = importlib.util.spec_from_file_location("_gym_universe_dec", HERE / "decisions.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def build_all(seed: int = 0) -> dict:
    """{family: {split: {"tasks", "call1", "call2"}}}."""
    dec = _decisions()
    return {f: {s: dec.build(f, s, seed) for s in ("train", "eval")} for f in dec.FAMILIES}


def _jsonl(items: list[dict]) -> str:
    return "".join(json.dumps(i, sort_keys=True) + "\n" for i in items)


def write_all(out_dir: str | Path, seed: int = 0) -> dict:
    """Writes <family>-<split>-{tasks,call1,call2}.jsonl and manifest.json into out_dir; returns the manifest."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    manifest = {"seed": seed, "files": {}}
    for fam, splits in build_all(seed).items():
        for split, parts in splits.items():
            for kind, items in parts.items():
                name = f"{fam}-{split}-{kind}.jsonl"
                text = _jsonl(items)
                (out / name).write_text(text, encoding="utf-8")
                manifest["files"][name] = {"items": len(items), "sha256": hashlib.sha256(text.encode()).hexdigest()}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="write the C1 task universe (JSONL)")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args(argv)
    write_all(args.out_dir, args.seed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
