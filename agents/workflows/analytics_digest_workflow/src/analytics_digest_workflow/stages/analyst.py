"""Stage two: turn the computed figures into a short, ranked set of insights.

No tools. The model sees only the comparison the first stage computed, and its
answer must match the Digest schema, so the mailer receives fields rather
than prose it would have to parse.
"""

from __future__ import annotations

from typing import Literal

from gemini_shared import stage_instruction
from gemini_shared.runtime import create_model
from google.adk.agents import LlmAgent
from pydantic import BaseModel, Field

from ..config import BOOTSTRAP

DIGEST_STATE_KEY = "digest"


class Insight(BaseModel):
    headline: str = Field(max_length=120)
    detail: str = Field(max_length=600)
    severity: Literal["alert", "watch", "good_news"]


class Digest(BaseModel):
    subject: str = Field(max_length=90)
    summary: str = Field(max_length=600)
    insights: list[Insight] = Field(min_length=1, max_length=6)
    next_steps: list[str] = Field(default_factory=list, max_length=5)


INSTRUCTION = """You write a daily analytics email for a marketing and commerce team.

Below is a comparison computed from the analytics table. It covers the latest
day and the days before it, per channel and for all channels together. Changes
are fractions: -0.4 means 40% lower. `notable_changes` lists every metric that
moved at least 20% against its baseline, largest first.

{metrics}

Write the digest.

- Lead with what matters most to revenue. A large move on a small channel
  ranks below a modest move on a large one.
- Use only figures that appear above, rounded sensibly (percentages to whole
  numbers, money to whole units). Never invent a figure, a date or a channel.
- Say what changed and how big the change is, then what it could mean. Offer a
  cause only as a possibility ("which could point to..."), never as fact.
- A drop in conversion rate while traffic holds is worth an alert: it often
  means something broke between visit and purchase. A one-day spike on one
  channel is usually a campaign, so mark it good news or watch.
- Compare with the same weekday as well as the baseline when they disagree,
  because weekends run lower.
- If `missing_latest_day` lists a channel, say its data is late.
- `subject` is a few words naming the main story, with no date: the mailer
  adds the date.
- `summary` is two or three sentences a reader can stop after.
- `next_steps` are concrete checks someone can do today. Leave it empty
  rather than padding it.
"""

analyst = LlmAgent(
    name="analyst",
    model=create_model(BOOTSTRAP),
    description="Writes ranked insights from the computed channel comparison.",
    instruction=stage_instruction("analyst", INSTRUCTION),
    output_schema=Digest,
    output_key=DIGEST_STATE_KEY,
)
