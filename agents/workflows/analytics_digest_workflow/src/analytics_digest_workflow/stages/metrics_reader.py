"""Stage one: read the table and compute every number the digest may use.

No model. The comparison is arithmetic, so it is done in code where it can be
tested, and the analyst receives finished figures rather than raw rows.

The table holds one row per day and channel, with sessions, conversions and
revenue. Point ``analytics_digest.table`` at a table of that shape, or change
DAILY_ROWS_SQL to read your own.
"""

from __future__ import annotations

import asyncio
import datetime
import json
from collections import defaultdict
from collections.abc import AsyncGenerator, Iterable, Mapping
from statistics import fmean
from typing import Any

from gemini_shared import get_runtime_config
from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.cloud import bigquery
from google.genai import types

from ..config import BOOTSTRAP

METRICS_STATE_KEY = "metrics"
METRICS = ("sessions", "conversions", "revenue", "conversion_rate")
TOTAL = "all_channels"
RECENT_DAYS = 3
# A change this large against the baseline is listed as notable, so the
# analyst starts from what the numbers flag rather than from its own sense.
NOTABLE_CHANGE = 0.2

# The table name cannot be a query parameter. It comes from validated settings
# (project.dataset.table, letters, digits and _-$ only) and is quoted.
DAILY_ROWS_SQL = """
WITH latest AS (SELECT MAX(metric_date) AS day FROM `{table}`)
SELECT metric_date, channel,
       SUM(sessions) AS sessions,
       SUM(conversions) AS conversions,
       SUM(revenue) AS revenue
FROM `{table}`, latest
WHERE metric_date BETWEEN DATE_SUB(latest.day, INTERVAL @lookback_days DAY) AND latest.day
GROUP BY metric_date, channel
ORDER BY metric_date, channel
"""


def read_daily_rows(table: str, lookback_days: int) -> list[dict[str, Any]]:
    """Rows for the latest day and the lookback window before it."""
    client = bigquery.Client(project=BOOTSTRAP.project_id)
    job = client.query(
        DAILY_ROWS_SQL.format(table=table),
        job_config=bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("lookback_days", "INT64", lookback_days)
            ]
        ),
    )
    return [dict(row) for row in job.result()]


def _rate(conversions: float, sessions: float) -> float:
    return conversions / sessions if sessions else 0.0


def _change(latest: float, baseline: float) -> float | None:
    return round((latest - baseline) / baseline, 4) if baseline else None


def _day_metrics(row: Mapping[str, float]) -> dict[str, float]:
    sessions, conversions = float(row["sessions"]), float(row["conversions"])
    return {
        "sessions": sessions,
        "conversions": conversions,
        "revenue": float(row["revenue"]),
        "conversion_rate": _rate(conversions, sessions),
    }


def _average(days: Iterable[Mapping[str, float]]) -> dict[str, float]:
    days = list(days)
    if not days:
        return {}
    return {metric: fmean(day[metric] for day in days) for metric in METRICS}


def _compare(
    by_day: Mapping[datetime.date, Mapping[str, float]], latest_day: datetime.date
) -> dict[str, Any]:
    latest = by_day[latest_day]
    earlier = {day: values for day, values in by_day.items() if day < latest_day}
    baseline = _average(earlier.values())
    same_weekday = _average(v for d, v in earlier.items() if d.weekday() == latest_day.weekday())
    recent_days = sorted(by_day)[-RECENT_DAYS:]
    recent = _average(by_day[day] for day in recent_days)
    comparison: dict[str, Any] = {}
    for metric in METRICS:
        comparison[metric] = {
            "latest": round(latest[metric], 4),
            "baseline_average": round(baseline.get(metric, 0.0), 4),
            "change_vs_baseline": _change(latest[metric], baseline.get(metric, 0.0)),
            "change_vs_same_weekday": _change(latest[metric], same_weekday.get(metric, 0.0)),
            f"last_{RECENT_DAYS}_days_vs_baseline": _change(
                recent.get(metric, 0.0), baseline.get(metric, 0.0)
            ),
        }
    return comparison


def summarize(rows: Iterable[Mapping[str, Any]], lookback_days: int) -> dict[str, Any]:
    """Compare the latest day with the days before it, per channel and in total."""
    by_channel: dict[str, dict[datetime.date, dict[str, float]]] = defaultdict(dict)
    for row in rows:
        day = row["metric_date"]
        if isinstance(day, str):
            day = datetime.date.fromisoformat(day)
        by_channel[str(row["channel"])][day] = _day_metrics(row)
    if not by_channel:
        raise RuntimeError("The analytics table returned no rows for the lookback window.")

    latest_day = max(day for days in by_channel.values() for day in days)
    totals: dict[datetime.date, dict[str, float]] = {}
    for days in by_channel.values():
        for day, values in days.items():
            total = totals.setdefault(day, {"sessions": 0.0, "conversions": 0.0, "revenue": 0.0})
            for metric in ("sessions", "conversions", "revenue"):
                total[metric] += values[metric]
    for values in totals.values():
        values["conversion_rate"] = _rate(values["conversions"], values["sessions"])

    channels = {TOTAL: _compare(totals, latest_day)}
    for channel, days in sorted(by_channel.items()):
        if latest_day in days:
            channels[channel] = _compare(days, latest_day)

    notable = [
        {"channel": channel, "metric": metric, "change_vs_baseline": values["change_vs_baseline"]}
        for channel, metrics in channels.items()
        for metric, values in metrics.items()
        if values["change_vs_baseline"] is not None
        and abs(values["change_vs_baseline"]) >= NOTABLE_CHANGE
    ]
    notable.sort(key=lambda item: abs(item["change_vs_baseline"]), reverse=True)
    return {
        "latest_day": latest_day.isoformat(),
        "baseline_days": len([d for d in totals if d < latest_day]),
        "lookback_days": lookback_days,
        "channels": channels,
        "notable_changes": notable,
        "missing_latest_day": sorted(c for c, d in by_channel.items() if latest_day not in d),
    }


class MetricsReader(BaseAgent):
    """Runs the fixed query and publishes the comparison for the next stage."""

    output_key: str = METRICS_STATE_KEY

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        settings = get_runtime_config().analytics_digest
        if settings is None:
            raise RuntimeError(
                "This runtime's parameter has no analytics_digest settings. Publish them "
                "with the Prompt Manager or redeploy with ANALYTICS_DIGEST_TABLE set."
            )
        rows = await asyncio.to_thread(read_daily_rows, settings.table, settings.lookback_days)
        summary = summarize(rows, settings.lookback_days)
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            branch=ctx.branch,
            content=types.Content(
                role="model",
                parts=[
                    types.Part(
                        text=(
                            f"Read {len(rows)} rows from {settings.table}. Latest day "
                            f"{summary['latest_day']}, {len(summary['notable_changes'])} "
                            "notable changes."
                        )
                    )
                ],
            ),
            # A JSON string, so the analyst's instruction receives it verbatim.
            actions=EventActions(state_delta={self.output_key: json.dumps(summary)}),
        )


metrics_reader = MetricsReader(
    name="metrics_reader",
    description="Reads the analytics table and compares the latest day with its baseline.",
)
