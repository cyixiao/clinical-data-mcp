import base64
import hashlib
import hmac
import json
import os
import sqlite3
import time
import uuid
import zlib
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

from databricks.sdk import WorkspaceClient
from databricks.sdk.core import Config
from databricks.sdk.credentials_provider import credentials_strategy
from databricks.sdk.errors import PermissionDenied, Unauthenticated
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from .disclosure import COHORT_TOOLS, hidden, protect, row_count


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
        if os.environ.get("MCP_AUTH_MODE", "local") == "databricks-app" and not self.postgres:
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
            db.execute("CREATE TABLE IF NOT EXISTS mcp_usage (event_id TEXT PRIMARY KEY, user_key TEXT NOT NULL, rows_returned INTEGER NOT NULL, charged_at DOUBLE PRECISION NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS mcp_usage_user ON mcp_usage(user_key, charged_at)")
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
                db.execute("CREATE SCHEMA IF NOT EXISTS mcp_audit")
                db.execute("SET LOCAL search_path TO mcp_audit")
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
                 "returned_row_count": 0, "analysis_id": None, "status": "pending", "statement_ids": [],
                 "policy": {"minimum_cell_count": number("MCP_MIN_CELL_COUNT", 11),
                            "rows_per_call": number("MCP_MAX_ROWS_PER_CALL", 100),
                            "rows_per_session": number("MCP_MAX_ROWS_PER_SESSION", 500),
                            "rows_per_window": number("MCP_MAX_ROWS_PER_WINDOW", 500),
                            "calls_per_window": number("MCP_MAX_CALLS_PER_WINDOW", 100),
                            "window_seconds": number("MCP_WINDOW_SECONDS", 3600)}}
        with self.transaction() as db:
            db.execute("INSERT INTO mcp_events VALUES (?, ?, NULL, NULL, 0, 'pending', ?)",
                       (event["event_id"], now, json.dumps(event)))
        return event

    def identify(self, event, identity, session):
        event.update(user=identity["user"], role=identity["role"], credential_type=identity["credential_type"])
        user_key = digest(self.key, identity["user"].lower())
        session_key = digest(self.key, [identity["user"].lower(), session])
        event["session_id"] = session_key
        since = time.time()-number("MCP_WINDOW_SECONDS", 3600)
        with self.transaction() as db:
            db.execute("UPDATE mcp_events SET user_key = ?, session_key = ?, event = ? WHERE event_id = ?",
                       (user_key, session_key, json.dumps(event), event["event_id"]))
            calls = db.execute("SELECT count(*) FROM mcp_events WHERE user_key = ? AND started >= ?",
                               (user_key, since)).fetchone()[0]
        if calls > number("MCP_MAX_CALLS_PER_WINDOW", 100):
            raise PolicyError("Call budget reached. Wait for the access window to reset.")
        return user_key, session_key

    def finish(self, event, status, rows=0, populations=(), scope="", user_key=None, session_key=None):
        now = time.time()
        since = now-number("MCP_WINDOW_SECONDS", 3600)
        reason = None
        with self.transaction() as db:
            if rows:
                session_rows = db.execute("SELECT coalesce(sum(rows_returned), 0) FROM mcp_events WHERE session_key = ?",
                                          (session_key,)).fetchone()[0]
                user_rows = db.execute("SELECT coalesce(sum(rows_returned), 0) FROM mcp_usage WHERE user_key = ? AND charged_at >= ?",
                                       (user_key, since)).fetchone()[0]
                if rows > number("MCP_MAX_ROWS_PER_CALL", 100):
                    reason = "Response exceeds the per-call row cap. Narrow the query or request fewer rows."
                elif session_rows+rows > number("MCP_MAX_ROWS_PER_SESSION", 500):
                    reason = "Session row budget reached."
                elif user_rows+rows > number("MCP_MAX_ROWS_PER_WINDOW", 500):
                    reason = "User row budget reached. A new session does not reset this budget."
            if not reason and populations:
                previous = db.execute("SELECT population FROM mcp_populations WHERE user_key = ? AND scope = ? AND created >= ?",
                                      (user_key, scope, since)).fetchall()
                history_limit = number("MCP_MAX_COHORT_HISTORY_BYTES", 64000000)
                history_size = sum(len(row[0]) for row in previous)
                if history_size > history_limit:
                    reason = "Cohort history budget reached. Wait for the access window to reset."
                seen = [set(json.loads(zlib.decompress(base64.b64decode(r[0])))) for r in previous]
                minimum = number("MCP_MIN_CELL_COUNT", 11)
                for population in populations:
                    if any(0 < len(population-old) < minimum or 0 < len(old-population) < minimum for old in seen):
                        reason = "This cohort differs from a recent cohort by too few patients. Ask for a broader, distinct cohort."
                        break
                    if population not in seen:
                        seen.append(population)
                        history_size += len(base64.b64encode(zlib.compress(json.dumps(sorted(population)).encode())))
                if len(seen) > number("MCP_MAX_COHORTS_PER_WINDOW", 20) or history_size > history_limit:
                    reason = "Cohort history budget reached. Wait for the access window to reset."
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
            if rows:
                db.execute("INSERT INTO mcp_usage VALUES (?, ?, ?, ?)", (event["event_id"], user_key, rows, now))
            db.execute("DELETE FROM mcp_populations WHERE created < ?", (since,))
            db.execute("DELETE FROM mcp_usage WHERE charged_at < ?", (since,))
        if reason:
            raise PolicyError(reason)


