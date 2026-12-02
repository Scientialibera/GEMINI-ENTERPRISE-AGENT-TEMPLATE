"""Check, release and smoke-test agents in one environment with one command.

    uv run --group dev python dev/run.py check
    uv run --group dev python dev/run.py all --agent basic_assistant
    uv run --group dev python dev/run.py all --env prod --confirm-project <project-id>

Modes:
  check   read-only preflight of the project and each agent; changes nothing
  deploy  release each agent in turn, stopping at the first failure
  test    send each deployed runtime one cheap question and require an answer
  all     check, then deploy only if nothing failed, then test

Every step is safe to rerun. A saved runtime is updated rather than recreated,
an existing parameter keeps its live settings, and an existing authorization,
registration or access group is reused, so a run that stopped part way is
finished by running the same command again.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from collections.abc import Iterator, Sequence

from config.settings import load_target_environment, require_deploy_environment, select_target
from paths import ROOT
from registry import AGENTS, WORKFLOW_ROOT, get_agent_spec
from release_dev import add_target_arguments, release
from verify.checks import FAIL, OK, SKIP, Check, failed, render
from verify.preflight import agent_checks, project_checks
from verify.smoke import smoke_test

MODES = ("check", "deploy", "test", "all")


@contextlib.contextmanager
def agent_environment() -> Iterator[None]:
    """Give each agent a clean copy of the environment.

    Resolving one agent writes its defaults, such as its parameter and
    authorization names, into os.environ. Without this the next agent in the
    same run would inherit them and publish into the wrong parameter.
    """
    saved = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def selected_agents(names: Sequence[str] | None) -> list[str]:
    """The named entries, or every agent followed by every workflow."""
    if names:
        for name in names:
            get_agent_spec(name)
        return list(dict.fromkeys(names))
    return sorted(AGENTS, key=lambda name: AGENTS[name].source_root == WORKFLOW_ROOT)


def run_checks(agents: Sequence[str]) -> list[Check]:
    project_id, location, staging_bucket = require_deploy_environment(require_parameter=False)
    checks = project_checks(project_id, location, staging_bucket)
    if failed(checks):
        return checks
    for agent in agents:
        with agent_environment():
            try:
                spec = get_agent_spec(agent)
                require_deploy_environment(spec=spec)
                checks.extend(agent_checks(agent, spec, project_id, location))
            except SystemExit as exc:
                checks.append(Check(agent, "settings", FAIL, str(exc).strip().splitlines()[0]))
    return checks


def run_releases(agents: Sequence[str], *, skip_register: bool) -> list[Check]:
    results: list[Check] = []
    for index, agent in enumerate(agents):
        print(f"\n=== {agent}", flush=True)
        with agent_environment():
            try:
                resource = release(agent, skip_register=skip_register)
            except (SystemExit, Exception) as exc:  # Report it and stop the run.
                detail = str(exc).strip().splitlines()[0] if str(exc).strip() else repr(exc)
                results.append(Check(agent, "release", FAIL, detail))
                results.extend(
                    Check(rest, "release", SKIP, f"not attempted after {agent} failed")
                    for rest in agents[index + 1 :]
                )
                return results
        results.append(Check(agent, "release", OK, resource))
    return results


def run_smoke_tests(agents: Sequence[str]) -> list[Check]:
    results: list[Check] = []
    for agent in agents:
        with agent_environment():
            spec = get_agent_spec(agent)
            project_id, location, staging_bucket = require_deploy_environment(spec=spec)
            results.append(smoke_test(agent, spec, project_id, location, staging_bucket))
    return results


def _report(title: str, checks: list[Check]) -> bool:
    print(f"\n{title}\n{render(checks)}", flush=True)
    return not failed(checks)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check, release and smoke-test agents in one environment.",
    )
    parser.add_argument("mode", choices=MODES)
    parser.add_argument(
        "--agent",
        action="append",
        help="Limit the run to this entry; repeat for several. Defaults to every entry.",
    )
    parser.add_argument(
        "--skip-register",
        action="store_true",
        help="Deploy without publishing into a Gemini Enterprise app.",
    )
    add_target_arguments(parser)
    args = parser.parse_args(argv)

    select_target(args.env, args.confirm_project)
    os.chdir(ROOT)
    target = load_target_environment()
    agents = selected_agents(args.agent)
    print(f"TARGET={target}")
    print(f"AGENTS={','.join(agents)}")

    if args.mode in ("check", "all") and not _report("PREFLIGHT", run_checks(agents)):
        print("\nPreflight failed; nothing was changed.")
        return 1
    if args.mode in ("deploy", "all") and not _report(
        "RELEASE", run_releases(agents, skip_register=args.skip_register)
    ):
        return 1
    if args.mode in ("test", "all") and not _report("SMOKE TESTS", run_smoke_tests(agents)):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
