#!/usr/bin/env python3
"""Tests for the automatic Cloudflare edge-range update."""

from __future__ import annotations

from contextlib import chdir, redirect_stderr
import io
import ipaddress
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock
from urllib.error import HTTPError


TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parent
SCRIPT = REPO_ROOT / "scripts/ci/cloudflare_ranges.py"
with mock.patch.object(sys, "path", [str(SCRIPT.parent), str(TEST_DIR), *sys.path]):
    import cloudflare_ranges
    from test_recurring_gate import load_mutated_module


def ipv4_ranges(count: int) -> tuple[str, ...]:
    return tuple(f"1.0.{index}.0/24" for index in range(count))


IPV4 = ipv4_ranges(15)
IPV6_ALL = tuple(f"2400:{0xcb00 + index:04x}::/32" for index in range(11))
IPV6 = IPV6_ALL[:7]
MORE_IPV4 = (*IPV4, str(ipaddress.ip_network((0x02000000, 24))))
MORE_IPV6 = IPV6_ALL[:8]
V4_URL = "https://v4.invalid"
V6_URL = "https://v6.invalid"
HEADER = "# test ranges\n"


def upstream(networks: tuple[str, ...]) -> str:
    return "".join(f"{value}\n" for value in networks)


def rules(ipv4: tuple[str, ...], ipv6: tuple[str, ...]) -> str:
    return "".join(f"client_ip {value}\n" for value in ipv4 + ipv6)


class CloudflareRangeSyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "cloudflare_ips.caddy"
        self.path.write_text(HEADER + rules(IPV4, IPV6), encoding="utf-8")

    def snapshot(self) -> tuple[int, int, bytes]:
        current = self.path.stat()
        return current.st_ino, current.st_mtime_ns, self.path.read_bytes()

    def staged_files(self) -> list[Path]:
        return list(self.root.glob(f".{self.path.name}.*"))

    def assert_rules(self, ipv4: tuple[str, ...], ipv6: tuple[str, ...]) -> None:
        rendered = self.path.read_text(encoding="utf-8")
        self.assertEqual(rendered, HEADER + "\n" + rules(ipv4, ipv6))

    def assert_rejected(self, ipv4: str, ipv6: str, message: str) -> None:
        before = self.snapshot()
        for write in (False, True):
            with self.subTest(message=message, write=write):
                with self.assertRaisesRegex(ValueError, message):
                    cloudflare_ranges.sync_ranges(self.path, ipv4, ipv6, write=write)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_unchanged_ranges_leave_the_file_untouched(self) -> None:
        before = self.snapshot()
        for ipv4, ipv6 in ((IPV4, IPV6), (IPV4[::-1], IPV6[::-1])):
            with self.subTest(first=ipv4[0]):
                result = cloudflare_ranges.sync_ranges(self.path, upstream(ipv4), upstream(ipv6))
                self.assertFalse(result.changed)
                self.assertEqual(result.range_count, len(IPV4) + len(IPV6))
                self.assertEqual((result.added_count, result.removed_count), (0, 0))
                self.assertEqual(self.snapshot(), before)

    def test_changed_ranges_replace_the_file_atomically(self) -> None:
        self.path.chmod(0o640)
        before = self.snapshot()
        ipv4, ipv6 = upstream(MORE_IPV4), upstream(MORE_IPV6)
        preview = cloudflare_ranges.sync_ranges(self.path, ipv4, ipv6, write=False)
        self.assertEqual(self.snapshot(), before)

        result = cloudflare_ranges.sync_ranges(self.path, ipv4, ipv6)
        self.assertEqual(result, preview)
        self.assertTrue(result.changed)
        self.assertEqual(result.range_count, 24)
        self.assertEqual((result.ipv4_count, result.ipv6_count), (16, 8))
        self.assertEqual((result.added_count, result.removed_count), (2, 0))
        self.assertNotEqual(self.path.stat().st_ino, before[0])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)
        self.assert_rules(MORE_IPV4, MORE_IPV6)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_atomic_replace_syncs_the_file_and_parent_directory(self) -> None:
        events = []
        fsync, replace = os.fsync, os.replace

        def sync(descriptor: int) -> None:
            if os.path.samefile(descriptor, self.root):
                events.append("directory")
            else:
                staged = self.staged_files()
                self.assertEqual(len(staged), 1)
                self.assertTrue(os.path.samefile(descriptor, staged[0]))
                self.assertEqual(staged[0].read_bytes(), b"replacement\n")
                events.append("file")
            fsync(descriptor)

        def publish(source: str, target: Path) -> None:
            self.assertEqual(self.staged_files(), [Path(source)])
            self.assertEqual(target, self.path)
            events.append("replace")
            replace(source, target)

        with mock.patch.object(os, "fsync", sync), mock.patch.object(os, "replace", publish):
            cloudflare_ranges._atomic_write(self.path, "replacement\n")

        self.assertEqual(events, ["file", "replace", "directory"])
        self.assertEqual(self.path.read_bytes(), b"replacement\n")

    def test_failed_replace_removes_the_staged_file(self) -> None:
        before = self.snapshot()
        with (
            mock.patch.object(os, "replace", side_effect=OSError("replace failed")) as replace,
            self.assertRaisesRegex(OSError, "replace failed"),
        ):
            cloudflare_ranges._atomic_write(self.path, "replacement\n")

        replace.assert_called_once()
        source, target = replace.call_args.args
        self.assertEqual(target, self.path)
        self.assertEqual(Path(source).parent, self.root)
        self.assertTrue(Path(source).name.startswith(f".{self.path.name}."))
        self.assertEqual(self.staged_files(), [])
        self.assertEqual(self.snapshot(), before)

    def test_file_sync_failure_preserves_the_original(self) -> None:
        before = self.snapshot()
        with (
            mock.patch.object(os, "fsync", side_effect=OSError("file sync failed")),
            self.assertRaisesRegex(OSError, "file sync failed"),
        ):
            cloudflare_ranges._atomic_write(self.path, "replacement\n")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_directory_sync_failure_is_not_silenced(self) -> None:
        with (
            mock.patch.object(os, "fsync", side_effect=[None, OSError("directory sync failed")]),
            self.assertRaisesRegex(OSError, "directory sync failed"),
        ):
            cloudflare_ranges._atomic_write(self.path, "replacement\n")
        self.assertEqual(self.path.read_bytes(), b"replacement\n")

    def test_removed_ranges_are_reported(self) -> None:
        self.path.write_text(HEADER + rules(MORE_IPV4, IPV6), encoding="utf-8")
        result = cloudflare_ranges.sync_ranges(self.path, upstream(IPV4), upstream(IPV6))
        self.assertTrue(result.changed)
        self.assertEqual((result.added_count, result.removed_count), (0, 1))
        self.assert_rules(IPV4, IPV6)

    def test_invalid_upstream_lists_fail_closed(self) -> None:
        valid = upstream(IPV4)
        for ipv4, message in (
            ("not-a-network", "invalid CIDR"),
            (IPV6[0], "expected IPv4, got IPv6"),
            (valid + IPV4[0] + "\n", "duplicate range"),
            ("8.0.0.0/8\n" + valid, "prefix is wider than /12"),
            ("0.0.0.0/24\n" + valid, "not globally routable"),
            ("1.0.0.0/16\n" + valid, "overlaps another range"),
            ("", "no ranges returned"),
        ):
            self.assert_rejected(ipv4, upstream(IPV6), message)
        self.assert_rejected(valid, IPV4[0], "expected IPv6, got IPv4")

    def test_negative_control_detects_a_disabled_cidr_family_guard(self) -> None:
        network = "2606:4700::/32"
        with self.assertRaisesRegex(ValueError, "expected IPv4, got IPv6"):
            cloudflare_ranges._parse_range_list(network + "\n", 4, "audit")
        mutated = load_mutated_module(SCRIPT, "if network.version != version:", "if False:")
        parsed = mutated._parse_range_list(network + "\n", 4, "audit")
        self.assertEqual(parsed, (ipaddress.ip_network(network),))

    def test_cloudflare_truncation_mutation_allows_unsafe_update(self) -> None:
        inputs = (upstream(IPV4[:9]), upstream(IPV6_ALL))
        self.assert_rejected(*inputs, "below minimum 10")
        mutated = load_mutated_module(SCRIPT, "if len(ipv4) < MIN_IPV4_RANGES:", "if False:")
        result = mutated.sync_ranges(self.path, *inputs)
        self.assertTrue(result.changed)
        self.assertEqual(result.ipv4_count, 9)
        self.assert_rules(IPV4[:9], IPV6_ALL)

    def test_truncated_but_valid_lists_fail_closed(self) -> None:
        for ipv4, ipv6, message in (
            (IPV4[:9], IPV6, "IPv4: 9 ranges is below minimum 10"),
            (IPV4[:9], IPV6_ALL, "IPv4: 9 ranges is below minimum 10"),
            (IPV4, IPV6[:4], "IPv6: 4 ranges is below minimum 5"),
            (MORE_IPV4, IPV6[:4], "IPv6: 4 ranges is below minimum 5"),
            (IPV4[:10], IPV6[:5] + IPV6_ALL[7:], "19 ranges is below minimum 20"),
        ):
            self.assert_rejected(upstream(ipv4), upstream(ipv6), message)

    def test_exact_family_and_total_minimums_are_allowed(self) -> None:
        for ipv4, ipv6 in ((IPV4[:10], IPV6_ALL[:10]), (IPV4[::-1], IPV6[:5])):
            with self.subTest(ipv4=len(ipv4), ipv6=len(ipv6)):
                result = cloudflare_ranges.sync_ranges(self.path, upstream(ipv4), upstream(ipv6))
                self.assertEqual(result.range_count, 20)
                self.assert_rules(ipv4, ipv6)

    def test_excessive_range_count_is_rejected(self) -> None:
        maximum = ipv4_ranges(128)
        result = cloudflare_ranges.sync_ranges(self.path, upstream(maximum), upstream(IPV6))
        self.assertEqual(result.ipv4_count, 128)
        self.assert_rules(maximum, IPV6)
        self.assert_rejected(upstream(ipv4_ranges(129)), upstream(IPV6), "more than 128 ranges")

    def test_unexpected_trailing_content_is_not_deleted(self) -> None:
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write("invalid\n")
        self.assert_rejected(upstream(IPV4), upstream(IPV6), "unexpected content after ranges")

    def test_cli_writes_action_outputs(self) -> None:
        output = self.root / "github-output"
        responses = {V4_URL: upstream(MORE_IPV4), V6_URL: upstream(IPV6)}
        args = [
            "sync",
            "--file", str(self.path),
            "--ipv4-url", V4_URL,
            "--ipv6-url", V6_URL,
            "--github-output", str(output),
        ]
        with mock.patch.object(cloudflare_ranges, "_fetch_text", side_effect=responses.__getitem__):
            self.assertEqual(cloudflare_ranges.main(args), 0)

        self.assertEqual(
            output.read_text(encoding="utf-8"),
            "changed=true\nrange_count=23\nipv4_count=16\nipv6_count=7\n"
            "added_count=1\nremoved_count=0\n",
        )
        self.assert_rules(MORE_IPV4, IPV6)

    def test_failed_fetch_leaves_the_file_untouched(self) -> None:
        before = self.snapshot()
        with (
            mock.patch.object(cloudflare_ranges, "_fetch_text", side_effect=OSError("offline")),
            redirect_stderr(io.StringIO()) as errors,
        ):
            status = cloudflare_ranges.main(["sync", "--file", str(self.path)])
        self.assertEqual(status, 1)
        self.assertEqual(errors.getvalue(), "cloudflare ranges: offline\n")
        self.assertEqual(self.snapshot(), before)

    def test_default_target_is_repo_relative_not_process_relative(self) -> None:
        with chdir(self.root):
            args = cloudflare_ranges._parser().parse_args(["sync"])
        self.assertEqual(args.file, REPO_ROOT / "config" / "cloudflare_ips.caddy")


class CloudflareFetchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.urlopen = self.enterContext(mock.patch.object(cloudflare_ranges, "urlopen"))
        self.sleep = self.enterContext(mock.patch.object(cloudflare_ranges.time, "sleep"))

    def test_transient_fetch_failures_are_retried(self) -> None:
        unavailable = HTTPError(V4_URL, 503, "unavailable", {}, io.BytesIO())
        self.urlopen.side_effect = [unavailable, io.BytesIO(IPV4[0].encode())]
        self.assertEqual(cloudflare_ranges._fetch_text(V4_URL), IPV4[0])
        self.assertTrue(unavailable.closed)
        self.assertEqual(self.urlopen.call_args_list, [mock.call(mock.ANY, timeout=30)] * 2)
        for call in self.urlopen.call_args_list:
            self.assertEqual(call.args[0].full_url, V4_URL)
        self.sleep.assert_called_once_with(2)

    def test_permanent_fetch_failures_are_not_retried(self) -> None:
        missing = HTTPError(V4_URL, 404, "missing", {}, io.BytesIO())
        self.urlopen.side_effect = missing
        with self.assertRaises(HTTPError) as error:
            cloudflare_ranges._fetch_text(V4_URL)
        self.assertIs(error.exception, missing)
        self.assertTrue(missing.closed)
        self.urlopen.assert_called_once()
        self.sleep.assert_not_called()

    def test_fetch_retries_are_bounded(self) -> None:
        self.urlopen.side_effect = OSError("offline")
        with self.assertRaisesRegex(OSError, "offline"):
            cloudflare_ranges._fetch_text(V4_URL)
        self.assertEqual(self.urlopen.call_count, 3)
        self.assertEqual(self.sleep.call_args_list, [mock.call(2), mock.call(4)])

    def test_fetch_response_size_limit(self) -> None:
        limit = 64 * 1024
        read = self.urlopen.return_value.__enter__.return_value.read
        read.side_effect = [b"x" * limit, b"x" * (limit + 1)]
        self.assertEqual(cloudflare_ranges._fetch_text(V4_URL), "x" * limit)
        with self.assertRaisesRegex(ValueError, f"response exceeds {limit} bytes"):
            cloudflare_ranges._fetch_text(V4_URL)
        self.assertEqual(read.call_args_list, [mock.call(limit + 1)] * 2)
        self.sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
