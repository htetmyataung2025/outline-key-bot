"""Webhook secret_token + Vercel cron secret (two-stage rollout).

Stage 1: TELEGRAM_WEBHOOK_SECRET set -> ensure_webhook registers it with
Telegram; observe only — missing AND mismatched headers are accepted
(rejecting a mismatch took the bot deaf live 2026-12-22).
Stage 2: TELEGRAM_WEBHOOK_SECRET_ENFORCE=1 -> missing/mismatched is 403.
CRON_SECRET set -> cron needs Authorization: Bearer on top of the
spoofable cron user-agent; unset keeps the legacy behaviour.
"""

import pytest

from bot_app.helpers.webhook_guard import ensure_webhook

PROD = "https://outline-key-bot.vercel.app/webhook"
ROOT = "https://outline-key-bot.vercel.app/"
SECRET = "whsec_test-123"
CRON = "cron_test-456"
HEADER = "X-Telegram-Bot-Api-Secret-Token"


@pytest.fixture(autouse=True)
def _clean_secret_env(monkeypatch):
    for var in ("TELEGRAM_WEBHOOK_SECRET", "TELEGRAM_WEBHOOK_SECRET_ENFORCE",
                "CRON_SECRET", "REMINDER_CRON_SECRET"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def processed(monkeypatch):
    """Record updates handed to the bot instead of dispatching handlers."""
    from bot_app import routes

    calls = []
    monkeypatch.setattr(routes.bot, "process_new_updates",
                        lambda updates: calls.extend(updates))
    return calls


def _post(client, headers=None):
    return client.post("/webhook", json={"update_id": 1}, headers=headers or {})


# --- config getters ----------------------------------------------------------

def test_config_getters_read_env_at_call_time(monkeypatch):
    from bot_app.config import (
        cron_secret, telegram_webhook_secret, telegram_webhook_secret_enforced,
    )

    assert telegram_webhook_secret() == ""
    assert cron_secret() == ""
    assert telegram_webhook_secret_enforced() is False

    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", f"  {SECRET} ")
    monkeypatch.setenv("CRON_SECRET", f" {CRON} ")
    assert telegram_webhook_secret() == SECRET
    assert cron_secret() == CRON

    for value in ("1", "true", "TRUE", "yes", "on"):
        monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET_ENFORCE", value)
        assert telegram_webhook_secret_enforced() is True, value
    # Anything else (incl. typos) must NOT enforce: fail open, never deaf.
    for value in ("0", "false", "no", "enforce", ""):
        monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET_ENFORCE", value)
        assert telegram_webhook_secret_enforced() is False, value


# --- webhook secret verification ---------------------------------------------

def test_webhook_no_secret_configured_allows_any_post(client, processed):
    assert _post(client).status_code == 200
    assert _post(client, {HEADER: "anything"}).status_code == 200
    assert len(processed) == 2


def test_webhook_correct_secret_is_processed(client, processed, monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRET)
    resp = _post(client, {HEADER: SECRET})
    assert resp.status_code == 200
    assert len(processed) == 1


def test_webhook_wrong_secret_accepted_until_enforced(client, processed, monkeypatch):
    # Stage 1 is observe-only: a present-but-wrong header must NOT 403.
    # Live outage 2026-12-22: Telegram's registered secret differed from
    # the env value during rollout, so every real update was rejected
    # and the bot went deaf while header-less probes returned 200.
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRET)
    resp = _post(client, {HEADER: "forged"})
    assert resp.status_code == 200
    assert len(processed) == 1


def test_webhook_missing_header_allowed_until_enforced(client, processed, monkeypatch):
    # Rollout window: env set, webhook not yet re-registered, so real
    # Telegram updates still arrive without the header.
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRET)
    assert _post(client).status_code == 200
    assert _post(client, {HEADER: ""}).status_code == 200
    assert len(processed) == 2


def test_webhook_missing_header_403_once_enforced(client, processed, monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET_ENFORCE", "1")
    assert _post(client).status_code == 403
    assert _post(client, {HEADER: "forged"}).status_code == 403
    assert processed == []
    # ...while the real Telegram header still gets through.
    assert _post(client, {HEADER: SECRET}).status_code == 200
    assert len(processed) == 1


def test_webhook_enforce_without_secret_is_noop(client, processed, monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET_ENFORCE", "1")
    assert _post(client).status_code == 200
    assert len(processed) == 1


# --- ensure_webhook secret registration ---------------------------------------

class FakeBot:
    def __init__(self, url="", error=None):
        self._url = url
        self._error = error
        self.set_calls = []  # (url, kwargs)

    def get_webhook_info(self):
        if self._error:
            raise self._error
        from types import SimpleNamespace
        return SimpleNamespace(url=self._url)

    def set_webhook(self, url, **kwargs):
        self.set_calls.append((url, kwargs))
        self._url = url


def test_guard_registers_secret_even_when_url_healthy(monkeypatch):
    # getWebhookInfo never reports the secret, so registration is
    # re-asserted every cron run; fixed stays False (no admin spam).
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRET)
    bot = FakeBot(PROD)
    result = ensure_webhook(bot, expected_url=PROD)
    assert bot.set_calls == [(PROD, {"secret_token": SECRET})]
    assert result["fixed"] is False
    assert result["secret_token_registered"] is True
    assert result["error"] is None


def test_guard_registers_secret_and_repairs_drifted_url(monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRET)
    bot = FakeBot(ROOT)
    result = ensure_webhook(bot, expected_url=PROD)
    assert bot.set_calls == [(PROD, {"secret_token": SECRET})]
    assert result["fixed"] is True
    assert result["secret_token_registered"] is True


def test_guard_reregisters_rotated_secret(monkeypatch):
    bot = FakeBot(PROD)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "old-secret")
    ensure_webhook(bot, expected_url=PROD)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "new-secret")
    ensure_webhook(bot, expected_url=PROD)
    assert bot.set_calls == [(PROD, {"secret_token": "old-secret"}),
                             (PROD, {"secret_token": "new-secret"})]


