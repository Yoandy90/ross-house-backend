"""Business feature switches controlled from the admin panel.

Some modules may only be used once the company holds the right license, so they
ship switched OFF and an admin turns them on from Configuración:

- ``property_management``: managing homes for third-party owners (landlord
  accounts, owner portal, owner banking). In Texas this needs a TREC license.
- ``investor_portal``: the syndication / investor (LP) portal. Selling interests
  in a deal is usually a securities offering.

While a switch is off, accounts with the matching role cannot authenticate
anywhere (enforced in ``rental.shared.auth_marketplace``) and new accounts with
that role cannot be created. Admins are never blocked.
"""
import time
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request

from rental.shared import auth_admin, get_db

FLAGS = {
    "property_management": {
        "role": "landlord",
        "label": "Administración de propiedades de terceros",
        "detail": "property_management_disabled",
    },
    "investor_portal": {
        "role": "investor",
        "label": "Portal de inversionistas",
        "detail": "investor_portal_disabled",
    },
}

_DOC_ID = "business_features"
_CACHE_TTL_SECONDS = 15
_cache = {"at": 0.0, "flags": None}


def _defaults() -> dict:
    return {name: False for name in FLAGS}


async def get_flags(*, fresh: bool = False) -> dict:
    """Current switches; anything missing or unreadable counts as OFF."""
    now = time.monotonic()
    if not fresh and _cache["flags"] is not None and now - _cache["at"] < _CACHE_TTL_SECONDS:
        return dict(_cache["flags"])
    flags = _defaults()
    try:
        doc = await get_db().feature_flags.find_one({"_id": _DOC_ID}) or {}
        for name in FLAGS:
            flags[name] = doc.get(name) is True
    except Exception:  # noqa: BLE001 — fail closed
        flags = _defaults()
    _cache.update(at=now, flags=dict(flags))
    return flags


def _clear_cache() -> None:
    _cache.update(at=0.0, flags=None)


async def is_enabled(name: str) -> bool:
    return (await get_flags()).get(name, False)


async def assert_role_allowed(role: str) -> None:
    """Raise 403 when ``role`` belongs to a feature that is switched off."""
    for name, meta in FLAGS.items():
        if meta["role"] == role and not await is_enabled(name):
            raise HTTPException(status_code=403, detail=meta["detail"])


router = APIRouter()


@router.get("/public/features")
async def public_features():
    """Which optional modules are on, so the website and app can hide them."""
    return {"success": True, "features": await get_flags()}


@router.get("/admin/features")
async def admin_list_features(request: Request):
    await auth_admin(request)
    flags = await get_flags(fresh=True)
    return {
        "success": True,
        "features": [
            {"key": name, "label": meta["label"], "enabled": flags[name]}
            for name, meta in FLAGS.items()
        ],
    }


@router.put("/admin/features/{name}")
async def admin_set_feature(name: str, request: Request):
    admin = await auth_admin(request)
    if name not in FLAGS:
        raise HTTPException(status_code=404, detail="feature_unknown")
    data = await request.json()
    if not isinstance(data, dict) or not isinstance(data.get("enabled"), bool):
        raise HTTPException(status_code=400, detail="enabled_boolean_required")
    enabled = data["enabled"]
    actor = str(admin.get("email") or admin.get("_id") or "admin")
    await get_db().feature_flags.update_one(
        {"_id": _DOC_ID},
        {"$set": {name: enabled, f"{name}_updated_by": actor,
                  f"{name}_updated_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    _clear_cache()
    from rental.security import audit_log
    await audit_log(admin_user_id=str(admin.get("_id") or ""), action="feature_flag_set",
                    resource_type="feature_flag", resource_id=name, request=request,
                    metadata={"enabled": enabled})
    return {"success": True, "key": name, "enabled": enabled}
