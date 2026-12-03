import os

from .server import mcp


def main():
    if os.environ.get("MCP_AUTH_MODE") == "gateway":
        import uvicorn
        from .gateway import application

        uvicorn.run(application(mcp), host=mcp.settings.host, port=mcp.settings.port)
        return
    mcp.run(transport=os.environ.get("MCP_TRANSPORT", "stdio"))


if __name__ == "__main__":
    main()
