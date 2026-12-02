"""Parse developer environment settings."""

import os

TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    raise SystemExit(f"{name} must be true or false.")


def configured_value(name: str) -> str:
    """Return a stripped value, or an empty string for an unset placeholder."""
    value = os.getenv(name, "").strip()
    return "" if "REPLACE" in value or "<" in value else value


# Which environment a command targets. Each one reads its own dev/.env.<name>,
# so a single shell can release to dev and, deliberately, to qa or prod.
DEPLOY_TARGET_ENV = "DEPLOY_TARGET"
CONFIRM_PROJECT_ENV = "CONFIRM_PROJECT"
DEV_TARGET = "dev"
DEPLOY_TARGETS = (DEV_TARGET, "qa", "prod")
# Shared environments. Nothing is created in them that foundation IaC owns,
# and every remote command must name the project it is about to change.
PROTECTED_TARGETS = frozenset({"qa", "prod"})


def deploy_target() -> str:
    """Return the selected environment, dev unless DEPLOY_TARGET says otherwise."""
    target = os.getenv(DEPLOY_TARGET_ENV, "").strip().lower() or DEV_TARGET
    if target not in DEPLOY_TARGETS:
        raise SystemExit(f"{DEPLOY_TARGET_ENV} must be one of: {', '.join(DEPLOY_TARGETS)}.")
    return target


def is_protected_target() -> bool:
    """Whether the selected environment is shared rather than a developer sandbox."""
    return deploy_target() in PROTECTED_TARGETS
