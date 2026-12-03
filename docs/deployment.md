# Deployment and access controls

Commands below run from the repository root after [installation](https://github.com/cyixiao/clinical-data-mcp/blob/main/README.md#how-to-use).

## Access, privacy and audit


Every MCP tool response includes an access notice: outputs reflect the authenticated user's Databricks permissions, may be incomplete, and should be discussed with the data owner if expected information is missing. Local, Apps and per-user OAuth gateway deployments execute SQL as that user. Shared service credentials are a separate optional mode and do not provide individual database authorization.

Research cohorts below 11 patients return a suppression marker instead of rows or exact counts. This includes empty cohorts, so the marker does not confirm whether any patient matched. Larger summaries hide small cells and their complements together. Corresponding percentages, intervals, tests and sparse standardized results are withheld when they could expose hidden cells. The researcher role receives counts from `search_cohort`, with summaries available through `get_cohort_overview`. Patient-level cohort rows require the admin role; patient-specific tools require physician/admin access. This prevents a summary-only user from reconstructing suppressed breakdowns by downloading the cohort's individual rows.

The server compares a user's cohort memberships within the privacy window, including across new sessions. A new cohort that adds or removes fewer than 11 patients relative to a recent released cohort is refused. Memberships contain keyed hashes rather than raw patient IDs. These controls limit disclosure through repeated queries; they are not differential privacy or a substitute for institutional data-access rules.

Each tool retains its pagination and optional `max_chars` text control. Whole notes are preserved. By default, an output may contain up to 100 rows and an authenticated user may receive 500 rows in a server-managed session lasting one hour. These are configurable project defaults, not institution-approved thresholds. Outputs that exceed a limit are withheld with an explanation; they are not silently truncated. Nested returned rows count toward the limit. Summaries count their returned rows, not the size of the source cohort.

Session state is persistent and shared across processes. Reopening a chat, changing a client session ID or restarting the server does not reset the allowance. A new session starts after the previous one expires. There is no separate call-frequency quota or global response byte limit. Set `MCP_MAX_ROWS_PER_CALL`, `MCP_MAX_ROWS_PER_SESSION` and `MCP_SESSION_SECONDS` to the approved policy. `MCP_MIN_CELL_COUNT` and `MCP_WINDOW_SECONDS` control small-cell suppression and cohort-history checks.

Each call has one audit event with time, verified SQL user, credential type, tool, redacted arguments, returned row count, status, duration and an analysis ID. Comparisons keep their reproducible analysis fingerprint; other calls have a unique analysis reference, including refused calls. Patient identifiers and free text are HMAC-hashed with a persistent private key. Notes, tokens, passwords and raw SQL are excluded. SQL statements carry the event ID as a query tag, and their statement IDs are attached to the event. Failed or refused calls are recorded too. A storage failure prevents the response from being released.

Local audit and cohort history live in `data/governance/audit.sqlite`, excluded from Git. Keep this directory between restarts. To see calls, refusals, suppressed outputs and latency:

```sh
.venv/bin/python scripts/audit_report.py --hours 24
```

To include calls refused before they reach the server, set `MCP_AUDIT_SERVICES` to the comma-separated full names of the project MCP services and run the report with `--gateway`. The report process needs access to the project audit storage; its Databricks identity also needs SQL warehouse access and permission to read `system.access.audit`, including its parent catalog/schema. These are reporting permissions, not default grants to tool users or the audit writer. If they are unavailable, have an authorized audit operator run the report. Successful gateway calls are not counted twice. The report shows the actual gateway caller, status and time for upstream refusals. Their original arguments are not provided by the platform audit feed. Platform logs can arrive later than backend logs; the report includes the latest received event time.

## Gateway and MCP Service

```text
MCP client → Databricks gateway → Unity Catalog MCP Service → external MCP server → Databricks tables
```

### Server

Host the Python server behind a stable HTTPS endpoint ending in `/mcp`. Install `requirements/hosted.txt` and the retrieval dependencies/models for hybrid search. Set `MCP_AUTH_MODE=gateway`, `MCP_TRANSPORT=streamable-http`, and the source warehouse, catalog and schema. Configure persistent PostgreSQL audit storage with `MCP_STATE_DSN`, or Lakebase with `MCP_LAKEBASE_ENDPOINT` and the `PG*` settings described below. `MCP_STATE_SCHEMA` selects the Lakebase audit schema.

For a TLS proxy on the same host, set `MCP_HOST=127.0.0.1` and `MCP_PORT=8000`, and forward `/mcp` to that address. In a container, set `MCP_HOST=0.0.0.0` and match `MCP_PORT` to the internal service port. Keep that port on the controlled network behind the authenticated HTTPS endpoint.

On an external VM or container, Lakebase does not supply the server's Databricks identity automatically. Configure an approved service principal for audit storage. One supported setup is to inject these settings into the server process through the institution's secret manager:

```text
DATABRICKS_HOST=https://your-workspace.cloud.databricks.com
DATABRICKS_AUTH_TYPE=oauth-m2m
DATABRICKS_CLIENT_ID=<audit-service-principal-client-id>
DATABRICKS_CLIENT_SECRET=<secret-from-secret-manager>
MCP_LAKEBASE_ENDPOINT=projects/<project>/branches/<branch>/endpoints/<endpoint>
PGHOST=<lakebase-host>
PGPORT=5432
PGDATABASE=<audit-database>
PGUSER=<database-role-for-that-service-principal>
MCP_STATE_SCHEMA=mcp_audit
```

Leave `MCP_STATE_DSN` empty for Lakebase. The service identity needs permission to obtain a database credential and a matching database role with access to the dedicated audit schema. Provision that role and its create/read/write permissions before starting the server. Plain PostgreSQL instead uses the credential in `MCP_STATE_DSN` and does not need this Lakebase OAuth setup. See [service principal authentication](https://docs.databricks.com/aws/en/dev-tools/auth/oauth-m2m).

Keep audit credentials in the server process only. Do not load them into a user's CLI, `sign_in.py` or MCP proxy environment: authentication environment variables can override a named profile. For this explicit server setup, omit leftover `DATABRICKS_TOKEN`, `DATABRICKS_CONFIG_PROFILE` and personal config-file settings. User processes should use their own profile in a separate environment.

Set `MCP_GATEWAY_CONFIG` to a private JSON file:

```json
{
  "url": "https://your-server.example/mcp",
  "oauth": {
    "workspace_host": "https://your-workspace.cloud.databricks.com",
    "roles": {
      "researcher@example.org": "researcher",
      "admin@example.org": "admin"
    }
  }
}
```

Start with `python -m clinical_data_mcp`. The server receives an individual Databricks OAuth token and verifies it by querying `current_user()` in the configured workspace. That same token is used for source queries. A username header cannot select an identity. Unlisted users and invalid tokens are rejected; there is no fallback to the server owner's account. Source-table access remains subject to the user's Databricks grants. The project Admin role does not grant workspace administrator privileges.

Only the audit-storage connection uses the server's own credential. Keep the configuration private and restrict traffic to the intended gateway. Use stable institutional hosting for a permanent service.

### Databricks connection and services

The deployer needs Workspace access, `USE CATALOG`/`USE SCHEMA` on the parents, and `CREATE SERVICE` on the schema. Creating the HTTP connection also requires `CREATE CONNECTION` on that schema; reusing one requires `USE CONNECTION` on it. These are deployment permissions, separate from the caller grants below. See [registration requirements](https://docs.databricks.com/aws/en/ai-gateway/register-mcp-service).

Create a schema-level HTTP connection using **OAuth User to Machine Per User**. Its host and base path point to the external server; its authorization and token endpoints point to the approved Databricks workspace. SQL is the required source-query scope. Use a registered OAuth client for a browser-based institution-wide sign-in flow.

A native CLI setup can use the public `databricks-cli` client and PKCE, without a client secret. Create the connection with these options, substituting the two hosts:

```json
{
  "host": "https://your-server.example",
  "port": "443",
  "base_path": "/mcp",
  "client_id": "databricks-cli",
  "client_secret": "",
  "oauth_credential_exchange_method": "body_only",
  "authorization_endpoint": "https://your-workspace.cloud.databricks.com/oidc/v1/authorize",
  "token_endpoint": "https://your-workspace.cloud.databricks.com/oidc/v1/token",
  "oauth_scope": "sql offline_access"
}
```

Verify that the created connection's credential type is `OAUTH_U2M_MAPPING`. Register it as an MCP Service using the official API or **Unity Gateway → MCPs → + MCP → Connect an existing MCP server**. Set explicit tool selections:

| Service | Tools |
| --- | --- |
| Researcher | `search_icd_codes`, `search_cohort`, `get_cohort_overview`, `compare_cohorts` |
| Admin | All eight tools |

Grant users `EXECUTE` on their service and `USE CATALOG`/`USE SCHEMA` on its parents. Ordinary callers do not need `USE CONNECTION`. Keep Researcher users out of the Admin service. Grant the SQL warehouse and source-table permissions appropriate to each user; the MCP role map does not grant them.

### User sign-in and client setup

On the user's computer, clone the repository and install the core package with `python3 -m venv .venv` and `.venv/bin/python -m pip install -e .`. Client sign-in does not need the server's retrieval models. The Databricks CLI is a separate install from the Python SDK; check `databricks version`. For the proxy route, also check `ug --version`.

On macOS with Homebrew, install missing tools as follows:

```sh
brew install databricks/tap/databricks
brew install uv
uv tool install git+https://github.com/databricks/unity-gateway
```

For other systems, follow the official [Databricks CLI](https://docs.databricks.com/aws/en/dev-tools/cli/install), [uv](https://docs.astral.sh/uv/getting-started/installation/) and [ug](https://docs.databricks.com/aws/en/ai-gateway/coding-agent-ug-cli) installation instructions. Keep server service-account variables out of this terminal and the desktop app's environment.

Each user signs in with their own Databricks CLI profile, then completes provider sign-in:

```sh
databricks auth login --host https://your-workspace.cloud.databricks.com --profile your-profile
databricks current-user me --profile your-profile
.venv/bin/python scripts/sign_in.py --profile your-profile --service catalog.schema.your_service
```

Open the printed URL and sign in with the same Databricks account. The helper validates OAuth state and exchanges the code through the MCP credential API. It then checks that the SQL identity matches the signed-in user; a mismatch removes that new provider credential. Databricks keeps the per-user credential and refreshes it. Tokens are not printed or saved in the repository. The local callback is required by this native client; do not use the gateway's browser-only Login button with its different callback URL. For a custom OAuth client, register its callback and pass `--client-id` and `--port` as needed.

Verification can confirm the authenticated identity even when the test query is denied by table permissions or a row limit. A temporary connection failure leaves the saved credential in place and reports that verification is incomplete. After fixing the connection, repeat the same command with `--verify-only` to check the identity without a new login.

Connect the MCP client to:

```text
https://<workspace-hostname>/ai-gateway/mcp-services/<catalog>.<schema>.<service>
```

The client signs into the gateway as the same user. Verify that a tool response's `access.database_identity` is that person's SQL identity and `access.authorization` is `user_oauth`. Check successful and denied calls, source-table permission changes, row limits, persistent audit and the gateway monitoring report.

For a local stdio client, `ug mcp-proxy --url <MCP-service-URL> --host <workspace-URL> --profile your-profile` forwards calls to this gateway. Check `ug mcp-proxy --help` for the installed version. Use the executable path returned by `command -v ug` in the desktop MCP configuration, preserve other entries, and restart the client.

OAuth scope `sql` supports source queries and local hybrid retrieval. If Databricks vector search or hosted model endpoints are required, approve their additional scopes separately. See the [HTTP connection authentication guide](https://docs.databricks.com/aws/en/query-federation/http) and [MCP credential API](https://docs.databricks.com/aws/en/ai-gateway/mcp-service-reference).

### Optional service-account mode

For unattended workloads, the server also accepts separately configured connection tokens mapped to pinned OAuth M2M database profiles. These belong under `clients` in the private gateway configuration, with `token_sha256`, `profile`, `database_user`, `role` and `expires_at`. Set `MCP_GATEWAY_CREDENTIALS` to the private profile file. This mode queries as a service account and is not the per-user route above. Omit `clients` when deploying individual-user access only.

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
