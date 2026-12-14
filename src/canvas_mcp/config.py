import os

PORT = int(os.environ.get("PORT", 8787))
HOST = os.environ.get("HOST", "0.0.0.0")
PUBLIC_URL = os.environ.get("PUBLIC_URL", f"http://localhost:{PORT}").rstrip("/")
MCP_URL = f"{PUBLIC_URL}/mcp"
CANVAS_URL = "https://myetl.snu.ac.kr"
TRUST_PROXY = os.environ.get("TRUST_PROXY") == "1"
SESSION_FILE = "/data/sessions.bin"
