"""One result row shared by preflight checks and smoke tests."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

OK = "ok"
WARN = "warn"
FAIL = "fail"
SKIP = "skip"

PROJECT_SCOPE = "(project)"


@dataclass(frozen=True, slots=True)
class Check:
    scope: str
    name: str
    status: str
    detail: str = ""


def failed(checks: Iterable[Check]) -> list[Check]:
    return [check for check in checks if check.status == FAIL]


def render(checks: Iterable[Check]) -> str:
    """A plain aligned table, readable in a terminal and in CI logs."""
    rows = [(c.scope, c.name, c.status.upper(), c.detail) for c in checks]
    if not rows:
        return ""
    widths = [max(len(row[i]) for row in rows) for i in range(3)]
    return "\n".join(
        f"{scope:<{widths[0]}}  {name:<{widths[1]}}  {status:<{widths[2]}}  {detail}".rstrip()
        for scope, name, status, detail in rows
    )
