"""Admin website session cookie: httpOnly, only honoured with the client header."""
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from rental.admin_cookie_session import (
    COOKIE_NAME, AdminCookieAuthMiddleware, clear_admin_cookie, finish_admin_login,
)


def _app():
    app = FastAPI()
    app.add_middleware(AdminCookieAuthMiddleware)

    @app.post("/api/login")
    async def login(request: Request, response: Response):
        return finish_admin_login(request, response, {"step": "complete", "token": "tok123"})

    @app.get("/api/whoami")
    async def whoami(request: Request):
        return {"auth": request.headers.get("authorization", "")}

    @app.post("/api/logout")
    async def logout(request: Request, response: Response):
        clear_admin_cookie(request, response)
        return {"ok": True}

    return app


W = {"X-Requested-With": "rhr-admin"}


def test_web_login_moves_token_to_httponly_cookie():
    c = TestClient(_app(), base_url="https://testserver")
    r = c.post("/api/login", headers=W)
    assert "token" not in r.json() and r.json()["session"] == "cookie"
    cookie = r.headers["set-cookie"].lower()
    for attr in ("httponly", "secure", "samesite=strict", "path=/api"):
        assert attr in cookie
    assert c.get("/api/whoami", headers=W).json()["auth"] == "Bearer tok123"


def test_cookie_ignored_without_client_header():
    c = TestClient(_app(), base_url="https://testserver")
    c.post("/api/login", headers=W)
    assert c.get("/api/whoami").json()["auth"] == ""


def test_app_login_keeps_bearer_token_in_body():
    c = TestClient(_app(), base_url="https://testserver")
    r = c.post("/api/login")
    assert r.json()["token"] == "tok123" and "set-cookie" not in r.headers


def test_explicit_authorization_header_wins():
    c = TestClient(_app(), base_url="https://testserver")
    c.post("/api/login", headers=W)
    assert c.get("/api/whoami", headers={**W, "Authorization": "Bearer other"}).json()["auth"] == "Bearer other"


def test_logout_clears_cookie():
    c = TestClient(_app(), base_url="https://testserver")
    c.post("/api/login", headers=W)
    c.post("/api/logout", headers=W)
    assert COOKIE_NAME not in c.cookies
