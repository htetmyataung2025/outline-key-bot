"""Guard rails for local runs (avoid killing production delivery)."""

import os
import re

WEBHOOK_SUFFIX = "/webhook"
# Canonical production webhook (Spaceship backend, 2026-12-28 cutover).
# Vercel is rewrite-proxy ONLY: code must never register a *.vercel.app
# webhook again — that drift (old secret + ENFORCE) deafened the bot
# 2026-12-28 19:28 Yangon. VERCEL_PROJECT_PRODUCTION_URL is ignored.
CANONICAL_WEBHOOK_URL = "https://he.vpn.hma.qzz.io/webhook"

# Telegram only accepts secret_token values of 1-256 chars from this set;
# anything else makes setWebhook fail outright (which would also block a
# URL repair bundled into the same call), so validate before registering.
_SECRET_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


def expected_webhook_url() -> str:
    """Canonical production webhook URL — always he.vpn.hma.qzz.io.

    A WEBHOOK_URL override is honoured only when it already points at
    the canonical host; any other value (notably *.vercel.app left in
    a Vercel env) is ignored so no deployment can re-register the
    webhook away from the Spaceship backend.
    """
    override = (os.environ.get("WEBHOOK_URL") or "").strip().rstrip("/")
    host = override.split("://", 1)[-1].split("/", 1)[0].lower()
    if host == "he.vpn.hma.qzz.io":
        base = override.split("://", 1)[-1]
        if not base.endswith(WEBHOOK_SUFFIX):
            base += WEBHOOK_SUFFIX
        return f"https://{base}"
    return CANONICAL_WEBHOOK_URL


def _configured_secret() -> str:
    # Lazy import: keeps this module importable without bot_app.config's
    # import-time diagnostics, and config reads the env at call time.
    from bot_app.config import telegram_webhook_secret

    return telegram_webhook_secret()


def ensure_webhook(bot, expected_url=None, reassert_secret=True):
    """Self-heal production delivery: re-register the webhook if it drifted.

    The bot went deaf twice because the webhook pointed at the site root
    (static ``index.html`` rejects POST → 405, updates queue up). This
    compares the live registration against ``expected`` and resets it on
    mismatch.

    When ``TELEGRAM_WEBHOOK_SECRET`` is set it is (re-)registered via
    ``setWebhook(secret_token=...)`` on *every* check, even when the URL
    already matches: getWebhookInfo never reports the registered secret,
    so there is no way to detect secret drift (never registered, rotated,
    or wiped by a manual setWebhook elsewhere) other than re-asserting it.
    This runs from the daily cron, so the cost is one idempotent API call
    a day, and it is what makes the two-stage secret rollout work — set
    the env var, let one cron run register it, only then enforce.

    Returns ``{"checked", "url", "previous", "fixed", "error"}``.
    ``fixed`` means the *URL* had drifted and was repaired (the caller
    notifies admins on it); a secret-only re-registration adds
    ``"secret_token_registered": True`` without setting ``fixed``, so
    admins are not spammed daily. ``checked=False`` means no expected URL
    is configured (local dev) — the bot is never touched.
    """
    expected = (expected_url or expected_webhook_url()).strip()
    # Never register a Vercel URL, even if a caller passes one.
    if ".vercel.app" in expected:
        expected = CANONICAL_WEBHOOK_URL
    if not expected:
        return {"checked": False, "url": "", "previous": "", "fixed": False, "error": None}
    secret = _configured_secret()
    secret_error = None
    if secret and not _SECRET_TOKEN_RE.match(secret):
        # Never let a malformed secret block a URL repair: register the
        # URL without it and surface why in the cron response. (Updates
        # stay accepted while enforcement is off; fix the env value —
        # 1-256 chars of A-Z a-z 0-9 _ - — before enforcing.)
        secret_error = ("TELEGRAM_WEBHOOK_SECRET has an invalid format "
                        "(1-256 chars of A-Z a-z 0-9 _ -); not registered")
        secret = ""
    try:
        info = bot.get_webhook_info()
        previous = (getattr(info, "url", "") or "").strip()
        url_drifted = previous.rstrip("/") != expected.rstrip("/")
        if not url_drifted and not (secret and reassert_secret):
            result = {"checked": True, "url": expected, "previous": previous,
                      "fixed": False, "error": secret_error}
            if secret_error:
                result["secret_token_registered"] = False
            return result
        if secret:
            bot.set_webhook(url=expected, secret_token=secret)
        else:
            bot.set_webhook(url=expected)
        result = {"checked": True, "url": expected, "previous": previous,
                  "fixed": url_drifted, "error": secret_error}
        if secret or secret_error:
            result["secret_token_registered"] = bool(secret)
        return result
    except Exception as exc:  # delivery health must never crash the cron
        return {"checked": True, "url": expected, "previous": "", "fixed": False,
                "error": str(exc)}


def active_webhook_url(bot) -> str:
    """Return the currently registered webhook URL ('' when none). Best effort."""
    try:
        info = bot.get_webhook_info()
    except Exception as e:  # network / token problem: don't block the user
        print("webhook info check failed:", e)
        return ""
    return (getattr(info, "url", "") or "").strip()


def polling_conflict(bot, allow_remove: bool = False):
    """Polling needs the webhook removed; that kills production delivery.

    Returns ``(allowed, active_url)``:
    - no active webhook            -> (True, "")
    - active but ``allow_remove``  -> (True, url)
    - active and not allowed       -> (False, url)  # refuse & explain
    """
    url = active_webhook_url(bot)
    if not url:
        return True, ""
    return (True, url) if allow_remove else (False, url)
