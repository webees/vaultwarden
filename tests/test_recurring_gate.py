#!/usr/bin/env python3
"""Execute the mandatory recurring-class contract and mutation gate."""

from __future__ import annotations

import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from types import ModuleType
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs/recurring_issues.md"
RUNTIME = ROOT / "tests/runtime_smoke.py"
RESTIC = ROOT / "scripts/container/restic.sh"

RECURRING_GOAL_GATE_CLAUSES = (
    "Every new, resumed, review, optimization, scoring, release, and post-merge round",
    "ten-row evidence matrix",
    "positive, boundary, negative, and mutation-control tests",
    "Run the named mutation control",
    "repair the invariant in the same round",
    "Do not optimize, score, merge, deploy, or claim completion",
    "without creating per-round files",
)

CLASS_EVIDENCE = {
    "Bounded Diagnostics": ("scripts/container/restic.sh:trim_logs", "tests/runtime_smoke.py:check_post_backup_trim_failure"),
    "Outbound Network Bounds": ("scripts/ci/dependencies.sh:gh_api", "tests/test_repository_contracts.py:test_missing_timeout_fails_closed_and_mutation_control_catches_fallback"),
    "One Address Policy": ("scripts/container/entrypoint/config.sh:valid_dns_name", "tests/test_address_audit.py:test_negative_control_detects_a_disabled_numeric_host_guard"),
    "Restore Isolation": ("scripts/container/restic.sh:restore_test", "tests/runtime_smoke.py:check_snapshot_argument_boundaries"),
    "State And Process Supervision": ("scripts/container/restic.sh:repository_access", "tests/test_recurring_gate.py:test_repository_access_recovers_only_from_explicit_lock"),
    "Runtime Harness Lifecycle": ("tests/runtime_smoke.py:expect_shell", "tests/test_recurring_gate.py:test_runtime_lifecycle_mutation_accepts_missing_pass_marker"),
    "Cloudflare Ranges": ("scripts/ci/cloudflare_ranges.py:sync_ranges", "tests/test_cloudflare_ranges.py:test_cloudflare_truncation_mutation_allows_unsafe_update"),
    "Privacy And Public History": ("tests/test_recurring_gate.py:scan_for_sensitive_data", "tests/test_recurring_gate.py:test_privacy_mutation_detects_planted_identifier"),
    "Script Boundary": ("tests/test_repository_contracts.py:script_boundary_errors", "tests/test_repository_contracts.py:test_script_boundary_mutation_detects_ci_copy"),
    "Simplification Rule": ("tests/test_recurring_gate.py:assert_recurrence_contract", "tests/test_recurring_gate.py:test_contract_mutation_removes_authoritative_field"),
}

SENSITIVE_PATTERNS = (
    ("legacy application prefix", re.compile("xv" + "x-")),
    ("provider token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}")),
    ("bot token", re.compile(r"(?<![0-9])[0-9]{8,10}:AA[A-Za-z0-9_-]{30,}")),
    ("storage identifier", re.compile(r"\b[a-f0-9]{20,}(?:\.[a-z0-9-]+)?\.r2\.cloudflarestorage\.com\b", re.I)),
    ("deployment token", re.compile(r"\bFlyV1 [A-Za-z0-9_+/=.-]{32,}")),
    ("access key ID", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("private key", re.compile(r"-----BEGIN (?:(?:RSA|EC|DSA|OPENSSH|ENCRYPTED) )?PRIVATE KEY-----")),
)


def sections(text: str) -> dict[str, str]:
    parts = re.split(r"^## (.+)$", text, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2]))


def assert_recurrence_contract(case: unittest.TestCase, text: str) -> None:
    found = sections(text)
    required = {"Target-Mode Prompt", "Every-Round Goal Gate"}
    case.assertEqual(found.keys(), required | CLASS_EVIDENCE.keys())
    prompt_and_gate = found["Target-Mode Prompt"] + found["Every-Round Goal Gate"]
    for clause in RECURRING_GOAL_GATE_CLAUSES:
        case.assertIn(clause, prompt_and_gate)

    for title, (authority, mutation) in CLASS_EVIDENCE.items():
        body = found[title]
        for field in ("History:", "Final decision:", "Authority:", "Mutation control:", "Regression gate:"):
            case.assertIn(field, body, f"{title} is missing {field}")
        case.assertIn(authority, body, f"{title} names the wrong authority")
        case.assertIn(mutation, body, f"{title} names the wrong mutation control")


def extract_shell_function(source: str, name: str) -> str:
    start = source.index(f"{name}() {{")
    end = source.index("\n}\n", start) + 3
    return source[start:end]


