"""Shared helpers for the evaluation: config, reference SQL, in-process MCP tool calls, run metadata.

Runs in the repository virtual environment (clinical-data-mcp/.venv). Tool calls go through the real
GovernedMCP layer in local mode, as the signed-in Databricks CLI profile.
"""
import asyncio
import hashlib
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent.parent
CONFIG = json.loads((EVAL_DIR / "config.json").read_text())
REPO = (EVAL_DIR / CONFIG.get("repo", "..")).resolve()
RESULTS_DIR = (EVAL_DIR / CONFIG.get("results_dir", "results")).resolve()  # keep results outside version control

for name in ("DATABRICKS_HOST", "DATABRICKS_TOKEN", "DATABRICKS_CLIENT_ID", "DATABRICKS_CLIENT_SECRET"):
    os.environ.pop(name, None)  # never let server credentials override the user's profile
os.environ.update(MCP_AUTH_MODE="local", MCP_TRANSPORT="stdio",
                  DATABRICKS_CONFIG_PROFILE=CONFIG["databricks_profile"],
                  DATABRICKS_WAREHOUSE_ID=CONFIG["warehouse_id"],
                  DATABRICKS_CATALOG=CONFIG["catalog"], DATABRICKS_SCHEMA=CONFIG["schema"],
                  **CONFIG["row_limits"])
os.environ.pop("DATABRICKS_VECTOR_INDEX", None)

from databricks.sdk import WorkspaceClient  # noqa: E402
from databricks.sdk.service.sql import StatementParameterListItem  # noqa: E402

_client = None


def sql(statement, params=None, timeout=900):
    """Reference query, independent of the tool code path. Returns list of dicts with string values."""
    global _client
    _client = _client or WorkspaceClient(profile=CONFIG["databricks_profile"])
    api = _client.statement_execution
    items = [StatementParameterListItem(name=k, value=str(v), type="BIGINT" if isinstance(v, int) else "STRING")
             for k, v in (params or {}).items()]
    r = api.execute_statement(warehouse_id=CONFIG["warehouse_id"], catalog=CONFIG["catalog"], schema=CONFIG["schema"],
                              statement=statement, parameters=items, wait_timeout="50s")
    deadline = time.time() + timeout
    while r.status.state.value in {"PENDING", "RUNNING"}:
        if time.time() > deadline:
            api.cancel_execution(r.statement_id)
            raise TimeoutError("reference query timed out")
        time.sleep(2)
        r = api.get_statement(r.statement_id)
    if r.status.state.value != "SUCCEEDED":
        raise RuntimeError(f"reference query failed: {r.status.error.message if r.status.error else r.status.state.value}"[:500])
    if r.manifest.truncated:
        raise RuntimeError("reference result truncated")
    cols = [c.name for c in r.manifest.schema.columns]
    rows, chunk = [], r.result
    while chunk:
        rows += [dict(zip(cols, v)) for v in (chunk.data_array or [])]
        chunk = api.get_statement_result_chunk_n(r.statement_id, chunk.next_chunk_index) if chunk.next_chunk_index is not None else None
    return rows


_mcp = None


def mcp():
    global _mcp
    if _mcp is None:
        from clinical_data_mcp.server import mcp as server
        _mcp = server
    return _mcp


def call_tool(name, args, state_dir):
    """Call one tool through the governed MCP layer. Returns (payload_dict, is_error, latency_ms)."""
    os.environ["MCP_STATE_DIR"] = str(state_dir)
    start = time.time()
    out = asyncio.run(mcp().call_tool(name, args))
    ms = round((time.time() - start) * 1000, 1)
    if hasattr(out, "isError"):
        return json.loads(out.content[0].text), True, ms
    body = out[1] if isinstance(out, tuple) else out
    return (body if isinstance(body, dict) else json.loads(body[0].text)), False, ms


def page_all(name, args, key, state_dir, size=100, max_pages=200):
    """Follow next_offset until has_more is false. Returns (rows, pages, latencies, error_payload_or_None)."""
    rows, latencies, offset = [], [], 0
    for page in range(1, max_pages + 1):
        payload, err, ms = call_tool(name, {**args, "limit": size, "offset": offset}, state_dir)
        latencies.append(ms)
        if err:
            return rows, page, latencies, payload
        rows += payload.get(key, [])
        if not payload.get("has_more"):
            return rows, page, latencies, None
        offset = payload["next_offset"]
    return rows, max_pages, latencies, {"error": "page limit reached"}


def ts(value):
    """Normalize a timestamp/date string returned by Databricks for comparison."""
    return None if value is None else str(value).replace("T", " ")[:19]


def run_metadata(layer):
    def git(*a):
        return subprocess.run(["git", "-C", str(REPO), *a], capture_output=True, text=True).stdout.strip()
    diff = subprocess.run(["git", "-C", str(REPO), "diff"], capture_output=True).stdout
    import clinical_data_mcp, databricks.sdk, mcp as mcp_pkg, numpy, scipy  # noqa: E401
    return {"layer": layer, "started_utc": datetime.now(timezone.utc).isoformat(),
            "code_commit": git("rev-parse", "HEAD"), "local_changes_sha256": hashlib.sha256(diff).hexdigest(),
            "local_changes_files": git("diff", "--name-only").splitlines(),
            "packages": {"databricks-sdk": databricks.sdk.version.__version__, "mcp": getattr(mcp_pkg, "__version__", "1.30.0"),
                         "numpy": numpy.__version__, "scipy": scipy.__version__},
            "config": CONFIG}
