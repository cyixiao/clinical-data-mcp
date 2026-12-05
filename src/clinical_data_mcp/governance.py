import base64
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import time
import uuid
import zlib
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from anyio import to_thread
from databricks.sdk import WorkspaceClient
from databricks.sdk.core import Config
from databricks.sdk.credentials_provider import credentials_strategy
from databricks.sdk.errors import PermissionDenied, Unauthenticated
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from .disclosure import COHORT_TOOLS, hidden, protect, row_count


log = logging.getLogger("clinical_data_mcp.governance")
CURRENT_CLIENT = ContextVar("current_workspace", default=None)
CURRENT_EVENT = ContextVar("current_audit_event", default=None)
RESEARCH_TOOLS = {"search_icd_codes", "search_cohort", "get_cohort_overview", "compare_cohorts"}
PATIENT_TOOLS = {"search_icd_codes", "search_patient_notes", "get_patient_overview", "get_evidence", "search_notes_semantic"}
ACCESS_NOTICE = ("This output reflects the current user's Databricks permissions and may be incomplete. "
                 "Contact the data owner if expected information is unavailable.")


class PolicyError(Exception):
    pass


class InputError(ValueError):
    pass


def number(name, default):
    value = int(os.environ.get(name, default))
    if value < 1:
        raise ValueError(f"{name} must be positive.")
    return value


