import hashlib
import hmac
import json
import logging
import re
import secrets
from datetime import datetime

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.config import settings
from app.db import db, init_db
from app.verify import verify_standalone

log = logging.getLogger("gateway")

# Idempotent: creates/upgrades the schema so starting the API is one command.
init_db()

MAX_BODY_BYTES = 8 * 1024
KEY_RE = re.compile(r"^tk_[A-Za-z0-9_\-]{20,64}$")
ORDER_REF_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")
NAME_RE = re.compile(r"^[A-Z'\- ]{3,60}$")
SUFFIX_RE = re.compile(r"^\d{4}$")

# --- Helpers ---

def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()

def get_integrator(api_key: str):
    """Looks up who is calling based on their API key."""
    if not api_key or not KEY_RE.match(api_key):
        return None
    h = hash_key(api_key)
    with db() as conn:
        row = conn.execute("""
            SELECT i.id, i.name, i.telebirr_name, i.phone_suffix, k.id AS api_key_id
            FROM api_keys k
            JOIN integrators i ON i.id = k.integrator_id
            WHERE k.key_hash = ? AND k.active = 1 AND i.active = 1
        """, (h,)).fetchone()
        if row is not None:
            conn.execute(
                "UPDATE api_keys SET last_used_at = ? WHERE id = ?",
                (datetime.utcnow().isoformat(), row["api_key_id"]),
            )
    return dict(row) if row else None

def extract_txn_from_sms(sms_text: str):
    """Tries to find a transaction ID inside an SMS message."""
    if not sms_text:
        return None
    patterns = [
        r"(?:transaction\s+number\s+is|transaction\s+no\.?|ref(?:erence)?\s*(?:no\.?)?[:\s]+)\s*([A-Z0-9]{6,20})",
        r"የሂሳብ\s+እንቅስቃሴ\s+ቁጥርዎ\s*([A-Z0-9]{6,20})",
    ]
    for pat in patterns:
        m = re.search(pat, sms_text, flags=re.IGNORECASE)
        if m:
            return m.group(1).upper()

    # Fallback: a 6-20 char token that mixes letters and digits. Anything
    # ambiguous is left to the caller — a wrong guess costs an upstream fetch.
    for token in re.findall(r"\b[A-Z0-9]{6,20}\b", sms_text.upper()):
        if any(c.isdigit() for c in token) and any(c.isalpha() for c in token):
            if token in {"TELEBIRR", "ETHIOTELECOM", "BIRR"}:
                continue
            return token
    return None

def _client_ip(request) -> str:
    client = getattr(request, "client", None)
    return getattr(client, "host", None) or "unknown"

def _admin_ok(request) -> bool:
    if not settings.admin_enabled:
        return False
    given = request.headers.get("x-admin-key", "")
    if not given:
        return False
    return hmac.compare_digest(given.encode(), (settings.gateway_secret or "").encode())

def _err(reason: str, status_code: int, **extra) -> JSONResponse:
    body = {"ok": False, "reason": reason}
    body.update(extra)
    return JSONResponse(body, status_code=status_code)

