import asyncio
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from .config import CANVAS_URL, SESSION_FILE
from .seal import seal, unseal

ORIGIN = CANVAS_URL
REMEMBER = "pseudonym_credentials"
http = httpx.AsyncClient(timeout=20, headers={"User-Agent": "Mozilla/5.0 (compatible; canvas-mcp/1.0)"})


class CanvasError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def origin_of(url: str) -> str:
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}".lower()


def parse_json(text: str) -> Any:
    try:
        return json.loads(text.removeprefix("while(1);"))
    except ValueError:
        raise CanvasError("Sign-in error", 401)


def query(params: dict[str, Any]) -> str:
    pairs = []
    for k, v in params.items():
        if isinstance(v, list):
            pairs += [(k if k.endswith("[]") else f"{k}[]", str(x)) for x in v]
        elif isinstance(v, bool):
            pairs.append((k, str(v).lower()))
        elif v not in (None, ""):
            pairs.append((k, str(v)))
    return f"?{urlencode(pairs)}" if pairs else ""


def set_cookies(res: httpx.Response) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for line in res.headers.get_list("set-cookie"):
        pair, _, attrs = line.partition(";")
        name, _, value = pair.partition("=")
        expired = not value.strip() or re.search(r"max-age=0\b|expires=[^;]*19[67]\d", attrs, re.I)
        out[name.strip()] = None if expired else value.strip()
    return out


def merge_cookies(cookies: dict[str, str], res: httpx.Response) -> dict[str, str]:
    return {k: v for k, v in {**cookies, **set_cookies(res)}.items() if v is not None}


def cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


class Session:
    def __init__(self, cookies: dict[str, str], used: float):
        self.cookies, self.used, self.version = cookies, used, 0
        self.lock = asyncio.Lock()

    def absorb(self, res: httpx.Response, since: int) -> None:
        self.used = time.time()
        updates = set_cookies(res)
        if not updates or (since != self.version and not updates.get(REMEMBER)):
            return
        cookies = merge_cookies(self.cookies, res)
        if cookies != self.cookies:
            self.cookies, self.version = cookies, self.version + 1
            save_sessions()

    async def revive(self, since: int) -> bool:
        async with self.lock:
            if self.version != since:
                return True
            if REMEMBER not in self.cookies:
                return False
            try:
                res = await http.get(f"{ORIGIN}/", headers={"Cookie": cookie_header(self.cookies), "Accept": "text/html"})
            except httpx.HTTPError:
                return False
            self.absorb(res, since)
            login = urlsplit(res.headers.get("location", "")).path.startswith("/login")
            return res.status_code < 400 and not login and self.version != since


_sessions: dict[str, Session] | None = None


def get_session(cookies: str) -> Session:
    global _sessions
    if _sessions is None:
        try:
            data = unseal("websessions", Path(SESSION_FILE).read_text().strip()) or {}
        except OSError:
            data = {}
        _sessions = {k: Session(s["c"], s["t"]) for k, s in data.get("s", {}).items()}
    key = hashlib.sha256(f"{ORIGIN}\n{cookies}".encode()).hexdigest()[:32]
    if key not in _sessions:
        _sessions[key] = Session(dict(p.strip().split("=", 1) for p in cookies.split(";") if "=" in p), time.time())
        save_sessions()
    return _sessions[key]


def save_sessions() -> None:
    cutoff = time.time() - 30 * 86400
    kept = {k: {"c": s.cookies, "t": int(s.used)} for k, s in (_sessions or {}).items() if s.used > cutoff}
    try:
        Path(SESSION_FILE + ".tmp").write_text(seal("websessions", {"s": kept}))
        os.replace(SESSION_FILE + ".tmp", SESSION_FILE)
    except OSError:
        pass


class CanvasClient:
    def __init__(self, token: str, session: bool = False):
        self.token = token
        self.session = get_session(token) if session else None

    @property
    def auth_headers(self) -> dict[str, str]:
        return {"Cookie": cookie_header(self.session.cookies)} if self.session else {"Authorization": f"Bearer {self.token}"}

    async def _send(self, url: str) -> tuple[httpx.Response, int]:
        version = self.session.version if self.session else 0
        try:
            res = await http.get(url, headers={**self.auth_headers, "Accept": "application/json"})
        except httpx.HTTPError:
            raise CanvasError("Connection error")
        if self.session:
            self.session.absorb(res, version)
        return res, version

    async def request(self, url: str) -> httpx.Response:
        if origin_of(url) != ORIGIN:
            raise CanvasError("URL not allowed")
        res, version = await self._send(url)
        if res.status_code == 401 and self.session and await self.session.revive(version):
            res, _ = await self._send(url)
        if not res.is_success:
            raise CanvasError(f"Canvas API {res.status_code} {res.reason_phrase}", res.status_code)
        return res

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return parse_json((await self.request(f"{ORIGIN}/api/v1{path}{query(params or {})}")).text)

    async def list(self, path: str, params: dict[str, Any] | None = None, limit: int = 50) -> list[Any]:
        items: list[Any] = []
        url = f"{ORIGIN}/api/v1{path}{query({'per_page': min(100, limit), **(params or {})})}"
        while url and len(items) < limit:
            res = await self.request(url)
            page = parse_json(res.text)
            if isinstance(page, dict):
                page = next((v for v in page.values() if isinstance(v, list)), [])
            if not page:
                break
            items += page
            m = re.search(r'<([^>]+)>;\s*rel="next"', res.headers.get("link", ""))
            url = m[1] if m else None
        return items[:limit]
