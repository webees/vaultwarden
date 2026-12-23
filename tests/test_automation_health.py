#!/usr/bin/env python3
"""Behavioral checks for scheduled workflow health and bounded recovery."""

import io
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from itertools import product
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
with mock.patch.object(sys, "path", [str(ROOT / "scripts/ci"), *sys.path]):
    import automation_health as health

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
TITLE = "Dependency watchdog"
ACTIONS = "repos/owner/repository/actions"


def run(**fields):
    return dict(id=1, status="completed", conclusion="success", event="schedule",
                created_at="2026-10-29T11:00:00Z", display_title=TITLE, head_branch="main") | fields


def job(name="check", conclusion="success", status="completed"):
    return {"name": name, "status": status, "conclusion": conclusion}


class AutomationHealthTest(unittest.TestCase):
    def check(self, runs, *, jobs=None, workflow="workflow.yml", name="check", age=7200,
              title=None, state="active", dispatches=None, manual_jobs=None):
        target = f"{ACTIONS}/workflows/{workflow}"
        payloads = {target: {"state": state}}
        for event, rows in (("schedule", runs), ("workflow_dispatch", dispatches)):
            if rows is not None:
                path = f"{target}/runs?event={event}&branch=main&per_page=100"
                payloads[path] = {"workflow_runs": rows[:100], "total_count": len(rows)}
        for run_id, items in {1: [job()] if jobs is None else jobs, **(manual_jobs or {})}.items():
            if isinstance(items, list):
                items = [{"run_id": run_id} | row if isinstance(row, dict) else row for row in items]
            payloads[f"{ACTIONS}/runs/{run_id}/jobs?per_page=100"] = dict(jobs=items, total_count=len(items))
        return health.check_workflow("owner/repository", workflow, name, age, display_title=title, now=NOW, api=payloads.pop)

    def test_active_needs_a_recent_completed_success(self):
        for status in ("queued", "in_progress", "pending", "requested", "waiting"):
            active = run(id=2, status=status, conclusion=None)
            with self.subTest(status=status):
                self.assertEqual(self.check([active, run()], age=3600)[0], 0)
                stuck = dict(active, created_at="2026-10-29T09:59:59Z")
                self.assertEqual(self.check([run(), stuck, dict(active, id=3)])[0], health.UNHEALTHY)
                self.assertEqual(self.check([run(), stuck], title=TITLE, age=7201)[0], health.HEALTHY)
                recent = dict(active, created_at="2026-10-29T12:00:00Z")
                for rows, age in (([active], 7200), ([active], 60), ([run(), active], 60), ([run(), recent], 60)):
                    self.assertEqual(self.check(rows, age=age, dispatches=[])[0], health.UNHEALTHY)

    def test_latest_exact_natural_schedule_wins(self):
        self.assertEqual(self.check([], state="disabled_inactivity")[0], 1)
        ignored = [run(event="workflow_dispatch"), run(display_title=TITLE + " ")]
        self.assertEqual(self.check(ignored, title=TITLE, dispatches=[])[0], health.STALE)
        page = [run(id=i, display_title="Nightly cleanup") for i in range(2, 102)]
        self.assertEqual(self.check(page, title=TITLE, dispatches=[])[0], health.STALE)
        self.assertEqual(self.check([run(), *page], title=TITLE)[0], health.HEALTHY)
        with self.assertRaisesRegex(health.HealthError, "incomplete schedule history"):
            self.check([*page, run(status="queued", conclusion=None)], title=TITLE, dispatches=[])

    def test_recovery_once_since_last_schedule_or_first_run(self):
        manual = run(id=3, event="workflow_dispatch", display_title="Manual maintenance")
        for runs in ([], [run()]):
            self.assertEqual(self.check(runs, age=60, dispatches=[])[0], health.STALE)
            for state in ("failure", "success", "cancelled"):
                status, message = self.check(runs, age=60, dispatches=[manual | {"conclusion": state}])
                self.assertEqual(status, health.UNHEALTHY)
                self.assertIn("already dispatched", message)
        ignored = [manual | {"head_branch": "dev"}, manual | {"event": "push"},
                   manual | {"created_at": "2026-10-29T10:59:59Z"}]
        self.assertEqual(self.check([run()], age=60, dispatches=ignored)[0], health.STALE)
        self.assertRaises(health.HealthError, self.check, [], dispatches=[dict(manual, created_at="bad")])

    def test_only_verified_maintenance_leaves_dependency_recovery_available(self):
        manual = run(id=2, event="workflow_dispatch")
        later = manual | {"id": 3, "created_at": "2026-10-29T11:45:00Z"}
        idle = [job("dependabot_automerge", "skipped"), job("notify_failure", "skipped")]
        skip = job("check", "skipped")
        audit = [skip, job("production_audit"), job("fly_operation", "skipped"), *idle]
        operation = [skip, job("fly_operation"), job("production_audit", "skipped"), *idle]
        scheduled = [job(), job("fly_operation"), job("production_audit"), *idle]
        options = dict(workflow="dependency_updates.yml", age=60, jobs=scheduled)
        invalid = ([job()], [job(conclusion="failure")], [job(), *operation[1:]], [skip, *scheduled[1:]],
                   scheduled, [dict(skip, run_id=1), *operation[1:]], [skip], operation[1:], operation + [skip], [])
        cases = [(operation, health.STALE)] + [(rows, health.UNHEALTHY) for rows in invalid]
        for runs, (first, expected) in product(([], [run()]), cases):
            status, _ = self.check(runs, dispatches=[manual, later], manual_jobs={2: first, 3: audit}, **options)
            self.assertEqual(status, expected, (runs, first))
        active = dict(manual, status="queued", conclusion=None)
        self.assertEqual(self.check([], dispatches=[active], **options)[0], health.UNHEALTHY)
        failed = [skip, job("fly_operation", "failure"), job("production_audit", "skipped")]
        for notice, expected in (("success", health.STALE), ("failure", health.UNHEALTHY)):
            jobs = failed + [idle[0], job("notify_failure", notice)]
            status, _ = self.check([], dispatches=[manual | {"conclusion": "failure"}], manual_jobs={2: jobs}, **options)
            self.assertEqual(status, expected)
        for payload in ({"total_count": 6, "jobs": operation}, {"jobs": []}):
            self.assertRaises(health.HealthError, health.records, payload, "jobs")
        page = [dict(manual, id=i, created_at="2026-10-29T10:00:00Z") for i in range(2, 103)]
        self.assertEqual(self.check([run()], dispatches=page, **options)[0], health.STALE)
        with self.assertRaisesRegex(health.HealthError, "incomplete dispatch history"):
            self.check([], dispatches=page, manual_jobs={i: audit for i in range(2, 103)}, **options)

    def test_unproven_outcomes_neither_suppress_nor_recover(self):
        outcomes = ("success", "failure", "cancelled", "skipped", "timed_out")
        for age, outcome in product((60, 7200), outcomes):
            invalid = [[], [job("other")], [job(), job()], [job(status="queued")]]
            invalid.extend([job(conclusion=s)] for s in (*outcomes, "unknown") if s != outcome)
            invalid.extend([dict(job(conclusion=outcome), run_id=i)] for i in (2, "1", True, 1.0, None))
            for jobs in invalid:
                status, _ = self.check([run(conclusion=outcome)], age=age, jobs=jobs, dispatches=[])
                self.assertEqual(status, health.UNHEALTHY, (age, outcome, jobs))

    def assert_schedules(self, workflow, names, valid):
        options = dict(workflow=workflow, name=names[0])
        for states in product(("success", "failure", "skipped"), repeat=len(names)):
            jobs = [job(name, state) for name, state in zip(names, states)]
            for outcome, code in (("success", health.HEALTHY), ("failure", health.TARGET_FAILED)):
                expected = code if valid.get(states) == outcome else health.UNHEALTHY
                status, _ = self.check([run(conclusion=outcome)], jobs=jobs, **options)
                self.assertEqual(status, expected, (options, states, outcome))

    def test_dependency_schedule_requires_all_jobs_and_notified_failures(self):
        ok, fail, skip = "success", "failure", "skipped"
        names = ("check", "production_audit", "fly_operation", "dependabot_automerge", "notify_failure")
        valid = {(*s, skip, ok): fail for s in product((ok, fail), repeat=3) if fail in s}
        valid[ok, ok, ok, skip, skip] = ok
        self.assert_schedules("dependency_updates.yml", names, valid)
        for states, outcome in valid.items():
            jobs = [job(name, state) for name, state in zip(names, states)]
            invalid = [jobs[:i] + jobs[i + 1:] for i in range(len(jobs))]
            invalid.append([*jobs[:-1], dict(jobs[-1], run_id=2)])
            for bad in (*invalid, jobs + [jobs[-1]], jobs + [job("extra")]):
                self.assertEqual(self.check([run(conclusion=outcome)], jobs=bad, workflow="dependency_updates.yml")[0], 1)

    def test_build_and_cleanup_failures_have_separate_reporting(self):
        ok, fail, skip = "success", "failure", "skipped"
        names = ("rebuild_check", "build", "deploy")
        self.assert_schedules("build_and_deploy.yml", names, {
            (ok, ok, ok): ok, (ok, ok, skip): ok, (ok, skip, skip): ok,
            (fail, skip, skip): fail, (ok, fail, skip): fail, (ok, ok, fail): fail,
        })
        for jobs in ([job("rebuild_check")], [job("rebuild_check"), job("deploy", fail)]):
            options = dict(workflow="build_and_deploy.yml", name="rebuild_check", jobs=jobs, age=60)
            self.assertEqual(self.check([run(conclusion=fail)], **options)[0], health.UNHEALTHY)
        names = ("cleanup", "dependency_watchdog")
        valid = {(ok, skip): ok, (fail, skip): fail}
        for pair, window in ((names, ok), (names[::-1], skip)):
            self.assert_schedules("ghcr_cleanup.yml", pair, valid)
            current = {(*s, window): result for s, result in valid.items()}
            self.assert_schedules("ghcr_cleanup.yml", (*pair, "registry_window"), current)
        options = dict(workflow="ghcr_cleanup.yml", name="cleanup", jobs=[job("cleanup", fail), job(names[1], skip)])
        self.assertEqual(self.check([run(conclusion=fail)], age=60, dispatches=[], **options)[0], health.STALE)

    def test_malformed_responses_fail_closed(self):
        for invalid in ("bad", run(id=True), run(id=0), run(status="mystery"), run(status=[]),
                        run(conclusion=None), run(status="queued"), run(created_at="yesterday"),
                        run(created_at="2026-10-29T13:00:00Z"), run(event=None), run(display_title=1)):
            for title in (None, "Nightly cleanup"):
                with self.subTest(invalid=invalid, title=title), self.assertRaises(health.HealthError):
                    self.check([invalid], title=title, dispatches=[])
        for options in ({"jobs": "bad"}, {"jobs": [None]}, {"state": {}}, {"title": 1}, {"title": ""}):
            self.assertRaises(health.HealthError, self.check, [run()], **options)
        other = run(display_title="Nightly cleanup")
        for runs in ([run(), run()], [run(), other], [other, run()], [other, other], [dict(other, id=None)],
                     "bad", [run(head_branch="dev")], [run(head_branch=None)]):
            self.assertRaises(health.HealthError, self.check, runs, title=TITLE, dispatches=[])

    def test_api_retries_only_timed_out_reads(self):
        timeout = subprocess.TimeoutExpired([], 20, output=b'{"stale":true}')
        failed = subprocess.CalledProcessError(1, [], stderr=b"sensitive diagnostic")
        for replies, reason in (([failed], "request failed"), ([OSError()], "request failed"),
                                ([b"invalid"], "returned invalid JSON"), ([timeout, timeout], "request could not complete")):
            with mock.patch.object(subprocess, "check_output", side_effect=[*replies, b"{}"]) as read:
                self.assertRaisesRegex(health.HealthError, f"^GitHub API {reason}$", health.gh_api, ACTIONS)
                self.assertEqual(read.call_count, len(replies))
        with mock.patch.object(subprocess, "check_output", side_effect=[timeout, b'{"fresh":true}']) as read:
            self.assertEqual(health.gh_api(ACTIONS), {"fresh": True})
            self.assertEqual(read.call_args_list, [mock.call(["gh", "api", ACTIONS], timeout=t, stderr=subprocess.DEVNULL)
                                                   for t in (20, 5)])

    def test_invalid_invocation_is_rejected(self):
        valid = dict(repository="owner/repository", workflow="test.yml", job="check", max_age_seconds=1)
        for invalid in ({"repository": "owner"}, {"workflow": "../workflow.yml"}, {"job": ""},
                        {"max_age_seconds": 0}, {"max_age_seconds": -1}, {"max_age_seconds": True},
                        {"now": NOW.replace(tzinfo=None)}):
            self.assertRaises(health.HealthError, health.check_workflow, **(valid | invalid), api=self.fail)

    @mock.patch.object(health, "datetime", wraps=datetime)
    def test_cli_exit_codes_use_the_time_after_the_schedule_read(self, clock):
        def responses():
            rows = [run(id=2, created_at="2026-10-29T09:00:00Z"), run(conclusion="failure")]
            yield json.dumps({"state": "active"})
            clock.now.return_value = NOW
            yield json.dumps(dict(total_count=len(rows), workflow_runs=rows))
            yield json.dumps(dict(total_count=1, jobs=[dict(job(conclusion="failure"), run_id=1)]))
            yield json.dumps(dict(total_count=0, workflow_runs=[]))

        args = ["--workflow", "workflow.yml", "--job", "check", "--repository", "owner/repository", "--display-title", TITLE]
        for age, code, reason in ((3600, 4, "scheduled run failed"), (3599, 3, "has no recent scheduled run")):
            clock.now.return_value = NOW.replace(hour=10)
            with mock.patch("subprocess.check_output", side_effect=responses()), mock.patch("sys.stderr", io.StringIO()) as err:
                self.assertEqual(health.main([*args, "--max-age", str(age)]), code)
                self.assertEqual(err.getvalue(), f"workflow.yml {reason}\n")

    def step(self, name, stubs, **env):
        workflow = ROOT / ".github/workflows/ghcr_cleanup.yml"
        step = workflow.read_text().split(f"- name: {name}\n", 1)[1].split("        run: |\n", 1)[1]
        script = step.split("\n\n      - name:", 1)[0]
        return subprocess.run(["/bin/bash", "-c", f"{stubs}\n{script}"], text=True, capture_output=True,
                              env=dict(env, PATH=os.environ["PATH"], GITHUB_REPOSITORY="owner/repository"), timeout=10)

    def test_watchdog_checks_both_targets_even_after_failure(self):
        stubs = """timeout() {
            echo "$2 $5"
            [[ $2 == gh ]] && return "$DISPATCH"
            [[ $2 == python3 && $5 == build_and_deploy.yml ]] && return "$BUILD"
            [[ $2 == python3 && $5 == dependency_updates.yml ]] && return "$DEPS"
            exit 2
        }"""
        for build, deps, dispatch, expected in ((1, 0, 0, 1), (4, 4, 0, 0), (0, 124, 0, 1),
                                                 (3, 3, 1, 1), (3, 0, 0, 0), (0, 3, 1, 1)):
            result = self.step("Restart stale automations", stubs, BUILD=str(build), DEPS=str(deps), DISPATCH=str(dispatch))
            self.assertEqual(result.returncode, expected, result.stderr)
            self.assertIn("python3 dependency_updates.yml", result.stdout)
            self.assertEqual(result.stdout.count("gh "), (build == 3) + (deps == 3))

    def cleanup_requests(self, artifacts, caches, *, fail="", expected=()):
        stubs = '''date() { echo 2026-10-24T00:00:00Z; }
        timeout() {
            case "$*" in
                *--method*) echo "$6" >&2; test "$FAIL" != delete ;;
                *actions/artifacts*) printf '%s' "$ARTIFACTS"; test "$FAIL" != artifacts ;;
                *actions/caches*) printf '%s' "$CACHES"; test "$FAIL" != caches ;;
                *) exit 2 ;;
            esac
        }'''
        def pages(key, rows):
            return rows if isinstance(rows, str) else "\n".join(
                json.dumps({key: page, "total_count": len(rows)}) for page in (rows[:2], rows[2:]))

        result = self.step("Remove stale Actions artifacts and build caches", stubs, FAIL=fail,
                           ARTIFACTS=pages("artifacts", artifacts), CACHES=pages("actions_caches", caches))
        deletes = [line for line in result.stderr.splitlines() if line.startswith("repos/")]
        self.assertEqual(deletes, [f"repos/owner/repository/actions/{path}" for path in expected])
        return result.returncode

    def test_cleanup_executes_only_stale_build_assets(self):
        artifacts = [dict(id=i, name=name, expired=i == 12, created_at="2026-10-28T00:00:00Z")
                     for i, name in enumerate(("old.dockerbuild", "expired.dockerbuild", "fresh.dockerbuild", "report.zip"), 11)]
        old = dict(id=21, ref="refs/heads/main", key="buildkit-old", last_accessed_at="2026-10-20T00:00:00.1Z")
        rows = [old, dict(old, id=22, last_accessed_at="2026-10-28T00:00:00Z"), dict(old, id=23, key="index-buildkit-old"),
                dict(old, id=24, key="other"), dict(old, id=25, ref="refs/heads/dev"), dict(old, id=26, last_accessed_at="2026-10-24T00:00:00Z")]
        expected = ("artifacts/11", "artifacts/12", "artifacts/13", "caches/21", "caches/23")
        self.assertEqual(self.cleanup_requests(artifacts, rows, expected=expected), 0)
        self.assertEqual(self.cleanup_requests([], []), 0)
        self.assertEqual(self.cleanup_requests([dict(artifacts[0], id=3.0)], [], expected=["artifacts/3"]), 0)
        self.assertNotEqual(self.cleanup_requests(artifacts, rows, fail="delete", expected=expected[:1]), 0)

    def test_cache_selection_validates_before_any_deletion(self):
        artifact = dict(id=1, name="old.dockerbuild")
        cache = dict(id=1, ref="refs/heads/main", key="buildkit-old", last_accessed_at="2026-10-20T00:00:00Z")
        for stamp in ("2026-02-30T00:00:00Z", "", None):
            self.assertNotEqual(self.cleanup_requests([artifact], [cache, dict(cache, id=3, last_accessed_at=stamp)]), 0)
        for bad in ("", "{}", '{"total_count":0} {"total_count":0,"artifacts":[],"actions_caches":[]}',
                    '{"total_count":1,"artifacts":[],"actions_caches":[]}',
                    '{"total_count":0,"artifacts":{},"actions_caches":{}}'):
            self.assertNotEqual(self.cleanup_requests(bad, [cache]), 0)
            self.assertNotEqual(self.cleanup_requests([artifact], bad), 0)
        for value in ("invalid", "3", "3 4", 0, -1, 1.5, 2**53, True, None, 1):
            self.assertNotEqual(self.cleanup_requests([artifact, dict(artifact, id=value)], [cache]), 0)
            self.assertNotEqual(self.cleanup_requests([artifact], [cache, dict(cache, id=value)]), 0)
        for failure in ("artifacts", "caches"):
            self.assertNotEqual(self.cleanup_requests([artifact], [cache], fail=failure), 0)

if __name__ == "__main__":
    unittest.main()
