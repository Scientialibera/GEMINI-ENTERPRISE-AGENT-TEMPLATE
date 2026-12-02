"""Read-only checks before a release. Nothing here creates or changes anything.

Each check reports what a release would find, so a missing console step or
setting shows up in one table up front rather than as the first failure part
way through a run that has already changed some agents.
"""

from __future__ import annotations

import os

from config.bootstrap import (
    CONFIG_PARAMETER_ENV,
    CONFIG_PARAMETER_LOCATION_ENV,
    creates_missing_apis,
    creates_missing_staging_bucket,
    missing_services,
    project_exists,
    require_gcloud_auth,
    staging_bucket_exists,
)
from config.environment import deploy_target
from config.settings import validate_agent_remote_environment
from deploy.state import find_resource_name
from gcp import run_gcloud
from gemini_shared.config.bootstrap import AUTHORIZATION_ID_ENV, DEFAULT_PARAMETER_LOCATION
from registry import WORKFLOW_ROOT, AgentSpec

from verify.checks import FAIL, OK, PROJECT_SCOPE, SKIP, WARN, Check

APP_ENGINE_ID_ENV = "GEMINI_ENTERPRISE_APP_ID"


def _attempt(scope: str, name: str, action) -> Check | None:
    """Run a check that reports failure by SystemExit, as the step scripts do."""
    try:
        action()
    except SystemExit as exc:
        return Check(scope, name, FAIL, str(exc).strip().splitlines()[0])
    return None


def project_checks(project_id: str, location: str, staging_bucket: str) -> list[Check]:
    scope = PROJECT_SCOPE
    auth = _attempt(scope, "gcloud credentials", require_gcloud_auth)
    if auth:
        return [auth]
    checks = [Check(scope, "gcloud credentials", OK)]

    if not project_exists(project_id):
        checks.append(Check(scope, "project", FAIL, f"{project_id} is missing or not visible"))
        return checks
    checks.append(Check(scope, "project", OK, f"{project_id} in {location}"))

    missing = missing_services(project_id)
    if not missing:
        checks.append(Check(scope, "required APIs", OK))
    elif creates_missing_apis():
        checks.append(Check(scope, "required APIs", WARN, f"will enable {', '.join(missing)}"))
    else:
        checks.append(Check(scope, "required APIs", FAIL, f"disabled: {', '.join(missing)}"))

    if staging_bucket_exists(project_id, staging_bucket):
        checks.append(Check(scope, "staging bucket", OK, staging_bucket))
    elif creates_missing_staging_bucket():
        checks.append(Check(scope, "staging bucket", WARN, f"will create {staging_bucket}"))
    else:
        checks.append(Check(scope, "staging bucket", FAIL, f"{staging_bucket} is missing"))

    if os.getenv(APP_ENGINE_ID_ENV, "").strip():
        checks.append(Check(scope, "Gemini Enterprise app", OK))
    else:
        checks.append(
            Check(
                scope,
                "Gemini Enterprise app",
                WARN,
                f"{APP_ENGINE_ID_ENV} is not set, so agents deploy without being registered",
            )
        )
    return checks


def _parameter_exists(project_id: str) -> bool:
    parameter = os.getenv(CONFIG_PARAMETER_ENV, "").strip()
    location = os.getenv(CONFIG_PARAMETER_LOCATION_ENV, "").strip() or DEFAULT_PARAMETER_LOCATION
    result = run_gcloud(
        (
            "parametermanager",
            "parameters",
            "describe",
            parameter,
            f"--location={location}",
            f"--project={project_id}",
        ),
        check=False,
    )
    return result.returncode == 0


def _secret_exists(project_id: str, secret_name: str) -> bool:
    secret_id = secret_name.split("/secrets/")[-1].split("/")[0]
    result = run_gcloud(("secrets", "describe", secret_id, f"--project={project_id}"), check=False)
    return result.returncode == 0


def _delegated_checks(agent_name: str, spec: AgentSpec, project_id: str) -> list[Check]:
    # Registration owns these lookups; importing it here keeps one definition.
    from register.oauth import (
        oauth_client_file_path,
        oauth_client_id_for,
        read_oauth_client_file,
    )
    from register.register_agent import (
        OAUTH_CLIENT_ID_ENV,
        OAUTH_CLIENT_SECRET_ENV,
        OAUTH_CLIENT_SECRET_NAME_ENV,
        _authorization_exists,
        check_client_file_redirects,
    )

    authorization_id = os.getenv(AUTHORIZATION_ID_ENV, "").strip()
    try:
        exists = _authorization_exists(project_id, authorization_id)
    except Exception as exc:  # Report rather than stop the remaining checks.
        return [Check(agent_name, "authorization", FAIL, f"not readable: {exc}")]
    if exists:
        return [Check(agent_name, "authorization", OK, f"{authorization_id} exists")]

    checks = [Check(agent_name, "authorization", OK, f"{authorization_id} will be created")]
    client_id = oauth_client_id_for(agent_name, spec) or os.getenv(OAUTH_CLIENT_ID_ENV, "").strip()
    if not client_id:
        checks.append(
            Check(
                agent_name,
                "OAuth client",
                FAIL,
                f"none configured; create a Web client named '{spec.oauth_client_name}' and save "
                f"its JSON as {oauth_client_file_path(agent_name).name} under dev/.oauth/"
                f"{deploy_target()}/",
            )
        )
        return checks
    redirects = _attempt(
        agent_name, "OAuth client", lambda: check_client_file_redirects(agent_name)
    )
    checks.append(redirects or Check(agent_name, "OAuth client", OK, client_id))

    secret_name = (
        os.getenv(spec.oauth_client_secret_name_env, "").strip()
        or os.getenv(OAUTH_CLIENT_SECRET_NAME_ENV, "").strip()
        or spec.default_oauth_secret_name
    )
    supplied = bool(
        os.getenv(spec.oauth_client_secret_env, "").strip()
        or read_oauth_client_file(agent_name) is not None
        or os.getenv(OAUTH_CLIENT_SECRET_ENV, "").strip()
    )
    if _secret_exists(project_id, secret_name):
        checks.append(
            Check(agent_name, "OAuth client secret", OK, f"in Secret Manager: {secret_name}")
        )
    elif supplied:
        checks.append(
            Check(agent_name, "OAuth client secret", OK, f"will be stored as {secret_name}")
        )
    else:
        checks.append(Check(agent_name, "OAuth client secret", FAIL, "not supplied"))
    return checks


