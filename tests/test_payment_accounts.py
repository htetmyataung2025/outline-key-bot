"""Bot Update #56 (prepared): GET /api/app/payment-accounts."""
from unittest.mock import patch

import bot_app.config as config


def _settings(**kw):
    base = {"payment_accounts": [], "payment_phones": []}
    base.update(kw)
    return patch("bot_app.services.settings.get_system_settings",
                 return_value=base)


def test_hardcoded_fallback():
    with _settings():
        out = config.payment_accounts()
    assert [a["provider"] for a in out] == [
        "kbz_pay", "wave_pay", "aya_pay", "uab_pay", "cb_pay"]
    assert all(a["phone"] == "09699970092" for a in out)
    assert all(a["account_name"] == "Htet Myat Aung" for a in out)


def test_payment_phones_propagates():
    with _settings(payment_phones=["09111111111", "09222222222"]):
        out = config.payment_accounts()
    assert all(a["phone"] == "09111111111" for a in out)


def test_per_provider_override_and_fill():
    with _settings(payment_phones=["09111111111"], payment_accounts=[
            {"provider": "kbz_pay", "account_name": "New Name",
             "phone": "09333333333"},
            {"provider": "bogus", "phone": "09x"},
            {"provider": "wave_pay", "phone": ""}]):
        out = {a["provider"]: a for a in config.payment_accounts()}
    assert out["kbz_pay"]["phone"] == "09333333333"
    assert out["kbz_pay"]["account_name"] == "New Name"
    assert out["wave_pay"]["phone"] == "09111111111"  # empty override ignored
    assert len(out) == 5


def test_malformed_settings_never_empty():
    with _settings(payment_accounts="junk", payment_phones="junk"):
        out = config.payment_accounts()
    assert len(out) == 5 and all(a["phone"] for a in out)


def test_endpoint_public():
    from flask import Flask
    from bot_app.routes_app import app_bp
    app = Flask(__name__)
    app.register_blueprint(app_bp)
    with _settings(payment_phones=["09111111111"]):
        r = app.test_client().get("/api/app/payment-accounts")
    assert r.status_code == 200
    accounts = r.get_json()["accounts"]
    assert len(accounts) == 5
    assert accounts[0] == {"provider": "kbz_pay", "name": "KBZ Pay",
                           "account_name": "Htet Myat Aung",
                           "phone": "09111111111"}
