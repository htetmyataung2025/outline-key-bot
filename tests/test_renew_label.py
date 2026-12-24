"""Owner 2026-12-24: renewals must be labelled as Renew (not a new
key purchase) in admin alerts and purchase history, on every channel.
"""

import bot_app.routes_app as ra
from bot_app.services.billing import update_user_balance
from bot_app.services.orders import (
    _annotate_purchase_types,
    get_purchase_history,
    purchase_label,
    purchase_type_fields,
    save_sale_transaction,
    save_user_purchase_record,
)

ADMIN_IDS = {"111000111", "222000222"}
KEY = "ss://Y2hhY2hhMjA6cHc@host.example:443#GST%20SANUD"


def test_purchase_type_fields_renew_vs_new():
    renew = purchase_type_fields(is_renewal=True)
    assert renew["is_renewal"] is True
    assert renew["renew"] is True
    assert renew["purchase_type"] == "renewal"
    assert renew["purchase_label"] == "♻️ Renew"

    new = purchase_type_fields(is_renewal=False)
    assert new["is_renewal"] is False
    assert new["purchase_type"] == "new"
    assert new["purchase_label"] == "🔑 Key"

    auto = purchase_type_fields(purchase_type="auto_renew")
    assert auto["is_renewal"] is True
    assert auto["purchase_label"] == "🔁 Auto Renew"


def test_old_records_same_key_second_is_renewal():
    """Pre-marker history: first record for a key = new, the later
    record carrying the same ss:// key = renewal."""
    records = [
        {"timestamp": "25/11/2026 (03:31 AM)", "order_id": "PD-OLD1",
         "plan_name": "Starter Plan", "price_str": "1,000 Ks",
         "vpn_key": KEY},
        {"timestamp": "24/12/2026 (03:31 AM)", "order_id": "PD-OLD2",
         "plan_name": "Starter Plan", "price_str": "1,000 Ks",
         "vpn_key": KEY},
        {"timestamp": "24/12/2026 (04:00 AM)", "order_id": "PD-OLD3",
         "plan_name": "Starter Plan", "price_str": "1,000 Ks",
         "vpn_key": "ss://b3RoZXI@host.example:443#Other"},
    ]
    _annotate_purchase_types(records)
    assert records[0]["purchase_type"] == "new"
    assert records[1]["purchase_type"] == "renewal"
    assert records[1]["is_renewal"] is True
    assert purchase_label(records[1]) == "♻️ Renew"
    assert records[2]["purchase_type"] == "new"


def test_purchase_history_carries_renew_label(isolated_state):
    save_sale_transaction("1", "8361673377", "starter", "Starter Plan",
                          1, 1000, order_id="PD-RENEW1", is_renewal=True)
    save_user_purchase_record(
        chat_id="8361673377", order_id="PD-RENEW1",
        plan_name="Starter Plan", disp_gb="25 GB", months_count=1,
        price_str="1,000 Ks", server_num="1", expire_date="24.01.2027",
        vpn_key=KEY, plan_code="starter", is_renewal=True)
    save_sale_transaction("1", "999", "starter", "Starter Plan",
                          1, 1000, order_id="PD-NEW001", is_renewal=False)
    save_user_purchase_record(
        chat_id="999", order_id="PD-NEW001", plan_name="Starter Plan",
        disp_gb="25 GB", months_count=1, price_str="1,000 Ks",
        server_num="1", expire_date="24.01.2027",
        vpn_key="ss://bmV3a2V5@host.example:443#New",
        plan_code="starter", is_renewal=False)

    items = {i["order_id"]: i for i in get_purchase_history()["items"]}
    assert items["PD-RENEW1"]["is_renewal"] is True
    assert items["PD-RENEW1"]["purchase_type"] == "renewal"
    assert items["PD-RENEW1"]["purchase_label"] == "♻️ Renew"
    assert items["PD-NEW001"]["is_renewal"] is False
    assert items["PD-NEW001"]["purchase_type"] == "new"
    assert items["PD-NEW001"]["purchase_label"] == "🔑 Key"


def test_app_renew_admin_alert_says_renew(client, isolated_state, mock_bot,
                                          monkeypatch):
    monkeypatch.setattr(ra, "get_enabled_servers", lambda: [
        {"id": "1", "name": "Server 1", "api_url": "https://sandbox.local/s1"}])
    uid = 8361673377
    update_user_balance(uid, 5000)
    monkeypatch.setattr(ra, "get_user_plan_keys",
                        lambda chat_id, server, code, plan: [{"id": "793"}])
    monkeypatch.setattr(
        ra, "renew_specific_key",
        lambda *a, **k: (KEY, "GST SANUD 24.01.2027", "24.01.2027"))

    resp = client.post(
        "/api/app/buy",
        headers={"Authorization": f"Bearer {ra._make_app_token(uid)}"},
        json={"plan_code": "starter", "server": "1",
              "renew_key_id": "793", "idempotency_key": "renew-label-1"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["is_renewal"] is True
    assert data["purchase_type"] == "renewal"
    assert data["purchase_label"] == "♻️ Renew"

    alerts = [t for chat_id, t in mock_bot.calls["send_message"]
              if str(chat_id) in ADMIN_IDS]
    assert len(alerts) == 2
    for text in alerts:
        assert "♻️ H&E VPN App မှ Renew ဝယ်ယူမှု" in text
        assert "♻️ Renew" in text
        assert "ကီးအသစ်ဝယ်ယူမှု" not in text


def test_old_stored_new_key_label_renamed():
    """Records written before the 2026-12-24 rename stored the old
    label; display must show the new one."""
    assert purchase_label({"purchase_type": "new",
                           "purchase_label": "🆕 Key အသစ်"}) == "🔑 Key"
    assert purchase_label({"purchase_label": "🆕 Key အသစ်"}) == "🔑 Key"
    assert purchase_label({"purchase_label": "🔑 New Key"}) == "🔑 Key"
    records = [{"timestamp": "24/12/2026 (03:31 AM)", "order_id": "PD-OLD9",
                "plan_name": "Starter Plan", "price_str": "1,000 Ks",
                "vpn_key": KEY, "purchase_type": "new",
                "purchase_label": "🆕 Key အသစ်"}]
    _annotate_purchase_types(records)
    assert records[0]["purchase_label"] == "🔑 Key"
