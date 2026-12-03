# Deployment and access controls

Commands below run from the repository root after [installation](../README.md#how-to-use).

## Access, privacy and audit


Every MCP tool response includes an access notice. Local and Databricks Apps modes query with the user's Databricks permissions; gateway mode queries with the configured role's database service principal. Results may be incomplete within that access scope. The data owner can help with missing access.

Research cohorts below 11 patients return a suppression marker instead of rows or exact counts. This includes empty cohorts, so the marker does not confirm whether any patient matched. Larger summaries hide small cells and their complements together. Corresponding percentages, intervals, tests and sparse standardized results are withheld when they could expose hidden cells. The researcher role receives counts from `search_cohort`, with summaries available through `get_cohort_overview`. Patient-level cohort rows require the admin role; patient-specific tools require physician/admin access. This prevents a summary-only user from reconstructing suppressed breakdowns by downloading the cohort's individual rows.

The server compares a user's cohort memberships within the privacy window, including across new sessions. A new cohort that adds or removes fewer than 11 patients relative to a recent released cohort is refused. Memberships contain keyed hashes rather than raw patient IDs. These controls limit disclosure through repeated queries; they are not differential privacy or a substitute for institutional data-access rules.

Each tool retains its documented pagination parameters and optional `max_chars` text control. Whole notes are preserved. There is no additional global row or byte cap, or cumulative call, row or cohort quota. `MCP_MIN_CELL_COUNT` and `MCP_WINDOW_SECONDS` configure the minimum cohort size and privacy-history window in `config/.env.example`.

Each call has one audit event with time, verified SQL user, credential type, tool, redacted arguments, returned row count, status, duration and analysis ID when available. Patient identifiers and free text are HMAC-hashed with a persistent private key. Notes, tokens, passwords and raw SQL are excluded. SQL statements carry the event ID as a query tag, and their statement IDs are attached to the event. Failed or refused calls are recorded too. A storage failure prevents the response from being released.

Local audit and cohort history live in `data/governance/audit.sqlite`, excluded from Git. Keep this directory between restarts. To see calls, refusals, suppressed outputs and latency:

```sh
.venv/bin/python scripts/audit_report.py --hours 24
```

## Gateway and MCP Service

The governed route is:

```text
MCP client → Databricks gateway → Unity Catalog MCP Service → external MCP server → Databricks tables
```

Host the server behind an HTTPS endpoint ending in `/mcp`. Install `requirements/hosted.txt` and the retrieval dependencies/models if hybrid search is needed. Set `MCP_AUTH_MODE=gateway`, `MCP_TRANSPORT=streamable-http`, and the source warehouse, catalog and schema. Use PostgreSQL for audit state. For Lakebase, `MCP_STATE_SCHEMA` selects a dedicated audit schema; the default is `mcp_audit`.

Create a database service principal for each project role. Grant only the required source-table `SELECT`, parent `USE CATALOG`/`USE SCHEMA`, and warehouse `CAN USE` permissions. The project Admin role does not need workspace administrator privileges. Keep the service principals' OAuth credentials in a private Databricks configuration file and set `MCP_GATEWAY_CREDENTIALS` to that file. Each profile must use `oauth-m2m` authentication.

Set `MCP_GATEWAY_CONFIG` to a private JSON file with this structure:

```json
{
  "url": "https://your-server.example/mcp",
  "clients": [
    {
      "token_sha256": "SHA256_OF_A_RANDOM_MCP_TOKEN",
      "profile": "mcp-admin",
      "database_user": "DATABRICKS_SERVICE_PRINCIPAL_APPLICATION_ID",
      "role": "admin",
      "expires_at": 0
    }
  ]
}
```

Replace the placeholders, set `expires_at` to the intended future Unix timestamp, and add a separate entry/profile/token for `researcher`. Generate independent random MCP tokens with at least 32 bytes of entropy. Store their hashes in this file and their original values in the corresponding Databricks HTTP connections. Keep credentials outside the repository, restrict local file access, and rotate both MCP tokens and database credentials before expiry. These MCP tokens are for this server only; they are not Databricks access tokens.

Start with `python -m clinical_data_mcp`. The HTTP server checks credentials before processing MCP requests, verifies the configured database principal through SQL, and rejects missing, expired or mismatched credentials. Use a trusted TLS proxy and restrict network access to the intended callers. A temporary tunnel is suitable for a development demonstration; permanent hosting needs a stable endpoint.

In Databricks, open **Unity Gateway → MCPs → + MCP → Connect an existing MCP server**. Choose the project catalog/schema and create one HTTP connection per role, using the server URL and that role's MCP bearer token. Create two services with explicit tool selections:

| Service | Tools |
| --- | --- |
| Researcher | `search_icd_codes`, `search_cohort`, `get_cohort_overview`, `compare_cohorts` |
| Admin | All eight tools |

Grant each project's users or groups `EXECUTE` on their service and `USE CATALOG`/`USE SCHEMA` on its parents. Keep `USE CONNECTION` restricted to service administrators; callers do not need it. Researcher users must not inherit access to the Admin service. Verify the explicit tool selections so future server tools are not exposed automatically.

Connect the MCP client to:

```text
https://<workspace-hostname>/ai-gateway/mcp-services/<catalog>.<schema>.<service>
```

The client signs in to Databricks. The gateway records that caller and enforces service access and tool selection. The backend authenticates a separate, role-specific connection token and executes SQL as the pinned database service principal. Its response names that database identity. This is service-identity access, not end-user SQL delegation. Apply per-user database authorization through an approved per-user authentication design when required. Do not place connection tokens in end-user client configurations.

Cohort privacy history is shared by callers of the same database service principal in this mode. The database identities and connection credentials should remain with service operators; ordinary users only need access to their MCP Service.

Check allowed and denied tool calls, cross-service access, expired credentials and unauthenticated requests. Verify calls in `system.access.audit` (`mcpCall`) and `system.ai_gateway.usage` (`MCP_SERVICE`), alongside the backend query audit. Databricks Apps cannot be registered as an external MCP Service; use a separate external host for this route. See [MCP Service registration](https://docs.databricks.com/aws/en/ai-gateway/register-mcp-service) and [permissions and audit](https://docs.databricks.com/aws/en/ai-gateway/govern-mcp-service).

## Databricks Apps


Shared deployment supports Databricks Apps user authorization. The trusted Apps proxy supplies the delegated user token; SQL and vector-search calls use that token. The server verifies the identity with `current_user()` and never substitutes the app's service principal for a missing user token. Request headers that merely claim a username are ignored. The backend must be reachable only through the platform proxy; setting a header or an environment variable alone is not authentication. See [Databricks Apps user authorization](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/auth).

Install `requirements/hosted.txt` in a Python 3.12+ runtime. Set the following as deployment configuration, keeping secrets in the platform's secret store:

| Setting | Value |
| --- | --- |
| `MCP_AUTH_MODE` | `databricks-app` |
| `MCP_TRANSPORT` | `streamable-http` |
| `MCP_HOST` | `0.0.0.0` |
| `DATABRICKS_WAREHOUSE_ID` | The warehouse accessible to the users |
| `DATABRICKS_CATALOG`, `DATABRICKS_SCHEMA` | The approved source tables |
| `MCP_STATE_DSN` or `MCP_LAKEBASE_ENDPOINT` | PostgreSQL connection string, or the Lakebase endpoint resource name |
| `MCP_USER_ROLES` | JSON mapping of verified SQL usernames to `researcher`, `physician` or `admin` |

The platform supplies the workspace host, app name and port. Install the project with `python -m pip install -e .`, then start with `python -m clinical_data_mcp` from the repository root. Omit local profiles and local `.env` files from deployment. Hosted mode requires PostgreSQL so multiple processes and restarts share the audit and cohort history. Remote database connections verify TLS certificates; configure the provider's CA certificate through the PostgreSQL connection settings. Only the service and authorized audit operators should access this database.

For Lakebase Autoscaling, add the database as an app resource with **Can connect and create**. Set `MCP_LAKEBASE_ENDPOINT` to `projects/<project>/branches/<branch>/endpoints/<endpoint>` and leave `MCP_STATE_DSN` empty. Apps supplies `PGHOST`, `PGPORT`, `PGDATABASE` and `PGUSER`. The server obtains and refreshes a database token with its app identity and keeps audit state in the `mcp_audit` schema. Patient queries still use the caller's delegated identity.

`researcher` permits ICD lookup and the three cohort tools. `physician` permits ICD lookup and the four patient tools. `admin` permits all eight. Unlisted users are denied. These tool permissions supplement Unity Catalog; they do not grant table access. Configure user authorization for SQL, plus the needed vector-search/model-serving scopes if vector mode is enabled. Hybrid retrieval reads source notes through the user's SQL access.

A gateway configured with a shared service credential does not provide per-user SQL authorization. Confirm that the chosen client-to-service route preserves delegated user identity before accepting a shared deployment. Verify allowed and denied calls with two institutional users, table/row permissions, persistent database access and the corresponding platform audit records.
