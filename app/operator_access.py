"""Operator access on the existing HTTPS workspace origin."""

import hmac
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from fastapi.security import HTTPBasic


_basic = HTTPBasic(auto_error=False, realm="EDGE Intel")
_webhook_paths = {"/webhook/tradingview", "/api/tradedesk/lifecycle"}
_public_files = {"/health", "/manifest.webmanifest", "/service-worker.js"}


def require_operator(password: str):
    async def authorize(request: Request) -> None:
        path = request.url.path
        if request.method == "POST" and path in _webhook_paths:
            return
        if request.method in {"GET", "HEAD"} and path in _public_files:
            return
        credentials = await _basic(request)
        if credentials:
            username_ok = hmac.compare_digest(credentials.username.encode(), b"operator")
            password_ok = hmac.compare_digest(credentials.password.encode(), password.encode())
        if not credentials or not (username_ok and password_ok):
            raise HTTPException(401, "operator_authentication_required", headers={
                "WWW-Authenticate": 'Basic realm="EDGE Intel"',
                "Cache-Control": "no-store",
            })
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            fetch_site = request.headers.get("sec-fetch-site")
            try:
                same_origin_host = origin is None or urlsplit(origin).netloc == request.url.netloc
            except ValueError:
                same_origin_host = False
            if fetch_site not in (None, "same-origin", "none") or not same_origin_host:
                raise HTTPException(403, "operator_request_origin_forbidden")

    return authorize
