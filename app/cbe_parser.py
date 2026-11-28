from datetime import datetime

class InvalidCBEReceipt(Exception):
    pass

def _money(s):
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).replace("ETB", "").replace("Birr", "").replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None

def _normalize_dt(s):
    """CBE timestamps are UTC. Return with 'Z' marker so matcher skips EAT offset."""
    if not s:
        return None
    try:
        if s.endswith("Z"):
            dt = datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
        else:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d %H:%M:%SZ")
    except Exception:
        return s

def parse_cbe(data) -> dict:
    """
    Input: dict from CBE API JSON.
    Output: normalized dict compatible with strict_match().
    """
    if not isinstance(data, dict):
        raise InvalidCBEReceipt("CBE response is not a JSON object")

    # Sanity: some fields we require
    status_raw = (data.get("status") or "").upper()
    if status_raw and status_raw not in ("SUCCESS", "SUCCESSFUL", "COMPLETED"):
        # We still return the parsed data — matcher will reject on status
        pass

    out: dict = {}

    # ---- amount: use amountCredited (what the receiver got) ----
    amt = _money(data.get("amountCredited"))
    if amt is None:
        amt = _money(data.get("creditAmount"))
    if amt is None:
        raise InvalidCBEReceipt("no credited amount in CBE response")
    out["amount"] = amt

    # ---- transaction id ----
    tid = data.get("id") or data.get("transactionId")
    if tid:
        out["transaction_id"] = str(tid).upper()

    # ---- status ----
    if status_raw:
        if status_raw in ("SUCCESS", "SUCCESSFUL", "COMPLETED"):
            out["status"] = "completed"
        else:
            out["status"] = status_raw.lower()

    # ---- date ----
    dt_src = None
    dts = data.get("dateTimes")
    if isinstance(dts, list) and dts:
        dt_src = dts[0]
    if not dt_src:
        dt_src = data.get("authDate") or data.get("processingDate")
    n = _normalize_dt(dt_src)
    if n:
        out["paid_at"] = n

    # ---- receiver name (credit side) ----
    recv = data.get("creditAccountHolder")
    if recv:
        out["receiver_name"] = recv.strip()

    # ---- receiver account tail ----
    recv_acc = data.get("creditAccountNo") or ""
    digits = "".join(c for c in recv_acc if c.isdigit())
    if len(digits) >= 4:
        out["receiver_account_tail"] = digits[-4:]

    # ---- payer account tail ----
    payer_acc = data.get("debitAccountNo") or ""
    digits = "".join(c for c in payer_acc if c.isdigit())
    if len(digits) >= 4:
        out["payer_account_tail"] = digits[-4:]

    # ---- payer name ----
    payer = data.get("debitAccountHolder")
    if payer:
        out["payer_name"] = payer.strip()

    return out
