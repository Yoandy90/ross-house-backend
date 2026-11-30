"""Retired tenant login.

`/tenant/login` accepted a tenant's email plus phone number as the only
credential. Neither is secret, so anyone who knew both could open the tenant's
account. Neither the website nor the mobile app uses it (they sign in through
OTP or email + password), so the route now answers 410 Gone. It stays
registered first so that no older handler with the same path can match.
"""
from fastapi import APIRouter, HTTPException

router = APIRouter()


@router.post('/tenant/login')
async def secure_tenant_login():
    raise HTTPException(status_code=410, detail="tenant_login_retired")
