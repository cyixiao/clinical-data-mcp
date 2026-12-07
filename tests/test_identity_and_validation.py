import asyncio
import json
import logging

import pytest

from clinical_data_mcp import gateway, governance, server
from conftest import call


@pytest.mark.parametrize("mode", ["gateway", "databricks-app"])
def test_hosted_modes_never_fall_back_to_the_server_identity(monkeypatch, mode):
    monkeypatch.setenv("MCP_AUTH_MODE", mode)
    monkeypatch.setattr(server, "local_workspace", lambda: "server-identity")
    with pytest.raises(governance.PolicyError):
        server.workspace()
    token = governance.CURRENT_CLIENT.set("user-client")
    try:
        assert server.workspace() == "user-client"
    finally:
        governance.CURRENT_CLIENT.reset(token)


def test_local_mode_uses_the_cli_profile(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_MODE", "local")
    monkeypatch.setattr(server, "local_workspace", lambda: "profile-client")
    assert server.workspace() == "profile-client"


def _asgi_status(app, headers):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    asyncio.run(app({"type": "http", "headers": headers, "method": "POST", "path": "/mcp"}, receive, send))
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


async def _unreachable(scope, receive, send):
    raise AssertionError("request must not reach the MCP application")


def test_gateway_rejects_failed_identity_check_and_logs_reason(monkeypatch, tmp_path, caplog):
    config = tmp_path / "gateway.json"
    config.write_text(json.dumps({"url": "https://mcp.example.org/mcp",
                                  "oauth": {"workspace_host": "https://workspace.example", "roles": {"a@example.org": "admin"}}}))
    monkeypatch.setenv("MCP_GATEWAY_CONFIG", str(config))

    def failing_identity(token, settings, sql):
        raise RuntimeError("Databricks query failed: warehouse not found")

    monkeypatch.setattr(gateway, "oauth_identity", failing_identity)
    with caplog.at_level(logging.WARNING):
        status = _asgi_status(gateway.GatewayAuth(_unreachable, sql=object()), [(b"authorization", b"Bearer secret-token")])
    assert status == 401
    assert "warehouse not found" in caplog.text and "secret-token" not in caplog.text


def test_gateway_without_configuration_returns_503(monkeypatch, caplog):
    monkeypatch.setenv("MCP_GATEWAY_CONFIG", "/nonexistent/gateway.json")
    with caplog.at_level(logging.ERROR):
        assert _asgi_status(gateway.GatewayAuth(_unreachable, sql=object()), []) == 503
    assert "FileNotFoundError" in caplog.text


@pytest.mark.parametrize("tool,arguments", [
    ("search_patient_notes", {"subject_id": 1, "start_date": "2200-13-40"}),
    ("get_cohort_overview", {"start_date": "2200-02-30"}),
])
def test_impossible_dates_get_a_clear_message(fake_db, tool, arguments):
    out, error = call(tool, arguments)
    assert error and "valid calendar date" in out["error"]


def test_unknown_comparison_filter_gets_a_clear_message(fake_db):
    out, error = call("compare_cohorts", {"cohort_a": {"diagnosis": "x"}, "cohort_b": {"gender": "M"}})
    assert error and "search_cohort filter names" in out["error"]


def test_unexpected_argument_is_rejected(fake_db):
    out, error = call("search_patient_notes", {"subject_id": 1, "unexpected": 1})
    assert error and "Unexpected tool arguments" in out["error"]