def load_mutated_module(path: Path, old: str, new: str) -> ModuleType:
    source = path.read_text(encoding="utf-8")
    if source.count(old) != 1:
        raise AssertionError(f"expected one mutation target in {path.name}")
    module = ModuleType(f"{path.stem}_mutated")
    module.__file__ = str(path)
    with mock.patch.dict(sys.modules, {module.__name__: module}):
        exec(compile(source.replace(old, new), str(path), "exec"), vars(module))
    return module


def scan_for_sensitive_data(text: str) -> list[str]:
    return [label for label, pattern in SENSITIVE_PATTERNS if pattern.search(text)]


class RecurringContractTest(unittest.TestCase):
    def test_registry_references_existing_evidence(self) -> None:
        for references in CLASS_EVIDENCE.values():
            for reference in references:
                path, symbol = reference.split(":", 1)
                source = (ROOT / path).read_text(encoding="utf-8")
                self.assertRegex(source, rf"\b{re.escape(symbol)}\s*\(", reference)

    def test_contract_mutation_removes_authoritative_field(self) -> None:
        text = DOC.read_text(encoding="utf-8")
        assert_recurrence_contract(self, text)
        for field, replacement in (("Mutation control:", "Check:"), ("Cloudflare Ranges", "Ranges")):
            with self.assertRaises(AssertionError):
                assert_recurrence_contract(self, text.replace(field, replacement, 1))


