"""Double-reply guard (2026-12-28): hook + backup both answering the
same customer message must produce exactly one agent reply."""
from types import SimpleNamespace

import pytest

from bot_app.services import support_chat as sc

CUSTOMER = 555000222


@pytest.fixture()
def store(monkeypatch):
    data = {}
    monkeypatch.setattr(sc, "redis_get", lambda key: data.get(key))
    monkeypatch.setattr(sc, "redis_set",
                        lambda key, value: data.__setitem__(key, value))
    monkeypatch.setattr(sc, "redis_delete",
                        lambda key: data.pop(key, None))
    sent = []
    bot = SimpleNamespace(
        send_message=lambda cid, text, **kw: sent.append((cid, text)))
    monkeypatch.setattr(sc, "bot", bot)
    return SimpleNamespace(data=data, sent=sent)


def test_second_agent_reply_to_same_message_rejected(store):
    sc.customer_say(CUSTOMER, "Aung", "version ဘယ်လောက်လဲ")
    ts = sc.load_thread(CUSTOMER)[-1]["ts"]
    status, _ = sc.agent_reply(CUSTOMER, "v0.8.2 ပါ ခင်ဗျာ",
                               reply_to_ts=ts)
    assert status == "ok"
    # Backup cron composing the same answer a minute later.
    status, last = sc.agent_reply(CUSTOMER, "v0.8.2 ပါ ခင်ဗျာ",
                                  reply_to_ts=ts)
    assert status == "already_answered"
    assert [m["from"] for m in sc.load_thread(CUSTOMER)] == ["user", "Muse"]
    # Only one oversight copy reached admins per admin id set.
    notes = [t for _, t in store.sent if "H&E Agent ဖြေပြီး" in t]
    assert len(notes) == len({cid for cid, t in store.sent
                              if "H&E Agent ဖြေပြီး" in t})


def test_reply_without_reply_to_ts_still_guarded(store):
    sc.customer_say(CUSTOMER, "Aung", "hello")
    assert sc.agent_reply(CUSTOMER, "မင်္ဂလာပါ")[0] == "ok"
    assert sc.agent_reply(CUSTOMER, "မင်္ဂလာပါ")[0] == "already_answered"
    assert len(sc.load_thread(CUSTOMER)) == 2


def test_new_customer_message_allows_new_reply(store):
    sc.customer_say(CUSTOMER, "Aung", "hello")
    assert sc.agent_reply(CUSTOMER, "မင်္ဂလာပါ")[0] == "ok"
    sc.customer_say(CUSTOMER, "Aung", "ကျေးဇူးပါ")
    assert sc.agent_reply(CUSTOMER, "ရပါတယ် ခင်ဗျာ")[0] == "ok"
    assert [m["from"] for m in sc.load_thread(CUSTOMER)] == [
        "user", "Muse", "user", "Muse"]


def test_stale_reply_to_older_message_rejected_after_new_user_msg(store):
    sc.customer_say(CUSTOMER, "Aung", "ပထမ မေးခွန်း")
    mid = sc.load_thread(CUSTOMER)[-1]["mid"]
    assert sc.agent_reply(CUSTOMER, "အဖြေ", reply_to_id=mid)[0] == "ok"
    sc.customer_say(CUSTOMER, "Aung", "ဒုတိယ မေးခွန်း")
    # Slow second agent still answering the FIRST question.
    status, _ = sc.agent_reply(CUSTOMER, "အဖြေ ထပ်", reply_to_id=mid)
    assert status == "already_answered"
    # Answering the new question works (same-second ts, distinct mid).
    mid2 = sc.load_thread(CUSTOMER)[-1]["mid"]
    assert mid2 != mid
    assert sc.agent_reply(CUSTOMER, "အဖြေ ၂", reply_to_id=mid2)[0] == "ok"


def test_agent_reply_empty_thread_rejected(store):
    assert sc.agent_reply(CUSTOMER, "hello")[0] == "already_answered"
    assert sc.load_thread(CUSTOMER) == []


def test_escalate_twice_alerts_once(store):
    sc.customer_say(CUSTOMER, "Aung", "refund")
    sc.escalate(CUSTOMER, "refund တောင်းဆို")
    sc.escalate(CUSTOMER, "refund တောင်းဆို")
    alerts = [t for _, t in store.sent if "Support Escalation" in t]
    assert len(alerts) == len({cid for cid, t in store.sent
                               if "Support Escalation" in t})


def test_reply_endpoint_409_already_answered(client, store, monkeypatch):
    monkeypatch.setenv("SUPPORT_AGENT_SECRET", "test-secret")
    good = {"X-Support-Agent-Secret": "test-secret"}
    sc.customer_say(CUSTOMER, "Aung", "hello")
    ts = sc.load_thread(CUSTOMER)[-1]["ts"]
    body = {"chat_id": CUSTOMER, "text": "မင်္ဂလာပါ", "reply_to_ts": ts}
    assert client.post("/api/app/support/agent/reply", headers=good,
                       json=body).status_code == 200
    resp = client.post("/api/app/support/agent/reply", headers=good,
                       json=body)
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "already_answered"
