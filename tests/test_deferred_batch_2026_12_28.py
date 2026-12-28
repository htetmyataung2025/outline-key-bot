"""Deferred audit batch (2026-12-28): Sheets completeness, KV purge,
slip velocity race lock, App/Mini confirm-price guard, cron partial."""

import time

from bot_app.services import sheets_backup
from bot_app.storage import kv


# --- Sheets: new tabs + secret redaction ---------------------------------

def test_settings_rows_redact_secrets(monkeypatch):
    monkeypatch.setattr(
        "bot_app.services.settings.get_system_settings",
        lambda: {
            "servers": [{"id": 1, "name": "SG", "api_url": "https://x/secret"}],
            "ocr_api_key": "OCRSECRET",
            "maintenance_mode": True,
            "_settings_error": True,
        })
    rows = sheets_backup._settings_rows()
    text = " ".join(str(c) for r in rows for c in r)
    assert "https://x/secret" not in text
    assert "OCRSECRET" not in text
    assert "_settings_error" not in text
    assert "maintenance_mode" in text


def test_redeem_auto_renew_promo_support_rows(monkeypatch):
    monkeypatch.setattr("bot_app.services.orders.load_redeem_codes",
                        lambda: {"ABC": {"type": "wallet", "amount": 5000,
                                         "remaining": 3000, "mode": "shared",
                                         "validity_days": 7,
                                         "claimed_users": ["111"]}})
    monkeypatch.setattr("bot_app.services.billing.load_claimed_redeem_users",
                        lambda: ["222"])
    rows = sheets_backup._redeem_rows()
    assert rows[1][0] == "ABC" and rows[1][3] == 3000
    assert rows[2][0] == "__global_claimed_redeemers__"

    monkeypatch.setattr(
        "bot_app.services.lifecycle.load_auto_renew",
        lambda: {"111": {"1:9": {"server": "1", "key_id": "9",
                                 "plan_code": "basic", "enabled": True,
                                 "expire_date": "01.02.2027"}}})
    rows = sheets_backup._auto_renew_rows()
    assert rows[1][0] == "111" and rows[1][5] == "Yes"

    monkeypatch.setattr("bot_app.services.promo._load_claims",
                        lambda: {"111": {"ts": 1, "key_name": "K",
                                         "expire_date": "02.01.2027"}})
    assert sheets_backup._promo_rows()[1][2] == "K"

    monkeypatch.setattr("bot_app.services.support_chat._load_index",
                        lambda: {"111": {"name": "Aung", "escalated": True}})
    monkeypatch.setattr(
        "bot_app.services.support_chat.load_thread",
        lambda cid: [{"ts": 5, "from": "user", "text": "hello"}])
    rows = sheets_backup._support_rows()
    assert rows[1][1] == "Aung" and rows[1][6] == "hello"


def test_one_failing_tab_does_not_lose_backup(monkeypatch):
    monkeypatch.setenv("GOOGLE_SHEETS_BACKUP_ID", "sheet-1")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON",
                       '{"client_email": "a@b.c"}')
    monkeypatch.setattr(sheets_backup, "_users_rows",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    for name in ("_purchases_rows", "_topups_rows", "_keys_rows",
                 "_plans_rows", "_servers_rows", "_settings_rows",
                 "_redeem_rows", "_auto_renew_rows", "_promo_rows",
                 "_support_rows"):
        monkeypatch.setattr(sheets_backup, name, lambda: [["H"], ["x"]])

    class Fake:
        def __init__(self):
            self.writes = {}

        def ensure_tabs(self, titles):
            pass

        def write_tab(self, title, rows):
            self.writes[title] = rows

    client = Fake()
    result = sheets_backup.run_backup(client=client)
    assert result["ok"] is True
    assert client.writes["Users"][0] == ["BACKUP ERROR"]
    assert client.writes["Keys"] == [["H"], ["x"]]


# --- KV purge --------------------------------------------------------------

def test_purge_expired_rows(monkeypatch):
    calls = []

    class Resp:
        status_code = 200
        headers = {"Content-Range": "*/7"}

    class Sess:
        def delete(self, url, headers=None, params=None, timeout=None):
            calls.append(params)
            return Resp()

    monkeypatch.setattr(kv, "get_session", lambda: Sess())
    monkeypatch.setattr(kv, "kv_configured", lambda: True)
    monkeypatch.setattr(kv, "_is_sb_available", lambda: True)
    result = kv.purge_expired_rows()
    assert result == {"expired_rows": 7, "idem_rows": 28}
    assert calls[0].keys() == {"expires_at"}
    assert all("value->>_idem_expires_at" in c for c in calls[1:])
    assert [c["key"] for c in calls[1:]] == [
        "like.app_buy:*", "like.app_topup:*", "like.app_redeem:*",
        "like.miniapp_buy:*"]


def test_purge_unconfigured_is_noop(monkeypatch):
    monkeypatch.setattr(kv, "kv_configured", lambda: False)
    assert kv.purge_expired_rows() == {"expired_rows": 0, "idem_rows": 0}


# --- Slip velocity race ----------------------------------------------------

def test_fast_path_lock_busy_stays_pending(monkeypatch):
    from bot_app.services import slips

    slip = {"status": "PENDING", "chat_id": "111"}
    monkeypatch.setattr(slips, "get_slip_by_id", lambda sid: slip)
    monkeypatch.setattr(slips, "fast_path_eligible", lambda s: True)
    monkeypatch.setattr(
        "bot_app.services.support_chat.owner_present_strict", lambda: False)
    monkeypatch.setattr(slips, "redis_set_nx", lambda *a, **k: False)
    monkeypatch.setattr(slips.time, "sleep", lambda s: None)
    # Deadline already passed after first check via patched time? The
    # loop waits 5 s of real time.time; shrink by patching time.time.
    real = time.time
    ticks = iter([real(), real() + 10, real() + 10])
    monkeypatch.setattr(slips.time, "time", lambda: next(ticks, real() + 10))
    assert slips.try_fast_path_approve("s1") is None


def test_fast_path_runs_under_lock_and_releases(monkeypatch):
    from bot_app.services import slips

    slip = {"status": "PENDING", "chat_id": "111"}
    released = []
    monkeypatch.setattr(slips, "get_slip_by_id", lambda sid: slip)
    monkeypatch.setattr(slips, "fast_path_eligible", lambda s: True)
    monkeypatch.setattr(
        "bot_app.services.support_chat.owner_present_strict", lambda: False)
    monkeypatch.setattr(slips, "redis_set_nx", lambda *a, **k: True)
    monkeypatch.setattr(slips, "redis_delete",
                        lambda k: released.append(k))
    monkeypatch.setattr(slips, "_fast_path_approve_locked",
                        lambda sid: {"success": True})
    assert slips.try_fast_path_approve("s1") == {"success": True}
    assert released == ["slip_fastpath_lock:111"]
