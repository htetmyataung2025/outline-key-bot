"""Flask routes: Telegram webhook + health + expiry cron.

⚠️ IMPORTANT (Vercel behaviour)
The project rewrites every request to ``/api/index.py`` and the WSGI app
receives PATH_INFO = the *rewrite destination*, NOT the client's path.
That is why the old monolith used one universal catch-all route, and why
``/health``, ``/webhook`` style routes never match on Vercel.

So this module is intentionally **path-agnostic**:

- any **POST** → Telegram update (webhook works on ``/``, ``/webhook``,
  ``/index.py``, ``/api/index.py`` — whatever the webhook URL is)
- **GET + Vercel Cron user-agent** → run the nightly expiry cron
- any other **GET** → 200 health text (uptime monitors); dotted probe paths
  (``/.env`` etc.) return 404 when the real path is visible (local/dev)
"""

import base64
import hmac
import os
import platform

import telebot
from flask import Response, jsonify, redirect, render_template_string, request, send_from_directory

from bot_app.config import (
    MY_PAYMENT_PHONES, OCR_API_KEY, REQUIRED_CHANNEL,
    admin_chat_ids, admin_env_sources, admin_ids_masked, cron_secret,
    is_telegram_configured, outline_api_urls, reminder_cron_secret,
    telegram_webhook_secret, telegram_webhook_secret_enforced,
)
from bot_app.extensions import bot
from bot_app.extensions import flask_app as app
from bot_app.helpers.webhook_guard import ensure_webhook, expected_webhook_url
from bot_app.services.notifier import run_expiry_cron
from bot_app.services.points_reminder import run_cooldown_reminders

CRON_USER_AGENT = "vercel-cron"


def diag_key():
    """Access key for /diag: the DIAG_SECRET env var, or "" (disabled).

    Audit 2026-12-28 (High): the old key was sha256(TELEGRAM_TOKEN)[:16]
    — a 64-bit hash of a secret that also signs other things — and the
    payload returned full Outline API URLs (the server credentials)
    while minting+deleting a test key on every call. /diag is now off
    unless the owner sets DIAG_SECRET to a long random value (>= 32
    chars), and the payload never contains URLs or creates keys.
    """
    secret = (os.environ.get("DIAG_SECRET") or "").strip()
    return secret if len(secret) >= 32 else ""


def _secret_matches(provided, secret):
    """Constant-time secret compare (bytes, so non-ASCII input can't raise)."""
    if not provided or not secret:
        return False
    return hmac.compare_digest(str(provided).encode("utf-8"),
                               str(secret).encode("utf-8"))


def _bearer_matches(secret):
    """True when ``Authorization: Bearer <secret>`` matches (hmac)."""
    auth = request.headers.get("Authorization", "")
    scheme, _, provided = auth.partition(" ")
    if scheme.lower() != "bearer" or not provided:
        return False
    return _secret_matches(provided.strip(), secret)


def _webhook_secret_ok():
    """Verify Telegram's secret-token header (two-stage rollout).

    - ``TELEGRAM_WEBHOOK_SECRET`` unset: allow (legacy behaviour; deploying
      this code before setting the env var changes nothing live).
    - Stage 1 (enforce off): OBSERVE ONLY — missing AND mismatched
      headers are both accepted (mismatch is logged). Rejecting a
      mismatch here took the bot deaf live (2026-12-22): Telegram had
      a secret registered that differed from the env value (typed /
      edited during rollout), so every real update arrived with a
      present-but-wrong header and got 403, while header-less probes
      still returned 200 and masked the outage. The cron
      ``ensure_webhook`` re-registration syncs Telegram to the env
      value; only after that may stage 2 start.
    - Stage 2 (``TELEGRAM_WEBHOOK_SECRET_ENFORCE=1``): header must be
      present and match (hmac), else 403 unprocessed.
    """
    secret = telegram_webhook_secret()
    if not secret:
        return True
    provided = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if _secret_matches(provided, secret):
        return True
    if not telegram_webhook_secret_enforced():
        print("Webhook secret mismatch/missing (stage 1, accepting):",
              "missing" if not provided else "mismatch")
        return True
    return False


