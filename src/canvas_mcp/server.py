import logging

import uvicorn
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations

from .auth import Provider, login
from .config import HOST, MCP_URL, PORT, PUBLIC_URL
from .files import serve_file
from .tools import TOOLS

INSTRUCTIONS = """Read-only access to the user's Canvas LMS account.
Start with list_courses to find course IDs. Lecture material usually lives in modules (list_modules), pages (get_page) and files (list_files).
To read a file (PDF, slides, Word, Excel…) use read_file; to open any link found in Canvas content use fetch_url — you cannot open Canvas links yourself because they need the user's login. When the user wants the original file, give them the download link from get_file or read_file (it is for the user's browser; you cannot open it yourself).
For "what is due" questions use list_planner_items or get_todo. Dates are ISO 8601 in UTC; convert to the user's time zone (get_profile) when presenting them."""

logging.getLogger("httpx").setLevel(logging.WARNING)

mcp = MCPServer(
    name="canvas-lms",
    version="1.0.0",
    instructions=INSTRUCTIONS,
    log_level="WARNING",
    auth_server_provider=Provider(),
    auth=AuthSettings(
        issuer_url=PUBLIC_URL,
        resource_server_url=MCP_URL,
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(enabled=True),
    ),
)
for fn, name, description, open_world in TOOLS:
    hints = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=open_world)
    mcp.add_tool(fn, name=name, description=description, annotations=hints, structured_output=False)
mcp.custom_route("/health", ["GET"])(lambda _: JSONResponse({"ok": True}))
mcp.custom_route("/login", ["GET", "POST"])(login)
mcp.custom_route("/f/{id}/{name:path}", ["GET"])(serve_file)


def main() -> None:
    app = mcp.streamable_http_app(json_response=True, stateless_http=True, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))
    app = CORSMiddleware(app, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"], expose_headers=["Mcp-Session-Id"])
    print(f"Listening on {HOST}:{PORT}, public URL {MCP_URL}", flush=True)
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
