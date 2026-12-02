"""Stage three: email the digest to the published recipients.

No model, so nothing a model writes can change who receives the message or
what server sends it. Recipients come from the parameter; the password is
read from Secret Manager at send time under the workflow's own identity.
"""

from __future__ import annotations

import asyncio
import html
import json
from collections.abc import AsyncGenerator, Mapping
from typing import Any

from gemini_shared import get_runtime_config
from gemini_shared.connectors.emailer import send_email
from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types

from ..config import BOOTSTRAP
from .analyst import DIGEST_STATE_KEY, Digest
from .metrics_reader import METRICS_STATE_KEY

DELIVERY_STATE_KEY = "delivery"
SEVERITY_LABELS = {"alert": "Alert", "watch": "Watch", "good_news": "Good news"}
SEVERITY_COLORS = {"alert": "#b3261e", "watch": "#8a5a00", "good_news": "#1e6b3a"}


def _load(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def render_subject(prefix: str, latest_day: str, digest: Digest) -> str:
    return f"{prefix} for {latest_day}: {digest.subject}"


def render_text(digest: Digest, latest_day: str, table: str) -> str:
    lines = [digest.summary, ""]
    for insight in digest.insights:
        lines.append(f"[{SEVERITY_LABELS[insight.severity]}] {insight.headline}")
        lines.append(f"  {insight.detail}")
        lines.append("")
    if digest.next_steps:
        lines.append("Next steps")
        lines.extend(f"  - {step}" for step in digest.next_steps)
        lines.append("")
    lines.append(f"Data for {latest_day} from {table}.")
    return "\n".join(lines)


def render_html(digest: Digest, latest_day: str, table: str) -> str:
    """Escaped throughout: every string here came from a model or a table."""
    e = html.escape
    items = "".join(
        f'<li style="margin-bottom:12px"><strong style="color:{SEVERITY_COLORS[i.severity]}">'
        f"{e(SEVERITY_LABELS[i.severity])}</strong> {e(i.headline)}<br>{e(i.detail)}</li>"
        for i in digest.insights
    )
    steps = (
        "<h3>Next steps</h3><ul>" + "".join(f"<li>{e(s)}</li>" for s in digest.next_steps) + "</ul>"
        if digest.next_steps
        else ""
    )
    return (
        '<div style="font-family:Arial,sans-serif;max-width:640px">'
        f"<p>{e(digest.summary)}</p><ul style='padding-left:18px'>{items}</ul>{steps}"
        f'<p style="color:#666;font-size:12px">Data for {e(latest_day)} from {e(table)}.</p>'
        "</div>"
    )


def deliver(state: Mapping[str, Any]) -> dict[str, object]:
    config = get_runtime_config()
    if config.email is None or config.analytics_digest is None:
        raise RuntimeError(
            "This runtime's parameter needs both email and analytics_digest settings "
            "before the digest can be sent."
        )
    metrics = _load(state[METRICS_STATE_KEY])
    digest = Digest.model_validate(_load(state[DIGEST_STATE_KEY]))
    latest_day = metrics["latest_day"]
    table = config.analytics_digest.table
    return send_email(
        config.email,
        BOOTSTRAP.project_id,
        config.analytics_digest.recipients,
        render_subject(config.analytics_digest.subject_prefix, latest_day, digest),
        render_text(digest, latest_day, table),
        render_html(digest, latest_day, table),
    )


class DigestMailer(BaseAgent):
    """Sends the digest and records where it went."""

    output_key: str = DELIVERY_STATE_KEY

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        result = await asyncio.to_thread(deliver, dict(ctx.session.state))
        sent_to = len(result["recipients"])
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            branch=ctx.branch,
            content=types.Content(
                role="model",
                parts=[types.Part(text=f"Digest {result['status']} to {sent_to} recipients.")],
            ),
            actions=EventActions(state_delta={self.output_key: result}),
        )


digest_mailer = DigestMailer(
    name="digest_mailer",
    description="Emails the digest to the recipients in the published settings.",
)
