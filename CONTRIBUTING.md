# Contributing

## Before Changing Code

For security concerns, follow [private reporting](SECURITY.md#reporting) first.
Open a public issue for other behavior changes.

Use a `codex/` feature branch. Write commits and pull requests in English. Explain the problem,
the smallest fix and how you verified it. Put runtime scripts in `scripts/container/`, which the
Dockerfile copies into the image. Keep automation in `scripts/ci/`, outside the build context.
Keep executables out of the top level of `scripts/`.

## Required Checks

Run the checks from the repository root. In a shallow clone, run `git fetch --unshallow`
first so the history test can inspect all commits. If the Git log and patches exceed 32 MiB,
review the size increase before changing the input limit.
The [Validate workflow](.github/workflows/validate.yml) also checks workflow syntax and SMTP configuration.

```bash
shellcheck scripts/container/*.sh scripts/container/entrypoint/*.sh
shellcheck scripts/ci/*.sh
PYTHONPYCACHEPREFIX="${TMPDIR:-/tmp}/vaultwarden-pycache" python3 -m py_compile scripts/ci/*.py tests/*.py
PYTHONDONTWRITEBYTECODE=1 TMPDIR=/tmp python3 -m unittest discover -s tests -p 'test_*.py'
docker build --tag vaultwarden:local .
PYTHONDONTWRITEBYTECODE=1 TMPDIR=/tmp python3 tests/runtime_smoke.py vaultwarden:local
PYTHONDONTWRITEBYTECODE=1 TMPDIR=/tmp python3 tests/performance.py vaultwarden:local
```

Cover changes to startup, Caddy, backups, restores, notifications or image contents in the runtime
smoke suite. Test accepted and rejected inputs, failure behavior, side effects and cleanup.
Check documented commands, defaults, paths and permissions against the implementation.

To compare images on one host, run `tests/performance.py` twice. Append `--write-baseline` and a
path under `/tmp` for the reference image. Use `--baseline` with that path for the candidate.

## Pull Requests

Keep the diff focused. Exclude credentials, deployment identifiers, private logs, generated files,
caches and unrelated refactors. Address review findings with new commits or document any
`--force-with-lease` update. Run all required checks.

[Dependabot](.github/dependabot.yml) checks GitHub Actions daily. The dependency workflow uses
`pull_request_target` to validate pin changes against the trusted base revision. Only changes to
the same action's commit SHA and accompanying version comment qualify for automatic merge.
