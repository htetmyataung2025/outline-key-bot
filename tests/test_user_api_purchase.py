"""Tests for Customer TMA 1-Click Purchase endpoint (POST /api/user/purchase)."""

import re

import pytest

import bot_app.routes_user as ru
from bot_app.services.billing import get_user_balance, update_user_balance
from bot_app.services.orders import get_user_combined_purchase_records


@pytest.fixture(autouse=True)
def _configured_servers(monkeypatch):
    """M6 (audit fix): buys now require the server to be configured.

    The test env sets no OUTLINE_API_URL_*, so get_configured_servers()
    would return [] and every buy would 400 — stub the production
    server list (1-4) here.
    """
    monkeypatch.setattr(ru, "get_configured_servers", lambda: [
        {"id": "1", "name": "Server 1 (SG-1)", "api_url": "https://sandbox.local/s1"},
        {"id": "2", "name": "Server 2 (SG-2)", "api_url": "https://sandbox.local/s2"},
        {"id": "3", "name": "Server 3 (JP)", "api_url": "https://sandbox.local/s3"},
        {"id": "4", "name": "Server 4 (US)", "api_url": "https://sandbox.local/s4"},
    ])


def test_user_api_purchase_insufficient_balance(client, make_telegram_init_data, isolated_state):
    user_id = 12345001
    init_data = make_telegram_init_data(user_id=user_id)

    # User balance is 0, trying to buy Basic (2,000 Ks)
    resp = client.post(
        "/api/user/purchase",
        headers={"X-Telegram-Init-Data": init_data},
        json={"plan_code": "basic", "server_id": "1"}
    )
    assert resp.status_code == 400
    data = resp.get_json()
    assert data["success"] is False
    assert data["error"] == "insufficient_balance"


def test_user_api_purchase_invalid_plan(client, make_telegram_init_data, isolated_state):
    user_id = 12345002
    init_data = make_telegram_init_data(user_id=user_id)
    update_user_balance(user_id, 10000)

    resp = client.post(
        "/api/user/purchase",
        headers={"X-Telegram-Init-Data": init_data},
        json={"plan_code": "non_existent_plan_xyz", "server_id": "1"}
    )
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "Invalid plan selected"


def test_user_api_purchase_success(client, make_telegram_init_data, isolated_state, monkeypatch):
    user_id = 12345003
    init_data = make_telegram_init_data(user_id=user_id, username="happy_customer")
    update_user_balance(user_id, 5000)

    # Mock Outline key creation
    def fake_create_key(*args, **kwargs):
        return ("ss://Y2hhY2hhMjA6bW9ja0tleUAxMjcuMC4wLjE6MTA4OQ==#User (12345003) 25.11.2026",
                "User (12345003) 25.11.2026",
                "25.11.2026")

    import bot_app.routes_user as ru
    monkeypatch.setattr(ru, "create_outline_key", fake_create_key)

    # Buy Starter Plan (1,000 Ks)
    resp = client.post(
        "/api/user/purchase",
        headers={"X-Telegram-Init-Data": init_data},
        json={"plan_code": "starter", "server_id": "1"}
    )
    assert resp.status_code == 200
    data = resp.get_json()

    assert data["success"] is True
    assert re.fullmatch(r"PD-[A-Z0-9]{6}", data["order_id"])
    assert data["vpn_key"].startswith("ss://")
    assert data["new_balance"] == 4000  # 5000 - 1000 = 4000
    assert data["remaining_balance"] == 4000
    assert data["key_details"] is not None
    assert data["key_details"]["id"] == data["order_id"]
    assert data["key_details"]["plan"] == "Starter"

    # Verify wallet in service
    assert get_user_balance(user_id) == 4000

    # Verify purchase record was saved
    records = get_user_combined_purchase_records(user_id)
    assert len(records) == 1
    assert records[0]["order_id"] == data["order_id"]


def test_user_api_purchase_manual_plan(client, make_telegram_init_data, isolated_state, mock_bot):
    """Admin-configured manual 5-Device Custom Plan requires admin delivery."""
    from bot_app.config import default_plans
    from bot_app.services.settings import invalidate_settings_cache, save_system_settings

    user_id = 12345005
    init_data = make_telegram_init_data(user_id=user_id, username="custom_customer")
    update_user_balance(user_id, 25000)

    invalidate_settings_cache(reset_fallback=True)
    save_system_settings(
        {
            "plans": {
                **default_plans(),
                "custom_1m": {
                    "name": "၁ လ စိတ်ကြိုက်သုံး (5 Device)",
                    "price": 20000,
                    "months": 1,
                    "bytes": None,
                    "data": "Unlimited Data",
                    "manual": True,
                },
            }
        },
        updated_by="Admin",
    )
    try:
        resp = client.post(
            "/api/user/purchase",
            headers={"X-Telegram-Init-Data": init_data},
            json={"plan_code": "custom_1m", "server_id": "1"}
        )
        assert resp.status_code == 200
        data = resp.get_json()

        assert data["success"] is True
        assert data["manual"] is True
        assert data["vpn_key"] == ""
        assert data["key_details"] is None
        assert data["remaining_balance"] == 5000  # 25000 - 20000 = 5000
        assert "စိတ်ကြိုက်သုံး 5 Device Plan" in data["message"]

        # Verify purchase record saved
        records = get_user_combined_purchase_records(user_id)
        assert len(records) == 1
        assert records[0]["order_id"] == data["order_id"]
        assert records[0]["vpn_key"] == "N/A"

        # Verify admin alert was sent
        admin_calls = [msg for chat_id, msg in mock_bot.calls["send_message"] if "5 Device Plan" in msg]
        assert len(admin_calls) >= 1
    finally:
        invalidate_settings_cache(reset_fallback=True)


