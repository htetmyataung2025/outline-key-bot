"""Bot Update #50: Ultimate all-server in Bot + renew button labels."""
from bot_app.handlers import shop
from bot_app.services import outline

GB = 1000 ** 3


def test_renew_label_server_expiry_remaining_no_name(monkeypatch):
    monkeypatch.setattr(shop, "get_server_label", lambda sid: "JP 🇯🇵")
    uk = {"server": "3", "expire_date": "05.01.2027", "remaining_gb": 22.0,
          "name": "Htet Myat Aung (8208061144) 05.01.2027"}
    label = shop._renew_button_label(2, uk)
    assert label == "♻️ #2 JP 🇯🇵 · ကုန် 05.01.2027 · ကျန် 22 GB"
    assert "Htet" not in label and "8208061144" not in label


def test_renew_label_fraction_and_unknown(monkeypatch):
    monkeypatch.setattr(shop, "get_server_label", lambda sid: "SG-2 🇸🇬")
    uk = {"server": "2", "expire_date": "03.01.2027", "remaining_gb": 18.44}
    assert shop._renew_button_label(1, uk).endswith("ကျန် 18.4 GB")
    uk2 = {"server": "2", "expire_date": "03.01.2027", "remaining_gb": None}
    assert "GB" not in shop._renew_button_label(1, uk2)


def test_plan_keys_remaining_gb(monkeypatch):
    from datetime import timedelta
    from bot_app.timeutil import myanmar_now
    exp = (myanmar_now() + timedelta(days=10)).strftime("%d.%m.%Y")
    keys = [{"id": "k1", "name": f"User (123) {exp}",
             "accessUrl": "ss://x", "dataLimit": {"bytes": 25 * GB}}]

    class R:
        status_code = 200
        def __init__(self, p): self._p = p
        def json(self): return self._p

    def fake_get(url, **kw):
        if url.endswith("/access-keys"):
            return R({"accessKeys": keys})
        return R({"bytesTransferredByUserId": {"k1": 3 * GB}})

    monkeypatch.setattr(outline, "resolve_server_api_url",
                        lambda sid: "https://jp.example.com/api")
    monkeypatch.setattr(outline.requests, "get", fake_get)
    monkeypatch.setattr(outline, "_plan_name_for_key",
                        lambda cid, url: "Starter Plan")
    monkeypatch.setattr(
        outline, "get_usage_by_server",
        lambda ids=None, force=False: {"3": {"k1": 3 * GB}})
    from bot_app.config import PLANS
    out = outline.get_user_plan_keys(123, "3", "starter", PLANS["starter"])
    assert len(out) == 1
    assert out[0]["expire_date"] == exp
    assert out[0]["remaining_gb"] == 22.0
