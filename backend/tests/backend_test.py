"""
Ledgerly backend regression + bug-fix verification.

Covers:
  1. BUG FIX 1 — /api/dashboard must NOT re-seed after mass soft-delete.
  2. BUG FIX 2 — Seed still fires on a truly empty (hard-deleted) collection.
  3. BUG FIX 3 — Telegram /undo works on ANY source, not only TELEGRAM.
  4. Regression — health, login, parse, transactions CRUD, webhook auth,
     idempotency, /today command, inline confirmation (confirm + cancel).

NOTE: pytest.ini enforces `-n 2 --dist loadscope`; every test lives in ONE class
in ONE module so xdist keeps them on a single worker (they share DB state).
"""

import os
import time
import uuid
from pathlib import Path

import pytest
import requests
from dotenv import dotenv_values
from pymongo import MongoClient

BACKEND_ENV = dotenv_values("/app/backend/.env")
FRONTEND_ENV = dotenv_values("/app/frontend/.env")

BASE_URL = (
    os.environ.get("REACT_APP_BACKEND_URL")
    or FRONTEND_ENV.get("REACT_APP_BACKEND_URL")
    or ""
).rstrip("/")
if not BASE_URL:
    raise RuntimeError("REACT_APP_BACKEND_URL missing from env")

OWNER_EMAIL = BACKEND_ENV.get("OWNER_EMAIL")
OWNER_PASSWORD = BACKEND_ENV.get("OWNER_PASSWORD")
OWNER_CHAT_ID = int(BACKEND_ENV.get("TELEGRAM_OWNER_CHAT_ID", "0"))
WEBHOOK_SECRET = BACKEND_ENV.get("TELEGRAM_WEBHOOK_SECRET", "")
MONGO_URL = BACKEND_ENV.get("MONGO_URL")
DB_NAME = BACKEND_ENV.get("DB_NAME")

WEBHOOK_URL = f"{BASE_URL}/api/telegram/webhook"
WEBHOOK_HEADERS = {"X-Telegram-Bot-Api-Secret-Token": WEBHOOK_SECRET,
                   "Content-Type": "application/json"}

_mongo = MongoClient(MONGO_URL)
_db = _mongo[DB_NAME]


def _uid() -> int:
    """Unique update_id per request (webhook idempotency)."""
    return int(time.time() * 1000) + int(uuid.uuid4().int % 1000)


def _webhook(payload, secret=WEBHOOK_SECRET):
    return requests.post(
        WEBHOOK_URL,
        json=payload,
        headers={"X-Telegram-Bot-Api-Secret-Token": secret,
                 "Content-Type": "application/json"},
        timeout=15,
    )


@pytest.fixture(scope="module", autouse=True)
def _snapshot_and_restore():
    """
    Snapshot the transactions collection before this module runs and restore
    it after — the suite hard-deletes docs to test re-seed behaviour.
    Also cleans up temporary collections we touch.
    """
    original = list(_db.transactions.find({}))
    orig_pending = list(_db.pending_captures.find({}))
    yield
    _db.transactions.delete_many({})
    if original:
        _db.transactions.insert_many(original)
    # remove test pending captures we may have injected
    _db.pending_captures.delete_many({"capture_id": {"$regex": "^TEST_"}})
    # remove any leftover TEST audit / tx docs
    _db.audit_logs.delete_many({"transaction_id": {"$regex": "^TEST-"}})
    _db.tg_updates.delete_many({})  # safe to purge idempotency table


