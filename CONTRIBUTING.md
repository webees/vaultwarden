# Contributing

Report suspected vulnerabilities [privately](SECURITY.md#reporting). For other behavior changes,
open an issue with the expected and actual results. Use a `codex/` branch and write commits and PRs in English.

## Before Changing Code

| Change | Where it belongs |
| --- | --- |
| Container startup, services and backups | [Runtime scripts](scripts/container/) and [configuration](config/) |
| Dependency checks and delivery tools | [CI scripts](scripts/ci/) and [workflows](.github/workflows/) |
| Regression tests | [Python tests](tests/) and the [decision record](docs/recurring_issues.md) |

Keep executables out of the top level of `scripts/`. The [Dockerfile](Dockerfile) copies runtime
scripts into the image. [.dockerignore](.dockerignore) excludes CI scripts, documentation and tests.

## Required Checks

Run both suites from the repository root in Bash. If you cloned with limited history, run
`git fetch --unshallow` first. Investigate if the history check exceeds its 32 MiB input limit.

### Scripts and unit tests

Install Python 3.11 or later, Git, OpenSSL, jq, actionlint, ShellCheck and GNU `timeout`
(`gtimeout` on macOS).

```bash
actionlint -no-color &&
  shellcheck scripts/ci/*.sh scripts/container/*.sh scripts/container/entrypoint/*.sh &&
  PYTHONPYCACHEPREFIX=/tmp/vaultwarden-pycache python3 -m py_compile scripts/ci/*.py tests/*.py &&
  TMPDIR=/tmp python3 -IB -m unittest discover -s tests -p 'test_*.py'
```

### Image and performance

Start Docker. Build once and run both suites. The SMTP test uses a local STARTTLS receiver
with synthetic credentials.

```bash
docker build --tag vaultwarden:local . &&
  TMPDIR=/tmp python3 -IB tests/runtime_smoke.py vaultwarden:local &&
  TMPDIR=/tmp python3 -IB tests/performance.py vaultwarden:local
```

For a same-host comparison, append `--write-baseline` and a fresh path under `/tmp` to the
reference run. Pass `--baseline` with that path to the candidate. Compare medians and check each budget.

## Pull Requests

- Explain the failure, the smallest fix and the evidence. Test accepted and rejected inputs, side
  effects and cleanup. Cover runtime changes in [the smoke suite](tests/runtime_smoke.py).
- Check commands, defaults, paths and permissions against the implementation. Record recurring
  failures with a test that catches the old behavior.
- Exclude credentials, deployment identifiers, private logs, generated files and unrelated changes.
- Address feedback in follow-up commits. Wait for [Validate](.github/workflows/validate.yml) on the latest PR commit.
  PR runs also build the image, run smoke tests and check startup with and without SMTP.

## Automated updates

[Dependency Updates](.github/workflows/dependency_updates.yml) checks Vaultwarden, Supercronic,
Alpine packages and Cloudflare ranges every two hours. After a successful build on `main`, the check
skips the published image probe to avoid a rebuild loop.

The weekly build runs only when the published amd64 image has pending package upgrades.
Pending upgrades on either platform block promotion. Build logs list installed packages by digest.

[Dependabot](.github/dependabot.yml) checks GitHub Actions daily. The `pull_request_target` job
uses the trusted base revision. Only changes to the same action's pinned commit and accompanying
version comment qualify for automatic merge. Required checks still apply.
