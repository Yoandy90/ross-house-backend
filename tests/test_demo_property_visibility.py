"""Demo properties (App Store review account) must never be public."""
import asyncio

import pytest
from bson import ObjectId
from fastapi import BackgroundTasks, HTTPException
from mongomock_motor import AsyncMongoMockClient

import rental.listing_feed_router as feed
import rental.properties_router as props
import rental.property_visibility_security_router as visibility


def run(coro):
    return asyncio.run(coro)


class FakeRequest:
    def __init__(self, body=None):
        self._body = body or {}
        self.base_url = "https://api.example.test/"
        self.headers = {}

    async def json(self):
        return self._body


@pytest.fixture
def db(monkeypatch):
    database = AsyncMongoMockClient()["demo_visibility"]
    for module in (props, visibility, feed):
        monkeypatch.setattr(module, "get_db", lambda: database, raising=False)
    return database


def seed(db):
    real = ObjectId()
    demo = ObjectId()
    archived = ObjectId()
    run(db.properties.insert_many([
        {"_id": real, "address": "10 Real St", "status": "rented"},
        {"_id": demo, "address": "1 Demo St", "status": "rented", "is_demo": True},
        {"_id": archived, "address": "2 Old St", "status": "available", "archived_at": "2026-01-01"},
    ]))
    return real, demo, archived


def test_public_list_hides_demo_and_archived(db):
    real, demo, archived = seed(db)
    out = run(visibility.secure_public_list_properties(FakeRequest()))
    ids = {p["id"] for p in out["properties"]}
    assert str(real) in ids
    assert str(demo) not in ids
    assert str(archived) not in ids
    assert out["count"] == len(out["properties"])


def test_public_detail_404_for_demo(db):
    _real, demo, _archived = seed(db)
    with pytest.raises(HTTPException) as exc:
        run(visibility._raise_if_archived(str(demo)))
    assert exc.value.status_code == 404


def test_listing_feed_filter_excludes_demo(db):
    real, demo, archived = seed(db)
    found = run(db.properties.find(feed._ACTIVE_PROPERTY_FILTER).to_list(None))
    ids = {d["_id"] for d in found}
    assert real in ids and demo not in ids and archived not in ids


def test_create_demo_property_stores_flag_and_skips_announcements(db, monkeypatch):
    async def admin(_request):
        return {"email": "admin@example.test", "role": "admin"}

    monkeypatch.setattr(props, "auth_admin", admin)
    tasks = BackgroundTasks()
    run(props.create_property(FakeRequest({"address": "1 Demo St", "status": "available", "is_demo": True}), tasks))
    doc = run(db.properties.find_one({"address": "1 Demo St"}))
    assert doc["is_demo"] is True
    assert tasks.tasks == []


def test_regular_property_is_not_demo(db, monkeypatch):
    async def admin(_request):
        return {"email": "admin@example.test", "role": "admin"}

    monkeypatch.setattr(props, "auth_admin", admin)
    run(props.create_property(FakeRequest({"address": "5 Main St", "status": "maintenance", "is_demo": "yes"}), BackgroundTasks()))
    doc = run(db.properties.find_one({"address": "5 Main St"}))
    assert doc["is_demo"] is False
