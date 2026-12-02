"""Package, deploy or update, then register one agent."""

from __future__ import annotations

import argparse
import os

from config.bootstrap import ensure_dev_prerequisites
from config.environment import DEPLOY_TARGETS
from config.settings import load_target_environment, require_deploy_environment, select_target
from deploy.package_agent import package_agent
from deploy.state import find_resource_name, runtime_override
from paths import ROOT
from register.access_groups import prepare_access_group
from register.group_config import group_config
from register.register_agent import APP_ENGINE_ID_ENV, register_agent
from registry import get_agent_spec
from scheduling.scheduler import ensure_schedule

ARTIFACTS_DIR = ROOT / "artifacts"


def add_target_arguments(parser: argparse.ArgumentParser) -> None:
    """The flags every remote command shares to choose and confirm an environment."""
    parser.add_argument(
        "--env",
        choices=DEPLOY_TARGETS,
        default=None,
        help="Environment to target; reads dev/.env.<env>. Defaults to $DEPLOY_TARGET or dev.",
    )
    parser.add_argument(
        "--confirm-project",
        default=None,
        help="Required for qa and prod: the project id the settings file names.",
    )


def release(agent_name: str, *, skip_register: bool = False) -> str:
    """Release one entry into the selected environment and return its runtime name.

    Safe to rerun: a saved runtime is updated, an existing parameter keeps its
    live settings and an existing registration, authorization or group is reused.
    """
    spec = get_agent_spec(agent_name)
    # An entry nobody should start from chat is never published into the app.
    skip_register = skip_register or not spec.register_in_gemini_enterprise
    project_id, location, staging_bucket = require_deploy_environment(spec=spec)
    app_id = os.getenv(APP_ENGINE_ID_ENV, "").strip()
    if not skip_register:
        group_config(project_id, app_id, spec.package_name)

    existing_resource = runtime_override(project_id, location)

    print("STEP=preflight")
    ensure_dev_prerequisites(project_id, location, staging_bucket, spec)
    if not skip_register:
        prepare_access_group(project_id, app_id, spec.package_name)

    # Preflight may create an explicitly requested new sandbox project. Resolve
    # its numeric state scope only after that project exists.
    existing_resource = existing_resource or find_resource_name(agent_name, project_id, location)

    print("STEP=package")
    archive = package_agent(agent_name, ARTIFACTS_DIR / f"{spec.package_name}.tar.gz")
    print(f"AGENT_ARCHIVE={archive}")

    already_deployed = existing_resource is not None
    print("STEP=update" if already_deployed else "STEP=deploy")
    if already_deployed:
        from deploy.update_dev import update_agent

        resource_name = update_agent(agent_name, project_id, location, staging_bucket, spec)
    else:
        from deploy.deploy_dev import deploy_agent

        resource_name = deploy_agent(agent_name, project_id, location, staging_bucket, spec)
    print(f"REASONING_ENGINE={resource_name}")

    if spec.schedule is not None:
        print("STEP=schedule")
        ensure_schedule(spec, project_id, location, resource_name)

    if skip_register:
        print("STEP=register skipped")
        return resource_name

    if not app_id:
        print(
            f"STEP=register skipped: {APP_ENGINE_ID_ENV} is not set. The agent is deployed but "
            "will not appear in a Gemini Enterprise app until it is registered."
        )
        return resource_name

    print("STEP=register")
    register_agent(agent_name, app_id, project_id, spec, resource_name)
    return resource_name


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Package, deploy and register one agent.",
    )
    parser.add_argument("--agent", required=True)
    parser.add_argument(
        "--skip-register",
        action="store_true",
        help="Stop after deployment instead of publishing into a Gemini Enterprise app.",
    )
    add_target_arguments(parser)
    args = parser.parse_args()

    select_target(args.env, args.confirm_project)
    os.chdir(ROOT)
    load_target_environment()
    release(args.agent, skip_register=args.skip_register)


if __name__ == "__main__":
    main()