class Queries:
    def __init__(self, db, postgres):
        self.db, self.postgres = db, postgres

    def execute(self, sql, parameters=()):
        return self.db.execute(sql.replace("?", "%s") if self.postgres else sql, parameters)


def caller(request, local_client, sql):
    mode = os.environ.get("MCP_AUTH_MODE", "local")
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
            state = State()
            event = state.start(name, arguments)
        except Exception:
            return CallToolResult(isError=True, content=[TextContent(type="text", text="Audit storage is unavailable. No query was executed.")])
        finished = False
        context_token = None
        event_token = CURRENT_EVENT.set(event)
        user_key = session_key = None
        try:
            context = self.get_context()
            try:
                request = context.request_context.request
            except ValueError:
                request = None
            identity = caller(request, self.local_client, self.sql)
            session = request.headers.get("mcp-session-id", "stateless") if request is not None else self.local_session
            user_key, session_key = state.identify(event, identity, session)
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
            populations = self.population_query(name, parsed) if name in COHORT_TOOLS else []
            output = await tool.run(arguments, context=context)
            if populations and populations != self.population_query(name, parsed):
                raise PolicyError("Cohort membership changed during the query. Please retry.")
            event["analysis_id"] = output.get("reproducibility", {}).get("analysis_id")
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
            if len(json.dumps(output, default=str).encode()) > number("MCP_MAX_RESPONSE_BYTES", 1000000):
                raise PolicyError("Response exceeds the byte limit. Narrow the query or request fewer notes.")
            hashed = [{digest(state.key, subject) for subject in population} for population in populations]
            scope = digest(state.key, [identity["client"].config.host, os.environ.get("DATABRICKS_CATALOG"), os.environ.get("DATABRICKS_SCHEMA")])
            finished = True
            state.finish(event, "suppressed" if suppressed else "allowed", rows, hashed, scope, user_key, session_key)
            output["access"] = {"notice": ACCESS_NOTICE, "event_id": event["event_id"], "role": identity["role"],
                                "returned_rows": rows, "minimum_cell_count": minimum}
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
            if not finished:
                event["error_type"] = type(error).__name__
                event["reason"] = message
                state.finish(event, status)
            return CallToolResult(isError=True, content=[TextContent(type="text", text=json.dumps({
                "error": message, "event_id": event["event_id"], "access_notice": ACCESS_NOTICE}))])
        finally:
            CURRENT_EVENT.reset(event_token)
            if context_token is not None:
                CURRENT_CLIENT.reset(context_token)