def _process_update():
    """Parse and dispatch one Telegram update (always ACK 200).

    update_id dedupe (audit 2026-12-28): Telegram redelivers an update
    when the webhook response is lost/slow; without a claim the same
    message/callback ran twice (double buy prompts, double replies).
    The claim is best-effort — if the KV store is unreachable we still
    process (handler-level idempotency locks remain), because a deaf
    bot is worse than a rare duplicate.
    """
    try:
        json_string = request.get_data().decode("utf-8")
        try:
            import json as _json
            _update_id = _json.loads(json_string).get("update_id")
        except Exception:
            _update_id = None
        if isinstance(_update_id, int):
            try:
                from bot_app.storage.kv import redis_set_nx as _nx
                if _nx(f"tg_update:{_update_id}", 2 * 86400) is False:
                    return jsonify({"status": "ok", "duplicate": True}), 200
            except Exception:
                pass
        update = telebot.types.Update.de_json(json_string)
        if update:
            bot.process_new_updates([update])
    except Exception as e:
        import traceback
        print("Webhook Processing Error:", e)
        traceback.print_exc()
    return jsonify({"status": "ok"}), 200


def _is_cron_request():
    """True for an authorised Vercel cron invocation.

    The cron user-agent / ``x-vercel-cron`` header alone is spoofable by
    anyone who can reach the URL, so when ``CRON_SECRET`` is set the
    request must ALSO carry ``Authorization: Bearer $CRON_SECRET`` (Vercel
    sends it automatically on cron invocations once the env var exists —
    no vercel.json change needed). When ``CRON_SECRET`` is unset the
    legacy user-agent-only behaviour is kept, so deploying this code
    before setting the env var cannot break the nightly cron. A failed
    check falls through to the plain health response; the cron body
    (expiry, webhook guard, backup) simply never runs.
    """
    ua = request.headers.get("User-Agent", "")
    if not (ua.startswith(CRON_USER_AGENT)
            or request.headers.get("x-vercel-cron") == "1"):
        return False
    secret = cron_secret()
    if not secret:
        return True
    return _bearer_matches(secret)


def _is_reminder_request():
    """True for an authorised cooldown-reminder ping.

    Driven by an EXTERNAL scheduler (Vercel Hobby crons only fire daily), so it
    is guarded by a shared secret instead of the Vercel cron user-agent. The
    secret may arrive as ``Authorization: Bearer <secret>`` or ``?key=<secret>``.
    Disabled (never matches) when ``REMINDER_CRON_SECRET`` is unset.
    """
    secret = reminder_cron_secret()
    if not secret:
        return False
    if _bearer_matches(secret):
        return True
    return _secret_matches(request.args.get("key", ""), secret)


def _notify_webhook_restore(guard):
    """Tell admins the delivery path drifted and was auto-repaired."""
    text = (
        "🛠️ Webhook auto-repair: Telegram delivery ပြန်တောင့်တင်းပါပြီ။\n"
        f"Drifted URL: {guard.get('previous') or '∅'}\n"
        f"Restored URL: {guard.get('url')}"
    )
    for chat_id in admin_chat_ids():
        try:
            bot.send_message(chat_id, text)
        except Exception:
            pass


def _is_diag_request():
    # Only the exact /diag path (when visible) + a configured long
    # secret; a bare ?key= on any other GET must not trigger it.
    if request.path not in ("/diag", "/api/index.py", "/index.py"):
        return False
    secret = diag_key()
    key = request.args.get("key", "")
    return bool(secret) and bool(key) and hmac.compare_digest(
        key.encode("utf-8"), secret.encode("utf-8"))


