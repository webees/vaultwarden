#!/usr/bin/env python3
"""Validate a Dependabot PR contains only remote action pin updates on CI."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
from typing import Any, Iterator, Sequence

FILENAME = r"[^/\\\x00-\x1f]+"
ALLOWED_PATH = re.compile(
    rf"\.github/(?:workflows/{FILENAME}|actions/(?!\.\.?/){FILENAME}/action)\.ya?ml"
)
USES_LINE = re.compile(
    r"[+-](?P<indent>\s*(?:-\s+)?)uses:\s*"
    r"(?P<action>[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.-]+)+)"
    r"@(?P<sha>[0-9a-f]{40})\s+#\s+\S.*"
)
MAX_PATCH_BYTES = 128 * 1024
MAX_REPORTED_ERRORS = 20


def _load_files(stream: Any) -> list[dict[str, Any]]:
    payload = json.load(stream)
    if not isinstance(payload, list):
        raise ValueError("GitHub API output must be a JSON array")
    if all(isinstance(page, list) for page in payload):
        payload = [item for page in payload for item in page]
    if not payload or not all(isinstance(item, dict) for item in payload):
        raise ValueError("pull request must contain at least one file entry")
    return payload


def _patch_errors(patch: str, item: dict[str, Any]) -> Iterator[str]:
    hunks: list[dict[str, list[re.Match[str]]]] = []
    counts = {"additions": 0, "deletions": 0}
    for line in patch.splitlines():
        if line.startswith("@@"):
            hunks.append({"-": [], "+": []})
            continue
        if line.startswith((" ", "\\")):
            continue
        if not line.startswith(("+", "-")):
            yield "patch contains unexpected content"
            continue
        counts["additions" if line[0] == "+" else "deletions"] += 1
        if not hunks:
            yield "changed line is outside a diff hunk"
            continue
        pin = USES_LINE.fullmatch(line)
        if not pin or {".", ".."}.intersection(pin["action"].split("/")):
            yield "only complete remote Action pin lines may change"
            continue
        hunks[-1][line[0]].append(pin)

    counts["changes"] = counts["additions"] + counts["deletions"]
    for field, actual in counts.items():
        if field in item and (type(item[field]) is not int or item[field] != actual):
            yield f"patch does not match GitHub {field}"

    if not hunks:
        yield "patch has no diff hunks"
    for hunk in hunks:
        removed, added = hunk["-"], hunk["+"]
        if not removed or len(removed) != len(added):
            yield "Action pin removals and additions must be paired within each hunk"
            continue
        for old, new in zip(removed, added):
            if old["indent"] != new["indent"] or old["action"] != new["action"]:
                yield "an update may not change indentation or Action identity"
            if old["sha"] == new["sha"]:
                yield "Action pin did not change"


def validate(files: Sequence[dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    if not files:
        return ["pull request has no changed files"]

    for item in files:
        name = item.get("filename")
        if not isinstance(name, str) or not ALLOWED_PATH.fullmatch(name):
            errors.append(f"unexpected path: {name!r}")
            continue
        if item.get("status") != "modified":
            errors.append(f"{name}: only modified files are allowed")
            continue
        patch = item.get("patch")
        if not isinstance(patch, str) or not patch:
            errors.append(f"{name}: GitHub did not return a reviewable patch")
            continue
        if len(patch.encode("utf-8")) > MAX_PATCH_BYTES:
            errors.append(f"{name}: patch exceeds {MAX_PATCH_BYTES} bytes")
            continue

        errors.extend(f"{name}: {error}" for error in _patch_errors(patch, item))

    return errors


def main(argv: Sequence[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args:
        print(f"usage: {Path(sys.argv[0]).name} < pages.json", file=sys.stderr)
        return 2
    try:
        files = _load_files(sys.stdin)
        errors = validate(files)
    except (OSError, ValueError) as exc:
        print(f"action pin update: {exc}", file=sys.stderr)
        return 1
    if errors:
        for error in errors[:MAX_REPORTED_ERRORS]:
            print(f"action pin update: {error}", file=sys.stderr)
        remaining = len(errors) - MAX_REPORTED_ERRORS
        if remaining > 0:
            print(f"action pin update: {remaining} additional error(s) omitted", file=sys.stderr)
        return 1
    print(f"validated {len(files)} Action pin update file(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
