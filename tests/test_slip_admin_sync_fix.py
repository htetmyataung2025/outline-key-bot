import logging

from bot_app.services import slips
from bot_app.services.slips import load_all_slips, record_slip, retire_admin_alerts, review_slip

CUST = 777001


def test_caption_and_text_failure_removes_markup_and_logs(isolated_state, monkeypatch, caplog):
    record_slip(slip_id="TP-SYNCFAIL", chat_id=CUST, amount=5000,
                admin_messages=[{"chat_id": 111, "message_id": 42}],
                admin_caption="Top-Up")
    calls = []
    monkeypatch.setattr(slips.bot, "edit_message_caption",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("caption boom")))
    monkeypatch.setattr(slips.bot, "edit_message_text",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError("text boom")))
    monkeypatch.setattr(slips.bot, "edit_message_reply_markup",
                        lambda **kw: calls.append(kw))
    with caplog.at_level(logging.WARNING, logger="bot_app.services.slips"):
        assert review_slip("TP-SYNCFAIL", "APPROVE")["success"] is True
    assert calls == [{"chat_id": 111, "message_id": 42, "reply_markup": None}]
    assert "TP-SYNCFAIL" in caplog.text and "caption boom" in caplog.text


def test_same_id_resubmission_merges_admin_alerts(isolated_state):
    record_slip(slip_id="TP-MERGE", chat_id=CUST, amount=5000,
                admin_messages=[{"chat_id": 111, "message_id": 1}],
                admin_caption="first")
    record_slip(slip_id="TP-MERGE", chat_id=CUST, amount=5000,
                admin_messages=[{"chat_id": 111, "message_id": 2}],
                admin_caption="second")
    assert [m["message_id"] for m in load_all_slips()["TP-MERGE"]["admin_messages"]] == [1, 2]


def test_retire_orphan_alert_removes_buttons(monkeypatch):
    edits = []
    monkeypatch.setattr(slips.bot, "edit_message_caption",
                        lambda **kw: edits.append(kw))
    retire_admin_alerts([{"chat_id": 111, "message_id": 9}], "Top-Up",
                        "DUPLICATE", slip_id="TP-DUP")
    assert edits[0]["reply_markup"] is None
    assert "DUPLICATE" in edits[0]["caption"]
