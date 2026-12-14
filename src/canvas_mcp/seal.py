import base64
import json
import os
import time
from functools import cache
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

PREFIX = {"client": "cmc_", "pending": "cmp_", "code": "cmx_", "access": "cma_", "refresh": "cmr_", "websessions": "cmw_"}
SECRET = os.environ.get("SERVER_SECRET")
if not SECRET:
    print("SERVER_SECRET not set", flush=True)
    SECRET = os.urandom(32).hex()


@cache
def _aead(purpose: str) -> AESGCM:
    return AESGCM(HKDF(hashes.SHA256(), 32, b"canvas-mcp", purpose.encode()).derive(SECRET.encode()))


def seal(purpose: str, data: dict[str, Any], ttl: int | None = None) -> str:
    if ttl:
        data = {**data, "exp": int(time.time()) + ttl}
    iv = os.urandom(12)
    ct = _aead(purpose).encrypt(iv, json.dumps(data, separators=(",", ":")).encode(), None)
    return PREFIX[purpose] + base64.urlsafe_b64encode(iv + ct).rstrip(b"=").decode()


def unseal(purpose: str, value: str | None) -> dict[str, Any] | None:
    prefix = PREFIX[purpose]
    if not value or not value.startswith(prefix):
        return None
    raw = value[len(prefix):]
    try:
        raw = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        data = json.loads(_aead(purpose).decrypt(raw[:12], raw[12:], None))
    except Exception:
        return None
    return None if data.get("exp", float("inf")) < time.time() else data