async def _json_body(request):
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return None, _err("payload_too_large", 413)
    try:
        data = json.loads(body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return None, _err("bad_json", 400)
    if not isinstance(data, dict):
        return None, _err("bad_json", 400)
    return data, None

# --- Routes ---

async def health(request):
    return JSONResponse({
        "status": "ok",
        "service": "telebirr-api",
        "bridge_signed": bool(settings.telebirr_proxy_secret),
        "admin_enabled": settings.admin_enabled,
    })

async def verify_endpoint(request):
    # 1. Check API Key
    integrator = get_integrator(request.headers.get("x-api-key", "").strip())
    if not integrator:
        return _err("invalid_api_key", 401)

    # 2. Read JSON body
    data, error = await _json_body(request)
    if error:
        return error

    txn_id = data.get("transaction_id")
    sms_text = data.get("sms_text")

    # 3. Extract ID from SMS if provided
    if not txn_id and isinstance(sms_text, str) and sms_text:
        txn_id = extract_txn_from_sms(sms_text)
        if not txn_id:
            return _err("could_not_read_sms", 400)

    if not txn_id or not isinstance(txn_id, str):
        return _err("missing_transaction_id", 400)

    order_ref = data.get("order_ref")
    if order_ref is not None and (
        not isinstance(order_ref, str) or not ORDER_REF_RE.match(order_ref.strip())
    ):
        return _err("invalid_order_ref", 400)

    # 4. Verify
    try:
        result = await verify_standalone(
            txn_id,
            integrator,
            expected_amount=data.get("expected_amount"),
            order_ref=order_ref,
            ip=_client_ip(request),
        )
    except Exception:
        log.exception("verify failed for integrator=%s reference=%s",
                      integrator["id"], txn_id)
        return _err("internal_error", 500)

    status_code = 200
    if not result.get("ok"):
        if result.get("reason") == "rate_limited":
            status_code = 429
        elif result.get("status") == "error":
            status_code = 502
    response = JSONResponse(result, status_code=status_code)
    if status_code == 429:
        response.headers["Retry-After"] = "3600"
    return response

async def create_integrator(request):
    if not settings.admin_enabled:
        return _err("admin_disabled", 503,
                    detail="set GATEWAY_SECRET to 32+ random characters")
    if not _admin_ok(request):
        return _err("unauthorized", 401)

    data, error = await _json_body(request)
    if error:
        return error

    name = str(data.get("name") or "").strip()
    telebirr_name = " ".join(str(data.get("telebirr_name") or "").upper().split())
    suffix = str(data.get("phone_suffix") or "").strip()

    if not NAME_RE.match(telebirr_name):
        return _err("invalid_telebirr_name", 400,
                    detail="letters, spaces, apostrophes and hyphens only")
    if not SUFFIX_RE.match(suffix):
        return _err("invalid_phone_suffix", 400, detail="exactly 4 digits")
    if not name:
        name = telebirr_name

    now = datetime.utcnow().isoformat()
    plain_key = "tk_" + secrets.token_urlsafe(24)

    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT id FROM integrators "
            "WHERE active = 1 AND telebirr_name = ? AND phone_suffix = ?",
            (telebirr_name, suffix),
        ).fetchone()
        if existing is not None:
            conn.execute("COMMIT")
            return _err("integrator_exists", 409, integrator_id=existing["id"])

        cur = conn.execute(
            "INSERT INTO integrators (name, telebirr_name, phone_suffix, active, created_at) "
            "VALUES (?, ?, ?, 1, ?)",
            (name, telebirr_name, suffix, now),
        )
        integrator_id = cur.lastrowid
        conn.execute(
            "INSERT INTO api_keys (integrator_id, key_hash, label, active, created_at) "
            "VALUES (?, ?, 'default', 1, ?)",
            (integrator_id, hash_key(plain_key), now),
        )
        conn.execute("COMMIT")

    return JSONResponse({
        "ok": True,
        "integrator_id": integrator_id,
        "api_key": plain_key,
        "note": "Save this API key! It will never be shown again.",
    })

async def list_integrators(request):
    if not settings.admin_enabled:
        return _err("admin_disabled", 503)
    if not _admin_ok(request):
        return _err("unauthorized", 401)
    with db() as conn:
        rows = conn.execute("""
            SELECT i.id, i.name, i.telebirr_name, i.phone_suffix, i.active, i.created_at,
                   (SELECT COUNT(*) FROM api_keys k WHERE k.integrator_id = i.id AND k.active = 1) AS active_keys,
                   (SELECT COUNT(*) FROM verifications v WHERE v.integrator_id = i.id) AS verifications
            FROM integrators i ORDER BY i.id
        """).fetchall()
    return JSONResponse({"ok": True, "integrators": [dict(r) for r in rows]})

async def revoke_key(request):
    """Kill a leaked API key without deleting the integrator's history."""
    if not settings.admin_enabled:
        return _err("admin_disabled", 503)
    if not _admin_ok(request):
        return _err("unauthorized", 401)

    data, error = await _json_body(request)
    if error:
        return error

    api_key = data.get("api_key")
    integrator_id = data.get("integrator_id")
    with db() as conn:
        if isinstance(api_key, str) and api_key:
            cur = conn.execute(
                "UPDATE api_keys SET active = 0 WHERE key_hash = ? AND active = 1",
                (hash_key(api_key.strip()),),
            )
        elif isinstance(integrator_id, int):
            cur = conn.execute(
                "UPDATE api_keys SET active = 0 WHERE integrator_id = ? AND active = 1",
                (integrator_id,),
            )
        else:
            return _err("missing_key_or_integrator_id", 400)
        revoked = cur.rowcount
    return JSONResponse({"ok": True, "revoked": revoked})

app = Starlette(routes=[
    Route("/health", health, methods=["GET"]),
    Route("/verify", verify_endpoint, methods=["POST"]),
    Route("/admin/integrators", create_integrator, methods=["POST"]),
    Route("/admin/integrators", list_integrators, methods=["GET"]),
    Route("/admin/keys/revoke", revoke_key, methods=["POST"]),
])
