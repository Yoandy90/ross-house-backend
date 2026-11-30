"""Tenant-selection compliance.

1. Texas Property Code § 92.3515 — the landlord must make its written tenant
   selection criteria available when it gives out a rental application, and the
   applicant signs an acknowledgment. Applications are refused unless the
   applicant acknowledged the current version of the criteria; the
   acknowledgment (version, time, typed name) is stored on the application.

2. Fair Credit Reporting Act § 615(a) — when a consumer report (credit,
   background, eviction) contributes to denying an applicant, or to asking for
   a co-signer or a larger deposit, the applicant must get an adverse action
   notice naming the reporting agency, saying the agency did not make the
   decision, and explaining the right to a free report within 60 days and to
   dispute it. ``POST /admin/rental-applications/{id}/adverse-action`` sends
   it and records it; marking a screened application as rejected requires it.

The default criteria text is a starting template: the company must review it
and save its own policy in Admin → Configuración → Criterios de selección.
"""
import hashlib
import html as _html
from datetime import datetime, timezone

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request

from rental.shared import auth_admin, get_db

router = APIRouter()

DEFAULT_CRITERIA = {
    "es": (
        "CRITERIOS DE SELECCIÓN DE INQUILINOS — Ross House Rentals LLC\n\n"
        "Al evaluar una solicitud podemos considerar: historial de renta y desalojos, "
        "historial de crédito, antecedentes penales, ingresos actuales y verificación de empleo, "
        "y la exactitud de la información de la solicitud.\n\n"
        "Si usted no cumple con estos criterios, o si proporciona información inexacta o "
        "incompleta, su solicitud puede ser rechazada y la cuota de solicitud no será reembolsada.\n\n"
        "No discriminamos por raza, color, religión, sexo, origen nacional, discapacidad o "
        "estado familiar."
    ),
    "en": (
        "TENANT SELECTION CRITERIA — Ross House Rentals LLC\n\n"
        "When evaluating an application we may consider: rental and eviction history, credit "
        "history, criminal history, current income and employment verification, and the "
        "accuracy of the information in the application.\n\n"
        "If you do not meet these criteria, or if you provide inaccurate or incomplete "
        "information, your application may be rejected and your application fee will not be "
        "refunded.\n\n"
        "We do not discriminate based on race, color, religion, sex, national origin, "
        "disability or familial status."
    ),
}

ACK_TEXT = {
    "es": "Firmo este acuse para indicar que he tenido la oportunidad de revisar los criterios de selección de inquilinos del arrendador.",
    "en": "Signing this acknowledgment indicates that I have had the opportunity to review the landlord's tenant selection criteria.",
}

_DOC_ID = "tenant_selection_criteria"


def _version(texts: dict) -> str:
    return hashlib.sha256((texts.get("es", "") + "\n---\n" + texts.get("en", "")).encode()).hexdigest()[:12]


async def current_criteria() -> dict:
    doc = await get_db().legal_settings.find_one({"_id": _DOC_ID}) or {}
    texts = {"es": doc.get("es") or DEFAULT_CRITERIA["es"], "en": doc.get("en") or DEFAULT_CRITERIA["en"]}
    return {
        "version": _version(texts),
        "es": texts["es"],
        "en": texts["en"],
        "acknowledgment": ACK_TEXT,
        "is_default": not (doc.get("es") or doc.get("en")),
        "updated_at": doc.get("updated_at").isoformat() if doc.get("updated_at") else None,
    }


async def require_criteria_ack(data: dict, request: Request | None = None) -> dict:
    """Validate the applicant's acknowledgment and return the record to store."""
    ack = data.get("criteria_acknowledgment") or {}
    current = await current_criteria()
    if not isinstance(ack, dict) or ack.get("acknowledged") is not True:
        raise HTTPException(status_code=400, detail="tenant_selection_criteria_ack_required")
    if ack.get("version") != current["version"]:
        raise HTTPException(status_code=409, detail="tenant_selection_criteria_changed")
    signed_name = str(ack.get("signed_name") or "").strip()
    if len(signed_name) < 2 or len(signed_name) > 120:
        raise HTTPException(status_code=400, detail="tenant_selection_criteria_signature_required")
    from rental.security import client_ip_hash
    return {
        "version": current["version"],
        "language": "en" if ack.get("language") == "en" else "es",
        "signed_name": signed_name,
        "acknowledged_at": datetime.now(timezone.utc),
        "ip_hash": client_ip_hash(request) if request else "",
    }


