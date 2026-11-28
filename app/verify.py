from datetime import datetime, timedelta
import secrets
from app.config import settings
from app.db import db
from app.receipt_client import fetch_receipt, ReceiptError
from app.parser import parse as parse_receipt, InvalidReceipt
from app.cbe_receipt_client import fetch_cbe_receipt, CBEError
from app.cbe_parser import parse_cbe, InvalidCBEReceipt
from app.matcher import strict_match
from app.amounts import make_unique_amount


# ---------- order creation ----------

async def create_order(base_amount: float, owner_id: int | None = None,
                       payer_phone: str | None = None,
                       method: str = "telebirr",
                       external_ref: str | None = None) -> dict:
    now = datetime.utcnow()
    expires = now + timedelta(minutes=settings.ref_ttl_minutes)
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # unique_amount has a UNIQUE constraint across ALL rows — every
        # historical amount is unavailable until its row is deleted.
        taken = {r["unique_amount"] for r in conn.execute(
            "SELECT unique_amount FROM orders"
        ).fetchall()}
        amt = make_unique_amount(base_amount, taken)
        ref = secrets.token_urlsafe(6).upper().replace("-", "").replace("_", "")
        conn.execute("""
            INSERT INTO orders (public_ref, base_amount, unique_amount, owner_id,
                                payer_phone, created_at, expires_at, method, external_ref)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (ref, base_amount, amt, owner_id, payer_phone,
              now.isoformat(), expires.isoformat(), method, external_ref))
        conn.execute("COMMIT")

    pay_to = (settings.telebirr_merchant_phone if method == "telebirr"
              else settings.cbe_merchant_account)
    return {
        "order_ref": ref,
        "pay_exact_amount": amt,
        "currency": "ETB",
        "pay_to": pay_to,
        "expires_at": expires.isoformat(),
        "method": method,
        "owner_id": owner_id,
        "external_ref": external_ref,
    }


# ---------- verification ----------

async def verify_reference(order_ref: str, reference: str,
                           requester_id: int | None = None,
                           is_admin: bool = False) -> dict:
    reference = reference.strip()

    # 1) load order
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE public_ref = ?", (order_ref,)
        ).fetchone()
    order = dict(row) if row else None

    if order is None:
        return {"ok": False, "reason": "order_not_found"}

    if not is_admin and order.get("owner_id") is not None \
            and order["owner_id"] != requester_id:
        return {"ok": False, "reason": "not_your_order"}

    method = (order.get("method") or "telebirr").lower()

    # 2) fetch + parse by method
    if method == "cbe":
        try:
            _url, data, html_hash = await fetch_cbe_receipt(reference)
        except CBEError as e:
            return {"ok": False, "reason": e.detail}
        try:
            receipt = parse_cbe(data)
        except InvalidCBEReceipt as e:
            return {"ok": False, "reason": f"invalid_reference: {e}"}
        raw_html = str(data)
    else:
        reference = reference.upper()
        try:
            html, html_hash = await fetch_receipt(reference)
        except ReceiptError as e:
            return {"ok": False, "reason": e.detail}
        try:
            receipt = parse_receipt(html)
        except InvalidReceipt as e:
            return {"ok": False, "reason": f"invalid_reference: {e}"}
        raw_html = html

    # 3) match
    if method == "cbe":
        mname = settings.cbe_merchant_name
        mphone = settings.cbe_merchant_account
    else:
        mname = settings.telebirr_merchant_name
        mphone = settings.telebirr_merchant_phone

    result = strict_match(receipt, order, mname, merchant_phone=mphone)
    now = datetime.utcnow().isoformat()
    tid = receipt.get("transaction_id")

    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")

        # replay wall — only verified rows block
        if tid:
            dup = conn.execute(
                "SELECT order_id FROM payments WHERE transaction_id = ? AND status = 'verified'",
                (tid,)
            ).fetchone()
            if dup:
                if order and dup["order_id"] == order["id"]:
                    conn.execute("COMMIT")
                    return {"ok": True, "order_ref": order_ref,
                            "transaction_id": tid,
                            "amount": receipt.get("amount"),
                            "paid_at": receipt.get("paid_at"),
                            "note": "already_verified_retry"}
                conn.execute("""
                    INSERT INTO ref_attempts (reference, ip, user_agent, outcome, reason, attempted_at)
                    VALUES (?, ?, ?, 'replay', 'duplicate_txn', ?)
                """, (reference, f"tg:{requester_id}", "telegram", now))
                conn.execute("COMMIT")
                return {"ok": False, "reason": "duplicate_transaction",
                        "already_linked_to": dup["order_id"]}

        conn.execute("""
            INSERT INTO ref_attempts (reference, ip, user_agent, outcome, reason, attempted_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (reference, f"tg:{requester_id}", "telegram",
              "verified" if result.ok else "rejected", result.reason, now))

        if not result.ok:
            conn.execute("""
                INSERT INTO payments (transaction_id, reference, amount, receiver_name,
                    payer_phone, paid_at_receipt, raw_receipt_hash, raw_receipt,
                    order_id, status, reject_reason, received_at, method)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'rejected', ?, ?, ?)
            """, (
                f"REJ-{html_hash[:8]}-{secrets.token_hex(4)}",
                reference,
                receipt.get("amount", 0.0),
                receipt.get("receiver_name"),
                receipt.get("payer_phone") or receipt.get("payer_phone_tail"),
                receipt.get("paid_at"),
                html_hash,
                raw_html[:20000],
                order["id"] if order else None,
                result.reason,
                now,
                method,
            ))
            conn.execute("COMMIT")
            return {"ok": False, "reason": result.reason, "receipt": receipt}

        conn.execute("""
            INSERT INTO payments (transaction_id, reference, amount, receiver_name,
                payer_phone, paid_at_receipt, raw_receipt_hash, raw_receipt,
                order_id, status, received_at, method)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'verified', ?, ?)
        """, (
            tid,
            reference,
            receipt["amount"],
            receipt.get("receiver_name"),
            receipt.get("payer_phone") or receipt.get("payer_phone_tail"),
            receipt.get("paid_at"),
            html_hash,
            raw_html[:20000],
            result.order_id,
            now,
            method,
        ))
        conn.execute(
            "UPDATE orders SET status='paid', paid_at=? WHERE id=? AND status='pending'",
            (now, result.order_id)
        )
        conn.execute("COMMIT")

    return {"ok": True, "order_ref": order_ref,
            "transaction_id": tid,
            "amount": receipt["amount"],
            "paid_at": receipt.get("paid_at")}


# ---------- lookups ----------

def list_review_queue(limit: int = 20):
    with db() as conn:
        rows = conn.execute("""
            SELECT id, reference, amount, receiver_name, reject_reason, received_at
            FROM payments WHERE status = 'rejected'
            ORDER BY received_at DESC LIMIT ?
        """, (limit,)).fetchall()
    return [dict(r) for r in rows]


def get_order(order_ref: str, requester_id: int | None = None, is_admin: bool = False):
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM orders WHERE public_ref = ?", (order_ref,)
        ).fetchone()
    if not row:
        return None
    o = dict(row)
    if not is_admin and o.get("owner_id") is not None and o["owner_id"] != requester_id:
        return None
    return o


