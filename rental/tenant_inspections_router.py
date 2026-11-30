"""Tenant side of property inspections (mobile app).

A tenant sees the inspections recorded for them, and once the inspector has
signed an in-progress inspection they can sign it from their phone, or object
to it with a reason. Only the tenant the inspection belongs to (``tenant_id``
derived server-side from the active contract) can read or sign it.

The signature evidence has the same shape as the admin-captured one in
``inspection_security_router.sign_inspection`` so the PDF, email and
completion rules treat both alike.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request

from .inspection_security_router import _oid, _signature_image, _text
from .shared import auth_tenant_flex, get_db, send_rental_push_to_admins

router = APIRouter()


def _iso(value):
    return value.isoformat() if isinstance(value, datetime) else value


def _tenant_view(row: dict) -> dict:
    signatures = row.get("signatures") or {}
    admin_sig = signatures.get("admin") or {}
    tenant_sig = signatures.get("tenant") or {}
    dispute = row.get("tenant_dispute") or {}
    status = str(row.get("status") or "")
    return {
        "_id": str(row["_id"]),
        "property_name": row.get("property_name", ""),
        "property_address": row.get("property_address", ""),
        "inspection_type": row.get("type", "routine"),
        "status": status,
        "scheduled_date": row.get("scheduled_date", ""),
        "inspector_name": row.get("inspector", ""),
        "general_notes": row.get("general_notes", ""),
        "rooms": row.get("rooms") or {},
        "admin_signature": admin_sig.get("signature_data_url"),
        "admin_signature_date": admin_sig.get("signed_at"),
        "tenant_signature": tenant_sig.get("signature_data_url"),
        "tenant_signature_date": tenant_sig.get("signed_at"),
        "tenant_comments": tenant_sig.get("comments") or dispute.get("reason", ""),
        "disputed": bool(dispute),
        "pending_tenant_signature": (
            status == "in_progress" and bool(admin_sig) and not tenant_sig and not dispute
        ),
        "completed_at": _iso(row.get("completed_at")),
    }


async def _tenant_id(request: Request) -> tuple[str, dict]:
    tenant = await auth_tenant_flex(request)
    tenant_id = str(tenant.get("_id") or tenant.get("id") or "")
    if not tenant_id:
        raise HTTPException(status_code=403, detail="tenant_profile_required")
    return tenant_id, tenant


async def _own_inspection(inspection_id: str, tenant_id: str) -> dict:
    row = await get_db().inspections.find_one({"_id": _oid(inspection_id, "inspection_id_invalid")})
    # Same answer for "missing" and "someone else's" so ids cannot be probed.
    if not row or row.get("archived_at") or str(row.get("tenant_id") or "") != tenant_id:
        raise HTTPException(status_code=404, detail="inspection_not_found")
    return row


@router.get("/tenant/inspections")
async def tenant_list_inspections(request: Request):
    tenant_id, _ = await _tenant_id(request)
    rows = await get_db().inspections.find(
        {"tenant_id": tenant_id, "archived_at": {"$exists": False}}
    ).sort("created_at", -1).limit(100).to_list(100)
    return {"success": True, "inspections": [_tenant_view(r) for r in rows]}


@router.get("/tenant/inspections/{inspection_id}")
async def tenant_get_inspection(inspection_id: str, request: Request):
    tenant_id, _ = await _tenant_id(request)
    return {"success": True, "inspection": _tenant_view(await _own_inspection(inspection_id, tenant_id))}


@router.post("/tenant/inspections/{inspection_id}/sign")
async def tenant_sign_inspection(inspection_id: str, request: Request):
    """Body: {signature: data:image/png;base64,..., comments?}. Signing from the
    app's pad (which shows the review acknowledgment) is the tenant's consent."""
    tenant_id, tenant = await _tenant_id(request)
    row = await _own_inspection(inspection_id, tenant_id)
    data = await request.json()
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="inspection_payload_invalid")
    image_data_url, image_sha256 = _signature_image(data.get("signature"))
    comments = _text(data.get("comments"), limit=2000, detail="inspection_comments_invalid")

    signatures = row.get("signatures") or {}
    if row.get("status") != "in_progress":
        raise HTTPException(status_code=409, detail="inspection_signature_requires_in_progress")
    if not signatures.get("admin"):
        raise HTTPException(status_code=409, detail="inspection_admin_signature_required")
    if signatures.get("tenant"):
        raise HTTPException(status_code=409, detail="inspection_signature_immutable")

    now = datetime.now(timezone.utc)
    client = getattr(request, "client", None)
    signer_name = str(tenant.get("name") or row.get("tenant_name") or "Inquilino")[:160]
    evidence = {
        "evidence_id": uuid.uuid4().hex,
        "signer_role": "tenant",
        "signer_name": signer_name,
        "consent_acknowledged": True,
        "signature_data_url": image_data_url,
        "signature_sha256": image_sha256,
        "signed_at": now.isoformat(),
        "captured_by": f"tenant:{tenant_id}",
        "source": "tenant_app",
        "comments": comments,
        "source_ip": str(getattr(client, "host", "") or "")[:64],
    }
    event = {k: v for k, v in evidence.items() if k != "signature_data_url"}
    result = await get_db().inspections.update_one(
        {"_id": row["_id"], "status": "in_progress", "archived_at": {"$exists": False},
         "signatures.tenant": {"$exists": False}},
        {"$set": {"signatures.tenant": evidence, "updated_at": now},
         "$unset": {"tenant_dispute": ""},
         "$push": {"signature_events": event}},
    )
    if getattr(result, "matched_count", 0) != 1:
        raise HTTPException(status_code=409, detail="inspection_signature_state_changed")
    try:
        await send_rental_push_to_admins(
            title="✍️ Inspección firmada por el inquilino",
            body=f"{signer_name} · {row.get('property_name', '')}",
            data={"type": "inspection_tenant_signed", "inspection_id": str(row["_id"])},
        )
    except Exception:  # noqa: BLE001 — notification is best effort
        pass
    return {"success": True}


@router.post("/tenant/inspections/{inspection_id}/decline")
async def tenant_decline_inspection(inspection_id: str, request: Request):
    """Body: {reason}. Records the tenant's objection for the admin to review."""
    tenant_id, tenant = await _tenant_id(request)
    row = await _own_inspection(inspection_id, tenant_id)
    data = await request.json()
    reason = _text((data or {}).get("reason"), limit=2000, detail="inspection_dispute_reason_invalid")
    if len(reason) < 5:
        raise HTTPException(status_code=400, detail="inspection_dispute_reason_required")
    if row.get("status") == "completed" or (row.get("signatures") or {}).get("tenant"):
        raise HTTPException(status_code=409, detail="inspection_already_signed")
    now = datetime.now(timezone.utc)
    await get_db().inspections.update_one(
        {"_id": row["_id"]},
        {"$set": {"tenant_dispute": {"reason": reason, "at": now, "tenant_id": tenant_id}, "updated_at": now}},
    )
    try:
        await send_rental_push_to_admins(
            title="⚠️ Inquilino objetó una inspección",
            body=f"{tenant.get('name', '')}: {reason[:80]}",
            data={"type": "inspection_tenant_disputed", "inspection_id": str(row["_id"])},
        )
    except Exception:  # noqa: BLE001
        pass
    return {"success": True}
