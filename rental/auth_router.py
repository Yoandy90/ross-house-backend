"""
Rental Auth Router
===================
"""
import logging
import secrets
import re
from datetime import datetime, timedelta, timezone
from typing import Optional, List
from collections import defaultdict
import time
from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request
import os
import random
import secrets
import uuid
import jwt
import bcrypt
from rental.shared import (
    get_db, auth_admin, auth_marketplace, auth_tenant,
    serialize, create_marketplace_token, create_tenant_token,
    create_session_token,
    send_rental_push_to_user, send_rental_push_to_admins,
    TENANT_JWT_SECRET,
)
from rental.security_email import send_password_changed_email
from rental.notification_identity import notification_audience, push_recipient

router = APIRouter()

# ─── Rate Limiting ─────────────────────────────────────────────
# Simple in-memory rate limiter for auth endpoints
_rate_limit_store = defaultdict(list)
RATE_LIMIT_WINDOW = 60  # seconds
RATE_LIMIT_MAX_REQUESTS = 5  # max attempts per window

def check_rate_limit(ip: str, endpoint: str) -> bool:
    """Check if IP has exceeded rate limit. Returns True if allowed, raises if blocked."""
    key = f"{ip}:{endpoint}"
    now = time.time()
    
    # Clean old entries
    _rate_limit_store[key] = [t for t in _rate_limit_store[key] if now - t < RATE_LIMIT_WINDOW]
    
    if len(_rate_limit_store[key]) >= RATE_LIMIT_MAX_REQUESTS:
        raise HTTPException(
            status_code=429, 
            detail=f"Demasiados intentos. Espera {RATE_LIMIT_WINDOW} segundos antes de intentar de nuevo."
        )
    
    _rate_limit_store[key].append(now)
    return True


def hash_password(password: str) -> str:
    """Hash a password using bcrypt."""
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')


def verify_password(password: str, hashed: str) -> bool:
    """Verify a password against its bcrypt hash."""
    try:
        return bcrypt.checkpw(password.encode('utf-8'), hashed.encode('utf-8'))
    except Exception:
        return False


# ─── Login security constants ──────────────────────────────────
# Generic message for ALL login failures (prevents user enumeration).
GENERIC_LOGIN_ERROR = "Credenciales inválidas"
# Dummy hash used to run bcrypt even when the user/hash is missing (constant-time,
# prevents timing-based user enumeration).
_DUMMY_HASH = hash_password("__timing_constant_dummy_password__")
MAX_LOGIN_FAILURES = 5
LOCK_MINUTES = 15
MAX_PASSWORD_LEN = 256  # bcrypt truncates >72 bytes; reject absurd inputs
MIN_PASSWORD_LEN = 12
# Password-reset code security
RESET_MAX_ATTEMPTS = 5


def normalize_rental_phone(phone: str, country_code: str = '+1') -> str:
    digits = ''.join(filter(str.isdigit, phone))
    if len(digits) == 10:
        return f'{country_code}{digits}'
    if len(digits) == 11 and digits.startswith('1'):
        return f'+{digits}'
    if phone.startswith('+'):
        return phone
    return f'{country_code}{digits}'

@router.post('/marketplace/register-push-token')
async def marketplace_register_push_token(request: Request):
    """Register an Expo push token for the current marketplace user"""
    user = await auth_marketplace(request)
    data = await request.json()
    
    push_token = data.get("push_token", "")
    platform = data.get("platform", "ios")
    device_name = data.get("device_name", "")
    
    if not isinstance(push_token, str) or not re.fullmatch(
        r"(?:ExponentPushToken|ExpoPushToken)\[[A-Za-z0-9_-]+\]", push_token.strip()
    ) or len(push_token) > 256:
        raise HTTPException(status_code=400, detail="Token de Expo inválido")
    push_token = push_token.strip()
    if platform not in ("ios", "android") or not isinstance(device_name, str):
        raise HTTPException(status_code=400, detail="Dispositivo inválido")
    db = get_db()
    collection, recipient = await push_recipient(db, user["_id"])
    if not recipient:
        raise HTTPException(status_code=404, detail="Cuenta no encontrada")
    
    result = await db[collection].update_one(
        {"_id": recipient["_id"]},
        {"$set": {
            "push_token": push_token,
            "push_platform": platform,
            "push_device_name": device_name[:120],
            "push_token_updated_at": datetime.utcnow(),
        }}
    )
    if result.matched_count != 1:
        raise HTTPException(status_code=409, detail="No se pudo registrar el dispositivo")
    
    # A shared phone belongs to the most recently authenticated account.
    if collection == "app_users":
        for field in ("push_token", "expo_push_token"):
            await db.app_users.update_many(
                {"_id": {"$ne": recipient["_id"]}, field: push_token},
                {"$unset": {field: ""}},
            )
    logging.info("Push device registered (%s)", platform)
    return {"success": True, "message": "Push token registrado"}