def test_guard_without_secret_keeps_legacy_behaviour():
    bot = FakeBot(PROD)
    assert ensure_webhook(bot, expected_url=PROD) == {
        "checked": True, "url": PROD, "previous": PROD,
        "fixed": False, "error": None,
    }
    assert bot.set_calls == []

    bot = FakeBot(ROOT)
    result = ensure_webhook(bot, expected_url=PROD)
    assert bot.set_calls == [(PROD, {})]  # no secret_token kwarg at all
    assert result["fixed"] is True
    assert "secret_token_registered" not in result


def test_guard_invalid_secret_never_blocks_url_repair(monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "bad secret!")
    bot = FakeBot(ROOT)
    result = ensure_webhook(bot, expected_url=PROD)
    assert bot.set_calls == [(PROD, {})]
    assert result["fixed"] is True
    assert result["secret_token_registered"] is False
    assert "invalid format" in result["error"]

    bot = FakeBot(PROD)
    result = ensure_webhook(bot, expected_url=PROD)
    assert bot.set_calls == []
    assert result["fixed"] is False
    assert result["secret_token_registered"] is False
    assert "invalid format" in result["error"]


def test_guard_secret_registration_error_is_reported_not_raised(monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRET)
    bot = FakeBot(PROD)
    bot.set_webhook = lambda url, **kw: (_ for _ in ()).throw(RuntimeError("tg down"))
    result = ensure_webhook(bot, expected_url=PROD)
    assert result["fixed"] is False
    assert "tg down" in result["error"]


# --- Vercel cron secret --------------------------------------------------------

@pytest.fixture()
def cron_runs(monkeypatch):
    """Stub the cron body; return the list of runs that actually fired."""
    from bot_app import routes
    from bot_app.services import broadcast, sheets_backup

    runs = []
    monkeypatch.setattr(routes, "ensure_webhook",
                        lambda bot: {"checked": True, "url": PROD,
                                     "previous": PROD, "fixed": False,
                                     "error": None})
    monkeypatch.setattr(routes, "run_expiry_cron",
                        lambda: runs.append(True) or {"expired": 0})
    monkeypatch.setattr(sheets_backup, "maybe_run_daily_backup",
                        lambda: {"ok": True})
    monkeypatch.setattr(broadcast, "advance_broadcast", lambda *a, **kw: None)
    return runs


CRON_UA = {"User-Agent": "vercel-cron/1.0"}


def test_cron_unset_secret_keeps_legacy_ua_behaviour(client, cron_runs):
    resp = client.get("/cron-check", headers=CRON_UA)
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "cron completed"
    assert len(cron_runs) == 1


def test_cron_ua_alone_insufficient_when_secret_set(client, cron_runs, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", CRON)
    for headers in (CRON_UA,
                    {**CRON_UA, "Authorization": "Bearer wrong"},
                    {**CRON_UA, "Authorization": CRON},
                    {"x-vercel-cron": "1"}):
        resp = client.get("/cron-check", headers=headers)
        assert resp.status_code == 200  # plain health fall-through
        assert b"Bot is running perfectly!" in resp.data
    assert cron_runs == []


def test_cron_runs_with_cron_marker_and_correct_bearer(client, cron_runs, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", CRON)
    for headers in ({**CRON_UA, "Authorization": f"Bearer {CRON}"},
                    {"x-vercel-cron": "1", "Authorization": f"Bearer {CRON}"},
                    {**CRON_UA, "Authorization": f"bearer {CRON}"}):
        resp = client.get("/cron-check", headers=headers)
        assert resp.get_json()["status"] == "cron completed"
    assert len(cron_runs) == 3


def test_cron_bearer_alone_without_cron_marker_does_not_run(client, cron_runs, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", CRON)
    resp = client.get("/cron-check", headers={"Authorization": f"Bearer {CRON}"})
    assert b"Bot is running perfectly!" in resp.data
    assert cron_runs == []


# --- reminder secret (hmac compare, behaviour unchanged) -----------------------

@pytest.fixture()
def reminder_runs(monkeypatch, cron_runs):
    from bot_app import routes

    runs = []
    monkeypatch.setattr(routes, "run_cooldown_reminders",
                        lambda: runs.append(True) or {"reminded": 0})
    return runs


def test_reminder_secret_accepts_bearer_and_query_key(client, reminder_runs, monkeypatch):
    monkeypatch.setenv("REMINDER_CRON_SECRET", "s3cret")
    resp = client.get("/reminder-check", headers={"Authorization": "Bearer s3cret"})
    assert resp.get_json()["status"] == "reminder completed"
    resp = client.get("/reminder-check?key=s3cret")
    assert resp.get_json()["status"] == "reminder completed"
    assert len(reminder_runs) == 2


def test_reminder_secret_rejects_wrong_values(client, reminder_runs, monkeypatch):
    monkeypatch.setenv("REMINDER_CRON_SECRET", "s3cret")
    for resp in (client.get("/reminder-check",
                            headers={"Authorization": "Bearer nope"}),
                 client.get("/reminder-check?key=nope"),
                 client.get("/reminder-check?key="),
                 client.get("/reminder-check")):
        assert b"Bot is running perfectly!" in resp.data
    assert reminder_runs == []
