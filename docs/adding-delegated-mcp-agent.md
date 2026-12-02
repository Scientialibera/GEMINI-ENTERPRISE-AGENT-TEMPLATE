# Add a Google-managed MCP agent with user authorization

Use this guide when the downstream service must act as the person using Gemini
Enterprise. This is delegated OAuth, not merely forwarding an SSO identity claim.
Start from `agents/agents/bigquery_mcp_agent`, then change the service-specific pieces.
Do not implement a second token provider or deployment path.

## Establish the service contract

Read the service's current official MCP guide and tool reference. Record the endpoint,
transport, selected tool names, accepted OAuth scopes and required user permissions
in the new agent's README, with source links. Verify that the tools are read-only;
a name containing `get` or `list` alone is not sufficient evidence.

Use an explicit tool allowlist. An OAuth scope limits what a token can request;
it does not grant IAM permissions. The caller also needs the service permissions
and MCP invocation permission, commonly supplied by `roles/mcp.toolUser`.
Check the scope of each IAM grant against the selected tools' documentation.
Do not copy an administrator role from a quickstart when narrower permissions work.
Some MCP guides list scopes that include writes even for read-oriented tools.
Document that distinction instead of inventing an unsupported read-only scope.

### Widening an allowlist

The read-only allowlists here are decisions, not defaults. `BIGQUERY_READONLY_TOOLS`
excludes `execute_sql` deliberately, so adding a write-capable tool is a reviewable
change rather than a one-line edit. Adding one to an existing agent means all of:

1. **The name stops being true.** A write tool inside `BIGQUERY_READONLY_TOOLS`, reached
   through `bigquery_readonly_toolset`, misleads every later reader. Add a separate
   list and factory instead of widening the read-only pair.
2. **A test blocks it, on purpose.** `test_validation.py` asserts `execute_sql` is absent
   from the list. Change that assertion consciously and say why in the commit; do not
   delete the guard to make a new tool pass.
3. **Re-examine the scope.** The BigQuery agents already request the read-write
   `https://www.googleapis.com/auth/bigquery` scope, so a write tool may need no scope
   change — which is exactly why the check is easy to skip. Confirm the scope actually
   covers the new tool, and that `test_oauth_scopes_cover_only_delegated_services` still
   passes for the right reason.
4. **The prompt forbids it.** Each MCP agent's `prompt.md` tells the model the tools are
   read-only and to decline modification requests. A tool the prompt disowns will not be
   called. Update the prompt in the same change, or the new tool is dead weight.

Weigh what the tool grants before any of that. A delegated tool runs as the signed-in
user, so `execute_sql` permits exactly what that person could already do in the console:
harmless for an analyst with read-only IAM, and a way to drop a production table for
someone with write access. The allowlist is the only limit that does not depend on who
happens to be signed in. Prefer a separate agent with its own authorization and prompt
over widening one that users already treat as read-only.

Reference sources:

