"""The daily analytics digest: seed data, comparison, emailer, IAM and schedule."""

import asyncio
import datetime
import importlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from analytics_digest_workflow.stages.analyst import Digest
from config import bootstrap
from fixtures import bigquery_fixture as fixture
from gemini_shared.config.runtime_config import (
    AnalyticsDigestSettings,
    EmailSettings,
    RuntimeConfig,
)
from gemini_shared.connectors import emailer, secrets
from iam import apply_agent_identity_iam as iam
from registry import AGENTS
from scheduling import scheduler
from verify import checks, preflight, smoke

# The stages package exports each stage under its module's name, so the modules
# themselves are loaded by path.
mailer = importlib.import_module("analytics_digest_workflow.stages.digest_mailer")
reader = importlib.import_module("analytics_digest_workflow.stages.metrics_reader")

SPEC = AGENTS["analytics_digest_workflow"]
AS_OF = datetime.date(2026, 12, 2)
EMAIL = EmailSettings(
    smtp_host="smtp.example.com",
    sender="digest@example.com",
    password_secret="smtp-password",  # noqa: S106 (a secret's name, not its value)
    allowed_recipient_domains=["example.com"],
)
DIGEST_SETTINGS = AnalyticsDigestSettings(
    table="acme-analytics.web.daily_channel_metrics", recipients=["team@example.com"]
)