def _diag_payload():
    """Secret-safe config snapshot (no ids/tokens in full, booleans + counts)."""
    urls = outline_api_urls()
    connectivity = {}
    import requests as _requests

    for i, url in enumerate(urls, 1):
        label = f"s{i}"
        get_ok = False
        try:
            gr = _requests.get(f"{url}/access-keys", verify=False, timeout=6)
            get_ok = 200 <= gr.status_code < 400
        except Exception:
            get_ok = False
        # Never the URL itself: an Outline API URL embeds the server
        # secret. GET-only probe — no test key is created/deleted.
        connectivity[label] = {"get": get_ok}

    try:
        live_webhook = (getattr(bot.get_webhook_info(), "url", "") or "").strip()
    except Exception:
        live_webhook = ""
    expected_webhook = expected_webhook_url()

    return {
        "status": "ok",
        "platform": "vercel" if os.environ.get("VERCEL") else "local",
        "git_sha": os.environ.get("VERCEL_GIT_COMMIT_SHA", "")[:7],
        "python": platform.python_version(),
        "telegram_configured": is_telegram_configured(),
        "admins": len(admin_chat_ids()),
        "admin_ids_masked": admin_ids_masked(),
        "admin_env_sources": admin_env_sources(),
        "outline_servers": len(urls),
        "outline_connectivity": connectivity,
        "kv": bool(os.environ.get("KV_REST_API_URL")),
        "ocr": bool(OCR_API_KEY),
        "payment_phones": len(MY_PAYMENT_PHONES),
        "required_channel": REQUIRED_CHANNEL,
        "webhook_url": live_webhook,
        "webhook_ok": (live_webhook.rstrip("/") == expected_webhook.rstrip("/")
                       if expected_webhook else None),
        # Booleans only (never values): lets the owner confirm which
        # rollout stage the live deployment is in before enforcing.
        "webhook_secret_configured": bool(telegram_webhook_secret()),
        "webhook_secret_enforced": telegram_webhook_secret_enforced(),
        "cron_secret_configured": bool(cron_secret()),
    }


from bot_app.routes_admin import admin_bp
from bot_app.routes_app import app_bp
from bot_app.routes_user import user_bp

# Register Admin and Customer REST API Blueprints
app.register_blueprint(admin_bp)
app.register_blueprint(user_bp)
app.register_blueprint(app_bp)

# ── One-tap key import landing page (/go/<token>) ───────────────────
# Telegram URL buttons reject custom schemes (ss://), so the bot hands out
# signed https links to this page; it fires the target app's scheme and keeps
# manual/copy fallbacks for restricted in-app browsers.
_GO_PAGE = """<!doctype html>
<html lang="my">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>🔑 VPN Key Import</title>
<style>
  body { font-family:-apple-system,'Segoe UI',Roboto,sans-serif; background:#0b1120; color:#e2e8f0;
         display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0; padding:24px; box-sizing:border-box; }
  .card { background:#1e293b; border-radius:16px; padding:28px 22px; max-width:420px; width:100%; text-align:center; }
  h1 { font-size:18px; margin:0 0 6px; color:#10b981; }
  p { font-size:13.5px; line-height:1.6; color:#94a3b8; margin:8px 0 18px; word-break:break-all; }
  a.btn, button.btn { display:block; width:100%; box-sizing:border-box; padding:13px 16px; margin:10px 0;
         border-radius:10px; border:none; font-size:15px; font-weight:600; text-decoration:none; cursor:pointer; }
  .primary { background:#10b981; color:#04281c; }
  .ghost { background:transparent; color:#10b981; border:1px solid rgba(16,185,129,.45); }
  .hint { font-size:12px; color:#64748b; margin-top:14px; }
  .ok { color:#10b981; display:none; margin:6px 0 0; }
</style>
</head>
<body>
<div class="card">
  <h1>🔑 VPN Key Import</h1>
  <p>{{ key_label }}</p>
  <a class="btn primary" href="{{ ss_attr }}">📲 Outline တွင် ဖွင့်မည်</a>
  <a class="btn ghost" href="{{ v2box_attr }}">🟩 V2Box တွင် ဖွင့်မည်</a>
  <a class="btn ghost" href="{{ incy_attr }}">🧩 INCY တွင် ဖွင့်မည်</a>
  <button class="btn ghost" id="copy">📋 Key ကို Copy မည်</button>
  <p class="ok" id="copied">✅ Copy ကူးပြီးပါပြီ — V2Box → ➕ → Import from clipboard မှလည်း ထည့်နိုင်ပါသည်</p>
  <p class="hint">ဖွင့်လို့ မရပါက Outline / V2Box / INCY app ကို နောက်ဆုံး version အထိ update လုပ်ပါ (သို့) install လုပ်ပါ။</p>
</div>
<script>
var ss = {{ ss_attr | tojson }};
var auto = {{ auto_url | tojson }};
try { window.location.href = auto; } catch (e) {}
document.getElementById('copy').addEventListener('click', function () {
  var done = function () { document.getElementById('copied').style.display = 'block'; };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(ss).then(done);
  } else {
    var t = document.createElement('textarea'); t.value = ss;
    document.body.appendChild(t); t.select();
    try { document.execCommand('copy'); } catch (e) {}
    document.body.removeChild(t); done();
  }
});
</script>
</body>
</html>"""


