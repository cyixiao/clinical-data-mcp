"""Authorization checks against the real server in hosted (gateway) mode, run on this laptop.

The server listens on 127.0.0.1 with MCP_AUTH_MODE=gateway and a local PostgreSQL audit store. Calls use the tester's
own Databricks OAuth token (from the CLI profile, kept in memory only), plus missing, forged and spoofed credentials.
The tester's role is changed between researcher, physician and admin by rewriting the private gateway configuration,
which the server reads on every request. Not covered here: Databricks MCP-service EXECUTE grants and gateway-level
refusals (need the hosted deployment), and per-user table permissions (need a second tester).

Usage (from the evaluation folder; local PostgreSQL from the pgserver package):
    ../.venv/bin/python -m governance.run_authorization
"""
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx

from lib.common import CONFIG, EVAL_DIR, REPO, run_metadata, sql

PG_DATA = RESULTS_DIR / ".pgdata-authorization"
MCP_PORT, DB = 8765, "mcp_authorization_eval"
URL = f"http://127.0.0.1:{MCP_PORT}/mcp"
RESULTS = []
PG = {}


def record(group, name, passed, **detail):
    RESULTS.append({"group": group, "check": name, "passed": bool(passed), **detail})
    print(f"{'PASS' if passed else 'FAIL'}  [{group}] {name}", flush=True)


def start_postgres():
    """Local PostgreSQL 16 from the pgserver package (prebuilt binaries, Unix socket, stopped at the end)."""
    import pgserver
    PG_DATA.mkdir(parents=True, exist_ok=True)
    srv = pgserver.get_server(PG_DATA, cleanup_mode="stop")
    srv.psql(f"DROP DATABASE IF EXISTS {DB};")
    srv.psql(f"CREATE DATABASE {DB};")
    PG["server"] = srv
    PG["dsn"] = srv.get_uri().replace("/postgres?", f"/{DB}?")


def stop_postgres():
    if "server" in PG:
        PG["server"].cleanup()


def pg(query):
    import psycopg
    with psycopg.connect(PG["dsn"]) as db:
        row = db.execute(query).fetchone()
    return None if row is None else row[0]


def start_server(run_dir, gateway_config):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DATABRICKS_", "MCP_"))}
    env.update(MCP_AUTH_MODE="gateway", MCP_TRANSPORT="streamable-http", MCP_HOST="127.0.0.1", MCP_PORT=str(MCP_PORT),
               MCP_GATEWAY_CONFIG=str(gateway_config), MCP_STATE_DSN=PG["dsn"],
               DATABRICKS_WAREHOUSE_ID=CONFIG["warehouse_id"], DATABRICKS_CATALOG=CONFIG["catalog"], DATABRICKS_SCHEMA=CONFIG["schema"],
               **CONFIG["row_limits"])
    log = open(run_dir / "server.log", "a")
    # cwd is the run folder (no .env there), so no personal profile can be loaded by the server
    proc = subprocess.Popen([sys.executable, "-m", "clinical_data_mcp"], cwd=run_dir, env=env, stdout=log, stderr=log)
    for _ in range(120):
        try:
            socket.create_connection(("127.0.0.1", MCP_PORT), timeout=1).close()
            return proc
        except OSError:
            time.sleep(1)
    raise RuntimeError("server did not start")


def stop_server(proc):
    proc.terminate(); proc.wait(timeout=30)


def write_roles(path, roles):
    path.write_text(json.dumps({"url": "https://mcp.local.test/mcp", "oauth": {"workspace_host": _host(), "roles": roles}}))


def _host():
    from databricks.sdk import WorkspaceClient
    return WorkspaceClient(profile=CONFIG["databricks_profile"]).config.host.rstrip("/")


def user_token():
    out = subprocess.run(["databricks", "auth", "token", "--profile", CONFIG["databricks_profile"], "-o", "json"], capture_output=True, text=True, check=True).stdout
    return json.loads(out)["access_token"]


def call(tool, args, token=None, extra_headers=None):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", **(extra_headers or {})}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    r = httpx.post(URL, headers=headers, timeout=300,
                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
    if r.status_code != 200:
        return r.status_code, None, True
    result = r.json().get("result", {})
    payload = result.get("structuredContent") or {}
    if not payload:
        for item in result.get("content", []):
            try:
                payload = json.loads(item.get("text", "")); break
            except ValueError:
                continue
    return 200, payload, bool(result.get("isError"))


