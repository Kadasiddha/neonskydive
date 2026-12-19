# Changelog

All notable changes are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and the project uses [Semantic Versioning](https://semver.org/) (pre-1.0: minor versions may break things).

## [Unreleased]
### Added
- Approved workflows: `neonskydive workflow approve|list|show|run|revoke`. A reviewed plan is stored with its
  SHA-256, pre-approved high-risk clicks and optional expiry; edits, expiry or stricter policy invalidate it.
- MCP server over stdio (`neonskydive mcp`), no new dependency: `list_workflows`, `describe_workflow`,
  `validate_plan` and `run_workflow` (approved workflows only), with cancellation and one run at a time.
- Typed run reports: closed, versioned JSON Schemas for plans, receipts and results (`neonskydive schema`),
  and `neonskydive check-run` to validate a run directory. Receipts and results now carry `schema` and
  `schema_version`; files without them still validate as version 1.

### Changed
- CI uses `actions/checkout@v7` (SHA-256 repositories) and `actions/setup-python@v7` (Node 24).

### Security
- WebSocket connections are refused before connecting and recorded as guard events (their messages cannot be
  inspected or scoped per action). Previously they were only origin-checked.
- `neonskydive plan` now states, before any model call, where the request goes (local or cloud), what it
  contains (sizes only) and the call/token limits.

## [0.1.0] - unreleased (first public version, pre-alpha)
### Added
- CLI: `validate`, `run`, `plan`, `export-neonrea`, `fixture`, `doctor`; `python -m neonskydive`.
- Typed plan schema v1 with postconditions, retries, budgets, permissions and per-action request grants.
- Policy engine: origin allow-list, form and link destinations from the real DOM, credential / hidden / file
  input refusal, download and `mailto:`/`tel:` refusal, multilingual risky-label escalation.
- Per-action network scope enforced by a Playwright route handler and a loopback egress proxy (redirect hops).
- Element pinning and fingerprint re-check between authorization and input.
- Bounded engine: step, time, attempt, memory, model-call and model-token budgets; two-stage Ctrl-C.
- Safe retries, `uncertain` outcomes, checkpoints, `--resume` with operator confirmation, run lock.
- Loop and stall detection (`paused`, exit code 5).
- Redacted receipts and a schema-checked evidence-bundle export (JSON Schema and golden fixtures).
- Optional planners: scripted, NeonCoder / OpenAI-compatible (local), Anthropic (paid, double opt-in).
- Adapters: Playwright (headless Chromium, fresh profile) and a deterministic fake.
- Desktop accessibility investigation: backend-neutral model, policy, fake backend, read-only probe.
- Local fixture site with hostile pages; unit and end-to-end tests; reproducible benchmark scripts.
- Cross-platform CI workflow (Linux, Windows, macOS; x64 and arm64) — configured; not yet run at the time of writing.
