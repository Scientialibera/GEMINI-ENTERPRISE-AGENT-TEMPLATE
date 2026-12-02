"""Prepare optional BigQuery sample data without changing IAM."""

from __future__ import annotations

import datetime
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass

from config.environment import env_bool
from google.api_core.exceptions import NotFound
from google.cloud import bigquery

PREPARE_FIXTURE_ENV = "DEV_PREPARE_BIGQUERY_FIXTURE"
CREATE_FIXTURE_ENV = "DEV_CREATE_BIGQUERY_FIXTURE_IF_MISSING"
DATASET_ID_ENV = "DEV_BIGQUERY_DATASET_ID"
TABLE_ID_ENV = "DEV_BIGQUERY_TABLE_ID"
LOCATION_ENV = "DEV_BIGQUERY_LOCATION"
BIGQUERY_API_SERVICE = "bigquery.googleapis.com"

DEFAULT_DATASET_ID = "gemini_agent_template_dev"
DEFAULT_TABLE_ID = "sample_orders"
FIXTURE_DESCRIPTION = "Gemini Enterprise agent template developer fixture."
RESOURCE_ID_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,1023}$")

FIXTURE_SCHEMA = (
    bigquery.SchemaField("order_id", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("customer_name", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("product", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("quantity", "INTEGER", mode="REQUIRED"),
    bigquery.SchemaField("unit_price", "FLOAT", mode="REQUIRED"),
    bigquery.SchemaField("order_date", "DATE", mode="REQUIRED"),
    bigquery.SchemaField("region", "STRING", mode="REQUIRED"),
)

FIXTURE_ROWS = (
    {
        "order_id": "ORD-1001",
        "customer_name": "Northwind Foods",
        "product": "Sensor Kit",
        "quantity": 4,
        "unit_price": 129.5,
        "order_date": "2026-08-28",
        "region": "Ontario",
    },
    {
        "order_id": "ORD-1002",
        "customer_name": "Maple Retail",
        "product": "Gateway",
        "quantity": 2,
        "unit_price": 399.0,
        "order_date": "2026-08-30",
        "region": "Ontario",
    },
    {
        "order_id": "ORD-1003",
        "customer_name": "Pacific Distribution",
        "product": "Sensor Kit",
        "quantity": 8,
        "unit_price": 129.5,
        "order_date": "2026-09-01",
        "region": "British Columbia",
    },
    {
        "order_id": "ORD-1004",
        "customer_name": "Prairie Industrial",
        "product": "Edge Controller",
        "quantity": 3,
        "unit_price": 249.0,
        "order_date": "2026-09-02",
        "region": "Alberta",
    },
    {
        "order_id": "ORD-1005",
        "customer_name": "Atlantic Services",
        "product": "Gateway",
        "quantity": 1,
        "unit_price": 399.0,
        "order_date": "2026-09-04",
        "region": "Nova Scotia",
    },
)


@dataclass(frozen=True, slots=True)
class BigQueryFixtureResult:
    """Result of preparing the optional developer fixture."""

    table_id: str
    created_dataset: bool
    created_table: bool
    seeded_rows: int


def bigquery_fixture_enabled() -> bool:
    """Return whether developer bootstrap should prepare the BigQuery fixture."""
    return env_bool(PREPARE_FIXTURE_ENV, True)


def _resource_id(name: str, default: str) -> str:
    value = os.getenv(name, default).strip() or default
    if not RESOURCE_ID_PATTERN.fullmatch(value):
        raise SystemExit(
            f"{name} must start with a letter or underscore and contain only letters, "
            "numbers or underscores."
        )
    return value


def _schema_signature(
    schema: Sequence[bigquery.SchemaField],
) -> tuple[tuple[str, str, str], ...]:
    return tuple((field.name, field.field_type, field.mode) for field in schema)


def _validate_existing_table(
    table: bigquery.Table, schema: Sequence[bigquery.SchemaField] = FIXTURE_SCHEMA
) -> None:
    expected = _schema_signature(schema)
    actual = _schema_signature(table.schema)
    if actual != expected:
        raise SystemExit(
            f"BigQuery fixture table '{table.full_table_id}' already exists with a different "
            "schema. Use another DEV_BIGQUERY_DATASET_ID/DEV_BIGQUERY_TABLE_ID or disable "
            f"{PREPARE_FIXTURE_ENV}."
        )


def _prepare_table(
    project_id: str,
    location: str,
    dataset_id: str,
    table_id: str,
    schema: Sequence[bigquery.SchemaField],
    rows: Sequence[dict[str, object]],
) -> BigQueryFixtureResult:
    """Reuse or create one table and seed it only when empty. Leave IAM unchanged."""
    allow_create = env_bool(CREATE_FIXTURE_ENV, True)
    client = bigquery.Client(project=project_id)
    dataset_ref = f"{project_id}.{dataset_id}"
    table_ref = f"{dataset_ref}.{table_id}"

    created_dataset = False
    try:
        client.get_dataset(dataset_ref)
    except NotFound:
        if not allow_create:
            raise SystemExit(
                f"BigQuery dataset '{dataset_ref}' is missing. Create it, point the fixture "
                f"to an existing dataset, or set {CREATE_FIXTURE_ENV}=true."
            ) from None
        dataset = bigquery.Dataset(dataset_ref)
        dataset.location = location
        dataset.description = FIXTURE_DESCRIPTION
        dataset.labels = {
            "managed_by": "gemini-agent-template",
            "purpose": "dev-fixture",
        }
        client.create_dataset(dataset)
        created_dataset = True

    created_table = False
    try:
        table = client.get_table(table_ref)
        _validate_existing_table(table, schema)
    except NotFound:
        if not allow_create:
            raise SystemExit(
                f"BigQuery table '{table_ref}' is missing. Create it, point the fixture to an "
                f"existing table with the fixture schema, or set {CREATE_FIXTURE_ENV}=true."
            ) from None
        table = bigquery.Table(table_ref, schema=list(schema))
        table.description = FIXTURE_DESCRIPTION
        table = client.create_table(table)
        created_table = True

    seeded_rows = 0
    first_row = next(iter(client.list_rows(table, max_results=1)), None)
    if first_row is None:
        errors = client.insert_rows_json(table, list(rows))
        if errors:
            raise RuntimeError(f"Failed to seed BigQuery fixture table '{table_ref}': {errors}")
        seeded_rows = len(rows)

    return BigQueryFixtureResult(
        table_id=table_ref,
        created_dataset=created_dataset,
        created_table=created_table,
        seeded_rows=seeded_rows,
    )


def prepare_bigquery_fixture(
    project_id: str,
    default_location: str,
) -> BigQueryFixtureResult | None:
    """Reuse or create the orders fixture and seed it only when empty."""
    if not bigquery_fixture_enabled():
        return None
    return _prepare_table(
        project_id,
        os.getenv(LOCATION_ENV, "").strip() or default_location,
        _resource_id(DATASET_ID_ENV, DEFAULT_DATASET_ID),
        _resource_id(TABLE_ID_ENV, DEFAULT_TABLE_ID),
        FIXTURE_SCHEMA,
        FIXTURE_ROWS,
    )


# Daily channel metrics for the analytics digest workflow. The rows are made
# up but not random: the same day always produces the same numbers, and three
# stories are planted so a working digest has something real to find.
#
#   paid_search  conversion rate falls about 40% over the last three days
#                while traffic holds, the shape of a broken checkout or tag
#   email        the latest day more than doubles, the shape of a campaign
#   organic      grows about half a percent a day across the window
ANALYTICS_TABLE_ID_ENV = "DEV_BIGQUERY_ANALYTICS_TABLE_ID"
DEFAULT_ANALYTICS_TABLE_ID = "daily_channel_metrics"
ANALYTICS_DAYS = 56

ANALYTICS_SCHEMA = (
    bigquery.SchemaField("metric_date", "DATE", mode="REQUIRED"),
    bigquery.SchemaField("channel", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("sessions", "INTEGER", mode="REQUIRED"),
    bigquery.SchemaField("conversions", "INTEGER", mode="REQUIRED"),
    bigquery.SchemaField("revenue", "FLOAT", mode="REQUIRED"),
)

# channel: (daily sessions, conversion rate, average order value)
ANALYTICS_CHANNELS = {
    "organic_search": (4200, 0.031, 82.0),
    "paid_search": (2600, 0.040, 95.0),
    "email": (900, 0.055, 70.0),
    "social": (1800, 0.014, 64.0),
    "referral": (600, 0.036, 88.0),
}
PAID_SEARCH_DROP_DAYS = 3
PAID_SEARCH_CONVERSION_FACTOR = 0.6
EMAIL_CAMPAIGN_SESSION_FACTOR = 2.6
EMAIL_CAMPAIGN_CONVERSION_FACTOR = 2.4
ORGANIC_DAILY_GROWTH = 0.005


def analytics_rows(as_of: datetime.date | None = None) -> list[dict[str, object]]:
    """Daily rows per channel for the ANALYTICS_DAYS ending the day before ``as_of``."""
    last_day = (as_of or datetime.date.today()) - datetime.timedelta(days=1)
    rows: list[dict[str, object]] = []
    for day_index in range(ANALYTICS_DAYS):
        day = last_day - datetime.timedelta(days=ANALYTICS_DAYS - 1 - day_index)
        days_from_end = ANALYTICS_DAYS - 1 - day_index
        weekend = 0.8 if day.weekday() >= 5 else 1.0
        for channel_index, (channel, (sessions, rate, order_value)) in enumerate(
            ANALYTICS_CHANNELS.items()
        ):
            # Repeatable wobble of up to six percent, so the series looks real.
            wobble = 1 + (((day_index * 37 + channel_index * 11) % 13) - 6) / 100
            day_sessions = sessions * weekend * wobble
            day_rate = rate * (1 + (((day_index * 17 + channel_index * 5) % 9) - 4) / 100)
            if channel == "organic_search":
                day_sessions *= (1 + ORGANIC_DAILY_GROWTH) ** day_index
            if channel == "paid_search" and days_from_end < PAID_SEARCH_DROP_DAYS:
                day_rate *= PAID_SEARCH_CONVERSION_FACTOR
            conversions = day_sessions * day_rate
            if channel == "email" and days_from_end == 0:
                day_sessions *= EMAIL_CAMPAIGN_SESSION_FACTOR
                conversions *= EMAIL_CAMPAIGN_CONVERSION_FACTOR
            rows.append(
                {
                    "metric_date": day.isoformat(),
                    "channel": channel,
                    "sessions": round(day_sessions),
                    "conversions": round(conversions),
                    "revenue": round(conversions * order_value, 2),
                }
            )
    return rows


def prepare_analytics_fixture(
    project_id: str,
    default_location: str,
) -> BigQueryFixtureResult | None:
    """Reuse or create the analytics table beside the orders fixture."""
    if not bigquery_fixture_enabled():
        return None
    return _prepare_table(
        project_id,
        os.getenv(LOCATION_ENV, "").strip() or default_location,
        _resource_id(DATASET_ID_ENV, DEFAULT_DATASET_ID),
        _resource_id(ANALYTICS_TABLE_ID_ENV, DEFAULT_ANALYTICS_TABLE_ID),
        ANALYTICS_SCHEMA,
        analytics_rows(),
    )
