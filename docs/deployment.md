# Deployment and access controls

Commands below run from the repository root after [installation](../README.md#how-to-use).

## Access, privacy and audit


Every MCP tool response includes an access notice: the output reflects the current user's Databricks permissions and may be incomplete. The data owner can help with missing access.

Research cohorts below 11 patients return a suppression marker instead of rows or exact counts. This includes empty cohorts, so the marker does not confirm whether any patient matched. Larger summaries hide small cells and their complements together. Corresponding percentages, intervals, tests and sparse standardized results are withheld when they could expose hidden cells. The researcher role receives counts from `search_cohort`, with summaries available through `get_cohort_overview`. Patient-level cohort rows require the admin role; patient-specific tools require physician/admin access. This prevents a summary-only user from reconstructing suppressed breakdowns by downloading the cohort's individual rows.

The server compares a user's cohort memberships within the access window. A new cohort that adds or removes fewer than 11 patients relative to a recent released cohort is refused. Repeated calls also share a persistent per-user budget, including across new sessions. Each user can retain up to 20 distinct cohorts and 64 MB of compressed membership history per source/window, so the privacy check also has a bounded memory cost. Memberships contain keyed hashes rather than raw patient IDs. These controls limit disclosure through repeated queries; they are not differential privacy or a substitute for institutional data-access rules.

Default limits are 100 returned rows per call, 500 per session, 500 per user per hour, and 100 calls per user per hour. Source and summary rows, including nested rows, count toward the limits; a summary without row lists counts as one row. A tool data payload over 1 MB is refused. Whole notes are preserved. A response that exceeds a hard cap is refused rather than partially returned; narrow the query or request fewer notes. Counts, limits and the window length are configurable in `config/.env.example`.

Each call has one audit event with time, verified SQL user, credential type, tool, redacted arguments, returned row count, status, duration and analysis ID when available. Patient identifiers and free text are HMAC-hashed with a persistent private key. Notes, tokens, passwords and raw SQL are excluded. SQL statements carry the event ID as a query tag, and their statement IDs are attached to the event. Failed or refused calls are recorded too. A storage failure prevents the response from being released.

Local audit and budget state lives in `data/governance/audit.sqlite`, excluded from Git. Keep this directory between restarts. To see calls, refusals, suppressed outputs and latency:

```sh
.venv/bin/python scripts/audit_report.py --hours 24
```

## Hosted use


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

The platform supplies the workspace host, app name and port. Install the project with `python -m pip install -e .`, then start with `python -m clinical_data_mcp` from the repository root. Omit local profiles and local `.env` files from deployment. Hosted mode requires PostgreSQL so multiple processes and restarts share the audit history and budgets. Remote database connections verify TLS certificates; configure the provider's CA certificate through the PostgreSQL connection settings. Only the service and authorized audit operators should access this database.

For Lakebase Autoscaling, add the database as an app resource with **Can connect and create**. Set `MCP_LAKEBASE_ENDPOINT` to `projects/<project>/branches/<branch>/endpoints/<endpoint>` and leave `MCP_STATE_DSN` empty. Apps supplies `PGHOST`, `PGPORT`, `PGDATABASE` and `PGUSER`. The server obtains and refreshes a database token with its app identity and keeps audit state in the `mcp_audit` schema. Patient queries still use the caller's delegated identity.

`researcher` permits ICD lookup and the three cohort tools. `physician` permits ICD lookup and the four patient tools. `admin` permits all eight. Unlisted users are denied. These tool permissions supplement Unity Catalog; they do not grant table access. Configure user authorization for SQL, plus the needed vector-search/model-serving scopes if vector mode is enabled. Hybrid retrieval reads source notes through the user's SQL access.

A gateway configured with a shared service credential does not provide per-user SQL authorization. Confirm that the chosen client-to-service route preserves delegated user identity before accepting a shared deployment. Verify allowed and denied calls with two institutional users, table/row permissions, persistent database access and the corresponding platform audit records.