class RecurringMutationTest(unittest.TestCase):
    def test_repository_access_recovers_only_from_explicit_lock(self) -> None:
        source = RESTIC.read_text(encoding="utf-8")
        function = extract_shell_function(source, "repository_access")
        harness = r'''set -uo pipefail
QUICK_TIMEOUT=5; MAX_LOG_BYTES=4096
log() { printf '%s\n' "$1"; }
timed() { shift; "$@"; }
run() { local label="$1"; shift 2; "$@"; local rc=$?; [ "$rc" -eq 0 ] || exit "$rc"; }
restic() {
    local calls; printf '%s\n' "$*" >>"$TRACE"
    case "$*" in "cat config")
            calls="$(grep -c '^cat config$' "$TRACE" || :)"
            case "$MODE:$calls" in
                uninitialized_init:1|uninitialized_read:1) return 10 ;;
                lock_once:2|lock_code:2|unlock_failure:2) return 0 ;;
                lock_code:1) return 11 ;;
                denied:1) echo "repository is already locked" >&2; return 12 ;;
                lock_persist:*|lock_once:1|unlock_failure:1) echo "repository is already locked" >&2; return 1 ;;
                *) echo "network unavailable" >&2; return 1 ;;
            esac ;;
        unlock) [ "$MODE" != unlock_failure ] || return 7 ;;
        init) return 0 ;;
    esac
}
''' + function + '\nrepository_access "$ALLOW_INIT"'
        cases = (
            ("lock_once", "", 0, ("cat config", "unlock", "cat config")),
            ("lock_code", "", 0, ("cat config", "unlock", "cat config")),
            ("denied", "", 2, ("cat config",)),
            ("repository_error", "", 2, ("cat config",)),
            ("unlock_failure", "", 7, ("cat config", "unlock")),
            ("lock_persist", "", 1, ("cat config", "unlock", "cat config")),
            ("uninitialized_init", "true", 0, ("cat config", "init")),
            ("uninitialized_read", "false", 2, ("cat config",)),
        )
        for mode, allow_init, expected, calls in cases:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix="recurring-lock-", dir="/tmp") as temporary:
                trace = Path(temporary) / "calls"
                result = subprocess.run(["/bin/bash", "-c", harness], env={**os.environ, "MODE": mode, "ALLOW_INIT": allow_init, "TRACE": str(trace)},
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(tuple(trace.read_text(encoding="utf-8").splitlines()), calls)

    def test_state_write_mutation_allows_previous_marker_loss(self) -> None:
        function = extract_shell_function(RESTIC.read_text(encoding="utf-8"), "write_status")
        guarded = '    if ! [ -d "$STATUS_FILE" ] && printf \'%s\' "$body" > "$tmp" && mv "$tmp" "$STATUS_FILE"; then'
        unguarded = '    if printf \'%s\' "$body" > "$STATUS_FILE"; then'
        self.assertIn(guarded, function)

        with tempfile.TemporaryDirectory(prefix="recurring-state-", dir="/tmp") as temporary:
            root = Path(temporary)
            binary = root / "bin"
            binary.mkdir()
            (binary / "mv").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            (binary / "mv").chmod(0o755)
            status = root / "status"
            previous = "state=unknown\nupdated_at=0\nlast_success=0\nmessage=previous\n"
            env = os.environ | {"PATH": f"{binary}:{os.environ['PATH']}"}
            for label, body, expected_status in (("guarded", function, 1), ("mutated", function.replace(guarded, unguarded, 1), 0)):
                status.write_text(previous, encoding="utf-8")
                command = f'{body}\nSTATUS_FILE="$1"\nLAST_SUCCESS=0\nwrite_status ok test'
                result = subprocess.run(["/bin/bash", "-c", command, "state-write", str(status)],
                                        env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, expected_status, f"{label}: {result.stderr}")
                if label == "guarded":
                    self.assertEqual(status.read_text(encoding="utf-8"), previous)
                else:
                    self.assertIn("state=ok", status.read_text(encoding="utf-8"))

    def test_runtime_lifecycle_mutation_accepts_missing_pass_marker(self) -> None:
        mutated = load_mutated_module(RUNTIME, "            and passed_match\n", "            and True\n")
        mutated.suite = mock.Mock()
        mutated.docker = mock.Mock(return_value=subprocess.CompletedProcess(
            [], 0, "__runtime_smoke_started__\n__runtime_smoke_ended__=0\n", ""))
        with mock.patch("sys.stderr", io.StringIO()):
            mutated.expect_shell("image", "true", "accepted", "rejected")
        mutated.suite.ok.assert_called_once_with("accepted")
        mutated.suite.bad.assert_not_called()

    def test_privacy_mutation_detects_planted_identifier(self) -> None:
        suffix = ".r2.cloudflarestorage.com"
        host = "a" * 32 + suffix
        safe = ("sample FlyV1 <token> PUBLIC KEY", "FlyV1 " + "z" * 31, "AKIA" + "0" * 15, "ASIA" + "A" * 17,
                "Z" * 50 + "AKIA" + "Z" * 66, "a" * 19 + suffix, "<account>" + suffix, host + "pany")
        self.assertEqual(scan_for_sensitive_data("\n".join(safe)), [])
        samples = {
            "legacy application prefix": ["xv" + "x-leak"],
            "deployment token": ["FlyV1 " + "z" * 32],
            "access key ID": ["AKIA" + "0" * 16, "ASIA" + "A" * 16],
            "private key": ["-----BEGIN " + kind + "PRIVATE KEY-----" for kind in ("OPENSSH ", "")],
            "storage identifier": ["s3://" + "a" * 20 + suffix, host, "https://" + host.upper(), "a" * 32 + ".eu" + suffix],
        }
        for label, cases in samples.items():
            for sample in cases:
                self.assertEqual(scan_for_sensitive_data(sample), [label])

    def assert_clean_history(self, root: Path) -> None:
        shallow = subprocess.check_output(["git", "rev-parse", "--is-shallow-repository"], cwd=root, timeout=10)
        self.assertEqual(shallow.strip(), b"false", "history checks require a full clone")
        command = ["git", "log", "--all", "--root", "--format=%B", "-p", "--diff-merges=first-parent",
                   "--text", "--no-color", "--no-ext-diff", "--no-textconv"]
        with tempfile.TemporaryFile(dir="/tmp") as patch:
            subprocess.run(command, cwd=root, stdout=patch, check=True, timeout=60)
            self.assertLessEqual(patch.tell(), 32 << 20, "review history size before scanning")
            patch.seek(0)
            history = patch.read().decode(errors="replace")
        self.assertTrue(history.strip())
        self.assertEqual(scan_for_sensitive_data(history), [])

    def test_reachable_history_is_clean(self) -> None:
        self.assert_clean_history(ROOT)

    def test_removed_binary_in_merge_is_detected(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        self.enterContext(mock.patch.dict(os.environ, PATH=os.environ["PATH"], HOME=str(root), clear=True))

        def git(*args, data=b""):
            command = ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture", *args]
            return subprocess.check_output(command, cwd=root, input=data, timeout=10).strip()

        git("init", "--bare", "--quiet", ".")
        empty = git("mktree")
        left, right, clean = (git("commit-tree", empty, "-m", side) for side in ("left", "right", "clean"))
        blob = git("hash-object", "-w", "--stdin", data=b"\0xv" + b"x-sample")
        tree = git("mktree", data=b"100644 blob " + blob + b"\timage.png\n")
        merge = git("commit-tree", tree, "-p", left, "-p", right, "-m", "merge")
        git("update-ref", "HEAD", git("commit-tree", empty, "-p", merge, "-p", clean, "-m", "remove"))
        with self.assertRaisesRegex(AssertionError, "legacy application prefix"):
            self.assert_clean_history(root)


if __name__ == "__main__":
    unittest.main()
