# Contributing to NeonSkydive

Thanks for helping. NeonSkydive is a safety-focused tool, so changes are judged first on whether they keep
its guarantees (see [SECURITY.md](SECURITY.md)) and only then on features.

## Ground rules
- **Security issues: do not open a public issue.** Use private vulnerability reporting (see SECURITY.md).
- Contributions are accepted under the [Apache-2.0](LICENSE) license (inbound = outbound). By opening a pull
  request you confirm you have the right to submit the code under that license.
- Do not copy code, text or assets from other projects unless their license allows it, and record any
  dependency in the README's *Third-party dependencies* table (name, version, license, scope, URL).
- Tests must not touch the public internet, real accounts or paid APIs. Use the local fixture
  (`src/neonskydive/fixture/`) and the `fake` adapter or scripted planner.
- Never commit secrets, `.env` files, run evidence (`runs/`), personal data or machine-specific paths.

## Development setup
```sh
python3 -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
playwright install --only-shell chromium
python -m pytest -q                                   # all tests
python -m pytest -q tests/unit                        # fast, no browser
ruff check --line-length 120 src tests                # ruff 0.8.4 in CI
```

## Making a change
1. Open an issue first for anything larger than a small fix, so the design can be agreed.
2. Keep pull requests small and focused; one behaviour change per PR.
3. Add or update tests. Anything that touches policy, the guard, retries or evidence needs a regression test
   that fails without the change, and hostile cases belong in the fixture site.
4. Update `README.md`, `SECURITY.md` or `CHANGELOG.md` (under *Unreleased*) when behaviour changes.
5. Do not weaken a hard boundary behind a flag. New capabilities must be off by default.

## Style
- Python 3.11+, type hints, line length 120, standard library first.
- Errors that refuse an action should say what was refused and why, without echoing secrets or typed values.
- Report measurements with the machine, the method and the load; do not round failures into successes.
