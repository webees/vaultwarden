#!/usr/bin/env python3
"""Check natural workflow runs and authorize at most one recovery per stale interval."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

HEALTHY, UNHEALTHY, STALE, TARGET_FAILED = 0, 1, 3, 4
ACTIVE_STATUSES = ("queued", "in_progress", "pending", "requested", "waiting")
DEPENDENCY_JOBS = {"check", "production_audit", "fly_operation"}


class HealthError(ValueError):
    """Health could not be established."""


def gh_api(path: str) -> Any:
    try:
        result = subprocess.run(["gh", "api", path], capture_output=True, timeout=20)
        if result.returncode:
            raise HealthError("GitHub API request failed")
        return json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise HealthError("GitHub API request could not complete") from error
    except (json.JSONDecodeError, UnicodeError) as error:
        raise HealthError("GitHub API returned invalid JSON") from error


def records(payload: object, key: str) -> list[dict]:
    items = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(items, list) or not all(isinstance(row, dict) for row in items):
        raise HealthError(f"invalid {key} response")
    count = payload.get("total_count")
    if type(count) is not int or len(items) != (count if key == "jobs" else min(count, 100)):
        raise HealthError(f"inconsistent {key} count")
    return items


def nonempty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def timestamp(value: object) -> datetime:
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError) as error:
        raise HealthError("invalid run creation time") from error
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise HealthError("invalid run creation time")
    return parsed.replace(tzinfo=timezone.utc)


def matching_runs(payload: object, display_title: str | None, event: str = "schedule", *, since=None):
    matches = {}
    for run in records(payload, "workflow_runs"):
        if not nonempty(run.get("event")):
            raise HealthError("missing workflow event")
        if run["event"] != event:
            continue
        if run.get("head_branch") != "main":
            if event == "workflow_dispatch" and nonempty(run.get("head_branch")):
                continue
            raise HealthError("expected a workflow run on main")
        if event == "schedule" and not nonempty(run.get("display_title")):
            raise HealthError("missing schedule title")
        if display_title is not None and run["display_title"] != display_title:
            continue
        run_id = run.get("id")
        if type(run_id) is not int or run_id <= 0 or run_id in matches:
            raise HealthError("invalid or duplicate workflow run id")
        status, outcome = run.get("status"), run.get("conclusion", "")
        completed = status == "completed" and nonempty(outcome)
        if not completed and (status not in ACTIVE_STATUSES or outcome is not None):
            raise HealthError("invalid run status or conclusion")
        matches[run_id] = (timestamp(run.get("created_at")), run_id, outcome)
    history = sorted(matches.values(), reverse=True)
    if event == "workflow_dispatch" and payload["total_count"] > 100:
        if not history or not since or history[-1][0] >= since:
            raise HealthError("incomplete dispatch history")
    return history if since is None else [row for row in history if row[0] >= since]


def verified_jobs(payload, workflow: str, job: str, conclusion: str, *, maintenance=False) -> bool:
    results = {}
    for item in records(payload, "jobs"):
        name, outcome = item.get("name"), item.get("conclusion")
        if not nonempty(name) or name in results:
            return False
        if item.get("status") != "completed" or outcome not in ("success", "failure", "skipped"):
            return False
        results[name] = outcome
    required = DEPENDENCY_JOBS | {job} if workflow == "dependency_updates.yml" else {job}
    if maintenance:
        pair = results.get("fly_operation"), results.get("production_audit")
        if results.get("check") != "skipped" or pair not in ((conclusion, "skipped"), ("skipped", conclusion)):
            return False
    elif any(results.get(key) not in ("success", "failure") for key in required):
        return False
    if workflow == "build_and_deploy.yml":
        states = [results.get(key) for key in ("rebuild_check", "build", "deploy")]
        while states and states[-1] == "skipped":
            states.pop()
        return len(results) == 3 and states[-1] == conclusion and all(s == "success" for s in states[:-1])
    failed = {name for name, result in results.items() if result == "failure"}
    if conclusion == "success":
        return not failed
    if workflow == "dependency_updates.yml":
        return bool(failed) and failed <= DEPENDENCY_JOBS and results.get("notify_failure") == "success"
    return failed == {job}


def check_workflow(
    repository: str, workflow: str, job: str, max_age_seconds: int, *,
    display_title: str | None = None, now: datetime | None = None, api: Callable = gh_api,
) -> tuple[int, str]:
    if not nonempty(repository) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise HealthError("invalid repository")
    if not nonempty(workflow) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml", workflow):
        raise HealthError("invalid workflow")
    if type(max_age_seconds) is not int or max_age_seconds <= 0:
        raise HealthError("invalid max age")
    if not nonempty(job) or (display_title is not None and not nonempty(display_title)):
        raise HealthError("invalid job or display title")
    current = datetime.now(timezone.utc) if now is None else now
    if not isinstance(current, datetime) or current.utcoffset() is None:
        raise HealthError("current time must include a timezone")

    actions = f"repos/{repository}/actions"
    target = f"{actions}/workflows/{workflow}"
    state = api(target)
    if not isinstance(state, dict) or not isinstance(state.get("state"), str):
        raise HealthError("invalid workflow state")
    if state["state"] != "active":
        return UNHEALTHY, f"{workflow} is not active"

    schedules = matching_runs(api(f"{target}/runs?event=schedule&branch=main&per_page=100"), display_title)
    if schedules:
        if schedules[0][0] > current:
            raise HealthError("scheduled run is in the future")
        completed = next((row for row in schedules if row[2] is not None), None)
        if not completed or completed[2] not in ("success", "failure"):
            return UNHEALTHY, f"{workflow} has no conclusive scheduled result"
        created, run_id, conclusion = completed
        stale = (current - created).total_seconds() > max_age_seconds
        if stale and any(row[2] is None for row in schedules):
            return UNHEALTHY, f"{workflow} is active without a recent completion"
        jobs = api(f"{actions}/runs/{run_id}/jobs?per_page=100")
        if not verified_jobs(jobs, workflow, job, conclusion):
            return UNHEALTHY, f"{workflow} has no verified {job} outcome"
        if not stale:
            if conclusion == "failure":
                return TARGET_FAILED, f"{workflow} scheduled run failed"
            return HEALTHY, f"{workflow} has a fresh successful {job} run"

    dispatches = api(f"{target}/runs?event=workflow_dispatch&branch=main&per_page=100")
    since = schedules[0][0] if schedules else None
    for created, run_id, outcome in matching_runs(dispatches, None, "workflow_dispatch", since=since):
        if workflow == "dependency_updates.yml" and created <= current and outcome in ("success", "failure"):
            jobs = api(f"{actions}/runs/{run_id}/jobs?per_page=100")
            if verified_jobs(jobs, workflow, job, outcome, maintenance=True):
                continue
        return UNHEALTHY, f"{workflow} recovery already dispatched or not verifiable on main"
    return STALE, f"{workflow} has no recent scheduled run"


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workflow", required=True)
    parser.add_argument("--job", required=True)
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
