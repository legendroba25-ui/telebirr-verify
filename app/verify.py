from datetime import datetime, timedelta
import secrets
from app.config import settings
from app.db import db
from app.receipt_client import fetch_receipt, ReceiptError
from app.parser import parse as parse_receipt, InvalidReceipt
from app.cbe_receipt_client import fetch_cbe_receipt, CBEError
from app.cbe_parser import parse_cbe, InvalidCBEReceipt
from app.matcher import strict_match, names_match
from app.amounts import make_unique_amount, to_cents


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


# ---------- Standalone API verification (multi-tenant) ----------
#
# The caller is a business that registered the exact name money is credited to
# and the last 4 digits of that Telebirr account. A receipt verifies when the
# status is a settled one, the credited name is the same set of words, the
# credited phone tail matches, and (optionally) the amount matches. Successful
# verifications are recorded as claims so the same receipt cannot settle two
# different orders inside the same tenant.

import base64 as _b64
import json as _json
import re as _re
import sqlite3 as _sqlite3

REFERENCE_RE = _re.compile(r"^[A-Z0-9]{6,20}$")
ORDER_REF_RE = _re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")
STATUS_OK = {"success", "successful", "completed", "complete", "paid", "approved"}


def _now() -> str:
    return datetime.utcnow().isoformat()


def _receipt_summary(receipt: dict) -> dict:
    cents = receipt.get("amount_cents")
    return {
        "amount": cents / 100 if cents is not None else None,
        "amount_cents": cents,
        "currency": "ETB",
        "receiver_name": receipt.get("receiver_name"),
        "receiver_phone_tail": receipt.get("receiver_phone_tail"),
        "paid_at": receipt.get("paid_at"),
    }


def _fail(reason: str, status: str = "rejected", **extra) -> dict:
    body = {"ok": False, "status": status, "reason": reason}
    body.update(extra)
    return body


def _record_attempt(integrator: dict | None, reference: str, outcome: str,
                    reason: str | None = None, ip: str | None = None) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO verify_attempts "
            "(integrator_id, api_key_id, reference, outcome, reason, ip, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (integrator.get("id") if integrator else None,
             integrator.get("api_key_id") if integrator else None,
             reference, outcome, reason, ip, _now()),
        )


def attempts_last_hour(integrator_id: int) -> int:
    window_start = (datetime.utcnow() - timedelta(hours=1)).isoformat()
    with db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM verify_attempts "
            "WHERE integrator_id = ? AND created_at >= ?",
            (integrator_id, window_start),
        ).fetchone()
    return int(row["c"]) if row else 0


async def _load_receipt(reference: str) -> tuple[dict, str, str]:
    """Fetch and parse a receipt, reusing a recent copy when we have one.

    Returns (receipt, html, sha256). Raises ReceiptError / InvalidReceipt.
    """
    with db() as conn:
        row = conn.execute(
            "SELECT payload_b64, receipt_hash, fetched_at FROM receipt_cache "
            "WHERE reference = ?",
            (reference,),
        ).fetchone()

    if row is not None:
        try:
            age = (datetime.utcnow() - datetime.fromisoformat(row["fetched_at"])).total_seconds()
        except (TypeError, ValueError):
            age = None
        if age is not None and 0 <= age <= settings.receipt_cache_seconds:
            cached_html = _b64.b64decode(row["payload_b64"]).decode("utf-8", "ignore")
            try:
                return parse_receipt(cached_html), cached_html, row["receipt_hash"]
            except InvalidReceipt:
                pass  # stale or poisoned entry, refetch below

    html, digest = await fetch_receipt(reference)
    receipt = parse_receipt(html)
    payload = _b64.b64encode(html.encode("utf-8", "ignore")).decode("ascii")
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO receipt_cache "
            "(reference, payload_b64, receipt_hash, fetched_at) VALUES (?, ?, ?, ?)",
            (reference, payload, digest, _now()),
        )
    return receipt, html, digest


