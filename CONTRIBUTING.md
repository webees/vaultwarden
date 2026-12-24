# Contributing

Report suspected vulnerabilities [privately](SECURITY.md#reporting). For other issues, include
what you expected and what happened. Use a `codex/` branch and write commits and PRs in English.

## Before Changing Code

| Change | Where it belongs |
| --- | --- |
| Container startup, services and backups | [Runtime scripts](scripts/container/) and [configuration](config/) |
| Dependency checks and delivery tools | [CI scripts](scripts/ci/) and [workflows](.github/workflows/) |
| Regression tests | [Python tests](tests/) and the [decision record](docs/recurring_issues.md) |

Keep executables out of the top level of `scripts/`. The [Dockerfile](Dockerfile) copies runtime
scripts into the image. [.dockerignore](.dockerignore) excludes CI scripts, documentation and tests.

## Required Checks

Run both command blocks below in Bash from the repository root. The performance benchmark runs locally.

| When | What runs |
| --- | --- |
| Every [Validate](.github/workflows/validate.yml) run | Script checks, unit tests, YAML and TOML parsing, actionlint and a clean working tree check. |
| PR or manual validation | Also builds the image, runs smoke tests and checks startup with and without SMTP. |
| Push to `main` | [Build and Deploy](.github/workflows/build_and_deploy.yml) handles image builds for runtime changes. Docs, tests and CI changes alone skip deployment. |

For a shallow clone, run `git fetch --unshallow` first. If the history check exceeds 32 MiB,
investigate the input before retrying.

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

Start Docker. Test and benchmark the same image. The SMTP test uses a local STARTTLS receiver
with synthetic credentials.

```bash
docker build --tag vaultwarden:local . &&
  TMPDIR=/tmp python3 -IB tests/runtime_smoke.py vaultwarden:local &&
  TMPDIR=/tmp python3 -IB tests/performance.py vaultwarden:local
```

Compare images on the same host with the same `--samples` value.

1. Benchmark the reference image, adding `--write-baseline` and a fresh path under `/tmp`
   to save its medians.
2. Benchmark the candidate image with `--baseline` and that path.
3. Compare the reported medians and check each time and memory budget.

## Pull Requests

1. Explain the change and test results. For a bug fix, include a case that fails on the old code.
2. Test accepted and rejected inputs, side effects and cleanup. Cover runtime changes in the
   [smoke suite](tests/runtime_smoke.py). Document recurring failures alongside their regression tests.
3. Check commands, defaults, paths and permissions. Exclude secrets, deployment details, private logs,
   generated files and unrelated changes.
4. Address feedback in follow-up commits. Wait for [Validate](.github/workflows/validate.yml) on the
   latest commit.

## Automated updates

| Trigger | What happens |
| --- | --- |
| Every two hours | [Dependency Updates](.github/workflows/dependency_updates.yml) checks Vaultwarden, Supercronic, Alpine packages and Cloudflare ranges. |
| Successful build on `main` | The follow-up check skips the published image probe to avoid a rebuild loop. |
| Weekly | [Build and Deploy](.github/workflows/build_and_deploy.yml) rebuilds only if the published amd64 image has package upgrades. |
| Daily | [Dependabot](.github/dependabot.yml) checks GitHub Actions pins. |

Pending package upgrades on either platform block promotion. Build logs list packages by digest.
For Dependabot, `pull_request_target` reads the trusted base. Only a new pin and version comment for
the same action qualify for [automatic merge](docs/recurring_issues.md#dependabot-auto-merge-trust).
Required checks still apply.
