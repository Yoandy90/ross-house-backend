"""Field-level encryption for sensitive identifiers (bank account and routing
numbers, SSN/EIN).

Values are encrypted with Fernet using VAULT_ENCRYPTION_KEY, the same key the
payment vault uses, and stored as ``enc:v1:<token>``. Values written before
this change are plaintext; ``decrypt_field`` returns them unchanged so nothing
breaks, and ``scripts/encrypt_existing_pii.py`` converts them in place.
"""
import os

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

PREFIX = "enc:v1:"


def _fernet() -> Fernet:
    raw = os.environ.get("VAULT_ENCRYPTION_KEY")
    if not raw:
        raise HTTPException(
            status_code=503,
            detail="Cifrado no configurado: falta VAULT_ENCRYPTION_KEY en el environment.",
        )
    return Fernet(raw.encode() if isinstance(raw, str) else raw)


def is_encrypted(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt_field(value) -> str:
    """Encrypt a non-empty string; empty stays empty; already-encrypted is kept."""
    if value is None or value == "":
        return ""
    value = str(value)
    if is_encrypted(value):
        return value
    return PREFIX + _fernet().encrypt(value.encode()).decode()


def decrypt_field(value) -> str:
    """Plaintext for an encrypted value; legacy plaintext is returned as-is."""
    if not value:
        return ""
    if not is_encrypted(value):
        return str(value)
    try:
        return _fernet().decrypt(value[len(PREFIX):].encode()).decode()
    except InvalidToken as exc:
        raise HTTPException(status_code=500, detail="pii_decrypt_failed") from exc