async def verify_standalone(reference: str, integrator: dict,
                            expected_amount=None, order_ref: str | None = None,
                            ip: str | None = None) -> dict:
    reference = (reference or "").strip().upper()

    if not REFERENCE_RE.match(reference):
        _record_attempt(integrator, reference, "rejected", "invalid_reference_format", ip)
        return _fail("invalid_reference_format")

    if attempts_last_hour(integrator["id"]) >= settings.api_rate_limit_per_hour:
        return _fail("rate_limited", "error",
                     retry_after_seconds=3600,
                     limit=settings.api_rate_limit_per_hour)

    expected_cents = None
    if expected_amount is not None and expected_amount != "":
        expected_cents = to_cents(expected_amount)
        if expected_cents is None:
            return _fail("invalid_expected_amount")

    if order_ref is not None:
        order_ref = str(order_ref).strip()
        if not ORDER_REF_RE.match(order_ref):
            return _fail("invalid_order_ref")

    # --- fetch + parse ---
    try:
        receipt, html, digest = await _load_receipt(reference)
    except ReceiptError as e:
        _record_attempt(integrator, reference, "error", e.detail, ip)
        return _fail(e.detail, "error", retryable=True)
    except InvalidReceipt:
        _record_attempt(integrator, reference, "rejected", "invalid_reference", ip)
        return _fail("invalid_reference", "rejected", detail="receipt_page_was_not_a_receipt")

    receipt_info = _receipt_summary(receipt)
    tid = (receipt.get("transaction_id") or "").strip().upper()

    # --- checks, fail closed ---
    reject = None
    status = (receipt.get("status") or "").strip().lower()
    if status not in STATUS_OK:
        reject = _fail("receipt_status_not_settled", detail={"status": receipt.get("status")})
    elif not tid:
        reject = _fail("no_transaction_id")
    elif tid != reference:
        # The page we got back is a different receipt than the one we asked for.
        reject = _fail("reference_mismatch", detail={"requested": reference, "receipt": tid})
    elif not names_match(receipt.get("receiver_name"), integrator["telebirr_name"]):
        reject = _fail("receiver_name_mismatch", receipt=receipt_info)
    elif receipt.get("receiver_phone_tail") != integrator["phone_suffix"]:
        reject = _fail("receiver_phone_suffix_mismatch", receipt=receipt_info)
    elif expected_cents is not None and receipt.get("amount_cents") != expected_cents:
        reject = _fail("amount_mismatch",
                       expected_cents=expected_cents,
                       receipt=receipt_info)

    if reject is not None:
        _record_attempt(integrator, reference, "rejected", reject["reason"], ip)
        return reject

    # A claim without an order reference is keyed by the transaction itself, so
    # a plain lookup stays idempotent while an order-bound call is protected.
    claim_ref = order_ref or f"txn:{tid}"
    now = _now()
    amount_cents = receipt["amount_cents"]

    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT order_ref FROM verifications "
            "WHERE integrator_id = ? AND transaction_id = ?",
            (integrator["id"], tid),
        ).fetchone()

        if existing is not None:
            conn.execute("COMMIT")
            if existing["order_ref"] == claim_ref:
                _record_attempt(integrator, reference, "verified", "idempotent_retry", ip)
                return {"ok": True, "status": "verified", "idempotent": True,
                        "transaction_id": tid, "order_ref": claim_ref,
                        **receipt_info, "receipt_hash": digest}
            _record_attempt(integrator, reference, "replay", "duplicate_transaction", ip)
            return _fail("duplicate_transaction",
                         first_order_ref=existing["order_ref"],
                         transaction_id=tid)

        try:
            conn.execute(
                "INSERT INTO verifications "
                "(integrator_id, transaction_id, order_ref, amount_cents, receiver_name, "
                " receiver_phone_tail, paid_at, receipt_hash, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (integrator["id"], tid, claim_ref, amount_cents,
                 receipt.get("receiver_name"), receipt.get("receiver_phone_tail"),
                 receipt.get("paid_at"), digest, now),
            )
        except _sqlite3.IntegrityError:
            # Lost a race against a concurrent identical call.
            conn.execute("ROLLBACK")
            _record_attempt(integrator, reference, "replay", "duplicate_transaction", ip)
            return _fail("duplicate_transaction", transaction_id=tid)
        conn.execute("COMMIT")

    _record_attempt(integrator, reference, "verified", "ok", ip)
    return {"ok": True, "status": "verified", "idempotent": False,
            "transaction_id": tid, "order_ref": claim_ref,
            **receipt_info, "receipt_hash": digest}
