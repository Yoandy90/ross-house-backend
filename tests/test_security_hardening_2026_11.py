"""Regression tests for the November 2026 security audit fixes.

- investor login no longer accepts admin accounts (2FA bypass) and is rate limited
- landlord / investor roles are blocked while their module is switched off
- Stripe vault endpoints refuse anonymous callers
- admin market-data routes require an admin session
"""
import asyncio

import bcrypt
import pytest
from bson import ObjectId
from fastapi import HTTPException

import rental.feature_flags as ff
from rental import shared


def run(coro):
    return asyncio.run(coro)


class _Coll:
    def __init__(self):
        self.docs = []

    async def find_one(self, query, *args, **kwargs):
        for d in self.docs:
            if all(d.get(k) == v for k, v in query.items() if not isinstance(v, dict)):
                return dict(d)
        return None

    async def insert_one(self, doc):
        doc.setdefault("_id", ObjectId())
        self.docs.append(doc)

        class R:
            inserted_id = doc["_id"]
        return R()

    async def update_one(self, query, update, upsert=False):
        d = next((d for d in self.docs if all(d.get(k) == v for k, v in query.items())), None)
        if d is None and upsert:
            d = dict(query)
            self.docs.append(d)
        if d is not None:
            d.update(update.get("$set", {}))

    async def count_documents(self, query):
        return sum(1 for d in self.docs
                   if d.get("endpoint") == query.get("endpoint") and d.get("key") == query.get("key"))


class _DB:
    def __init__(self):
        self._c = {}

    def __getattr__(self, name):
        return self._c.setdefault(name, _Coll())

    def __getitem__(self, name):
        return getattr(self, name)


class _Req:
    def __init__(self, payload=None, headers=None):
        self._payload = payload or {}
        self.headers = headers or {}
        self.client = None

    async def json(self):
        return self._payload


@pytest.fixture
def db(monkeypatch):
    fake = _DB()
    shared.set_db(fake)
    ff._clear_cache()
    yield fake
    ff._clear_cache()


def test_flags_default_off(db):
    assert run(ff.get_flags(fresh=True)) == {"property_management": False, "investor_portal": False}


def test_switched_off_roles_are_blocked_and_others_are_not(db):
    for role in ("landlord", "investor"):
        with pytest.raises(HTTPException) as exc:
            run(ff.assert_role_allowed(role))
        assert exc.value.status_code == 403
    for role in ("tenant", "guest", "admin", "buyer"):
        run(ff.assert_role_allowed(role))


def test_switch_on_allows_role(db):
    run(db.feature_flags.update_one({"_id": "business_features"},
                                    {"$set": {"property_management": True}}, upsert=True))
    ff._clear_cache()
    run(ff.assert_role_allowed("landlord"))
    with pytest.raises(HTTPException):
        run(ff.assert_role_allowed("investor"))


def test_investor_login_refuses_admin_accounts(db):
    from rental.syndication_router import investor_login
    pw = bcrypt.hashpw(b"Secret123!", bcrypt.gensalt()).decode()
    run(db.app_users.insert_one({"email": "boss@example.com", "role": "admin", "password_hash": pw}))
    with pytest.raises(HTTPException) as exc:
        run(investor_login(_Req({"email": "boss@example.com", "password": "Secret123!"})))
    assert exc.value.status_code == 401


def test_investor_login_is_rate_limited(db):
    from rental.syndication_router import investor_login
    codes = []
    for i in range(12):
        try:
            run(investor_login(_Req({"email": "x@example.com", "password": f"bad{i}"})))
        except HTTPException as e:
            codes.append(e.status_code)
    assert 429 in codes


def test_investor_login_blocked_while_portal_off(db):
    from rental.syndication_router import investor_login
    pw = bcrypt.hashpw(b"Secret123!", bcrypt.gensalt()).decode()
    run(db.app_users.insert_one({"email": "lp@example.com", "role": "investor", "password_hash": pw}))
    with pytest.raises(HTTPException) as exc:
        run(investor_login(_Req({"email": "lp@example.com", "password": "Secret123!"})))
    assert exc.value.status_code == 403
    assert exc.value.detail == "investor_portal_disabled"


@pytest.mark.parametrize("name", ["create_setup_intent", "save_payment_method"])
def test_vault_endpoints_refuse_anonymous(db, name):
    import rental.vault_cards_router as vault
    with pytest.raises(HTTPException) as exc:
        run(getattr(vault, name)(_Req({"tenant_id": str(ObjectId())})))
    assert exc.value.status_code == 401


def test_admin_market_data_router_requires_admin():
    from rental.mashvisor_routes import router
    assert any(d.dependency is shared.auth_admin for d in router.dependencies)


def test_pii_fields_round_trip_and_legacy_plaintext(monkeypatch):
    from cryptography.fernet import Fernet
    from rental.pii_crypto import decrypt_field, encrypt_field, is_encrypted
    monkeypatch.setenv("VAULT_ENCRYPTION_KEY", Fernet.generate_key().decode())
    token = encrypt_field("123456789")
    assert is_encrypted(token) and "123456789" not in token
    assert decrypt_field(token) == "123456789"
    assert encrypt_field(token) == token          # idempotent
    assert decrypt_field("987654321") == "987654321"  # legacy plaintext still readable
    assert encrypt_field("") == ""


def test_pii_encryption_requires_key(monkeypatch):
    from rental.pii_crypto import encrypt_field
    monkeypatch.delenv("VAULT_ENCRYPTION_KEY", raising=False)
    with pytest.raises(HTTPException) as exc:
        encrypt_field("123456789")
    assert exc.value.status_code == 503


# ── Tenant selection compliance (Tex. Prop. Code 92.3515 / FCRA) ──

def test_application_requires_criteria_acknowledgment(db):
    from rental.tenant_selection import require_criteria_ack, current_criteria
    with pytest.raises(HTTPException) as exc:
        run(require_criteria_ack({}))
    assert exc.value.detail == "tenant_selection_criteria_ack_required"
    version = run(current_criteria())["version"]
    with pytest.raises(HTTPException) as exc:
        run(require_criteria_ack({"criteria_acknowledgment": {
            "acknowledged": True, "version": "stale", "signed_name": "Ana López"}}))
    assert exc.value.status_code == 409
    rec = run(require_criteria_ack({"criteria_acknowledgment": {
        "acknowledged": True, "version": version, "signed_name": "Ana López"}}))
    assert rec["version"] == version and rec["signed_name"] == "Ana López"


def test_screened_rejection_requires_adverse_action_notice():
    from rental.tenant_selection import requires_adverse_action
    requested_only = {"screening": {"status": "requested", "results": {
        "credit_score": None, "criminal_records": "", "eviction_records": ""}}}
    completed = {"screening": {"status": "completed", "results": {"credit_score": 610}}}
    assert requires_adverse_action({}) is False
    assert requires_adverse_action(requested_only) is False
    assert requires_adverse_action(completed) is True
    assert requires_adverse_action({**completed, "adverse_action": {"action": "denied"}}) is False


def test_adverse_action_email_has_fcra_content():
    from rental.tenant_selection import _adverse_action_email, ACTIONS
    agency = {"name": "Agency X", "address": "1 Main St", "phone": "800-000-0000", "website": ""}
    _, plain, html = _adverse_action_email("Ana", ACTIONS["denied"], agency, None, "Ross House Rentals LLC")
    for needle in ("Agency X", "no tomó esta decisión", "60 días", "disputar"):
        assert needle in plain or needle in html
