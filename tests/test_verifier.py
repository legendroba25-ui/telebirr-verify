"""Tests for the multi-tenant verification path.

Run:  python -m unittest discover -s tests -v
No network: the receipt fetch is replaced with fixture HTML.
"""

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMPDIR = tempfile.mkdtemp(prefix="tbverify-")
os.environ["DB_PATH"] = str(Path(TMPDIR) / "test.db")
os.environ["TELEBIRR_PROXY_SECRET"] = ""
os.environ["GATEWAY_SECRET"] = "t" * 40
os.environ["API_RATE_LIMIT_PER_HOUR"] = "1000"
os.environ["RECEIPT_CACHE_SECONDS"] = "600"

from app import gateway  # noqa: E402
from app import verify as v  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import db, init_db  # noqa: E402

TID = "DIO13ITXCV"


def receipt_html(tid=TID, name="TESHOME LEGESE KIROS", tail="9250",
                 amount="1.77", status="Completed"):
    account_row = (
        f"<tr><td>Credited party account</td><td>2519****{tail}</td></tr>"
        if tail else ""
    )
    return f"""<html><body>
<table>
  <tr><td>Credited Party name</td><td>{name}</td></tr>
  {account_row}
  <tr><td>Payer telebirr</td><td>2519****8794</td></tr>
  <tr><td>transaction status</td><td>{status}</td></tr>
</table>
<table>
  <tr><td>Invoice No</td><td>Paid At</td><td>Settled Amount</td></tr>
  <tr><td>{tid}</td><td>24-09-2026 12:55:12</td><td>{amount} Birr</td></tr>
</table>
</body></html>"""


class FakeReceipts:
    def __init__(self):
        self.pages = {}
        self.calls = []

    def add(self, reference, html):
        self.pages[reference] = html

    async def __call__(self, reference):
        self.calls.append(reference)
        if reference not in self.pages:
            raise v.ReceiptError(404, "reference_not_found")
        body = self.pages[reference]
        return body, hashlib.sha256(body.encode()).hexdigest()


class FakeClient:
    host = "10.0.0.1"


class FakeRequest:
    def __init__(self, headers=None, body=b"{}"):
        self.headers = headers or {}
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.client = FakeClient()

    async def body(self):
        return self._body


def make_integrator(telebirr_name="TESHOME LEGESE KIROS", suffix="9250",
                    key="tk_" + "a" * 30):
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO integrators (name, telebirr_name, phone_suffix, active, created_at) "
            "VALUES (?, ?, ?, 1, '2026-11-28T00:00:00')",
            ("Test Biz", telebirr_name, suffix),
        )
        integrator_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO api_keys (integrator_id, key_hash, label, active, created_at) "
            "VALUES (?, ?, 'test', 1, '2026-11-28T00:00:00')",
            (integrator_id, gateway.hash_key(key)),
        )
        api_key_id = cur.lastrowid
    return {"id": integrator_id, "name": "Test Biz", "telebirr_name": telebirr_name,
            "phone_suffix": suffix, "api_key_id": api_key_id}


class Base(unittest.TestCase):
    def setUp(self):
        init_db()
        with db() as conn:
            for table in ("verifications", "verify_attempts", "receipt_cache",
                          "api_keys", "integrators"):
                conn.execute(f"DELETE FROM {table}")
        self.fake = FakeReceipts()
        self._original_fetch = v.fetch_receipt
        v.fetch_receipt = self.fake
        settings.api_rate_limit_per_hour = 1000
        settings.receipt_cache_seconds = 600
        self.integrator = make_integrator()

    def tearDown(self):
        v.fetch_receipt = self._original_fetch
        settings.gateway_secret = "t" * 40
        settings.api_rate_limit_per_hour = 1000

    def verify(self, reference=TID, expected=None, order_ref=None, integrator=None):
        return asyncio.run(v.verify_standalone(
            reference, integrator or self.integrator,
            expected_amount=expected, order_ref=order_ref, ip="10.0.0.1",
        ))

    def claims(self):
        with db() as conn:
            rows = conn.execute("SELECT * FROM verifications").fetchall()
        return [dict(r) for r in rows]