@router.get('/marketplace/notifications')
async def marketplace_get_notifications(request: Request):
    """Get recent notifications for the current marketplace user"""
    user = await auth_marketplace(request)
    user_id = str(user["_id"])
    
    try:
        limit = max(1, min(100, int(request.query_params.get("limit", "30"))))
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Límite inválido")
    audience = await notification_audience(get_db(), user)
    from rental.store_notifications import sync_inbox_safely
    await sync_inbox_safely(get_db())
    
    notifications = []
    cursor = get_db().rental_notifications.find(
        audience
    ).sort("created_at", -1).limit(limit)
    
    async for n in cursor:
        notifications.append({
            "id": str(n["_id"]),
            "title": n.get("title", ""),
            "body": n.get("body", ""),
            "title_en": n.get("title_en", ""),
            "body_en": n.get("body_en", ""),
            "type": n.get("type", ""),
            "read": user_id in n.get("read_by", []),
            "data": n.get("data", {}),
            "created_at": n.get("created_at", "").isoformat() if n.get("created_at") else "",
        })
    
    unread = await get_db().rental_notifications.count_documents({
        **audience,
        "read_by": {"$ne": user_id}
    })
    
    return {"success": True, "notifications": notifications, "unread": unread}


@router.post('/marketplace/notifications/{notif_id}/read')
async def marketplace_mark_notification_read(notif_id: str, request: Request):
    """Mark a notification as read"""
    user = await auth_marketplace(request)
    user_id = str(user["_id"])
    
    if not ObjectId.is_valid(notif_id):
        raise HTTPException(status_code=404, detail="Notificación no encontrada")
    audience = await notification_audience(get_db(), user)
    result = await get_db().rental_notifications.update_one(
        {"_id": ObjectId(notif_id), **audience},
        {"$addToSet": {"read_by": user_id}}
    )
    if result.matched_count != 1:
        raise HTTPException(status_code=404, detail="Notificación no encontrada")
    
    return {"success": True}




@router.post('/public/marketplace-register')
async def marketplace_register(request: Request):
    """Register a public marketplace user or independent contractor.

    Public users may register as contractors, but never as company employees.
    Contractor accounts remain pending until an administrator approves their
    service-provider profile.
    """
    # Rate limiting to prevent spam registrations
    client_ip = request.client.host if request.client else "unknown"
    check_rate_limit(client_ip, "register")
    
    data = await request.json()

    # CAPTCHA gate (anti-bot) — optional for mobile app (which can't render Turnstile)
    from rental.turnstile_helper import verify_turnstile_token
    await verify_turnstile_token(data.get("captcha_token"), request, optional=True)

    name = data.get("name", "").strip()
    email = data.get("email", "").strip().lower()
    phone = data.get("phone", "").strip()
    password = data.get("password", "").strip()
    requested_role = data.get("role", "guest")
    role = requested_role  # tenant and maintenance employee are admin-only

    if not name or not email or not phone:
        raise HTTPException(status_code=400, detail="Nombre, email y teléfono son requeridos")
    if not password or len(password) < MIN_PASSWORD_LEN:
        raise HTTPException(status_code=400, detail=f"La contraseña debe tener al menos {MIN_PASSWORD_LEN} caracteres")
    if role not in ("guest", "tenant", "landlord", "buyer", "contractor"):
        raise HTTPException(status_code=400, detail="Rol inválido")

    # Self-registration: if someone picks 'tenant', downgrade to 'guest'
    # Real tenant role is only assigned by admin when creating an actual tenant
    if role == "tenant":
        role = "guest"

    # Landlord (third-party owner) sign-up stays closed until property
    # management is switched on in the admin panel (requires a TREC license).
    from rental.feature_flags import assert_role_allowed
    await assert_role_allowed(role)

    contractor_services = []
    if requested_role == "contractor":
        from rental.service_providers_router import VALID_SERVICES

        raw_services = data.get("services")
        if not isinstance(raw_services, list) or not 1 <= len(raw_services) <= 10:
            raise HTTPException(status_code=400, detail="Selecciona al menos un oficio")
        contractor_services = list(dict.fromkeys(
            str(service).strip().lower() for service in raw_services
        ))
        if any(service not in VALID_SERVICES for service in contractor_services):
            raise HTTPException(status_code=400, detail="Oficio de contratista inválido")
        # Internally both approved contractors and employees use the capability
        # role `maintenance`; worker_type preserves their employment category.
        role = "maintenance"

    # Check if email already exists
    existing = await get_db().app_users.find_one({"email": email})
    if existing:
        raise HTTPException(status_code=409, detail="Ya existe una cuenta con este email")

    user = {
        "name": name,
        "email": email,
        "phone": phone,
        "password_hash": hash_password(password),
        "role": role,
        "status": "active",
        "verified": False,
        "created_at": datetime.utcnow(),
    }

    provider = None
    if requested_role == "contractor":
        provider_id = str(uuid.uuid4())
        user["service_provider_id"] = provider_id
        user["maintenance_worker_type"] = "contractor"
        provider = {
            "_id": provider_id,
            "app_user_id": None,
            "name": name,
            "company_name": str(data.get("company_name") or "").strip(),
            "email": email,
            "phone": phone,
            "services": contractor_services,
            "service_areas": data.get("service_areas") if isinstance(data.get("service_areas"), list) else [],
            "billing_type": "per_hour",
            "languages": [data.get("language_pref", "es")],
            "language_pref": data.get("language_pref", "es") if data.get("language_pref") in ("es", "en") else "es",
            "worker_type": "contractor",
            "status": "pending_review",
            "rating": 0.0,
            "total_jobs": 0,
            "completed_jobs": 0,
            "ratings_history": [],
            "dispatch_history": [],
            "admin_notes": "",
            "is_featured": False,
            "source": "mobile_app",
            "onboarding": {"w9_complete": False, "profile_complete": True},
            "created_at": datetime.utcnow(),
            "updated_at": datetime.utcnow(),
        }

    # For landlords, also save company info if provided
    if role == "landlord":
        user["company_name"] = data.get("company_name", "")
        user["properties_count"] = 0
        user["commission_rate"] = 10  # default 10%

    result = await get_db().app_users.insert_one(user)
    user_id = str(result.inserted_id)

    if provider is not None:
        provider["app_user_id"] = user_id
        try:
            await get_db().service_providers.insert_one(provider)
        except Exception:
            # Do not leave a maintenance-capable account without its scoped
            # provider record if the second write fails.
            await get_db().app_users.delete_one({"_id": result.inserted_id})
            raise

    # Also create in tenants collection if tenant role (admin-created tenants only, not guest self-reg)
    if role == "tenant":
        import random
        tenant_number = f"T-{random.randint(10000, 99999)}"
        await get_db().tenants.insert_one({
            "name": name,
            "first_name": name.split(' ', 1)[0],
            "last_name": name.split(' ', 1)[1] if ' ' in name else '',
            "email": email,
            "phone": phone,
            "tenant_number": tenant_number,
            "app_user_id": user_id,
            "status": "active",
            "created_at": datetime.utcnow(),
            "created_from": "app",
        })

    # Send welcome email with credentials
    try:
        from rental.tenant_router import _send_welcome_email
        await _send_welcome_email(email, name, password)
    except Exception as e:
        logging.warning(f"Could not send welcome email: {e}")

    token = await create_session_token(user_id, email, role, request)

    return {
        "success": True,
        "token": token,
        "user": {
            "id": user_id,
            "name": name,
            "email": email,
            "role": role,
            "maintenance_worker_type": "contractor" if requested_role == "contractor" else None,
        },
        "registration_status": "pending_review" if requested_role == "contractor" else "active",
    }


