#!/usr/bin/env python3
"""Tests for the write-capable Dependabot auto-merge gate."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/ci/validate_action_pin_update.py"
with mock.patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]):
    import validate_action_pin_update as validator

WORKFLOW = ".github/workflows/validate.yml"
CLEANUP = ".github/workflows/ghcr_cleanup.yml"
ACTION = "actions/checkout"
OLD = "a" * 40
NEW = "b" * 40
HUNK = "@@ -10,1 +10,1 @@"
REMOVED = f"-      - uses: {ACTION}@{OLD} # v4"
ADDED = f"+      - uses: {ACTION}@{NEW} # v5"
PIN_PATCH = f"{HUNK}\n{REMOVED}\n{ADDED}"
INVALID_PIN = "only complete remote Action pin lines may change"
CHANGED_ACTION = "an update may not change indentation or Action identity"


def file_entry(name: str = WORKFLOW, **fields: object) -> dict[str, object]:
    return {"filename": name, "status": "modified", "patch": PIN_PATCH, **fields}


class ActionPinUpdateTest(unittest.TestCase):
    def assert_rejected(self, patch: str, reason: str) -> None:
        errors = validator.validate([file_entry(patch=patch)])
        self.assertIn(f"{WORKFLOW}: {reason}", errors)

    def test_accepts_same_action_sha_and_comment_update(self) -> None:
        nested = PIN_PATCH.replace(ACTION, "owner/repo/.github/actions/build")
        self.assertEqual(validator.validate([file_entry(), file_entry(CLEANUP, patch=nested)]), [])

    def test_patch_matches_each_supplied_github_count(self) -> None:
        counts = {"additions": 1, "deletions": 1, "changes": 2}
        both = PIN_PATCH + "\n" + PIN_PATCH.replace("10,1", "20,1")
        full = file_entry(patch=both, additions=2, deletions=2, changes=4)
        self.assertEqual(validator.validate([full, file_entry(CLEANUP, **counts)]), [])
        errors = validator.validate([{**full, "patch": PIN_PATCH}])
        self.assertEqual(errors, [f"{WORKFLOW}: patch does not match GitHub {key}" for key in counts])
        for field, expected in counts.items():
            self.assertEqual(validator.validate([file_entry(**{field: expected})]), [])
            for value in (expected + 1, 0, True, float(expected), str(expected), None):
                with self.subTest(field=field, value=value):
                    errors = validator.validate([file_entry(**{field: value})])
                    self.assertEqual(errors, [f"{WORKFLOW}: patch does not match GitHub {field}"])

    def test_only_dependency_updates_validates_the_trusted_base_before_merge(self) -> None:
        workflows = ROOT / ".github/workflows"
        targets = [
            path.name
            for path in workflows.iterdir()
            if path.suffix in (".yml", ".yaml")
            and "pull_request_target:" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(targets, ["dependency_updates.yml"])
        workflow = (workflows / targets[0]).read_text(encoding="utf-8")
        job = workflow.partition("\n  dependabot_automerge:\n")[2]
        job = re.split(r"\n  [\w-]+:", job, maxsplit=1)[0]
        commands = "\n".join(line for line in job.splitlines() if not line.lstrip().startswith("#"))
        base = commands.find("ref: ${{ github.event.pull_request.base.sha }}")
        validate = commands.find("python3 scripts/ci/validate_action_pin_update.py")
        merge = commands.find("gh pr merge ")
        self.assertGreaterEqual(base, 0, "missing trusted base ref")
        self.assertGreater(validate, base, "missing pin validation after fetching the base")
        self.assertGreater(merge, validate, "missing merge after pin validation")

    def test_rejects_any_non_pin_change(self) -> None:
        patch = PIN_PATCH.replace("10,1", "10,2") + "\n-      run: echo unsafe\n+      run: echo changed"
        self.assert_rejected(patch, INVALID_PIN)

    def test_rejects_action_identity_or_indentation_change(self) -> None:
        changes = {
            "indentation only": ADDED.replace("+ ", "+   "),
            "Action only": ADDED.replace("actions/", "evil/"),
            "step marker only": ADDED.replace("- uses:", "  uses:"),
            "Action and step marker": f"+        uses: evil/checkout@{NEW} # v5",
        }
        for change, added in changes.items():
            with self.subTest(change=change):
                self.assert_rejected(f"{HUNK}\n{REMOVED}\n{added}", CHANGED_ACTION)

    def test_rejects_short_sha_and_missing_comment(self) -> None:
        for added in (ADDED.replace(NEW, "abcdef"), ADDED.removesuffix(" # v5")):
            with self.subTest(added=added):
                self.assert_rejected(f"{HUNK}\n{REMOVED}\n{added}", INVALID_PIN)

    def test_rejects_non_remote_action_paths(self) -> None:
        local = "./.github/actions/local"
        sha_only = PIN_PATCH.replace("# v5", "# v4")
        for action in (
            "ownerless", local, "../local", "/local/action", r".\local", "owner//build",
            "owner/.", "owner/repo/..", "owner/../build", "owner/repo/./build",
        ):
            with self.subTest(action=action):
                self.assert_rejected(sha_only.replace(ACTION, action), INVALID_PIN)
        self.assert_rejected(f"{HUNK}\n{REMOVED}\n{ADDED.replace(ACTION, local)}", INVALID_PIN)

    def test_rejects_incomplete_pairs_and_same_sha(self) -> None:
        for version in ("v4", "v5"):
            with self.subTest(version=version):
                same = f"{HUNK}\n{REMOVED}\n+      - uses: {ACTION}@{OLD} # {version}"
                self.assert_rejected(same, "Action pin did not change")

        moved = f"@@ -10,1 +10,0 @@\n{REMOVED}\n@@ -20,0 +20,1 @@\n{ADDED}"
        unpaired = "Action pin removals and additions must be paired within each hunk"
        for patch in (f"{HUNK}\n{ADDED}", f"{HUNK}\n{REMOVED}", moved):
            with self.subTest(patch=patch):
                self.assert_rejected(patch, unpaired)

    def test_rejects_unapproved_paths_and_non_modified_files(self) -> None:
        for name in (
            ".github/dependabot.yml", "scripts/run.sh", r".github/workflows/..\bad.yml",
            ".github/actions/local/action.yml", ".github/workflows/sub/action.yml", ".github/workflows/../action.yml",
        ):
            with self.subTest(name=name):
                self.assertEqual(validator.validate([file_entry(name)]), [f"unexpected path: {name!r}"])
        for status in ("added", "removed"):
            with self.subTest(status=status):
                errors = validator.validate([file_entry(status=status)])
                self.assertEqual(errors, [f"{WORKFLOW}: only modified files are allowed"])

    def test_rejects_missing_files_or_patch(self) -> None:
        self.assertEqual(validator.validate([]), ["pull request has no changed files"])
        missing = {"filename": WORKFLOW, "status": "modified"}
        expected = [f"{WORKFLOW}: GitHub did not return a reviewable patch"]
        for entry in (missing, file_entry(patch="")):
            with self.subTest(entry=entry):
                self.assertEqual(validator.validate([entry]), expected)

    def test_patch_limit_counts_utf8_bytes(self) -> None:
        limit = 128 * 1024
        patch = f"@@ -10,2 +10,2 @@\n{REMOVED}\n{ADDED}\n # caf\u00e9 "
        at_limit = patch + "x" * (limit - len(patch.encode("utf-8")))
        self.assertEqual(validator.validate([file_entry(patch=at_limit)]), [])
        self.assertEqual(
            validator.validate([file_entry(patch=at_limit + "x")]),
            [f"{WORKFLOW}: patch exceeds {limit} bytes"],
        )

    def test_cli_accepts_paginated_api_output_and_rejects_invalid_json(self) -> None:
        def run(payload: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-B", str(SCRIPT)], input=payload, text=True, capture_output=True, timeout=10
            )

        pages = [[file_entry()], [file_entry(CLEANUP)]]
        for count in (1, 2):
            with self.subTest(pages=count):
                valid = run(json.dumps(pages[:count]))
                self.assertEqual(valid.returncode, 0, valid.stderr)
                self.assertEqual(valid.stdout, f"validated {count} Action pin update file(s)\n")
                self.assertEqual(valid.stderr, "")

        rejected = run(json.dumps([[file_entry()], [file_entry("scripts/run.sh")]]))
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(rejected.stdout, "")
        self.assertEqual(rejected.stderr, "action pin update: unexpected path: 'scripts/run.sh'\n")

        invalid = run("not-json")
        self.assertEqual(invalid.returncode, 1)
        self.assertEqual(invalid.stdout, "")
        self.assertIn("action pin update: Expecting value", invalid.stderr)


if __name__ == "__main__":
    unittest.main()
