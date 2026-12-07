"""Offline test fixtures: a synthetic SQL backend replaces Databricks, so the tests need no workspace,
credentials or clinical data."""
import asyncio
import json
import os

import pytest

os.environ.setdefault("MCP_AUTH_MODE", "local")
os.environ.setdefault("MCP_TRANSPORT", "stdio")
for name in ("DATABRICKS_WAREHOUSE_ID", "DATABRICKS_CATALOG", "DATABRICKS_SCHEMA"):
    os.environ.setdefault(name, "test")

from clinical_data_mcp import governance, server  # noqa: E402


class FakeClient:
    class config:
        host = "https://workspace.example"


CLIENT = FakeClient()


class FakeDatabricks:
    """Answers the statements the tools issue with generated rows and records the client of every query."""

    def __init__(self):
        self.population = list(range(1, 101))
        self.admissions = 3
        self.diagnoses_per_admission = 12
        self.notes = 20
        self.details_per_note = 3
        self.clients = []

    def __call__(self, sql, values, client=None):
        self.clients.append(client or governance.CURRENT_CLIENT.get())
        if "current_user()" in sql:
            return [{"user_name": "tester@example.org"}]
        if "SELECT DISTINCT subject_id FROM cohort" in sql:
            return [{"subject_id": s} for s in self.population]
        if "FROM patients WHERE subject_id" in sql:
            return [{"subject_id": values["subject_id"], "gender": "F"}]
        if "a.admission_type, a.discharge_location" in sql:
            return [{"subject_id": 1, "hadm_id": h, "admittime": "2180-01-01", "dischtime": "2180-01-02",
                     "admission_type": "X", "discharge_location": "HOME"} for h in range(self.admissions)]
        if "ORDER BY d.hadm_id, d.seq_num" in sql:
            return [{"hadm_id": h, "seq_num": i, "icd_code": "0000", "icd_version": 9, "diagnosis_name": "synthetic"}
                    for h in range(self.admissions) for i in range(self.diagnoses_per_admission)]
        if "candidates AS" in sql:
            return []
        if "grouped_details" in sql:
            return [{"note_id": f"n{i}", "subject_id": 1, "text": "synthetic", "charttime": "2180", "note_category": "radiology",
                     "details": [{"field_name": "exam", "field_ordinal": k, "field_value": "x"} for k in range(self.details_per_note)]}
                    for i in range(min(self.notes, values["fetch_limit"]))]
        if "SELECT * FROM cohort ORDER BY" in sql:
            return [{"subject_id": s, "hadm_id": s} for s in self.population[:values["fetch_limit"]]]
        raise AssertionError("unexpected SQL in test: " + sql[:100])


@pytest.fixture
def fake_db(monkeypatch, tmp_path):
    fake = FakeDatabricks()
    monkeypatch.setenv("MCP_AUTH_MODE", "local")
    monkeypatch.setenv("MCP_TRANSPORT", "stdio")
    monkeypatch.setenv("MCP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("MCP_STATE_DSN", raising=False)
    monkeypatch.delenv("MCP_LAKEBASE_ENDPOINT", raising=False)
    for name, value in {"MCP_MAX_ROWS_PER_CALL": "100", "MCP_MAX_ROWS_PER_SESSION": "500", "MCP_MIN_CELL_COUNT": "11"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(server, "query", fake)
    monkeypatch.setattr(server.mcp, "sql", fake)
    monkeypatch.setattr(server.mcp, "local_client", lambda: CLIENT)
    return fake


def call(name, arguments):
    """Call a tool through the governed MCP layer; returns (payload, is_error)."""
    out = asyncio.run(server.mcp.call_tool(name, arguments))
    if hasattr(out, "isError"):
        return json.loads(out.content[0].text), True
    body = out[1] if isinstance(out, tuple) else out
    return (body if isinstance(body, dict) else json.loads(body[0].text)), False
