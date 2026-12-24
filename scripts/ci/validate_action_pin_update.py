#!/usr/bin/env python3
"""Validate a Dependabot PR contains only remote action pin updates on CI."""

import json
import os
from pathlib import Path
import re
import sys
from typing import Iterator, Sequence

ALLOWED_PATH = re.compile(r"\.github/workflows/[^/\\\x00-\x1f]+\.ya?ml")
USES_LINE = re.compile(
    r"[+-](?P<prefix> *(?:- +)?uses: +)"
    r"(?P<action>[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.-]+)+)"
    r"@(?P<sha>[0-9a-f]{40})\s+#\s+\S.*"
)
HUNK = re.compile(r"@@ -([1-9][0-9]{0,8}(?:,[1-9][0-9]{0,8})?) \+\1 @@(?: .*)?")
UNPAIRED = "Action pin removals and additions must be paired within each hunk"
MAX_PATCH_BYTES = 128 * 1024
MAX_REPORTED_ERRORS = 20


def _load_files() -> list[dict]:
    pages = json.load(sys.stdin)
    if not isinstance(pages, list) or not pages or not all(isinstance(page, list) and page for page in pages):
        raise ValueError("expected nonempty GitHub file pages")
    files = [item for page in pages for item in page]
    if not all(isinstance(item, dict) and isinstance(item.get("filename"), str) for item in files):
        raise ValueError("invalid file entry")
    if len({item["filename"] for item in files}) != len(files) or str(len(files)) != os.getenv("EXPECTED_FILES"):
        raise ValueError("duplicate or incomplete pull request file list")
    return files


def _patch_errors(patch: str, item: dict) -> Iterator[str]:
    pairs = end = 0
    for block in re.split(r"\n(?=@@ )", patch):
        header, _, body = block.partition("\n")
        match = HUNK.fullmatch(header)
        if not match:
            yield UNPAIRED
            return
        start, _, length = match[1].partition(",")
        size = int(length or "1")
        lines = body.removesuffix("\n").split("\n")
        if any(not line.startswith((" ", "+", "-")) for line in lines):
            yield "patch contains unexpected content"
            return
        # Keep context on both sides so a moved step cannot look like a pin replacement.
        before = [line for line in lines if not line.startswith("+")]
        after = [line for line in lines if not line.startswith("-")]
        if int(start) <= end or len(before) != size or len(after) != size or before == after:
            yield UNPAIRED
            return
        end = int(start) + size - 1
        for left, right in zip(before, after):
            if left == right:
                continue
            if not left.startswith("-") or not right.startswith("+"):
                yield UNPAIRED
                return
            pairs += 1
            old, new = USES_LINE.fullmatch(left), USES_LINE.fullmatch(right)
            if not old or not new or any({".", ".."}.intersection(pin["action"].split("/")) for pin in (old, new)):
                yield "only complete remote Action pin lines may change"
            elif old["prefix"] != new["prefix"] or old["action"] != new["action"]:
                yield "an update may not change indentation or Action identity"
            elif old["sha"] == new["sha"]:
                yield "Action pin did not change"

    counts = {"additions": pairs, "deletions": pairs, "changes": 2 * pairs}
    for field, actual in counts.items():
        if type(item.get(field)) is not int or item[field] != actual:
            yield f"patch does not match GitHub {field}"


def validate(files: Sequence[dict]) -> list[str]:
    errors: list[str] = []
    if not files:
        return ["pull request has no changed files"]

    for item in files:
        name = item.get("filename")
        if not isinstance(name, str) or not ALLOWED_PATH.fullmatch(name):
            errors.append("unexpected path in Action update")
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
        files = _load_files()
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