@router.post('/public/marketplace-login')
async def marketplace_login(request: Request):
    """Login for marketplace users (all roles). Email + password ONLY.

    Security: no phone/last-4 fallback (that was a password bypass). Generic
    error for all failures (no user enumeration), constant-time bcrypt check,
    and account lockout after repeated failures.
    """
    # Rate limiting (per IP/process — defense in depth alongside DB lockout)
    client_ip = request.client.host if request.client else "unknown"
    check_rate_limit(client_ip, "login")
    from rental.security import check_rate_limit_persistent, hash_ip
    await check_rate_limit_persistent("login", hash_ip(client_ip),
                                      max_requests=20, window_seconds=300)

    body = await request.json()
    email = body.get("email", "").strip().lower()
    password = body.get("password", "").strip()
    if email:
        # Per-account persistent limit (email normalized — anti brute-force)
        await check_rate_limit_persistent("login-acct", email,
                                          max_requests=10, window_seconds=300)

    # Never reveal which field was wrong.
    if not email or not password or len(password) > MAX_PASSWORD_LEN:
        raise HTTPException(status_code=401, detail=GENERIC_LOGIN_ERROR)

    now = datetime.utcnow()

    # Locate the account (app_users primary, tenants legacy) WITHOUT leaking existence.
    user = await get_db().app_users.find_one({"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}})
    collection = "app_users"
    if not user:
        tenant = await get_db().tenants.find_one({"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}})
        if tenant:
            user, collection = tenant, "tenants"

    locked = bool(user and user.get("locked_until") and user["locked_until"] > now)
    stored_hash = user.get("password_hash") if user else None
    # Always run bcrypt (even for missing user/hash) to keep timing constant.
    password_ok = False if locked else verify_password(password, stored_hash or _DUMMY_HASH)

    if (not user) or locked or (not stored_hash) or (not password_ok):
        # Count the failure for a real, unlocked account and lock it if over the threshold.
        if user and not locked and stored_hash:
            coll = get_db()[collection]
            await coll.update_one(
                {"_id": user["_id"], "failed_login_attempts": {"$lt": MAX_LOGIN_FAILURES}},
                {"$inc": {"failed_login_attempts": 1}},
            )
            latest = await coll.find_one({"_id": user["_id"]})
            if latest and latest.get("failed_login_attempts", 0) >= MAX_LOGIN_FAILURES:
                await coll.update_one(
                    {"_id": user["_id"]},
                    {"$set": {"locked_until": now + timedelta(minutes=LOCK_MINUTES)}},
                )
        raise HTTPException(status_code=401, detail=GENERIC_LOGIN_ERROR)

    # Success — clear failure state.
    await get_db()[collection].update_one(
        {"_id": user["_id"]},
        {"$set": {"failed_login_attempts": 0, "locked_until": None}},
    )

    user_id = str(user["_id"])
    role = "tenant" if collection == "tenants" else user.get("role", "tenant")

    # ── SECURITY: admin accounts MUST use the 2FA flow (/admin/auth/login-step1/2).
    # Issuing an admin token here would bypass the OTP entirely.
    if role == "admin":
        raise HTTPException(status_code=403, detail="admin_2fa_required")
    from rental.feature_flags import assert_role_allowed
    await assert_role_allowed(role)

    token = await create_session_token(user_id, email, role, request)

    return {
        "success": True,
        "token": token,
        "user": {
            "id": user_id,
            "name": user.get("name", ""),
            "email": user.get("email", email),
            "role": role,
            "maintenance_worker_type": user.get("maintenance_worker_type"),
            "tenant_number": user.get("tenant_number", ""),
            "has_password": True,
        },
    }


# ═══════════════════════════════════════════════════════════════════════════════
# PASSWORD MANAGEMENT (Forgot Password + Change Password + Set Password)
# ═══════════════════════════════════════════════════════════════════════════════

@router.post('/auth/forgot-password')
async def forgot_password(request: Request):
    """Send a password reset code via SMS to the user's phone."""
    # Rate limiting - stricter for password reset (3 per minute)
    client_ip = request.client.host if request.client else "unknown"
    check_rate_limit(client_ip, "forgot-password")
    from rental.security import check_rate_limit_persistent, hash_ip
    await check_rate_limit_persistent("forgot-password", hash_ip(client_ip),
                                      max_requests=5, window_seconds=600)
    
    data = await request.json()

    # CAPTCHA gate (anti-bot — protects Twilio SMS budget) — optional for mobile app
    from rental.turnstile_helper import verify_turnstile_token
    await verify_turnstile_token(data.get("captcha_token"), request, optional=True)

    email = data.get("email", "").strip().lower()

    if not email:
        raise HTTPException(status_code=400, detail="Email es requerido")

    user = await get_db().app_users.find_one({"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}})

    # Enumeration-safe: callers receive the same response whether the account
    # exists, has a phone, or delivery later fails.
    generic = {
        "success": True,
        "message": "Si el email está registrado, recibirás un código por SMS.",
        "phone_masked": "***",
    }
    if not user:
        return generic

    phone = user.get("phone", "")
    if not phone:
        return generic

    # Password-reset OTPs are security tokens: use the OS CSPRNG.
    code = str(secrets.randbelow(900000) + 100000)
    expires = datetime.utcnow() + timedelta(minutes=10)

    await get_db().password_resets.update_one(
        {"email": email},
        {
            "$set": {
                "email": email,
                "code_hash": hash_password(code),
                "expires_at": expires,
                "used": False,
                "attempts": 0,
                "created_at": datetime.utcnow(),
            },
            "$unset": {"code": ""},
        },
        upsert=True,
    )

    try:
        from twilio.rest import Client
        sid = os.environ.get("TWILIO_ACCOUNT_SID", "")
        token = os.environ.get("TWILIO_AUTH_TOKEN", "")
        from_phone = os.environ.get("TWILIO_PHONE_NUMBER", "")
        if sid and token and from_phone:
            client = Client(sid, token)
            normalized = normalize_rental_phone(phone)
            client.messages.create(
                body=f"Ross House Rentals: Tu código para restablecer contraseña es {code}. Expira en 10 minutos.",
                from_=from_phone, to=normalized,
            )
            logging.info("✅ Password reset SMS sent")
    except Exception as e:
        logging.error(f"Failed to send SMS for password reset: {e}")

    return generic


@router.post('/auth/reset-password')
async def reset_password(request: Request):
    """Verify reset code and set a new password."""
    data = await request.json()
    email = data.get("email", "").strip().lower()
    code = data.get("code", "").strip()
    from rental.security import check_rate_limit_persistent, client_ip_hash
    await check_rate_limit_persistent("reset-password", client_ip_hash(request),
                                      max_requests=10, window_seconds=600)
    new_password = data.get("new_password", "").strip()

    if not email or not code or not new_password:
        raise HTTPException(status_code=400, detail="Email, código y nueva contraseña son requeridos")
    if len(new_password) < MIN_PASSWORD_LEN:
        raise HTTPException(status_code=400, detail=f"La contraseña debe tener al menos {MIN_PASSWORD_LEN} caracteres")

    # Atomically reserve one verification attempt (cross-instance safe) — blocks
    # brute-forcing the 6-digit code. find_one_and_update returns None once the
    # attempt cap is hit or the code expired.
    reset = await get_db().password_resets.find_one_and_update(
        {"email": email, "used": False,
         "expires_at": {"$gt": datetime.utcnow()},
         "attempts": {"$lt": RESET_MAX_ATTEMPTS}},
        {"$inc": {"attempts": 1}},
        return_document=True,
    )
    if not reset or not reset.get("code_hash") or not verify_password(code, reset["code_hash"]):
        raise HTTPException(status_code=400, detail="Código inválido o expirado")

    await get_db().password_resets.delete_one({"_id": reset["_id"]})

    hashed = hash_password(new_password)
    user = await get_db().app_users.find_one(
        {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}},
        {"_id": 1},
    )
    await get_db().app_users.update_one(
        {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}},
        {"$set": {
            "password_hash": hashed,
            "updated_at": datetime.utcnow(),
            "failed_login_attempts": 0,
            "locked_until": None,
        }}
    )

    # A password reset is a credential-boundary event: revoke every active
    # server-side session so a stolen session cannot survive the reset.
    if user:
        await get_db().auth_sessions.update_many(
            {"user_id": str(user["_id"]), "revoked_at": None},
            {"$set": {
                "revoked_at": datetime.now(timezone.utc),
                "revoked_reason": "password_reset",
            }},
        )

    logging.info(f"✅ Password reset successful for {email}")
    return {"success": True, "message": "Contraseña actualizada exitosamente"}


@router.put('/auth/change-password')
async def change_password(request: Request):
    """Change a password, notify the user and revoke every other session."""
    user = await auth_marketplace(request)
    data = await request.json()
    current_password = data.get("current_password", "").strip()
    new_password = data.get("new_password", "").strip()

    if not new_password or len(new_password) < MIN_PASSWORD_LEN:
        raise HTTPException(status_code=400, detail=f"La nueva contraseña debe tener al menos {MIN_PASSWORD_LEN} caracteres")

    if user.get("password_hash"):
        if not current_password:
            raise HTTPException(status_code=400, detail="Contraseña actual es requerida")
        if not verify_password(current_password, user["password_hash"]):
            raise HTTPException(status_code=401, detail="Contraseña actual incorrecta")

    hashed = hash_password(new_password)
    changed_at = datetime.now(timezone.utc)
    try:
        oid = ObjectId(user["_id"]) if not isinstance(user["_id"], ObjectId) else user["_id"]
    except:
        oid = user["_id"]

    db = get_db()
    await db.app_users.update_one(
        {"_id": oid},
        {"$set": {
            "password_hash": hashed,
            "password_changed_at": changed_at,
            "updated_at": changed_at,
        }},
    )

    current_sid = ""
    authorization = request.headers.get("Authorization", "")
    if authorization.startswith("Bearer "):
        try:
            payload = jwt.decode(
                authorization.split(" ", 1)[1],
                TENANT_JWT_SECRET,
                algorithms=["HS256"],
            )
            current_sid = str(payload.get("sid") or "")
        except Exception:
            # auth_marketplace already validated the caller. If a legacy token has
            # no usable sid, revoke all tracked sessions as the safer fallback.
            current_sid = ""

    session_query = {"user_id": str(user["_id"]), "revoked_at": None}
    if current_sid:
        session_query["sid"] = {"$ne": current_sid}
    revoked = await db.auth_sessions.update_many(
        session_query,
        {"$set": {
            "revoked_at": changed_at,
            "revoked_reason": "password_changed",
        }},
    )

    notification_sent = await send_password_changed_email(
        db,
        to_email=str(user.get("email") or ""),
        name=str(user.get("name") or ""),
        changed_at=changed_at,
    )

    msg = "Contraseña actualizada" if user.get("password_hash") else "Contraseña establecida exitosamente"
    return {
        "success": True,
        "message": msg,
        "other_sessions_revoked": int(revoked.modified_count),
        "notification_sent": notification_sent,
    }




def normalize_rental_phone(phone: str, country_code: str = '+1') -> str:
    """Normalize phone number to E.164 format"""
    digits = ''.join(filter(str.isdigit, phone))
    if len(digits) == 10:
        return f'{country_code}{digits}'
    if len(digits) == 11 and digits.startswith('1'):
        return f'+{digits}'
    if phone.startswith('+'):
        return phone
    return f'{country_code}{digits}'


@router.post('/rental/phone/send-otp')
async def rental_phone_send_otp(request: Request):
    """Send a 6-digit OTP code via SMS for Ross House Rentals users"""
    import random, os
    body = await request.json()

    # CAPTCHA gate (anti-bot — protects Twilio SMS budget).
    # OPTIONAL because the iOS/Android mobile app cannot render a Turnstile
    # widget. Web callers still send a token which is validated normally.
    from rental.turnstile_helper import verify_turnstile_token
    await verify_turnstile_token(body.get("captcha_token"), request, optional=True)

    raw_phone = body.get('phone', '').strip()
    country_code = body.get('country_code', '+1')
    
    phone = normalize_rental_phone(raw_phone, country_code)
    digits = ''.join(filter(str.isdigit, phone))
    
    if len(digits) < 10:
        raise HTTPException(status_code=400, detail='Número de teléfono inválido')

    # SEC-004: per-IP rate limit (protects Twilio budget + prevents SMS bombing
    # of arbitrary victim numbers). Max 8 SMS from same IP per 15 min.
    client_ip = request.client.host if request.client else 'unknown'
    from rental.security import hash_ip
    fifteen_min_ago = datetime.utcnow() - timedelta(minutes=15)
    ip_recent = await get_db().phone_otps.count_documents({
        'ip_address': hash_ip(client_ip),
        'source': 'rental',
        'created_at': {'$gte': fifteen_min_ago},
    })
    if ip_recent >= 8:
        raise HTTPException(status_code=429, detail='Too many SMS requests from this device. Try again later.')

    # Per-phone rate limit: max 5 OTP per phone per 10 minutes
    ten_min_ago = datetime.utcnow() - timedelta(minutes=10)
    recent_otps = await get_db().phone_otps.count_documents({
        'phone': phone,
        'source': 'rental',
        'created_at': {'$gte': ten_min_ago}
    })
    if recent_otps >= 5:
        raise HTTPException(status_code=429, detail='Demasiados intentos. Espera 10 minutos.')
    
    code = f'{100000 + secrets.randbelow(900000)}'
    now = datetime.utcnow()
    expires_at = now + timedelta(minutes=5)

    # Phase 1 hardening: persistent rate limit (survives restarts/replicas)
    from rental.security import check_rate_limit_persistent, hash_otp, client_ip_hash
    await check_rate_limit_persistent("send-otp", client_ip_hash(request),
                                      max_requests=8, window_seconds=900)
    # New code invalidates ALL previous active codes for this phone
    await get_db().phone_otps.update_many(
        {'phone': phone, 'source': 'rental', 'verified': False},
        {'$set': {'invalidated': True}})

    await get_db().phone_otps.insert_one({
        'phone': phone,
        'code_hash': hash_otp(code),  # NEVER store the OTP in plaintext
        'expires_at': expires_at,
        'created_at': now,
        'verified': False,
        'invalidated': False,
        'ip_address': client_ip_hash(request),  # hashed — no raw IP
        'attempts': 0,
        'source': 'rental',
    })
    
    # Send SMS via Twilio
    sms_sent = False
    try:
        twilio_sid = os.getenv('TWILIO_ACCOUNT_SID')
        twilio_token = os.getenv('TWILIO_AUTH_TOKEN')
        twilio_phone = os.getenv('TWILIO_PHONE_NUMBER')
        
        # Also check DB config
        if not twilio_sid:
            config_doc = await get_db().api_config.find_one({'_id': 'main'})
            if config_doc:
                twilio_sid = config_doc.get('twilio_account_sid') or config_doc.get('TWILIO_ACCOUNT_SID')
                twilio_token = config_doc.get('twilio_auth_token') or config_doc.get('TWILIO_AUTH_TOKEN')
                twilio_phone = config_doc.get('twilio_phone_number') or config_doc.get('TWILIO_PHONE_NUMBER')
        
        if twilio_sid and twilio_token and twilio_phone:
            from twilio.rest import Client
            client = Client(twilio_sid, twilio_token)
            message = client.messages.create(
                body=f'Ross House Rentals: Tu código de verificación es {code}. Expira en 5 minutos.',
                from_=twilio_phone,
                to=phone
            )
            sms_sent = True
            logging.info(f"✅ Rental OTP SMS sent to ***{phone[-4:]}: SID={message.sid}")
        else:
            logging.error("❌ Twilio credentials not found for Rental OTP")
    except Exception as e:
        logging.error(f"❌ Error sending Rental OTP SMS: {e}")
    
    # Check if user already exists in app_users
    existing_user = await get_db().app_users.find_one({
        '$or': [
            {'phone': phone},
            {'phone': phone.replace('+1', '')},
            {'phone': phone[-10:]},
            {'phone': raw_phone},
        ]
    })
    
    # Also check tenants collection
    if not existing_user:
        existing_user = await get_db().tenants.find_one({
            '$or': [
                {'phone': phone},
                {'phone': phone.replace('+1', '')},
                {'phone': phone[-10:]},
                {'phone': raw_phone},
            ]
        })
    
    return {
        'success': True,
        'sms_sent': sms_sent,
        'phone_masked': f'***-***-{phone[-4:]}',
        'is_new_user': existing_user is None,
        'expires_in_seconds': 300,
        'message': 'Código enviado por SMS' if sms_sent else 'Error enviando SMS. Intenta de nuevo.',
    }


@router.post('/rental/phone/verify-otp')
async def rental_phone_verify_otp(request: Request):
    """Verify OTP code and login/register the user in app_users collection"""
    import uuid
    body = await request.json()
    raw_phone = body.get('phone', '').strip()
    country_code = body.get('country_code', '+1')
    code = body.get('code', '').strip()
    name = body.get('name', '').strip()
    
    phone = normalize_rental_phone(raw_phone, country_code)
    
    if not code or len(code) != 6:
        raise HTTPException(status_code=400, detail='Código de 6 dígitos requerido')
    
    now = datetime.utcnow()

    # Phase 1: persistent verify rate limit per phone (anti brute-force)
    from rental.security import check_rate_limit_persistent, hash_otp
    await check_rate_limit_persistent("verify-otp", phone,
                                      max_requests=10, window_seconds=600)

    # Find the most recent valid OTP for this phone
    otp_record = await get_db().phone_otps.find_one(
        {
            'phone': phone,
            'code_hash': hash_otp(code),
            'verified': False,
            'invalidated': {'$ne': True},
            'source': 'rental',
            'expires_at': {'$gt': now},
            'attempts': {'$lt': 5},
        },
        sort=[('created_at', -1)]
    )
    
    if not otp_record:
        # Record attempt on the latest OTP
        latest = await get_db().phone_otps.find_one(
            {'phone': phone, 'verified': False, 'source': 'rental'},
            sort=[('created_at', -1)]
        )
        if latest:
            await get_db().phone_otps.update_one(
                {'_id': latest['_id']},
                {'$inc': {'attempts': 1}}
            )
        raise HTTPException(status_code=400, detail='Código incorrecto o expirado')
    
    # Mark OTP as verified
    await get_db().phone_otps.update_one(
        {'_id': otp_record['_id']},
        {'$set': {'verified': True, 'verified_at': now}}
    )
    
    # Find or create user in app_users collection
    user = await get_db().app_users.find_one({
        '$or': [
            {'phone': phone},
            {'phone': phone.replace('+1', '')},
            {'phone': phone[-10:]},
            {'phone': raw_phone},
        ]
    })
    
    # Also check tenants collection as fallback
    if not user:
        user = await get_db().tenants.find_one({
            '$or': [
                {'phone': phone},
                {'phone': phone.replace('+1', '')},
                {'phone': phone[-10:]},
                {'phone': raw_phone},
            ]
        })
        if user:
            # Migrate tenant to app_users with role=tenant
            user['role'] = user.get('role', 'tenant')
    
    if user:
        user_id = str(user['_id'])
        # Update user phone and last login
        collection = get_db().app_users if await get_db().app_users.find_one({'_id': user['_id']}) else get_db().tenants
        await collection.update_one(
            {'_id': user['_id']},
            {'$set': {'phone': phone, 'last_login': now, 'phone_verified': True}}
        )
        logging.info(f"✅ Rental Phone OTP login: ***{phone[-4:]} (existing user: {user.get('name', '')})")
    else:
        # Create new user in app_users
        user_name = name or f'Usuario {phone[-4:]}'
        phone_digits = ''.join(filter(str.isdigit, phone))
        placeholder_email = f'phone_{phone_digits}@rosshouserentals.com'
        
        new_user = {
            'phone': phone,
            'name': user_name,
            'email': placeholder_email,
            'role': 'tenant',
            'source': 'rental_app',
            'phone_verified': True,
            'auth_method': 'phone_otp',
            'profile_complete': False,  # Mark as incomplete profile
            'created_at': now,
            'last_login': now,
        }
        
        result = await get_db().app_users.insert_one(new_user)
        new_user['_id'] = result.inserted_id
        user = new_user
        user_id = str(result.inserted_id)
        logging.info(f"✅ Rental Phone OTP registration: {user_name} (***{phone[-4:]})")
    
    # Create marketplace JWT token (same as email login)
    user_id = str(user['_id'])
    email = user.get('email', '')
    role = user.get('role', 'tenant')
    token = await create_session_token(user_id, email, role, request)
    
    # Clean up old OTPs
    await get_db().phone_otps.delete_many({
        'phone': phone,
        'source': 'rental',
        'created_at': {'$lt': now - timedelta(hours=1)},
    })
    
    # Check if profile is complete
    profile_complete = user.get('profile_complete', True)
    # If user has real name and email (not placeholder), consider profile complete
    if not profile_complete:
        has_real_name = user.get('name', '').strip() and not user.get('name', '').startswith('Usuario ')
        has_real_email = user.get('email', '') and '@rosshouserentals.com' not in user.get('email', '')
        profile_complete = has_real_name and has_real_email
    
    return {
        'success': True,
        'token': token,
        'is_new_user': user.get('auth_method') == 'phone_otp' and not profile_complete,
        'profile_complete': profile_complete,
        'user': {
            'id': user_id,
            'name': user.get('name', ''),
            'email': user.get('email', ''),
            'phone': phone,
            'role': role,
            'phone_verified': True,
            'tenant_number': user.get('tenant_number', ''),
            'profile_complete': profile_complete,
        }
    }


@router.get('/marketplace/me')
async def get_marketplace_profile(request: Request):
    """Get current user profile"""
    user = await auth_marketplace(request)
    return {
        "success": True,
        "user": {
            "id": user.get("_id"),
            "name": user.get("name", ""),
            "email": user.get("email", ""),
            "phone": user.get("phone", ""),
            "role": user.get("role", "tenant"),
            "maintenance_worker_type": user.get("maintenance_worker_type"),
            "profile_photo_url": user.get("profile_photo_url", ""),
            "company_name": user.get("company_name", ""),
            "created_at": str(user.get("created_at", "")),
        }
    }


@router.put('/marketplace/me')
async def update_marketplace_profile(request: Request):
    """Update current user profile (name, phone, email, company_name, profile_photo)."""
    user = await auth_marketplace(request)
    db = get_db()
    data = await request.json()

    # Allowed fields to update
    allowed = {"name", "phone", "email", "company_name"}
    update_fields = {}

    for field in allowed:
        if field in data and data[field] is not None:
            value = str(data[field]).strip()
            if field == "email" and value:
                # Check if email already used by another user
                existing = await db.app_users.find_one({
                    "email": value,
                    "_id": {"$ne": ObjectId(user["_id"]) if not isinstance(user["_id"], ObjectId) else user["_id"]}
                })
                if existing:
                    raise HTTPException(status_code=400, detail="Este email ya está en uso por otro usuario")
            if field == "phone" and value:
                # Clean phone: keep only digits
                value = ''.join(c for c in value if c.isdigit())
            update_fields[field] = value

    if not update_fields:
        raise HTTPException(status_code=400, detail="No hay campos para actualizar")

    update_fields["updated_at"] = datetime.utcnow()

    try:
        oid = ObjectId(user["_id"]) if not isinstance(user["_id"], ObjectId) else user["_id"]
    except:
        oid = user["_id"]

    await db.app_users.update_one({"_id": oid}, {"$set": update_fields})

    # Fetch updated user
    updated = await db.app_users.find_one({"_id": oid})

    return {
        "success": True,
        "message": "Perfil actualizado exitosamente",
        "user": {
            "id": str(updated["_id"]),
            "name": updated.get("name", ""),
            "email": updated.get("email", ""),
            "phone": updated.get("phone", ""),
            "role": updated.get("role", "tenant"),
            "company_name": updated.get("company_name", ""),
        }
    }


@router.post('/marketplace/complete-profile')
async def complete_profile(request: Request):
    """Complete user profile after phone OTP registration.
    Required fields: first_name, last_name, email, password
    Enforces unique email AND unique phone per user.
    """
    user = await auth_marketplace(request)
    db = get_db()
    data = await request.json()
    
    first_name = data.get('first_name', '').strip()
    last_name = data.get('last_name', '').strip()
    email = data.get('email', '').strip().lower()
    password = data.get('password', '')
    
    # Validation
    errors = []
    if not first_name:
        errors.append("Nombre es requerido")
    if not last_name:
        errors.append("Apellido es requerido")
    if not email:
        errors.append("Email es requerido")
    elif '@' not in email or '.' not in email:
        errors.append("Email inválido")
    if not password:
        errors.append("Contraseña es requerida")
    elif len(password) < MIN_PASSWORD_LEN:
        errors.append(f"La contraseña debe tener al menos {MIN_PASSWORD_LEN} caracteres")
    
    if errors:
        raise HTTPException(status_code=400, detail=", ".join(errors))
    
    # Determine the current user's ObjectId for self-exclusion in uniqueness queries
    try:
        oid = ObjectId(user["_id"]) if not isinstance(user["_id"], ObjectId) else user["_id"]
    except Exception:
        oid = user["_id"]
    
    # ── Email uniqueness across BOTH collections ──
    existing_email = await db.app_users.find_one({
        "email": {"$regex": f"^{re.escape(email)}$", "$options": "i"},
        "_id": {"$ne": oid},
    })
    if existing_email:
        raise HTTPException(status_code=400, detail="Este email ya está registrado con otra cuenta")
    existing_email_tenant = await db.tenants.find_one({
        "email": {"$regex": f"^{re.escape(email)}$", "$options": "i"},
    })
    if existing_email_tenant:
        raise HTTPException(status_code=400, detail="Este email ya está registrado con otra cuenta")
    
    # ── Phone uniqueness across BOTH collections ──
    user_phone = (user.get("phone") or "").strip()
    if user_phone:
        # normalize for comparison
        def _norm(p):
            return (p or "").replace("-", "").replace(" ", "").replace("(", "").replace(")", "").replace("+", "")
        norm_phone = _norm(user_phone)
        if norm_phone:
            existing_phone = await db.app_users.find_one({
                "phone": user_phone,
                "_id": {"$ne": oid},
            })
            if not existing_phone:
                # Try normalized match
                async for u in db.app_users.find({"_id": {"$ne": oid}, "phone": {"$exists": True, "$ne": ""}}):
                    if _norm(u.get("phone", "")) == norm_phone:
                        existing_phone = u
                        break
            if existing_phone:
                raise HTTPException(status_code=400, detail="Este teléfono ya está registrado con otra cuenta")
    
    full_name = f"{first_name} {last_name}"
    
    update_data = {
        "first_name": first_name,
        "last_name": last_name,
        "name": full_name,
        "email": email,
        "password_hash": hash_password(password),
        "profile_complete": True,
        "profile_completed_at": datetime.utcnow(),
        "updated_at": datetime.utcnow(),
    }
    
    await db.app_users.update_one({"_id": oid}, {"$set": update_data})
    
    # Fetch updated user
    updated = await db.app_users.find_one({"_id": oid})
    
    logging.info(f"✅ Profile completed for user: {full_name} ({email}) — password set")
    
    # ─── Send welcome email + SMS (non-blocking) ───
    try:
        from rental.tenant_router import _send_welcome_email_self_registered, _send_welcome_sms
        await _send_welcome_email_self_registered(email, full_name)
    except Exception as e:
        logging.warning(f"Welcome email failed (non-fatal): {e}")
    try:
        from rental.tenant_router import _send_welcome_sms
        if user_phone:
            await _send_welcome_sms(user_phone, full_name)
    except Exception as e:
        logging.warning(f"Welcome SMS failed (non-fatal): {e}")
    
    return {
        "success": True,
        "message": "¡Perfil completado exitosamente! Ya puedes iniciar sesión con tu email y contraseña.",
        "user": {
            "id": str(updated["_id"]),
            "name": updated.get("name", ""),
            "first_name": updated.get("first_name", ""),
            "last_name": updated.get("last_name", ""),
            "email": updated.get("email", ""),
            "phone": updated.get("phone", ""),
            "role": updated.get("role", "tenant"),
            "profile_complete": True,
            "has_password": True,
        }
    }




# ═══════════════════════════════════════════════════════════════════════════════
# DELETE ACCOUNT (Apple App Store Requirement)
# ═══════════════════════════════════════════════════════════════════════════════

@router.delete('/marketplace/delete-account')
async def marketplace_delete_account(request: Request):
    """Close the authenticated app account; retained records are disclosed."""
    from rental.account_deletion import close_app_account
    user = await auth_marketplace(request)
    return await close_app_account(get_db(), user)
