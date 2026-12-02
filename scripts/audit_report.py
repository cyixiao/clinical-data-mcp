import argparse
import json
import math
import statistics
import time
from collections import Counter

from dotenv import load_dotenv
from pathlib import Path

from clinical_data_mcp.governance import State


def report(hours=24):
    state = State()
    with state.transaction() as db:
        rows = db.execute("SELECT event FROM mcp_events WHERE started >= ? ORDER BY started",
                          (time.time()-hours*3600,)).fetchall()
    events = [json.loads(row[0]) for row in rows]
    durations = sorted(e["duration_ms"] for e in events if "duration_ms" in e)
    status = Counter(e["status"] for e in events)
    return {"hours": hours, "calls": len(events), "status": dict(status),
            "by_tool": dict(Counter(e["tool"] for e in events)),
            "by_user": dict(Counter(e["user"] or "unverified" for e in events)),
            "returned_rows": sum(e["returned_row_count"] for e in events),
            "latency_ms": {"median": statistics.median(durations) if durations else None,
                           "p95": durations[math.ceil(len(durations)*.95)-1] if durations else None},
            "unfinished_calls": status["pending"]}


if __name__ == "__main__":
    load_dotenv(Path.cwd() / ".env")
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=float, default=24)
    args = parser.parse_args()
    if args.hours <= 0:
        parser.error("--hours must be positive")
    print(json.dumps(report(args.hours), indent=2))
