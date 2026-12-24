#!/usr/bin/env python3
"""Check natural workflow runs and authorize at most one recovery per stale interval."""

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

HEALTHY, UNHEALTHY, STALE, TARGET_FAILED = 0, 1, 3, 4
ACTIVE_STATUSES = ("queued", "in_progress", "pending", "requested", "waiting")


class HealthError(ValueError):
    """Health could not be established."""


def gh_api(path: str) -> object:
    for timeout in (20, 5):
        try:
            return json.loads(subprocess.check_output(["gh", "api", path], timeout=timeout, stderr=subprocess.DEVNULL))
        except subprocess.TimeoutExpired:
            continue
        except (OSError, subprocess.CalledProcessError):
            raise HealthError("GitHub API request failed") from None
        except (json.JSONDecodeError, UnicodeError):
            raise HealthError("GitHub API returned invalid JSON") from None
    raise HealthError("GitHub API request could not complete")


def records(payload: object, key: str) -> list[dict]:
    items = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(items, list) or not all(isinstance(row, dict) for row in items):
        raise HealthError(f"invalid {key} response")
    count = payload.get("total_count")
    if type(count) is not int or len(items) != (count if key == "jobs" else min(count, 100)):
        raise HealthError(f"inconsistent {key} count")
    return items


def require_text(value: object, field: str, pattern: str | None = None) -> str:
    if not isinstance(value, str) or not value.strip() or (pattern and not re.fullmatch(pattern, value)):
        raise HealthError(f"invalid {field}")
    return value


