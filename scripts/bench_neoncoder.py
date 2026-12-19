"""Benchmark the NeonCoder planner path end to end on this machine (local only, no cloud calls).

For each model: start `neoncoder serve` on a loopback port (only the process this script starts is ever
stopped), observe the fixture once, ask for a plan N times, validate it like any untrusted plan, and run
every valid plan against the local fixture in headless Chromium. Results go to a JSON file.

    .venv/bin/python scripts/bench_neoncoder.py --neoncoder ../neoncoder/neoncoder \
        --model ../neoncoder/models/qwen2.5-coder-0.5b-q4_0/model.gguf --trials 3 --out bench-neoncoder.json

The sibling NeonCoder repository is only executed, never modified.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from neonskydive.cli import _observe  # noqa: E402
from neonskydive.engine import Engine  # noqa: E402
from neonskydive.fixture import FixtureServer  # noqa: E402
from neonskydive.planners import PlannerConfig, PlannerError, Task, make_provider, plan_task  # noqa: E402


def _wait_port(port: int, proc: subprocess.Popen, timeout_s: float) -> float:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited with code {proc.returncode}")
        with socket.socket() as s:
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return time.monotonic() - t0
        time.sleep(0.2)
    raise RuntimeError("server did not open its port in time")


def _rss_mb(pid: int) -> float | None:
    try:
        import psutil

        return round(psutil.Process(pid).memory_info().rss / 2**20, 1)
    except Exception:
        return None


def bench_model(args, model_path: Path) -> dict:
    cmd = [str(args.neoncoder), "serve", "-m", str(model_path), "--host", "127.0.0.1", "--port", str(args.port),
           "-c", str(args.ctx), "-t", str(args.threads)]
    if args.no_think:
        cmd.append("--no-think")
    shown = " ".join(cmd[1:]).replace(str(args.neoncoder.parent), "<neoncoder>")  # no home paths in reports
    out: dict = {"model_file": str(model_path.relative_to(model_path.parents[2])), "server_cmd": shown,
                 "trials": []}
    log = open(Path(args.log_dir) / f"{model_path.parent.name}.log", "w")
    proc = subprocess.Popen(cmd, cwd=args.neoncoder.parent, stdout=log, stderr=subprocess.STDOUT)
    try:
        out["server_start_s"] = round(_wait_port(args.port, proc, 120), 2)
        out["server_rss_mb_idle"] = _rss_mb(proc.pid)
        cfg = PlannerConfig(provider="neoncoder", model=model_path.parent.name,
                            base_url=f"http://127.0.0.1:{args.port}/v1", max_calls=2, max_tokens=12_000,
                            max_output_tokens=args.max_output_tokens, timeout_s=args.timeout)
        provider = make_provider(cfg)
        if not provider.is_local:  # this benchmark must never make cloud calls
            raise RuntimeError("refusing to benchmark a non-local provider")
        with FixtureServer() as origin:
            text = Path(args.task).read_text(encoding="utf-8").replace("${FIXTURE_ORIGIN}", origin)
            task = Task.model_validate_json(text)
            observation = _observe(task, "playwright", origin)
            peak = out["server_rss_mb_idle"] or 0
            for i in range(args.trials):
                trial: dict = {"trial": i + 1, "loadavg_1m": round(os.getloadavg()[0], 2)}
                t0 = time.monotonic()
                try:
                    plan, usage = plan_task(task, provider, cfg, observation)
                    trial.update(valid=True, actions=[f"{a.type}:{a.target or ''}" for a in plan.actions])
                except PlannerError as e:
                    plan, usage = None, None
                    trial.update(valid=False, error=str(e)[:300])
                trial["plan_s"] = round(time.monotonic() - t0, 2)
                if usage is not None:
                    trial.update(calls=usage.calls, input_tokens=usage.input_tokens,
                                 output_tokens=usage.output_tokens)
                rss = _rss_mb(proc.pid)
                trial["server_rss_mb"] = rss
                peak = max(peak, rss or 0)
                if plan is not None:
                    t1 = time.monotonic()
                    from neonskydive.adapters.playwright_adapter import PlaywrightAdapter

                    res = Engine(plan, PlaywrightAdapter()).run()
                    trial.update(run_status=res.status, run_message=res.message[:200],
                                 run_s=round(time.monotonic() - t1, 2))
                out["trials"].append(trial)
                print(json.dumps(trial), file=sys.stderr)
            out["server_rss_mb_peak_sampled"] = peak
    except Exception as e:  # record, don't hide
        out["error"] = f"{type(e).__name__}: {str(e)[:300]}"
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--neoncoder", type=Path, required=True)
    ap.add_argument("--model", type=Path, action="append", required=True)
    ap.add_argument("--task", default=str(ROOT / "examples" / "task_fixture_form.json"))
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--port", type=int, default=18080)
    ap.add_argument("--ctx", type=int, default=4096)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--max-output-tokens", type=int, default=800)
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--no-think", action="store_true")
    ap.add_argument("--log-dir", default=tempfile.gettempdir())
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    args.neoncoder = args.neoncoder.resolve()
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", args.port)) == 0:
            print(f"port {args.port} is already in use; pick another --port", file=sys.stderr)
            return 2
    neoncoder_rev = subprocess.run(["git", "-C", str(args.neoncoder.parent), "rev-parse", "--short", "HEAD"],
                                   capture_output=True, text=True).stdout.strip()
    report = {
        "date": time.strftime("%Y-%m-%d"), "host": f"{platform.system()} {platform.machine()}",
        "python": platform.python_version(), "neoncoder_commit": neoncoder_rev or None,
        "neoncoder_worktree_dirty": True if neoncoder_rev and subprocess.run(
            ["git", "-C", str(args.neoncoder.parent), "status", "--porcelain"], capture_output=True, text=True
        ).stdout.strip() else False,
        "task": Path(args.task).name, "trials_per_model": args.trials, "threads": args.threads,
        "max_output_tokens": args.max_output_tokens, "cloud_calls": 0,
        "models": [bench_model(args, m.resolve()) for m in args.model],  # sequential: one model in memory
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"written {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
