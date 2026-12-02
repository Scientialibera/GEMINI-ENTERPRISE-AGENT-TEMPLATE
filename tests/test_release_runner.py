"""Environment targets, OAuth client files, preflight, smoke tests and the runner."""

import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import run
from config import bootstrap, settings
from config.environment import deploy_target, is_protected_target
from iam import apply_agent_identity_iam as iam
from register import oauth, register_agent
from registry import AGENTS, WORKFLOW_ROOT
from verify import checks, preflight, smoke

REDIRECTS = list(register_agent.OAUTH_REDIRECT_URIS)


@pytest.fixture
def remote_settings(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "acme-prod")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    monkeypatch.setenv("DEV_STAGING_BUCKET", "gs://acme-staging")


# Environment targets


def test_target_defaults_to_dev_and_rejects_unknown(monkeypatch):
    assert deploy_target() == "dev"
    assert not is_protected_target()
    monkeypatch.setenv("DEPLOY_TARGET", "staging")
    with pytest.raises(SystemExit, match="DEPLOY_TARGET must be one of"):
        deploy_target()


def test_settings_file_must_match_the_target(monkeypatch, remote_settings):
    monkeypatch.setenv("DEPLOY_TARGET", "prod")
    monkeypatch.setenv("ENVIRONMENT", "dev")
    with pytest.raises(SystemExit, match=r"must be exactly 'prod'.*\.env\.prod"):
        settings.require_deploy_environment(require_parameter=False)


def test_protected_target_requires_the_project_to_be_confirmed(monkeypatch, remote_settings):
    monkeypatch.setenv("DEPLOY_TARGET", "prod")
    monkeypatch.setenv("ENVIRONMENT", "prod")
    with pytest.raises(SystemExit, match="--confirm-project acme-prod"):
        settings.require_deploy_environment(require_parameter=False)
    monkeypatch.setenv("CONFIRM_PROJECT", "acme-other")
    with pytest.raises(SystemExit, match="Refusing prod deployment"):
        settings.require_deploy_environment(require_parameter=False)
    monkeypatch.setenv("CONFIRM_PROJECT", "acme-prod")
    assert settings.require_deploy_environment(require_parameter=False) == (
        "acme-prod",
        "us-central1",
        "gs://acme-staging",
    )


def test_dev_needs_no_confirmation(monkeypatch, remote_settings):
    monkeypatch.setenv("ENVIRONMENT", "dev")
    assert settings.require_deploy_environment(require_parameter=False)[0] == "acme-prod"


def test_select_target_keeps_the_shell_value_when_no_flag(monkeypatch):
    monkeypatch.setenv("DEPLOY_TARGET", "qa")
    settings.select_target(None)
    assert deploy_target() == "qa"
    settings.select_target("prod", "acme-prod")
    assert os.environ["DEPLOY_TARGET"] == "prod"
    assert os.environ["CONFIRM_PROJECT"] == "acme-prod"


def test_protected_target_never_creates_a_project(monkeypatch):
    monkeypatch.setenv("DEPLOY_TARGET", "qa")
    monkeypatch.setenv("DEV_CREATE_PROJECT_IF_MISSING", "true")
    run_gcloud = Mock(return_value=SimpleNamespace(returncode=1, stdout=""))
    monkeypatch.setattr(bootstrap, "_run", run_gcloud)
    with pytest.raises(SystemExit, match="foundation IaC"):
        bootstrap.ensure_project("acme-qa")
    assert all(call.args[0][:2] != ("projects", "create") for call in run_gcloud.mock_calls)


@pytest.mark.parametrize(("target", "expected"), [("dev", True), ("qa", False), ("prod", False)])
def test_shared_targets_verify_instead_of_creating(monkeypatch, target, expected):
    monkeypatch.setenv("DEPLOY_TARGET", target)
    assert bootstrap.creates_missing_apis() is expected
    assert bootstrap.creates_missing_staging_bucket() is expected


def test_baseline_grant_is_refused_in_a_shared_target(monkeypatch):
    monkeypatch.setenv("DEPLOY_TARGET", "prod")
    monkeypatch.setenv("DEV_GRANT_AGENT_IDENTITY_BASELINE", "true")
    with pytest.raises(SystemExit, match="Terraform platform stack"):
        iam.ensure_baseline_roles("acme-prod", "gs://acme-staging")


def test_oauth_client_name_carries_the_target(monkeypatch):
    spec = AGENTS["bigquery_mcp_agent"]
    assert spec.oauth_client_name.endswith("(dev)")
    monkeypatch.setenv("DEPLOY_TARGET", "prod")
    assert spec.oauth_client_name.endswith("(prod)")


# OAuth client files


