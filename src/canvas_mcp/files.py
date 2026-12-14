import secrets
import time
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse

from .canvas import CanvasClient
from .config import PUBLIC_URL
from .content import open_url

TTL = 3600
_links: dict[str, dict[str, Any]] = {}


def make_link(c: CanvasClient, file_id: str, name: str) -> tuple[str, str]:
    now = time.time()
    for k in [k for k, v in _links.items() if v["exp"] < now]:
        del _links[k]
    key = secrets.token_urlsafe(16)
    _links[key] = {"exp": now + TTL, "token": c.token, "session": c.session is not None, "file_id": file_id}
    expires = datetime.fromtimestamp(now + TTL, timezone.utc).isoformat(timespec="seconds")
    return f"{PUBLIC_URL}/f/{key}/{quote(name or 'file', safe='')}", expires


def get_link(key: str) -> dict[str, Any] | None:
    e = _links.get(key)
    return e if e and e["exp"] > time.time() else None


async def serve_file(request: Request) -> Response:
    e = get_link(request.path_params["id"])
    if not e:
        return PlainTextResponse("Link expired", 410)
    c = CanvasClient(e["token"], e["session"])
    stack = AsyncExitStack()
    try:
        f = await c.get(f"/files/{e['file_id']}")
        res, _ = await stack.enter_async_context(open_url(f["url"], c.auth_headers))
        if not res.is_success:
            raise RuntimeError
    except Exception:
        await stack.aclose()
        return PlainTextResponse("Download failed", 502)
    name = f.get("display_name") or "file"
    ascii_name = "".join(ch if 32 <= ord(ch) < 127 and ch != '"' else "_" for ch in name)
    headers = {
        "Content-Disposition": f"inline; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}",
        "Content-Security-Policy": "sandbox",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store",
    }
    return StreamingResponse(res.aiter_bytes(), media_type=f.get("content-type") or "application/octet-stream", headers=headers, background=BackgroundTask(stack.aclose))
