"""Shared singletons: Flask app + TeleBot instance."""

import requests
import telebot
from flask import Flask

from bot_app.config import TELEGRAM_TOKEN

flask_app = Flask(__name__)
# Flask's JSON provider sorts keys by default; every jsonify() on the
# hot poll paths paid that sort for zero benefit (clients parse JSON,
# key order is not part of any contract). 2026-12-27 CPU audit.
flask_app.json.sort_keys = False

# Security headers on every Flask response (API/webhook/icons). Static
# dashboard/mini-app files get the same set from vercel.json "headers".
# No X-Frame-Options: the Mini App must load inside Telegram's iframe,
# so framing is controlled by CSP frame-ancestors (Telegram only).
_SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline' https://telegram.org; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' data: https://fonts.gstatic.com; img-src 'self' data: blob: https:; connect-src 'self' https:; media-src 'self' data: blob:; worker-src 'self' blob:; frame-ancestors 'self' https://web.telegram.org https://*.telegram.org; base-uri 'self'; form-action 'self'; object-src 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


@flask_app.after_request
def _security_headers(response):
    for name, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    return response

bot = telebot.TeleBot(TELEGRAM_TOKEN, threaded=False)
requests.packages.urllib3.disable_warnings()