@app.route("/go/<token>", methods=["GET"])
def go_deep_link(token):
    from bot_app.helpers.deeplink import verify_go_token
    from bot_app.services.registry import load_persistent_keys
    from urllib.parse import quote

    ref = verify_go_token(token)
    if not ref:
        return "Invalid link", 404

    entry = load_persistent_keys().get(f"{ref[0]}_{ref[1]}") or {}
    access_url = (entry.get("access_url") or "").strip()
    if not access_url:
        return "Key not found", 404

    key_label = access_url.split("#", 1)[1] if "#" in access_url else "VPN Access Key"
    scheme_for = {
        "outline": access_url,
        "incy": f"incy://add/{access_url}",
        # V2Box install-config expects a URL-encoded config link.
        "v2box": f"v2box://install-config?url={quote(access_url, safe='')}",
    }
    auto_url = scheme_for.get(request.args.get("app"), access_url)
    return render_template_string(
        _GO_PAGE,
        key_label=key_label,
        ss_attr=access_url,
        v2box_attr=scheme_for["v2box"],
        incy_attr=scheme_for["incy"],
        auto_url=auto_url,
    ), 200, {"Cache-Control": "no-store"}


class VercelPathFixMiddleware:
    """Restores real request path from Vercel rewrite headers if rewritten to /api/index.py."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        matched = environ.get("HTTP_X_MATCHED_PATH") or environ.get("HTTP_X_FORWARDED_URI")
        if matched and environ.get("PATH_INFO") in ("/api/index.py", "/index.py"):
            # Vercel forwards the RAW request-target, still percent-encoded
            # (e.g. %23 for '#'). WSGI requires a DECODED PATH_INFO — Flask's
            # own dev server decodes, which is why these routes worked locally
            # but 404'd on production ("Slip not found" for id '#082412').
            if "%" in matched:
                from urllib.parse import unquote
                matched = unquote(matched)
            environ["PATH_INFO"] = matched
        return self.wsgi_app(environ, start_response)


app.wsgi_app = VercelPathFixMiddleware(app.wsgi_app)
MINI_APP_DIST = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "mini_app", "dist"))


# Icon name per route; the base64 payloads live in bot_app.icon_assets
# (107 KB of string literals). Importing that module at app startup made
# every cold start parse it (~30 ms Active CPU, 2026-12-27 audit) for
# routes hit a handful of times a day, so it is imported lazily inside
# serve_icon() and cached by the interpreter after first use.
_ICON_ROUTES = {
    "/apple-touch-icon.png": "APPLE_TOUCH_ICON_PNG",
    "/apple-touch-icon-precomposed.png": "APPLE_TOUCH_ICON_PNG",
    "/icon-192.png": "ICON_192_PNG",
    "/icon-512.png": "ICON_512_PNG",
    "/favicon.ico": "FAVICON_PNG",
    "/favicon.png": "FAVICON_PNG",
}


@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
@app.route("/icon-192.png")
@app.route("/icon-512.png")
@app.route("/favicon.ico")
@app.route("/favicon.png")
def serve_icon():
    """H&E logo icon for iOS home-screen shortcut / favicon / manifest.

    Served from embedded base64 (GitHub push is UTF-8 only, so no binary
    PNG can live in the repo). Vercel rewrites these paths to the API.
    """
    from bot_app import icon_assets

    data = base64.b64decode(getattr(icon_assets, _ICON_ROUTES[request.path]))
    resp = Response(data, mimetype="image/png")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/manifest.webmanifest")
def serve_manifest():
    """Control Center PWA manifest with the correct content type.

    Mirrors dashboard/public/manifest.webmanifest; without this route
    the request fell through to the health text (text/html), so the
    home-screen install lost its name/icons (audit 2026-12-28, Low).
    """
    import json as _json
    manifest = {
        "background_color": "#ffffff",
        "display": "standalone",
        "icons": [
            {"purpose": "any maskable", "sizes": "192x192",
             "src": "/icon-192.png?v=2", "type": "image/png"},
            {"purpose": "any maskable", "sizes": "512x512",
             "src": "/icon-512.png?v=2", "type": "image/png"},
            {"sizes": "180x180", "src": "/apple-touch-icon.png?v=2",
             "type": "image/png"},
        ],
        "name": "Control Center",
        "scope": "/",
        "short_name": "Control Center",
        "start_url": "/",
        "theme_color": "#070814",
    }
    resp = Response(_json.dumps(manifest),
                    mimetype="application/manifest+json")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/app")
def mini_app_redirect():
    return redirect("/app/", code=302)


@app.route("/app/", defaults={"path": ""})
@app.route("/app/<path:path>")
def serve_mini_app(path=""):
    if not os.path.exists(MINI_APP_DIST):
        return "Mini App dist not found. Please build it with 'npm run build' in mini_app.", 404
    if path and os.path.exists(os.path.join(MINI_APP_DIST, path)):
        return send_from_directory(MINI_APP_DIST, path)
    return send_from_directory(MINI_APP_DIST, "index.html")


@app.route("/", defaults={"path": ""}, methods=["GET", "POST"])
@app.route("/<path:path>", methods=["GET", "POST"])
def entry(path=""):
    # If an admin API request was routed here (unmatched admin sub-path), return 404 JSON
    if request.method == "GET" and (
            request.path.startswith("/api/") or path.startswith("api/")):
        return jsonify({"error": "endpoint_not_found"}), 404

    if request.method == "POST":
        if not _webhook_secret_ok():
            # Forged/unregistered update: reject without processing.
            return jsonify({"error": "forbidden"}), 403
        return _process_update()

    # Protected self-check: GET /diag?key=<DIAG_SECRET> (disabled unless set)
    if _is_diag_request():
        return jsonify(_diag_payload()), 200

    if _is_cron_request():
        # Daily run claim: double trigger must not double-send. The
        # claim value is its start epoch; a completion marker is set
        # only when every step succeeded. A partial/killed run
        # (claim >30 min old, no marker) may be taken over and rerun
        # the same day — every step is idempotent/deduped — instead
        # of the day being silently skipped (audit 2026-12-28).
        import time as _time

        from bot_app.storage.kv import kv_configured as _kv_conf
        from bot_app.storage.kv import redis_delete as _r_del
        from bot_app.storage.kv import redis_delete_if_value as _r_del_if
        from bot_app.storage.kv import redis_get as _r_get
        from bot_app.storage.kv import redis_set as _r_set
        from bot_app.storage.kv import redis_set_nx as _r_nx
        from bot_app.timeutil import myanmar_now as _mm_now
        _cron_day = _mm_now().strftime('%Y-%m-%d')
        _cron_claim_key = f"cron_claim:{_cron_day}"
        _cron_done_key = f"cron_done:{_cron_day}"
        if _r_get(_cron_done_key):
            return jsonify({"status": "cron already ran today"}), 200
        _cron_claim_value = str(int(_time.time()))
        _cron_claim = _r_nx(_cron_claim_key, 36 * 3600,
                            value=_cron_claim_value)
        if _cron_claim is False:
            _held = _r_get(_cron_claim_key)
            try:
                _held_age = int(_time.time()) - int(_held)
            except (TypeError, ValueError):
                _held_age = 0
            if _held_age > 1800 and _r_del_if(_cron_claim_key, _held):
                _cron_claim_value = str(int(_time.time()))
                _cron_claim = _r_nx(_cron_claim_key, 36 * 3600,
                                    value=_cron_claim_value)
            if _cron_claim is not True:
                return jsonify({"status": "cron already ran today"}), 200
        if _cron_claim is None and _kv_conf():
            return jsonify({"status": "cron lock unavailable"}), 503
        try:
            guard = ensure_webhook(bot)
            if guard.get("fixed"):
                _notify_webhook_restore(guard)
            # Lifecycle first (owner 2026-12-22): expiry-day Auto Renew
            # must land BEFORE the expiry sweep warns/deletes, and the
            # 3d/1d reminders + server-down probe ride the daily cron.
            lifecycle = {}
            try:
                from bot_app.services.lifecycle import run_lifecycle_checks
                lifecycle = run_lifecycle_checks(force=True)
            except Exception:
                lifecycle = {"error": "lifecycle_failed"}
            # APPROVED-but-uncredited slips (credit failed after the
            # claim) must surface to admins daily until fixed — they
            # were previously invisible (audit 2026-12-28).
            slip_alert = {}
            try:
                from bot_app.services.slips import (
                    scan_uncredited_approved_slips)
                slip_alert = scan_uncredited_approved_slips()
            except Exception:
                slip_alert = {"error": "slip_scan_failed"}
            result = run_expiry_cron()
            # Daily Google Sheets backup of all bot records (no-op until the
            # owner configures the env vars; throttled to once per ~day).
            try:
                from bot_app.services.sheets_backup import maybe_run_daily_backup

                backup_result = maybe_run_daily_backup()
            except Exception:
                backup_result = {"ok": False, "reason": "error"}
            # Dead KV rows (expired locks/claims, stale idempotency
            # records) must not pile up in kv_store (owner: database
            # first). Best-effort; never blocks the cron.
            purge_result = {}
            try:
                from bot_app.storage.kv import purge_expired_rows

                purge_result = purge_expired_rows()
            except Exception:
                purge_result = {"error": "purge_failed"}
            # Partial run: release the claim (no done marker) so the
            # next trigger today retries the failed step instead of
            # the day being marked complete with work undone.
            _partial = (
                bool(lifecycle.get("error"))
                or bool(slip_alert.get("error"))
                or (backup_result.get("ok") is False
                    and backup_result.get("reason") not in (
                        "not_configured", None))
                or bool(purge_result.get("error")))
            if _partial:
                if _cron_claim is True:
                    _r_del_if(_cron_claim_key, _cron_claim_value)
            else:
                _r_set(_cron_done_key, {"day": _cron_day})
            return jsonify({"status": "cron partial" if _partial
                            else "cron completed",
                            "webhook_guard": guard,
                            "sheets_backup": backup_result,
                            "uncredited_slips": slip_alert,
                            "kv_purge": purge_result,
                            "lifecycle": lifecycle, **result}), 200

        except Exception:
            if _cron_claim is True:
                _r_del_if(_cron_claim_key, _cron_claim_value)
            raise

    if _is_reminder_request():
        # Webhook self-heal on every reminder ping (~15 min), not just
        # the daily cron: drift is repaired within minutes and admins
        # are alerted. reassert_secret=False avoids a setWebhook call
        # when the URL is already correct (daily cron re-asserts it).
        try:
            _guard = ensure_webhook(bot, reassert_secret=False)
            if _guard.get("fixed"):
                _notify_webhook_restore(_guard)
        except Exception:
            pass
        result = run_cooldown_reminders()
        # Also move any in-flight broadcast forward: the ~15-minute
        # pinger guarantees a broadcast finishes even if the admin
        # never taps the "continue" button.
        try:
            from bot_app.services.broadcast import advance_broadcast

            advance_broadcast(bot, budget_s=30.0, cap=100)
        except Exception:
            pass
        # Server-down probe every ping (~15 min) so admins hear within
        # minutes; reminders/auto-renew scan throttled inside.
        lifecycle = {}
        try:
            from bot_app.services.lifecycle import run_lifecycle_checks
            lifecycle = run_lifecycle_checks(force=False)
        except Exception:
            lifecycle = {"error": "lifecycle_failed"}
        return jsonify({"status": "reminder completed",
                        "lifecycle": lifecycle, **result}), 200

    # Hide secret-ish probe paths when the real path reaches us (dev/local).
    if path and path.rsplit("/", 1)[-1].startswith("."):
        return jsonify({"status": "not found"}), 404

    return "Bot is running perfectly!", 200



