import asyncio
import hashlib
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

class ReceiptError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail

async def _fetch_once(client: httpx.AsyncClient, url: str) -> httpx.Response:
    return await client.get(url)

async def fetch_receipt(reference: str) -> tuple[str, str]:
    # --- CHANGED: Point to your Plesk PHP proxy instead of Telebirr directly ---
    url = f"https://nexocodes.pro.et/fetch.php?id={reference}"

    timeout = httpx.Timeout(45.0, connect=20.0, read=40.0, write=20.0, pool=20.0)

    kwargs = dict(
        headers=HEADERS,
        timeout=timeout,
        follow_redirects=False,
        verify=True,
    )
    if settings.proxy_url:
        kwargs["proxy"] = settings.proxy_url

    last_err = None
    async with httpx.AsyncClient(**kwargs) as client:
        for attempt in range(3):
            try:
                r = await _fetch_once(client, url)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout,
                    httpx.ReadTimeout, httpx.RemoteProtocolError) as e:
                last_err = e
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise ReceiptError(504, f"receipt host timeout after retries: {type(e).__name__}")
            except httpx.TimeoutException as e:
                last_err = e
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise ReceiptError(504, "receipt host timeout after retries")
        else:
            raise ReceiptError(504, f"receipt host unreachable: {last_err}")

    if r.status_code == 404:
        raise ReceiptError(404, "reference not found")
    if r.status_code == 429:
        raise ReceiptError(429, "telebirr rate-limited — retry in a minute")
    if r.status_code >= 500:
        raise ReceiptError(502, f"telebirr server error {r.status_code}")
    if r.status_code != 200:
        raise ReceiptError(502, f"receipt host returned {r.status_code}")

    # Host mismatch check bypassed because we route through Plesk proxy now
    html = r.text
    digest = hashlib.sha256(html.encode("utf-8", errors="ignore")).hexdigest()
    return html, digest
