import hashlib
import secrets
import re
import json
from datetime import datetime
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.config import settings
from app.db import db
from app.verify import verify_standalone

# --- Helpers ---

def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()

def get_integrator(api_key: str):
    """Looks up who is calling based on their API key."""
    if not api_key:
        return None
    h = hash_key(api_key)
    with db() as conn:
        row = conn.execute("""
            SELECT i.id, i.name, i.telebirr_name, i.phone_suffix
            FROM api_keys k
            JOIN integrators i ON i.id = k.integrator_id
            WHERE k.key_hash = ? AND k.active = 1 AND i.active = 1
        """, (h,)).fetchone()
    return dict(row) if row else None

def extract_txn_from_sms(sms_text: str):
    """Tries to find a 10+ character transaction ID inside an SMS message."""
    if not sms_text:
        return None
    # Common Telebirr SMS patterns
    patterns = [
        r"(?:transaction\s+number\s+is|transaction\s+no\.?|Ref[:\s]+)\s*([A-Z0-9]{10,})",
        r"የሂሳብ\s+እንቅስቃሴ\s+ቁጥርዎ\s*([A-Z0-9]{10,})",
    ]
    for pat in patterns:
        m = re.search(pat, sms_text, flags=re.IGNORECASE)
        if m:
            return m.group(1).upper()
            
    # Fallback: just look for any long uppercase/number token
    for token in re.findall(r"\b[A-Z0-9]{10,}\b", sms_text.upper()):
        if token.startswith(("DET", "CHQ", "DAB", "DJA", "DEL", "ADQ", "FT", "TB")):
            return token
    return None

# --- Routes ---

async def health(request):
    return JSONResponse({"status": "ok", "service": "telebirr-api"})

async def verify_endpoint(request):
    # 1. Check API Key
    api_key = request.headers.get("x-api-key", "")
    integrator = get_integrator(api_key)
    if not integrator:
        return JSONResponse({"ok": False, "reason": "invalid_api_key"}, status_code=401)

    # 2. Read JSON body
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "reason": "bad_json"}, status_code=400)

    txn_id = data.get("transaction_id")
    sms_text = data.get("sms_text")
    expected_amount = data.get("expected_amount")

    # 3. Extract ID from SMS if provided
    if not txn_id and sms_text:
        txn_id = extract_txn_from_sms(sms_text)
        if not txn_id:
            return JSONResponse({"ok": False, "reason": "could_not_read_sms"}, status_code=400)

    if not txn_id:
        return JSONResponse({"ok": False, "reason": "missing_transaction_id"}, status_code=400)

    # 4. Verify
    try:
        result = await verify_standalone(txn_id, integrator, expected_amount)
        return JSONResponse(result)
    except Exception as e:
        return JSONResponse({"ok": False, "reason": f"internal_error: {str(e)}"}, status_code=500)

async def create_integrator(request):
    # Admin endpoint: uses GATEWAY_SECRET as the admin password
    admin_key = request.headers.get("x-admin-key", "")
    if not admin_key or admin_key != settings.gateway_secret:
        return JSONResponse({"ok": False, "reason": "unauthorized"}, status_code=401)

    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "reason": "bad_json"}, status_code=400)

    name = data.get("name")
    tname = data.get("telebirr_name")
    suffix = data.get("phone_suffix")

    if not (name and tname and suffix and len(suffix) == 4):
        return JSONResponse({"ok": False, "reason": "missing_fields_or_bad_suffix"}, status_code=400)

    # Generate a random API key (e.g., "tk_abc123...")
    plain_key = "tk_" + secrets.token_urlsafe(24)
    now = datetime.utcnow().isoformat()

    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("""
            INSERT INTO integrators (name, telebirr_name, phone_suffix, created_at)
            VALUES (?, ?, ?, ?)
        """, (name, tname.upper().strip(), suffix, now))
        integrator_id = cur.lastrowid
        
        conn.execute("""
            INSERT INTO api_keys (integrator_id, key_hash, label, created_at)
            VALUES (?, ?, 'default', ?)
        """, (integrator_id, hash_key(plain_key), now))
        conn.execute("COMMIT")

    return JSONResponse({
        "ok": True, 
        "integrator_id": integrator_id, 
        "api_key": plain_key,
        "note": "Save this API key! It will never be shown again."
    })

app = Starlette(routes=[
    Route("/health", health, methods=["GET"]),
    Route("/verify", verify_endpoint, methods=["POST"]),
    Route("/admin/integrators", create_integrator, methods=["POST"]),
])