- [Google MCP authentication](https://docs.cloud.google.com/mcp/set-up-authentication-mcp-servers)
- [Cloud Monitoring MCP](https://docs.cloud.google.com/monitoring/docs/use-monitoring-mcp)
- [Cloud Logging MCP](https://docs.cloud.google.com/logging/docs/use-logging-mcp)

## Preserve the authentication boundary

Use `delegated_mcp_toolset` from `gemini_shared.mcp.mcp_auth`. Its header provider
reads the current session token for each request. Never capture a token at import
time, store one in a module global or fall back to developer ADC or Agent Identity
when user credentials are absent. Do not log tokens or session-state contents.

The MCP URL is trusted deployment configuration: the user's bearer token is sent
there. Never take it from a chat message, model output or arbitrary tool argument.
Tool discovery caching must not become a shared cache of user credentials or results.

The runtime still uses Agent Identity for its own platform needs, such as reading
configuration. Do not grant that identity access to the target service to work around
a failed delegated request. Service access belongs to the consenting user in this design.

`auth/delegated.py::read_session_token` matches a known authorization ID exactly, so a
session carrying only another agent's authorization fails closed rather than yielding
that agent's token. The single-entry fallback remains only for the legacy case where no
authorization ID is known. Keep regression coverage for a mismatched single-entry state
when adding an integration, and confirm the isolation against real Gemini Enterprise
sessions with two accounts: unit tests use fake tokens and cannot prove it.

## Add the package

1. Copy the BigQuery MCP agent structure. Rename its package, project, wheel path and
   ADK agent name. Replace the prompt and tool module; remove BigQuery-specific imports
   and registration text. Keep the `gemini-shared[mcp]` dependency.
2. Keep `runtime_instruction`, `apply_runtime_model`, `create_model` and `create_app`.
   They carry shared configuration, retry limits, the model-call ceiling and compaction.
   Do not reproduce these controls in the new agent.
3. Put service-specific tool construction under the agent's `tools/`. Use the shared
   delegated MCP helper with an explicit allowlist and a distinct tool-name prefix.
   Move reusable constants or factories into `gemini_shared/mcp/` only when needed.
   Declare the endpoint and any other runtime settings in the spec's `runtime_env`.
   Measure the server's `tools/list` response first: ADK sends each tool's
   `outputSchema` to the model, and large response schemas can exceed the model's input
   limit before any tool runs. `ADK_DISABLE_JSON_SCHEMA_FOR_FUNC_DECL=true` sends input
   schemas only and keeps every tool.
4. Add an `AgentSpec` in `dev/registry.py`, including the package/import paths,
   `AUTHORIZATION_ID_ENV` in required remote bootstrap settings and service OAuth scopes.
   Preserve the source-level delegated-auth declaration used by registry validation.
5. Add its source directory to pytest's `pythonpath` in the root `pyproject.toml`.
   Update the lockfile through `uv sync --all-packages --group dev`. Do not hand-edit
   exported deployment requirements or introduce an independent deployment script.

Follow the existing typed Python style and Ruff configuration. Keep comments short
and explain constraints, not obvious operations. Do not copy unrelated sample tools,
add speculative abstractions or suppress lint/test failures to make the scaffold pass.

## Configure consent and deployment

Use a distinct per-agent authorization and OAuth client. `AgentSpec` derives their
names and environment keys. Add the client ID to `OAUTH_CLIENTS` as
`<agent_name>=<client_id>`, preserving other entries, or use the spec's per-agent
client ID override. Follow the root README for redirect URIs, consent setup and the
per-agent Secret Manager secret. Never commit client secrets or token files.

When handing setup instructions to the user, follow the root README's
[OAuth client table format](../README.md#configure-delegated-oauth). Include the
exact client name and both redirect URLs in its row, not scattered across prose.

If deployment-created access groups are enabled, the new registry entry also gets
its own group during release/registration. Follow [agent access groups](agent-access-groups.md)
for directory prerequisites and test membership-based access separately from OAuth
consent and downstream API permissions.

Declare the endpoint in the spec's `runtime_env` as `MCP_SERVER_URL`, so it is
versioned and no other agent's value can retarget it. Keep it out of `RUNTIME_ENV_KEYS`:
a name that is not forwarded cannot be overridden by a leftover shell value at deploy
time, which is the whole point. Check authorization, runtime and parameter overrides
before releasing, since those *are* forwarded. Do not reuse another agent's
authorization just because its ID is already configured.

`ensure_authorization` creates missing authorizations but does not reconcile existing
ones. Editing `delegated_oauth_scopes` does not update an existing authorization or
an already-consented token. Plan an explicit authorization update or a new authorization
and registration, then obtain fresh consent. Do not delete a working authorization
as an automatic migration step.

Document required API enablement and user IAM in the agent README. Check the current
`infrastructure/` and release preflight before assuming they provision the new service.
When behavior changes or a test disproves a setup claim, update the relevant guide
under `docs/`, configuration examples and infrastructure notes as well as the README.
Distinguish unit-tested behavior from live validation and record remaining checks.
Release can mutate cloud resources and IAM; it is not a read-only validation command.
Obtain approval before deployment, consent configuration or permission changes.

## Verify the implementation

Run the repository checks from its root:

```powershell
uv sync --all-packages --group dev
uv run --group dev ruff check .
uv run --group dev ruff format --check .
uv run --group dev pytest
```

Add tests for the agent import, registry metadata, package contents, endpoint,
allowlist and requested scopes. Use fake tokens and mocked HTTP; tests must not need
a cloud login. Prove that two user contexts produce their own authorization headers,
that absent or invalid credentials fail before a tool call and that no ADC/runtime
credential fallback occurs. Cover multiple authorization entries and the legacy
single-entry ambiguity described above. Keep existing agent tests passing. If a new
service needs a scope prohibited by current tests, justify a service-specific exception
rather than weakening the rule for every agent.

To see which tools a deployed agent actually called, publish `tool_call_logging` in its
Parameter Manager entry: ADK logs the model requests but never names a tool. `names` is
enough to confirm a call sequence; `full` records argument values, which for a delegated
tool is the signed-in user's own request text.

Local execution with ADC and successful `tools/list` discovery do not establish
delegated authorization. Google's remote MCP discovery can be unauthenticated.
After approval, test a real tool call from Gemini Enterprise after user consent.
Confirm that an authorized user can read a known resource and a user without the
resource permission is denied. Confirm missing consent fails without switching
identities. Use redacted diagnostics or audit evidence where available; never record
the bearer token. If a second test account is unavailable, report that test as pending.

The handoff must distinguish unit tests, local API checks and deployed user-consent
tests. Include any remaining console steps and permission requirements. Do not claim
end-to-end success from mocked tests or tool discovery alone.
