"""Helcim Fee Saver: the card convenience fee is shown in the modal and a rent
payment charged with that fee still completes; nothing else may differ."""
import asyncio
import hashlib
import json
from unittest.mock import MagicMock

from rental import payment_processors_core as processors

fee = processors._helcim_convenience_fee_cents
CARD = {"cardToken": "tok", "cardType": "VI", "cardNumber": "4111********1111"}
ACH = {"bankToken": "bank", "bankAccountNumber": "*****6789"}


def test_exact_amount_has_no_fee():
    assert fee(CARD, 110000, 110000) == 0
    assert fee(ACH, 110000, 110000) == 0


def test_card_fee_within_fee_saver_limit_is_accepted():
    assert fee(CARD, 110000, 113300) == 3300          # about 3%
    assert fee(CARD, 110000, 110000 + 4400 + 100) == 4500  # the maximum allowed


def test_overcharge_beyond_limit_or_underpayment_is_rejected():
    assert fee(CARD, 110000, 110000 + 4400 + 101) is None
    assert fee(CARD, 110000, 109999) is None


def test_ach_must_match_exactly():
    assert fee(ACH, 110000, 110001) is None


class _Sessions:
    def __init__(self, doc):
        self.doc = doc
        self.updates = []

    async def find_one(self, query):
        return self.doc

    async def update_one(self, filt, update):
        self.updates.append(update)
        return MagicMock()


def _complete(monkeypatch, tx):
    sessions = _Sessions({"_id": "s1", "checkout_token": "ct", "secret_token": "sec",
                          "amount_cents": 110000, "status": "pending"})
    db = MagicMock()
    db.helcim_checkout_sessions = sessions
    monkeypatch.setattr(processors, "get_db", lambda: db)
    completed = []

    async def complete(*args):
        completed.append(args)

    monkeypatch.setattr(processors, "_try_complete_from_webhook", complete)
    canonical = json.dumps(tx, separators=(",", ":"), ensure_ascii=True)
    raw = json.dumps({"data": tx, "hash": hashlib.sha256((canonical + "sec").encode()).hexdigest()})
    req = MagicMock()

    async def body():
        return {"checkout_token": "ct", "raw_data_response": raw}

    req.json = body
    result = asyncio.run(processors.helcim_complete(req))
    return result, sessions, completed


def test_card_payment_with_convenience_fee_completes_rent(monkeypatch):
    tx = {**CARD, "amount": "1133.00", "currency": "USD", "status": "APPROVED", "transactionId": "T9"}
    result, sessions, completed = _complete(monkeypatch, tx)
    assert result["status"] == "paid" and completed
    saved = sessions.updates[0]["$set"]
    assert saved["charged_cents"] == 113300 and saved["convenience_fee_cents"] == 3300


def test_initialize_asks_helcim_to_show_the_fee(monkeypatch):
    sent = {}

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            sent.update(json)
            resp = MagicMock(status_code=200)
            resp.json = lambda: {"checkoutToken": "ct", "secretToken": "st"}
            return resp

    async def active():
        return "helcim", {"api_token": "x"}

    db = MagicMock()

    async def insert(doc):
        return MagicMock()

    db.helcim_checkout_sessions.insert_one = insert
    monkeypatch.setattr(processors, "get_db", lambda: db)
    monkeypatch.setattr(processors.httpx, "AsyncClient", Client)
    monkeypatch.setattr(processors, "_public_base_url", lambda: "https://pay.example")
    monkeypatch.setattr(processors, "get_active_processor", active)
    out = asyncio.run(processors.create_hosted_checkout(amount_cents=110000, reference="Renta"))
    assert out["processor"] == "helcim"
    assert sent["hasConvenienceFee"] == 1 and sent["paymentMethod"] == "cc-ach"
    assert sent["amount"] == 1100.0
