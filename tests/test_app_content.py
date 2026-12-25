"""GET /api/app/content — owner-editable About/Guide/Announcement/Maintenance.

Blank fields fall back to the app's built-in texts (never empty),
stored Control Center edits win, HTML is stripped, and there are no
promo fields by design.
"""
from unittest.mock import patch

import bot_app.routes_app as routes_app
from bot_app.services.app_content import normalize_app_content
from bot_app.services import settings as settings_service


def _client():
    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(routes_app.app_bp)
    return app.test_client()


def _get(settings):
    with patch("bot_app.services.settings.get_system_settings",
               return_value=settings):
        return _client().get("/api/app/content")


def test_content_defaults_never_empty():
    r = _get({})
    assert r.status_code == 200
    body = r.get_json()
    assert body["about"]["title_my"] == "H&E VPN အကြောင်း"
    assert "ထိုင်း" in body["about"]["features"][1]["text_my"]
    assert len(body["guide"]["steps"]) == 8
    assert body["guide"]["title_en"] == "How to Use"
    assert body["announcement"]["enabled"] is False
    assert body["maintenance"]["enabled"] is False
    assert body["maintenance"]["message_my"]
    assert body["maintenance"]["message_en"]
    assert "s-maxage=60" in r.headers["Cache-Control"]
    assert "promo" not in str(body).lower()


def test_content_stored_edits_win_blank_falls_back():
    r = _get({
        "app_content": {
            "about": {"body_my": "စာသားအသစ်", "body_en": "  "},
            "announcement": {"enabled": True, "title_my": "သတင်း",
                             "body_my": "အကြောင်းအရာ"},
        },
        "maintenance_mode": True,
        "maintenance_message": "ပြင်နေပါတယ်",
    })
    body = r.get_json()
    assert body["about"]["body_my"] == "စာသားအသစ်"
    assert body["about"]["body_en"].startswith("Fast, lightweight")
    assert body["announcement"]["enabled"] is True
    assert body["announcement"]["id"].startswith("ann-")
    assert body["maintenance"] == {
        "enabled": True,
        "message_my": "ပြင်နေပါတယ်",
        "message_en": "🔧 Maintenance in progress — buying will be back shortly.",
    }


def test_content_sanitises_html_caps_and_unknown_keys():
    out = normalize_app_content({
        "about": {"title_my": "<b>Hi</b>" + "x" * 500},
        "announcement": {"enabled": True, "title_my": "<script>alert(1)</script>News",
                         "promo_code": "HEFREE", "price": 0},
        "guide": {"steps": [{"title_my": "အဆင့်", "body_my": "စာ"}]},
    })
    assert "<" not in out["about"]["title_my"]
    assert len(out["about"]["title_my"]) <= 120
    assert "<script>" not in out["announcement"]["title_my"]
    assert "promo_code" not in out["announcement"]
    assert "price" not in out["announcement"]
    # One-language step mirrors into the other language.
    assert out["guide"]["steps"][0]["title_en"] == "အဆင့်"


def test_content_maintenance_fail_closed_on_settings_error():
    r = _get({"_settings_error": True, "_settings_stale": False,
              "maintenance_mode": False})
    assert r.get_json()["maintenance"]["enabled"] is True


def test_settings_save_preserves_app_content_on_partial_update():
    settings_service.invalidate_settings_cache(reset_fallback=True)
    try:
        saved = settings_service.save_system_settings({
            "app_content": {"announcement": {"enabled": True,
                                             "title_my": "သတင်း"}},
            "maintenance_mode": True,
            "maintenance_message": "ပြင်နေပါတယ်",
        })
        assert saved["app_content"]["announcement"]["title_my"] == "သတင်း"
        # Insights maintenance toggle sends only maintenance_mode.
        saved2 = settings_service.save_system_settings(
            {"maintenance_mode": False})
        assert saved2["maintenance_mode"] is False
        assert saved2["maintenance_message"] == "ပြင်နေပါတယ်"
        assert saved2["app_content"]["announcement"]["enabled"] is True
        assert saved2["app_content"]["about"]["title_en"] == "About H&E VPN"
    finally:
        settings_service.invalidate_settings_cache(reset_fallback=True)