def digest(key, value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hmac.new(key, raw, hashlib.sha256).hexdigest()


def safe_arguments(arguments, key):
    public = {"limit", "offset", "top_k", "max_chars", "min_age", "max_age", "icd_version"}
    enums = {"note_type": {"radiology", "discharge"}, "evidence_type": {"patient", "admissions", "diagnoses", "notes"},
             "gender": {"F", "M"}, "method": {"auto", "hybrid", "vector"}}
    names = public | set(enums) | {"subject_id", "hadm_id", "note_id", "query", "keyword", "concept",
        "disease_name", "diagnosis_keyword", "icd_code", "start_date", "end_date", "cohort_a", "cohort_b",
        "diagnosis", "metrics", "stratify_by", "expected_analysis_id", "expected_search_id"}
    out = {}
    for name, value in arguments.items():
        field = name if name in names else "field_" + digest(key, name)
        if value is None or name in public and type(value) is int:
            out[field] = value
        elif name in enums and isinstance(value, str) and value in enums[name]:
            out[field] = value
        elif name in {"cohort_a", "cohort_b", "diagnosis"} and isinstance(value, dict):
            out[field] = safe_arguments(value, key)
        else:
            out[field] = {"hmac_sha256": digest(key, value)}
    return out


class State:
    def __init__(self):
        self.dsn = os.environ.get("MCP_STATE_DSN")
        self.endpoint = os.environ.get("MCP_LAKEBASE_ENDPOINT")
        self.postgres = bool(self.dsn or self.endpoint)
        self.credential_time = 0
        self.database_token = None
        if os.environ.get("MCP_AUTH_MODE", "local") in {"databricks-app", "gateway"} and not self.postgres:
            raise PolicyError("Hosted mode requires a persistent PostgreSQL state database.")
        self.path = Path(os.environ.get("MCP_STATE_DIR", "data/governance"))
        if not self.postgres:
            self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.path, 0o700)
            fd = os.open(self.path / "audit.sqlite", os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            os.chmod(self.path / "audit.sqlite", 0o600)
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS mcp_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS mcp_events (event_id TEXT PRIMARY KEY, started DOUBLE PRECISION NOT NULL, user_key TEXT, session_key TEXT, rows_returned INTEGER NOT NULL, status TEXT NOT NULL, event TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS mcp_events_user ON mcp_events(user_key, started)")
            db.execute("CREATE TABLE IF NOT EXISTS mcp_sessions (user_key TEXT PRIMARY KEY, session_key TEXT NOT NULL, expires DOUBLE PRECISION NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS mcp_populations (user_key TEXT NOT NULL, scope TEXT NOT NULL, population TEXT NOT NULL, created DOUBLE PRECISION NOT NULL)")
            row = db.execute("SELECT value FROM mcp_settings WHERE name = 'hmac_key'").fetchone()
            if row is None:
                value = os.urandom(32).hex()
                db.execute("INSERT INTO mcp_settings VALUES ('hmac_key', ?)", (value,))
            else:
                value = row[0]
            self.key = bytes.fromhex(value)

    @contextmanager
    def transaction(self):
        if self.postgres:
            import psycopg
            from psycopg.conninfo import conninfo_to_dict
            if self.endpoint:
                import certifi

                if self.database_token is None or time.monotonic() - self.credential_time > 2700:
                    credential = WorkspaceClient().postgres.generate_database_credential(endpoint=self.endpoint)
                    self.database_token = credential.token
                    self.credential_time = time.monotonic()
                db = psycopg.connect(host=os.environ["PGHOST"], port=os.environ.get("PGPORT", "5432"),
                                     dbname=os.environ["PGDATABASE"], user=os.environ["PGUSER"],
                                     password=self.database_token, sslmode="verify-full",
                                     sslrootcert=os.environ.get("PGSSLROOTCERT", certifi.where()),
                                     connect_timeout=30)
            else:
                host = conninfo_to_dict(self.dsn).get("host", "")
                db = psycopg.connect(self.dsn, sslmode="disable" if host in {"localhost", "127.0.0.1", "::1"} else "verify-full")
            db.execute("SELECT pg_advisory_xact_lock(3251202)")
            if self.endpoint:
                schema = psycopg.sql.Identifier(os.environ.get("MCP_STATE_SCHEMA", "mcp_audit"))
                db.execute(psycopg.sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(schema))
                db.execute(psycopg.sql.SQL("SET LOCAL search_path TO {}").format(schema))
        else:
            db = sqlite3.connect(self.path / "audit.sqlite", timeout=30)
            db.execute("BEGIN IMMEDIATE")
        try:
            yield Queries(db, self.postgres)
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def start(self, name, arguments):
        now = time.time()
        event = {"event_id": uuid.uuid4().hex, "timestamp": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                 "tool": name if name in RESEARCH_TOOLS | PATIENT_TOOLS else "unknown_tool",
                 "arguments": safe_arguments(arguments, self.key), "user": None, "credential_type": None,
                 "returned_row_count": 0, "analysis_id": uuid.uuid4().hex, "status": "pending", "statement_ids": [],
                 "policy": {"minimum_cell_count": number("MCP_MIN_CELL_COUNT", 11),
                            "max_rows_per_call": number("MCP_MAX_ROWS_PER_CALL", 100),
                            "max_rows_per_session": number("MCP_MAX_ROWS_PER_SESSION", 500),
                            "session_seconds": number("MCP_SESSION_SECONDS", 3600),
                            "cohort_history_seconds": number("MCP_WINDOW_SECONDS", 3600)}}
        with self.transaction() as db:
            db.execute("INSERT INTO mcp_events VALUES (?, ?, NULL, NULL, 0, 'pending', ?)",
                       (event["event_id"], now, json.dumps(event)))
        return event

    def identify(self, event, identity, session):
        event.update(user=identity["user"], role=identity["role"], credential_type=identity["credential_type"])
        user_key = digest(self.key, identity["user"].lower())
        with self.transaction() as db:
            now = time.time()
            row = db.execute("SELECT session_key, expires FROM mcp_sessions WHERE user_key = ?", (user_key,)).fetchone()
            if row is None or row[1] <= now:
                session_key = uuid.uuid4().hex
                expires = now + number("MCP_SESSION_SECONDS", 3600)
                db.execute("INSERT INTO mcp_sessions VALUES (?, ?, ?) ON CONFLICT (user_key) DO UPDATE SET session_key = excluded.session_key, expires = excluded.expires",
                           (user_key, session_key, expires))
            else:
                session_key, expires = row
            event.update(session_id=session_key, session_expires_at=datetime.fromtimestamp(expires, timezone.utc).isoformat(),
                         transport_session=digest(self.key, [identity["user"].lower(), session]),
                         database_identity=identity["user"])
            db.execute("UPDATE mcp_events SET user_key = ?, session_key = ?, event = ? WHERE event_id = ?",
                       (user_key, session_key, json.dumps(event), event["event_id"]))
        return user_key, session_key

    def finish(self, event, status, rows=0, populations=(), scope="", user_key=None, session_key=None):
        now = time.time()
        since = now-number("MCP_WINDOW_SECONDS", 3600)
        reason = None
        with self.transaction() as db:
            if rows > number("MCP_MAX_ROWS_PER_CALL", 100):
                reason = "The output exceeds the per-call row limit. Request fewer rows or a narrower scope."
            if rows and not reason:
                used = db.execute("SELECT COALESCE(SUM(rows_returned), 0) FROM mcp_events WHERE user_key = ? AND session_key = ? AND event_id <> ?",
                                  (user_key, session_key, event["event_id"])).fetchone()[0]
                if used + rows > number("MCP_MAX_ROWS_PER_SESSION", 500):
                    reason = "The return-row allowance for this session has been reached. Contact the data owner if more access is needed."
            if populations and not reason:
                previous = db.execute("SELECT population FROM mcp_populations WHERE user_key = ? AND scope = ? AND created >= ?",
                                      (user_key, scope, since)).fetchall()
                seen = [set(json.loads(zlib.decompress(base64.b64decode(r[0])))) for r in previous]
                minimum = number("MCP_MIN_CELL_COUNT", 11)
                for population in populations:
                    if any(0 < len(population-old) < minimum or 0 < len(old-population) < minimum for old in seen):
                        reason = "This cohort differs from a recent cohort by too few patients. Ask for a broader, distinct cohort."
                        break
                    if population not in seen:
                        seen.append(population)
                if not reason:
                    for population in populations:
                        packed = base64.b64encode(zlib.compress(json.dumps(sorted(population)).encode())).decode()
                        updated = db.execute("UPDATE mcp_populations SET created = ? WHERE user_key = ? AND scope = ? AND population = ?",
                                             (now, user_key, scope, packed))
                        if not updated.rowcount:
                            db.execute("INSERT INTO mcp_populations VALUES (?, ?, ?, ?)", (user_key, scope, packed, now))
            if reason:
                status, rows = "refused", 0
                event["reason"] = reason
            event.update(status=status, returned_row_count=rows,
                         duration_ms=round((now-datetime.fromisoformat(event["timestamp"]).timestamp())*1000, 2))
            db.execute("UPDATE mcp_events SET status = ?, rows_returned = ?, event = ? WHERE event_id = ?",
                       (status, rows, json.dumps(event), event["event_id"]))
            db.execute("DELETE FROM mcp_populations WHERE created < ?", (since,))
        if reason:
            raise PolicyError(reason)


class Queries:
    def __init__(self, db, postgres):
        self.db, self.postgres = db, postgres

    def execute(self, sql, parameters=()):
        return self.db.execute(sql.replace("?", "%s") if self.postgres else sql, parameters)


def caller(request, local_client, sql):
    mode = os.environ.get("MCP_AUTH_MODE", "local")
    if mode == "gateway":
        from .gateway import identity

        return identity(request, sql)
    if mode == "local":
        if request is not None or os.environ.get("MCP_TRANSPORT", "stdio") != "stdio":
            raise PolicyError("Local credentials are available through stdio only.")
        client = local_client()
        user = sql("SELECT current_user() AS user_name", {}, client=client)[0]["user_name"]
        return {"user": user, "role": "admin", "credential_type": "local_user", "client": client}
    if mode != "databricks-app" or request is None:
        raise PolicyError("A supported user authorization context is required.")
    if not os.environ.get("DATABRICKS_APP_NAME"):
        raise PolicyError("Forwarded credentials require the Databricks Apps runtime.")
    token = request.headers.get("x-forwarded-access-token")
    if not token:
        raise PolicyError("The platform did not supply a delegated user token.")
    host = os.environ.get("DATABRICKS_HOST", "")
    if host and "://" not in host:
        host = "https://" + host
    if not host.startswith("https://"):
        raise PolicyError("An HTTPS Databricks workspace host is required.")

    @credentials_strategy("delegated-user", ["host"])
    def credentials(config):
        return lambda: {"Authorization": "Bearer " + token}

    client = WorkspaceClient(config=Config(host=host, auth_type="delegated-user", credentials_strategy=credentials,
                                          retry_timeout_seconds=30, http_timeout_seconds=30))
    user = sql("SELECT current_user() AS user_name", {}, client=client)[0]["user_name"]
    roles = json.loads(os.environ.get("MCP_USER_ROLES", "{}"))
    roles = {name.lower(): role for name, role in roles.items()}
    return {"user": user, "role": roles.get(user.lower(), "none"), "credential_type": "delegated_user", "client": client}


class GovernedMCP(FastMCP):
    def configure(self, local_client, sql, population_query):
        self.local_client = local_client
        self.sql = sql
        self.population_query = population_query
        self.local_session = uuid.uuid4().hex

    async def call_tool(self, name, arguments):
        try:
            state = await to_thread.run_sync(State)
            event = await to_thread.run_sync(state.start, name, arguments)
        except Exception as error:
            log.error("Audit storage unavailable (%s): %s", type(error).__name__, str(error)[:300])
            return CallToolResult(isError=True, content=[TextContent(type="text", text="Audit storage is unavailable. No tool query was executed.")])
        finished = False
        identity = None
        context_token = None
        event_token = CURRENT_EVENT.set(event)
        user_key = session_key = None
        try:
            context = self.get_context()
            try:
                request = context.request_context.request
            except ValueError:
                request = None
            identity = await to_thread.run_sync(caller, request, self.local_client, self.sql)
            session = request.headers.get("mcp-session-id", "stateless") if request is not None else self.local_session
            user_key, session_key = await to_thread.run_sync(state.identify, event, identity, session)
            allowed = {"admin": RESEARCH_TOOLS | PATIENT_TOOLS, "researcher": RESEARCH_TOOLS,
                       "physician": PATIENT_TOOLS}.get(identity["role"], set())
            if name not in allowed:
                raise PolicyError("This user is not allowed to call this tool.")
            tool = self._tool_manager.get_tool(name)
            if tool is None:
                raise PolicyError("Unknown tool.")
            extra = set(arguments)-set(tool.fn_metadata.arg_model.model_fields)
            if extra:
                raise PolicyError("Unexpected tool arguments.")
            parsed = tool.fn_metadata.arg_model.model_validate(tool.fn_metadata.pre_parse_json(arguments)).model_dump_one_level()
            context_token = CURRENT_CLIENT.set(identity["client"])
            minimum = number("MCP_MIN_CELL_COUNT", 11)
            populations = await to_thread.run_sync(self.population_query, name, parsed) if name in COHORT_TOOLS else []
            if tool.is_async:
                output = await tool.run(arguments, context=context)
            else:
                kwargs = parsed | ({tool.context_kwarg: context} if tool.context_kwarg else {})
                output = await to_thread.run_sync(partial(tool.fn, **kwargs))
            if populations and populations != await to_thread.run_sync(self.population_query, name, parsed):
                raise PolicyError("Cohort membership changed during the query. Please retry.")
            event["analysis_id"] = output.get("reproducibility", {}).get("analysis_id") or event["analysis_id"]
            if populations and min(map(len, populations)) < minimum:
                output = hidden(minimum)
                output["patient_count"] = f"<{minimum}"
                populations = []
            else:
                output = protect(name, output, minimum)
                if name == "search_cohort" and identity["role"] == "researcher":
                    output = {"patient_count": len(populations[0]), "filters": output.get("filters", {}),
                              "row_scope": "Researcher access returns cohort counts. An approved admin role is required for patient-level rows."}
            suppressed = output.get("status") == "suppressed" or "disclosure" in output
            rows = row_count(output)
            if name == "get_patient_overview" and output.get("patient"):
                rows += 1
            if name in {"get_cohort_overview", "compare_cohorts"} and output.get("status") != "suppressed":
                rows = max(rows, 1)
            if name == "search_cohort" and "row_scope" in output:
                rows = 1
            hashed = [{digest(state.key, subject) for subject in population} for population in populations]
            scope = digest(state.key, [identity["client"].config.host, os.environ.get("DATABRICKS_CATALOG"), os.environ.get("DATABRICKS_SCHEMA")])
            finished = True
            await to_thread.run_sync(state.finish, event, "suppressed" if suppressed else "allowed", rows, hashed, scope, user_key, session_key)
            output["access"] = {"notice": ACCESS_NOTICE, "event_id": event["event_id"], "role": identity["role"],
                                "analysis_id": event["analysis_id"], "database_identity": identity["user"],
                                "authorization": identity["credential_type"], "returned_rows": rows,
                                "minimum_cell_count": minimum, "row_limits": event["policy"],
                                "session_expires_at": event["session_expires_at"]}
            if identity["credential_type"] == "gateway_service":
                output["access"].update(database_identity=identity["user"], authorization="gateway_service",
                    notice="This output reflects the MCP service's Databricks permissions and may be incomplete. Contact the data owner if expected information is unavailable. Individual gateway callers are recorded in Databricks audit logs.")
            return tool.fn_metadata.convert_result(output)
        except Exception as error:
            cause = error
            while cause.__cause__ is not None:
                cause = cause.__cause__
            if isinstance(error, PolicyError):
                message, status = str(error), "refused"
            elif isinstance(cause, (PermissionError, PermissionDenied, Unauthenticated)):
                message, status = "Databricks denied access for the current user. Contact the data owner.", "refused"
            elif isinstance(error, ValidationError):
                fields = sorted({str(e["loc"][0]) for e in error.errors() if e["loc"]})
                message, status = "Invalid arguments: " + ", ".join(fields) + ". Check the tool input schema.", "error"
            elif isinstance(cause, InputError):
                message, status = str(cause), "error"
            else:
                message, status = "The query could not be completed. Check inputs and permissions, or contact the data owner with the event ID.", "error"
            # Type names only: exception messages from data queries are not written to logs.
            log.warning("Tool call %s ended with status %s (%s; cause %s)", event["event_id"], status,
                        type(error).__name__, type(cause).__name__)
            if not finished:
                event["error_type"] = type(error).__name__
                event["reason"] = message
                await to_thread.run_sync(state.finish, event, status)
            failure = {
                "error": message, "event_id": event["event_id"], "analysis_id": event["analysis_id"],
                "access_notice": ACCESS_NOTICE}
            if identity is not None:
                failure["access"] = {"database_identity": identity["user"], "authorization": identity["credential_type"],
                                     "event_id": event["event_id"], "analysis_id": event["analysis_id"], "returned_rows": 0}
            return CallToolResult(isError=True, content=[TextContent(type="text", text=json.dumps(failure))])
        finally:
            CURRENT_EVENT.reset(event_token)
            if context_token is not None:
                CURRENT_CLIENT.reset(context_token)