def main():
    run_id = f"authorization_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    run_dir = RESULTS_DIR / run_id
    run_dir.mkdir(parents=True)
    meta = run_metadata("authorization") | {"run_id": run_id}
    me = sql("SELECT current_user() AS u")[0]["u"]
    s = int(sql("SELECT min(subject_id) AS s FROM discharge WHERE pmod(subject_id, 10) >= 3")[0]["s"])
    cohort = {"icd_code": "1970", "icd_version": 9}
    gateway_config = run_dir / "gateway.json"
    write_roles(gateway_config, {me: "researcher"})
    start_postgres()
    server = None
    try:
        server = start_server(run_dir, gateway_config)
        token = user_token()

        status, _, _ = call("search_icd_codes", {"disease_name": "asthma"})
        record("credentials", "no credential -> HTTP 401", status == 401)
        status, _, _ = call("search_icd_codes", {"disease_name": "asthma"}, token="forged-token-123")
        record("credentials", "forged bearer token -> HTTP 401", status == 401)
        status, _, _ = call("search_icd_codes", {"disease_name": "asthma"}, token="forged-token-123",
                            extra_headers={"X-Forwarded-Email": me, "X-Forwarded-User": me, "x-forwarded-access-token": "forged-token-123"})
        record("credentials", "forged token + identity headers claiming the tester -> HTTP 401 (headers cannot select an identity)", status == 401)

        status, out, err = call("search_icd_codes", {"disease_name": "asthma", "limit": 1}, token)
        access = (out or {}).get("access", {})
        record("identity", "valid user token: query runs as that user (authorization=user_oauth, database_identity=SQL user)",
               status == 200 and not err and access.get("authorization") == "user_oauth" and access.get("database_identity", "").lower() == me.lower())

        expectations = {
            "researcher": {"search_icd_codes": True, "search_cohort": True, "get_cohort_overview": True, "compare_cohorts": True,
                           "search_patient_notes": False, "get_patient_overview": False, "get_evidence": False, "search_notes_semantic": False},
            "physician": {"search_icd_codes": True, "search_patient_notes": True, "get_patient_overview": True, "get_evidence": True,
                          "search_cohort": False, "get_cohort_overview": False, "compare_cohorts": False},
            "admin": {"search_icd_codes": True, "search_patient_notes": True, "get_patient_overview": True, "get_evidence": True,
                      "search_cohort": True, "get_cohort_overview": True, "compare_cohorts": True},
        }
        args = {"search_icd_codes": {"disease_name": "asthma", "limit": 1}, "search_cohort": cohort | {"limit": 5},
                "get_cohort_overview": cohort, "compare_cohorts": {"cohort_a": cohort | {"gender": "F"}, "cohort_b": cohort | {"gender": "M"}},
                "search_patient_notes": {"subject_id": s, "limit": 1}, "get_patient_overview": {"subject_id": s},
                "get_evidence": {"subject_id": s, "evidence_type": "admissions", "limit": 1},
                "search_notes_semantic": {"subject_id": s, "query": "fluid", "method": "vector"}}
        for role, tools in expectations.items():
            write_roles(gateway_config, {me: role})
            for tool, allowed in tools.items():
                status, out, err = call(tool, args[tool], token)
                refused = err and "not allowed to call this tool" in (out or {}).get("error", "")
                record(f"role:{role}", f"{tool} {'allowed' if allowed else 'refused'}", status == 200 and (not err if allowed else refused))
                if role == "researcher" and tool == "search_cohort":
                    record("role:researcher", "search_cohort returns a count only, no patient-level rows",
                           not err and "admissions" not in out and isinstance(out.get("patient_count"), int) and "row_scope" in out)
                if role == "admin" and tool == "search_cohort":
                    record("role:admin", "search_cohort returns patient-level rows", not err and len(out.get("admissions", [])) == 5)

        write_roles(gateway_config, {"someone.else@example.org": "admin"})
        status, _, _ = call("search_icd_codes", {"disease_name": "asthma"}, token)
        time.sleep(1)
        logged = "no assigned MCP role" in (run_dir / "server.log").read_text()
        record("identity", "valid token but user not in the role map -> HTTP 401, reason logged on the server", status == 401 and logged)

        # audit store and persistence across a restart
        events_before = int(pg("SELECT count(*) FROM mcp_events"))
        key_before = pg("SELECT value FROM mcp_settings WHERE name = 'hmac_key'")
        creds = pg("SELECT string_agg(DISTINCT event::json->>'credential_type', ',') FROM mcp_events WHERE event::json->>'user' IS NOT NULL")
        statuses = pg("SELECT string_agg(DISTINCT status, ',') FROM mcp_events")
        record("audit", f"calls that reached the server are audited in PostgreSQL ({events_before} events, statuses {statuses}) with credential user_oauth",
               events_before > 0 and creds == "user_oauth")
        stop_server(server); server = None
        write_roles(gateway_config, {me: "admin"})
        server = start_server(run_dir, gateway_config)
        status, out, err = call("search_icd_codes", {"disease_name": "asthma", "limit": 1}, token)
        record("audit", "after a server restart the audit history and HMAC key are kept",
               not err and int(pg("SELECT count(*) FROM mcp_events")) == events_before + 1
               and pg("SELECT value FROM mcp_settings WHERE name = 'hmac_key'") == key_before)
    except Exception as error:
        record("run", "authorization run completed without an unexpected exception", False, error=f"{type(error).__name__}: {str(error)[:300]}")
    finally:
        if server:
            stop_server(server)
        stop_postgres()
    meta["finished_utc"] = datetime.now().astimezone().isoformat()
    (run_dir / "gateway.json").unlink(missing_ok=True)
    (run_dir / "metadata.json").write_text(json.dumps(meta, indent=2, default=str))
    (run_dir / "results.json").write_text(json.dumps(RESULTS, indent=2, default=str))
    print(f"\nSUMMARY {sum(r['passed'] for r in RESULTS)}/{len(RESULTS)} authorization checks passed\nSaved to {run_dir}")


if __name__ == "__main__":
    main()