def run_details(run: dict, now: datetime) -> tuple[datetime, str | None]:
    stamp = require_text(run.get("created_at"), "run creation time", r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
    try:
        created = datetime.fromisoformat(stamp[:-1]).replace(tzinfo=timezone.utc)
    except ValueError as error:
        raise HealthError("invalid run creation time") from error
    if created > now:
        raise HealthError("workflow run is in the future")
    if run.get("status") == "completed":
        return created, require_text(run.get("conclusion"), "run conclusion")
    if run.get("status") not in ACTIVE_STATUSES or run.get("conclusion", "") is not None:
        raise HealthError("invalid run status or conclusion")
    return created, None


def matching_runs(api, target: str, event: str, now: datetime | None, *, title=None, since=None):
    payload = api(f"{target}/runs?event={event}&branch=main&per_page=100")
    current = now or datetime.now(timezone.utc)
    seen, history, oldest = set(), [], current
    for run in records(payload, "workflow_runs"):
        if require_text(run.get("event"), "event") != event:
            continue
        branch = require_text(run.get("head_branch"), "branch")
        if branch != "main" and event == "workflow_dispatch":
            continue
        run_id = run.get("id")
        if branch != "main" or type(run_id) is not int or run_id <= 0 or run_id in seen:
            raise HealthError("invalid branch or workflow run id")
        seen.add(run_id)
        created, outcome = run_details(run, current)
        oldest = min(oldest, created)
        name = require_text(run.get("display_title"), "run title") if event != "workflow_dispatch" else None
        if title is None or name == title:
            history.append((created, run_id, outcome, run.get("run_attempt")))
    history.sort(reverse=True)
    incomplete = not history if event == "schedule" else since is None or oldest >= since
    if payload["total_count"] > 100 and incomplete:
        raise HealthError(f"incomplete {event.removeprefix('workflow_')} history")
    return current, history if since is None else [row for row in history if row[0] >= since]


def verified_jobs(payload, run_id: int, workflow: str, job: str, conclusion: str, *, maintenance=False) -> bool:
    results = {}
    for item in records(payload, "jobs"):
        name = require_text(item.get("name"), "job name")
        if (type(item.get("run_id")) is not int or item["run_id"] != run_id or
                name in results or item.get("status") != "completed"):
            return False
        results[name] = item.get("conclusion")
    if workflow == "dependency_updates.yml":
        notice = "success" if conclusion == "failure" or job == "notify_failure" else "skipped"
        if results.pop("notify_failure", None) != notice or results.pop("dependabot_automerge", None) != "skipped":
            return False
        if results.keys() != {"check", "production_audit", "fly_operation"}:
            return False
        if job != "check":
            return job == "notify_failure" and conclusion == "success" and all(s == "skipped" for s in results.values())
        if maintenance:
            pair = results["fly_operation"], results["production_audit"]
            return results["check"] == "skipped" and pair in ((conclusion, "skipped"), ("skipped", conclusion))
        states = results.values()
        return all(s in ("success", "failure") for s in states) and ("failure" in states) == (conclusion == "failure")
    if workflow == "ghcr_cleanup.yml":
        expected = dict(cleanup="skipped", dependency_watchdog="skipped")
        if job not in expected:
            return False
        expected[job] = conclusion
        return results in (expected, dict(expected, registry_window="success" if job == "cleanup" else "skipped"))
    if workflow == "build_and_deploy.yml":
        stages = ("rebuild_check", "build", "deploy")
        return job == stages[0] and len(results) == 3 and tuple(map(results.get, stages)) in (
            (conclusion, "skipped", "skipped"), ("success", conclusion, "skipped"), ("success", "success", conclusion))
    return results == {job: conclusion}


def check_workflow(repository: str, workflow: str, job: str, max_age_seconds: int, *,
                   display_title: str | None = None, now: datetime | None = None, api=gh_api) -> tuple[int, str]:
    require_text(repository, "repository", r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
    require_text(workflow, "workflow", r"[A-Za-z0-9_.-]+\.ya?ml")
    if type(max_age_seconds) is not int or max_age_seconds <= 0:
        raise HealthError("invalid max age")
    require_text(job, "job")
    if display_title is not None:
        require_text(display_title, "display title")
    if now is not None and (not isinstance(now, datetime) or now.utcoffset() is None):
        raise HealthError("current time must include a timezone")
    actions = f"repos/{repository}/actions"
    target = f"{actions}/workflows/{workflow}"
    metadata = api(target)
    if require_text(metadata.get("state") if isinstance(metadata, dict) else None, "workflow state") != "active":
        return UNHEALTHY, f"{workflow} is not active"
    current, history = matching_runs(api, target, "schedule", now, title=display_title)
    if history:
        created, run_id, outcome, attempt = next((r for r in history if r[2]), (None,) * 4)
        if outcome not in ("success", "failure"):
            return UNHEALTHY, f"{workflow} has no conclusive scheduled result"
        stale = (current - created).total_seconds() > max_age_seconds
        if any(not r[2] and (stale or (current - r[0]).total_seconds() > max_age_seconds) for r in history):
            return UNHEALTHY, f"{workflow} has a stalled schedule"
        jobs = api(f"{actions}/runs/{run_id}/jobs?per_page=100")
        if not verified_jobs(jobs, run_id, workflow, job, outcome):
            return UNHEALTHY, f"{workflow} has no verified {job} outcome"
        if not stale and outcome == "failure" and workflow == "build_and_deploy.yml":
            updates = f"{actions}/workflows/dependency_updates.yml"
            _, alerts = matching_runs(api, updates, "workflow_run", now, title=f"Build failure {run_id}.{attempt}", since=created)
            if type(attempt) is not int or attempt < 1 or len(alerts) != 1 or alerts[0][2] != "success":
                return UNHEALTHY, "missing or ambiguous build alert"
            alert_id = alerts[0][1]
            jobs = api(f"{actions}/runs/{alert_id}/jobs?per_page=100")
            if not verified_jobs(jobs, alert_id, "dependency_updates.yml", "notify_failure", "success"):
                return UNHEALTHY, "unverified build alert"
        if not stale:
            if outcome == "failure":
                return TARGET_FAILED, f"{workflow} scheduled run failed"
            return HEALTHY, f"{workflow} has a fresh successful {job} run"
    _, dispatches = matching_runs(api, target, "workflow_dispatch", now, since=history[0][0] if history else None)
    for _, run_id, outcome, _ in dispatches:
        if workflow == "dependency_updates.yml" and outcome in ("success", "failure"):
            jobs = api(f"{actions}/runs/{run_id}/jobs?per_page=100")
            if verified_jobs(jobs, run_id, workflow, job, outcome, maintenance=True):
                continue
        return UNHEALTHY, f"{workflow} recovery already dispatched or not verifiable on main"
    return STALE, f"{workflow} has no recent scheduled run"


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    for flag in ("--workflow", "--job"):
        parser.add_argument(flag, required=True)
    parser.add_argument("--max-age", required=True, type=int, dest="max_age_seconds")
    parser.add_argument("--display-title")
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY"))
    try:
        status, message = check_workflow(**vars(parser.parse_args(arguments)))
    except HealthError as error:
        status, message = UNHEALTHY, f"automation health: {error}"
    print(message, file=sys.stderr if status else sys.stdout)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
