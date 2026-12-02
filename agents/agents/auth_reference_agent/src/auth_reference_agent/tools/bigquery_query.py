"""Query BigQuery with the signed-in user's delegated credentials."""

from __future__ import annotations

from gemini_shared.connectors.bigquery import delegated_bigquery_tool

from ..config import GEMINI_ENTERPRISE_AUTHORIZATION_ID, PROJECT_ID

bigquery_query_tool = delegated_bigquery_tool(
    project_id=PROJECT_ID,
    authorization_id=GEMINI_ENTERPRISE_AUTHORIZATION_ID,
)