@pytest.fixture
def client_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(oauth, "OAUTH_CLIENT_DIR", tmp_path)
    return tmp_path


def _write_client(directory, agent, payload, target="dev"):
    path = directory / target / f"{agent}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_downloaded_web_client_supplies_id_and_secret(client_dir):
    _write_client(
        client_dir,
        "bigquery_mcp_agent",
        {"web": {"client_id": "id-1", "client_secret": "s-1", "redirect_uris": REDIRECTS}},
    )
    downloaded = oauth.read_oauth_client_file("bigquery_mcp_agent")
    assert (downloaded.client_id, downloaded.client_secret) == ("id-1", "s-1")
    spec = AGENTS["bigquery_mcp_agent"]
    assert oauth.oauth_client_id_for("bigquery_mcp_agent", spec) == "id-1"
    register_agent.check_client_file_redirects("bigquery_mcp_agent")


def test_settings_take_precedence_over_the_client_file(monkeypatch, client_dir):
    _write_client(
        client_dir, "bigquery_mcp_agent", {"web": {"client_id": "file", "client_secret": "s"}}
    )
    monkeypatch.setenv("OAUTH_CLIENTS", "bigquery_mcp_agent=mapped")
    assert oauth.oauth_client_id_for("bigquery_mcp_agent", AGENTS["bigquery_mcp_agent"]) == (
        "mapped"
    )


def test_client_files_are_per_environment(monkeypatch, client_dir):
    _write_client(
        client_dir, "bigquery_mcp_agent", {"web": {"client_id": "dev", "client_secret": "s"}}
    )
    monkeypatch.setenv("DEPLOY_TARGET", "prod")
    assert oauth.read_oauth_client_file("bigquery_mcp_agent") is None


def test_installed_app_client_is_rejected(client_dir):
    _write_client(
        client_dir, "bigquery_mcp_agent", {"installed": {"client_id": "i", "client_secret": "s"}}
    )
    with pytest.raises(SystemExit, match="not a Web application client"):
        oauth.read_oauth_client_file("bigquery_mcp_agent")


def test_client_missing_a_callback_is_refused(client_dir):
    _write_client(
        client_dir,
        "bigquery_mcp_agent",
        {"web": {"client_id": "i", "client_secret": "s", "redirect_uris": REDIRECTS[:1]}},
    )
    with pytest.raises(SystemExit, match=REDIRECTS[1]):
        register_agent.check_client_file_redirects("bigquery_mcp_agent")


# Preflight


def _gcloud(returncode=0, stdout=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout)


def test_project_checks_report_without_changing_anything(monkeypatch):
    monkeypatch.setenv("DEPLOY_TARGET", "prod")
    monkeypatch.setattr(preflight, "require_gcloud_auth", lambda: None)
    monkeypatch.setattr(preflight, "project_exists", lambda project: True)
    monkeypatch.setattr(preflight, "missing_services", lambda project: ("storage.googleapis.com",))
    monkeypatch.setattr(preflight, "staging_bucket_exists", lambda project, bucket: False)
    result = {c.name: c for c in preflight.project_checks("p", "us-central1", "gs://b")}
    assert result["required APIs"].status == checks.FAIL
    assert result["staging bucket"].status == checks.FAIL
    assert result["Gemini Enterprise app"].status == checks.WARN


def test_project_checks_stop_when_credentials_are_missing(monkeypatch):
    def no_credentials():
        raise SystemExit("No active gcloud account. Run: gcloud auth login")

    monkeypatch.setattr(preflight, "require_gcloud_auth", no_credentials)
    result = preflight.project_checks("p", "us-central1", "gs://b")
    assert [(c.name, c.status) for c in result] == [("gcloud credentials", checks.FAIL)]


def test_delegated_agent_without_a_client_fails_preflight(monkeypatch, client_dir):
    monkeypatch.setattr(register_agent, "_authorization_exists", lambda project, name: False)
    monkeypatch.setattr(preflight, "_secret_exists", lambda project, name: False)
    result = preflight._delegated_checks("bigquery_mcp_agent", AGENTS["bigquery_mcp_agent"], "p")
    assert result[-1].name == "OAuth client"
    assert result[-1].status == checks.FAIL
    assert "bigquery_mcp_agent.json" in result[-1].detail


def test_existing_authorization_needs_no_client(monkeypatch):
    monkeypatch.setattr(register_agent, "_authorization_exists", lambda project, name: True)
    result = preflight._delegated_checks("bigquery_mcp_agent", AGENTS["bigquery_mcp_agent"], "p")
    assert [(c.name, c.status) for c in result] == [("authorization", checks.OK)]


