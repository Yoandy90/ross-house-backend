"""Xcel customer tokens are encrypted at rest, kept out of the audit log, and
tenants never see invented consumption data."""
import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.fernet import Fernet

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from rental import xcel_energy_router as xer  # noqa: E402
from rental.pii_crypto import decrypt_field  # noqa: E402


class Coll:
    def __init__(self, one=None, docs=None):
        self.one = one
        self.docs = docs or []
        self.inserts = []
        self.updates = []

    async def find_one(self, *a, **k):
        return self.one

    async def insert_one(self, doc):
        self.inserts.append(doc)
        return MagicMock(inserted_id="new-id")

    async def update_one(self, filt, update, upsert=False):
        self.updates.append(update)
        return MagicMock()

    def find(self, *a, **k):
        docs = list(self.docs)

        class Cursor:
            def sort(self, *a, **k):
                return self

            def limit(self, *a, **k):
                return self

            def __aiter__(self):
                self._it = iter(docs)
                return self

            async def __anext__(self):
                try:
                    return next(self._it)
                except StopIteration:
                    raise StopAsyncIteration

        return Cursor()


class DB:
    def __init__(self, **colls):
        self._colls = colls

    def __getattr__(self, name):
        return self._colls.setdefault(name, Coll())


@pytest.fixture(autouse=True)
def vault_key(monkeypatch):
    monkeypatch.setenv("VAULT_ENCRYPTION_KEY", Fernet.generate_key().decode())


def run(coro):
    return asyncio.run(coro)


def test_seal_and_open_tokens_with_legacy_plaintext():
    sealed = xer._seal_token("live-access")
    assert sealed.startswith("enc:v1:") and "live-access" not in sealed
    opened = xer._open_tokens({"access_token": sealed, "refresh_token": "legacy-plain"})
    assert opened == {"access_token": "live-access", "refresh_token": "legacy-plain"}
    assert xer._seal_token("") is None and xer._seal_token(None) is None


def test_token_response_is_redacted_for_audit_log():
    body = json.dumps({"access_token": "AAA", "refresh_token": "RRR", "expires_in": 3600,
                       "resourceURI": "https://x/Subscription/9"})
    red = xer._redact_token_response(body)
    assert "AAA" not in red and "RRR" not in red
    assert json.loads(red)["expires_in"] == 3600
    form = xer._redact_token_response("access_token=AAA&refresh_token=RRR&token_type=Bearer")
    assert "AAA" not in form and "RRR" not in form and "token_type=Bearer" in form
    assert xer._redact_token_response("") == ""


def test_manual_connection_stores_encrypted_tokens(monkeypatch):
    db = DB(properties=Coll(one={"_id": "p1", "address": "1 Main"}), xcel_connections=Coll(one=None))
    monkeypatch.setattr(xer, "get_db", lambda: db)
    monkeypatch.setattr(xer, "auth_admin", AsyncMock(return_value={"email": "a@x"}))
    req = MagicMock()
    req.json = AsyncMock(return_value={"property_id": "p1", "access_token": "ACC", "refresh_token": "REF"})
    run(xer.xcel_manual_connection(req))
    doc = db.xcel_connections.inserts[0]
    assert doc["access_token"].startswith("enc:v1:") and doc["refresh_token"].startswith("enc:v1:")
    assert decrypt_field(doc["access_token"]) == "ACC" and decrypt_field(doc["refresh_token"]) == "REF"


def test_refresh_sends_plain_token_and_stores_encrypted(monkeypatch):
    conns = Coll()
    db = DB(xcel_connections=conns)
    monkeypatch.setattr(xer, "get_db", lambda: db)
    sent = {}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, data=None, **k):
            sent.update(data)
            resp = MagicMock(status_code=200)
            resp.json = lambda: {"access_token": "NEW-ACC", "refresh_token": "NEW-REF", "expires_in": 3600}
            return resp

    monkeypatch.setattr(xer.httpx, "AsyncClient", Client)
    conn = {"_id": "c1", "access_token": xer._seal_token("OLD"), "refresh_token": xer._seal_token("OLD-REF"),
            "access_token_expires_at": 0}
    out = run(xer._refresh_token_if_needed(conn))
    assert sent["refresh_token"] == "OLD-REF"
    assert out["access_token"] == "NEW-ACC" and out["refresh_token"] == "NEW-REF"
    stored = conns.updates[0]["$set"]
    assert stored["access_token"].startswith("enc:v1:") and decrypt_field(stored["access_token"]) == "NEW-ACC"
    assert decrypt_field(stored["refresh_token"]) == "NEW-REF"


def test_fresh_encrypted_connection_is_returned_readable(monkeypatch):
    monkeypatch.setattr(xer, "get_db", lambda: DB())
    conn = {"_id": "c1", "access_token": xer._seal_token("LIVE"), "access_token_expires_at": 9e12}
    assert run(xer._refresh_token_if_needed(conn))["access_token"] == "LIVE"


def _tenant(monkeypatch, contract, db):
    monkeypatch.setattr(xer, "get_db", lambda: db)
    monkeypatch.setattr(xer, "auth_marketplace", AsyncMock(return_value={"_id": "u1"}))
    monkeypatch.setattr(xer, "_find_active_contract_for_user", AsyncMock(return_value=contract))


def test_tenant_without_contract_gets_empty_state_not_demo(monkeypatch):
    _tenant(monkeypatch, None, DB())
    out = run(xer.tenant_xcel_usage(MagicMock()))
    assert out["has_data"] is False and out["is_demo"] is False
    assert out["monthly"] == [] and out["timeseries"]["daily_30d"] == []
    assert "demo_message" not in out and "(demo)" not in json.dumps(out)


def test_tenant_without_readings_gets_empty_state_not_demo(monkeypatch):
    db = DB(properties=Coll(one={"_id": "p1", "address": "1 Main"}),
            xcel_connections=Coll(one={"property_id": "p1", "status": "active"}))
    _tenant(monkeypatch, {"property_id": "p1"}, db)
    out = run(xer.tenant_xcel_usage(MagicMock()))
    assert out["has_data"] is False and out["is_demo"] is False and out["connected"] is True
    assert out["reason"] == "awaiting_xcel_data" and out["property_address"] == "1 Main"


def test_saving_tips_need_real_data(monkeypatch):
    _tenant(monkeypatch, {"property_id": "p1"}, DB(xcel_saving_tips_cache=Coll(one=None)))
    llm = AsyncMock(return_value=[{"title": "x"}])
    monkeypatch.setattr(xer, "_generate_tips_with_llm", llm)
    out = run(xer.tenant_xcel_saving_tips(MagicMock()))
    assert out["tips"] == [] and out["is_demo"] is False and out["has_data"] is False
    llm.assert_not_called()


def test_cached_demo_tips_are_not_served(monkeypatch):
    from datetime import datetime, timezone
    cache = Coll(one={"tips": [{"title": "old demo"}], "generated_at": datetime.now(timezone.utc), "is_demo": True})
    _tenant(monkeypatch, None, DB(xcel_saving_tips_cache=cache))
    out = run(xer.tenant_xcel_saving_tips(MagicMock()))
    assert out["tips"] == []
