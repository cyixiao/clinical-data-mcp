import argparse
import hmac
import json
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
from databricks.sdk import WorkspaceClient
from databricks.sdk.oauth import OAuthClient
from databricks.sdk.service.catalog import McpServiceUserMappedCredentialLogin


class IdentityMismatch(RuntimeError):
    pass


def verify_identity(workspace, service):
    expected = workspace.current_user.me().user_name
    response = httpx.post(workspace.config.host + "/ai-gateway/mcp-services/" + service.removeprefix("mcp-services/"),
        headers={**workspace.config.authenticate(), "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "search_icd_codes", "arguments": {"disease_name": "heart failure", "limit": 1}}}, timeout=90)
    response.raise_for_status()
    result = response.json().get("result", {})
    data = result.get("structuredContent") or {}
    if not data:
        for item in result.get("content", []):
            if item.get("type") == "text":
                try:
                    data = json.loads(item["text"])
                except (ValueError, KeyError):
                    continue
                if isinstance(data, dict) and data.get("access"):
                    break
    access = data.get("access", {}) if isinstance(data, dict) else {}
    if not access.get("authorization") or not access.get("database_identity"):
        raise RuntimeError("The MCP server did not return a verified SQL identity.")
    if access["authorization"] != "user_oauth" or access["database_identity"].lower() != expected.lower():
        raise IdentityMismatch("The MCP SQL identity did not match the signed-in Databricks user.")
    return expected


def confirm_sign_in(workspace, service):
    try:
        return verify_identity(workspace, service)
    except IdentityMismatch:
        workspace.ai_gateway.delete_mcp_service_user_mapped_credential(name="mcp-services/" + service.removeprefix("mcp-services/"))
        raise
    except Exception as error:
        raise RuntimeError("Sign-in was saved, but SQL identity verification could not finish. Check the service connection and permissions, then verify before using it.") from error


def sign_in(workspace, service, client_id="databricks-cli", port=8020):
    redirect = f"http://localhost:{port}"
    consent = OAuthClient.from_host(workspace.config.host, client_id, redirect,
                                   scopes=["sql", "offline_access"]).initiate_consent()
    details = consent.as_dict()
    callback = {}

    class Callback(BaseHTTPRequestHandler):
        def do_GET(self):
            values = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            valid = hmac.compare_digest(values.get("state", ""), details["state"])
            valid &= values.get("iss", workspace.config.host + "/oidc") == workspace.config.host + "/oidc"
            if valid:
                callback.update(values)
            self.send_response(200 if valid else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Sign-in received. Check the terminal for completion." if valid else b"Invalid sign-in callback.")

        def log_message(self, *args):
            pass

    with HTTPServer(("localhost", port), Callback) as listener:
        listener.timeout = 1
        print("Open this URL to sign in with the same Databricks account:", flush=True)
        print(consent.authorization_url, flush=True)
        deadline = time.monotonic() + 300
        while not callback and time.monotonic() < deadline:
            listener.handle_request()
    if not callback.get("code"):
        raise RuntimeError("Sign-in was not completed. No MCP credential was saved.")
    result = workspace.ai_gateway.create_mcp_service_user_mapped_credential(
        name="mcp-services/" + service.removeprefix("mcp-services/"),
        login=McpServiceUserMappedCredentialLogin(options={
            "authorization_code": callback["code"], "pkce_verifier": details["verifier"],
            "oauth_redirect_uri": redirect}))
    confirm_sign_in(workspace, service)
    print("Provider sign-in status:", result.provisioning_info.state.value, flush=True)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--service", required=True)
    parser.add_argument("--profile")
    parser.add_argument("--client-id", default="databricks-cli")
    parser.add_argument("--port", type=int, default=8020)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    workspace = WorkspaceClient(profile=args.profile)
    if args.verify_only:
        print("Verified SQL user:", confirm_sign_in(workspace, args.service))
    else:
        sign_in(workspace, args.service, args.client_id, args.port)