def my_orders(owner_id: int, limit: int = 10):
    with db() as conn:
        rows = conn.execute("""
            SELECT public_ref, status, base_amount, unique_amount,
                   created_at, expires_at, paid_at
            FROM orders WHERE owner_id = ?
            ORDER BY created_at DESC LIMIT ?
        """, (owner_id, limit)).fetchall()
    return [dict(r) for r in rows]


def public_stats():
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) c FROM orders").fetchone()["c"]
        paid  = conn.execute("SELECT COUNT(*) c FROM orders WHERE status='paid'").fetchone()["c"]
        pend  = conn.execute("SELECT COUNT(*) c FROM orders WHERE status='pending'").fetchone()["c"]
    return {"total": total, "paid": paid, "pending": pend}


# ---------- UX helpers ----------

def latest_pending_order(owner_id: int):
    with db() as conn:
        row = conn.execute("""
            SELECT * FROM orders
            WHERE owner_id = ? AND status = 'pending'
            ORDER BY created_at DESC LIMIT 1
        """, (owner_id,)).fetchone()
    return dict(row) if row else None


def list_pending_orders(owner_id: int, limit: int = 10):
    with db() as conn:
        rows = conn.execute("""
            SELECT * FROM orders
            WHERE owner_id = ? AND status = 'pending'
            ORDER BY created_at DESC LIMIT ?
        """, (owner_id, limit)).fetchall()
    return [dict(r) for r in rows]


