#!/usr/bin/env python3
"""Exercise Fly operation retries and the shared production readiness check."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/ci/run_fly_operation.sh"
DIGEST = "sha256:" + "d" * 64
IMAGE = "ghcr.io/owner/repo@" + DIGEST
RELEASE = {"Version": 2, "Status": "complete", "InProgress": False, "ImageRef": IMAGE}
HEALTH = {"name": "health", "status": "passing"}
MACHINE = {
    "state": "started", "host_status": "ok", "checks": [HEALTH],
    "image_ref": {"registry": "ghcr.io", "repository": "owner/repo", "digest": DIGEST},
}
STATUS = {"Status": "deployed", "Machines": [MACHINE]}


class FlyOperationTest(unittest.TestCase):
    def run_operation(self, mode: str, **overrides: str) -> tuple[subprocess.CompletedProcess[str], int]:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binary, calls = root / "flyctl", root / "calls"
            binary.write_text(textwrap.dedent("""\
                #!/bin/sh
                echo "$*" >> calls
                case "$MODE:$1" in
                  audit:deploy) [ "$*" = "deploy --app example-app --image $EXPECTED_IMAGE --yes" ] ;;
                  stalled:deploy) exec sleep 5 ;;
                  failed:deploy) echo 'private error' >&2; exit 7 ;;
                  audit:releases|bad-status:releases|slow-status:releases) echo 'private warning' >&2; echo "$RELEASES" ;;
                  pending:releases)
                    if [ "$(wc -l < calls)" -eq 1 ]; then echo '[]'; else echo "$RELEASES"; fi ;;
                  audit:status|pending:status) echo "$STATUS" ;;
                  bad-status:status) echo "$STATUS"; exit 1 ;;
                  slow-status:status) echo "$STATUS"; exec sleep 5 ;;
                  failed:releases) echo "$RELEASES"; echo 'private error' >&2; exit 1 ;;
                  transient-then-success:ssh)
                    [ "$(wc -l < calls)" -gt 1 ] && exit 0
                    echo 'Error: tunnel unavailable: timed out (context deadline exceeded)' >&2; exit 1 ;;
                  permanent-failure:ssh) echo 'Error: invalid command' >&2; exit 2 ;;
                  diagnostic:ssh) echo "$DIAGNOSTIC" >&2; exit 1 ;;
                  timeout:ssh) exit 124 ;;
                  ok:ssh) [ "$6" = "/restic.sh verify" ] || exit 99; echo 'private' ;;
                  *) exit 99 ;;
                esac
                """), encoding="utf-8")
            binary.chmod(0o755)
            env = {
                "PATH": f"{root}:{os.environ['PATH']}", "FLY_APP": "example-app", "MODE": mode,
                "OPERATION": "check-freshness", "FLY_LOG_REDACT": "s/private/masked/g",
                "FLY_OPERATION_BUDGET_SECONDS": "60", "FLY_OPERATION_RETRY_DELAY_SECONDS": "0",
                **overrides,
            }
            result = subprocess.run(["bash", str(SCRIPT)], cwd=root, env=env, text=True, capture_output=True, timeout=10)
            return result, len(calls.read_text().splitlines()) if calls.exists() else 0

    def test_allowlist_redaction_and_retry_budget(self) -> None:
        for operation in ("/backup", "backup extra", "verify; exit 0", "invalid"):
            result, calls = self.run_operation("ok", OPERATION=operation)
            self.assertEqual((result.returncode, calls), (2, 0))
        result, calls = self.run_operation("ok", OPERATION="verify")
        self.assertEqual((result.returncode, calls, result.stdout.strip()), (0, 1, "masked"))
        for operation in ("verify", "deploy"):
            result, calls = self.run_operation("ok", OPERATION=operation, EXPECTED_IMAGE=IMAGE, FLY_LOG_REDACT="s/")
            self.assertEqual((result.returncode, calls), (2, 0))
        result, calls = self.run_operation("diagnostic", DIAGNOSTIC="tunnel unavailable", FLY_OPERATION_RETRY_DELAY_SECONDS="60")
        self.assertEqual((result.returncode, calls), (1, 1))
        self.assertIn("No budget", result.stderr)

    def audit(self, releases=None, status=STATUS, mode="audit", operation="verify-production", **settings):
        return self.run_operation(
            mode, OPERATION=operation, EXPECTED_IMAGE=IMAGE,
            RELEASES=json.dumps([RELEASE] if releases is None else releases), STATUS=json.dumps(status), **settings,
        )

    def test_latest_complete_release_and_all_machines(self) -> None:
        older = {**RELEASE, "Version": 1, "ImageRef": "old"}
        result, calls = self.audit([RELEASE, older])
        self.assertEqual((result.returncode, calls), (0, 2), result.stderr)
        self.assertEqual(result.stdout.strip(), f"Production verified: {IMAGE}")
        self.assertNotIn("private", result.stdout + result.stderr)
        for releases in ([], {}, [RELEASE, {**older, "InProgress": True}], [{**RELEASE, "Status": "failed"}],
                         [{**RELEASE, "Status": "failed"}, RELEASE],
                         [{k: v for k, v in RELEASE.items() if k != "InProgress"}],
                         [{**RELEASE, "Version": "2"}], [{**RELEASE, "InProgress": None}], [older]):
            self.assertNotEqual(self.audit(releases)[0].returncode, 0, releases)
        self.assertEqual(self.audit(status={**STATUS, "Status": "pending"})[0].returncode, 1)
        for machines in ([], {"one": MACHINE}, [{**MACHINE, "host_status": "down"}],
                         [MACHINE, {**MACHINE, "state": "stopped"}], [{**MACHINE, "image_ref": {}}]):
            self.assertNotEqual(self.audit(status={**STATUS, "Machines": machines})[0].returncode, 0, machines)

    def test_each_machine_needs_one_health_and_all_checks_passing(self) -> None:
        other = {**HEALTH, "name": "auxiliary"}

        def probe(checks):
            machines = [MACHINE, {**MACHINE, "checks": checks}]
            return self.audit(status={**STATUS, "Machines": machines})[0].returncode

        self.assertEqual(probe([other, HEALTH]), 0)
        for checks in (
            [], {"one": HEALTH}, [other], [HEALTH, HEALTH], [{**HEALTH, "name": "Health"}],
            [{"status": "passing"}], [{**HEALTH, "status": "critical"}], [HEALTH, {"status": "passing"}],
            [HEALTH, {**other, "name": " "}], [HEALTH, {**other, "status": "critical"}], [HEALTH, None],
            [HEALTH, {"name": "auxiliary"}], [HEALTH, {**other, "name": 1}],
        ):
            self.assertEqual(probe(checks), 1, checks)

    def test_exact_ghcr_identity(self) -> None:
        for field, value in (("registry", "ghcr.io/owner"), ("repository", "other/repo"), ("digest", DIGEST[:-1] + "a")):
            machine = {**MACHINE, "image_ref": {**MACHINE["image_ref"], field: value}}
            self.assertNotEqual(self.audit(status={**STATUS, "Machines": [machine]})[0].returncode, 0)
        result, calls = self.run_operation("audit", OPERATION="verify-production", EXPECTED_IMAGE=IMAGE + "/invalid")
        self.assertEqual((result.returncode, calls), (2, 0))

    def test_deploy_polls_until_ready_and_rejects_invalid_intervals(self) -> None:
        for mode, code, expected_calls in (("audit", 0, 3), ("failed", 7, 1), ("stalled", 124, 1)):
            result, calls = self.audit(mode=mode, operation="deploy", FLY_OPERATION_BUDGET_SECONDS="1")
            self.assertEqual((result.returncode, calls), (code, expected_calls), result.stderr)
            self.assertNotIn("private", result.stderr + result.stdout)
        result, calls = self.audit(mode="pending", DEPLOY_VERIFY_TIMEOUT_SECONDS="30", DEPLOY_VERIFY_POLL_SECONDS="1")
        self.assertEqual((result.returncode, calls), (0, 3), result.stderr)
        invalid = dict(DEPLOY_VERIFY_POLL_SECONDS="0", DEPLOY_VERIFY_TIMEOUT_SECONDS="-1", FLY_OPERATION_BUDGET_SECONDS="0")
        for operation in ("deploy", "verify-production"):
            for key, value in invalid.items():
                result, calls = self.audit(operation=operation, **{key: value})
                self.assertEqual((result.returncode, calls), (2, 0), key)

    def test_failed_probe_is_redacted_and_cannot_pass_or_outlive_budget(self) -> None:
        for mode, count in (("bad-status", 2), ("slow-status", 2), ("failed", 1)):
            result, calls = self.audit(mode=mode, DEPLOY_VERIFY_TIMEOUT_SECONDS="2", DEPLOY_VERIFY_POLL_SECONDS="5")
            self.assertEqual((result.returncode, calls, result.stdout), (1, count, ""))
            self.assertNotIn("private", result.stderr)
            self.assertIn("masked error" if mode == "failed" else "masked warning", result.stderr)

    def test_transport_retries_only_connection_failures_within_budget(self) -> None:
        remote, tunnel = "restic: HTTP 503, connection reset", "Error: tunnel unavailable: connection refused"
        api = "Error contacting Fly.io API: HTTP 503"
        cases = [
            ("transient-then-success", "", 0, 2, "retrying in 0s"),
            ("permanent-failure", "", 2, 1, "invalid command"),
            ("timeout", "", 124, 1, "exceeded its 60s budget"),
        ]
        for error in (remote, f"{remote}\n{tunnel}", f"{api}\n{remote}", api + "0"):
            cases.append(("diagnostic", error, 1, 1, error))
        for error in (tunnel, api):
            cases.append(("diagnostic", error, 1, 3, "remained unavailable after 3 attempts"))
        for mode, diagnostic, code, expected, message in cases:
            with self.subTest(mode=mode, diagnostic=diagnostic):
                result, calls = self.run_operation(mode, OPERATION="backup", DIAGNOSTIC=diagnostic)
                self.assertEqual((result.returncode, calls), (code, expected))
                self.assertIn(message, result.stdout + result.stderr)
                self.assertEqual(result.stderr.count("retrying"), expected - 1)


if __name__ == "__main__":
    unittest.main()
