import asyncio
import base64
import hashlib
import hmac
import json

import httpx

from app.config import settings

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,am;q=0.8",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
}

# The bridge answers in ~2s when healthy. Two attempts of 12s is already a very
# sick upstream, and the caller is waiting on the line.
TIMEOUT = httpx.Timeout(12.0, connect=5.0, read=10.0, write=5.0, pool=5.0)
MAX_BODY_BYTES = 512 * 1024

class ReceiptError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail

def _decode_body(response: httpx.Response) -> str:
    """Return the raw receipt HTML, verifying the bridge signature if set.

    With TELEBIRR_PROXY_SECRET configured the bridge must answer
    {"payload": <base64 html>, "sig": <hex hmac>}. Signing the base64 string
    (not the JSON) avoids any PHP/Python canonical-JSON mismatch.
    """
    secret = settings.telebirr_proxy_secret or ""
    if not secret:
        return response.text

    try:
        envelope = json.loads(response.text)
        payload = envelope["payload"]
        sig = str(envelope["sig"]).lower()
    except (ValueError, KeyError, TypeError):
        raise ReceiptError(502, "proxy_signature_missing")

    expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise ReceiptError(502, "proxy_signature_invalid")

    try:
        raw = base64.b64decode(payload.encode(), validate=True)
    except Exception:
        raise ReceiptError(502, "proxy_payload_invalid")
    return raw.decode("utf-8", "ignore")

async def fetch_receipt(reference: str) -> tuple[str, str]:
    base = settings.telebirr_proxy_url.rstrip("/")
    url = f"{base}?id={reference}"

    headers = dict(HEADERS)
    if settings.telebirr_proxy_secret:
        headers["X-Proxy-Secret"] = settings.telebirr_proxy_secret

    kwargs = dict(
        headers=headers,
        timeout=TIMEOUT,
        follow_redirects=False,
        verify=True,
    )
    if settings.proxy_url:
        kwargs["proxy"] = settings.proxy_url

    last_err = None
    response = None
    async with httpx.AsyncClient(**kwargs) as client:
        for attempt in range(2):
            try:
                response = await client.get(url)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout,
                    httpx.ReadTimeout, httpx.RemoteProtocolError,
                    httpx.TimeoutException) as e:
                last_err = e
                if attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                raise ReceiptError(504, "receipt_host_timeout")
    if response is None:
        raise ReceiptError(504, f"receipt_host_unreachable:{type(last_err).__name__}")

    if response.status_code == 404:
        raise ReceiptError(404, "reference_not_found")
    if response.status_code == 429:
        raise ReceiptError(429, "upstream_rate_limited")
    if response.status_code >= 500:
        raise ReceiptError(502, f"receipt_host_error_{response.status_code}")
    if response.status_code != 200:
        raise ReceiptError(502, f"receipt_host_returned_{response.status_code}")

    html = _decode_body(response)
    if len(html.encode("utf-8", "ignore")) > MAX_BODY_BYTES:
        raise ReceiptError(502, "receipt_too_large")
    digest = hashlib.sha256(html.encode("utf-8", errors="ignore")).hexdigest()
    return html, digest