def get_user_state(user_id: int):
    with db() as conn:
        row = conn.execute(
            "SELECT state, payload FROM user_state WHERE user_id = ?",
            (user_id,)
        ).fetchone()
    return (row["state"], row["payload"]) if row else (None, None)


def set_user_state(user_id: int, state, payload=None):
    import json
    now = datetime.utcnow().isoformat()
    with db() as conn:
        if state is None:
            conn.execute("DELETE FROM user_state WHERE user_id = ?", (user_id,))
        else:
            conn.execute("""
                INSERT INTO user_state (user_id, state, payload, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    state=excluded.state,
                    payload=excluded.payload,
                    updated_at=excluded.updated_at
            """, (user_id, state,
                  json.dumps(payload) if payload is not None else None, now))


def get_user_state_payload(user_id: int):
    import json
    _, payload = get_user_state(user_id)
    if not payload:
        return None
    try:
        return json.loads(payload)
    except Exception:
        return None

# ---------- Standalone API Verification (No order required) ----------

import hashlib

async def verify_standalone(reference: str, integrator: dict, expected_amount: float | None = None) -> dict:
    reference = reference.upper().strip()
    
    # 1. Fetch and Parse
    try:
        html, html_hash = await fetch_receipt(reference)
    except ReceiptError as e:
        return {"ok": False, "reason": e.detail}
        
    try:
        receipt = parse_receipt(html)
    except InvalidReceipt as e:
        return {"ok": False, "reason": f"invalid_reference: {e}"}

    # 2. Check Status
    status = (receipt.get("status") or "").strip().lower()
    if status not in {"success", "successful", "completed", "complete", "paid", "approved"}:
        return {"ok": False, "reason": f"receipt_status={receipt.get('status')}"}

    # 3. Check Name
    got_name = " ".join((receipt.get("receiver_name") or "").upper().split())
    want_name = " ".join((integrator["telebirr_name"] or "").upper().split())
    if not got_name or (got_name != want_name and want_name not in got_name and got_name not in want_name):
        return {
            "ok": False, 
            "reason": "receiver_mismatch",
            "receipt": {"name": got_name, "amount": receipt.get("amount")}
        }

    # 4. Check Phone Suffix
    got_tail = receipt.get("receiver_phone_tail")
    want_tail = integrator["phone_suffix"]
    if want_tail and got_tail and got_tail != want_tail:
        return {
            "ok": False, 
            "reason": "phone_suffix_mismatch",
            "receipt": {"tail": got_tail, "amount": receipt.get("amount")}
        }

    # 5. Check Expected Amount (Optional)
    if expected_amount is not None and abs(receipt["amount"] - float(expected_amount)) > 1e-9:
        return {
            "ok": False, 
            "reason": "amount_mismatch",
            "receipt": {"amount": receipt["amount"]}
        }

    # 6. Save to Database (Replay Protection)
    tid = receipt["transaction_id"]
    now = datetime.utcnow().isoformat()
    
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        dup = conn.execute("SELECT status FROM payments WHERE transaction_id = ?", (tid,)).fetchone()
        if dup and dup["status"] == "verified":
            conn.execute("COMMIT")
            return {
                "ok": True, 
                "transaction_id": tid, 
                "note": "already_verified",
                "amount": receipt["amount"], 
                "receiver_name": receipt.get("receiver_name"),
                "receiver_phone_tail": got_tail
            }

        conn.execute("""
            INSERT INTO payments (transaction_id, reference, amount, receiver_name,
                payer_phone, paid_at_receipt, raw_receipt_hash, raw_receipt,
                status, received_at, method)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'verified', ?, 'telebirr')
            ON CONFLICT(transaction_id) DO NOTHING
        """, (tid, reference, receipt["amount"], receipt.get("receiver_name"),
              receipt.get("payer_phone"), receipt.get("paid_at"),
              html_hash, html[:20000], now))
        conn.execute("COMMIT")

    return {
        "ok": True, 
        "transaction_id": tid, 
        "amount": receipt["amount"],
        "receiver_name": receipt.get("receiver_name"),
        "receiver_phone_tail": got_tail, 
        "paid_at": receipt.get("paid_at")
    }
