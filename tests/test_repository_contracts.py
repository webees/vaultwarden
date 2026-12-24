#!/usr/bin/env python3
"""Exercise repository-level contracts without network or production access."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import tracemalloc
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

if __package__:
    from . import performance, runtime_smoke
    from .test_fly_operation import IMAGE, RELEASE, STATUS
    from .test_recurring_gate import scan_for_sensitive_data
else:
    import performance, runtime_smoke
    from test_fly_operation import IMAGE, RELEASE, STATUS
    from test_recurring_gate import scan_for_sensitive_data


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = {p.stem: p.read_text(encoding="utf-8") for p in (ROOT / ".github/workflows").glob("*.yml")}
BUILD, UPDATES, CLEANUP = (WORKFLOWS[name] for name in ("build_and_deploy", "dependency_updates", "ghcr_cleanup"))
DIGEST = "sha256:" + "a" * 64


def run(*args: str, cwd: Path = ROOT, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=30)


def write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def linux_manifest(index: str, amd64: str) -> dict:
    images = (("amd64", amd64), ("arm64", "sha256:" + "c" * 64))
    rows = [{"platform": {"os": "linux", "architecture": arch}, "digest": digest} for arch, digest in images]
    return {"digest": index, "manifests": rows}


def tracked_files() -> list[Path]:
    paths = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT, timeout=10)
    return [ROOT / os.fsdecode(name) for name in paths.split(b"\0") if name]


def unbounded_gh_commands(workflow: str) -> list[str]:
    return [f"line {n}: {line.strip()}" for n, line in enumerate(workflow.splitlines(), 1)
            if re.search(r"\bgh\s+(?:api|pr|workflow)\b", line) and not re.search(r"\btimeout\s+[0-9]+\s+gh\s+", line)]


def script_boundary_errors(dockerfile: str, dockerignore: str) -> list[str]:
    sources = set(re.findall(r"scripts/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", dockerfile))
    errors = ["Dockerfile copies CI-only scripts into the image"] if any(path.startswith("scripts/ci/") for path in sources) else []
    return errors + ([] if "scripts/ci" in dockerignore.splitlines() else [".dockerignore does not exclude scripts/ci"])

def workflow_step_script(workflow: str, name: str) -> str:
    block = workflow.split(f"      - name: {name}\n", 1)[1]
    body = block.split("        run: |\n", 1)[1]
    return textwrap.dedent(re.split(r"\n\n(?=  [A-Za-z0-9_-]+:|      #|      - name:)", body, maxsplit=1)[0])

class DependencyResolverTest(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.repo / "scripts" / "ci").mkdir(parents=True)
        shutil.copy2(ROOT / "scripts/ci/dependencies.sh", self.repo / "scripts/ci/dependencies.sh")
        (self.repo / "Dockerfile").write_text(
            f"ARG VAULTWARDEN_VERSION=1.0.0\nARG VAULTWARDEN_DIGEST={DIGEST}\n"
            f"ARG SUPERCRONIC_VERSION=v1.0.0\nARG SUPERCRONIC_SHA256_amd64={'b' * 64}\n"
            f"ARG SUPERCRONIC_SHA256_arm64={'c' * 64}\n", encoding="utf-8",
        )
        self.bin = self.repo / "bin"
        self.bin.mkdir()
        self.output = self.repo / "output"
        self.env = os.environ | {"PATH": f"{self.bin}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(self.output),
                                 "GITHUB_EVENT_NAME": "schedule", "REGISTRY": "registry.invalid", "IMAGE_NAME": "test"}
        self.output.write_text("", encoding="utf-8")

    def _git(self, *args: str) -> None:
        run("git", *args, cwd=self.repo, env=self.env).check_returncode()

    def _deps(self, *args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
        result = run("scripts/ci/dependencies.sh", *args, cwd=self.repo, env=self.env)
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def test_compare_apply_and_rejection_are_atomic(self) -> None:
        self._git("init", "-q")
        self._git("add", ".")
        result = self._deps("compare", "VAULTWARDEN_VERSION=1.0.0", "SUPERCRONIC_VERSION=v2.0.0", check=True)
        self.assertEqual(result.stdout.splitlines(), ["ok   VAULTWARDEN_VERSION", "diff SUPERCRONIC_VERSION: v1.0.0 -> v2.0.0"])
        self.assertEqual(self.output.read_text(), "changed=true\n")

        before = (self.repo / "Dockerfile").read_bytes()
        for pair, message in (
            ("UNKNOWN=value", "not declared"),
            ("SUPERCRONIC_VERSION=v8.0.0", "duplicate"),
            ("VAULTWARDEN_VERSION=", "empty value"),
            ("VAULTWARDEN_VERSION=1.2.3&touch", "invalid value"),
            ("bad-name=value", "valid pin name"),
        ):
            with self.subTest(pair=pair):
                result = self._deps("apply", "SUPERCRONIC_VERSION=v9.9.9", pair)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)
                self.assertEqual((self.repo / "Dockerfile").read_bytes(), before)

        self._deps("apply", "SUPERCRONIC_VERSION=v2.0.0", check=True)
        self.assertEqual((self.repo / "Dockerfile").read_bytes(), before.replace(b"v1.0.0", b"v2.0.0"))
        self.assertEqual(self.output.read_text().splitlines(), ["changed=true"] * 2)
        self.output.write_text("", encoding="utf-8")
        self._git("add", "Dockerfile")
        self._deps("apply", "SUPERCRONIC_VERSION=v2.0.0", check=True)
        self._git("diff", "--quiet", "--", "Dockerfile")
        self.assertEqual(self.output.read_text(), "changed=false\n")
        dockerfile = self.repo / "Dockerfile"
        self.assertEqual(stat.S_IMODE(dockerfile.stat().st_mode), 0o644)
        duplicate = before + b"ARG SUPERCRONIC_VERSION=\n"
        dockerfile.write_bytes(duplicate)
        self.assertEqual(self._deps("apply", "SUPERCRONIC_VERSION=v2.0.0").returncode, 2)
        self.assertEqual(dockerfile.read_bytes(), duplicate)

    def test_base_selects_highest_semver_and_uses_its_digest(self) -> None:
        release = {"tag_name": "1.10.0", "draft": False, "prerelease": False}
        write_executable(self.bin / "gh", '#!/bin/sh\n[ "$2" = repos/dani-garcia/vaultwarden/releases/tags/1.10.0 ] && echo "$RELEASE"\n')
        write_executable(self.bin / "curl", f'''#!/bin/sh
case "$*" in
    *auth.docker.io/token*) echo '{{"token":"token.value"}}' ;;
    *-I*1.10.0-alpine*) echo 'Docker-Content-Digest: {DIGEST}' ;;
    *hub.docker.com*page=1) echo "$PAGE" ;;
    *hub.docker.com*page=2) echo '{{"count":3,"next":null,"results":[{{"name":"1.10.0-alpine"}}]}}' ;;
    *) exit 7 ;;
esac
''')
        page = {"count": 3, "results": [{"name": "1.9.0-alpine"}, {"name": "latest"}],
                "next": "https://hub.docker.com/v2/repositories/vaultwarden/server/tags?page=2"}
        valid = json.dumps(release)
        self.env.update(RELEASE=valid, PAGE=json.dumps(page))
        self._deps("base", check=True)
        self.assertEqual(self.output.read_text(), f"version=1.10.0\ndigest={DIGEST}\n")
        invalid = [dict(release, **flags) for flags in ({"prerelease": True}, {"draft": True}, {"tag_name": "1.9.0"})]
        for bad in [valid * 2, *map(json.dumps, invalid)]:
            self._reject("base", "not an official stable release", RELEASE=bad)
        for bad in (dict(page, results=[]), dict(page, count=4), dict(page, next=None), {"results": page["results"]},
                    dict(page, results=page["results"][:1] * 2), {"count": 1, "next": None, "results": [{"name": "0.99.0-alpine"}]}):
            self._reject("base", "Docker Hub", RELEASE=valid, PAGE=json.dumps(bad))

    def _reject(self, command: str, error: str, *args: str, **env: str) -> None:
        self.env.update(env)
        self.output.write_text("")
        result = self._deps(command, *args)
        self.assertEqual((result.returncode, self.output.read_text()), (1, ""), result.stderr)
        self.assertIn(error, result.stderr)

    def test_tools_choose_latest_stable_release_and_hashes_both_architectures(self) -> None:
        def release(tag, hashes="ab", **flags):
            url = f"https://github.com/aptible/supercronic/releases/download/{tag}/supercronic-linux-"
            assets = [dict(name=f"supercronic-linux-{arch}", digest="sha256:" + char * 64, state="uploaded",
                           size=123, browser_download_url=url + arch) for arch, char in zip(("amd64", "arm64"), hashes)]
            return dict(tag_name=tag, prerelease=False, draft=False, assets=assets) | flags

        log = self.repo / "timeout-args"
        write_executable(self.bin / "timeout", f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nshift 3\nexec "$@"\n')
        write_executable(self.bin / "gh", '#!/bin/sh\nprintf "%s\\n" "$RELEASES"\n')
        write_executable(self.bin / "curl", "#!/bin/sh\nexit 18\n")
        latest, current = release("v1.10.0"), release("v1.0.0", "bc")
        older = [release("v1.9.0"), release("v3.0.0", prerelease=True), release("v4.0.0", draft=True)]
        for pages, version, hashes in (([older, [latest]], "v1.10.0", "ab"), ([[current]], "v1.0.0", "bc")):
            self.env["RELEASES"] = json.dumps(pages)
            self.output.write_text("")
            self._deps("tools", check=True)
            self.assertEqual(self.output.read_text(), f"supercronic_sha_amd64={hashes[0]*64}\n"
                             f"supercronic_sha_arm64={hashes[1]*64}\nsupercronic_version={version}\n")
        self.assertRegex(log.read_text(), r"^-k 2 30 gh api https://api\.github\.com/.*--paginate --slurp")
        amd, arm = latest["assets"]
        changes = [dict(digest=None), dict(digest="sha256:short"), dict(digest=DIGEST), dict(browser_download_url="untrusted"),
                   dict(state="starter"), dict(size=0), dict(size="1"), dict(size=1.5)]
        invalid = [[amd], [amd, arm] * 2, [], [dict(amd, state=None), arm]] + [[amd, arm | change] for change in changes]
        for rows in ([release("v0.99.0")], [release("v1.0.0", "ac")], [release("v1.0.0", "ba")], [latest, latest],
                     [current, {"tag_name": "v4.0.0"}], [current, dict(latest, tag_name="")],
                     [current, dict(latest, draft=None)], [current, dict(latest, prerelease="false")],
                     *([current, dict(latest, assets=bad)] for bad in invalid)):
            self._reject("tools", "Supercronic", RELEASES=json.dumps([rows]))

    def test_network_timeouts_reject_unbounded_values_before_network_calls(self) -> None:
        marker = self.repo / "network-called"
        for name in ("curl", "gh"):
            write_executable(self.bin / name, f"#!/bin/sh\nprintf called > '{marker}'\n")
        write_executable(self.bin / "timeout", "#!/bin/sh\nshift\nexec \"$@\"\n")
        for name, command, values in (("DEPS_HTTP_TIMEOUT", "base", ["0", "1.5"]),
                                      ("DEPS_GH_TIMEOUT", "tools", ["0", "00", "-1", "1s"])):
            for value in values:
                with self.subTest(name=name, value=value):
                    self.env[name] = value
                    self._reject(command, name)
                    self.assertFalse(marker.exists())
            self.env.pop(name)

    def _isolate_command(self, command: str) -> Path:
        marker = self.repo / f"{command}-called"
        write_executable(self.bin / command, f"#!/bin/sh\nprintf called > '{marker}'\n")
        write_executable(self.bin / "dirname", "#!/bin/sh\nprintf 'scripts/ci\\n'\n")
        for binary in ("awk", "jq"):
            (self.bin / binary).symlink_to(shutil.which(binary))
        self.env["PATH"] = str(self.bin)
        return marker

    def test_missing_timeout_fails_closed_and_mutation_control_catches_fallback(self) -> None:
        marker = self._isolate_command("gh")
        self._reject("tools", "requires timeout or gtimeout")
        self.assertFalse(marker.exists())

        source = (ROOT / "scripts/ci/dependencies.sh").read_text(encoding="utf-8")
        expected_guard = 'fail "$1 requires timeout or gtimeout to enforce DEPS_$timeout_var"'
        self.assertEqual(source.count(expected_guard), 1)
        write_executable(self.repo / "scripts/ci/dependencies.sh", source.replace(expected_guard, '{ "$@"; return; }', 1))
        self.assertNotEqual(self._deps("tools").returncode, 0)
        self.assertTrue(marker.exists())

    def test_real_timeout_stops_a_stalled_gh_request(self) -> None:
        write_executable(self.bin / "gh", "#!/bin/sh\nexec sleep 5\n")
        self.env["DEPS_GH_TIMEOUT"] = "1"
        started = time.monotonic()
        self.assertNotEqual(self._deps("tools").returncode, 0)
        elapsed = time.monotonic() - started
        self.assertTrue(0.9 <= elapsed < 2.5, elapsed)

    def test_gtimeout_is_an_accepted_bounded_fallback(self) -> None:
        marker = self._isolate_command("gh")
        timeout_log = self.repo / "gtimeout-args"
        write_executable(self.bin / "gtimeout", f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{timeout_log}"\nshift 3\nexec "$@"\n')
        self.assertNotEqual(self._deps("tools").returncode, 0)
        self.assertTrue(marker.exists())
        self.assertRegex(timeout_log.read_text(encoding="utf-8"), r"^-k 2 30 gh api https://api\.github\.com/")

    def test_apk_and_rebuild_decisions_fail_closed(self) -> None:
        write_executable(self.bin / "timeout", "#!/bin/sh\nshift 3\nexec \"$@\"\n")
        write_executable(self.bin / "docker", '#!/bin/sh\nprintf "%s\\n" "$APK_ROWS"\nexit "$APK_EXIT"\n')
        indexes = "v1 [repo/main]\nv1 [repo/community]\nAPK_TABLE\n"
        header = "Installed: Available:\n"
        row = "zlib-1.0-r0 < 1.1-r0\n"
        for rows in ("", "APK_EOF", header, header + row, "unexpected output", "bad apk row",
                     header + row + "truncated\nAPK_EOF", header + "bad apk row\nAPK_EOF", header + "APK_EOF\nAPK_EOF"):
            self.env.update(APK_ROWS=indexes + rows, APK_EXIT="0")
            self._reject("apk", "incomplete data", "image")
        decide = workflow_step_script(BUILD, "Decide whether a scheduled rebuild is needed")
        self.env["APK_ROWS"] = indexes + header + "APK_EOF"
        self._check_step_codes(decide, "APK_EXIT", {"125": 1})
        self._check_step_codes(decide, "APK_ROWS", {indexes.replace(repo, "") + header + "APK_EOF": 1 for repo in ("main", "community")})
        self.assertEqual(self.output.read_text(), "")
        for rows, count in ((header, 0), (header + row, 1), ("zlib 1.0-r0 1.1-r0\n", 1)):
            self.env.update(APK_ROWS=indexes + rows + "APK_EOF", APK_EXIT="0")
            self.output.write_text("")
            self.assertEqual(self._deps("apk", "image", "--count", check=True).stdout, f"{count}\n")
            self.assertEqual(self.output.read_text(), "")
            self._check_step_codes(decide, "APK_EXIT", {"0": 0})
            self.assertEqual(self.output.read_text(), f"needed={str(count > 0).lower()}\n")
            self.assertIn(f"upgradable packages: {count}", self._deps("apk", "image", check=True).stdout)
            self.assertIn(f"count={count}", self.output.read_text().splitlines())
        cases = (("0", "0", 1), ("1", "0", 1), ("0", "1", 0), ("1", "1", 0), ("bad", "2", 2), ("0", "", 2))
        for base, published, code in cases:
            self.assertEqual(self._deps("rebuild-needed", base, published).returncode, code, (base, published))
        self.assertEqual(self._deps("rebuild-needed", "0", "0", "extra").returncode, 2)
        self.assertEqual(self._deps("unknown").returncode, 2)

    def _check_step_codes(self, script: str, variable: str, cases: dict[str, int]) -> None:
        for value, code in cases.items():
            with self.subTest(variable=variable, value=value):
                result = run("/bin/bash", "-c", script, cwd=self.repo, env=self.env | {variable: value})
                self.assertEqual(result.returncode, code, result.stderr)

    def test_published_manifest_and_digest_are_strict(self) -> None:
        write_executable(self.bin / "timeout", '#!/bin/sh\nshift 3\nexec "$@"\n')
        write_executable(self.bin / "docker", '#!/bin/sh\nprintf "%s\\n" "$MANIFEST"\nexit "$EXIT"\n')
        image, index = "ghcr.io/owner/repository", "sha256:" + "b" * 64
        manifest = linux_manifest(index, DIGEST)
        amd, arm = manifest["manifests"]
        payload = json.dumps(manifest)
        self.env.update(MANIFEST=payload, EXIT="0")
        expected = f"index={index}\ndigest={DIGEST}\nimage={image}@{DIGEST}\narm64_image={image}@{arm['digest']}\n"
        self.assertEqual(self._deps("manifest", image, "latest", check=True).stdout, expected)
        invalid = ([amd], [amd, arm, amd], [arm, dict(amd, digest="short")], [amd, dict(arm, digest=DIGEST)],
                   [arm, dict(amd, platform={"os": "windows", "architecture": "amd64"})])
        cases = [(json.dumps(dict(manifest, manifests=rows)), "0") for rows in invalid]
        for raw, code in cases + [("bad", "0"), (payload + payload, "0"), (payload, "1")]:
            self.env.update(MANIFEST=raw, EXIT=code)
            result = self._deps("manifest", image, "latest")
            self.assertNotEqual(result.returncode, 0, raw)
            self.assertFalse(result.stdout)

    def test_image_timestamp(self) -> None:
        clock = workflow_step_script(BUILD, "Compute image timestamp")
        write_executable(self.bin / "date", '#!/bin/sh\n[ "$TZ:$1" = "Asia/Shanghai:+%Y%m%d%H%M" ] && echo "$STAMP"\n')
        invalid = ("", "latest", "20261223165", "2026122316589", "202612231658,latest", "202612231658\nlatest")
        self._git("init", "-q")
        self._check_step_codes(clock, "STAMP", {"202612231658": 128})
        self.assertEqual(self.output.read_text(), "")
        self.env["GIT_COMMITTER_DATE"] = "2001-09-09T09:46:40+08:00"
        self._git("-c", "user.name=Fixture", "-c", "user.email=fixture", "commit", "--allow-empty", "--no-gpg-sign", "-m", "test")
        self._check_step_codes(clock, "STAMP", dict.fromkeys(invalid, 1) | {"202612231658": 0})
        self.assertEqual(self.output.read_text(), "epoch=1000000000\ncreated=2001-09-09T09:46:40+08:00\nvalue=202612231658\n")

    def test_package_count_workflow_gates(self) -> None:
        rebuild = workflow_step_script(UPDATES, "Rebuild when only Alpine packages moved")
        write_executable(self.bin / "timeout", "#!/bin/sh\nexit 42\n")
        self.env.update(GITHUB_REPOSITORY="owner/repository", APK_COUNT="0")
        self._check_step_codes(rebuild, "PUBLISHED_APK_COUNT", {"bad": 2, "": 2, "0": 0, "1": 42})
        verify = workflow_step_script(BUILD, "Assert no pending package upgrades")
        decide = workflow_step_script(BUILD, "Decide whether a scheduled rebuild is needed")
        self.assertIn("needs: rebuild_check", BUILD)
        self.assertIn("needs.rebuild_check.outputs.needed == 'true'", BUILD)
        guard = '''#!/bin/sh
expected=$EXPECTED_IMAGE
[ "$DOCKER_DEFAULT_PLATFORM" != linux/amd64 ] || expected=$AMD64_IMAGE
[ "$DOCKER_DEFAULT_PLATFORM" != linux/arm64 ] || expected=$ARM64_IMAGE
'''
        write_executable(self.repo / "scripts/ci/dependencies.sh", guard + '''[ "$3" = --count ] && [ "$2" = "$expected" ] || exit 42
[ "$DOCKER_DEFAULT_PLATFORM" != "$STALE" ] || exit 44
printf "%s\\n" "$COUNT"
''')
        invalid = {"bad": 1, "": 1, "1\n0": 1, "1\nupgradable packages: 0": 1}
        write_executable(self.bin / "timeout", guard + '[ "$9" = "$expected" ] || exit 42\nprintf "%s" "$PACKAGES"\nexit "$INVENTORY_EXIT"\n')
        self.env.update(INDEX_DIGEST="sha256:" + "b" * 64,
                        AMD64_IMAGE=f"registry.invalid/test@{DIGEST}", ARM64_IMAGE=f"registry.invalid/test@sha256:{'c' * 64}",
                        COUNT="0", STALE="none", INVENTORY_EXIT="0", PACKAGES="apk-tools-3.0.0-r1\n")
        self._check_step_codes(verify, "INVENTORY_EXIT", {"125": 125})
        self._check_step_codes(verify, "PACKAGES", {"": 1, "unexpected": 1, "x-1-r0\npartial": 1, "x-1-r0\n" * 2: 1})
        self._check_step_codes(verify, "STALE", {"linux/amd64": 44, "linux/arm64": 44})
        self._check_step_codes(verify, "COUNT", {**invalid, "0": 0, "1": 1})
        self.env["EXPECTED_IMAGE"] = "registry.invalid/test:latest"
        self._check_step_codes(decide, "COUNT", invalid)
        self.assertEqual(self.output.read_text(), "")
        self.env["GITHUB_EVENT_NAME"] = "push"
        self._check_step_codes(decide, "COUNT", {"bad": 0})
        self.assertEqual(self.output.read_text(), "needed=true\n")

    def test_published_package_probe_script_fails_closed(self) -> None:
        step = UPDATES.split("      - name: Compare packages in the published image\n")[1].split("\n\n", 1)[0]
        self.assertIn("if: github.event_name != 'workflow_run'", textwrap.dedent(step).splitlines())
        self.assertNotIn("continue-on-error", step)
        self.env["APK_ROWS"] = "v [x/main]\nv [x/community]\nAPK_TABLE\nInstalled: Available:\nAPK_EOF"
        write_executable(self.bin / "docker", '#!/bin/sh\nprintf "%s\\n" "$APK_ROWS"\nexit "$APK_EXIT"\n')
        self._check_step_codes(step.split("run: ")[1], "APK_EXIT", {"125": 1, "0": 0})
        self.assertNotIn("steps.apk.outputs.count != '0'", UPDATES)

    def test_docker_commands_fail_closed_without_a_timeout_program(self) -> None:
        marker = self._isolate_command("docker")
        self._reject("apk", "requires timeout or gtimeout", "image")
        self.assertFalse(marker.exists())


class RepositoryHygieneTest(unittest.TestCase):
    def test_tracked_names_follow_the_repository_convention(self) -> None:
        special_files, rejected = {".dockerignore", ".env.example", ".gitignore", "Caddyfile", "CONTRIBUTING.md", "Dockerfile", "LICENSE", "README.md", "SECURITY.md"}, {"cfg", "deps", "helper", "helpers", "mgr", "misc", "tmp", "util", "utils"}
        pattern = re.compile(r"^(?:\.[a-z0-9_]+|[a-z0-9]+(?:_[a-z0-9]+)*)(?:\.[a-z0-9]+)*$")
        for path in tracked_files():
            relative = path.relative_to(ROOT)
            for directory in relative.parts[:-1]: self.assertRegex(directory, pattern, relative)
            if path.name in special_files: continue
            self.assertRegex(path.name, pattern, relative)
            self.assertFalse(set(re.split(r"[._]", path.stem)) & rejected, relative)

    def test_dependency_auto_merge_is_bound_to_the_reviewed_head(self) -> None:
        for step in ("Arm auto-merge on the dependency PR", "Arm auto-merge for the Dependabot PR"):
            merge = workflow_step_script(UPDATES, step)
            self.assertEqual(merge.count('[[ "$HEAD_SHA" =~ ^[0-9a-f]{40}$ ]]'), 1)
            self.assertEqual(merge.count('--match-head-commit "$HEAD_SHA"'), 1)
        self.assertIn("AUDIT_RESULT: ${{ needs.production_audit.result }}", UPDATES)
        self.assertIn("<code>production_audit</code>", UPDATES)

    def test_workflow_gh_calls_are_bounded_and_mutation_is_detected(self) -> None:
        for name, workflow in WORKFLOWS.items():
            self.assertEqual(unbounded_gh_commands(workflow), [], name)
        mutated = next(text for text in WORKFLOWS.values() if "timeout 30 gh api" in text)
        self.assertTrue(unbounded_gh_commands(mutated.replace("timeout 30 gh api", "gh api", 1)))

    def test_validation_isolates_python_and_keeps_cache_outside_the_repository(self) -> None:
        for setting in ('PYTHONDONTWRITEBYTECODE: "1"', "PYTHONPYCACHEPREFIX: /tmp/vaultwarden-pycache",
                        "TMPDIR: /tmp", "git status --porcelain --untracked-files=all",
                        "python3 -IB -m unittest discover -s tests -p 'test_*.py'"):
            self.assertIn(setting, WORKFLOWS["validate"])

    def test_documentation_changes_do_not_trigger_production_builds(self) -> None:
        ignore = BUILD.split("    paths-ignore:\n", 1)[1].split("  schedule:\n", 1)[0]
        self.assertEqual(set(re.findall(r"^      - (\S+)$", ignore, re.MULTILINE)),
                         {"README.md", "CONTRIBUTING.md", "SECURITY.md", ".env.example", "LICENSE", "GOAL.md",
                          ".gitignore", ".github/**", "docs/**", "tests/**", "scripts/ci/**"})

    def test_production_and_notification_contracts_fail_closed(self) -> None:
        script = workflow_step_script(UPDATES.split("\n  production_audit:\n")[1], "Verify production release and runtime health")
        self.assertIn("OPERATION=verify-production bash scripts/ci/run_fly_operation.sh", script)
        guard = '.Status | ascii_downcase) == "complete"'
        fly = (ROOT / "scripts/ci/run_fly_operation.sh").read_text()
        self.assertEqual(fly.count(guard), 1)
        with tempfile.TemporaryDirectory() as temporary:
            binary = Path(temporary)
            write_executable(binary / "flyctl", '#!/bin/sh\ncase "$1" in releases) echo "$RELEASES" ;; status) echo "$STATUS" ;; *) exit 2 ;; esac\n')
            env = os.environ | {
                "FLY_APP": "test-app", "EXPECTED_IMAGE": IMAGE, "PATH": f"{binary}:{os.environ['PATH']}",
                "RELEASES": json.dumps([{**RELEASE, "Status": "failed"}]), "STATUS": json.dumps(STATUS),
            }
            self.assertNotEqual(run("bash", "-c", script, env=env).returncode, 0)
            weakened = fly.replace(guard, '.Status | ascii_downcase) == "failed"', 1)
            self.assertEqual(run("bash", "-c", weakened, env=env | {"OPERATION": "verify-production"}).returncode, 0)
            notify = workflow_step_script(UPDATES, "Send the failure through Telegram")
            token, chat = "123456789:token", "54321"
            write_executable(binary / "flyctl", '#!/bin/sh\ncase "$*" in *TELEGRAM_BOT_TOKEN*) printf "%s\\n" "$TELEGRAM_BOT_TOKEN" ;; *TELEGRAM_CHAT_ID*) printf "%s\\n" "$TELEGRAM_CHAT_ID" ;; *) exit 2 ;; esac\n')
            write_executable(binary / "curl", '#!/bin/sh\nprintf "%s\\nHTTP_STATUS=%s" "$CURL_BODY" "${CURL_STATUS:-200}"\nexit "${CURL_RC:-0}"\n')
            notify_env = os.environ | {"FLY_API_TOKEN": "synthetic", "FLY_APP": "test-app", "PATH": f"{binary}:{os.environ['PATH']}", "TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": chat, "CURL_BODY": json.dumps({"ok": True, "result": {"chat": {"id": int(chat)}}}), "WORKFLOW": "Dependency Updates", "EVENT": "workflow_run", "SHA": "a" * 40, "RUN_URL": "https://github.com/owner/repository/actions/runs/1", "BUILD_RESULT": "failure", "CHECK_RESULT": "failure", "DEPENDABOT_RESULT": "skipped", "OPERATION_RESULT": "skipped", "AUDIT_RESULT": "skipped"}
            result = run("/bin/bash", "-c", notify, cwd=ROOT, env=notify_env)
            self.assertEqual(result.returncode, 0, result.stderr)
            output = result.stderr + result.stdout; self.assertEqual((output.count(token), output.count(chat)), (1, 1))
            for overrides in ({"CURL_BODY": '{"ok":true,"ok":false}'}, {"CURL_BODY": '{"ok":false,"ok":true}'},
                              {"CURL_BODY": '{"ok":true,'}, {"CURL_BODY": ' ' * 65536 + '{"ok":true}'},
                              {"CURL_STATUS": "503"}, {"CURL_RC": "18"}, {"CURL_BODY": '{"result":{"ok":true}}'},
                              {"CURL_BODY": '{"ok":false,"description":"never-log-this-response"}'}):
                result = run("bash", "-c", notify, env=notify_env | overrides)
                self.assertNotEqual(result.returncode, 0, overrides)
                self.assertNotIn("never-log-this-response", result.stdout + result.stderr)
            guard = 'status != b"200"'
            self.assertEqual(notify.count(guard), 1)
            mutant = notify.replace(guard, 'False', 1)
            self.assertEqual(run("bash", "-c", mutant, env=notify_env | {"CURL_STATUS": "503"}).returncode, 0)

    def test_automation_health_checks_use_fail_closed_contracts(self) -> None:
        preflight, publisher = BUILD.split("\n  build:\n")
        publish, deploy = publisher.split("\n  deploy:\n")
        self.assertNotIn("concurrency:", preflight)
        self.assertIn("group: ghcr-registry", publish)
        self.assertIn("group: fly-deploy", deploy)
        self.assertNotIn("group: ghcr-registry", deploy)
        preamble, jobs = CLEANUP.split("\njobs:\n", 1)
        nightly, watchdog = jobs.split("\n  dependency_watchdog:\n", 1)
        self.assertNotRegex(preamble, r"(?m)^concurrency:")
        self.assertIn("      group: ghcr-registry", nightly)
        self.assertIn("      group: dependency-watchdog", watchdog)
        required = ("needs: registry_window", "actions: write", 'gh workflow run "$workflow"',
                    "Remove stale Actions artifacts and build caches", "gh api --method DELETE",
                    "&& 'Nightly cleanup'", "    - cron: '55 */2 * * *'", "    - cron: '17 3 * * *'",
                    "    if: github.event_name != 'schedule' || github.event.schedule == '17 3 * * *'",
                    "scripts/ci/automation_health.py", "build_and_deploy.yml rebuild_check 691200", "dependency_updates.yml check 64800")
        for rule in required:
            self.assertIn(rule, CLEANUP)
        self.assertLess(publish.index("id: guard"), publish.index("Promote the verified image"))
        self.assertIn("if: steps.guard.outputs.promote == 'true'", publish)
        self.assertIn("promote: ${{ steps.guard.outputs.promote }}", publish)
        self.assertIn("if: needs.build.outputs.promote == 'true'", deploy)
        self.assertIn("if: github.event_name == 'schedule'\n        continue-on-error: true", preflight)
        verify = workflow_step_script(preflight, "Verify the nightly cleanup schedule")
        self.assertIn("scripts/ci/automation_health.py", verify)
        self.assertIn("--workflow ghcr_cleanup.yml --job cleanup", verify)
        self.assertIn('--display-title "Nightly cleanup" --max-age 172800', verify)
        audit = workflow_step_script(UPDATES, "Verify scheduled automation health")
        self.assertIn('"Dependency watchdog" --max-age 64800', audit)
        self.assertIn('"Nightly cleanup" --max-age 172800', audit)
        for first, second in ((0, 0), (1, 0), (0, 4), (4, 1)):
            stub = f"timeout() {{ echo $7; if [[ $7 == cleanup ]]; then return {second}; else return {first}; fi; }}\n"
            result = run("bash", "-c", stub + audit)
            self.assertEqual(result.stdout.splitlines(), ["dependency_watchdog", "cleanup"])
            self.assertEqual(result.returncode, int(bool(first or second)))
        self.assertNotRegex(audit, r"--workflow (?:dependency_updates|build_and_deploy)\.yml")

    def test_build_order_requires_complete_evidence(self) -> None:
        guard = workflow_step_script(BUILD, "Check whether a newer build has taken over")
        current = dict(id=11, run_number=1, event="push", head_branch="main", head_sha="a" * 40)
        later = dict(current, id=12, run_number=2, event="schedule", status="completed", conclusion="success")
        jobs = [dict(run_id=12, name=name, status="completed", conclusion=outcome) for name, outcome in
                (("rebuild_check", "success"), ("build", "skipped"), ("deploy", "skipped"))]
        temp = self.enterContext(tempfile.TemporaryDirectory())
        write_executable(Path(temp) / "gh", '#!/bin/sh\ncase "$2" in */runs/12/jobs[?]*) echo "$JOBS" ;; */runs[?]*) echo "$RUNS" ;; *) exit 2 ;; esac\n')
        env = dict(PATH=temp, GITHUB_RUN_ID="11", GITHUB_RUN_NUMBER="1", GITHUB_SHA="a" * 40,
                   GITHUB_EVENT_NAME="push", GITHUB_REPOSITORY="owner/repo", GITHUB_OUTPUT="/dev/stdout")

        def check(expected, rows=(later, current), tasks=jobs, count=None):
            env["RUNS"] = json.dumps(dict(total_count=len(rows) if count is None else count, workflow_runs=rows))
            env["JOBS"] = json.dumps(dict(total_count=len(tasks), jobs=tasks))
            result = run(sys.executable, "-IB", "-c", guard, env=env)
            with self.subTest(rows=rows, jobs=tasks, count=count):
                self.assertEqual(result.returncode == 0, expected is not None, result.stderr)
                self.assertEqual(result.stdout.strip(), f"promote={expected}" if expected else "")

        check("true", [current])
        check("true")
        check("false", tasks=[dict(job, conclusion="success") for job in jobs])
        for event in ("push", "workflow_dispatch"):
            check("false", [dict(later, event=event), current])
        for changes in (dict(event="invalid"), dict(id=11), dict(run_number=1), dict(status="queued"),
                        dict(head_sha=""), dict(head_branch="other"), dict(conclusion="failure"), dict(run_number=0)):
            check(None, [dict(later, **changes), current])
        for changes in (dict(id=13), dict(id=11.0), dict(head_sha="b" * 40), dict(event="schedule")):
            check(None, [dict(current, **changes)])
        check(None, [current], count=2)
        check(None, [later])
        check(None, tasks=jobs[:1] + jobs[2:])
        check(None, tasks=[dict(name="rebuild_check", status="completed", conclusion="success"), *jobs[1:]])
        for changes in (dict(name="deploy"), dict(run_id=13), dict(run_id=12.0), dict(status="queued"), dict(conclusion="")):
            check(None, tasks=[jobs[0], dict(jobs[1], **changes), jobs[2]])

    def test_staged_dependency_paths(self) -> None:
        step = workflow_step_script(UPDATES, "Open the dependency PR")
        guard = step.split("git add Dockerfile config/cloudflare_ips.caddy\n")[1].split("git commit -m")[0]
        git = 'git() { [[ $* == "diff --cached --no-renames --name-only" ]] || exit 99; echo "$FILES"; return "$RC"; }'
        script = step.split('branch="', 1)[0] + git + "\n" + guard
        ranges = "config/cloudflare_ips.caddy"
        for files, rc, expected in (("Dockerfile", 128, 128), ("", 0, 1), ("Dockerfile", 0, 0), (ranges, 0, 0),
                                    ("Dockerfile\n" + ranges, 0, 0), ("Dockerfile\nother", 0, 1), ("other\n" + ranges, 0, 1)):
            self.assertEqual(run("bash", "-c", script, env=dict(FILES=files, RC=str(rc))).returncode, expected, files)

    def test_dependency_merge_waits_fail_fast_only_on_required_check(self) -> None:
        for expected in ('INDEX_DIGEST: ${{ steps.publish.outputs.digest }}', 'grep -Fxq "index=$INDEX_DIGEST" <<< "$record"',
                         "DOCKER_BUILD_RECORD_UPLOAD: false"):
            self.assertIn(expected, BUILD)
        self.assertIn("github.event_name == 'workflow_run' && github.event.workflow_run.conclusion != 'success'", UPDATES)
        merge = workflow_step_script(UPDATES, "Build and deploy after the merge")
        release = workflow_step_script(UPDATES, "Release the held validate run")
        head, commit = "a" * 40, "b" * 40
        passed = {"name": "validate", "status": "COMPLETED", "conclusion": "SUCCESS"}
        failed = {**passed, "conclusion": "FAILURE"}
        opened = {"state": "OPEN", "headRefOid": head, "baseRefName": "main"}
        merged = {**opened, "state": "MERGED", "mergeCommit": {"oid": commit}, "statusCheckRollup": [passed]}
        stub = r'''unset SECONDS; SECONDS=0
        sleep() { echo waited >&2; (( SECONDS += $1 )); if (( SECONDS >= READY )); then PR="$MERGED"; fi; }
        timeout() { case "$*" in
            *"gh pr view "*) echo "$PR" ;;
            *"/approve") echo "approved ${!#}" >&2 ;;
            *"/actions/runs?head_sha=$COMMIT&event=push&per_page=20"*|*"/actions/workflows/validate.yml/runs?event=pull_request"*)
                if (( SECONDS < READY )); then echo '{"total_count":0,"workflow_runs":[]}'; else echo "$RUNS"; fi ;;
            *"/git/ref/heads/main"*) echo "$TIP" ;;
            "60 gh workflow run build_and_deploy.yml "*) echo dispatched >&2 ;;
            *) exit 99 ;;
        esac; }
        '''
        def probe(pr=merged, runs=(), tip=commit, script=merge, ready=0):
            page = runs if isinstance(runs, (str, dict)) else dict(total_count=len(runs or ()), workflow_runs=runs)
            env = {"PATH": os.environ["PATH"], "GITHUB_REPOSITORY": "owner/repo", "NUMBER": "1", "SHA": head,
                   "HEAD_SHA": head, "COMMIT": commit, "TIP": tip, "PR": json.dumps(pr), "MERGED": json.dumps(merged),
                   "RUNS": page if isinstance(page, str) else json.dumps(page), "READY": str(ready)}
            result = run("/bin/bash", "-c", stub + script, env=env)
            self.assertNotIn(result.returncode, (99, 127), result.stderr)
            return result.returncode, result.stderr

        for pr in ({**opened, "state": "CLOSED"}, {**opened, "headRefOid": commit}, {**merged, "headRefOid": commit},
                   {**merged, "mergeCommit": None}, {**merged, "mergeCommit": {"oid": "short"}},
                   {**merged, "statusCheckRollup": []}, {**merged, "statusCheckRollup": [failed]}):
            code, log = probe(pr)
            self.assertTrue(code and "waited" not in log and "dispatched" not in log, (pr, log))
        for failure in (failed, {"context": "validate", "state": "ERROR"}):
            code, log = probe({**opened, "statusCheckRollup": [passed, failure]})
            self.assertTrue(code and "required validation failed" in log and "waited" not in log, log)
        push = {"id": 5, "event": "push", "path": ".github/workflows/build_and_deploy.yml", "head_sha": commit, "head_branch": "main"}
        waiting = {**opened, "statusCheckRollup": [{"name": "validate", "status": "IN_PROGRESS"}, {**failed, "name": "optional"}]}
        self.assertEqual(probe(waiting, [push], ready=35 * 60), (0, "waited\n" * 140))
        code, log = probe(waiting, ready=60 * 60)
        self.assertTrue(code and "timed out" in log and "dispatched" not in log, log)
        group, jobs = UPDATES.split("concurrency:", 1)[1].split("jobs:", 1)
        for key in ("conclusion != 'success'", "github.run_id", "pull_request.number", "inputs.operation != 'none'", "'check'"):
            self.assertIn(key, group)
        self.assertIn("timeout-minutes: 90", jobs.split("  dependabot_automerge:", 1)[0])
        self.assertEqual(probe(runs=[push]), (0, ""))
        self.assertEqual(probe(), (0, "waited\n" * 11 + "dispatched\n"))
        for code, log in (probe(tip=head), probe(runs=[dict(push, head_sha=head)]),
                          probe(runs=[dict(push, head_branch="other")]), probe(dict(merged, baseRefName="other"))):
            self.assertTrue(code and "dispatched" not in log, log)
        held = {"id": 7, "event": "pull_request", "path": ".github/workflows/validate.yml", "head_sha": head,
                "status": "completed", "conclusion": "action_required"}
        other = [{**held, "id": 9, "head_sha": commit}, {**held, "id": 8, "path": "other.yml"}, {**held, "id": 11, "event": "push"}]
        self.assertEqual(probe(runs=other + [held], script=release), (0, "approved repos/owner/repo/actions/runs/7/approve\n"))
        started = {**held, "id": 10, "status": "in_progress", "conclusion": None}
        self.assertEqual(probe(runs=[held, started], script=release, ready=240), (0, "waited\n" * 24))
        self.assertEqual(probe(runs=[dict(held, conclusion="success")], script=release), (0, ""))
        for script, row in ((merge, dict(push, path=".github/workflows/validate.yml")), (release, held)):
            for page in (None, [{}], [row, row], [dict(row, id=0)], {"workflow_runs": [row]}, [row, {"id": 8}],
                         dict(total_count=2, workflow_runs=[row]), '{"total_count":0,"workflow_runs":[]} ' * 2,
                         [row, dict(row, id=8, head_sha="x")], [row, dict(row, id=8, event=0)], [row, dict(row, id=8, path=" ")]):
                code, log = probe(script=script, runs=page)
                self.assertTrue(code and "waited" not in log and "approved" not in log and "dispatched" not in log, page)
        self.assertNotEqual(probe(runs=[dict(held, status="in_progress")], script=release)[0], 0)
        self.assertEqual(probe(runs=other, script=release), (1, "waited\n" * 30 + f"validate did not appear for {head}\n"))

    def test_target_failure_warnings_do_not_fail_monitors(self) -> None:
        probe = workflow_step_script(BUILD, "Verify the nightly cleanup schedule")
        for code in (0, 1, 3, 4, 124):
            stub = f'timeout() {{ if [[ $2 == gh ]]; then echo dispatch; else return {code}; fi; }}\n'
            result = run("bash", "-c", stub + probe, env=os.environ | {"GITHUB_REPOSITORY": "owner/repo"})
            self.assertEqual(result.returncode, code if code in (1, 124) else 0)
            self.assertEqual(result.stdout.count("dispatch"), int(code == 3))
            if code == 4:
                self.assertIn("production audit reports it", result.stdout)
        watchdog = workflow_step_script(CLEANUP, "Restart stale automations")
        result = run("bash", "-c", "timeout() { return 4; }\n" + watchdog)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.count("its own workflow reports the root cause"), 2)

    def test_automation_writes_only_verified_dependency_prs(self) -> None:
        cleanup = workflow_step_script(UPDATES, "Close stale automated pull requests")
        repo, bot, actions = "owner/repository", "dependabot[bot]", "dependabot/github_actions/update"
        def pr(number, author="github-actions[bot]", ref="deps/upstream", source=repo, **fields):
            head = dict(ref=ref, repo=dict(full_name=source), sha="a" * 40)
            return dict(number=number, user=dict(login=author), head=head, base=dict(ref="main"),
                        state="open", draft=False, updated_at="2020-01-01T00:00:00Z") | fields

        def probe(pages, script=cleanup, lease="a" * 40, after=None):
            stub = '''set -euo pipefail
branch=deps/upstream ref=refs/heads/deps/upstream title=test body_file=unused
timeout() { case "$2 $3 $4" in
    "git push --force-with-lease=$ref:$lease") echo push >&2; [[ -z $lease ]] || PAGES=$AFTER ;;
    "gh pr create") echo create >&2; PAGES=$AFTER ;;
    "gh pr "*) echo "$4 $5" >&2 ;;
    "gh api "*) printf '%s' "$PAGES" ;;
    *) exit 99 ;; esac; }
'''
            env = dict(PATH=os.environ["PATH"], GITHUB_REPOSITORY=repo, MAX_AGE_SECONDS="2592000", lease=lease,
                       PAGES=pages if isinstance(pages, str) else json.dumps(pages), AFTER=json.dumps(after), sha="b" * 40)
            result = run("bash", "-c", stub + script, env=env)
            return result.returncode, re.findall(r"^(?:push|create|(?:close|comment|edit) .*)$", result.stderr, re.M)

        pages = [[pr(1), pr(3, ref=actions), pr(4, bot), pr(5, "human", actions), pr(6, source="fork/repository")],
                 [pr(2, bot, actions), pr(7, draft=True), pr(8, base=dict(ref="dev")), pr(9, ref="release/notes"),
                  pr(10, bot, "dependabot/npm/update"), pr(11, updated_at="2999-01-01T00:00:00Z"), pr(12, state="closed")]]
        self.assertEqual(probe(pages), (0, ["comment 1", "close 1", "comment 2", "close 2"]))
        self.assertEqual(probe([[]]), (0, []))
        for bad in (None, [pr(1)], [pr("2")], [pr(2, updated_at="2020-02-30T00:00:00Z")]):
            code, writes = probe([[pr(1)], bad])
            self.assertTrue(code and not writes, (bad, writes))
        self.assertIn("close 9", probe(pages, cleanup.replace('.head.ref == "deps/upstream"', 'true'))[1])
        step = workflow_step_script(UPDATES, "Open the dependency PR")
        script = step.split('sha="$(git rev-parse HEAD)"', 1)[1].split("printf 'number=", 1)[0]
        updated = pr(1, head=dict(pr(1)["head"], sha="b" * 40))
        self.assertEqual(probe([pr(1.0)], script, after=[updated]), (0, ["push", "edit 1"]))
        self.assertEqual(probe([], script, "", [updated]), (0, ["push", "create"]))
        invalid = [p for page in pages for p in page if p["number"] not in (1, 11)]
        for bad in ("", "[] []", {}, [], [pr(1)] * 2, [pr("1")], [pr(0)], [pr(1.5)], [updated], *([p] for p in invalid)):
            code, writes = probe(bad, script)
            self.assertTrue(code and not writes, (bad, writes))
        for changed in ([], [pr(1)], [dict(updated, number=2)]):
            code, writes = probe([pr(1)], script, after=changed)
            self.assertTrue(code and writes == ["push"], (changed, writes))

    def test_latest_is_promoted_only_after_runtime_verification(self) -> None:
        self.assertNotIn("type=raw,value=latest", BUILD)
        steps = ("Build and push multi-arch image", "Runtime smoke test the published image", "Promote the verified image to latest")
        self.assertTrue(BUILD.index(steps[0]) < BUILD.index(steps[1]) < BUILD.index(steps[2]))
        publish = BUILD.split(steps[0], 1)[1].split("      - name:", 1)[0]
        self.assertEqual(re.findall(r"(?m)^ +tags: (.*)$", publish),
                         ["${{ env.REGISTRY }}/${{ env.IMAGE_NAME }}:${{ steps.timestamp.outputs.value }}"])
        promotion = workflow_step_script(BUILD, steps[2])
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tag, index, other = "ghcr.io/owner/repo:latest", "sha256:" + "b" * 64, "sha256:" + "d" * 64
        env = os.environ | {"REGISTRY": "ghcr.io", "IMAGE_NAME": "owner/repo", "INDEX_DIGEST": index,
                            "AMD64_DIGEST": DIGEST, "PATH": f"{root}:{os.environ['PATH']}"}
        write_executable(root / "timeout", '#!/bin/sh\nif [ "$1" = -k ]; then shift 3; else shift; fi\nexec "$@"\n')
        write_executable(root / "docker", '#!/bin/sh\nprintf "%s\\n" CALL "$@" >> "$0.calls"\necho "$MANIFEST"\n')
        calls = root / "docker.calls"
        expected = ["CALL", "buildx", "imagetools", "create", "--tag", tag, f"ghcr.io/owner/repo@{index}",
                    "CALL", "buildx", "imagetools", "inspect", tag, "--format", "{{json .Manifest}}"]
        for published, amd, guard in ((index, DIGEST, None), (other, DIGEST, 'grep -Fxq "index=$INDEX_DIGEST"'),
                                      (index, other, 'grep -Fxq "digest=$AMD64_DIGEST"')):
            env["MANIFEST"] = json.dumps(linux_manifest(published, amd))
            calls.write_text("")
            result = run("bash", "-c", promotion, env=env)
            self.assertEqual(result.returncode == 0, guard is None, result.stderr)
            self.assertEqual(calls.read_text().splitlines(), expected)
            if guard:
                result = run("bash", "-c", promotion.replace(guard, "true", 1), env=env)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_deploy_requires_the_current_latest_amd64_image(self) -> None:
        deploy = BUILD.split("\n  deploy:\n")[1]
        script = workflow_step_script(deploy, "Deploy and verify the published image")
        expected = IMAGE.split("@")[1]
        for amd, code, allowed in ((DIGEST, 0, False), (expected, 1, False), (expected, 0, True)):
            with self.subTest(amd=amd, code=code), tempfile.TemporaryDirectory() as tmp:
                called = Path(tmp) / "called"
                env = {"PATH": f"{tmp}:{os.environ['PATH']}", "REGISTRY": "ghcr.io", "IMAGE_NAME": "owner/repo",
                       "EXPECTED_IMAGE": IMAGE, "FLY_APP": "test-app", "DEPLOY_VERIFY_TIMEOUT_SECONDS": "0",
                       "MANIFEST": json.dumps(linux_manifest("sha256:" + "b" * 64, amd)),
                       "CALLED": str(called), "RELEASES": json.dumps([RELEASE]), "STATUS": json.dumps(STATUS)}
                write_executable(Path(tmp) / "docker", f'#!/bin/sh\n[ "$4" = ghcr.io/owner/repo:latest ] || exit 2\necho "$MANIFEST"\nexit {code}\n')
                write_executable(Path(tmp) / "flyctl", '#!/bin/sh\necho "$1" >> "$CALLED"\ncase "$1" in releases) echo "$RELEASES" ;; status) echo "$STATUS" ;; esac\n')
                result = run("bash", "-c", script, env=env)
                calls = called.read_text().splitlines() if called.exists() else []
                self.assertEqual(calls, ["deploy", "releases", "status"] if allowed else [])
                self.assertEqual(result.returncode == 0, allowed, result.stderr)

    def test_runtime_shell_retries_only_interrupted_attempts(self) -> None:
        started, ended, passed = "__runtime_smoke_started__", "__runtime_smoke_ended__=", "__runtime_smoke_passed__"
        failed_assertion = subprocess.CompletedProcess([], 1, f"{started}\n{ended}2\nassertion failed\n", "")
        started_case = subprocess.CompletedProcess([], 0, f"{started}\n{ended}0\n{passed}\n", "")
        interrupted_container, clean_exit_without_markers = subprocess.CompletedProcess([], 1, f"{started}\n", ""), subprocess.CompletedProcess([], 0, "", "")

        cases = (
            ([interrupted_container, started_case], None),
            ([failed_assertion], "rejected"),
            ([interrupted_container] * 3, "rejected: shell case was interrupted after 3 attempts"),
            ([clean_exit_without_markers], "rejected: shell case exited without lifecycle markers"),
        )
        for results, error in cases:
            with self.subTest(error=error), mock.patch.object(runtime_smoke, "suite") as suite:
                with mock.patch.object(runtime_smoke, "docker", side_effect=results) as docker_mock, mock.patch("sys.stderr", io.StringIO()):
                    runtime_smoke.expect_shell("image", "true", "accepted", "rejected")
                self.assertEqual(docker_mock.call_count, len(results))
                (suite.bad if error else suite.ok).assert_called_once_with(error or "accepted")
                (suite.ok if error else suite.bad).assert_not_called()

    def test_image_checks_reject_a_failed_container_without_output(self) -> None:
        failed = subprocess.CompletedProcess([], 125, "", "")
        with mock.patch.object(runtime_smoke, "docker", return_value=failed), mock.patch.object(runtime_smoke, "suite") as suite:
            runtime_smoke.check_required_tools("image")
            suite.bad.assert_called_once()
            suite.ok.assert_not_called()

    def test_runtime_shell_rejects_an_intermediate_failure(self) -> None:
        def execute(*args, **_):
            return run("sh", *args[args.index("-c"):])

        with mock.patch.object(runtime_smoke, "docker", execute), mock.patch.object(runtime_smoke, "suite") as suite, mock.patch("sys.stderr", io.StringIO()):
            runtime_smoke.expect_shell("image", "set -eu\nfalse\ntrue", "accepted", "rejected")
            suite.bad.assert_called_once_with("rejected")
            suite.ok.assert_not_called()

    def test_runtime_files_have_one_process_model_and_static_ranges(self) -> None:
        service = (ROOT / "scripts/container/services.sh").read_text(encoding="utf-8")
        for command in ("/vaultwarden", "caddy run --config /Caddyfile", "supercronic /crontab"): self.assertIn(command, service)
        entrypoint = (ROOT / "scripts/container/entrypoint.sh").read_text(encoding="utf-8")
        for module in ("filesystem", "config", "restore", "smtp"): self.assertIn(f"/entrypoint/{module}.sh", entrypoint)
        runtime = "\n".join(((ROOT / "Dockerfile").read_text(encoding="utf-8"), service, entrypoint))
        for forbidden in ("overmind", "tmux", "Procfile", "supervise.sh"): self.assertNotIn(forbidden, runtime)

    def test_script_boundary_mutation_detects_ci_copy(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
        self.assertEqual(script_boundary_errors(dockerfile, dockerignore), [])
        container = {"entrypoint", "entrypoint.sh", "restic.sh", "services.sh"}
        ci = {"automation_health.py", "cloudflare_ranges.py", "dependencies.sh", "run_fly_operation.sh", "validate_action_pin_update.py"}
        self.assertEqual({path.name for path in (ROOT / "scripts/container").iterdir()}, container)
        self.assertEqual({path.name for path in (ROOT / "scripts/ci").iterdir()}, ci)
        self.assertFalse(any(path.is_file() for path in (ROOT / "scripts").iterdir()))
        mutated = dockerfile.replace("scripts/container/restic.sh", "scripts/ci/dependencies.sh", 1)
        self.assertIn("CI-only scripts", "; ".join(script_boundary_errors(mutated, dockerignore)))
        self.assertIn("does not exclude", "; ".join(script_boundary_errors(dockerfile, dockerignore.replace("scripts/ci\n", "", 1))))

    def test_scripts_wrap_network_calls_and_avoid_nonportable_find(self) -> None:
        calls = 0
        for path in (ROOT / "scripts").rglob("*.sh"):
            lines = path.read_text(encoding="utf-8").splitlines()
            for i, line in enumerate(lines):
                self.assertNotIn("-printf", line, path)
                if line.lstrip().startswith("curl "):
                    calls += 1
                    self.assertRegex("\n".join(lines[i:i + 5]), r"--max-time| -m ", path)
        self.assertGreater(calls, 0)
        deps = (ROOT / "scripts/ci/dependencies.sh").read_text(encoding="utf-8")
        for expected in ('bounded GH_TIMEOUT "$GH_TIMEOUT" 2 gh api', 'bounded DOCKER_TIMEOUT "$DOCKER_TIMEOUT" 5 docker', 'rows="$(docker_bounded run --rm'):
            self.assertIn(expected, deps)
        self.assertNotIn('\n        gh api "$@"', deps)

    def test_recurring_regressions_stay_documented(self) -> None:
        restic = (ROOT / "scripts/container/restic.sh").read_text(encoding="utf-8")
        block, _ = restic[restic.index("log() {"):].split("\n}\n", 1)
        post_trim_guard = '''    if ! trim_logs; then
        CURRENT_STEP="Log directory limits cannot be enforced after backup"; echo "Error: cannot enforce log limits after backup" >&2
        exit 2
    fi'''

        self.assertIn('tail -c "$MAX_LOG_BYTES"', block)
        self.assertIn("write_log_entry", block)
        self.assertNotIn('body="$("$@" 2>&1)"', block)
        self.assertNotIn("eval ", restic)
        self.assertEqual(restic.count(post_trim_guard), 1)
        self.assertNotIn('trim_logs || warning=" (log trim failed)"', restic)
        decisions = (ROOT / "docs/recurring_issues.md").read_text(encoding="utf-8")
        for section in ("Bounded Diagnostics", "Outbound Network Bounds", "Status writes are atomic or fail without truncating", "Runtime Harness Lifecycle", "Absence of a supported timeout command fails closed", "Documentation-only commits stay outside production builds", "Simplification Rule"): self.assertIn(section, decisions)
        self.assertNotIn('printf \'%s\' "$body" > "$STATUS_FILE"', restic)
        self.assertIn("refusing to create a new log", restic)
        self.assertIn("-mmin +10080", restic)
        self.assertIn('reason="${CURRENT_STEP:-backup} (exit ${FAIL_EXIT:-$rc})"', restic)
        self.assertIn('send_telegram "Task Failed: $reason"', restic)
        self.assertIn("docs/recurring_issues.md", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_security_randomness_uses_operating_system_entropy(self) -> None:
        production = "\n".join(path.read_text(encoding="utf-8") for path in (*sorted((ROOT / "scripts").rglob("*.sh")), ROOT / "scripts/ci/cloudflare_ranges.py"))
        forbidden = re.compile(r"\$RANDOM|random\.(?:random|randint|randrange|choice|choices)|uuid\.uuid1|openssl\s+rand")
        self.assertIsNone(forbidden.search(production))
        performance = (ROOT / "tests/performance.py").read_text(encoding="utf-8")
        self.assertIn("secrets.token_hex", performance)
        self.assertNotRegex(performance, r"uuid\.uuid1|random\.(?:random|randint|randrange)")

    def test_env_docs_match_examples(self) -> None:
        example = (ROOT / ".env.example").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        tuning = {"BACKUP_MAX_AGE", "BACKUP_MAX_USAGE_PERCENT", "RESTIC_LOG_DIR", "RESTIC_LOG_MAX_BYTES", "RESTIC_LOG_DIR_MAX_BYTES", "RESTIC_QUICK_TIMEOUT", "RESTIC_LONG_TIMEOUT", "VERIFY_SUBSET", "VERIFY_RETRY_LOCK", "SUPERVISE_RESTART_DELAY"}
        for name in tuning: self.assertIn(f"{name}=", example); self.assertIn(name, readme)
        for required in ("RESTORE_CONFIRM=yes", "restore-pending", "config.json", "runtime_smoke.py"): self.assertIn(required, readme)

    def test_tracked_content_is_clean(self) -> None:
        paths = tracked_files()
        self.assertTrue(paths, "no tracked files found")
        for path in paths:
            self.assertTrue(not path.is_symlink() and path.is_file(), "expected a regular tracked file")
            self.assertEqual(scan_for_sensitive_data(str(path.relative_to(ROOT))), [])
            self.assertEqual(scan_for_sensitive_data(path.read_bytes().decode(errors="replace")), [])

    def test_quality_budgets_do_not_regress(self) -> None:
        budgets = {"README.md": 150, ".env.example": 48, "scripts/container/restic.sh": 520, "scripts/ci/automation_health.py": 190, "scripts/ci/cloudflare_ranges.py": 200, "scripts/ci/validate_action_pin_update.py": 140}
        for path, limit in budgets.items():
            self.assertLessEqual(len((ROOT / path).read_text(encoding="utf-8").splitlines()), limit, path)
        test_lines = sum(len(p.read_text(encoding="utf-8").splitlines()) for p in (ROOT / "tests").iterdir() if p.is_file())
        self.assertLessEqual(test_lines, 5140, f"tests grew to {test_lines} lines")
        for removed in ("selftest.sh", "image_selftest.sh", "lib.sh"): self.assertFalse((ROOT / "tests" / removed).exists())

    def test_access_log_filters_and_probe_inputs(self) -> None:
        caddy = (ROOT / "config/Caddyfile").read_text(encoding="utf-8")
        with (mock.patch.object(runtime_smoke, "probe_code", return_value="200") as probe,
              mock.patch.object(runtime_smoke, "access_log", return_value=""),
              mock.patch.object(runtime_smoke.time, "sleep"), mock.patch.object(runtime_smoke, "suite")):
            self.assertRaisesRegex(SystemExit, "missing", runtime_smoke.check_access_log, "container")
        direct, forwarded = probe.call_args_list
        self.assertIn(f"CF-Connecting-IP: {runtime_smoke.CF_CONNECTING_IP}", direct.args)
        query = parse_qs(urlsplit(forwarded.args[1]).query)
        self.assertEqual(set(query), {"token", "email"})
        self.assertEqual(query["email"], [query["token"][0] + "@example.invalid"])
        sent = {arg.partition(":")[0].lower() for arg in forwarded.args[2:]}
        for header in ("Authorization", "Cookie", "Proxy-Authorization", "X-Api-Key", "X-Auth-Token",
                       "Cf-Access-Jwt-Assertion", "X-Forwarded-For", "X-Real-Ip", "Fly-Client-Ip", "Referer"):
            self.assertIn(f"request>headers>{header} delete", caddy)
            self.assertIn(header.lower(), sent)
        self.assertIn('request>uri regexp "\\?.*$" "?redacted"', caddy)

    def test_log_probes_need_distinct_complete_records(self) -> None:
        def record(marker, **changes):
            request = dict(headers={"X-Log-Probe": ["now-" + marker]}, uri="/api/config", remote_ip="local", client_ip="local")
            return "access\t" + json.dumps(dict(request=request | changes, status=200)) + "\n"

        direct = record("direct")
        forwarded = record("forwarded", uri="/api/config?redacted", client_ip=runtime_smoke.FLY_CLIENT_IP)
        valid = direct + forwarded
        stale = valid.replace("now-", "prior-")
        protected = {"cookie": "fixture-cookie", "query": "fixture-query"}
        runtime_smoke.verify_log_probes(stale + valid, "now-", protected)
        for log in ("", stale, direct, forwarded, valid + direct, direct + record("other"), valid + "fixture-cookie",
                    record("direct", client_ip="other") + forwarded, valid.replace("local", runtime_smoke.CF_CONNECTING_IP),
                    valid + "fixture-query", record("direct", client_ip="", remote_ip="") + forwarded,
                    valid.replace("?redacted", ""), valid.replace("200", "502"), valid.replace("direct", "stale"),
                    direct + record("forwarded", uri="/api/config?redacted"),
                    record("direct", client_ip=runtime_smoke.CF_CONNECTING_IP) + forwarded,
                    valid.replace('"X-Log-Probe":', '"Cookie": ["masked"], "X-Log-Probe":')):
            with self.subTest(size=len(log)), self.assertRaises(ValueError):
                runtime_smoke.verify_log_probes(log, "now-", protected)

    def test_failed_log_read_cannot_supply_partial_evidence(self) -> None:
        failed = subprocess.CompletedProcess([], 1, "partial output", "diagnostic")
        with mock.patch.object(runtime_smoke, "docker", return_value=failed):
            self.assertRaisesRegex(SystemExit, "^container logs unavailable$", runtime_smoke.access_log, "container")

    def test_files_are_executable_only_when_they_are_commands(self) -> None:
        for path in tracked_files():
            mode = path.stat().st_mode
            script_roots = (ROOT / "scripts", ROOT / "tests")
            if path.suffix == ".sh" and any(path.is_relative_to(root) for root in script_roots) and path.name != "lib.sh":
                self.assertTrue(mode & stat.S_IXUSR, path)
            if path.suffix in {".md", ".yml", ".yaml", ".toml"}:
                self.assertFalse(mode & stat.S_IXUSR, path)


class PerformanceHarnessTest(unittest.TestCase):
    def result(self, median: float, name: str = "scenario") -> performance.Result:
        return performance.summarize(name, [performance.Sample(median, 1)], 200, 2)

    def test_baseline_drift_gate_has_a_real_boundary(self) -> None:
        for baseline, boundary in ((100, 110), (8, 10)):
            self.assertTrue(performance.apply_baseline(self.result(boundary), {"scenario": baseline}).passed)
            self.assertFalse(performance.apply_baseline(self.result(boundary + 0.01), {"scenario": baseline}).passed)
        with self.assertRaisesRegex(ValueError, "missing scenario"):
            performance.apply_baseline(self.result(1), {})

    def test_missing_or_zero_memory_measurements_fail_closed(self) -> None:
        self.assertEqual(performance.parse_docker_memory("12.5MiB / 256MiB"), 13_107_200)
        invalid = ("", "0B / 1GiB", "not-a-measurement", "N/A / 1GiB", " / 2MiB", "-1B", "1BB", "1B\n2B")
        for output in invalid:
            with self.subTest(output=output), self.assertRaisesRegex(ValueError, "memory value"):
                performance.parse_docker_memory(output)
        for changes in ({"peak_bytes": 0}, {"peak_bytes": True}, {"peak_bytes": 1.5},
                        {"median_ms": float("inf")}, {"median_ms": True}, {"p95_ms": 0.1},
                        {"baseline_median_ms": float("nan")}):
            self.assertFalse(replace(self.result(1), **changes).passed, changes)

    def test_json_baselines_require_unique_names_and_positive_finite_numbers(self) -> None:
        path = mock.Mock(spec=Path)
        metadata = performance.baseline_metadata(7)
        for key in ("script_version", "python", "sqlite", "machine", "system", "cpu_count", "samples",
                    "fixture_rows", "payload_bytes", "log_kib", "cidr_bytes"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "metadata mismatch"):
                mismatch = metadata | {key: f"{metadata[key]}!"}
                path.read_text.return_value = json.dumps({"metadata": mismatch, "medians_ms": {"a": 1}})
                performance.load_baseline(path, 7)
        invalid = ("true", "false", "null", '"1"', "0", "-1", "NaN", "Infinity", "-Infinity", "1e400", "9" * 400)
        documents = ['{"a":' + value + '}' for value in invalid]
        for document in [*documents, "[]", "{}", '{" ":1}', '{"a":1,"a":2}']:
            with self.subTest(document=document), self.assertRaises(ValueError):
                path.read_text.return_value = '{"metadata":' + json.dumps(metadata) + ',"medians_ms":' + document + '}'
                performance.load_baseline(path, 7)

    def test_invalid_samples_cannot_hide_in_aggregates(self) -> None:
        valid = performance.Sample(5, 100)
        for value in (True, 0, -1, float("nan"), float("inf"), None):
            with self.subTest(count=value), self.assertRaises(ValueError):
                performance.measure(lambda: None, value)
            for field in ("elapsed_ms", "peak_bytes"):
                samples = [valid, replace(valid, **{field: value}), valid]
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    performance.summarize("scenario", samples, 10, 200)

    def test_timing_excludes_tracing_and_cleanup(self) -> None:
        events = []

        def operation():
            events.append("profile" if tracemalloc.is_tracing() else "run")
            return bytearray(4096)

        def clock():
            events.append("clock")
            return len(events) * 1_000_000

        with mock.patch.object(time, "perf_counter_ns", clock):
            samples = performance.measure(operation, 5, cleanup=lambda: events.append("clean"))
        timed = ["clock", "run", "clock", "clean"] * 5
        self.assertEqual(events, ["run", "clean"] * 2 + timed + ["profile", "clean"] * 5)
        self.assertEqual([sample.elapsed_ms for sample in samples], [2] * 5)
        self.assertTrue(all(sample.peak_bytes >= 4096 for sample in samples))

    def test_profile_error_stops_tracing(self) -> None:
        with mock.patch.object(tracemalloc, "get_traced_memory", side_effect=OSError), self.assertRaises(OSError):
            performance.measure(lambda: None, 5)
        self.assertFalse(tracemalloc.is_tracing())

    def test_container_failures_still_remove_the_container(self) -> None:
        for output in ("0.010", "0.010\nN/A / 1GiB", "NaN\n1B", "0.010\n0B"):
            with self.subTest(output=output), mock.patch.object(performance, "docker", return_value=output) as docker:
                with self.assertRaises(ValueError):
                    performance.benchmark_log_trim("image", 1)
                self.assertEqual(docker.call_args.args[:2], ("rm", "-fv"))
        timeout = subprocess.TimeoutExpired("docker", 15)
        removed = subprocess.CompletedProcess([], 0, "")
        with mock.patch.object(subprocess, "run", side_effect=[timeout, removed]) as run:
            with self.assertRaisesRegex(RuntimeError, "exceeded"):
                performance.benchmark_readiness("image", 1)
            self.assertEqual(run.call_args.args[0][:3], ["docker", "rm", "-fv"])

    def test_failed_run_preserves_previous_baseline(self) -> None:
        names = ("cidr", "sqlite", "isolated_restore", "readiness", "log_trim")
        benchmarks = {f"benchmark_{name}": mock.Mock(return_value=self.result(2.5, name)) for name in names}
        benchmarks["benchmark_log_trim"].side_effect = [self.result(201), self.result(1), self.result(1, "log_trim")]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "baseline.json"
            path.write_text('{"previous":12}', encoding="utf-8")
            with (
                mock.patch.multiple(performance, **benchmarks),
                mock.patch.object(shutil, "which", return_value="docker"),
                mock.patch("sys.argv", ["performance.py", "image", "--samples", "9", "--write-baseline", str(path)]),
                mock.patch("sys.stdout", io.StringIO()),
            ):
                self.assertEqual(performance.main(), 1)
                with mock.patch.object(Path, "replace", side_effect=OSError), self.assertRaises(OSError):
                    performance.main()
                self.assertEqual(json.loads(path.read_text()), {"previous": 12})
                with self.assertRaisesRegex(ValueError, "legacy.*--write-baseline"):
                    performance.load_baseline(path)
                self.assertEqual(performance.main(), 0)
            self.assertEqual(performance.load_baseline(path, 9), dict.fromkeys(names, 2.5) | {"log_trim": 1})

    def test_sqlite_restore_fixture_is_self_contained(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vaultwarden-audit-", dir=os.environ.get("TMPDIR", "/tmp")) as temporary:
            source = Path(temporary) / "source.sqlite3"
            restored = Path(temporary) / "restored.sqlite3"
            performance.build_database(source)
            shutil.copyfile(source, restored)
            self.assertFalse(Path(f"{source}-wal").exists())
            with closing(sqlite3.connect(f"file:{restored}?mode=ro", uri=True)) as connection:
                self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(connection.execute("SELECT count(*) FROM audit").fetchone(), (4096,))

    def test_baseline_files_are_confined_to_temporary_storage(self) -> None:
        with tempfile.NamedTemporaryFile(prefix="vaultwarden-audit-", suffix=".json") as temporary:
            self.assertEqual(performance.require_temporary_path(Path(temporary.name)).name, Path(temporary.name).name)
        with self.assertRaisesRegex(ValueError, "temporary directory"):
            performance.require_temporary_path(ROOT / "baseline.json")


if __name__ == "__main__":
    unittest.main()
