<?php
/**
 * Telebirr receipt bridge for a host that can reach Ethio Telecom from inside
 * Ethiopia (the Plesk box). The verifier runs elsewhere; this script is the
 * only thing that talks to transactioninfo.ethiotelecom.et.
 *
 * Contract
 *   GET  fetch.php?id=<REF>   header: X-Proxy-Secret: <secret>
 *   200  {"ok":true,"v":1,"payload":"<base64 of the receipt HTML>","sig":"<hex hmac>"}
 *   4xx/5xx {"ok":false,"error":"..."}
 *
 * The HMAC is computed over the base64 string with the shared secret, so the
 * Python side can prove the HTML came from this host and was not tampered with.
 * Nothing is returned to unsigned callers: before this change anyone on the
 * internet could enumerate receipts.
 */

declare(strict_types=1);

const UPSTREAM         = 'https://transactioninfo.ethiotelecom.et/receipt/';
const MAX_PER_MINUTE   = 120;          // global ceiling, protects the upstream
const MAX_BODY_BYTES   = 512 * 1024;
const CONNECT_TIMEOUT  = 5;
const TOTAL_TIMEOUT    = 12;
const USER_AGENT       = 'Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36';

function respond(int $code, array $body): void
{
    http_response_code($code);
    header('Content-Type: application/json; charset=utf-8');
    header('X-Content-Type-Options: nosniff');
    header('X-Robots-Tag: noindex, nofollow');
    header('Cache-Control: no-store');
    echo json_encode($body, JSON_UNESCAPED_SLASHES);
    exit;
}

function fail(int $code, string $error, array $extra = []): void
{
    respond($code, ['ok' => false, 'error' => $error] + $extra);
}

/**
 * Secret resolution order:
 *   1. TELEBIRR_PROXY_SECRET in the PHP environment
 *   2. /home/<user>/proxy_secret.php  (one level above httpdocs)
 *   3. proxy_secret.php next to this script
 * A PHP file that only returns a string prints nothing when requested directly.
 */
function proxy_secret(): string
{
    $env = getenv('TELEBIRR_PROXY_SECRET');
    if (is_string($env) && $env !== '') {
        return $env;
    }
    foreach ([dirname(__DIR__) . '/proxy_secret.php', __DIR__ . '/proxy_secret.php'] as $file) {
        if (is_file($file)) {
            $value = include $file;
            if (is_string($value) && $value !== '') {
                return $value;
            }
        }
    }
    return '';
}

function rate_limit(): void
{
    $bucket = sys_get_temp_dir() . '/tb_fetch_' . date('YmdHi');
    $handle = @fopen($bucket, 'c+');
    if ($handle === false) {
        return; // never fail the request over the limiter
    }
    if (!flock($handle, LOCK_EX)) {
        fclose($handle);
        return;
    }
    $used = (int) stream_get_contents($handle);
    if ($used >= MAX_PER_MINUTE) {
        flock($handle, LOCK_UN);
        fclose($handle);
        fail(429, 'rate_limited');
    }
    ftruncate($handle, 0);
    rewind($handle);
    fwrite($handle, (string) ($used + 1));
    fflush($handle);
    flock($handle, LOCK_UN);
    fclose($handle);
}

// ---- auth ----
$secret = proxy_secret();
if ($secret === '') {
    fail(500, 'not_configured', ['detail' => 'proxy_secret.php is missing']);
}

$given = $_SERVER['HTTP_X_PROXY_SECRET'] ?? '';
if (!is_string($given) || $given === '' || !hash_equals($secret, $given)) {
    fail(403, 'forbidden');
}

// ---- input ----
$id = strtoupper(trim((string) ($_GET['id'] ?? '')));
if (!preg_match('/^[A-Z0-9]{6,20}$/', $id)) {
    fail(400, 'invalid_reference');
}

rate_limit();

// ---- upstream ----
$ch = curl_init(UPSTREAM . rawurlencode($id));
curl_setopt_array($ch, [
    CURLOPT_RETURNTRANSFER => true,
    CURLOPT_CONNECTTIMEOUT => CONNECT_TIMEOUT,
    CURLOPT_TIMEOUT        => TOTAL_TIMEOUT,
    CURLOPT_FOLLOWLOCATION => false,
    CURLOPT_SSL_VERIFYPEER => true,
    CURLOPT_SSL_VERIFYHOST => 2,
    CURLOPT_USERAGENT      => USER_AGENT,
    CURLOPT_HTTPHEADER     => [
        'Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language: en-US,en;q=0.9,am;q=0.8',
        'Cache-Control: no-cache',
    ],
]);

$body = curl_exec($ch);
$status = (int) curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
$curlError = curl_error($ch);
if (PHP_VERSION_ID < 80000) {
    curl_close($ch);
}

if ($body === false) {
    fail(502, 'upstream_unreachable', ['detail' => $curlError]);
}
if ($status === 404) {
    fail(404, 'not_found');
}
if ($status !== 200) {
    fail(502, 'upstream_status', ['status' => $status]);
}
if (strlen($body) > MAX_BODY_BYTES) {
    fail(502, 'upstream_too_large');
}

$payload = base64_encode($body);
respond(200, [
    'ok'      => true,
    'v'       => 1,
    'payload' => $payload,
    'sig'     => hash_hmac('sha256', $payload, $secret),
]);
