## What and why
<!-- One behaviour change per PR. Link the issue. -->

## How it was tested
<!-- Commands run and their results. Tests must not use the public internet, real accounts or paid APIs. -->

## Checklist
- [ ] Tests added or updated (a regression test for any policy, guard, retry or evidence change)
- [ ] `python -m pytest -q` and `ruff check --line-length 120 src tests` pass locally
- [ ] No new capability is on by default; no hard boundary is weakened behind a flag
- [ ] Docs updated (README / SECURITY / CHANGELOG under *Unreleased*) if behaviour changed
- [ ] New dependencies recorded in the README's *Third-party dependencies* table with their license
- [ ] No secrets, personal data, machine paths or run evidence in the diff
