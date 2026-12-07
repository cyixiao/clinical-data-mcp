import hashlib
import hmac
import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from anyio import to_thread
from databricks.sdk import WorkspaceClient
from databricks.sdk.core import Config
from databricks.sdk.credentials_provider import credentials_strategy
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

log = logging.getLogger("clinical_data_mcp.gateway")


def configuration():
    settings = json.loads(Path(os.environ["MCP_GATEWAY_CONFIG"]).read_text())
    address = urlsplit(settings["url"])
    if address.scheme != "https" or not address.hostname or address.path != "/mcp" or address.query or address.fragment or address.username:
        raise ValueError("The gateway server URL must be an HTTPS /mcp endpoint.")
    clients = settings.get("clients", [])
    oauth = settings.get("oauth")
    if not (clients or oauth) or len({c["token_sha256"] for c in clients}) != len(clients):
        raise ValueError("Gateway credentials must be present and unique.")
    if oauth:
        host = urlsplit(oauth["workspace_host"])
        if host.scheme != "https" or not host.hostname or host.path not in {"", "/"} or host.query or host.fragment or host.username:
            raise ValueError("OAuth requires a trusted HTTPS Databricks workspace host.")
        if not oauth.get("roles") or any(role not in {"admin", "researcher", "physician"} for role in oauth["roles"].values()):
            raise ValueError("OAuth requires explicit user roles.")
    for client in clients:
        if client["role"] not in {"admin", "researcher", "physician"}:
            raise ValueError("Unsupported gateway role.")
        if len(client["token_sha256"]) != 64 or not client["profile"] or not client["database_user"]:
            raise ValueError("Each gateway credential needs a profile and pinned database identity.")
        if type(client["expires_at"]) not in {int, float}:
            raise ValueError("Gateway credentials require an expiry time.")
    return settings


class GatewayAuth:
    def __init__(self, app, sql=None):
        self.app, self.sql = app, sql

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        authorization = headers.get(b"authorization", b"").decode("latin-1")
        scheme, _, token = authorization.partition(" ")
        client = None
        try:
            settings = configuration()
            hashed = hashlib.sha256(token.encode()).hexdigest()
            if scheme.lower() == "bearer" and token:
                client = next((c for c in settings.get("clients", []) if hmac.compare_digest(c["token_sha256"], hashed)
                               and c["expires_at"] > time.time()), None)
        except (OSError, KeyError, TypeError, ValueError) as error:
            log.error("Gateway configuration could not be loaded: %s", type(error).__name__)
            response = JSONResponse({"error": "Authentication configuration is unavailable."}, status_code=503)
            return await response(scope, receive, send)
        if client is None:
            if scheme.lower() == "bearer" and token and settings.get("oauth") and self.sql:
                try:
                    scope.setdefault("state", {})["oauth_identity"] = await to_thread.run_sync(oauth_identity, token, settings["oauth"], self.sql)
                except Exception as error:
                    # The check only runs SELECT current_user(); its errors carry no clinical data or tokens.
                    log.warning("OAuth identity check failed (%s): %s", type(error).__name__, str(error)[:300])
                else:
                    return await self.app(scope, receive, send)
            response = JSONResponse({"error": "Authentication required."}, status_code=401,
                                    headers={"WWW-Authenticate": 'Bearer realm="clinical-data-mcp"'})
            return await response(scope, receive, send)
        scope.setdefault("state", {})["gateway_client"] = dict(client)
        return await self.app(scope, receive, send)


def oauth_identity(token, settings, sql):
    from .governance import PolicyError

    @credentials_strategy("mcp-user-oauth", ["host"])
    def credentials(config):
        return lambda: {"Authorization": "Bearer " + token}

    client = WorkspaceClient(config=Config(host=settings["workspace_host"], auth_type="mcp-user-oauth",
        credentials_strategy=credentials, retry_timeout_seconds=15, http_timeout_seconds=15))
    user = sql("SELECT current_user() AS user_name", {}, client=client)[0]["user_name"]
    roles = {name.lower(): role for name, role in settings["roles"].items()}
    role = roles.get(user.lower())
    if role is None:
        raise PolicyError("This Databricks user has no assigned MCP role.")
    return {"user": user, "role": role, "credential_type": "user_oauth", "client": client}


def identity(request, sql):
    from .governance import PolicyError

    delegated = getattr(request.state, "oauth_identity", None) if request is not None else None
    if delegated is not None:
        return delegated
    settings = getattr(request.state, "gateway_client", None) if request is not None else None
    if settings is None:
        raise PolicyError("A verified gateway credential is required.")
    config = Config(profile=settings["profile"], config_file=os.environ["MCP_GATEWAY_CREDENTIALS"],
                    auth_type="oauth-m2m", retry_timeout_seconds=30, http_timeout_seconds=30)
    client = WorkspaceClient(config=config)
    user = sql("SELECT current_user() AS user_name", {}, client=client)[0]["user_name"]
    if user.lower() != settings["database_user"].lower():
        raise PolicyError("The database identity does not match the gateway credential.")
    return {"user": user, "role": settings["role"], "credential_type": "gateway_service", "client": client}


def application(mcp):
    settings = configuration()
    address = urlsplit(settings["url"])
    mcp.settings.stateless_http = True
    mcp.settings.json_response = True
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[address.netloc, "localhost:*", "127.0.0.1:*"],
        allowed_origins=[f"https://{address.netloc}"],
    )
    app = mcp.streamable_http_app()
    app.add_middleware(GatewayAuth, sql=getattr(mcp, "sql", None))
    return app