class VerificationTests(Base):
    def test_valid_receipt_verifies(self):
        self.fake.add(TID, receipt_html())
        result = self.verify(order_ref="order-1")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["amount_cents"], 177)
        self.assertEqual(result["amount"], 1.77)
        self.assertEqual(result["receiver_phone_tail"], "9250")
        self.assertEqual(result["order_ref"], "order-1")
        self.assertFalse(result["idempotent"])
        self.assertEqual(len(self.claims()), 1)

    def test_name_word_order_does_not_matter(self):
        self.fake.add(TID, receipt_html(name="KIROS TESHOME LEGESE"))
        self.assertTrue(self.verify(order_ref="o")["ok"])

    def test_name_subset_is_rejected(self):
        self.integrator = make_integrator(telebirr_name="TESHOME LEGESE", key="tk_" + "b" * 30)
        self.fake.add(TID, receipt_html())
        result = self.verify(order_ref="o")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "receiver_name_mismatch")
        self.assertEqual(self.claims(), [])

    def test_single_name_does_not_match_full_name(self):
        self.integrator = make_integrator(telebirr_name="TESHOME", key="tk_" + "c" * 30)
        self.fake.add(TID, receipt_html())
        self.assertEqual(self.verify(order_ref="o")["reason"], "receiver_name_mismatch")

    def test_wrong_phone_suffix_is_rejected(self):
        self.integrator = make_integrator(suffix="1111", key="tk_" + "d" * 30)
        self.fake.add(TID, receipt_html())
        result = self.verify(order_ref="o")
        self.assertEqual(result["reason"], "receiver_phone_suffix_mismatch")

    def test_missing_tail_fails_closed(self):
        self.fake.add(TID, receipt_html(tail=None))
        result = self.verify(order_ref="o")
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "receiver_phone_suffix_mismatch")

    def test_unsettled_status_is_rejected(self):
        self.fake.add(TID, receipt_html(status="Pending"))
        self.assertEqual(self.verify(order_ref="o")["reason"], "receipt_status_not_settled")

    def test_amount_compared_in_cents(self):
        self.fake.add(TID, receipt_html(amount="1.70"))
        self.assertTrue(self.verify(expected="1.7", order_ref="o")["ok"])

        self.fake.add("SECOND01", receipt_html(tid="SECOND01"))
        self.assertEqual(self.verify("SECOND01", expected=1.78, order_ref="o2")["reason"],
                         "amount_mismatch")

    def test_expected_amount_with_sub_cent_precision_is_rejected(self):
        self.fake.add(TID, receipt_html())
        result = self.verify(expected="1.777", order_ref="o")
        self.assertEqual(result["reason"], "invalid_expected_amount")

    def test_invalid_reference_format_never_fetches(self):
        result = self.verify(reference="ab")
        self.assertEqual(result["reason"], "invalid_reference_format")
        self.assertEqual(self.fake.calls, [])

    def test_reference_mismatch_is_rejected(self):
        self.fake.add(TID, receipt_html(tid="OTHER00001"))
        result = self.verify(order_ref="o")
        self.assertEqual(result["reason"], "reference_mismatch")

    def test_unknown_reference_is_a_retryable_error(self):
        result = self.verify(reference="NOTHERE1")
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["reason"], "reference_not_found")
        self.assertTrue(result["retryable"])


class ReplayTests(Base):
    def test_retry_of_same_order_is_idempotent(self):
        self.fake.add(TID, receipt_html())
        first = self.verify(order_ref="order-7")
        second = self.verify(order_ref="order-7")
        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(len(self.claims()), 1)

    def test_same_receipt_cannot_settle_a_second_order(self):
        self.fake.add(TID, receipt_html())
        self.assertTrue(self.verify(order_ref="order-7")["ok"])
        second = self.verify(order_ref="order-8")
        self.assertFalse(second["ok"])
        self.assertEqual(second["reason"], "duplicate_transaction")
        self.assertEqual(second["first_order_ref"], "order-7")

    def test_stateless_lookup_is_idempotent(self):
        self.fake.add(TID, receipt_html())
        first = self.verify()
        second = self.verify()
        self.assertTrue(first["ok"] and second["ok"])
        self.assertEqual(first["order_ref"], f"txn:{TID}")
        self.assertTrue(second["idempotent"])

    def test_two_tenants_can_claim_the_same_receipt(self):
        self.fake.add(TID, receipt_html())
        other = make_integrator(key="tk_" + "e" * 30)
        self.assertTrue(self.verify(order_ref="a")["ok"])
        self.assertTrue(self.verify(order_ref="a", integrator=other)["ok"])
        self.assertEqual(len(self.claims()), 2)


class OperationalTests(Base):
    def test_rate_limit_blocks_after_the_hourly_quota(self):
        self.fake.add(TID, receipt_html())
        settings.api_rate_limit_per_hour = 1
        self.assertTrue(self.verify(order_ref="o1")["ok"])
        blocked = self.verify(order_ref="o2")
        self.assertEqual(blocked["reason"], "rate_limited")
        self.assertEqual(blocked["status"], "error")

    def test_second_lookup_inside_the_window_is_served_from_cache(self):
        self.fake.add(TID, receipt_html())
        self.verify()
        self.verify()
        self.assertEqual(len(self.fake.calls), 1)

    def test_rejections_do_not_poison_a_later_legitimate_attempt(self):
        self.fake.add(TID, receipt_html(amount="1.77"))
        self.assertEqual(self.verify(expected="2.00", order_ref="o")["reason"], "amount_mismatch")
        self.assertTrue(self.verify(expected="1.77", order_ref="o")["ok"])