def test_client_file_counts_as_a_supplied_secret(monkeypatch, client_dir):
    _write_client(
        client_dir,
        "bigquery_mcp_agent",
        {"web": {"client_id": "i", "client_secret": "s", "redirect_uris": REDIRECTS}},
    )
    monkeypatch.setattr(register_agent, "_authorization_exists", lambda project, name: False)
    monkeypatch.setattr(preflight, "_secret_exists", lambda project, name: False)
    result = preflight._delegated_checks("bigquery_mcp_agent", AGENTS["bigquery_mcp_agent"], "p")
    assert all(c.status == checks.OK for c in result)
    assert "will be stored" in result[-1].detail


# Smoke tests


def test_reply_text_joins_answer_parts_and_drops_thoughts():
    events = [
        {"content": {"parts": [{"text": "thinking", "thought": True}]}},
        {"content": {"parts": [{"text": "Hello "}, {"function_call": {}}]}},
        {"content": {"parts": [{"text": "there."}]}},
        {"actions": {}},
    ]
    assert smoke.reply_text(events) == "Hello there."


def test_smoke_test_skips_delegated_agents_and_pipelines():
    delegated = smoke.smoke_test("bigquery_mcp_agent", AGENTS["bigquery_mcp_agent"], "p", "r", "b")
    assert delegated.status == checks.SKIP
    workflow = smoke.smoke_test(
        "recipe_card_workflow", AGENTS["recipe_card_workflow"], "p", "r", "b"
    )
    assert workflow.status == checks.SKIP


def test_smoke_test_fails_when_not_deployed(monkeypatch):
    monkeypatch.setattr(smoke, "find_resource_name", lambda *args: None)
    result = smoke.smoke_test("basic_assistant", AGENTS["basic_assistant"], "p", "r", "b")
    assert result.status == checks.FAIL


def test_smoke_test_passes_on_a_text_answer(monkeypatch):
    from deploy import runtime

    remote = SimpleNamespace(
        stream_query=Mock(return_value=iter([{"content": {"parts": [{"text": "I can help."}]}}]))
    )
    client = SimpleNamespace(agent_engines=SimpleNamespace(get=Mock(return_value=remote)))
    monkeypatch.setattr(smoke, "find_resource_name", lambda *args: "projects/p/x")
    monkeypatch.setattr(runtime, "build_client", lambda *args: client)
    result = smoke.smoke_test("basic_assistant", AGENTS["basic_assistant"], "p", "r", "b")
    assert (result.status, result.detail) == (checks.OK, "I can help.")
    assert remote.stream_query.call_args.kwargs["user_id"] == smoke.SMOKE_TEST_USER_ID


# Runner


def test_every_entry_runs_and_workflows_go_last():
    agents = run.selected_agents(None)
    assert sorted(agents) == sorted(AGENTS)
    kinds = [AGENTS[name].source_root == WORKFLOW_ROOT for name in agents]
    assert kinds == sorted(kinds)


def test_unknown_agent_is_rejected_before_anything_runs():
    with pytest.raises(SystemExit):
        run.selected_agents(["not_an_agent"])


def test_each_agent_gets_a_clean_environment(monkeypatch):
    monkeypatch.delenv("CONFIG_PARAMETER", raising=False)
    with run.agent_environment():
        os.environ["CONFIG_PARAMETER"] = "basic-assistant-config"
    assert "CONFIG_PARAMETER" not in os.environ


def test_release_stops_at_the_first_failure(monkeypatch):
    seen = []

    def fake_release(agent, *, skip_register):
        seen.append(os.environ.get("CONFIG_PARAMETER"))
        os.environ["CONFIG_PARAMETER"] = f"{agent}-config"
        if agent == "b":
            raise SystemExit("deploy failed")
        return f"engine-{agent}"

    monkeypatch.setattr(run, "release", fake_release)
    results = run.run_releases(["a", "b", "c"], skip_register=True)
    assert [(r.scope, r.status) for r in results] == [
        ("a", checks.OK),
        ("b", checks.FAIL),
        ("c", checks.SKIP),
    ]
    # Agent b did not inherit agent a's parameter.
    assert seen == [None, None]


def test_failed_preflight_changes_nothing(monkeypatch):
    monkeypatch.setattr(run, "load_target_environment", lambda: "dev")
    monkeypatch.setattr(
        run, "run_checks", lambda agents: [checks.Check("(project)", "project", checks.FAIL)]
    )
    releases = Mock()
    monkeypatch.setattr(run, "run_releases", releases)
    assert run.main(["all", "--agent", "basic_assistant"]) == 1
    releases.assert_not_called()


def test_render_aligns_columns():
    table = checks.render(
        [checks.Check("a", "one", checks.OK, "fine"), checks.Check("bbb", "two", checks.FAIL)]
    )
    assert table.splitlines() == ["a    one  OK    fine", "bbb  two  FAIL"]
