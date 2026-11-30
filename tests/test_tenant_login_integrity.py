import asyncio

import pytest
from fastapi import FastAPI, HTTPException

import rental.tenant_login_security_router as secure
from rental.auth_metrics import router as pre_tenant_router
from rental.tenant_router import router as historical_tenant_router


def test_retired_tenant_login_is_the_only_runtime_match():
    app = FastAPI()
    app.include_router(pre_tenant_router, prefix="/api")
    app.include_router(historical_tenant_router, prefix="/api")

    matches = [r for r in app.routes
               if getattr(r, "path", None) == "/api/tenant/login"
               and "POST" in getattr(r, "methods", set())]
    assert [r.name for r in matches] == ["secure_tenant_login"]


def test_tenant_login_answers_gone():
    with pytest.raises(HTTPException) as exc:
        asyncio.run(secure.secure_tenant_login())
    assert exc.value.status_code == 410