@router.get("/public/tenant-selection-criteria")
async def public_criteria():
    return {"success": True, "criteria": await current_criteria()}


@router.get("/admin/tenant-selection-criteria")
async def admin_get_criteria(request: Request):
    await auth_admin(request)
    return {"success": True, "criteria": await current_criteria()}


@router.put("/admin/tenant-selection-criteria")
async def admin_set_criteria(request: Request):
    admin = await auth_admin(request)
    data = await request.json()
    es = str(data.get("es") or "").strip()
    en = str(data.get("en") or "").strip()
    if len(es) < 50 or len(en) < 50 or len(es) > 20000 or len(en) > 20000:
        raise HTTPException(status_code=400, detail="criteria_text_invalid")
    await get_db().legal_settings.update_one(
        {"_id": _DOC_ID},
        {"$set": {"es": es, "en": en, "updated_at": datetime.now(timezone.utc),
                  "updated_by": str(admin.get("email") or admin.get("_id") or "admin")}},
        upsert=True,
    )
    return {"success": True, "criteria": await current_criteria()}


# ─────────────────────────── FCRA adverse action ───────────────────────────

ACTIONS = {
    "denied": "su solicitud de renta fue rechazada",
    "cosigner_required": "se requiere un codeudor (co-signer) para aprobar su solicitud",
    "higher_deposit": "se requiere un depósito mayor para aprobar su solicitud",
    "other": "se tomó una decisión desfavorable sobre su solicitud",
}


def _adverse_action_email(name: str, action_text: str, agency: dict, score: dict | None,
                          company: str) -> tuple[str, str, str]:
    e = _html.escape
    subject = f"Aviso sobre su solicitud de renta — {company}"
    score_lines = ""
    score_html = ""
    if score:
        score_lines = (
            f"\nPuntaje de crédito usado: {score.get('score')} (rango {score.get('range', '')}).\n"
            f"Factores principales: {score.get('key_factors', '')}\n"
        )
        score_html = (
            f"<p>Puntaje de crédito usado: <b>{e(str(score.get('score')))}</b> "
            f"(rango {e(str(score.get('range', '')))}).<br/>Factores principales que lo afectaron: "
            f"{e(str(score.get('key_factors', '')))}</p>"
        )
    body = (
        f"Hola {name},\n\n"
        f"Le informamos que {action_text}. Esta decisión se basó total o parcialmente en "
        f"información de un reporte del consumidor obtenido de:\n\n"
        f"{agency['name']}\n{agency['address']}\n{agency['phone']}\n"
        f"{('Sitio web: ' + agency['website']) if agency.get('website') else ''}\n\n"
        "La agencia de reportes del consumidor no tomó esta decisión y no puede explicarle "
        "por qué se tomó.\n\n"
        "Usted tiene derecho a obtener una copia gratuita de su reporte de esa agencia si la "
        "solicita dentro de los 60 días siguientes a recibir este aviso, y a disputar con la "
        "agencia la exactitud o integridad de cualquier información del reporte.\n"
        f"{score_lines}\n"
        f"{company}\n"
    )
    html_body = (
        f"<div style=\"font-family:Helvetica,Arial,sans-serif;max-width:560px;margin:auto;color:#111;\">"
        f"<p>Hola {e(name)},</p>"
        f"<p>Le informamos que <b>{e(action_text)}</b>. Esta decisión se basó total o parcialmente "
        f"en información de un reporte del consumidor obtenido de:</p>"
        f"<p style=\"padding:12px;background:#f4f4f5;border-radius:8px;\"><b>{e(agency['name'])}</b><br/>"
        f"{e(agency['address'])}<br/>{e(agency['phone'])}"
        f"{('<br/>' + e(agency['website'])) if agency.get('website') else ''}</p>"
        "<p>La agencia de reportes del consumidor <b>no tomó esta decisión</b> y no puede "
        "explicarle por qué se tomó.</p>"
        "<p>Usted tiene derecho a obtener una <b>copia gratuita</b> de su reporte de esa agencia "
        "si la solicita dentro de los <b>60 días</b> siguientes a recibir este aviso, y a "
        "<b>disputar</b> con la agencia la exactitud o integridad de cualquier información del "
        "reporte.</p>"
        f"{score_html}<p>{e(company)}</p></div>"
    )
    return subject, body, html_body