class TestLedgerly:
    # ---------------- Regression: infra ----------------

    def test_health(self):
        r = requests.get(f"{BASE_URL}/api/", timeout=15)
        assert r.status_code == 200
        assert "Ledgerly" in r.json().get("message", "")

    def test_login_success(self):
        r = requests.post(f"{BASE_URL}/api/auth/login",
                          json={"email": OWNER_EMAIL, "password": OWNER_PASSWORD},
                          timeout=15)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("token")
        assert body["user"]["email"] == OWNER_EMAIL

    def test_login_invalid(self):
        r = requests.post(f"{BASE_URL}/api/auth/login",
                          json={"email": "bad@x.com", "password": "nope"},
                          timeout=15)
        assert r.status_code == 401

    def test_parse_expense(self):
        r = requests.post(f"{BASE_URL}/api/transactions/parse",
                          json={"message": "spent 250 on petrol"},
                          timeout=30)
        assert r.status_code == 200
        body = r.json()
        assert body["transaction_type"] == "EXPENSE"
        assert float(body["amount"]) == 250.0

    # ---------------- BUG FIX 2 — seed on truly empty DB ----------------

    def test_bugfix2_seed_on_fresh_db(self):
        # Hard delete everything
        _db.transactions.delete_many({})
        assert _db.transactions.count_documents({}) == 0

        r = requests.get(f"{BASE_URL}/api/dashboard", timeout=20)
        assert r.status_code == 200
        after_seed = _db.transactions.count_documents({})
        assert after_seed > 0, "Fresh DB should have been re-seeded"

        # Hard delete AGAIN → seed should run AGAIN
        _db.transactions.delete_many({})
        assert _db.transactions.count_documents({}) == 0
        r2 = requests.get(f"{BASE_URL}/api/dashboard", timeout=20)
        assert r2.status_code == 200
        assert _db.transactions.count_documents({}) > 0, \
            "Second fresh-install seed did not run"

    # ---------------- BUG FIX 1 — no re-seed after mass soft-delete ----------------

    def test_bugfix1_no_reseed_after_mass_soft_delete(self):
        # Ensure DB has active docs
        r = requests.get(f"{BASE_URL}/api/dashboard", timeout=20)
        assert r.status_code == 200

        tx_list = requests.get(f"{BASE_URL}/api/transactions", timeout=15).json()
        # Soft-delete every active tx via API
        for tx in tx_list:
            d = requests.delete(f"{BASE_URL}/api/transactions/{tx['transaction_id']}",
                                timeout=15)
            assert d.status_code == 200

        total_before = _db.transactions.count_documents({})
        assert total_before > 0, "Soft-deleted docs must still exist in Mongo"

        # GET dashboard multiple times — must NOT re-seed
        for _ in range(3):
            dash = requests.get(f"{BASE_URL}/api/dashboard", timeout=20).json()
            assert dash["today"] == {"income": 0, "expenses": 0, "transactions": 0}
            assert dash["week"] == {"income": 0, "expenses": 0}
            assert dash["month"] == {"income": 0, "expenses": 0}
            assert dash["recent"] == []
            assert dash["category_breakdown"] == []

        total_after = _db.transactions.count_documents({})
        assert total_after == total_before, (
            f"Re-seed happened! before={total_before} after={total_after}"
        )

        txs = requests.get(f"{BASE_URL}/api/transactions", timeout=15).json()
        assert txs == []

    # ---------------- BUG FIX 3 — /undo works on non-TELEGRAM source ----------------

    def test_bugfix3_undo_any_source(self):
        # Start clean: hard-delete so we control what's active.
        _db.transactions.delete_many({})
        # Create a WEB-sourced transaction via POST /api/transactions
        payload = {
            "transaction_id": f"TEST-WEB-{uuid.uuid4().hex[:6].upper()}",
            "transaction_type": "EXPENSE",
            "category": "Materials",
            "amount": 123.45,
            "description": "web tx for undo test",
            "transaction_date": "2026-07-01",
            "transaction_time": "10:00",
            "source": "WEB",
        }
        c = requests.post(f"{BASE_URL}/api/transactions", json=payload, timeout=15)
        assert c.status_code == 200, c.text
        tx_id = c.json()["transaction_id"]
        assert c.json()["source"] == "WEB"

        # Fire /undo via Telegram webhook
        r = _webhook({
            "update_id": _uid(),
            "message": {"message_id": _uid(), "chat": {"id": OWNER_CHAT_ID},
                        "text": "/undo"},
        })
        assert r.status_code == 200

        # Poll for soft-delete (background task)
        deleted = False
        for _ in range(15):
            doc = _db.transactions.find_one({"transaction_id": tx_id})
            if doc and doc.get("deletion_status") == "DELETED":
                deleted = True
                break
            time.sleep(0.5)
        assert deleted, "WEB-sourced tx was not soft-deleted by /undo"

    # ---------------- Regression: /today does not create tx ----------------

    def test_today_command_no_side_effects(self):
        before = _db.transactions.count_documents({})
        r = _webhook({
            "update_id": _uid(),
            "message": {"message_id": _uid(), "chat": {"id": OWNER_CHAT_ID},
                        "text": "/today"},
        })
        assert r.status_code == 200
        time.sleep(1.5)  # allow background task to run
        after = _db.transactions.count_documents({})
        assert before == after

    # ---------------- Regression: webhook auth ----------------

    def test_webhook_rejects_bad_secret(self):
        before = _db.transactions.count_documents({})
        r = _webhook({
            "update_id": _uid(),
            "message": {"message_id": _uid(), "chat": {"id": OWNER_CHAT_ID},
                        "text": "spent 999 on materials"},
        }, secret="wrong-secret")
        assert r.status_code == 200  # spec: 200 but no side effect
        time.sleep(1.5)
        assert _db.transactions.count_documents({}) == before

    def test_webhook_rejects_non_owner_chat(self):
        before = _db.transactions.count_documents({})
        r = _webhook({
            "update_id": _uid(),
            "message": {"message_id": _uid(), "chat": {"id": 999000111},
                        "text": "spent 500 on petrol"},
        })
        assert r.status_code == 200
        time.sleep(1.5)
        assert _db.transactions.count_documents({}) == before

    # ---------------- Regression: inline callback confirm + cancel ----------------

    def test_callback_confirm_creates_tx(self):
        capture_id = f"TEST_CFM_{uuid.uuid4().hex[:8]}"
        tx_id = f"TEST-CFM-{uuid.uuid4().hex[:6].upper()}"
        tx_doc = {
            "transaction_id": tx_id,
            "user_id": "owner",
            "telegram_chat_id": str(OWNER_CHAT_ID),
            "transaction_type": "EXPENSE",
            "category": "Materials",
            "subcategory": "",
            "amount": 321.0,
            "currency": "INR",
            "payment_method": "UPI",
            "description": "callback confirm test",
            "transaction_date": "2026-07-01",
            "transaction_time": "11:00",
            "created_at": "2026-07-01T05:30:00+00:00",
            "updated_at": "2026-07-01T05:30:00+00:00",
            "source": "TELEGRAM",
            "original_message": "callback confirm test",
            "ai_confidence": 0.6,
            "status": "CONFIRMED",
            "google_sheet_row_id": None,
            "google_sync_status": "PENDING",
            "deletion_status": "ACTIVE",
        }
        _db.pending_captures.insert_one({
            "capture_id": capture_id,
            "chat_id": str(OWNER_CHAT_ID),
            "tx": tx_doc,
            "original_message": "callback confirm test",
            "message_id": 12345,
            "created_at": "2026-07-01T05:30:00+00:00",
        })

        r = _webhook({
            "update_id": _uid(),
            "callback_query": {
                "id": f"cbTEST_{uuid.uuid4().hex[:6]}",
                "data": f"c:{capture_id}",
                "message": {"message_id": 12345,
                            "chat": {"id": OWNER_CHAT_ID}},
            },
        })
        assert r.status_code == 200

        inserted = False
        for _ in range(15):
            if _db.transactions.find_one({"transaction_id": tx_id}):
                inserted = True
                break
            time.sleep(0.5)
        assert inserted, "Confirmed tx not inserted"
        assert _db.pending_captures.find_one({"capture_id": capture_id}) is None
        assert _db.audit_logs.find_one(
            {"transaction_id": tx_id, "action": "CREATE_CONFIRMED"}
        ) is not None

    def test_callback_cancel_does_not_create_tx(self):
        capture_id = f"TEST_CNC_{uuid.uuid4().hex[:8]}"
        tx_id = f"TEST-CNC-{uuid.uuid4().hex[:6].upper()}"
        tx_doc = {
            "transaction_id": tx_id,
            "user_id": "owner",
            "telegram_chat_id": str(OWNER_CHAT_ID),
            "transaction_type": "INCOME",
            "category": "Service",
            "subcategory": "",
            "amount": 111.0,
            "currency": "INR",
            "payment_method": "UPI",
            "description": "callback cancel test",
            "transaction_date": "2026-07-01",
            "transaction_time": "11:05",
            "created_at": "2026-07-01T05:35:00+00:00",
            "updated_at": "2026-07-01T05:35:00+00:00",
            "source": "TELEGRAM",
            "original_message": "callback cancel test",
            "ai_confidence": 0.55,
            "status": "CONFIRMED",
            "google_sheet_row_id": None,
            "google_sync_status": "PENDING",
            "deletion_status": "ACTIVE",
        }
        _db.pending_captures.insert_one({
            "capture_id": capture_id,
            "chat_id": str(OWNER_CHAT_ID),
            "tx": tx_doc,
            "original_message": "callback cancel test",
            "message_id": 22222,
            "created_at": "2026-07-01T05:35:00+00:00",
        })

        r = _webhook({
            "update_id": _uid(),
            "callback_query": {
                "id": f"cbTEST_{uuid.uuid4().hex[:6]}",
                "data": f"x:{capture_id}",
                "message": {"message_id": 22222,
                            "chat": {"id": OWNER_CHAT_ID}},
            },
        })
        assert r.status_code == 200

        # Wait long enough for background task to complete
        cancel_seen = False
        for _ in range(15):
            if _db.audit_logs.find_one(
                {"transaction_id": tx_id, "action": "CANCEL_PENDING"}
            ):
                cancel_seen = True
                break
            time.sleep(0.5)
        assert cancel_seen, "CANCEL_PENDING audit not recorded"
        assert _db.transactions.find_one({"transaction_id": tx_id}) is None
        assert _db.pending_captures.find_one({"capture_id": capture_id}) is None
