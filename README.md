# NeonSkydive

[![CI](https://github.com/Kadasiddha/neonskydive/actions/workflows/ci.yml/badge.svg)](https://github.com/Kadasiddha/neonskydive/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

**A permission-checked, bounded automation executor.** NeonSkydive runs a typed, reviewable plan of browser
actions inside a browser it launches itself, and checks every step — and every network request the page makes
— against what the plan explicitly allows. A model can *propose* a plan; it can never run one.

> **Status: pre-alpha (0.1.0).** CI-tested on Linux, Windows and macOS (x64 and arm64). It is meant for
> local fixtures and sites you own or are authorized to automate. Read [Known limitations](#known-limitations)
> before pointing it at anything else.

## Features
- **Typed plans** (JSON, schema v1): `navigate`, `fill`, `click`, `read_text`, `assert_text`, with postconditions.
  Unknown actions, fields and arguments are rejected.
- **Policy before every step**, using the real DOM, not the plan's claims: destination origin and path,
  form method and action, credential and hidden fields, file inputs, downloads, `mailto:`/`tel:` links.
- **Per-action network scope**: each step may only navigate where it says and may only send the state-changing
  requests it was granted. Enforced by a Playwright route handler and a loopback egress proxy that also sees
  redirect hops. WebSockets are refused.
- **Race-safe input**: the element is pinned when authorized and re-checked just before typing or clicking.
- **Bounded execution**: step, time, attempt, memory, model-call and model-token budgets; Ctrl-C stops safely.
- **Safe retries and recovery**: only idempotent or not-yet-dispatched steps retry; a click with an unknown
  outcome stops the run for a human. Checkpoints let `--resume` continue without replaying side effects.
- **Loop and stall detection**: pauses when actions repeat from the same page state or stop changing anything.
- **Redacted evidence**: per-step receipts, result and checkpoint; typed values are never stored.
- **Optional planners**, off by default: scripted (offline tests), [NeonCoder](https://github.com/Kadasiddha/neoncoder)
  and other local OpenAI-compatible servers, and Anthropic's API (paid, two explicit opt-ins).
- **Approved workflows**: a reviewed plan is frozen with its SHA-256 and the high-risk clicks you approved;
  any later edit, expiry or stricter policy invalidates it.
- **MCP server** (stdio, no extra dependency): MCP clients can list, inspect, validate and run *approved*
  workflows. They cannot approve, edit, run arbitrary plans or widen permissions.
- **Typed run reports**: versioned, closed JSON Schemas for plans, receipts and results
  (`neonskydive schema`), and `neonskydive check-run` to validate a run directory.
- **Evidence export** as a versioned, schema-checked JSON bundle for downstream analysis tools.
- `neonskydive doctor` reports what is installed, including (read-only, never prompting) whether OS
  accessibility permission is present.

## Architecture
```
 task (goal + scope) ──► optional planner ──► plan.json ──► you review it
                                                  │
 plan.json ──► schema validation ──► static policy ──► bounded engine ──► adapter ──► browser (headless)
                                                         │   ▲              │  ▲
                                   runtime policy per step ┘   │    route guard + egress proxy
                                   (real DOM, pinned element)  │    (per-action request scope)
                                                         ▼   │
                                 receipts.jsonl · result.json · checkpoint.json ──► evidence bundle
```
| Module (`src/neonskydive/`) | Role |
|---|---|
| `plans.py` | Plan, task and permission schema (pydantic) |
| `policy.py` | Static and runtime checks, per-action scopes, risky-label heuristic |
| `guard.py`, `egress.py` | Per-action request guard; loopback egress proxy for every hop |
| `engine.py` | Bounded executor: budgets, retries, checkpoint, lock, cancellation, progress guard |
| `adapters/` | `playwright` (headless Chromium, fresh profile) and `fake` (deterministic, in memory) |
| `planners/` | Provider contract and the `fake`, `neoncoder`, `openai_compatible` and `anthropic` providers |
| `evidence.py`, `reports/` | Redaction, receipts, evidence-bundle export |
| `accessibility/` | Desktop accessibility investigation: model, policy, fake backend, read-only probe |
| `fixture/` | Local test site, including hostile pages (prompt injection, swapped targets, beacons, loops) |

## Installation
Python 3.11+ is required. Chromium is downloaded by Playwright (about 90 MB for the headless shell).

**macOS / Linux**
```sh
git clone https://github.com/Kadasiddha/neonskydive && cd neonskydive
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[browser,metrics]"
playwright install --only-shell chromium          # Linux: add --with-deps on a fresh machine
neonskydive doctor
```

**Windows (PowerShell)**
```powershell
git clone https://github.com/Kadasiddha/neonskydive; cd neonskydive
py -3 -m venv .venv; .venv\Scripts\Activate.ps1
pip install -e ".[browser,metrics]"
playwright install --only-shell chromium
neonskydive doctor
```
If `neonskydive` is not on `PATH`, use `python -m neonskydive`.

Extras: `browser` (Playwright), `metrics` (psutil: memory budgets and measurements), `anthropic` (cloud
planner), `dev` (tests). Without `browser`, only the `fake` adapter is available. The CI matrix
(Ubuntu 24.04, Windows 2025, macOS 15; x64 and arm64; Python 3.11 and 3.13) passed on 2026-12-19, including
the headless-Chromium tests. Windows arm64 jobs are allowed to fail, because Playwright support there is new.

## Usage
All examples run against the bundled local fixture; `--fixture` starts it on a random loopback port and fills
in `${FIXTURE_ORIGIN}`.

```sh
neonskydive run examples/fixture_form.json --fixture --dry-run   # print every decision, start nothing
neonskydive run examples/fixture_form.json --fixture             # headless Chromium
neonskydive run examples/fixture_form.json --fixture --adapter fake
neonskydive run examples/denied_external.json --fixture          # exit 3: off-origin destination
neonskydive run examples/granted_request.json --fixture          # granted POST ok, ungranted POST blocked
```

A same-origin side effect needs a grant both in the plan's permissions and on the action:
```json
{"permissions": {"requests": ["POST /api/notes"]},
 "actions": [
   {"action_id": "open", "type": "navigate", "args": {"url": "${FIXTURE_ORIGIN}/toctou.html"}},
   {"action_id": "add-note", "type": "click", "target": "#add-note", "grants": ["POST /api/notes"]},
   {"action_id": "refresh", "type": "click", "target": "#refresh-btn"}]}
```
```
[OK  ] add-note  click  risk=medium click within approved origin
[DENY] refresh   click  risk=high   page attempted POST …/api/delete during refresh (POST not authorized for refresh); blocked
```

Evidence goes to `runs/<task_id>/` (`receipts.jsonl`, `result.json`, `checkpoint.json`); export it with
`neonskydive export-neonrea runs/<task_id>`.

| Exit code | Meaning |
|---|---|
| 0 | succeeded or dry run |
| 1 | failed |
| 2 | invalid input |
| 3 | denied by policy (or planner output rejected) |
| 4 | max steps, timeout, cancelled or budget exceeded |
| 5 | needs human review, or paused (loop / no progress) |

Recovery: `--resume` replays idempotent steps, skips completed clicks and blocks on uncertain ones until you
pass `--confirm-done ID` or `--confirm-not-done ID`. `--approve ID` approves one escalated click.

## Approved workflows
Review a plan once, then re-run exactly that plan:
```sh
neonskydive workflow approve examples/fixture_form.json --name form-demo   # shows the summary, asks you to confirm
neonskydive workflow list
neonskydive workflow show form-demo
neonskydive workflow run form-demo --fixture
neonskydive workflow revoke form-demo                                      # keeps an audit copy in archive/
```
The record (default store `.neonskydive/workflows/`) holds the exact plan text, its SHA-256, the high-risk
clicks pre-approved with `--approve ACTION_ID`, and an optional expiry (`--expires-days N`). A run re-checks
all of it: an edited plan or record, an expired approval, or a plan that no longer passes the (possibly
stricter) static policy is refused. Nothing at run time can add approvals, origins or grants. Approval needs a
terminal confirmation or an explicit `--yes`.

## MCP server
```sh
neonskydive mcp --store .neonskydive/workflows            # stdio; add --fixture to serve the local test site
```
Example client entry (most MCP clients use this shape):
```json
{"mcpServers": {"neonskydive": {"command": "neonskydive", "args": ["mcp", "--store", "/path/to/workflows"]}}}
```
| Tool | What it does |
|---|---|
| `list_workflows` | Approved workflows and whether each is still valid (read-only) |
| `describe_workflow` | Origins, actions, grants and pre-approved clicks of one workflow; fill values never shown |
| `validate_plan` | Schema and static policy check of a plan; it cannot approve it |
| `run_workflow` | Runs an approved workflow (or `dry_run`), one at a time; returns the receipts |

The person who starts the server picks the store, the adapter and whether the fixture is served; a client can
pick only a workflow name and `dry_run`. Page text in results is labelled `untrusted_page_text`. MCP
cancellation stops a run after the current step. Protocol messages are newline-delimited JSON-RPC on stdout;
diagnostics go to stderr.

## Typed run reports
`receipts.jsonl` lines and `result.json` carry `schema` / `schema_version` (`neonskydive.receipt` /
`neonskydive.result`, version 1). The schemas are closed (unknown fields are errors) and ship with the package:
```sh
neonskydive schema receipt > receipt.v1.schema.json   # also: plan, result, bundle
neonskydive check-run runs/fixture-form-demo          # exit 0 if every receipt and the result match
```
Runs started from a workflow record its name and plan hash in `result.json`. Tools such as NeonREA can
validate a run instead of reading it loosely; `export-neonrea` still produces the evidence bundle.

## Local AI and cloud providers
`neonskydive plan TASK --config CFG [--observe]` asks a model for actions and writes a plan file for review.
It never executes anything. The task fixes the scope (origins, permissions, budgets); the model only proposes
actions, and output that tries to change the scope is rejected. Page text passed with `--observe` is
redacted and wrapped as untrusted data.

| Provider | Where | Notes |
|---|---|---|
| `fake` | offline | Scripted responses for deterministic tests |
| `neoncoder` | local | `neoncoder serve` on loopback (OpenAI-compatible `/v1/chat/completions`) |
| `openai_compatible` | local or remote | llama.cpp, Ollama, LM Studio, vLLM, …; a non-loopback URL counts as cloud |
| `anthropic` | cloud, **paid** | Official SDK; needs `allow_cloud = true` in the config **and** `--allow-cloud` |

Configs live in `examples/planner.*.toml`. API keys are read only from the environment variable named by
`api_key_env`; a config file containing a key is rejected. Call and token budgets apply to every planning run.
Small local models (under 1B parameters) did not produce valid plans in our benchmark; see below.

## Security and permission controls
Summary — the full model, guarantees and known gaps are in [SECURITY.md](SECURITY.md).
- **Hard boundaries** (no flag overrides them): allowed origins only; per-action navigation and request
  scope; form submission only to listed paths; no credential, hidden or file inputs; no downloads.
- **Escalated to a human** (`--approve`): clicks whose label, attributes or destination look irreversible or
  external, in English and 15 other languages. This is a heuristic on top of the hard boundaries, not instead.
- **Never stored**: typed values, API keys, cookies. Page text is redacted and labelled untrusted.
- **Never requested**: OS accessibility permission, the user's browser profile, cloud access by default.

## Known limitations
- Pre-alpha. CI runs the unit and end-to-end tests on Linux, Windows and macOS (x64 and arm64) with Python
  3.11 and 3.13; day-to-day use has been on macOS arm64 only.
- Chromium only. No logged-in sessions, uploads, downloads or multi-tab flows.
- For HTTPS redirect hops to an *allowed* origin the proxy sees only the host, not the method or path.
- Risky-label detection is keyword-based and will over- and under-trigger.
- Desktop (native app) automation is investigation only: `neonskydive.accessibility` has a model, a policy,
  a fake backend and a read-only permission probe, but no real macOS, Windows or Linux backend yet.
- The Anthropic provider is tested against a stub only; no paid calls were made during development.

## Performance (reproducible)
One developer machine (Apple M1, 16 GB, macOS), shared with other work; indicative only.
Each run is a fresh process (Python start-up, fixture server and Chromium launch included). Memory is the
engine's psutil sample of itself plus child processes with RSS summed, so shared pages are double-counted
(an upper bound). Load average was 8.5–9.1 for the executor runs and 10–35 for the planner runs.

| Benchmark | Result |
|---|---|
| 7-step fixture plan, headless Chromium, 5 runs | median 2.06 s wall (1.51–5.22), peak ≤ 475 MiB |
| Same plan, fake adapter, 5 runs | median 1.02 s wall, peak ≤ 37 MiB |
| NeonCoder planner, qwen2.5-coder-0.5b / qwen3-0.6b, 3 trials each | 0 / 6 valid plans (all rejected before execution) |
| NeonCoder planner, phi-4-mini q4_k_m | not run: the server refused the model (unsupported pre-tokenizer) |

```sh
python scripts/bench_fixture.py --runs 5 --out bench-fixture.json
python scripts/bench_neoncoder.py --neoncoder PATH/neoncoder --model PATH/model.gguf --out bench-neoncoder.json
```

## Development
```sh
pip install -e ".[dev]" && playwright install --only-shell chromium
python -m pytest -q --cov=neonskydive          # unit + e2e (local fixture, no external network)
ruff check --line-length 120 src tests
```
See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## Third-party dependencies
Nothing is vendored. Dependencies are installed separately and keep their own licenses, all compatible with
Apache-2.0. Versions below are the ones tested.

| Package | Tested version | License | Scope |
|---|---|---|---|
| [pydantic](https://github.com/pydantic/pydantic) | 2.14.4 | MIT | runtime |
| [playwright](https://github.com/microsoft/playwright-python) | 1.66.1 | Apache-2.0 | `browser` extra |
| Chromium headless shell (Playwright build 1260) | 161.0.8219.4 | BSD-3-Clause and others | downloaded by `playwright install`, not redistributed |
| [psutil](https://github.com/giampaolo/psutil) | 7.2.2 | BSD-3-Clause | `metrics` extra |
| [anthropic](https://github.com/anthropics/anthropic-sdk-python) | not tested (stubbed) | MIT | `anthropic` extra |
| [pytest](https://github.com/pytest-dev/pytest) / [pytest-cov](https://github.com/pytest-dev/pytest-cov) | 9.0.3 / 7.1.0 | MIT | `dev` extra |
| [ruff](https://github.com/astral-sh/ruff) | 0.8.4 | MIT | lint (CI only) |

## License
Apache-2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
