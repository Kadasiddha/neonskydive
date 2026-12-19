"""Command line interface.

    neonskydive validate PLAN [--fixture]
    neonskydive run PLAN [--dry-run] [--adapter playwright|fake] [--fixture [--fixture-port N]]
                         [--out DIR] [--resume [--confirm-done ID] [--confirm-not-done ID]]
                         [--approve ACTION_ID ...] [--headed] [--json]
    neonskydive plan TASK --config CFG [--observe] [--fixture] [--allow-cloud] [--out PLAN]
    neonskydive export-neonrea RUN_DIR [--out FILE]
    neonskydive fixture [--port N]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import signal
import sys
import threading
import time
from pathlib import Path

from . import __version__
from .adapters import ADAPTERS, AdapterError, create_adapter
from .engine import Engine, RunResult, StepReceipt
from .plans import PlanError, load_plan, normalize_origin
from .policy import Policy, check_path

EXIT_INVALID = 2
DEFAULT_FIXTURE_PLACEHOLDER = "http://127.0.0.1:8765"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="neonskydive", description="Permission-checked, bounded automation.")
    p.add_argument("--version", action="version", version=f"neonskydive {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("validate", help="validate a plan and show static policy decisions")
    v.add_argument("plan")
    v.add_argument("--fixture", action="store_true", help="resolve ${FIXTURE_ORIGIN} to a placeholder origin")

    r = sub.add_parser("run", help="execute a plan")
    r.add_argument("plan")
    r.add_argument("--dry-run", action="store_true", help="print decisions only; perform no action")
    r.add_argument("--adapter", choices=ADAPTERS, default="playwright")
    r.add_argument("--fixture", action="store_true", help="start the local fixture and set ${FIXTURE_ORIGIN}")
    r.add_argument("--fixture-port", type=int, default=0,
                   help="fixed fixture port (needed to --resume a fixture run; default random)")
    r.add_argument("--out", default=None, help="evidence directory under the current directory "
                                               "(default: runs/<task_id>)")
    r.add_argument("--resume", action="store_true", help="resume from the checkpoint in --out")
    r.add_argument("--confirm-done", action="append", default=[], metavar="ACTION_ID",
                   help="on resume: operator checked that this uncertain step DID take effect")
    r.add_argument("--confirm-not-done", action="append", default=[], metavar="ACTION_ID",
                   help="on resume: operator checked that this uncertain step did NOT take effect")
    r.add_argument("--approve", action="append", default=[], metavar="ACTION_ID",
                   help="approve one high-risk action by id (repeatable)")
    r.add_argument("--headed", action="store_true", help="show the browser window")
    r.add_argument("--json", action="store_true", help="print the result as JSON")

    pl = sub.add_parser("plan", help="ask a configured planner for a plan (written for review, not run)")
    pl.add_argument("task", help="task JSON: goal + operator scope")
    pl.add_argument("--config", required=True, help="TOML config with a [planner] section")
    pl.add_argument("--observe", action="store_true",
                    help="load task.start_url first and give its (redacted, untrusted) text to the planner")
    pl.add_argument("--adapter", choices=ADAPTERS, default="playwright", help="adapter used by --observe")
    pl.add_argument("--fixture", action="store_true", help="start the local fixture and set ${FIXTURE_ORIGIN}")
    pl.add_argument("--allow-cloud", action="store_true", help="permit a paid/remote provider for this call")
    pl.add_argument("--out", default=None, help="plan file to write (default: plans/<task_id>.json)")

    e = sub.add_parser("export-neonrea", help="export a run directory as a NeonREA evidence bundle")
    e.add_argument("run_dir")
    e.add_argument("--out", default=None, help="bundle path (default: RUN_DIR/neonrea_bundle.json)")

    f = sub.add_parser("fixture", help="serve the controlled fixture on 127.0.0.1 until Ctrl-C")
    f.add_argument("--port", type=int, default=8765)

    d = sub.add_parser("doctor", help="report optional capabilities (read-only; never asks for OS permissions)")
    d.add_argument("--json", action="store_true", help="machine-readable output")
    return p


def _print_step(r: StepReceipt) -> None:
    mark = {"ok": "OK  ", "planned": "PLAN", "skipped": "SKIP", "denied": "DENY", "failed": "FAIL",
            "uncertain": "UNKN", "cancelled": "STOP"}.get(r.status, "????")
    attempt = f" #{r.attempt}" if r.attempt > 1 else ""
    print(f"[{mark}] {r.action_id + attempt:<16} {r.type:<11} risk={r.risk:<6} {r.reason}"
          + (f" ({r.duration_ms} ms)" if r.duration_ms else ""))
    text = r.evidence.get("untrusted_page_text")
    if text:
        print(f"       untrusted_page_text: {text!r}")


def _summary(res: RunResult, as_json: bool, printed: bool) -> None:
    if as_json:
        print(json.dumps(res.to_dict(), indent=2))
        return
    if not printed:
        for r in res.receipts:
            _print_step(r)
    m = res.metrics
    extra = ""
    if m.get("attempts_total"):
        extra = f" attempts={m['attempts_total']} retries={m.get('retries', 0)}"
        if m.get("peak_rss_mb") is not None:
            extra += f" peak_rss_mb={m['peak_rss_mb']}"
    print(f"status={res.status} steps_executed={res.steps_executed} duration_ms={res.duration_ms}{extra} "
          f"exit={res.exit_code} :: {res.message}")


@contextlib.contextmanager
def _two_stage_sigint(cancel: threading.Event):
    """First Ctrl-C: stop after the current step. Second: interrupt now (KeyboardInterrupt)."""
    def _handler(signum, frame):
        if cancel.is_set():
            signal.signal(signal.SIGINT, signal.default_int_handler)
            raise KeyboardInterrupt
        print("\ncancel requested; stopping after current step (Ctrl-C again to stop now)", file=sys.stderr)
        cancel.set()

    old = signal.signal(signal.SIGINT, _handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, old)


def _cmd_fixture(args) -> int:
    from .fixture import FixtureServer

    with FixtureServer(args.port) as origin:
        print(f"fixture serving {origin} (Ctrl-C to stop)")
        with contextlib.suppress(KeyboardInterrupt):
            while True:
                time.sleep(3600)
    return 0


def _cmd_validate(args) -> int:
    subs = {"FIXTURE_ORIGIN": DEFAULT_FIXTURE_PLACEHOLDER} if args.fixture else {}
    try:
        plan = load_plan(args.plan, subs)
    except (PlanError, OSError) as e:
        print(f"invalid plan: {e}", file=sys.stderr)
        return EXIT_INVALID
    res = Engine(plan, None).dry_run()
    _summary(res, False, False)
    return res.exit_code


def _cmd_run(args) -> int:
    both = set(args.confirm_done) & set(args.confirm_not_done)
    if both:
        print(f"conflicting confirmations for {sorted(both)}", file=sys.stderr)
        return EXIT_INVALID
    if (args.confirm_done or args.confirm_not_done) and not args.resume:
        print("--confirm-done/--confirm-not-done only apply with --resume", file=sys.stderr)
        return EXIT_INVALID
    with contextlib.ExitStack() as stack:
        subs: dict[str, str] = {}
        if args.fixture and not args.dry_run:
            from .fixture import FixtureServer

            subs["FIXTURE_ORIGIN"] = stack.enter_context(FixtureServer(args.fixture_port))
        elif args.fixture:
            subs["FIXTURE_ORIGIN"] = DEFAULT_FIXTURE_PLACEHOLDER
        try:
            plan = load_plan(args.plan, subs)
        except (PlanError, OSError) as e:
            print(f"invalid plan: {e}", file=sys.stderr)
            return EXIT_INVALID
        try:
            out_dir = check_path(args.out or f"runs/{plan.task_id}", Path.cwd())
        except ValueError as e:
            print(f"invalid --out: {e}", file=sys.stderr)
            return EXIT_INVALID
        if (not args.resume and not args.dry_run and (out_dir / "checkpoint.json").exists()
                and not (out_dir / ".lock").exists()):
            # Fresh run: archive old evidence instead of silently mixing or deleting it.
            out_dir.rename(out_dir.with_name(f"{out_dir.name}.{int(time.time())}"))

        if args.dry_run:
            res = Engine(plan, None, out_dir=out_dir).dry_run()
            _summary(res, args.json, False)
            return res.exit_code

        try:
            adapter = create_adapter(args.adapter, origin=subs.get("FIXTURE_ORIGIN"), headless=not args.headed)
        except AdapterError as e:
            print(f"adapter error: {e}", file=sys.stderr)
            return EXIT_INVALID
        resolutions = {a: "done" for a in args.confirm_done} | {a: "not_done" for a in args.confirm_not_done}
        cancel = threading.Event()
        with _two_stage_sigint(cancel):
            engine = Engine(plan, adapter, approvals=set(args.approve), out_dir=out_dir, cancel=cancel,
                            on_step=None if args.json else _print_step, resolutions=resolutions)
            try:
                res = engine.run(resume=args.resume)
            except AdapterError as e:
                print(f"adapter error: {e}", file=sys.stderr)
                return 1
        _summary(res, args.json, printed=not args.json)
        print(f"evidence: {out_dir}", file=sys.stderr)
        return res.exit_code


def _observe(task, adapter_name: str, origin: str | None) -> str:
    """Load start_url under the same origin policy and return its visible text (untrusted)."""
    policy = Policy(allowed_origins=[normalize_origin(o) for o in task.allowed_origins])
    if not policy.origin_allowed(task.start_url):
        raise AdapterError("start_url is outside the task's allowed origins")
    from .guard import ActionScope, origin_path

    adapter = create_adapter(adapter_name, origin=origin)
    adapter.start(policy.allowed_origins, 10.0)
    try:
        adapter.set_scope(ActionScope("observe", "navigate", origin_path(task.start_url)))
        adapter.navigate(task.start_url)
        adapter.set_scope(ActionScope("observe", "read"))
        if not policy.origin_allowed(adapter.current_url()):
            raise AdapterError("start_url redirected outside allowed origins")
        return adapter.read_text("body")
    finally:
        adapter.close()


def _cmd_plan(args) -> int:
    from .planners import PlannerError, Task, load_config, make_provider, plan_task

    with contextlib.ExitStack() as stack:
        origin = None
        if args.fixture:
            from .fixture import FixtureServer

            origin = stack.enter_context(FixtureServer()) if args.observe else DEFAULT_FIXTURE_PLACEHOLDER
        try:
            text = Path(args.task).read_text(encoding="utf-8")
            if origin:
                text = text.replace("${FIXTURE_ORIGIN}", origin)
            task = Task.model_validate_json(text)
            cfg = load_config(args.config)
            provider = make_provider(cfg, allow_cloud_flag=args.allow_cloud)
        except (OSError, ValueError, PlannerError) as e:
            print(f"plan setup error: {e}", file=sys.stderr)
            return EXIT_INVALID
        try:
            out = check_path(args.out or f"plans/{task.task_id}.json", Path.cwd())
        except ValueError as e:
            print(f"invalid --out: {e}", file=sys.stderr)
            return EXIT_INVALID
        observation = None
        if args.observe:
            try:
                observation = _observe(task, args.adapter, origin)
            except AdapterError as e:
                print(f"observe failed: {e}", file=sys.stderr)
                return 1
        if origin and hasattr(provider, "substitutions"):
            provider.substitutions["FIXTURE_ORIGIN"] = origin  # scripted (fake) provider only
        print(f"planner: {provider.name} ({'local' if provider.is_local else 'CLOUD'})", file=sys.stderr)
        try:
            plan, usage = plan_task(task, provider, cfg, observation)
        except PlannerError as e:
            print(f"planner rejected: {e}", file=sys.stderr)
            return 3
        data = json.loads(plan.model_dump_json(exclude_none=True))
        body = json.dumps(data, indent=2)
        if origin:  # keep the plan portable across fixture ports
            body = body.replace(origin, "${FIXTURE_ORIGIN}")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(body + "\n", encoding="utf-8")
        print(f"plan written: {out} ({len(plan.actions)} actions; model calls={usage.calls}, "
              f"tokens in/out={usage.input_tokens}/{usage.output_tokens}). Review it, then: "
              f"neonskydive run {out}{' --fixture' if origin else ''} --dry-run")
        return 0


def _cmd_export(args) -> int:
    from .reports.neonrea import build_bundle, validate_bundle

    try:
        run_dir = check_path(args.run_dir, Path.cwd())
        out = check_path(args.out, Path.cwd()) if args.out else run_dir / "neonrea_bundle.json"
        bundle = build_bundle(run_dir)
    except (ValueError, OSError, KeyError, json.JSONDecodeError) as e:
        print(f"export failed: {e}", file=sys.stderr)
        return EXIT_INVALID
    errors = validate_bundle(bundle)
    if errors:
        print("bundle failed validation: " + "; ".join(errors), file=sys.stderr)
        return 1
    out.write_text(json.dumps(bundle, indent=2), encoding="utf-8")
    print(f"bundle written: {out} ({len(bundle['evidence'])} evidence items, {len(bundle['denials'])} denials)")
    return 0


def _cmd_doctor(args) -> int:
    import importlib.util

    from .accessibility.probe import host_summary, probe

    def has(mod: str) -> bool:
        return importlib.util.find_spec(mod) is not None

    report: dict = {"neonskydive": __version__, "host": host_summary(),
                    "optional": {"playwright": has("playwright"), "psutil": has("psutil"), "anthropic": has("anthropic")},
                    "chromium": _chromium_path(), "accessibility": probe().to_dict()}
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    h = report["host"]
    print(f"neonskydive {__version__}  python {h['python']}  {h['os']} ({h['machine']})")
    for k, v in report["optional"].items():
        print(f"  {k:<11} {'yes' if v else 'no (optional)'}")
    print(f"  chromium    {report['chromium'] or 'not installed (playwright install --only-shell chromium)'}")
    a = report["accessibility"]
    print(f"  desktop     {a['api']}: {a['status']} - {a['reason']}")
    print(f"              permission if ever used: {a['permission']}")
    return 0


def _chromium_path() -> str | None:
    """Locate the Playwright Chromium binary without launching a browser."""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            path = Path(p.chromium.executable_path)
        if path.exists():
            return str(path)
        # headless launches use the separate "headless shell" build (installed with --only-shell)
        for parent in path.parents:
            if parent.name.startswith("chromium-"):
                rev = parent.name.split("-", 1)[1]
                shell = parent.parent / f"chromium_headless_shell-{rev}"
                return f"{shell} (headless shell only)" if shell.is_dir() else None
        return None
    except Exception:
        return None


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    handler = {"fixture": _cmd_fixture, "validate": _cmd_validate, "run": _cmd_run, "plan": _cmd_plan,
               "export-neonrea": _cmd_export, "doctor": _cmd_doctor}[args.cmd]
    return handler(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
