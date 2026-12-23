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


def require_text(value: object, field: str, pattern: str | None = None) -> str:
    if not isinstance(value, str) or not value.strip() or (pattern and not re.fullmatch(pattern, value)):
        raise HealthError(f"invalid {field}")
    return value


def timestamp(value: object) -> datetime:
    stamp = require_text(value, "run creation time", r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
    try:
        return datetime.fromisoformat(stamp[:-1]).replace(tzinfo=timezone.utc)
    except ValueError as error:
        raise HealthError("invalid run creation time") from error


def matching_runs(payload: object, display_title: str | None, event: str = "schedule", *, since=None):
    matches = {}
    for run in records(payload, "workflow_runs"):
        if require_text(run.get("event"), "event") != event:
            continue
        if require_text(run.get("head_branch"), "branch") != "main":
            if event == "workflow_dispatch":
                continue
            raise HealthError("expected a workflow run on main")
        if event == "schedule":
            title = require_text(run.get("display_title"), "schedule title")
            if display_title is not None and title != display_title:
                continue
        run_id = run.get("id")
        if type(run_id) is not int or run_id <= 0 or run_id in matches:
            raise HealthError("invalid or duplicate workflow run id")
        status, outcome = run.get("status"), run.get("conclusion", "")
        if status == "completed":
            require_text(outcome, "run conclusion")
        elif status not in ACTIVE_STATUSES or outcome is not None:
            raise HealthError("invalid run status or conclusion")
        matches[run_id] = (timestamp(run.get("created_at")), run_id, outcome)
    history = sorted(matches.values(), reverse=True)
    if payload["total_count"] > 100:
        if event == "schedule" and not history:
            raise HealthError("incomplete schedule history")
        if event == "workflow_dispatch" and (not history or since is None or history[-1][0] >= since):
            raise HealthError("incomplete dispatch history")
    return history if since is None else [row for row in history if row[0] >= since]


def verified_jobs(payload, workflow: str, job: str, conclusion: str, *, maintenance=False) -> bool:
    results = {}
    for item in records(payload, "jobs"):
        name = item.get("name")
        if not isinstance(name, str) or name in results or item.get("status") != "completed":
            return False
        results[name] = item.get("conclusion")
    if workflow == "dependency_updates.yml":
        notice = "success" if conclusion == "failure" else "skipped"
        if results.pop("notify_failure", None) != notice or results.pop("dependabot_automerge", None) != "skipped":
            return False
        if job != "check" or results.keys() != {"check", "production_audit", "fly_operation"}:
            return False
        if maintenance:
            pair = results["fly_operation"], results["production_audit"]
            return results["check"] == "skipped" and pair in ((conclusion, "skipped"), ("skipped", conclusion))
        states = results.values()
        return all(s in ("success", "failure") for s in states) and ("failure" in states) == (conclusion == "failure")
    if workflow == "ghcr_cleanup.yml":
        if job == "cleanup":
            expected = dict(cleanup=conclusion, dependency_watchdog="skipped")
            return results in (expected, dict(expected, registry_window="success"))
        expected = dict(cleanup="skipped", dependency_watchdog=conclusion)
        return job == "dependency_watchdog" and results in (expected, dict(expected, registry_window="skipped"))
    if workflow == "build_and_deploy.yml":
        stages = ("rebuild_check", "build", "deploy")
        states = tuple(results.get(key) for key in stages)
        return job == stages[0] and len(results) == 3 and states in (
            (conclusion, "skipped", "skipped"), ("success", conclusion, "skipped"), ("success", "success", conclusion))
    return results == {job: conclusion}


def check_workflow(
    repository: str, workflow: str, job: str, max_age_seconds: int, *,
    display_title: str | None = None, now: datetime | None = None, api: Callable = gh_api,
) -> tuple[int, str]:
    require_text(repository, "repository", r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
    require_text(workflow, "workflow", r"[A-Za-z0-9_.-]+\.ya?ml")
    if type(max_age_seconds) is not int or max_age_seconds <= 0:
        raise HealthError("invalid max age")
    require_text(job, "job")
    if display_title is not None:
        require_text(display_title, "display title")
    current = datetime.now(timezone.utc) if now is None else now
    if not isinstance(current, datetime) or current.utcoffset() is None:
        raise HealthError("current time must include a timezone")

    actions = f"repos/{repository}/actions"
    target = f"{actions}/workflows/{workflow}"
    metadata = api(target)
    state = metadata.get("state") if isinstance(metadata, dict) else None
    if require_text(state, "workflow state") != "active":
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
