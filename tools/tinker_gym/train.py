"""Tinker C0: ONE reinforcement-learning step, 2 prompts x 2 samples, then a checkpoint save and a download attempt.

Not a training loop: there is no flag that makes it run more than one step. What goes to Tinker's servers: the two
synthetic prompts (gen_tasks.py), the model's samples, the rewards as advantages, and the LoRA weights it trains.
Nothing from the repository, its data, ledger or journal. The grader (grade.py) runs locally in a separate scrubbed
process against a read-only snapshot of the validators.

Run it from ~/valedia-data/tinker_gym (see README.md), always with TINKER_TELEMETRY=0 in a scrubbed environment:

    env -i HOME="$HOME" PATH="$HOME/.local/bin:/usr/bin:/bin" TINKER_TELEMETRY=0 \
        .venv/bin/python <worktree>/tools/tinker_gym/train.py --dry-run

It refuses to start unless TINKER_TELEMETRY is "0", the working folder is outside any git repository, and
TINKER_CREDENTIAL_CMD is unset. It never reads or prints a credential: the SDK finds its own stored one under HOME.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent     # gen_tasks, grade, snapshot sit beside this file; main() puts it on sys.path

DEFAULT_MODEL = "thinkingmachines/Inkling-2-Mini:peft:65536:free"
GYM_HOME = Path.home() / "valedia-data" / "tinker_gym"
RUNS_DIR = GYM_HOME / "runs"
DOWNLOAD_ROOT = Path.home() / "valedia-data" / "tinker.noindex"
N_GROUPS, GROUP_SIZE = 2, 2                    # C0: fixed on purpose
MAX_BYTES_PER_S = 3_000_000                    # checkpoint download throttle: at most 3 MB/s
DEFAULT_MAX_DOWNLOAD_MB = 2048
RESULT_TIMEOUT_S = 900.0
STATE_TTL_S = 7 * 24 * 3600
EXPORT_TTL_S = 3600                            # the temporary export is deleted right after the download

log = logging.getLogger("tinker_gym")


# ------------------------------------------------------------------------------------------- refusals

def inside_git_repo(path: Path) -> bool:
    p = Path(path).resolve()
    return any((d / ".git").exists() for d in (p, *p.parents))


FREE_MODEL_IDS = (DEFAULT_MODEL,)      # the exact free model ids C0 may run: an allowlist, not a suffix test


def model_problem(model: str) -> str | None:
    """C0 is free-only by design: it has no cost cap and no spend ledger, so only an id on the exact free allowlist may
    run. (A name that merely ends in ':free' is not enough.)"""
    if not isinstance(model, str) or model not in FREE_MODEL_IDS:
        return (f"model {model!r} is not on the free allowlist {list(FREE_MODEL_IDS)}: C0 has no cost cap or ledger and "
                f"runs on free models only")
    return None


def preflight(environ, cwd: Path) -> list[str]:
    """The reasons not to start (empty: go). Runs before tinker is imported. Reads variable NAMES and the one value
    of TINKER_TELEMETRY; never a key."""
    problems = []
    if environ.get("TINKER_TELEMETRY") != "0":
        problems.append('TINKER_TELEMETRY must be exactly "0" (telemetry is on unless it is)')
    if "TINKER_CREDENTIAL_CMD" in environ:
        problems.append("TINKER_CREDENTIAL_CMD is set (it would run a shell command to fetch a key)")
    for name, why in (("TINKER_BASE_URL", "it would send everything to another host"),
                      ("TINKER_API_KEY", "the SDK's own stored credential is the only allowed source")):
        if name in environ:
            problems.append(f"{name} is set ({why})")
    if inside_git_repo(cwd):
        problems.append(f"working folder {cwd} is inside a git repository (run from {GYM_HOME})")
    if not environ.get("HOME"):
        problems.append("HOME is not set (the SDK looks for its stored credential there)")
    return problems


# --------------------------------------------------------------------------------------- download throttle

class DownloadError(RuntimeError):
    def __init__(self, message: str, files: list[str], nbytes: int):
        super().__init__(message)
        self.files, self.nbytes = list(files), nbytes


class CapExceeded(RuntimeError):
    pass


def throttled_copy(src, dst, max_bytes_per_s: int = MAX_BYTES_PER_S, chunk: int = 64 * 1024,
                   clock=time.monotonic, sleep=time.sleep, limit: int | None = None) -> int:
    """Copy `src` to `dst` (binary file objects) so that the running average never exceeds `max_bytes_per_s`.
    With `limit`, raise CapExceeded as soon as more than `limit` bytes have been READ (nothing past it is written)."""
    start, total = clock(), 0
    while True:
        data = src.read(chunk)
        if not data:
            return total
        if limit is not None and total + len(data) > limit:
            raise CapExceeded(f"more than {limit} bytes read")
        dst.write(data)
        total += len(data)
        ahead = total / max_bytes_per_s - (clock() - start)
        if ahead > 0:
            sleep(ahead)


def _safe_target(base: Path, name) -> Path | None:
    """The file's place under `base`, or None for a name that is empty, ".", "..", absolute, uses a backslash or a
    NUL, has an empty, "." or ".." component, or resolves to `base` itself or outside it."""
    if not isinstance(name, str) or not name or name.startswith("/") or "\\" in name or "\0" in name:
        return None
    if any(part in ("", ".", "..") for part in name.split("/")):
        return None
    target = (base / name).resolve()
    return target if target != base and target.is_relative_to(base) else None


def download_files(urls: dict[str, str], dest_dir: Path, max_total_bytes: int, opener=None,
                   max_file_bytes: int | None = None, clock=time.monotonic, sleep=time.sleep) -> dict:
    """Download each signed URL into dest_dir, throttled. Each file goes to `<name>.partial`, is fsynced and renamed
    only when complete. The cap counts the bytes actually read (per file and in total), whatever the server's
    Content-Length says or omits. Any failure deletes the partial file and raises DownloadError (files finished so far
    and their bytes attached). Refuses a name that would leave dest_dir. URLs are never logged."""
    import urllib.request
    opener = opener or (lambda u: urllib.request.urlopen(u, timeout=60))
    file_cap = max_total_bytes if max_file_bytes is None else min(max_file_bytes, max_total_bytes)
    base = Path(dest_dir).resolve()
    base.mkdir(parents=True, exist_ok=True)
    done, total = [], 0
    for name in sorted(urls):                     # every name is judged before anything is opened
        if _safe_target(base, name) is None:
            raise DownloadError(f"unsafe file name in the checkpoint: {name!r}", done, total)
    for name in sorted(urls):
        target = _safe_target(base, name)
        if target is None:
            raise DownloadError(f"unsafe file name in the checkpoint: {name!r}", done, total)
        partial = target.with_name(target.name + ".partial")
        try:
            with opener(urls[name]) as resp:
                announced = int(resp.headers.get("Content-Length", 0) or 0)
                if announced > file_cap or total + announced > max_total_bytes:
                    raise CapExceeded(f"announced size {announced} passes the cap")
                target.parent.mkdir(parents=True, exist_ok=True)
                with open(partial, "wb") as out:
                    n = throttled_copy(resp, out, clock=clock, sleep=sleep,
                                       limit=min(file_cap, max_total_bytes - total))
                    out.flush()
                    os.fsync(out.fileno())
            os.replace(partial, target)
        except BaseException as exc:
            try:
                partial.unlink()
            except FileNotFoundError:
                pass
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise DownloadError(f"{name}: {type(exc).__name__}: {str(exc)[:150]}", done, total) from exc
        total += n
        done.append(name)
    return {"status": "ok", "files": done, "bytes": total}


# ------------------------------------------------------------------------------------------------- helpers

_RUN_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}")


def checked_subdir(root: Path, run_id: str) -> Path:
    """root/run_id, for a run id of [A-Za-z0-9._-]{1,64} with no leading dot; the resolved path must stay in root."""
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError("--run-id must be 1 to 64 characters of A-Z a-z 0-9 . _ - and not start with a dot")
    path = (Path(root).resolve() / run_id).resolve()
    if path.parent != Path(root).resolve():
        raise ValueError("run id leaves its folder")
    return path


def make_run_id(now: datetime | None = None) -> str:
    return "c0-" + (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def sample_text(renderer, get_text_content, tokens) -> tuple[str | None, str | None]:
    """The answer text of one sample, or (None, why) when there is nothing to grade: no tokens, a parse that raised,
    or a response the renderer reports as not cleanly parsed (its success flag false, e.g. cut off at max_tokens).
    Each of those is reward 0 (audit finding 11)."""
    if not tokens:
        return None, "empty sample"
    try:
        msg, ok = renderer.parse_response(tokens)
    except Exception as exc:
        return None, f"could not parse the sample: {type(exc).__name__}"
    if not ok:
        return None, "the renderer did not parse a complete response"
    try:
        text = get_text_content(msg)
    except Exception as exc:
        return None, f"no text in the sample: {type(exc).__name__}"
    if not isinstance(text, str):
        return None, "no text in the sample"
    return text, None


def datum_lists(ob_len: int, tokens: list, logprobs: list, advantage: float):
    """(target_tokens, logprobs, advantages) for one sample after a prompt whose observation length is `ob_len`, or
    None when there is nothing to train on: an empty sample (522890d built lists one entry shorter than the model
    input) or logprobs that do not line up with the tokens."""
    if not tokens or len(logprobs) != len(tokens):
        return None
    return ([0] * ob_len + list(tokens), [0.0] * ob_len + list(logprobs),
            [0.0] * ob_len + [advantage] * len(tokens))


def centered(rewards: list[float]) -> list[float]:
    m = sum(rewards) / len(rewards)
    return [r - m for r in rewards]


SELF_TEST_TASK = {"market": "SYN_A", "rule": "momentum", "params": {"lookback": 20}, "direction": "long",
                  "stop_loss_pct": 0.1}
SELF_TEST_GOOD = {
    "idea": {"idea": "Twenty-day price momentum on a made-up series continues for a while.",
             "market": "SYN_A", "rationale": "Made-up trends persist for weeks.", "conditions": "Trending series.",
             "falsifier": "A Sharpe below 0.2 over the test windows would show no edge."},
    "strategy": {"name": "selftest_momentum", "version": "1.0.0",
                 "hypothesis": "Recent winners keep winning for a few weeks", "market": ["SYN_A"],
                 "entry": {"rule": "momentum", "lookback": 20, "enter": 0.05, "exit": 0.0, "direction": "long"},
                 "risk": {"stop_loss_pct": 0.1}},
    "prediction": {"annual_return": 0.05, "win_rate": 0.45, "sharpe": 0.4, "fail_if_sharpe_below": 0.2,
                   "fail_if_drawdown_above": 0.3},
}


def grader_self_test(snapshot: Path) -> None:
    """The grader must give 1.0 to a known-good answer for a fixed task, less than 1.0 to the same answer with one
    parameter the task did not ask for, and 0.0 to junk, or nothing goes on."""
    import copy
    import grade
    kw = dict(snapshot=snapshot, python=sys.executable, task=SELF_TEST_TASK)
    good = grade.run_grader(json.dumps(SELF_TEST_GOOD), **kw)
    extra = copy.deepcopy(SELF_TEST_GOOD)
    extra["strategy"]["entry"]["skip"] = 21
    padded = grade.run_grader(json.dumps(extra), **kw)
    bad = grade.run_grader("no object here", **kw)
    if (good["reward"] != 1.0 or not padded["reward"] < 1.0 or padded["checks"].get("consistent") is not False
            or bad["reward"] != 0.0):
        raise RuntimeError(f"grader self-test failed: good={good} padded={padded} bad={bad}")


def setup_logging(run_dir: Path) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in (logging.FileHandler(run_dir / "train.log"), logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        root.addHandler(h)
    for noisy in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# -------------------------------------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Tinker C0: one RL step on synthetic research-idea prompts")
    ap.add_argument("--dry-run", action="store_true", help="build everything, make no network call, stop")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--rank", type=int, default=16)
    ap.add_argument("--max-tokens", type=int, default=4096)
    ap.add_argument("--effort", type=float, default=None, help="Inkling reasoning effort in [0, 1); default: renderer's")
    ap.add_argument("--lr", type=float, default=None, help="default: cookbook's SFT starting point / 10")
    ap.add_argument("--max-download-mb", type=int, default=DEFAULT_MAX_DOWNLOAD_MB)
    ap.add_argument("--snapshot", default=None, help="snapshot folder (default: the pinned one)")
    args = ap.parse_args(argv)

    problems = preflight(os.environ, Path.cwd())
    if model_problem(args.model):
        problems.append(model_problem(args.model))
    if problems:
        for p in problems:
            print(f"refused: {p}", file=sys.stderr)
        return 2
    other = sorted(k for k in os.environ if k.startswith("TINKER_") and k != "TINKER_TELEMETRY")

    if str(HERE) not in sys.path:               # not at import time: importing this module must not shadow anything
        sys.path.insert(0, str(HERE))
    import gen_tasks
    import grade
    import snapshot as snap

    run_id = args.run_id or make_run_id()
    try:
        run_dir = checked_subdir(RUNS_DIR, run_id)
        download_dir = checked_subdir(DOWNLOAD_ROOT, run_id)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(exist_ok=False)
    setup_logging(run_dir)
    log.info("run %s; dry_run=%s; model=%s; other TINKER_ variable names present: %s",
             run_id, args.dry_run, args.model, other or "none")

    # --- the grader side: snapshot, self-test
    snap_dir = Path(args.snapshot) if args.snapshot else snap.build()
    snap.verify(snap_dir)
    grader_self_test(snap_dir)
    log.info("snapshot %s verified; grader self-test passed", snap_dir.name)

    # --- tasks
    tasks = gen_tasks.generate(args.seed, N_GROUPS)
    gen_tasks.write_jsonl(tasks, run_dir / "tasks.jsonl")
    log.info("tasks: %s", [(t["id"], t["market"], t["rule"]) for t in tasks])

    # --- model-side pieces that need no network: tokenizer (bundled), renderer, prompts, hyper-parameters
    import tinker
    from tinker import types
    from tinker_cookbook import hyperparam_utils, model_info, renderers
    from tinker_cookbook.tokenizer_utils import get_tokenizer

    tokenizer = get_tokenizer(args.model)
    renderer_name = model_info.get_recommended_renderer_name(args.model)
    renderer = renderers.get_renderer(renderer_name, tokenizer)
    gen_kwargs = {} if args.effort is None else {"effort": args.effort}
    prompts = [renderer.build_generation_prompt([{"role": "user", "content": t["prompt"]}], **gen_kwargs)
               for t in tasks]
    lr = args.lr if args.lr is not None else hyperparam_utils.get_lr(args.model) / 10.0
    sampling_params = types.SamplingParams(max_tokens=args.max_tokens, stop=renderer.get_stop_sequences())
    log.info("renderer=%s prompt_tokens=%s lr=%.3g max_tokens=%d groups=%d x %d", renderer_name,
             [p.length for p in prompts], lr, args.max_tokens, N_GROUPS, GROUP_SIZE)

    if args.dry_run:
        log.info("dry run complete: no network call was made, no Tinker object was created")
        return 0

    # ============================ from here on, the network ============================
    import torch
    from tinker.types.tensor_data import TensorData

    snap.verify(snap_dir)
    service_client = tinker.ServiceClient(display_name="c0-gym")
    status = "errored"
    try:
        training_client = service_client.create_lora_training_client(base_model=args.model, rank=args.rank).result(
            timeout=RESULT_TIMEOUT_S)
        sampling_client = training_client.save_weights_and_get_sampling_client().result(timeout=RESULT_TIMEOUT_S)
        futures = [sampling_client.sample(prompt=p, num_samples=GROUP_SIZE, sampling_params=sampling_params)
                   for p in prompts]

        datums, all_rewards, samples_log = [], [], []
        for task, prompt, fut in zip(tasks, prompts, futures):
            result = fut.result(timeout=RESULT_TIMEOUT_S)
            toks, lps, rewards = [], [], []
            for seq in result.sequences:
                text, why = sample_text(renderer, renderers.get_text_content, list(seq.tokens))
                if text is None:                               # nothing gradable: reward 0, no grader run
                    log.warning("sample of %s not graded: %s", task["id"], why)
                    verdict = grade._zero(why)
                else:
                    verdict = grade.run_grader(text, snapshot=snap_dir, python=sys.executable, task=task)
                toks.append(list(seq.tokens))
                lps.append(list(seq.logprobs))
                rewards.append(float(verdict["reward"]))
                samples_log.append({"task": task["id"], "reward": verdict["reward"], "checks": verdict["checks"],
                                    "error": verdict["error"], "n_tokens": len(seq.tokens), "answer": text or ""})
            all_rewards.append(rewards)
            adv = centered(rewards)
            if all(a == 0.0 for a in adv):
                log.info("%s: all rewards equal (%s): no learning signal from this group", task["id"], rewards[0])
                continue
            for tokens, logprobs, a in zip(toks, lps, adv):
                ob_len = prompt.length - 1
                parts = datum_lists(ob_len, tokens, logprobs, a)
                if parts is None:                              # an empty sample: nothing to train on
                    continue
                target, sample_lps, advantages = parts
                model_input = prompt.append(types.EncodedTextChunk(tokens=tokens[:-1]))
                datums.append(types.Datum(model_input=model_input, loss_fn_inputs={
                    "target_tokens": TensorData.from_torch(torch.tensor(target)),
                    "logprobs": TensorData.from_torch(torch.tensor(sample_lps)),
                    "advantages": TensorData.from_torch(torch.tensor(advantages)),
                }))
        with open(run_dir / "samples.jsonl", "w", encoding="utf-8") as fh:
            for s in samples_log:
                fh.write(json.dumps(s) + "\n")
        flat = [r for g in all_rewards for r in g]
        metrics = {"reward_mean": sum(flat) / len(flat), "rewards": all_rewards, "n_datums": len(datums),
                   "stepped": bool(datums)}

        if datums:
            fb = training_client.forward_backward(datums, loss_fn="importance_sampling")
            opt = training_client.optim_step(types.AdamParams(learning_rate=lr, beta1=0.9, beta2=0.95, eps=1e-8))
            fb.result(timeout=RESULT_TIMEOUT_S)
            res = opt.result(timeout=RESULT_TIMEOUT_S)
            metrics["optim"] = dict(res.metrics or {})
        else:
            log.warning("no group had reward variance: no training step was taken (checkpoint still saved)")
        (run_dir / "metrics.json").write_text(json.dumps(metrics, indent=1, default=str), encoding="utf-8")
        log.info("step done: %s", {k: v for k, v in metrics.items() if k != "optim"})

        # --- checkpoint: a resumable state on the server, then an attempt to bring the weights home
        state_path = training_client.save_state("c0-step1", ttl_seconds=STATE_TTL_S).result(timeout=RESULT_TIMEOUT_S).path
        (run_dir / "checkpoint_path.txt").write_text(state_path + "\n", encoding="utf-8")
        log.info("saved state checkpoint %s (kept %d days)", state_path, STATE_TTL_S // 86400)
        try_download(training_client, download_dir, args.max_download_mb * 1_000_000, run_dir)
        status = "success"
    finally:
        try:
            service_client.close(status).result(timeout=60)
        except Exception as exc:
            log.warning("closing the session failed: %s", type(exc).__name__)
    return 0


def try_download(training_client, dest: Path, max_bytes: int, run_dir: Path) -> None:
    """Export the weights as external files, download them throttled into `dest`, delete the export. Any failure is
    logged, recorded in run_dir/download.json with status "failed" and swallowed: the saved state checkpoint stays on
    the server either way."""
    import tinker
    export_path = None
    rest = None
    record: dict = {"status": "failed", "files": [], "bytes": 0}
    try:
        export_path = training_client.save_weights_external("c0-export", ttl_seconds=EXPORT_TTL_S).result(
            timeout=RESULT_TIMEOUT_S).path
        rest = tinker.RestClient()
        urls = rest.get_external_weights_urls(export_path).result(timeout=RESULT_TIMEOUT_S).urls
        record = download_files(urls, dest, max_bytes)
        log.info("download: %d files, %d bytes into %s", len(record["files"]), record["bytes"], dest)
    except DownloadError as exc:
        record = {"status": "failed", "error": str(exc), "files": exc.files, "bytes": exc.nbytes}
        log.warning("download failed (partial file deleted): %s", exc)
    except Exception as exc:
        record = {"status": "failed", "error": f"{type(exc).__name__}: {str(exc)[:200]}", "files": [], "bytes": 0}
        log.warning("download attempt failed: %s", record["error"])
    finally:
        (run_dir / "download.json").write_text(json.dumps(record, indent=1), encoding="utf-8")
        if export_path and rest is not None:
            try:
                rest.delete_checkpoint_from_tinker_path(export_path).result(timeout=120)
            except Exception as exc:
                log.warning("could not delete the temporary export (it expires in %d s): %s", EXPORT_TTL_S,
                            type(exc).__name__)


if __name__ == "__main__":
    sys.exit(main())
