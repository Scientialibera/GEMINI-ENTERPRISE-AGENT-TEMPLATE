"""A daily email that says what changed in the analytics table and why it matters.

Cloud Scheduler sends one message a day; nobody chats with this workflow, and
it is not registered in Gemini Enterprise, so no user can make it send mail.

    metrics_reader -> state["metrics"]   fixed SQL, no model
    analyst        -> state["digest"]    the model turns numbers into insights
    digest_mailer  -> state["delivery"]  the shared emailer, no model

Only the middle stage uses a model. The numbers it reads are computed in code,
so a figure in the email is one the query produced, and the stage that sends
mail cannot be talked into sending anything else.

The workflow runs as its own Agent Identity, which may read one table and one
secret. There is no signed-in user on a schedule, so it cannot borrow one.
"""

from __future__ import annotations

from gemini_shared.runtime import create_app
from google.adk.agents import SequentialAgent

from .config import BOOTSTRAP
from .stages import analyst, digest_mailer, metrics_reader

root_agent = SequentialAgent(
    name="analytics_digest_workflow",
    description=(
        "Reads yesterday's channel metrics, compares them with the recent baseline, "
        "writes the insights and emails them to the configured recipients."
    ),
    sub_agents=[metrics_reader, analyst, digest_mailer],
)

app = create_app(root_agent, BOOTSTRAP)