def test_user_api_purchase_with_redeem_bonus_forces_server_1(client, make_telegram_init_data, isolated_state, monkeypatch):
    """If user has bonus balance, server must be forced to Server 1."""
    from bot_app.services.billing import add_expiring_bonus_to_wallet
    user_id = 12345006
    init_data = make_telegram_init_data(user_id=user_id, username="bonus_user")
    add_expiring_bonus_to_wallet(user_id, 2000, 3)

    captured_server = []

    def fake_create_key(server_num, *args, **kwargs):
        captured_server.append(str(server_num))
        return ("ss://mockServer1Key#Bonus", "BonusKey", "25.11.2026")

    import bot_app.routes_user as ru
    monkeypatch.setattr(ru, "create_outline_key", fake_create_key)

    # User attempts to request server_id="2"
    resp = client.post(
        "/api/user/purchase",
        headers={"X-Telegram-Init-Data": init_data},
        json={"plan_code": "starter", "server_id": "2"}
    )
    assert resp.status_code == 200
    assert captured_server == ["1"]  # Forced to server 1!


def test_user_api_purchase_server_failure_refunds_balance(client, make_telegram_init_data, isolated_state, monkeypatch):
    user_id = 12345004
    init_data = make_telegram_init_data(user_id=user_id)
    update_user_balance(user_id, 5000)

    # Mock Outline key creation failure
    def fake_failing_key(*args, **kwargs):
        return (None, None, None)

    import bot_app.routes_user as ru
    monkeypatch.setattr(ru, "create_outline_key", fake_failing_key)

    resp = client.post(
        "/api/user/purchase",
        headers={"X-Telegram-Init-Data": init_data},
        json={"plan_code": "basic", "server_id": "1"}
    )
    assert resp.status_code == 502
    data = resp.get_json()
    assert data["success"] is False
    assert data["error"] == "server_unavailable"

    # Crucial assertion: Balance was refunded back to 5000!
    assert get_user_balance(user_id) == 5000


def test_user_api_purchase_honors_plan_months_from_admin_settings(client, make_telegram_init_data, isolated_state, mock_bot, monkeypatch):
    """Purchases must use the plan's configured months from Admin Settings rather than assuming 1 month."""
    from bot_app.config import default_plans
    from bot_app.services.settings import invalidate_settings_cache, save_system_settings
    import bot_app.routes_user as ru

    user_id = 12345009
    init_data = make_telegram_init_data(user_id=user_id, username="multi_month_buyer")
    update_user_balance(user_id, 20000)

    captured_months = []

    def fake_create_key(server_num, user_name, plan_info=None, target_chat_id=None, months_count=1, **kwargs):
        captured_months.append(months_count)
        return ("ss://mock3MonthKey#3M", "3MKey", "25.02.2027")

    monkeypatch.setattr(ru, "create_outline_key", fake_create_key)
    invalidate_settings_cache(reset_fallback=True)
    save_system_settings(
        {
            "plans": {
                **default_plans(),
                "vip_3m": {
                    "name": "VIP 3 Months",
                    "price": 12000,
                    "months": 3,
                    "bytes": 150 * (1000**3),
                    "data": "150 GB",
                },
            }
        },
        updated_by="Admin",
    )
    try:
        resp = client.post(
            "/api/user/purchase",
            headers={"X-Telegram-Init-Data": init_data},
            json={"plan_code": "vip_3m", "server_id": "1"},
        )
        assert resp.status_code == 200
        assert captured_months == [3]
        admin_calls = [msg for _, msg in mock_bot.calls["send_message"] if "3 လစာ" in msg]
        assert len(admin_calls) >= 1
    finally:
        invalidate_settings_cache(reset_fallback=True)


def test_user_api_purchase_admin_unlimited_never_charged(client, make_telegram_init_data, isolated_state, monkeypatch):
    """Admins buy with a 0 Ks wallet: no insufficient-balance block and the
    wallet is never deducted (truly unlimited, like the Mini App display)."""
    admin_id = 111000111  # in ADMIN_CHAT_IDS (see tests/conftest.py)
    init_data = make_telegram_init_data(user_id=admin_id, username="boss_admin")
    # NOTE: get_user_balance() returns the 999999999 admin sentinel, so the
    # stored wallet must be checked through the breakdown instead.
    from bot_app.services.billing import get_user_balance_breakdown
    assert get_user_balance_breakdown(admin_id)[2] == 0

    def fake_create_key(*args, **kwargs):
        return ("ss://Y2hhY2hhMjA6bW9ja0tleUAxMjcuMC4wLjE6MTA4OQ==#Admin (111000111) 25.11.2026",
                "Admin (111000111) 25.11.2026",
                "25.11.2026")

    import bot_app.routes_user as ru
    monkeypatch.setattr(ru, "create_outline_key", fake_create_key)

    # Pro Plan costs 7,000 Ks — far above the admin's 0 Ks balance.
    resp = client.post(
        "/api/user/purchase",
        headers={"X-Telegram-Init-Data": init_data},
        json={"plan_code": "pro", "server_id": "1"}
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["success"] is True
    assert data["vpn_key"].startswith("ss://")

    # Wallet untouched: still exactly 0, never driven negative.
    assert get_user_balance_breakdown(admin_id)[2] == 0
    assert data["new_balance"] == 0
    assert data["remaining_balance"] == 0

    # The purchase is still recorded like any other.
    records = get_user_combined_purchase_records(admin_id)
    assert len(records) == 1
    assert records[0]["order_id"] == data["order_id"]
