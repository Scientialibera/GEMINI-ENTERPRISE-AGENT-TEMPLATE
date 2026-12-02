"""Resolve the per-agent OAuth client selected by the developer."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from config.environment import deploy_target
from paths import DEV_DIR
from registry import AGENTS, AgentSpec

OAUTH_CLIENTS_ENV = "OAUTH_CLIENTS"

# The JSON the console offers when a client is created, saved per environment
# and agent. The whole folder is ignored by Git; the secret in it is copied into
# Secret Manager on the first registration and read from there afterwards.
OAUTH_CLIENT_DIR = DEV_DIR / ".oauth"
WEB_CLIENT_KEY = "web"


@dataclass(frozen=True, slots=True)
class OAuthClientFile:
    client_id: str
    client_secret: str
    redirect_uris: tuple[str, ...]


def oauth_client_file_path(agent_name: str) -> Path:
    """Where the downloaded client JSON for this agent and environment belongs."""
    return OAUTH_CLIENT_DIR / deploy_target() / f"{agent_name}.json"


def read_oauth_client_file(agent_name: str) -> OAuthClientFile | None:
    """Read a downloaded console client, or None when there is no file."""
    path = oauth_client_file_path(agent_name)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"{path} is not readable JSON: {exc}") from exc
    client = payload.get(WEB_CLIENT_KEY) if isinstance(payload, dict) else None
    if not isinstance(client, dict):
        raise SystemExit(
            f"{path} is not a Web application client. Gemini Enterprise needs that type; "
            "create one in the console and download its JSON again."
        )
    client_id = str(client.get("client_id", "")).strip()
    client_secret = str(client.get("client_secret", "")).strip()
    if not client_id or not client_secret:
        raise SystemExit(f"{path} has no client_id or client_secret.")
    uris = client.get("redirect_uris") or ()
    return OAuthClientFile(client_id, client_secret, tuple(str(uri) for uri in uris))


def oauth_client_id_for(agent_name: str, spec: AgentSpec) -> str:
    """Read the per-agent override, then the OAUTH_CLIENTS map, then the client file."""
    override = os.getenv(spec.oauth_client_id_env, "").strip()
    if override:
        return override
    mapped = _parse_oauth_clients().get(agent_name, "")
    if mapped:
        return mapped
    downloaded = read_oauth_client_file(agent_name)
    return downloaded.client_id if downloaded else ""


def _parse_oauth_clients() -> dict[str, str]:
    """Parse OAUTH_CLIENTS, a comma-separated list of agent=client_id pairs."""
    raw = os.getenv(OAUTH_CLIENTS_ENV, "").strip()
    if not raw:
        return {}

    clients: dict[str, str] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if "=" not in entry:
            raise SystemExit(f"{OAUTH_CLIENTS_ENV} entry '{entry}' must use agent=client_id.")
        agent, _, client_id = entry.partition("=")
        agent, client_id = agent.strip(), client_id.strip()
        if agent in clients:
            raise SystemExit(f"{OAUTH_CLIENTS_ENV} lists '{agent}' more than once.")
        if agent not in AGENTS:
            raise SystemExit(
                f"{OAUTH_CLIENTS_ENV} names unknown agent '{agent}'. "
                f"Choose one of: {', '.join(sorted(AGENTS))}."
            )
        clients[agent] = client_id
    return clients