class GatewayTests(Base):
    def call(self, handler, headers=None, body=b"{}"):
        return asyncio.run(handler(FakeRequest(headers=headers, body=body)))

    def test_bad_api_key_is_401(self):
        response = self.call(gateway.verify_endpoint, {"x-api-key": "nope"})
        self.assertEqual(response.status_code, 401)

    def test_verify_through_the_gateway(self):
        self.fake.add(TID, receipt_html())
        key = "tk_" + "a" * 30
        response = self.call(gateway.verify_endpoint,
                             {"x-api-key": key},
                             {"transaction_id": TID, "order_ref": "order-1",
                              "expected_amount": 1.77})
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["transaction_id"], TID)

    def test_missing_transaction_id_is_400(self):
        response = self.call(gateway.verify_endpoint, {"x-api-key": "tk_" + "a" * 30}, {})
        self.assertEqual(response.status_code, 400)

    def test_transaction_id_from_sms(self):
        self.fake.add(TID, receipt_html())
        sms = "You have received 1.77 Birr. Your transaction number is DIO13ITXCV. Thank you."
        response = self.call(gateway.verify_endpoint,
                             {"x-api-key": "tk_" + "a" * 30},
                             {"sms_text": sms, "order_ref": "order-9"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.body)["ok"])

    def test_weak_admin_secret_disables_admin_routes(self):
        settings.gateway_secret = "admin123"
        response = self.call(gateway.create_integrator, {"x-admin-key": "admin123"},
                             {"telebirr_name": "NEW BIZ", "phone_suffix": "1234"})
        self.assertEqual(response.status_code, 503)

    def test_admin_creates_then_revokes_an_integrator(self):
        headers = {"x-admin-key": "t" * 40}
        created = self.call(gateway.create_integrator, headers,
                            {"name": "Shop", "telebirr_name": "abebe bikila",
                             "phone_suffix": "4321"})
        self.assertEqual(created.status_code, 200, created.body)
        payload = json.loads(created.body)
        self.assertTrue(payload["api_key"].startswith("tk_"))

        duplicate = self.call(gateway.create_integrator, headers,
                              {"telebirr_name": "ABEBE BIKILA", "phone_suffix": "4321"})
        self.assertEqual(duplicate.status_code, 409)

        self.fake.add(TID, receipt_html(name="ABEBE BIKILA", tail="4321"))
        ok = self.call(gateway.verify_endpoint, {"x-api-key": payload["api_key"]},
                       {"transaction_id": TID, "order_ref": "x"})
        self.assertEqual(ok.status_code, 200)

        revoked = self.call(gateway.revoke_key, headers, {"api_key": payload["api_key"]})
        self.assertEqual(revoked.status_code, 200)
        self.assertEqual(json.loads(revoked.body)["revoked"], 1)

        after = self.call(gateway.verify_endpoint, {"x-api-key": payload["api_key"]},
                          {"transaction_id": TID, "order_ref": "y"})
        self.assertEqual(after.status_code, 401)

    def test_admin_routes_reject_unsigned_callers(self):
        response = self.call(gateway.create_integrator, {},
                             {"telebirr_name": "NEW BIZ", "phone_suffix": "1234"})
        self.assertEqual(response.status_code, 401)


class BridgeSignatureTests(unittest.TestCase):
    """The bridge reply must be provably from the bridge."""

    def setUp(self):
        self._original = settings.telebirr_proxy_secret

    def tearDown(self):
        settings.telebirr_proxy_secret = self._original

    def envelope(self, secret, html, sig=None):
        import base64
        import hmac
        payload = base64.b64encode(html.encode()).decode()
        if sig is None:
            sig = hmac.new(secret.encode(), payload.encode(), "sha256").hexdigest()
        return json.dumps({"ok": True, "v": 1, "payload": payload, "sig": sig})

    def test_valid_signature_returns_html(self):
        import httpx
        from app.receipt_client import _decode_body
        settings.telebirr_proxy_secret = "s" * 32
        response = httpx.Response(200, text=self.envelope("s" * 32, "<html>ok</html>"))
        self.assertEqual(_decode_body(response), "<html>ok</html>")

    def test_tampered_payload_is_rejected(self):
        import httpx
        from app.receipt_client import ReceiptError, _decode_body
        settings.telebirr_proxy_secret = "s" * 32
        response = httpx.Response(200, text=self.envelope("s" * 32, "<html>ok</html>",
                                                         sig="0" * 64))
        with self.assertRaises(ReceiptError) as caught:
            _decode_body(response)
        self.assertEqual(caught.exception.detail, "proxy_signature_invalid")

    def test_unsigned_reply_is_rejected(self):
        import httpx
        from app.receipt_client import ReceiptError, _decode_body
        settings.telebirr_proxy_secret = "s" * 32
        response = httpx.Response(200, text="<html>plain</html>")
        with self.assertRaises(ReceiptError) as caught:
            _decode_body(response)
        self.assertEqual(caught.exception.detail, "proxy_signature_missing")

    def test_plain_html_is_accepted_while_migrating(self):
        import httpx
        from app.receipt_client import _decode_body
        settings.telebirr_proxy_secret = ""
        response = httpx.Response(200, text="<html>plain</html>")
        self.assertEqual(_decode_body(response), "<html>plain</html>")


if __name__ == "__main__":
    unittest.main()
