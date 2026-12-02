"""Load validated live configuration from Parameter Manager with local fallback."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import UTC, datetime
from typing import Literal

from google.adk.integrations.parameter_manager.parameter_client import ParameterManagerClient
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .bootstrap import DEFAULT_PARAMETER_LOCATION as GLOBAL_PARAMETER_LOCATION
from .bootstrap import get_bootstrap_settings

LOGGER = logging.getLogger(__name__)

GEMINI_MODEL_ENV = "GEMINI_MODEL"
AGENT_INSTRUCTION_ENV = "AGENT_INSTRUCTION"
CONFIG_REVISION_ENV = "CONFIG_REVISION"
ENVIRONMENT_ENV = "ENVIRONMENT"
LOG_LEVEL_ENV = "LOG_LEVEL"
AGENT_IDENTITY_BUCKET_ENV = "AGENT_IDENTITY_BUCKET_NAME"
STORAGE_OBJECT_LIMIT_ENV = "STORAGE_OBJECT_LIMIT"
BIGQUERY_QUERY_ROW_LIMIT_ENV = "BIGQUERY_QUERY_ROW_LIMIT"
TOOL_CALL_LOGGING_ENV = "TOOL_CALL_LOGGING"
STAGE_INSTRUCTIONS_ENV = "STAGE_INSTRUCTIONS"
MANAGED_PROJECT_ENV = "MANAGED_PROJECT"
THINKING_LEVEL_ENV = "THINKING_LEVEL"
TEMPERATURE_ENV = "TEMPERATURE"

# Shared emailer. Any agent that sends mail reads these from its parameter;
# the password itself stays in Secret Manager and only its name is here.
EMAIL_SMTP_HOST_ENV = "EMAIL_SMTP_HOST"
EMAIL_SMTP_PORT_ENV = "EMAIL_SMTP_PORT"
EMAIL_SMTP_SECURITY_ENV = "EMAIL_SMTP_SECURITY"
EMAIL_SMTP_USERNAME_ENV = "EMAIL_SMTP_USERNAME"
EMAIL_SENDER_ENV = "EMAIL_SENDER"
EMAIL_PASSWORD_SECRET_ENV = "EMAIL_PASSWORD_SECRET"  # noqa: S105 (a variable name)
EMAIL_ALLOWED_DOMAINS_ENV = "EMAIL_ALLOWED_RECIPIENT_DOMAINS"
DEFAULT_SMTP_PORT = 587

# Daily analytics digest workflow.
ANALYTICS_DIGEST_TABLE_ENV = "ANALYTICS_DIGEST_TABLE"
ANALYTICS_DIGEST_RECIPIENTS_ENV = "ANALYTICS_DIGEST_RECIPIENTS"
ANALYTICS_DIGEST_LOOKBACK_DAYS_ENV = "ANALYTICS_DIGEST_LOOKBACK_DAYS"
DEFAULT_DIGEST_LOOKBACK_DAYS = 28
DEFAULT_DIGEST_SUBJECT = "Daily analytics digest"

# Deliberately strict: an address lands in a mail header, so anything that
# could add a header or a second recipient is rejected rather than escaped.
EMAIL_ADDRESS_PATTERN = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
TABLE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]{4,61}[a-z0-9]\.[A-Za-z0-9_]+\.[A-Za-z0-9_$-]+$")

# Reasoning depth for every model call. Unset leaves the model's own default,
# which on Gemini 4 models is the main lever on cost, latency and answer
# quality. These are the levels the installed google-genai SDK accepts.
THINKING_LEVELS = ("minimal", "low", "medium", "high")
MIN_TEMPERATURE = 0.0
MAX_TEMPERATURE = 2.0

# How much of a tool call reaches the logs. ADK logs nothing naming a called
# tool, so without this the call sequence is invisible. "full" records the
# arguments a signed-in user's request produced, so it is a deliberate
# debugging choice rather than a default.
TOOL_LOGGING_OFF = "off"
TOOL_LOGGING_NAMES = "names"
TOOL_LOGGING_ARGUMENT_KEYS = "argument_keys"
TOOL_LOGGING_FULL = "full"
TOOL_CALL_LOGGING_LEVELS = (
    TOOL_LOGGING_OFF,
    TOOL_LOGGING_NAMES,
    TOOL_LOGGING_ARGUMENT_KEYS,
    TOOL_LOGGING_FULL,
)

LOCAL_REVISION = "local"
LOCAL_ENVIRONMENT = "local"
DEFAULT_LOG_LEVEL = "DEBUG"
DEFAULT_TOOL_CALL_LOGGING = TOOL_LOGGING_OFF
DEFAULT_STORAGE_OBJECT_LIMIT = 10
DEFAULT_BIGQUERY_QUERY_ROW_LIMIT = 100
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_MAX_MODEL_CALLS = 100
DEFAULT_COMPACTION_THRESHOLD = 100_000
DEFAULT_IMAGE_MODEL = "gemini-3.1-flash-image"
DEFAULT_MAX_REFERENCE_IMAGES = 5
LAST_KNOWN_GOOD_RETRY_SECONDS = 30
PARAMETER_VERSION_SEGMENT = "/versions/"
LATEST_VERSION = "latest"


def _email_address(value: str) -> str:
    value = value.strip()
    if not EMAIL_ADDRESS_PATTERN.fullmatch(value):
        raise ValueError(f"'{value}' is not a plain email address.")
    return value


class EmailSettings(BaseModel):
    """How the shared emailer reaches an SMTP server.

    SMTP keeps the emailer independent of any one provider: Google Workspace's
    relay, SendGrid, Mailgun and Amazon SES all accept it. Plain unencrypted
    SMTP is not offered.
    """

    model_config = ConfigDict(extra="forbid")

    smtp_host: str = Field(min_length=1)
    smtp_port: int = Field(default=DEFAULT_SMTP_PORT, ge=1, le=65535)
    security: Literal["starttls", "ssl"] = "starttls"
    # Defaults to the sender, which is what most providers expect.
    smtp_username: str | None = None
    sender: str
    # Secret Manager secret holding the SMTP password or API key, as a secret
    # id in the runtime's project or a full projects/.../secrets/... name.
    password_secret: str = Field(min_length=1)
    # Empty allows any domain. Set it so that no configuration mistake or
    # model output can send company data outside these domains.
    allowed_recipient_domains: list[str] = Field(default_factory=list)

    @field_validator("sender")
    @classmethod
    def validate_sender(cls, value: str) -> str:
        return _email_address(value)

    @field_validator("allowed_recipient_domains")
    @classmethod
    def normalize_domains(cls, value: list[str]) -> list[str]:
        return [domain.strip().lower().lstrip("@") for domain in value if domain.strip()]


class AnalyticsDigestSettings(BaseModel):
    """What the daily analytics digest reads and who receives it."""

    model_config = ConfigDict(extra="forbid")

    # project.dataset.table
    table: str
    recipients: list[str] = Field(min_length=1)
    lookback_days: int = Field(default=DEFAULT_DIGEST_LOOKBACK_DAYS, ge=7, le=90)
    subject_prefix: str = Field(default=DEFAULT_DIGEST_SUBJECT, min_length=1, max_length=80)

    @field_validator("table")
    @classmethod
    def validate_table(cls, value: str) -> str:
        value = value.strip()
        if not TABLE_ID_PATTERN.fullmatch(value):
            raise ValueError("table must be project.dataset.table.")
        return value

    @field_validator("recipients")
    @classmethod
    def validate_recipients(cls, value: list[str]) -> list[str]:
        return [_email_address(address) for address in value]

    @field_validator("subject_prefix")
    @classmethod
    def validate_subject(cls, value: str) -> str:
        if "\n" in value or "\r" in value:
            raise ValueError("subject_prefix must be a single line.")
        return value.strip()


def _csv(name: str) -> list[str]:
    return [item.strip() for item in os.getenv(name, "").split(",") if item.strip()]


def email_settings_from_env() -> dict[str, object] | None:
    """Email settings from the environment, or None when no host is set.

    Used for local runs and to seed a new parameter, so both read one list.
    """
    host = os.getenv(EMAIL_SMTP_HOST_ENV, "").strip()
    if not host:
        return None
    return {
        "smtp_host": host,
        "smtp_port": os.getenv(EMAIL_SMTP_PORT_ENV, "").strip() or DEFAULT_SMTP_PORT,
        "security": os.getenv(EMAIL_SMTP_SECURITY_ENV, "").strip() or "starttls",
        "smtp_username": os.getenv(EMAIL_SMTP_USERNAME_ENV, "").strip() or None,
        "sender": os.getenv(EMAIL_SENDER_ENV, "").strip(),
        "password_secret": os.getenv(EMAIL_PASSWORD_SECRET_ENV, "").strip(),
        "allowed_recipient_domains": _csv(EMAIL_ALLOWED_DOMAINS_ENV),
    }


def analytics_digest_from_env() -> dict[str, object] | None:
    """Digest settings from the environment, or None when no table is set."""
    table = os.getenv(ANALYTICS_DIGEST_TABLE_ENV, "").strip()
    if not table:
        return None
    return {
        "table": table,
        "recipients": _csv(ANALYTICS_DIGEST_RECIPIENTS_ENV),
        "lookback_days": os.getenv(ANALYTICS_DIGEST_LOOKBACK_DAYS_ENV, "").strip()
        or DEFAULT_DIGEST_LOOKBACK_DAYS,
    }


class RuntimeConfig(BaseModel):
    """Configuration that may change without rebuilding Agent Engine."""

    model_config = ConfigDict(extra="forbid")

    config_revision: str = Field(min_length=1)
    model: str = Field(min_length=1)
    image_model: str = Field(default=DEFAULT_IMAGE_MODEL, min_length=1)
    max_reference_images: int = Field(default=DEFAULT_MAX_REFERENCE_IMAGES, ge=1, le=14)
    instruction: str = Field(min_length=1)
    # Per-stage instructions for a workflow, keyed by stage name. A workflow
    # has no single instruction to publish: its stages each carry their own,
    # and SequentialAgent takes none. Empty means every stage uses the text
    # compiled into its module, so publishing nothing changes nothing.
    stage_instructions: dict[str, str] = Field(default_factory=dict)
    environment: str = Field(default="dev", min_length=1)
    log_level: str = Field(default="INFO", min_length=1)
    agent_identity_bucket_name: str | None = None
    storage_object_limit: int = Field(default=DEFAULT_STORAGE_OBJECT_LIMIT, ge=1, le=100)
    bigquery_query_row_limit: int = Field(default=DEFAULT_BIGQUERY_QUERY_ROW_LIMIT, ge=1, le=10_000)
    max_attempts: int = Field(default=DEFAULT_MAX_ATTEMPTS, ge=1, le=10)
    max_model_calls_per_request: int = Field(default=DEFAULT_MAX_MODEL_CALLS, ge=1, le=100)
    context_compaction_threshold_tokens: int = Field(
        default=DEFAULT_COMPACTION_THRESHOLD, ge=1000, le=1_000_000
    )
    tool_call_logging: str = Field(default=DEFAULT_TOOL_CALL_LOGGING, min_length=1)
    # Generation settings applied to every model call, including workflow
    # stages. None keeps the model's default, so a parameter that predates
    # these fields behaves exactly as before.
    thinking_level: str | None = None
    temperature: float | None = Field(default=None, ge=MIN_TEMPERATURE, le=MAX_TEMPERATURE)
    # The project whose runtime parameters the Parameter Updater inspects and
    # edits. Empty means the project it is deployed in. Live rather than baked
    # in, so pointing it elsewhere is a publish, not a redeploy; the identity
    # still needs Parameter Manager roles in that project.
    managed_project: str | None = Field(default=None, min_length=1)
    # The shared emailer and the daily analytics digest. Absent for every
    # entry that sends no mail; published, so recipients and the reporting
    # table change without a redeploy.
    email: EmailSettings | None = None
    analytics_digest: AnalyticsDigestSettings | None = None

    @field_validator("model", "image_model", "instruction", "config_revision", "environment")
    @classmethod
    def validate_required_text(cls, value: str) -> str:
        if not value.strip() or "REPLACE" in value or value.startswith("<"):
            raise ValueError("Required runtime settings must contain real, non-empty values.")
        return value

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, value: str) -> str:
        value = value.upper()
        if value not in logging.getLevelNamesMapping():
            raise ValueError("log_level must be a Python logging level name.")
        return value

    @field_validator("tool_call_logging")
    @classmethod
    def validate_tool_call_logging(cls, value: str) -> str:
        # Reject a typo at load rather than silently logging nothing.
        value = value.strip().lower()
        if value not in TOOL_CALL_LOGGING_LEVELS:
            raise ValueError(
                f"tool_call_logging must be one of: {', '.join(TOOL_CALL_LOGGING_LEVELS)}."
            )
        return value

    @field_validator("thinking_level")
    @classmethod
    def validate_thinking_level(cls, value: str | None) -> str | None:
        # Reject a typo at load: an unknown level would fail every model call.
        if value is None:
            return None
        value = value.strip().lower()
        if value not in THINKING_LEVELS:
            raise ValueError(f"thinking_level must be one of: {', '.join(THINKING_LEVELS)}.")
        return value


def _required_local_value(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required for local execution.")
    return value


def _local_payload() -> dict[str, object]:
    return {
        "max_attempts": os.getenv("MAX_ATTEMPTS", str(DEFAULT_MAX_ATTEMPTS)),
        "context_compaction_threshold_tokens": os.getenv(
            "CONTEXT_COMPACTION_THRESHOLD_TOKENS", str(DEFAULT_COMPACTION_THRESHOLD)
        ),
        "max_model_calls_per_request": os.getenv(
            "MAX_MODEL_CALLS_PER_REQUEST", str(DEFAULT_MAX_MODEL_CALLS)
        ),
        "config_revision": os.getenv(CONFIG_REVISION_ENV, LOCAL_REVISION).strip() or LOCAL_REVISION,
        "model": _required_local_value(GEMINI_MODEL_ENV),
        "image_model": os.getenv("IMAGE_MODEL", "").strip() or DEFAULT_IMAGE_MODEL,
        "max_reference_images": os.getenv(
            "MAX_REFERENCE_IMAGES", str(DEFAULT_MAX_REFERENCE_IMAGES)
        ),
        "instruction": _required_local_value(AGENT_INSTRUCTION_ENV),
        # Local runs exercise the compiled-in stage text unless a JSON mapping
        # is supplied, so a workstation matches an unpublished deployment.
        "stage_instructions": json.loads(os.getenv(STAGE_INSTRUCTIONS_ENV, "") or "{}"),
        "environment": os.getenv(ENVIRONMENT_ENV, LOCAL_ENVIRONMENT).strip() or LOCAL_ENVIRONMENT,
        "log_level": os.getenv(LOG_LEVEL_ENV, DEFAULT_LOG_LEVEL).strip() or DEFAULT_LOG_LEVEL,
        "agent_identity_bucket_name": os.getenv(AGENT_IDENTITY_BUCKET_ENV, "").strip() or None,
        "storage_object_limit": os.getenv(
            STORAGE_OBJECT_LIMIT_ENV,
            str(DEFAULT_STORAGE_OBJECT_LIMIT),
        ),
        "bigquery_query_row_limit": os.getenv(
            BIGQUERY_QUERY_ROW_LIMIT_ENV,
            str(DEFAULT_BIGQUERY_QUERY_ROW_LIMIT),
        ),
        "tool_call_logging": os.getenv(TOOL_CALL_LOGGING_ENV, DEFAULT_TOOL_CALL_LOGGING).strip()
        or DEFAULT_TOOL_CALL_LOGGING,
        "thinking_level": os.getenv(THINKING_LEVEL_ENV, "").strip() or None,
        "temperature": os.getenv(TEMPERATURE_ENV, "").strip() or None,
        "managed_project": os.getenv(MANAGED_PROJECT_ENV, "").strip() or None,
        "email": email_settings_from_env(),
        "analytics_digest": analytics_digest_from_env(),
    }


class RuntimeConfigStore:
    """Thread-safe TTL cache with last-known-good behavior after first remote load."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._config: RuntimeConfig | None = None
        self._expires_at = 0.0
        self._loaded_at: datetime | None = None
        self._resource_name: str | None = None

    @staticmethod
    def _version_name() -> str | None:
        bootstrap = get_bootstrap_settings()
        parameter = bootstrap.config_parameter
        if not parameter:
            return None
        if PARAMETER_VERSION_SEGMENT in parameter:
            return parameter
        if parameter.startswith("projects/"):
            return f"{parameter.rstrip('/')}{PARAMETER_VERSION_SEGMENT}{LATEST_VERSION}"
        return (
            f"projects/{bootstrap.project_id}/locations/{bootstrap.parameter_location}/"
            f"parameters/{parameter}/versions/{LATEST_VERSION}"
        )

    @staticmethod
    def _load_remote(resource_name: str) -> RuntimeConfig:
        bootstrap = get_bootstrap_settings()
        # location="global" builds a nonexistent regional endpoint; omit it.
        location = bootstrap.parameter_location
        client = (
            ParameterManagerClient()
            if location == GLOBAL_PARAMETER_LOCATION
            else ParameterManagerClient(location=location)
        )
        payload = client.get_parameter(resource_name)
        return RuntimeConfig.model_validate(json.loads(payload))

    def get(self, *, force_refresh: bool = False) -> RuntimeConfig:
        resource_name = self._version_name()
        if resource_name is None:
            config = RuntimeConfig.model_validate(_local_payload())
            self.reset()
            logging.getLogger().setLevel(config.log_level)
            return config

        bootstrap = get_bootstrap_settings()
        with self._lock:
            now = time.monotonic()
            same_resource = self._resource_name == resource_name
            if (
                not force_refresh
                and same_resource
                and self._config is not None
                and now < self._expires_at
            ):
                return self._config
            try:
                loaded = self._load_remote(resource_name)
            except Exception:
                if self._config is None or not same_resource:
                    raise
                LOGGER.warning(
                    "Parameter Manager refresh failed; using last-known-good configuration."
                )
                self._expires_at = now + min(
                    LAST_KNOWN_GOOD_RETRY_SECONDS,
                    bootstrap.refresh_seconds,
                )
                return self._config

            self._config = loaded
            logging.getLogger().setLevel(loaded.log_level)
            self._resource_name = resource_name
            self._loaded_at = datetime.now(UTC)
            self._expires_at = now + bootstrap.refresh_seconds
            return loaded

    def status(self) -> dict[str, object]:
        config = self.get()
        source = (
            "local environment" if self._resource_name is None else "Google Cloud Parameter Manager"
        )
        return {
            "source": source,
            "resource": self._resource_name,
            "config_revision": config.config_revision,
            "loaded_at": self._loaded_at.isoformat() if self._loaded_at else None,
            "cache_seconds": get_bootstrap_settings().refresh_seconds,
            "model": config.model,
            "image_model": config.image_model,
            "max_reference_images": config.max_reference_images,
            # Names only: the texts are long, and what matters operationally is
            # which stages are being overridden rather than what they say.
            "stage_instructions": sorted(config.stage_instructions),
            "environment": config.environment,
            "max_attempts": config.max_attempts,
            "context_compaction_threshold_tokens": config.context_compaction_threshold_tokens,
            "max_model_calls_per_request": config.max_model_calls_per_request,
        }

    def reset(self) -> None:
        with self._lock:
            self._config = None
            self._expires_at = 0.0
            self._loaded_at = None
            self._resource_name = None


runtime_config_store = RuntimeConfigStore()


def get_runtime_config(*, force_refresh: bool = False) -> RuntimeConfig:
    return runtime_config_store.get(force_refresh=force_refresh)


def get_runtime_config_status() -> dict[str, object]:
    return runtime_config_store.status()


def reset_runtime_config_for_tests() -> None:
    runtime_config_store.reset()
