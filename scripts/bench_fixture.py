"""Reproducible executor benchmark: run the example plan against the local fixture N times per adapter.

    python scripts/bench_fixture.py --runs 5 --out bench-fixture.json

Each run is a fresh `neonskydive run ... --fixture --json` process, so the wall time includes Python start-up,
the fixture server and (for playwright) launching headless Chromium. Memory comes from the engine's own
psutil sampling (self + child processes, summed RSS: an upper bound). Needs the `browser` and `metrics` extras.
No network access beyond loopback; no model calls.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def one_run(adapter: str, workdir: Path) -> dict:
    cmd = [sys.executable, "-m", "neonskydive", "run", str(ROOT / "examples" / "fixture_form.json"), "--fixture",
           "--adapter", adapter, "--json", "--out", "runs/bench"]
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, timeout=300)
    wall = time.perf_counter() - t0
    result = json.loads(proc.stdout)
    return {"exit_code": proc.returncode, "status": result["status"], "wall_s": round(wall, 3),
            "engine_ms": result["duration_ms"], "steps": result["steps_executed"],
            "peak_rss_mb": result.get("metrics", {}).get("peak_rss_mb"),
            "loadavg_1m": round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else None}


def summarize(runs: list[dict]) -> dict:
    def stats(key):
        vals = [r[key] for r in runs if r.get(key) is not None]
        if not vals:
            return None
        return {"min": min(vals), "median": statistics.median(vals), "max": max(vals)}
    return {"all_succeeded": all(r["status"] == "succeeded" for r in runs), "wall_s": stats("wall_s"),
            "engine_ms": stats("engine_ms"), "peak_rss_mb": stats("peak_rss_mb")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--adapter", action="append", choices=["fake", "playwright"])
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    adapters = args.adapter or ["fake", "playwright"]
    report = {"date": time.strftime("%Y-%m-%d"), "os": f"{platform.system()} {platform.release()}",
              "machine": platform.machine(), "python": platform.python_version(),
              "cpu_count": os.cpu_count(), "plan": "examples/fixture_form.json", "runs_per_adapter": args.runs,
              "adapters": {}}
    with tempfile.TemporaryDirectory() as tmp:  # evidence goes to a throwaway directory
        for adapter in adapters:  # sequential: one browser at a time
            runs = [one_run(adapter, Path(tmp)) for _ in range(args.runs)]
            report["adapters"][adapter] = {"summary": summarize(runs), "runs": runs}
            print(adapter, json.dumps(report["adapters"][adapter]["summary"]), file=sys.stderr)
    Path(args.out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
