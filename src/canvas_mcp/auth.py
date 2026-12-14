import html
import re
import time
from collections import defaultdict
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mcp.server.auth.provider import AccessToken, AuthorizationCode, AuthorizationParams, RefreshToken, TokenError
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .canvas import ORIGIN, CanvasClient, CanvasError, cookie_header, http, merge_cookies, parse_json
from .config import MCP_URL, PUBLIC_URL, TRUST_PROXY
from .seal import seal, unseal

ACCESS_TTL = 3600
REFRESH_TTL = 180 * 86400
CODE_TTL = 300


class Code(AuthorizationCode):
    canvas: dict[str, Any]


class Refresh(RefreshToken):
    canvas: dict[str, Any]


class Access(AccessToken):
    canvas: dict[str, Any]


class Provider:
    def __init__(self) -> None:
        self.used_codes: dict[str, float] = {}

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = unseal("client", client_id)
        try:
            return OAuthClientInformationFull(**data, client_id=client_id) if data else None
        except ValidationError:
            return None

    async def register_client(self, client: OAuthClientInformationFull) -> None:
        client.client_id = seal("client", client.model_dump(mode="json", exclude_none=True, exclude={"client_id"}))

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        pending = seal("pending", {
            "cid": client.client_id, "ru": str(params.redirect_uri), "re": params.redirect_uri_provided_explicitly,
            "cc": params.code_challenge, "st": params.state, "sc": params.scopes, "rs": params.resource,
        }, 1800)
        return f"{PUBLIC_URL}/login?{urlencode({'pending': pending})}"

    async def load_authorization_code(self, client: OAuthClientInformationFull, code: str) -> Code | None:
        d = unseal("code", code)
        if not d or d["cid"] != client.client_id:
            return None
        return Code(code=code, scopes=d.get("sc") or [], expires_at=d["exp"], client_id=d["cid"], code_challenge=d["cc"],
                    redirect_uri=d["ru"], redirect_uri_provided_explicitly=d.get("re", True), resource=d.get("rs"), canvas=d["c"])

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, code: Code) -> OAuthToken:
        now = time.time()
        self.used_codes = {k: exp for k, exp in self.used_codes.items() if exp > now}
        if code.code in self.used_codes:
            raise TokenError("invalid_grant", "Code already used")
        self.used_codes[code.code] = now + CODE_TTL
        return issue(client.client_id, code.canvas, code.scopes, code.resource)

    async def load_refresh_token(self, client: OAuthClientInformationFull, token: str) -> Refresh | None:
        d = unseal("refresh", token)
        if not d or d["cid"] != client.client_id:
            return None
        return Refresh(token=token, client_id=d["cid"], scopes=d.get("sc") or [], expires_at=d.get("exp"), resource=d.get("rs"), canvas=d["c"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, token: Refresh, scopes: list[str]) -> OAuthToken:
        if token.canvas.get("kind") == "session":
            try:
                await CanvasClient(token.canvas["token"], session=True).get("/users/self")
            except CanvasError:
                raise TokenError("invalid_grant", "Session expired")
        return issue(client.client_id, token.canvas, scopes or token.scopes, token.resource)

    async def load_access_token(self, token: str) -> Access | None:
        d = unseal("access", token)
        if not d or (d.get("rs") and d["rs"].rstrip("/") != MCP_URL):
            return None
        return Access(token=token, client_id=d["cid"], scopes=d.get("sc") or [], expires_at=d.get("exp"), resource=d.get("rs"), canvas=d["c"])

    async def revoke_token(self, token: Any) -> None:
        pass


def issue(cid: str, creds: dict[str, Any], scopes: list[str] | None, resource: str | None) -> OAuthToken:
    data = {"cid": cid, "sc": scopes, "rs": resource, "c": creds}
    return OAuthToken(access_token=seal("access", data, ACCESS_TTL), token_type="Bearer", expires_in=ACCESS_TTL,
                      refresh_token=seal("refresh", data, REFRESH_TTL), scope=" ".join(scopes) if scopes else None)


async def password_login(username: str, password: str) -> tuple[str, str]:
    if not username or not password:
        raise CanvasError("ID and password required")
    jar: dict[str, str] = {}

    async def send(method: str, url: str, **kwargs: Any) -> httpx.Response:
        nonlocal jar
        try:
            res = await http.request(method, url, headers={"Cookie": cookie_header(jar), **kwargs.pop("headers", {})}, **kwargs)
        except httpx.HTTPError:
            raise CanvasError("Connection error")
        jar = merge_cookies(jar, res)
        return res

    login_url = f"{ORIGIN}/login/canvas"
    page = (await send("GET", login_url)).text
    form = re.search(r'<form[^>]*id="login_form"[\s\S]*?</form>', page)
    csrf = re.search(r'name="authenticity_token"\s+value="([^"]+)"|value="([^"]+)"\s+name="authenticity_token"', form[0] if form else page)
    if not csrf:
        raise CanvasError("Sign-in error")

    res = await send("POST", login_url, headers={"Origin": ORIGIN, "Referer": login_url}, data={
        "utf8": "✓", "authenticity_token": csrf[1] or csrf[2], "redirect_to_ssl": "1",
        "pseudonym_session[unique_id]": username, "pseudonym_session[password]": password, "pseudonym_session[remember_me]": "1",
    })
    landing = urljoin(ORIGIN, res.headers.get("location", ""))
    if "/login/otp" in landing:
        raise CanvasError("Two-step verification unsupported")
    if not res.is_redirect or urlsplit(landing).path.startswith("/login"):
        raise CanvasError("Invalid ID or password", 401)
    await send("GET", landing)

    if "_csrf_token" in jar:
        res = await send("POST", f"{ORIGIN}/api/v1/users/self/tokens", data={"token[purpose]": "MCP connector"}, headers={
            "Accept": "application/json", "X-CSRF-Token": unquote(jar["_csrf_token"]), "X-Requested-With": "XMLHttpRequest",
            "Origin": ORIGIN, "Referer": f"{ORIGIN}/profile/settings",
        })
        try:
            token = parse_json(res.text).get("visible_token") if res.is_success else None
        except (CanvasError, AttributeError):
            token = None
        if isinstance(token, str) and len(token) > 20:
            return "pat", token
    return "session", cookie_header(jar)


hits: dict[str, list[float]] = defaultdict(list)


def rate_limited(request: Request) -> bool:
    ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() if TRUST_PROXY else ""
    ip = ip or (request.client.host if request.client else "")
    now = time.time()
    hits[ip] = [t for t in hits[ip] if t > now - 900] + [now]
    return len(hits[ip]) > 60


def esc(s: Any) -> str:
    return html.escape(str(s or ""))


def page(body: str, status: int = 200) -> Response:
    return HTMLResponse(
        f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Sign in</title>\n{body}',
        status,
        headers={"Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"},
    )


def login_form(pending: str, redirect_uri: str, error: str = "") -> Response:
    hidden = f'<input type="hidden" name="pending" value="{esc(pending)}">'
    return page(f"""<h1>Sign in</h1>
{f"<p>{esc(error)}</p>" if error else ""}
<form method="post">{hidden}
<p><input name="username" placeholder="ID" autocomplete="username" autofocus></p>
<p><input name="password" type="password" placeholder="Password" autocomplete="current-password"></p>
<p><button>Sign in</button></p>
</form>
<form method="post">{hidden}
<p><input name="token" type="password" placeholder="Access token"></p>
<p><button>Use token</button></p>
</form>
<p>Returns to {esc(urlsplit(redirect_uri).netloc)}</p>""", 400 if error else 200)


async def login(request: Request) -> Response:
    form = await request.form() if request.method == "POST" else request.query_params
    pending = str(form.get("pending") or request.query_params.get("pending") or "")
    p = unseal("pending", pending)
    if not p:
        return page("<p>Link expired</p>", 400)
    if request.method == "GET":
        return login_form(pending, p["ru"])
    if rate_limited(request):
        return page("<p>Too many attempts</p>", 429)

    token = str(form.get("token") or "").strip()
    try:
        if token:
            await CanvasClient(token).get("/users/self")
            kind = "pat"
        else:
            kind, token = await password_login(str(form.get("username") or "").strip(), str(form.get("password") or ""))
    except CanvasError as err:
        return login_form(pending, p["ru"], str(err))
    print(f"[login] ok ({kind})", flush=True)

    code = seal("code", {"cid": p["cid"], "ru": p["ru"], "re": p.get("re", True), "cc": p["cc"], "sc": p.get("sc"), "rs": p.get("rs"),
                         "c": {"url": ORIGIN, "token": token, "kind": kind}}, CODE_TTL)
    u = urlsplit(p["ru"])
    q = parse_qsl(u.query, keep_blank_values=True) + [("code", code)] + ([("state", p["st"])] if p.get("st") else [])
    return RedirectResponse(urlunsplit(u._replace(query=urlencode(q))), 302)
