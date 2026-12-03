import hashlib
import hmac
import json
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from databricks.sdk import WorkspaceClient
from databricks.sdk.core import Config
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse


def configuration():
    settings = json.loads(Path(os.environ["MCP_GATEWAY_CONFIG"]).read_text())
    address = urlsplit(settings["url"])
    if address.scheme != "https" or not address.hostname or address.path != "/mcp" or address.query or address.fragment or address.username:
        raise ValueError("The gateway server URL must be an HTTPS /mcp endpoint.")
    clients = settings["clients"]
    if not clients or len({c["token_sha256"] for c in clients}) != len(clients):
        raise ValueError("Gateway credentials must be present and unique.")
    for client in clients:
        if client["role"] not in {"admin", "researcher", "physician"}:
            raise ValueError("Unsupported gateway role.")
        if len(client["token_sha256"]) != 64 or not client["profile"] or not client["database_user"]:
            raise ValueError("Each gateway credential needs a profile and pinned database identity.")
        if type(client["expires_at"]) not in {int, float}:
            raise ValueError("Gateway credentials require an expiry time.")
    return settings


class GatewayAuth:
    def __init__(self, app):
        self.app = app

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
                client = next((c for c in settings["clients"] if hmac.compare_digest(c["token_sha256"], hashed)
                               and c["expires_at"] > time.time()), None)
        except (OSError, KeyError, TypeError, ValueError):
            response = JSONResponse({"error": "Authentication configuration is unavailable."}, status_code=503)
            return await response(scope, receive, send)
        if client is None:
            response = JSONResponse({"error": "Authentication required."}, status_code=401,
                                    headers={"WWW-Authenticate": 'Bearer realm="clinical-data-mcp"'})
            return await response(scope, receive, send)
        scope.setdefault("state", {})["gateway_client"] = dict(client)
        return await self.app(scope, receive, send)


def identity(request, sql):
    from .governance import PolicyError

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
    app.add_middleware(GatewayAuth)
    return app
