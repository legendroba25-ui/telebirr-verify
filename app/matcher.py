from collections import Counter
from datetime import datetime, timedelta

from app.amounts import to_cents

OK_STATUSES = {"success", "successful", "completed", "complete", "paid", "approved"}

# Ethiopian local time offset from UTC. EAT = UTC+3, no DST.
EAT_OFFSET = timedelta(hours=3)

class MatchResult:
    def __init__(self, ok: bool, reason: str, order_id: int | None = None):
        self.ok = ok
        self.reason = reason
        self.order_id = order_id

def _normalize(s: str) -> str:
    return " ".join((s or "").strip().upper().split())

def name_tokens(s: str) -> Counter:
    """Split a person's name into a bag of tokens.

    Punctuation is dropped so "TESHOME  LEGESE KIROS" and "TESHOME LEGESE
    KIROS." compare equal, but nothing else is forgiven: token order does not
    matter, extra or missing names do.
    """
    cleaned = "".join(ch if (ch.isalpha() or ch == " ") else " " for ch in (s or "").upper())
    return Counter(cleaned.split())

def names_match(a: str, b: str) -> bool:
    """True only when both names contain exactly the same words.

    This is deliberately not a substring test: "ROBEL" must not match
    "ROBEL TESHOME LEGESE", and "TESHOME LEGESE" must not match the receipt of
    a different customer who happens to share a first name.
    """
    ta = name_tokens(a)
    return bool(ta) and ta == name_tokens(b)

def _parse_receipt_date(s: str) -> datetime | None:
    """Receipt dates: telebirr = EAT (subtract offset), CBE = UTC (already Z)."""
    if not s:
        return None
    already_utc = s.strip().endswith("Z")
    s = s.strip().rstrip("Z").replace("/", "-")
    fmts = ("%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S",
            "%d-%m-%Y %H:%M", "%Y-%m-%d %H:%M")
    for fmt in fmts:
        try:
            parsed = datetime.strptime(s, fmt)
            return parsed if already_utc else parsed - EAT_OFFSET
        except ValueError:
            continue
    return None

def strict_match(receipt: dict, order: dict | None, merchant_name: str,
                 merchant_phone: str | None = None) -> MatchResult:
    # 1. Status
    status = (receipt.get("status") or "").strip().lower()
    if status not in OK_STATUSES:
        return MatchResult(False, f"receipt_status={receipt.get('status')!r}")

    # 2. Amount
    receipt_cents = receipt.get("amount_cents")
    if receipt_cents is None:
        return MatchResult(False, "no_amount_in_receipt")

    # 3. Receiver name — exact words, any order
    got = receipt.get("receiver_name") or ""
    want = merchant_name or ""
    if not _normalize(got):
        return MatchResult(False, "no_receiver_in_receipt")
    if _normalize(want) and not names_match(got, want):
        return MatchResult(False, f"receiver_mismatch:got={_normalize(got)!r},want={_normalize(want)!r}")

    # 4. Receiver account/phone tail — check whichever the receipt exposes
    expected_tail = None
    if merchant_phone:
        expected_tail = merchant_phone[-4:]
    got_tail = receipt.get("receiver_phone_tail") or receipt.get("receiver_account_tail")
    if expected_tail and got_tail != expected_tail:
        return MatchResult(False,
            f"receiver_tail_mismatch:got={got_tail},want={expected_tail}")

    # 5. Txn id
    if not receipt.get("transaction_id"):
        return MatchResult(False, "no_transaction_id")

    # 6. Order
    if order is None:
        return MatchResult(False, "no_matching_order")
    if order["status"] != "pending":
        return MatchResult(False, f"order_status={order['status']}")

    # 7. Amount exact, in cents
    order_cents = to_cents(order["unique_amount"])
    if order_cents is None or receipt_cents != order_cents:
        return MatchResult(False,
            f"amount_mismatch:got={receipt_cents/100:.2f},want={order['unique_amount']}")

    # 8. Payment time inside order window
    paid_utc = _parse_receipt_date(receipt.get("paid_at", ""))
    if paid_utc:
        created = datetime.fromisoformat(order["created_at"])
        expires = datetime.fromisoformat(order["expires_at"])
        # 5 min tolerance on each side
        if paid_utc < created - timedelta(minutes=5):
            return MatchResult(False,
                f"paid_before_order:paid={paid_utc.isoformat()},created={created.isoformat()}")
        if paid_utc > expires + timedelta(minutes=5):
            return MatchResult(False,
                f"paid_after_expiry:paid={paid_utc.isoformat()},expires={expires.isoformat()}")
    else:
        # only check expiry if we can't parse date — softer reject
        expires = datetime.fromisoformat(order["expires_at"])
        if datetime.utcnow() > expires + timedelta(minutes=5):
            return MatchResult(False, "order_expired")

    return MatchResult(True, "ok", order_id=order["id"])
