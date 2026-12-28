import json
import pathlib


def test_security_headers_on_api(registered_app):
    client = registered_app.flask_app.test_client()
    r = client.get("/api/app/plans")
    assert r.status_code == 200
    csp = r.headers["Content-Security-Policy"]
    assert "frame-ancestors 'self' https://web.telegram.org" in csp
    assert "https://telegram.org" in csp
    assert "object-src 'none'" in csp
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    # Mini App loads inside Telegram iframe: no DENY/SAMEORIGIN XFO.
    assert "X-Frame-Options" not in r.headers


def test_plans_and_payment_short_cache(registered_app):
    client = registered_app.flask_app.test_client()
    for path in ("/api/app/plans", "/api/app/payment-accounts"):
        r = client.get(path)
        assert r.status_code == 200
        cc = r.headers["Cache-Control"]
        assert "public" in cc and "s-maxage=60" in cc


def test_vercel_is_rewrite_proxy_only():
    # Backend lives on Spaceship; Vercel must never run bot code again
    # (a Vercel-run cron re-registered the webhook to vercel.app and
    # deafened the bot, 2026-12-28). Rewrite-only, no functions/crons.
    v = json.loads(pathlib.Path("vercel.json").read_text())
    assert "functions" not in v and "crons" not in v
    assert "buildCommand" not in v
    assert v["rewrites"] == [
        {"source": "/(.*)", "destination": "https://he.vpn.hma.qzz.io/$1"}]
