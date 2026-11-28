# Shega Verify

Payment verification API for Ethiopian payments (Telebirr; CBE support in the code).

```
client  --POST /verify (x-api-key)-->  api.robel.bond   (VPS: this API, Docker + Caddy HTTPS)
                                         | signed GET (X-Proxy-Secret), HMAC-signed answer
                                         v
                                      robel.bond/fetch.php  (Ethio telecom hosting, Ethiopian IP)
                                         v
                                      transactioninfo.ethiotelecom.et/receipt/<id>
```

## API
- `GET /health` → `{"status":"ok","bridge_signed":true,"admin_enabled":true}`
- `POST /verify` with header `x-api-key`, body `{"transaction_id":"DKR8QRAG9K","expected_amount":"650","order_ref":"order-1"}`
  (or `sms_text` instead of `transaction_id`). The receipt must be Completed, paid to the integrator's
  Telebirr name and last 4 digits, and match the amount. The same order again answers `idempotent:true`;
  the same transaction for another order answers `duplicate_transaction`.
- Admin (header `x-admin-key` = `GATEWAY_SECRET`): `POST /admin/integrators`
  `{"name":"…","telebirr_name":"…","phone_suffix":"1234"}` returns a new API key once;
  `GET /admin/integrators`; `POST /admin/keys/revoke`.

## Server setup (VPS, once)
1. Give the server a read-only GitHub deploy key, then clone into `/srv/verify/code`:
   `ssh-keygen -t ed25519 -N "" -f /root/.ssh/verify_deploy` → add the `.pub` as a read-only deploy key →
   `GIT_SSH_COMMAND="ssh -i /root/.ssh/verify_deploy" git clone git@github.com:biniexo32-eng/shega-verify.git /srv/verify/code`
2. `bash /srv/verify/code/deploy/setup.sh api.robel.bond https://robel.bond/fetch.php`
   (creates secrets, starts the API with HTTPS, auto-updates every minute, daily database copies).
3. Upload `plesk/fetch.php` to the website folder (`httpdocs`) of the Ethiopian hosting, and the
   generated `/srv/verify/proxy_secret.php` one folder **above** it (not inside `httpdocs`).

Secrets live only in `/srv/verify/verify.env` and `proxy_secret.php`; never commit them.

## Tests
`python -m unittest discover -s tests` (30 tests).
