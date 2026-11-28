import os
from pathlib import Path
from dotenv import load_dotenv

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(ENV_PATH)

def _get(key: str, default: str | None = None, required: bool = False) -> str:
    val = os.environ.get(key, default)
    if required and (val is None or val == ""):
        raise RuntimeError(f"missing required env var: {key}")
    return val  # type: ignore

class Settings:
    def __init__(self):
        self.telebirr_receipt_base = _get(
            "TELEBIRR_RECEIPT_BASE",
            "https://transactioninfo.ethiotelecom.et/receipt/",
        )
        # Made optional so the API can run without a Telegram bot
        self.telebirr_merchant_name = _get("TELEBIRR_MERCHANT_NAME", required=False)
        self.telebirr_merchant_phone = _get("TELEBIRR_MERCHANT_PHONE", required=False)

        # The Plesk bridge that can reach Ethio Telecom from inside Ethiopia.
        self.telebirr_proxy_url = _get(
            "TELEBIRR_PROXY_URL",
            "https://nexocodes.pro.et/fetch.php",
        )
        # Shared secret with proxy_secret.php on the Plesk host. When set, every
        # bridge response must carry a valid HMAC or it is rejected.
        self.telebirr_proxy_secret = _get("TELEBIRR_PROXY_SECRET", "", required=False)

        self.proxy_url = os.environ.get("PROXY_URL") or None
        self.redis_url = _get("REDIS_URL", "redis://localhost:6379/0")
        self.db_path = _get("DB_PATH", "./marketplace.db")
        self.ref_ttl_minutes = int(_get("REF_TTL_MINUTES", "30"))
        self.rate_limit_per_hour = int(_get("RATE_LIMIT_PER_HOUR", "10"))

        # Made optional so the API can run without a Telegram bot
        self.bot_token = _get("BOT_TOKEN", required=False)
        self.admin_ids = _get("ADMIN_IDS", required=False)

        self.cbe_merchant_account = _get("CBE_MERCHANT_ACCOUNT", "1000236490746")
        self.cbe_merchant_name = _get("CBE_MERCHANT_NAME", "BINIYAM TADESE WORKU")

        self.gateway_secret = _get("GATEWAY_SECRET", required=False)

        # --- verification API ---
        self.api_rate_limit_per_hour = int(_get("API_RATE_LIMIT_PER_HOUR", "120"))
        self.receipt_cache_seconds = int(_get("RECEIPT_CACHE_SECONDS", "600"))

    @property
    def admin_id_set(self) -> set[int]:
        if not self.admin_ids:
            return set()
        return {int(x) for x in self.admin_ids.split(",") if x.strip()}

    @property
    def admin_enabled(self) -> bool:
        """A short or well-known admin secret is treated as no admin at all."""
        secret = self.gateway_secret or ""
        if len(secret) < 24:
            return False
        return secret.lower() not in {"admin123", "changeme", "secret", "password"}

settings = Settings()