def _service_account_exists(project_id: str, email: str) -> bool:
    result = run_gcloud(
        ("iam", "service-accounts", "describe", email, f"--project={project_id}"), check=False
    )
    return result.returncode == 0


def _table_exists(table: str) -> bool:
    from google.api_core.exceptions import NotFound
    from google.cloud import bigquery

    try:
        bigquery.Client(project=table.split(".", 1)[0]).get_table(table)
    except NotFound:
        return False
    return True


def _resource_checks(agent_name: str, spec: AgentSpec, project_id: str) -> list[Check]:
    """APIs, data, secrets and the scheduler account this entry depends on."""
    from iam.apply_agent_identity_iam import requested_secret_roles, requested_table_roles
    from scheduling.scheduler import SCHEDULER_SERVICE_ACCOUNT_ENV, scheduler_service_account

    checks: list[Check] = []
    if spec.required_services:
        missing = [
            s
            for s in missing_services(project_id, spec.required_services)
            if s in spec.required_services
        ]
        if not missing:
            checks.append(Check(agent_name, "entry APIs", OK))
        elif creates_missing_apis():
            checks.append(
                Check(agent_name, "entry APIs", WARN, f"will enable {', '.join(missing)}")
            )
        else:
            checks.append(Check(agent_name, "entry APIs", FAIL, f"disabled: {', '.join(missing)}"))

    for table in requested_table_roles(spec):
        try:
            found = _table_exists(table)
        except Exception as exc:  # Report rather than stop the remaining checks.
            checks.append(Check(agent_name, "BigQuery table", FAIL, f"not readable: {exc}"))
            continue
        checks.append(
            Check(agent_name, "BigQuery table", OK, table)
            if found
            else Check(agent_name, "BigQuery table", FAIL, f"{table} does not exist")
        )

    for secret_project, secret_id in requested_secret_roles(spec, project_id):
        checks.append(
            Check(agent_name, "secret", OK, f"{secret_project}/{secret_id}")
            if _secret_exists(secret_project, secret_id)
            else Check(
                agent_name,
                "secret",
                FAIL,
                f"{secret_id} is missing in {secret_project}; create it and add the value",
            )
        )

    if spec.schedule is not None:
        account = _attempt(agent_name, "scheduler account", scheduler_service_account)
        if account:
            checks.append(account)
        else:
            email = scheduler_service_account()
            checks.append(
                Check(agent_name, "scheduler account", OK, email)
                if _service_account_exists(project_id, email)
                else Check(
                    agent_name,
                    "scheduler account",
                    FAIL,
                    f"{SCHEDULER_SERVICE_ACCOUNT_ENV} names {email}, which does not exist",
                )
            )
    return checks


def agent_checks(agent_name: str, spec: AgentSpec, project_id: str, location: str) -> list[Check]:
    """Checks for one entry. Expects require_deploy_environment to have run for it."""
    settings = _attempt(agent_name, "settings", lambda: validate_agent_remote_environment(spec))
    if settings:
        return [settings]
    checks = [Check(agent_name, "settings", OK)]

    if spec.source_root != WORKFLOW_ROOT and not spec.prompt_path.exists():
        checks.append(
            Check(agent_name, "prompt", WARN, "no prompt.md; the parameter seeds a fallback")
        )

    resource = find_resource_name(agent_name, project_id, location)
    checks.append(
        Check(agent_name, "runtime", OK, f"update {resource}" if resource else "first deploy")
    )

    parameter = os.getenv(CONFIG_PARAMETER_ENV, "").strip()
    if _parameter_exists(project_id):
        checks.append(Check(agent_name, "runtime parameter", OK, parameter))
    else:
        checks.append(Check(agent_name, "runtime parameter", OK, f"{parameter} will be created"))

    checks.extend(_resource_checks(agent_name, spec, project_id))
    if spec.uses_delegated_auth:
        checks.extend(_delegated_checks(agent_name, spec, project_id))
    else:
        checks.append(Check(agent_name, "authorization", SKIP, "uses its own Agent Identity"))
    if not spec.register_in_gemini_enterprise:
        checks.append(Check(agent_name, "registration", SKIP, "not published in Gemini Enterprise"))
    return checks
