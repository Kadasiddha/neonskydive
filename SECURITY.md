# Security policy

## Reporting a vulnerability
Please report suspected vulnerabilities **privately** through GitHub's
[private vulnerability reporting](https://github.com/Kadasiddha/neonskydive/security/advisories/new)
for this repository. Do not open a public issue for a security problem. Include the NeonSkydive version or
commit, your OS and architecture, a minimal plan or fixture page that reproduces it, and what you expected.
This is a volunteer project: there is no bug bounty and no guaranteed response time.

Supported versions: only the latest `main` and the latest release receive fixes while the project is `0.x`.

## What NeonSkydive is meant to guarantee
NeonSkydive executes a **typed, reviewed plan** in a browser it launches itself. The guarantees below are what
the code enforces and what the test suite checks; anything not listed is not a guarantee.

| Boundary | Enforced control |
|---|---|
| Plan → executor | Plan JSON is schema-validated (unknown fields, unknown actions, path escapes rejected). Model-assigned risk is ignored. |
| Planner (model) output | Treated exactly like an untrusted plan. Attempts to set scope fields (origins, permissions, budgets) are rejected outright, not merged. Cloud providers need two explicit opt-ins. |
| Page content | Page text is data. It is redacted, truncated and stored as `untrusted_page_text`; it never becomes an instruction. |
| Origins | Only origins in `allowed_origins` are contacted. Every request is checked twice: by a Playwright route handler (first hop, knows the method and whether it is a top-level navigation) and by a loopback egress proxy (every hop, including redirects). |
| Side effects (per action) | Each action gets a scope: where it may navigate and which state-changing requests (`POST/PUT/PATCH/DELETE` + path) it may send. Same-origin side effects need an explicit grant in `permissions.requests` and on the action. Form submission needs `permissions.submit_forms`. |
| WebSockets | Refused before connecting, on every origin; each refusal is recorded in the step's guard events. |
| Idle page | Navigations or state-changing requests while no action runs (timers, beacons) are blocked and stop the run. |
| Authorization vs. execution race | The element is pinned when it is authorized and re-checked (identity + fingerprint) just before input; if it changed or was replaced, nothing is sent. A change *during* the click is caught by the per-action network scope. |
| Inputs | Password, credential-like, hidden and file inputs are refused. Typed values are never written to receipts (only their length). |
| Risky labels | A multilingual, normalized keyword heuristic *escalates* clicks to human approval (`--approve ACTION_ID`). It is a heuristic and never the only control. |
| Retries and recovery | Only idempotent steps or failures before dispatch are retried. A side-effecting step with an unknown outcome is marked `uncertain` and stops the run until an operator confirms. |
| Loops and stalls | Repeated actions from the same page state, or state-changing actions that change nothing, pause the run (exit 5). |
| Budgets | Steps, wall time, attempts, memory, model calls and model tokens are bounded. |
| Approved workflows | A workflow runs only if its stored plan and approval record still match their SHA-256 digests, it has not expired and it still passes static policy. High-risk approvals come only from the record. |
| MCP clients | Can list, describe, statically validate and run approved workflows only. No tool approves, edits, runs an arbitrary plan, adds approvals or chooses paths; unknown arguments are rejected. One run at a time. |
| Desktop accessibility | Investigation and a fake backend only. NeonSkydive never requests OS accessibility permission. |

## Known gaps (not guaranteed)
- **HTTPS beyond the first hop:** the egress proxy sees only `CONNECT host:port` for HTTPS, so for redirect hops
  to an *allowed* HTTPS origin it cannot check the method or path. Off-origin hops are still refused.
- **Same-origin GET redirect hops** are not path-checked against the action's navigation target.
- **Other non-HTTP channels** (for example WebRTC) are not specifically handled. WebSockets are refused
  before connecting (recorded as evidence), because their messages cannot be inspected per action.
- **Risky-label detection** is keyword-based and will both over- and under-trigger. Treat the origin allow-list
  and per-action request grants as the real boundary.
- **The local machine is trusted.** Anyone who can edit the plan, the config or the environment can authorize
  anything the plan format allows.
- **The browser is Chromium.** A Chromium sandbox escape is out of scope.
- **Evidence redaction** is pattern-based; review bundles before sharing them.
- **Workflow store integrity** is checked with digests, not signatures: anyone who can write to the store
  directory can also write a new approval. Keep it in a directory only you control.
- **An MCP client sees results**, including redacted page text. An approved workflow should only read what
  you are happy for that client (and its model provider) to see.

## Safe-use guidance
- Point NeonSkydive only at sites you own or are explicitly authorized to automate, and follow their terms.
- Keep plans narrow: the fewest origins, `submit_forms` paths and request grants that do the job.
- Keep API keys in environment variables (see `.env.example`); config files that contain keys are rejected.
- Review planner output before running it; `neonskydive run --dry-run` prints every decision without acting.
