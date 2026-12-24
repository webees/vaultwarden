#!/usr/bin/env python3
"""Tests for the write-capable Dependabot auto-merge gate."""

from __future__ import annotations

import json
import os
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
    return {"filename": name, "status": "modified", "patch": PIN_PATCH, "additions": 1, "deletions": 1, "changes": 2, **fields}


class ActionPinUpdateTest(unittest.TestCase):
    def assert_rejected(self, patch: str, reason: str) -> None:
        errors = validator.validate([file_entry(patch=patch)])
        self.assertIn(f"{WORKFLOW}: {reason}", errors)

    def test_accepts_same_action_sha_and_comment_update(self) -> None:
        nested = PIN_PATCH.replace(ACTION, "owner/repo/.github/actions/build")
        self.assertEqual(validator.validate([file_entry(), file_entry(CLEANUP, patch=nested)]), [])

    def test_requires_matching_github_counts(self) -> None:
        counts = {"additions": 1, "deletions": 1, "changes": 2}
        both = PIN_PATCH + "\n" + PIN_PATCH.replace("10,1", "20,1")
        full = file_entry(patch=both, additions=2, deletions=2, changes=4)
        adjacent = f"@@ -1,3 +1,3 @@\n jobs:\n{REMOVED}\n{REMOVED}\n{ADDED}\n{ADDED}"
        self.assertEqual(validator.validate([{**full, "patch": adjacent + "\n"}]), [])
        self.assertEqual(validator.validate([full, file_entry(CLEANUP, **counts)]), [])
        errors = validator.validate([{**full, "patch": PIN_PATCH}])
        self.assertEqual(errors, [f"{WORKFLOW}: patch does not match GitHub {key}" for key in counts])
        for field, expected in counts.items():
            missing = file_entry()
            del missing[field]
            self.assertEqual(validator.validate([missing]), [f"{WORKFLOW}: patch does not match GitHub {field}"])
            for value in (expected + 1, 0, True, float(expected), str(expected), None):
                with self.subTest(field=field, value=value):
                    errors = validator.validate([file_entry(**{field: value})])
                    self.assertEqual(errors, [f"{WORKFLOW}: patch does not match GitHub {field}"])

    def test_only_dependency_updates_validates_the_trusted_base_before_merge(self) -> None:
        workflows = ROOT / ".github/workflows"
        targets = [p.name for p in workflows.iterdir() if p.suffix in (".yml", ".yaml")
                   and "pull_request_target:" in p.read_text(encoding="utf-8")]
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
        step = commands.split("Validate the Action pin update")[1].split("run: |", 1)[1].split("\n      - name:")[0]
        stub = 'timeout() { if [[ $4 == --paginate ]]; then echo "$FILES"; else echo "$PR"; fi; }\n'
        pr = dict(state="open", draft=False, user={"login": "dependabot[bot]"}, changed_files=1,
                  base=dict(ref="main", sha=OLD), head=dict(sha=NEW))
        env = dict(os.environ, BASE_SHA=OLD, HEAD_SHA=NEW, REPOSITORY="org/repo", PR_NUMBER="1", FILES=json.dumps([[file_entry()]]))
        for change in ({}, dict(head=dict(sha=OLD)), dict(base=dict(ref="main", sha=NEW)), dict(state="closed"),
                       dict(changed_files=2), dict(changed_files=None), dict(draft=True), dict(user={})):
            result = subprocess.run(["bash", "-c", stub + step], cwd=ROOT, text=True, capture_output=True,
                                    env=dict(env, PR=json.dumps(pr | change)), timeout=10)
            self.assertEqual(result.returncode == 0, not change, (change, result.stderr))

    def test_rejects_any_non_pin_change(self) -> None:
        patch = PIN_PATCH.replace("10,1", "10,2") + "\n-      run: echo unsafe\n+      run: echo changed"
        self.assert_rejected(patch, INVALID_PIN)

    def test_rejects_action_identity_or_indentation_change(self) -> None:
        for added in (ADDED.replace("+ ", "+   "), ADDED.replace("actions/", "other/"),
                      ADDED.replace("uses: ", "uses:  "),
                      ADDED.replace("- uses:", "  uses:"), f"+        uses: other/repo@{NEW} # v5"):
            self.assert_rejected(f"{HUNK}\n{REMOVED}\n{added}", CHANGED_ACTION)

    def test_rejects_short_sha_and_missing_comment(self) -> None:
        for added in (ADDED.replace(NEW, "abcdef"), ADDED.removesuffix(" # v5"), ADDED.replace("uses: ", "uses:")):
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
            same = f"{HUNK}\n{REMOVED}\n+      - uses: {ACTION}@{OLD} # {version}"
            self.assert_rejected(same, "Action pin did not change")
        moved = f"@@ -10,1 +10,0 @@\n{REMOVED}\n@@ -20,0 +20,1 @@\n{ADDED}"
        separated = f"@@ -10,2 +10,2 @@\n{REMOVED}\n         with:\n{ADDED}"
        for patch in (f"{HUNK}\n{ADDED}", f"{HUNK}\n{REMOVED}", moved, separated, PIN_PATCH.replace("10,1", "10,2"),
                      PIN_PATCH.replace("+10", "+11"), PIN_PATCH.replace(HUNK, "@@ broken @@")):
            self.assert_rejected(patch, "Action pin removals and additions must be paired within each hunk")

    def test_rejects_unapproved_paths_and_non_modified_files(self) -> None:
        for name in (
            ".github/dependabot.yml", "scripts/run.sh", r".github/workflows/..\bad.yml",
            ".github/actions/local/action.yml", ".github/workflows/sub/action.yml", ".github/workflows/../action.yml",
        ):
            with self.subTest(name=name):
                self.assertEqual(validator.validate([file_entry(name)]), ["unexpected path in Action update"])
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
        def run(payload, count):
            return subprocess.run([sys.executable, "-IB", str(SCRIPT)], input=payload, text=True, capture_output=True,
                                  env={**os.environ, "EXPECTED_FILES": str(count)}, timeout=10)

        pages = [[file_entry()], [file_entry(CLEANUP)]]
        for count in (1, 2):
            valid = run(json.dumps(pages[:count]), count)
            self.assertEqual((valid.returncode, valid.stdout, valid.stderr), (0, f"validated {count} Action pin update file(s)\n", ""))
        for data, count in ((pages, 1), (pages[:1], 2), (pages[:1] * 2, 2), ([[], *pages], 2), (pages, ""), (pages, 0)):
            result = run(json.dumps(data), count)
            self.assertEqual((result.returncode, result.stdout), (1, ""))
        rejected = run(json.dumps([[file_entry()], [file_entry("scripts/run.sh")]]), 2)
        self.assertEqual((rejected.returncode, rejected.stdout), (1, ""))
        self.assertIn("unexpected path", rejected.stderr)
        self.assertNotIn("scripts/run.sh", rejected.stderr)
        invalid = run("not-json", 1)
        self.assertEqual((invalid.returncode, invalid.stdout), (1, ""))
        self.assertIn("action pin update: Expecting value", invalid.stderr)


if __name__ == "__main__":
    unittest.main()