@pytest.fixture
def digest_env(monkeypatch):
    monkeypatch.setenv("EMAIL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("EMAIL_SENDER", "digest@example.com")
    monkeypatch.setenv("EMAIL_PASSWORD_SECRET", "smtp-password")
    monkeypatch.setenv("ANALYTICS_DIGEST_TABLE", "acme-analytics.web.daily_channel_metrics")
    monkeypatch.setenv("ANALYTICS_DIGEST_RECIPIENTS", "team@example.com, lead@example.com")
    monkeypatch.setenv("SCHEDULER_SERVICE_ACCOUNT", "agent-scheduler@acme.iam.gserviceaccount.com")


# Seed data and the comparison


def test_seed_rows_cover_every_channel_and_day():
    rows = fixture.analytics_rows(AS_OF)
    assert len(rows) == fixture.ANALYTICS_DAYS * len(fixture.ANALYTICS_CHANNELS)
    assert max(row["metric_date"] for row in rows) == "2026-12-01"
    assert fixture.analytics_rows(AS_OF) == rows, "seed data must be repeatable"


def test_comparison_finds_the_planted_stories():
    summary = reader.summarize(fixture.analytics_rows(AS_OF), 28)
    channels = summary["channels"]
    assert summary["latest_day"] == "2026-12-01"
    paid = channels["paid_search"]
    assert paid["conversion_rate"]["change_vs_baseline"] < -0.3
    assert abs(paid["sessions"]["change_vs_baseline"]) < 0.15, "traffic holds while sales fall"
    assert channels["email"]["sessions"]["change_vs_baseline"] > 1.0
    assert channels["organic_search"]["sessions"]["change_vs_baseline"] > 0.05
    notable = {(item["channel"], item["metric"]) for item in summary["notable_changes"]}
    assert ("paid_search", "conversion_rate") in notable
    assert ("email", "sessions") in notable
    assert "all_channels" in channels
    json.dumps(summary)


def test_channel_missing_its_latest_day_is_reported():
    rows = [
        r
        for r in fixture.analytics_rows(AS_OF)
        if not (r["channel"] == "referral" and r["metric_date"] == "2026-12-01")
    ]
    assert reader.summarize(rows, 28)["missing_latest_day"] == ["referral"]


def test_empty_table_fails_clearly():
    with pytest.raises(RuntimeError, match="no rows"):
        reader.summarize([], 28)


def test_query_reads_only_the_configured_table():
    assert "@lookback_days" in reader.DAILY_ROWS_SQL
    assert reader.DAILY_ROWS_SQL.count("`{table}`") == 2


def test_metrics_reader_publishes_json_for_the_analyst(monkeypatch):
    config = SimpleNamespace(analytics_digest=DIGEST_SETTINGS)
    monkeypatch.setattr(reader, "get_runtime_config", lambda: config)
    monkeypatch.setattr(
        reader, "read_daily_rows", lambda table, days: fixture.analytics_rows(AS_OF)
    )
    ctx = SimpleNamespace(invocation_id="inv", branch=None)

    async def collect():
        return [event async for event in reader.metrics_reader._run_async_impl(ctx)]

    (event,) = asyncio.run(collect())
    published = json.loads(event.actions.state_delta["metrics"])
    assert published["latest_day"] == "2026-12-01"


def test_metrics_reader_needs_published_settings(monkeypatch):
    monkeypatch.setattr(
        reader, "get_runtime_config", lambda: SimpleNamespace(analytics_digest=None)
    )

    async def collect():
        return [e async for e in reader.metrics_reader._run_async_impl(SimpleNamespace())]

    with pytest.raises(RuntimeError, match="analytics_digest"):
        asyncio.run(collect())


# The mailer stage


def _digest(**overrides):
    payload = {
        "subject": "Paid search conversions fell",
        "summary": "Paid search converted 40% less.",
        "insights": [{"headline": "Paid search", "detail": "Down", "severity": "alert"}],
        "next_steps": ["Check the checkout tag."],
    } | overrides
    return Digest.model_validate(payload)


def test_html_escapes_model_and_table_text():
    digest = _digest(summary="<script>alert(1)</script>")
    body = mailer.render_html(digest, "2026-12-01", "a.b.c")
    assert "<script>" not in body
    assert "&lt;script&gt;" in body


def test_subject_carries_prefix_and_date():
    subject = mailer.render_subject("Daily analytics digest", "2026-12-01", _digest())
    assert subject == "Daily analytics digest for 2026-12-01: Paid search conversions fell"


def test_mailer_sends_to_published_recipients_only(monkeypatch):
    config = SimpleNamespace(email=EMAIL, analytics_digest=DIGEST_SETTINGS)
    monkeypatch.setattr(mailer, "get_runtime_config", lambda: config)
    send = Mock(return_value={"status": "sent", "recipients": ["team@example.com"]})
    monkeypatch.setattr(mailer, "send_email", send)
    state = {"metrics": json.dumps({"latest_day": "2026-12-01"}), "digest": _digest().model_dump()}
    mailer.deliver(state)
    args = send.call_args.args
    assert args[0] is EMAIL
    assert args[2] == ["team@example.com"]


def test_mailer_refuses_without_email_settings(monkeypatch):
    config = SimpleNamespace(email=None, analytics_digest=DIGEST_SETTINGS)
    monkeypatch.setattr(mailer, "get_runtime_config", lambda: config)
    with pytest.raises(RuntimeError, match="email and analytics_digest"):
        mailer.deliver({})


# Settings


@pytest.mark.parametrize(
    "recipient", ["not-an-address", "a@b.com\nBcc: x@evil.com", "a@b.com, c@d.com"]
)
def test_recipients_must_be_single_plain_addresses(recipient):
    with pytest.raises(ValueError):
        AnalyticsDigestSettings(table="acme-analytics.web.t", recipients=[recipient])


def test_table_must_be_fully_qualified():
    with pytest.raises(ValueError, match=r"project\.dataset\.table"):
        AnalyticsDigestSettings(table="web.t", recipients=["a@b.com"])


def test_plain_smtp_is_not_offered():
    with pytest.raises(ValueError):
        EmailSettings(smtp_host="h", sender="a@b.com", password_secret="s", security="none")  # noqa: S106


def test_runtime_config_accepts_both_blocks():
    config = RuntimeConfig(
        config_revision="r",
        model="m",
        instruction="i",
        email=EMAIL.model_dump(),
        analytics_digest=DIGEST_SETTINGS.model_dump(),
    )
    assert config.analytics_digest.lookback_days == 28


# The shared emailer


def test_recipients_outside_allowed_domains_are_refused():
    with pytest.raises(emailer.EmailPolicyError, match="outside the allowed domains"):
        emailer.check_recipients(EMAIL, ["team@example.com", "someone@gmail.com"])


def test_empty_recipient_list_is_refused():
    with pytest.raises(emailer.EmailPolicyError, match="No recipients"):
        emailer.check_recipients(EMAIL, [" "])


def test_subject_cannot_add_a_header():
    message = emailer.build_message(EMAIL, ["team@example.com"], "Hi\nBcc: x@evil.com", "body")
    assert "\n" not in message["Subject"]
    assert message["Bcc"] is None


def test_send_uses_starttls_and_never_returns_the_password(monkeypatch):
    server = MagicMock()
    server.__enter__.return_value = server
    server.send_message.return_value = {}
    smtp = Mock(return_value=server)
    monkeypatch.setattr(emailer.smtplib, "SMTP", smtp)
    monkeypatch.setattr(emailer, "read_secret", lambda name, project: "s3cr3t-value")
    result = emailer.send_email(EMAIL, "acme", ["team@example.com"], "Subject", "Body")
    smtp.assert_called_once_with("smtp.example.com", 587, timeout=emailer.SMTP_TIMEOUT_SECONDS)
    server.starttls.assert_called_once()
    server.login.assert_called_once_with("digest@example.com", "s3cr3t-value")
    assert result["status"] == "sent"
    assert "s3cr3t-value" not in json.dumps(result)


def test_ssl_mode_connects_with_implicit_tls(monkeypatch):
    server = MagicMock()
    server.__enter__.return_value = server
    server.send_message.return_value = {}
    smtp_ssl = Mock(return_value=server)
    monkeypatch.setattr(emailer.smtplib, "SMTP_SSL", smtp_ssl)
    monkeypatch.setattr(emailer, "read_secret", lambda name, project: "pw")
    settings = EMAIL.model_copy(update={"security": "ssl", "smtp_port": 465})
    emailer.send_email(settings, "acme", ["team@example.com"], "S", "B")
    smtp_ssl.assert_called_once()
    server.starttls.assert_not_called()


@pytest.mark.parametrize(
    ("secret", "expected"),
    [
        ("smtp-password", "projects/acme/secrets/smtp-password/versions/latest"),
        ("projects/other/secrets/pw", "projects/other/secrets/pw/versions/latest"),
        ("projects/other/secrets/pw/versions/3", "projects/other/secrets/pw/versions/3"),
    ],
)
def test_secret_names_resolve(secret, expected):
    assert secrets.secret_version_name(secret, "acme") == expected


# Registry, seeding and IAM


def test_digest_is_scheduled_and_never_registered():
    assert SPEC.schedule is not None
    assert not SPEC.register_in_gemini_enterprise
    assert not SPEC.uses_delegated_auth


def test_smoke_test_never_triggers_the_email():
    result = smoke.smoke_test("analytics_digest_workflow", SPEC, "p", "r", "b")
    assert result.status == checks.SKIP


def test_seeded_settings_are_built_and_validated(digest_env):
    blocks = bootstrap.seeded_settings(SPEC)
    assert blocks["analytics_digest"]["recipients"] == ["team@example.com", "lead@example.com"]
    assert blocks["email"]["smtp_port"] == 587


def test_bad_seeded_settings_stop_the_release(digest_env, monkeypatch):
    monkeypatch.setenv("ANALYTICS_DIGEST_RECIPIENTS", "team@example.com;lead@example.com")
    with pytest.raises(SystemExit, match="Invalid analytics_digest settings"):
        bootstrap.seeded_settings(SPEC)


def test_missing_blocks_are_added_but_published_ones_are_kept(monkeypatch):
    current = RuntimeConfig(
        config_revision="r", model="m", instruction="i", email=EMAIL.model_dump()
    )
    added = Mock()
    monkeypatch.setattr(bootstrap, "_add_parameter_version", added)
    other_email = EMAIL.model_copy(update={"smtp_host": "other.example.com"}).model_dump()
    blocks = {"email": other_email, "analytics_digest": DIGEST_SETTINGS.model_dump()}
    bootstrap._publish_missing_settings("acme", "param", "global", current, blocks)
    published = json.loads(added.call_args.args[4])
    assert published["email"]["smtp_host"] == "smtp.example.com"
    assert published["analytics_digest"]["table"] == DIGEST_SETTINGS.table


def test_nothing_is_published_when_nothing_is_missing(monkeypatch):
    current = RuntimeConfig(config_revision="r", model="m", instruction="i")
    added = Mock()
    monkeypatch.setattr(bootstrap, "_add_parameter_version", added)
    bootstrap._publish_missing_settings("acme", "param", "global", current, {})
    added.assert_not_called()


def test_identity_reads_one_table_and_one_secret(digest_env):
    assert iam.requested_table_roles(SPEC) == {
        "acme-analytics.web.daily_channel_metrics": ("roles/bigquery.dataViewer",)
    }
    assert iam.requested_secret_roles(SPEC, "acme") == {
        ("acme", "smtp-password"): ("roles/secretmanager.secretAccessor",)
    }
    assert iam.requested_project_roles(SPEC) == ("roles/bigquery.jobUser",)


def test_unset_placeholders_grant_nothing():
    assert iam.requested_table_roles(SPEC) == {}
    assert iam.requested_secret_roles(SPEC, "acme") == {}


def test_secret_in_another_project_is_granted_there():
    assert iam.secret_location("projects/vault/secrets/pw", "acme") == ("vault", "pw")
    with pytest.raises(SystemExit):
        iam.secret_location("not a secret/", "acme")


def test_table_grant_adds_once_and_keeps_other_bindings(monkeypatch):
    from google.cloud import bigquery

    policy = SimpleNamespace(bindings=[{"role": "roles/bigquery.dataOwner", "members": {"x"}}])
    client = Mock()
    client.get_iam_policy.return_value = policy
    monkeypatch.setattr(bigquery, "Client", lambda **kwargs: client)
    assert iam.grant_table_roles(
        "acme-analytics.web.t", "principal://p", ("roles/bigquery.dataViewer",)
    )
    assert {"role": "roles/bigquery.dataViewer", "members": {"principal://p"}} in policy.bindings
    assert policy.bindings[0]["members"] == {"x"}
    client.set_iam_policy.reset_mock()
    assert not iam.grant_table_roles(
        "acme-analytics.web.t", "principal://p", ("roles/bigquery.dataViewer",)
    )
    client.set_iam_policy.assert_not_called()


# Scheduling


def test_job_posts_one_message_to_the_runtime(digest_env):
    resource = "projects/123/locations/us-central1/reasoningEngines/9"
    args = scheduler.job_arguments(
        SPEC, "acme", "us-central1", resource, "sa@acme.iam.gserviceaccount.com", update=False
    )
    assert args[:5] == ["scheduler", "jobs", "create", "http", "analytics-digest-workflow-schedule"]
    assert (
        f"--uri=https://us-central1-aiplatform.googleapis.com/v1/{resource}:streamQuery?alt=sse"
        in args
    )
    assert "--max-retry-attempts=0" in args
    assert "--headers=Content-Type=application/json" in args
    body = json.loads(next(a for a in args if a.startswith("--message-body=")).split("=", 1)[1])
    assert body["class_method"] == "async_stream_query"
    assert body["input"]["message"] == SPEC.schedule.message


def test_update_uses_the_update_header_flag(digest_env):
    args = scheduler.job_arguments(SPEC, "acme", "us-central1", "r", "sa@x.com", update=True)
    assert args[2] == "update"
    assert "--update-headers=Content-Type=application/json" in args


def test_environment_can_move_the_timetable(monkeypatch):
    monkeypatch.setenv("ANALYTICS_DIGEST_WORKFLOW_SCHEDULE_CRON", "30 6 * * 1-5")
    monkeypatch.setenv("ANALYTICS_DIGEST_WORKFLOW_SCHEDULE_TIME_ZONE", "America/Toronto")
    assert scheduler.effective_timetable(SPEC) == ("30 6 * * 1-5", "America/Toronto")


def test_schedule_is_created_then_updated(digest_env, monkeypatch):
    calls = []

    def fake_gcloud(args, check=True):
        calls.append(list(args))
        exists = args[2] == "describe" and len(calls) > 2
        return SimpleNamespace(returncode=0 if exists else 1)

    monkeypatch.setattr(scheduler, "run_gcloud", fake_gcloud)
    scheduler.ensure_schedule(SPEC, "acme", "us-central1", "r")
    scheduler.ensure_schedule(SPEC, "acme", "us-central1", "r")
    verbs = [c[2] for c in calls if c[2] != "describe"]
    assert verbs == ["create", "update"]


def test_schedule_needs_the_scheduler_account(monkeypatch):
    with pytest.raises(SystemExit, match="SCHEDULER_SERVICE_ACCOUNT"):
        scheduler.ensure_schedule(SPEC, "acme", "us-central1", "r")


def test_unscheduled_entry_creates_no_job():
    assert scheduler.ensure_schedule(AGENTS["basic_assistant"], "acme", "us-central1", "r") is None


# Preflight


def test_preflight_reports_missing_secret_and_account(digest_env, monkeypatch):
    monkeypatch.setattr(preflight, "missing_services", lambda project, extra=(): ())
    monkeypatch.setattr(preflight, "_table_exists", lambda table: True)
    monkeypatch.setattr(preflight, "_secret_exists", lambda project, name: False)
    monkeypatch.setattr(preflight, "_service_account_exists", lambda project, email: False)
    result = {
        c.name: c for c in preflight._resource_checks("analytics_digest_workflow", SPEC, "acme")
    }
    assert result["entry APIs"].status == checks.OK
    assert result["BigQuery table"].status == checks.OK
    assert result["secret"].status == checks.FAIL
    assert result["scheduler account"].status == checks.FAIL
