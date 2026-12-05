import argparse
import json
import math
import os
import statistics
import time
from collections import Counter

from dotenv import load_dotenv
from pathlib import Path

from clinical_data_mcp.governance import State


def gateway_events(hours, query):
    services = [x.strip() for x in os.environ.get("MCP_AUDIT_SERVICES", "").split(",") if x.strip()]
    if not services:
        raise ValueError("MCP_AUDIT_SERVICES must name the project MCP services to monitor.")
    values = {"since": time.time()-hours*3600}
    values.update({f"service_{i}": service for i, service in enumerate(services)})
    selection = ",".join(f":service_{i}" for i in range(len(services)))
    return query(f"""SELECT event_id, cast(event_time AS STRING) AS timestamp, request_id,
        user_identity.email AS user, response.status_code AS status_code,
        request_params['fully_qualified_name'] AS service, request_params['tool_name'] AS tool
        FROM system.access.audit
        WHERE event_time >= timestamp_seconds(cast(:since AS DOUBLE))
          AND action_name = 'mcpCall' AND request_params['json_rpc_method'] = 'tools/call'
          AND request_params['fully_qualified_name'] IN ({selection})
        ORDER BY event_time""", values)


def report(hours=24, include_gateway=False, query=None):
    state = State()
    with state.transaction() as db:
        rows = db.execute("SELECT event FROM mcp_events WHERE started >= ? ORDER BY started",
                          (time.time()-hours*3600,)).fetchall()
    events = [json.loads(row[0]) for row in rows]
    native = []
    if include_gateway:
        if query is None:
            from clinical_data_mcp.server import local_workspace, query as server_query

            # The report runs as its own operator identity, passed explicitly (no implicit fallback).
            def query(sql, values):
                return server_query(sql, values, client=local_workspace())
        native = gateway_events(hours, query)
        for item in native:
            if int(item["status_code"]) in {401, 403}:
                events.append({"event_id": "gateway:" + item["event_id"], "user": item["user"],
                               "tool": item["tool"], "status": "refused", "returned_row_count": 0})
    durations = sorted(e["duration_ms"] for e in events if "duration_ms" in e)
    status = Counter(e["status"] for e in events)
    output = {"hours": hours, "calls": len(events), "status": dict(status),
            "by_tool": dict(Counter(e["tool"] for e in events)),
            "by_user": dict(Counter(e["user"] or "unverified" for e in events)),
            "returned_rows": sum(e["returned_row_count"] for e in events),
            "latency_ms": {"median": statistics.median(durations) if durations else None,
                           "p95": durations[math.ceil(len(durations)*.95)-1] if durations else None},
            "unfinished_calls": status["pending"]}
    if include_gateway:
        output["gateway"] = {"calls": len(native), "by_status": dict(Counter(str(e["status_code"]) for e in native)),
            "latest_event_time": max((e["timestamp"] for e in native), default=None),
            "refused_calls": [e for e in native if int(e["status_code"]) in {401, 403}],
            "coverage": "Backend calls plus gateway authentication/authorization refusals. Successful gateway calls are not counted twice. Platform audit delivery may be delayed."}
    return output


if __name__ == "__main__":
    load_dotenv(Path.cwd() / ".env")
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=float, default=24)
    parser.add_argument("--gateway", action="store_true")
    args = parser.parse_args()
    if args.hours <= 0:
        parser.error("--hours must be positive")
    print(json.dumps(report(args.hours, args.gateway), indent=2))
