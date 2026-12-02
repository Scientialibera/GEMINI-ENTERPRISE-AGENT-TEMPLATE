"""Send email through the organization's SMTP relay, for any agent.

One emailer for the repository. An agent supplies the message; the server,
sender and the Secret Manager name of the password come from its published
``email`` settings, so moving to another provider is a parameter change.
"""

from __future__ import annotations

import smtplib
import ssl
from collections.abc import Sequence
from email.message import EmailMessage
from email.utils import make_msgid

from ..config.runtime_config import EmailSettings
from .secrets import read_secret

SMTP_TIMEOUT_SECONDS = 30
MAX_SUBJECT_LENGTH = 200


class EmailPolicyError(ValueError):
    """The message was refused before anything was sent."""


def check_recipients(settings: EmailSettings, recipients: Sequence[str]) -> list[str]:
    """Refuse an empty list or any address outside the allowed domains."""
    addresses = list(dict.fromkeys(address.strip() for address in recipients if address.strip()))
    if not addresses:
        raise EmailPolicyError("No recipients were given.")
    allowed = settings.allowed_recipient_domains
    if allowed:
        outside = [a for a in addresses if a.rsplit("@", 1)[-1].lower() not in allowed]
        if outside:
            raise EmailPolicyError(
                f"Refusing to email outside the allowed domains: {', '.join(outside)}."
            )
    return addresses


def build_message(
    settings: EmailSettings,
    recipients: Sequence[str],
    subject: str,
    text_body: str,
    html_body: str | None = None,
) -> EmailMessage:
    subject = " ".join(subject.split())[:MAX_SUBJECT_LENGTH]
    message = EmailMessage()
    message["From"] = settings.sender
    message["To"] = ", ".join(recipients)
    message["Subject"] = subject
    message["Message-ID"] = make_msgid(domain=settings.sender.rsplit("@", 1)[-1])
    message.set_content(text_body)
    if html_body:
        message.add_alternative(html_body, subtype="html")
    return message


def send_email(
    settings: EmailSettings,
    project_id: str,
    recipients: Sequence[str],
    subject: str,
    text_body: str,
    html_body: str | None = None,
) -> dict[str, object]:
    """Send one message and report where it went. The password is never returned."""
    addresses = check_recipients(settings, recipients)
    message = build_message(settings, addresses, subject, text_body, html_body)
    password = read_secret(settings.password_secret, project_id)
    username = settings.smtp_username or settings.sender
    context = ssl.create_default_context()

    if settings.security == "ssl":
        server = smtplib.SMTP_SSL(
            settings.smtp_host, settings.smtp_port, timeout=SMTP_TIMEOUT_SECONDS, context=context
        )
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=SMTP_TIMEOUT_SECONDS)
    with server:
        if settings.security == "starttls":
            server.starttls(context=context)
        server.login(username, password)
        refused = server.send_message(message)

    return {
        "status": "sent" if not refused else "partially_sent",
        "message_id": message["Message-ID"],
        "recipients": [a for a in addresses if a not in refused],
        "refused": sorted(refused),
    }
