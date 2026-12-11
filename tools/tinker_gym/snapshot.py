"""A read-only snapshot of the validator modules, taken from one fixed repo commit.

The grader imports the repo's own validators (strategy spec check, idea ledger). So that a model-driven training run
can never reach the live tree, the grader imports them from a plain folder, not from the repository:

    git archive <sha> <paths> | tar -x -C ~/valedia-data/tinker_gym/snapshot_<sha12>/

The folder is NOT a git checkout (no .git, so nothing that records "git HEAD + diff" can pick up the repository).
A `SHA256SUMS` manifest lists every file; `verify()` refuses a folder whose files differ from it, that has a file
the manifest does not list, or that lacks one it lists. grade.py's launcher calls it before every grading run.

CLOSURE. What grade.py imports from the repo is `valedia_trader.research_loop.strategy` (RuleStrategy.from_spec) and
`valedia_trader.research_loop.ledger` (HypothesisLedger.propose). Their import closure, measured by importing them in
a subprocess and listing sys.modules, is these four modules (numpy and pandas come from the interpreter's own
packages, not from the repo):
    valedia_trader, valedia_trader.research_loop, ...research_loop.strategy, ...research_loop.ledger
`valedia_trader.research_loop.gauntlet` (home of Prediction) is NOT in the snapshot: its closure is 17 repo modules
(backtest.engine, quant_engine level1-10, diagnostics) and pulls cvxpy, statsmodels, sklearn, xgboost, polars and
more, about 1.4 s of import against 0.2 s. grade.py re-implements Prediction's pure field check instead (gauntlet.py
lines 82-103 and the helpers _real/_judge_mark at 317-339), and the test suite checks the two against each other
case by case. `check_closure()` re-measures the closure.

    python snapshot.py build [--dest-root DIR] [--repo DIR]     # build the snapshot for PINNED_SHA
    python snapshot.py verify DIR
    python snapshot.py closure DIR
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

PINNED_SHA = "1fdc6f7ea7aa47c4000ce65c4a1b04d108c38ece"
PATHS = (
    "valedia_trader/__init__.py",
    "valedia_trader/research_loop/__init__.py",
    "valedia_trader/research_loop/strategy.py",
    "valedia_trader/research_loop/ledger.py",
)
# what the grader imports from the snapshot; the closure of these must lie inside PATHS
GRADER_IMPORTS = ("valedia_trader.research_loop.strategy", "valedia_trader.research_loop.ledger")
MANIFEST = "SHA256SUMS"
DEFAULT_ROOT = Path.home() / "valedia-data" / "tinker_gym"
REPO = Path(__file__).resolve().parents[2]


class SnapshotError(RuntimeError):
    pass


def snapshot_dir(sha: str = PINNED_SHA, root: Path = DEFAULT_ROOT) -> Path:
    return Path(root) / f"snapshot_{sha[:12]}"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _files(directory: Path) -> list[str]:
    """Every file under `directory` (relative, sorted), the manifest excluded. A symlink is reported as such so that
    verify() can refuse it."""
    out = []
    for dirpath, dirs, names in os.walk(directory):
        for d in dirs:
            if os.path.islink(os.path.join(dirpath, d)):
                raise SnapshotError(f"a folder in the snapshot is a symlink: {d}")
        for n in names:
            rel = os.path.relpath(os.path.join(dirpath, n), directory)
            if rel != MANIFEST:
                out.append(rel)
    return sorted(out)


def write_manifest(directory: Path) -> Path:
    lines = [f"{_sha256(directory / rel)}  {rel}\n" for rel in _files(directory)]
    path = directory / MANIFEST
    if path.exists():
        path.chmod(0o644)
    path.write_text("".join(lines), encoding="utf-8")
    return path


def verify(directory: str | Path) -> list[str]:
    """Return the sorted list of files the manifest covers; raise SnapshotError on any mismatch."""
    directory = Path(directory)
    manifest = directory / MANIFEST
    if not directory.is_dir() or not manifest.is_file():
        raise SnapshotError(f"no snapshot with a {MANIFEST} at {directory}")
    if (directory / ".git").exists():
        raise SnapshotError("a snapshot must not be a git checkout")
    listed: dict[str, str] = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        digest, sep, rel = line.partition("  ")
        if not sep or len(digest) != 64 or not rel or rel.startswith("/") or ".." in Path(rel).parts or rel in listed:
            raise SnapshotError(f"malformed {MANIFEST} line: {line[:80]!r}")
        listed[rel] = digest
    present = _files(directory)
    if sorted(listed) != present:
        extra, missing = sorted(set(present) - set(listed)), sorted(set(listed) - set(present))
        raise SnapshotError(f"snapshot files differ from the manifest: unlisted {extra}, missing {missing}")
    for rel, digest in listed.items():
        p = directory / rel
        if p.is_symlink() or _sha256(p) != digest:
            raise SnapshotError(f"snapshot file changed: {rel}")
    return sorted(listed)


def _read_only(directory: Path) -> None:
    for dirpath, dirs, names in os.walk(directory, topdown=False):
        for n in names:
            os.chmod(os.path.join(dirpath, n), stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        os.chmod(dirpath, stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)


def make_writable(directory: str | Path) -> None:
    """Undo _read_only (for deleting a snapshot)."""
    for dirpath, dirs, names in os.walk(directory):
        os.chmod(dirpath, 0o755)
        for n in names:
            os.chmod(os.path.join(dirpath, n), 0o644)


def build(sha: str = PINNED_SHA, root: Path = DEFAULT_ROOT, repo: Path = REPO) -> Path:
    """Extract PATHS of commit `sha` into root/snapshot_<sha12>/ and write the manifest. An existing snapshot is
    verified and reused, never overwritten."""
    dest = snapshot_dir(sha, root)
    if dest.exists():
        verify(dest)
        return dest
    full = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", f"{sha}^{{commit}}"],
                          capture_output=True, text=True)
    if full.returncode != 0 or full.stdout.strip() != sha:
        raise SnapshotError(f"{sha} is not a full commit id present in {repo}")
    dest.mkdir(parents=True)
    try:
        arch = subprocess.Popen(["git", "-C", str(repo), "archive", sha, *PATHS], stdout=subprocess.PIPE)
        tar = subprocess.run(["tar", "-x", "-C", str(dest)], stdin=arch.stdout, capture_output=True)
        arch.stdout.close()
        if arch.wait() != 0 or tar.returncode != 0:
            raise SnapshotError(f"git archive | tar failed: {tar.stderr.decode(errors='replace')[:200]}")
        write_manifest(dest)
        _read_only(dest)
        if sorted(verify(dest)) != sorted(PATHS):
            raise SnapshotError("the snapshot does not hold exactly the listed paths")
    except BaseException:
        make_writable(dest)
        import shutil
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


def check_closure(directory: str | Path, python: str = sys.executable) -> list[str]:
    """Import GRADER_IMPORTS in a fresh interpreter whose repo modules can come only from `directory`, and return the
    repo modules that loaded. Raise SnapshotError if any loaded from outside the snapshot or is missing from it."""
    directory = Path(directory).resolve()
    code = (
        "import sys, importlib, json\n"
        f"sys.path.insert(0, {str(directory)!r})\n"
        f"for m in {list(GRADER_IMPORTS)!r}: importlib.import_module(m)\n"
        "mods = {k: getattr(v, '__file__', None) for k, v in sys.modules.items() if k.split('.')[0] == 'valedia_trader'}\n"
        "print(json.dumps(mods))\n")
    env = {"HOME": os.environ.get("HOME", ""), "PATH": "/usr/bin:/bin", "PYTHONNOUSERSITE": "1"}
    res = subprocess.run([python, "-I", "-B", "-c", code], capture_output=True, text=True, env=env, cwd="/")
    if res.returncode != 0:
        raise SnapshotError(f"closure import failed: {res.stderr[-300:]}")
    mods = json.loads(res.stdout.strip().splitlines()[-1])
    for name, f in mods.items():
        if not f or not str(Path(f).resolve()).startswith(str(directory) + os.sep):
            raise SnapshotError(f"{name} loaded from outside the snapshot: {f}")
        if os.path.relpath(Path(f).resolve(), directory) not in PATHS:
            raise SnapshotError(f"{name} ({f}) is in the closure but not in PATHS")
    return sorted(mods)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--dest-root", default=str(DEFAULT_ROOT))
    b.add_argument("--repo", default=str(REPO))
    v = sub.add_parser("verify")
    v.add_argument("dir")
    c = sub.add_parser("closure")
    c.add_argument("dir")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "build":
            print(build(PINNED_SHA, Path(a.dest_root), Path(a.repo)))
        elif a.cmd == "verify":
            print(json.dumps(verify(a.dir)))
        else:
            print(json.dumps(check_closure(a.dir)))
    except SnapshotError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
