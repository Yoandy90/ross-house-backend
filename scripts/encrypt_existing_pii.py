"""Encrypt bank numbers and W-9 TINs that were stored in plaintext.

Dry run by default; pass --apply to write. Needs MONGO_URL, DB_NAME and
VAULT_ENCRYPTION_KEY (the same key the API uses). Idempotent: values that are
already encrypted are left alone.

    python scripts/encrypt_existing_pii.py            # count only
    python scripts/encrypt_existing_pii.py --apply    # encrypt in place
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

from rental.pii_crypto import encrypt_field, is_encrypted  # noqa: E402


async def main(apply: bool) -> None:
    db = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
    banking = providers = 0

    async for doc in db.owner_banking.find({}):
        update = {f: encrypt_field(doc[f]) for f in ("routing_number", "account_number")
                  if doc.get(f) and not is_encrypted(doc[f])}
        if update:
            banking += 1
            if apply:
                await db.owner_banking.update_one({"_id": doc["_id"]}, {"$set": update})

    async for doc in db.service_providers.find({"w9.tin": {"$exists": True, "$ne": ""}}):
        tin = (doc.get("w9") or {}).get("tin")
        if tin and not is_encrypted(tin):
            providers += 1
            if apply:
                await db.service_providers.update_one(
                    {"_id": doc["_id"]}, {"$set": {"w9.tin": encrypt_field(tin)}})

    verb = "Encrypted" if apply else "Would encrypt"
    print(f"{verb}: {banking} owner_banking record(s), {providers} W-9 TIN(s).")


if __name__ == "__main__":
    asyncio.run(main("--apply" in sys.argv))