@router.post("/admin/rental-applications/{app_id}/adverse-action")
async def send_adverse_action_notice(app_id: str, request: Request):
    """Body: {action: denied|cosigner_required|higher_deposit|other,
              agency: {name, address, phone, website?},
              credit_score?: {score, range, key_factors}}"""
    admin = await auth_admin(request)
    if not ObjectId.is_valid(app_id):
        raise HTTPException(status_code=400, detail="ID inválido")
    data = await request.json()
    action = str(data.get("action") or "")
    if action not in ACTIONS:
        raise HTTPException(status_code=400, detail="adverse_action_type_invalid")
    agency_in = data.get("agency") or {}
    agency = {k: str(agency_in.get(k) or "").strip()[:200] for k in ("name", "address", "phone", "website")}
    if not agency["name"] or not agency["address"] or not agency["phone"]:
        raise HTTPException(status_code=400, detail="adverse_action_agency_required")
    score = data.get("credit_score")
    if score is not None:
        if not isinstance(score, dict) or not score.get("score") or not score.get("key_factors"):
            raise HTTPException(status_code=400, detail="credit_score_disclosure_incomplete")

    db = get_db()
    a = await db.rental_applications.find_one({"_id": ObjectId(app_id)})
    if not a:
        raise HTTPException(status_code=404, detail="Aplicación no encontrada")
    to_email = (a.get("email") or "").strip()
    if not to_email:
        raise HTTPException(status_code=400, detail="La aplicación no tiene email: entrega el aviso por escrito y regístralo")

    cfg = await db.rental_config.find_one({"type": "company"}) or {}
    company = cfg.get("name") or cfg.get("company_name") or "Ross House Rentals LLC"
    subject, plain, html_body = _adverse_action_email(
        a.get("name", ""), ACTIONS[action], agency, score, company)
    from rental.tenant_leads_router import _send_email
    sent = await _send_email(to_email, subject, plain, html=html_body)
    if not sent:
        raise HTTPException(status_code=502, detail="No se pudo enviar el aviso; reintenta")

    record = {
        "action": action,
        "agency": agency,
        "credit_score_disclosed": bool(score),
        "sent_to": to_email,
        "sent_at": datetime.now(timezone.utc),
        "sent_by": str(admin.get("email") or admin.get("_id") or "admin"),
    }
    await db.rental_applications.update_one(
        {"_id": a["_id"]},
        {"$set": {"adverse_action": record, "updated_at": datetime.utcnow()},
         "$push": {"adverse_action_history": record}},
    )
    return {"success": True, "adverse_action": {**record, "sent_at": record["sent_at"].isoformat()}}


def requires_adverse_action(application: dict) -> bool:
    """A screened application can only be rejected after the FCRA notice."""
    screening = application.get("screening") or {}
    results = screening.get("results") or {}
    has_report_data = (
        results.get("credit_score") is not None
        or results.get("criminal_records") in ("clean", "found")
        or results.get("eviction_records") in ("clean", "found")
        or bool(screening.get("report"))
    )
    screened = screening.get("status") == "completed" or has_report_data
    return screened and not application.get("adverse_action")
