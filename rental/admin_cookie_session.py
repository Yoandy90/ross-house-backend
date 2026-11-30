"""Admin website session in an httpOnly cookie.

The admin website used to keep its bearer token in a cookie that JavaScript
could read, so any script injected into an admin page could steal the session.
Now, when the website signs in (it marks its requests with
``X-Requested-With: rhr-admin``), the token goes into an httpOnly, Secure,
SameSite=Strict cookie scoped to ``/api`` and is left out of the JSON body.

``AdminCookieAuthMiddleware`` turns that cookie back into the usual
``Authorization: Bearer`` header, so every existing auth check (auth_admin,
auth_marketplace, session revocation) keeps working unchanged. The cookie is
only honoured on requests that carry the ``X-Requested-With`` header: a
cross-site page cannot add that header without a CORS preflight, which the CORS
allow-list refuses, so the cookie cannot be used for CSRF.

The mobile app keeps sending its bearer token as before.
"""
from fastapi import Request, Response

COOKIE_NAME = "rhr_admin_session"
CLIENT_HEADER = "x-requested-with"
CLIENT_VALUE = "rhr-admin"
COOKIE_PATH = "/api"


def is_cookie_client(request: Request) -> bool:
    return request.headers.get(CLIENT_HEADER, "").lower() == CLIENT_VALUE


def _is_https(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "") or request.url.scheme
    return proto.split(",")[0].strip().lower() == "https"


def finish_admin_login(request: Request, response: Response, payload: dict) -> dict:
    """For the website: move the token from the body into the httpOnly cookie."""
    token = payload.get("token")
    if not token or not is_cookie_client(request):
        return payload
    from rental.shared import SESSION_TTL_DAYS
    response.set_cookie(
        COOKIE_NAME, token,
        max_age=int(SESSION_TTL_DAYS) * 86400,
        path=COOKIE_PATH, httponly=True, secure=_is_https(request), samesite="strict",
    )
    body = dict(payload)
    body.pop("token", None)
    body["session"] = "cookie"
    return body


def clear_admin_cookie(request: Request, response: Response) -> None:
    if COOKIE_NAME in request.cookies:
        response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH, secure=_is_https(request),
                               httponly=True, samesite="strict")


class AdminCookieAuthMiddleware:
    """Pure ASGI middleware: cookie -> Authorization header (see module doc)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            headers = scope.get("headers") or []
            names = {k.lower() for k, _ in headers}
            if b"authorization" not in names:
                marked = any(k.lower() == CLIENT_HEADER.encode() and v.decode("latin-1").lower() == CLIENT_VALUE
                             for k, v in headers)
                token = _cookie_value(headers, COOKIE_NAME) if marked else None
                if token:
                    scope = dict(scope)
                    scope["headers"] = list(headers) + [(b"authorization", f"Bearer {token}".encode("latin-1"))]
        await self.app(scope, receive, send)


def _cookie_value(headers, name: str):
    for k, v in headers:
        if k.lower() != b"cookie":
            continue
        for part in v.decode("latin-1").split(";"):
            key, _, value = part.strip().partition("=")
            if key == name and value:
                return value
    return None
