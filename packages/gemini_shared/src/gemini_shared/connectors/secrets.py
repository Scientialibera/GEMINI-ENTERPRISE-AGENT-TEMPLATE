"""Read a secret with the runtime's own identity.

Secrets are never baked into a runtime's environment. An agent reads one when
it needs it, under its own Agent Identity, which is granted access to that one
secret and nothing else. The using agent lists ``google-cloud-secret-manager``
among its own dependencies.
"""

from __future__ import annotations

from google.cloud import secretmanager

SECRET_PREFIX = "projects/"  # noqa: S105 (a resource prefix)
VERSION_SEGMENT = "/versions/"
LATEST = "latest"


def secret_version_name(secret: str, project_id: str) -> str:
    """Accept a secret id, a secret name or a version name; return a version name."""
    secret = secret.strip()
    if not secret:
        raise ValueError("No secret was named.")
    name = secret if secret.startswith(SECRET_PREFIX) else f"projects/{project_id}/secrets/{secret}"
    return name if VERSION_SEGMENT in name else f"{name}{VERSION_SEGMENT}{LATEST}"


def read_secret(secret: str, project_id: str) -> str:
    """Return the secret's value. Never log or return it to a model."""
    client = secretmanager.SecretManagerServiceClient()
    response = client.access_secret_version(name=secret_version_name(secret, project_id))
    return response.payload.data.decode("utf-8").strip()
