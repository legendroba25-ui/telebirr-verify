import asyncio
import hashlib
import json
import re
import httpx

CBE_API_HOST = "Mb.cbe.com.et"
CBE_API_BASE = f"https://{CBE_API_HOST}/api/v1/transactions/public/transaction-detail"
CBE_REFERRER_BASE = "https://mbreciept.cbe.com.et"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36",
    "Accept": "application/json, */*",
    "Origin": CBE_REFERRER_BASE,
    "X-App-ID": "d1292e42-7400-49de-a2d3-9731caa4c819",
    "X-App-Version": "0a01980b-9859-1369-8198-59f403820000",
}

class CBEError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail

def extract_code_from_input(text: str) -> str | None:
    """
    Accept:
      - full URL:  https://mbreciept.cbe.com.et/v2-hfHCxGWvR2q8P7fPwoXV
      - raw code:  v2-hfHCxGWvR2q8P7fPwoXV
      - bare id:   hfHCxGWvR2q8P7fPwoXV
    Return canonical code (with v2- prefix).
    """
    text = text.strip()
    m = re.search(r"mbreciept\.cbe\.com\.et/(v2-[A-Za-z0-9]+)", text)
    if m:
        return m.group(1)
    m = re.search(r"^(v2-[A-Za-z0-9]{10,40})$", text)
    if m:
        return m.group(1)
    m = re.search(r"^[A-Za-z0-9]{15,40}$", text)
    if m:
        return f"v2-{text}"
    return None

async def fetch_cbe_receipt(code_or_url: str) -> tuple[str, dict, str]:
    """
    Returns (url, parsed_json, sha256_of_json).
    Raises CBEError on network / API errors.
    """
    code = extract_code_from_input(code_or_url)
    if not code:
        raise CBEError(400, "invalid CBE receipt reference")

    url = f"{CBE_API_BASE}/{code}"
    headers = dict(HEADERS)
    headers["Referer"] = f"{CBE_REFERRER_BASE}/{code}"

    timeout = httpx.Timeout(45.0, connect=20.0, read=40.0, write=20.0)

    last_err = None
    async with httpx.AsyncClient(timeout=timeout, headers=headers,
                                 verify=True, follow_redirects=True) as client:
        for attempt in range(3):
            try:
                r = await client.get(url)
                break
            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                last_err = e
                if attempt < 2:
                    await asyncio.sleep(2 * (attempt + 1))
                    continue
                raise CBEError(504, f"CBE connect failed: {type(e).__name__}")
            except (httpx.ReadTimeout, httpx.TimeoutException) as e:
                last_err = e
                if attempt < 2:
                    await asyncio.sleep(3 * (attempt + 1))
                    continue
                raise CBEError(504, "CBE read timeout")
        else:
            raise CBEError(504, f"CBE unreachable: {type(last_err).__name__}")

    if r.status_code == 404:
        raise CBEError(404, "CBE receipt not found")
    if r.status_code == 401:
        raise CBEError(401, "CBE auth required — headers may have changed")
    if r.status_code >= 500:
        # Try to extract server detail from the body
        detail = ""
        try:
            j = r.json()
            detail = (j.get("detail") or j.get("message")
                      or j.get("error") or "")
        except Exception:
            detail = (r.text or "")[:200]
        raise CBEError(502, f"CBE server error {r.status_code}: {detail or 'no detail'}")
    if r.status_code != 200:
        raise CBEError(502, f"CBE returned {r.status_code}")

    try:
        data = r.json()
    except Exception:
        raise CBEError(502, "CBE returned non-JSON response")

    # Detect error-in-200 responses
    if isinstance(data, dict) and data.get("error"):
        raise CBEError(404, f"CBE error: {data.get('detail') or data.get('error')}")

    raw = json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    return url, data, digest
