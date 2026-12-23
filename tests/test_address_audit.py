#!/usr/bin/env python3
"""Audit fail-closed address normalization without network or production access."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CONFIG = (ROOT / "scripts/container/entrypoint/config.sh").read_text(encoding="utf-8")
RESTIC_SCRIPT = ROOT / "scripts/container/restic.sh"
REPOSITORY = "s3://s3.example.invalid/bucket"
NUMERIC_HOSTS = {
    "ipv4": "127.0.0.1",
    "invalid dotted numeric": "999.999.999.999",
    "decimal ipv4": "2130706433",
    "hexadecimal ipv4": "0x7f000001",
}


def run_config(
    command: str, *, source: str = CONFIG, **variables: str | None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash"],
        input=f"{source}\n{command}\n",
        env={key: value for key, value in variables.items() if value is not None},
        capture_output=True, text=True, timeout=10,
    )


def validate_caddy(domains: str | None, domain: str | None) -> subprocess.CompletedProcess[str]:
    return run_config(
        'validate_caddy_addresses && printf "CADDY_DOMAINS=%s\\n" "$CADDY_DOMAINS"',
        CADDY_DOMAINS=domains,
        DOMAIN=domain,
    )


def audit_addresses(
    healthcheck: str = "https://health.invalid/ping",
) -> subprocess.CompletedProcess[str]:
    return run_config(
        "audit_addresses",
        ADDRESS_AUDIT_JSON="1",
        CADDY_DOMAINS="example.com",
        DOMAIN="https://vault.example.com",
        RESTIC_REPOSITORY=REPOSITORY,
        HEALTHCHECK_URL=healthcheck,
    )


class CaddyAddressAuditTest(unittest.TestCase):
    def test_valid_hosts_are_unique_and_case_normalized(self) -> None:
        result = validate_caddy(
            "EXAMPLE.com   version.127.example   xn--bcher-kva.example",
            "https://vault.example.com:8443",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            "CADDY_DOMAINS=example.com version.127.example xn--bcher-kva.example\n",
        )

    def test_unset_or_empty_domain_is_allowed_but_hosts_are_required(self) -> None:
        for domains, domain in ((None, None), ("", "https://vault.example.com"), ("", "")):
            with self.subTest(domains=domains, domain=domain):
                result = validate_caddy(domains, domain)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "CADDY_DOMAINS=localhost\n")

        rejected = validate_caddy("   ", None)
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("at least one host", rejected.stderr)
        self.assertEqual(rejected.stdout, "")

    def test_invalid_or_ambiguous_hosts_fail_closed(self) -> None:
        cases = {
            "duplicate": "example.com EXAMPLE.com",
            "trailing dot": "example.com.",
            "newline": "example.com\nexample.org",
            "tab": "example.com\texample.org",
            "leading hyphen": "-example.com",
            "trailing hyphen": "example-.com",
            "underscore": "example_com",
            "wildcard": "*.example.com",
            "raw unicode": "bücher.example",
            "oversized label": f"{'a' * 64}.example.com",
            "oversized name": ".".join(["a" * 63] * 4),
            **NUMERIC_HOSTS,
        }
        for label, value in cases.items():
            with self.subTest(label=label):
                result = validate_caddy(value, None)
                self.assertEqual(result.returncode, 2)
                self.assertIn("CADDY_DOMAINS", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_domain_rejects_ambiguous_or_unsafe_urls(self) -> None:
        cases = {
            "http": "http://example.com",
            "missing host": "https://",
            "userinfo": "https://user@example.com",
            "path": "https://example.com/login",
            "trailing slash": "https://example.com/",
            "query": "https://example.com?x=1",
            "fragment": "https://example.com#x",
            "space": "https://example .com",
            "control": "https://example.com\n",
            "trailing dot": "https://example.com.",
            "zero port": "https://example.com:0",
            "large port": "https://example.com:65536",
            "text port": "https://example.com:https",
            "empty port": "https://example.com:",
            "encoded traversal": "https://example.com/%2e%2e/admin",
            "raw unicode host": "https://bücher.example",
            "bracketed IPv6": "https://[2001:db8::1]",
            "unbracketed IPv6": "https://2001:db8::1",
            **{label: f"https://{host}" for label, host in NUMERIC_HOSTS.items()},
            "oversized origin": f"https://{'a' * 254}",
        }
        for label, value in cases.items():
            with self.subTest(label=label):
                result = validate_caddy("example.com", value)
                self.assertEqual(result.returncode, 2)
                self.assertRegex(result.stderr, r"^Error: (HTTPS URL|DOMAIN) ")
                self.assertEqual(result.stdout, "")


class AddressGuardTest(unittest.TestCase):
    def assert_guard(
        self, marker: str, replacement: str, command: str, *, rejected: int = 2, **variables: str
    ) -> None:
        self.assertEqual(CONFIG.count(marker), 1, marker)
        original = run_config(command, **variables)
        self.assertEqual(original.returncode, rejected, original.stderr)

        mutated = CONFIG.replace(marker, replacement, 1)
        result = run_config(command, source=mutated, **variables)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_negative_control_detects_a_disabled_host_guard(self) -> None:
        self.assert_guard(
            'valid_dns_name "$item"', "true", "validate_caddy_addresses", CADDY_DOMAINS="bad_host"
        )

    def test_negative_control_detects_a_disabled_numeric_host_guard(self) -> None:
        self.assert_guard('! is_numeric_host "$name"', "true", "valid_dns_name 127.0.0.1", rejected=1)

    def test_negative_control_detects_disabled_healthcheck_path_guard(self) -> None:
        self.assert_guard(
            "*[!A-Za-z0-9._~/-]*",
            "*[!A-Za-z0-9._~/%-]*",
            "validate_healthcheck_url",
            HEALTHCHECK_URL="https://health.invalid/%2e%2e/ping",
        )

    def test_negative_control_detects_the_shared_hostname_guard(self) -> None:
        self.assert_guard(
            'valid_dns_name "$host"', "true", "validate_https_url https://bad_host/ping true"
        )

    def test_negative_control_detects_disabled_repository_traversal_guard(self) -> None:
        self.assert_guard(
            "/*|*//*|*'/../'*|../*|",
            "/*|*//*|*'/../'*|",
            "validate_restic_repository",
            RESTIC_REPOSITORY="s3://s3.example.invalid/../bucket",
        )

    def test_negative_control_detects_an_empty_repository_path_segment(self) -> None:
        self.assert_guard(
            "/*|*//*|",
            "*//*|",
            "validate_restic_repository",
            RESTIC_REPOSITORY="s3://example.invalid//bucket",
        )


class BackupAddressAuditTest(unittest.TestCase):
    def setUp(self) -> None:
        self.log_dir = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="vaultwarden-audit-"))).resolve()

    def run_restic(self, **settings: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", str(RESTIC_SCRIPT), "invalid-command"],
            env={
                "RESTIC_LOG_DIR": str(self.log_dir),
                "RESTIC_REPOSITORY": REPOSITORY,
                "HEALTHCHECK_URL": "",
                **settings,
            },
            capture_output=True, text=True, timeout=10,
        )

    def assert_addresses(
        self, variable: str, accepted: tuple[str, ...], rejected: tuple[str, ...]
    ) -> None:
        for value in rejected:
            with self.subTest(rejected=value):
                result = self.run_restic(**{variable: value})
                self.assertEqual(result.returncode, 2)
                self.assertIn(f"Error: {variable} ", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(list(self.log_dir.iterdir()), [])

        for value in accepted:
            with self.subTest(accepted=value):
                result = self.run_restic(**{variable: value})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertTrue(result.stdout.startswith(f"Usage: {RESTIC_SCRIPT} "), result.stdout)
                self.assertEqual(result.stderr, "")

    def test_repository_accepts_only_absolute_paths_or_unambiguous_s3_uris(self) -> None:
        accepted = (
            f"{self.log_dir}/repository",
            "s3://s3.example.invalid/bucket/path",
            "s3://s3.example.invalid:9000/bucket",
        )
        rejected = (
            "relative/path",
            "/tmp/../escape",
            f"{self.log_dir}/repository/../escape",
            f"{self.log_dir}/repository/..",
            "/tmp//double",
            "s3://user@example.invalid/bucket",
            "s3://example.invalid",
            "s3://example.invalid/../bucket",
            "s3://example.invalid/bucket?query",
            "s3://example.invalid/bucket#fragment",
            "s3://example.invalid/bucket%2fescape",
            "s3://example.invalid//bucket",
            *(f"s3://{host}/bucket" for host in NUMERIC_HOSTS.values()),
            "s3://[2001:db8::1]/bucket",
        )
        self.assert_addresses("RESTIC_REPOSITORY", accepted, rejected)

    def test_healthcheck_requires_https_and_rejects_ambiguous_components(self) -> None:
        accepted = (
            "https://health.invalid",
            "https://health.invalid/ping",
            "https://health.invalid/ping_2/deep-path",
            "https://health.invalid:65535/ping",
        )
        rejected = (
            "http://health.invalid/ping",
            "https://user@health.invalid/ping",
            "https://health.invalid./ping",
            "https://health.invalid/ping?token=value",
            "https://health.invalid/ping#fragment",
            "https://health.invalid/../ping",
            "https://health.invalid/%2e%2e/ping",
            "https://health.invalid/ping%2ffail",
            "https://health.invalid/ping//fail",
            "https://health.invalid:0/ping",
            "https://health.invalid:65536/ping",
            "https://health.invalid/<script>",
            "https://health.invalid/ping:token",
            "https://health.invalid/ping@token",
            "https://[2001:db8::1]/ping",
            *(f"https://{host}/ping" for host in NUMERIC_HOSTS.values()),
            f"https://health.invalid/{'a' * 1025}",
        )
        self.assert_addresses("HEALTHCHECK_URL", accepted, rejected)

    def test_rejected_addresses_create_no_runtime_state(self) -> None:
        missing = self.log_dir / "logs"
        for addresses in (
            {"RESTIC_REPOSITORY": "relative/path"},
            {"HEALTHCHECK_URL": "http://health.invalid"},
        ):
            with self.subTest(addresses=addresses):
                result = self.run_restic(RESTIC_LOG_DIR=str(missing), **addresses)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(list(self.log_dir.iterdir()), [])


class AddressSummaryTest(unittest.TestCase):
    def test_machine_readable_summary_is_stable_and_redacted(self) -> None:
        result = audit_addresses()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            '{"status":"ok","caddy_hosts":1,"domain_configured":true,'
            '"repository_kind":"s3","healthcheck_configured":true}\n',
        )
        self.assertEqual(result.stderr, "")

    def test_machine_readable_summary_is_not_emitted_for_rejected_input(self) -> None:
        result = audit_addresses(healthcheck="https://health.invalid/%2e%2e/ping")

        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("HEALTHCHECK_URL", result.stderr)
        self.assertNotIn("health.invalid", result.stderr)


if __name__ == "__main__":
    unittest.main()
