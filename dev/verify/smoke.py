"""Ask each deployed runtime one cheap question and require an answer."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

from deploy.state import find_resource_name
from registry import AgentSpec

from verify.checks import FAIL, OK, SKIP, Check

SMOKE_TEST_USER_ID = "release-smoke-test"
CHECK_NAME = "smoke test"


def reply_text(events: Iterable[Any]) -> str:
    """Join the text parts of the events an ADK runtime streams back."""
    texts: list[str] = []
    for event in events:
        content = event.get("content") if isinstance(event, dict) else None
        for part in (content or {}).get("parts") or ():
            text = part.get("text") if isinstance(part, dict) else None
            if text and not part.get("thought"):
                texts.append(text)
    return "".join(texts)


def _query(remote: Any, message: str) -> list[Any]:
    if hasattr(remote, "stream_query"):
        return list(remote.stream_query(user_id=SMOKE_TEST_USER_ID, message=message))

    async def collect() -> list[Any]:
        return [
            event
            async for event in remote.async_stream_query(
                user_id=SMOKE_TEST_USER_ID, message=message
            )
        ]

    return asyncio.run(collect())


def smoke_test(
    agent_name: str, spec: AgentSpec, project_id: str, location: str, staging_bucket: str
) -> Check:
    if spec.uses_delegated_auth:
        return Check(
            agent_name,
            CHECK_NAME,
            SKIP,
            "its tools need a signed-in user's token; try it in Gemini Enterprise",
        )
    if spec.schedule is not None:
        return Check(
            agent_name,
            CHECK_NAME,
            SKIP,
            "runs on its schedule; a test message would run it for real",
        )
    if not spec.smoke_test_prompt:
        return Check(agent_name, CHECK_NAME, SKIP, "no smoke_test_prompt in its AgentSpec")
    resource = find_resource_name(agent_name, project_id, location)
    if resource is None:
        return Check(agent_name, CHECK_NAME, FAIL, "not deployed in this project and region")

    from deploy.runtime import build_client

    try:
        client = build_client(project_id, location, staging_bucket)
        remote = client.agent_engines.get(name=resource)
        text = reply_text(_query(remote, spec.smoke_test_prompt))
    except Exception as exc:  # Any failure is the result being reported.
        return Check(agent_name, CHECK_NAME, FAIL, f"{type(exc).__name__}: {exc}")
    if not text.strip():
        return Check(agent_name, CHECK_NAME, FAIL, "the runtime answered with no text")
    preview = " ".join(text.split())
    return Check(agent_name, CHECK_NAME, OK, preview[:80] + ("..." if len(preview) > 80 else ""))
