"""Create or update the Cloud Scheduler job that starts a scheduled entry.

The job posts one message to the runtime's streamQuery endpoint, signed with
an OAuth token for a dedicated service account. That account needs
``roles/aiplatform.user`` in the project, and whoever releases needs
``roles/iam.serviceAccountUser`` on it; the Terraform platform stack grants
both. Retries are off: a retried run could send the same email twice, and a
missed day is the safer failure.
"""

from __future__ import annotations

import json
import os

from config.environment import configured_value
from gcp import run_gcloud
from registry import AgentSpec, Schedule

SCHEDULER_SERVICE_ACCOUNT_ENV = "SCHEDULER_SERVICE_ACCOUNT"
SCHEDULE_CRON_SUFFIX = "_SCHEDULE_CRON"
SCHEDULE_TIME_ZONE_SUFFIX = "_SCHEDULE_TIME_ZONE"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
SCHEDULER_USER_ID = "cloud-scheduler"
# Cloud Scheduler's ceiling for an HTTP target. A digest finishes well inside it.
ATTEMPT_DEADLINE = "1800s"
STREAM_QUERY_METHOD = "async_stream_query"


def _schedule(spec: AgentSpec) -> Schedule:
    if spec.schedule is None:
        raise SystemExit(f"{spec.package_name} has no schedule.")
    return spec.schedule


def job_id(spec: AgentSpec) -> str:
    return f"{spec.package_name}-schedule"


def effective_timetable(spec: AgentSpec) -> tuple[str, str]:
    """The spec's cron and time zone, unless this environment overrides them."""
    schedule = _schedule(spec)
    cron = os.getenv(f"{spec.env_prefix}{SCHEDULE_CRON_SUFFIX}", "").strip() or schedule.cron
    time_zone = (
        os.getenv(f"{spec.env_prefix}{SCHEDULE_TIME_ZONE_SUFFIX}", "").strip() or schedule.time_zone
    )
    return cron, time_zone


def stream_query_uri(location: str, resource_name: str) -> str:
    return f"https://{location}-aiplatform.googleapis.com/v1/{resource_name}:streamQuery?alt=sse"


def message_body(spec: AgentSpec) -> str:
    return json.dumps(
        {
            "class_method": STREAM_QUERY_METHOD,
            "input": {"user_id": SCHEDULER_USER_ID, "message": _schedule(spec).message},
        }
    )


def scheduler_service_account() -> str:
    account = configured_value(SCHEDULER_SERVICE_ACCOUNT_ENV)
    if not account or "@" not in account:
        raise SystemExit(
            f"{SCHEDULER_SERVICE_ACCOUNT_ENV} must name the service account Cloud Scheduler "
            "calls the runtime as. The Terraform platform stack outputs it."
        )
    return account


def job_arguments(
    spec: AgentSpec,
    project_id: str,
    location: str,
    resource_name: str,
    service_account: str,
    *,
    update: bool,
) -> list[str]:
    cron, time_zone = effective_timetable(spec)
    return [
        "scheduler",
        "jobs",
        "update" if update else "create",
        "http",
        job_id(spec),
        f"--project={project_id}",
        f"--location={location}",
        f"--schedule={cron}",
        f"--time-zone={time_zone}",
        f"--uri={stream_query_uri(location, resource_name)}",
        "--http-method=POST",
        (
            "--update-headers=Content-Type=application/json"
            if update
            else "--headers=Content-Type=application/json"
        ),
        f"--message-body={message_body(spec)}",
        f"--oauth-service-account-email={service_account}",
        f"--oauth-token-scope={CLOUD_PLATFORM_SCOPE}",
        f"--attempt-deadline={ATTEMPT_DEADLINE}",
        "--max-retry-attempts=0",
        f"--description=Starts {spec.display_name} ({spec.package_name}).",
        "--quiet",
    ]


def job_exists(spec: AgentSpec, project_id: str, location: str) -> bool:
    result = run_gcloud(
        (
            "scheduler",
            "jobs",
            "describe",
            job_id(spec),
            f"--project={project_id}",
            f"--location={location}",
        ),
        check=False,
    )
    return result.returncode == 0


def ensure_schedule(
    spec: AgentSpec, project_id: str, location: str, resource_name: str
) -> str | None:
    """Point the entry's job at this runtime. Returns the job id, or None if unscheduled."""
    if spec.schedule is None:
        return None
    service_account = scheduler_service_account()
    exists = job_exists(spec, project_id, location)
    run_gcloud(
        job_arguments(spec, project_id, location, resource_name, service_account, update=exists)
    )
    cron, time_zone = effective_timetable(spec)
    print(f"SCHEDULE_{'UPDATED' if exists else 'CREATED'}={job_id(spec)} ({cron} {time_zone})")
    return job_id(spec)
