"""Query BigQuery as the signed-in user, for any agent that needs it.

One reader for the whole repository. An agent binds it to its own project
and Gemini Enterprise authorization in its tools folder and lists
``google-cloud-bigquery`` among its own dependencies, as an agent using the
Cloud Storage connector lists ``google-cloud-storage``.
"""

from __future__ import annotations

import datetime
import decimal

from google.adk.auth.auth_credential import AuthCredential
from google.adk.tools.authenticated_function_tool import AuthenticatedFunctionTool
from google.cloud import bigquery
from google.oauth2.credentials import Credentials as OAuth2Credentials

from ..auth import delegated_auth_config, read_delegated_token
from ..config.runtime_config import get_runtime_config


def delegated_client(credential: AuthCredential, project_id: str) -> bigquery.Client:
    """A client that acts as the user whose token Gemini Enterprise supplied."""
    token = read_delegated_token(credential)
    if not token:
        raise ValueError("No delegated OAuth token was supplied to the tool.")
    return bigquery.Client(project=project_id, credentials=OAuth2Credentials(token))


def discover_schema(client: bigquery.Client, project_id: str) -> dict[str, object]:
    """Datasets, tables and columns the user is allowed to see in the project."""
    datasets: list[dict[str, object]] = []
    for dataset in client.list_datasets():
        tables: list[dict[str, object]] = []
        for table_ref in client.list_tables(dataset.dataset_id):
            table = client.get_table(table_ref.reference)
            tables.append(
                {
                    "table": f"{project_id}.{dataset.dataset_id}.{table_ref.table_id}",
                    "row_count": table.num_rows,
                    "columns": [
                        {"name": field.name, "type": field.field_type} for field in table.schema
                    ],
                }
            )
        datasets.append({"dataset": dataset.dataset_id, "tables": tables})
    return {"project": project_id, "datasets": datasets}


def json_safe(value: object) -> object:
    """Convert BigQuery values the tool protocol cannot serialize."""
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe(item) for item in value]
    if isinstance(value, datetime.date | datetime.datetime | datetime.time):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def run_query(client: bigquery.Client, sql: str, row_limit: int) -> dict[str, object]:
    """Run one statement and return at most ``row_limit`` rows."""
    rows = [
        {key: json_safe(value) for key, value in dict(row).items()}
        for row in client.query(sql).result(max_results=row_limit)
    ]
    return {"row_count_returned": len(rows), "rows": rows}


def delegated_bigquery_tool(*, project_id: str, authorization_id: str) -> AuthenticatedFunctionTool:
    """Return a ``query_bigquery`` tool bound to one project and authorization.

    The authorization's scopes must include the BigQuery scope. The row limit
    is read on every call, so a change published to Parameter Manager applies
    without a redeploy.
    """

    async def query_bigquery(
        credential: AuthCredential,
        sql: str | None = None,
    ) -> dict[str, object]:
        """Query BigQuery as the signed-in user, using their delegated credentials.

        Call without `sql` first to discover the datasets, tables and columns that
        the user is authorized to see, then call again with a SQL statement built
        from that schema. Results are truncated to the configured row limit.

        Args:
            sql: BigQuery Standard SQL to run. Omit to return the schema instead.
        """
        client = delegated_client(credential, project_id)
        if not sql:
            return discover_schema(client, project_id)
        return run_query(client, sql, get_runtime_config().bigquery_query_row_limit)

    return AuthenticatedFunctionTool(
        func=query_bigquery,
        auth_config=delegated_auth_config(authorization_id),
    )
