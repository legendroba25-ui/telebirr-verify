import re
from bs4 import BeautifulSoup

from app.amounts import to_cents

STUB_MARKERS = [
    "this request is not correct",
    "request is not correct",
    "invalid reference",
]

AMOUNT = r"([\d,]+(?:\.\d{2})?)"

class InvalidReceipt(Exception):
    pass

def _is_stub(text: str) -> bool:
    low = text.lower()
    return any(m in low for m in STUB_MARKERS)

def _set_amount(out: dict, raw: str | None) -> None:
    """Store cents as the source of truth and the float only for display."""
    cents = to_cents(raw) if raw is not None else None
    if cents is None:
        return
    out["amount_cents"] = cents
    out["amount"] = cents / 100

def parse(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))

    if _is_stub(text):
        raise InvalidReceipt("telebirr returned the 'not correct' stub")

    out: dict = {}

    # ---- Payment details data row ----
    # Layout: [headers row] ... [data row] DIO13ITXCV 24-09-2026 12:55:12 1.77 Birr
    # Anchor: "Settled Amount" (last header) immediately followed by the data row.
    m = re.search(
        r"Settled\s+Amount\s+([A-Z0-9]{6,20})\s+"
        r"(\d{2}[-/]\d{2}[-/]\d{4}\s+\d{2}:\d{2}:\d{2})\s+"
        r"([\d,]+(?:\.\d{2})?)\s*Birr",
        text, re.I,
    )
    if m:
        out["transaction_id"] = m.group(1).upper()
        out["paid_at"] = m.group(2).replace("/", "-")
        _set_amount(out, m.group(3))

    # ---- Fallbacks for individual fields ----
    if "transaction_id" not in out:
        m = re.search(r"Invoice\s*No\.?\s*[^\w]*([A-Z0-9]{6,20})", text, re.I)
        if m:
            out["transaction_id"] = m.group(1).upper()

    if "paid_at" not in out:
        m = re.search(r"(\d{2}[-/]\d{2}[-/]\d{4}\s+\d{2}:\d{2}:\d{2})", text)
        if m:
            out["paid_at"] = m.group(1).replace("/", "-")

    if "amount_cents" not in out:
        m = re.search(rf"Settled\s+Amount[^\d]*{AMOUNT}\s*Birr", text, re.I)
        if m:
            _set_amount(out, m.group(1))
    if "amount_cents" not in out:
        # Grab the FIRST amount that appears before "Service fee"
        head = text.split("Service fee", 1)[0]
        m = re.search(rf"{AMOUNT}\s*Birr", head)
        if m:
            _set_amount(out, m.group(1))

    # ---- Status ----
    m = re.search(r"transaction\s+status\s+([A-Za-z]+)", text, re.I)
    if m:
        out["status"] = m.group(1).lower()

    # ---- Receiver name: find the INNER td whose text IS the label ----
    # The outer td contains the whole table, so filter by length.
    def find_label_value(labels, max_label_len=120):
        for td in soup.find_all("td"):
            txt = td.get_text(" ", strip=True)
            if len(txt) > max_label_len:
                continue
            for label in labels:
                if label.lower() in txt.lower():
                    sib = td.find_next_sibling("td")
                    if sib:
                        v = sib.get_text(" ", strip=True)
                        v = re.sub(r"</?label>", "", v).strip()
                        if v:
                            return v
        return None

    name = find_label_value(["Credited Party name", "የገንዘብ ተቀባይ ስም"])
    if not name:
        name = find_label_value(["Payer Name", "የከፋይ ስም"])
    if name:
        out["receiver_name"] = name

    # ---- Receiver phone tail ----
    # Both the payer and the receiver tail appear in the page, so the label
    # scope is what keeps us on the receiver's number.
    racc = find_label_value(["Credited party account", "የገንዘብ ተቀባይ ቴሌብር ቁ"])
    if racc:
        m = re.search(r"(\d{3,4})\*+(\d{3,4})", racc)
        if m:
            out["receiver_phone_tail"] = m.group(2)
        else:
            digits = re.sub(r"\D", "", racc)
            if len(digits) >= 4:
                out["receiver_phone_tail"] = digits[-4:]

    # ---- Payer phone tail ----
    pacc = find_label_value(["Payer telebirr", "የከፋይ ቴሌብር ቁ"])
    if pacc:
        m = re.search(r"(\d{3,4})\*+(\d{3,4})", pacc)
        if m:
            out["payer_phone_tail"] = m.group(2)

    return out
