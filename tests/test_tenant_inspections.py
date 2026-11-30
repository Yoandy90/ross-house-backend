"""Tenant-side inspection endpoints: ownership, remote signature, objection."""
import asyncio
import base64
import io

import pytest
from bson import ObjectId
from fastapi import HTTPException

import rental.tenant_inspections_router as ti


def run(coro):
    return asyncio.run(coro)


def _png_data_url() -> str:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


class _Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, *a, **k):
        return self

    def limit(self, *a, **k):
        return self

    async def to_list(self, n):
        return self.docs[:n]


class _Inspections:
    def __init__(self, docs):
        self.docs = docs

    async def find_one(self, q):
        return next((dict(d) for d in self.docs if d["_id"] == q["_id"]), None)

    def find(self, q):
        return _Cursor([d for d in self.docs if d.get("tenant_id") == q.get("tenant_id")
                        and not d.get("archived_at")])

    async def update_one(self, q, update):
        d = next((d for d in self.docs if d["_id"] == q["_id"]), None)

        class R:
            matched_count = 0
        if d is None or ("status" in q and d.get("status") != q["status"]):
            return R()
        if q.get("signatures.tenant") == {"$exists": False} and (d.get("signatures") or {}).get("tenant"):
            return R()
        for k, v in update.get("$set", {}).items():
            if k.startswith("signatures."):
                d.setdefault("signatures", {})[k.split(".", 1)[1]] = v
            else:
                d[k] = v
        for k in update.get("$unset", {}):
            d.pop(k, None)
        R.matched_count = 1
        return R()


class _DB:
    def __init__(self, docs):
        self.inspections = _Inspections(docs)


class _Req:
    def __init__(self, payload=None):
        self._p = payload or {}
        self.headers = {}
        self.client = None

    async def json(self):
        return self._p


@pytest.fixture
def setup(monkeypatch):
    me, other = str(ObjectId()), str(ObjectId())
    mine = {"_id": ObjectId(), "tenant_id": me, "status": "in_progress", "property_name": "Casa 1",
            "type": "move_in", "rooms": {}, "signatures": {"admin": {"signature_data_url": "x", "signed_at": "t"}}}
    theirs = {"_id": ObjectId(), "tenant_id": other, "status": "in_progress", "signatures": {}}
    db = _DB([mine, theirs])
    monkeypatch.setattr(ti, "get_db", lambda: db)

    async def fake_auth(_req):
        return {"_id": me, "name": "Ana López"}

    async def no_push(**_kw):
        return None
    monkeypatch.setattr(ti, "auth_tenant_flex", fake_auth)
    monkeypatch.setattr(ti, "send_rental_push_to_admins", no_push)
    return mine, theirs


def test_lists_only_own_inspections(setup):
    mine, _ = setup
    out = run(ti.tenant_list_inspections(_Req()))
    assert [i["_id"] for i in out["inspections"]] == [str(mine["_id"])]
    assert out["inspections"][0]["pending_tenant_signature"] is True


def test_cannot_read_someone_elses_inspection(setup):
    _, theirs = setup
    with pytest.raises(HTTPException) as exc:
        run(ti.tenant_get_inspection(str(theirs["_id"]), _Req()))
    assert exc.value.status_code == 404


def test_sign_records_evidence_once(setup):
    mine, _ = setup
    run(ti.tenant_sign_inspection(str(mine["_id"]), _Req({"signature": _png_data_url(), "comments": "ok"})))
    sig = mine["signatures"]["tenant"]
    assert sig["signer_role"] == "tenant" and sig["source"] == "tenant_app" and sig["comments"] == "ok"
    with pytest.raises(HTTPException) as exc:
        run(ti.tenant_sign_inspection(str(mine["_id"]), _Req({"signature": _png_data_url()})))
    assert exc.value.status_code == 409


def test_sign_requires_admin_signature_first(setup):
    mine, _ = setup
    mine["signatures"] = {}
    with pytest.raises(HTTPException) as exc:
        run(ti.tenant_sign_inspection(str(mine["_id"]), _Req({"signature": _png_data_url()})))
    assert exc.value.detail == "inspection_admin_signature_required"


def test_decline_records_dispute(setup):
    mine, _ = setup
    run(ti.tenant_decline_inspection(str(mine["_id"]), _Req({"reason": "La alfombra ya estaba manchada"})))
    assert mine["tenant_dispute"]["reason"].startswith("La alfombra")
    view = ti._tenant_view(mine)
    assert view["disputed"] is True and view["pending_tenant_signature"] is False
