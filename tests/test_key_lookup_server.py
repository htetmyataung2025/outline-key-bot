"""Regression tests: pasting a key URL must match the key on its OWN server.

Bot update #30 (2026-12-05): customer Hsu bought a key on Server 4 (US),
pasted its ss:// URL into "Data ပမာဏစစ်ရန်", and the bot answered
"Server : JP 🇯🇵" with another key's usage (0.57 GB), plan Unlimited and
expiry "မသိရှိပါ" — her own key's name, date and usage never shown.

Root cause was in ``fetch_key_from_server``: for an ss:// input the "#"
name-fragment branch ran BEFORE the precise ss:// match, and it matched ANY
key whose name appears in the URL fragment — even an EMPTY name, because
``""`` is a substring of everything in Python. The per-server loop in
``menu.handle_all_messages`` takes the first server that returns a key, so
a stray key on JP (checked before US) won over her real US key.

The fix: an ss:// URL is matched by its secret only (unique per key);
the loose name-fragment / name-substring branches now run only for
non-ss:// input, and never match an empty key name.
"""

from types import SimpleNamespace

from bot_app.handlers import menu as M
from bot_app.services import outline as outline_svc

US_URL = "ss://VVNEUkVUX1VTX1NFQ1JFVF9IZXJl@us.hma.qzz.io:443/?outline=1#Hsu"
JP_URL = "ss://SlBfU0VDUkVUX0pQX0hlcmU@japan.hma.qzz.io:443/?outline=1"
US_KEY = {"id": "9", "name": "Hsu (5097053231) (5097053233) 01.01.2027",
          "accessUrl": US_URL, "dataLimit": {}}
JP_EMPTY_KEY = {"id": "7", "name": "", "accessUrl": JP_URL, "dataLimit": {}}
JP_HSU_KEY = {"id": "7", "name": "Hsu", "accessUrl": JP_URL, "dataLimit": {}}

SERVERS = [
    {"id": "1", "name": "Server 1 (SG-1)", "api_url": "https://sg1.example.com/api"},
    {"id": "2", "name": "Server 2 (SG-2)", "api_url": "https://sg2.example.com/api"},
    {"id": "3", "name": "Server 3 (JP)", "api_url": "https://jp.example.com/api"},
    {"id": "4", "name": "Server 4 (US)", "api_url": "https://us.example.com/api"},
]


class FakeResponse:
    def __init__(self, status_code, json_data):
        self.status_code = status_code
        self._json = json_data

    def json(self):
        return self._json


def _fake_get_for(keys_by_prefix, usage_by_prefix=None):
    usage_by_prefix = usage_by_prefix or {}

    def fake_get(url, *args, **kwargs):
        for prefix, keys in keys_by_prefix.items():
            if url.startswith(prefix):
                if url.endswith("/access-keys"):
                    return FakeResponse(200, {"accessKeys": keys})
                if url.endswith("/metrics/transfer"):
                    return FakeResponse(200, {"bytesTransferredByUserId": usage_by_prefix.get(prefix, {})})
        return FakeResponse(404, {})

    return fake_get


def _patch_fetch_env(monkeypatch, keys_by_prefix, usage_by_prefix=None):
    monkeypatch.setattr("requests.get", _fake_get_for(keys_by_prefix, usage_by_prefix))
    monkeypatch.setattr(outline_svc, "get_configured_servers", lambda: SERVERS)
    monkeypatch.setattr(outline_svc, "sync_keys_to_persistent_registry", lambda *a, **k: None)
    monkeypatch.setattr(outline_svc, "load_persistent_keys", lambda: {})


# ---------------------------------------------------------------------------
# Service level: fetch_key_from_server
# ---------------------------------------------------------------------------

def test_ss_url_does_not_match_empty_named_key_on_wrong_server(monkeypatch):
    """Hsu's case, part 1: an empty-named JP key must not match a US URL."""
    _patch_fetch_env(monkeypatch, {"https://jp.example.com/api": [JP_EMPTY_KEY]})
    key, _bt, _srv = outline_svc.fetch_key_from_server("https://jp.example.com/api", US_URL)
    assert key is None


def test_ss_url_does_not_match_same_named_key_on_wrong_server(monkeypatch):
    """Hsu's case, part 2: a JP key also named Hsu must not match a US URL."""
    _patch_fetch_env(monkeypatch, {"https://jp.example.com/api": [JP_HSU_KEY]})
    key, _bt, _srv = outline_svc.fetch_key_from_server("https://jp.example.com/api", US_URL)
    assert key is None


def test_ss_url_matches_key_on_its_own_server(monkeypatch):
    """The US key is found on the US server, with server_num 4."""
    _patch_fetch_env(monkeypatch, {"https://us.example.com/api": [US_KEY]})
    key, _bt, srv = outline_svc.fetch_key_from_server("https://us.example.com/api", US_URL)
    assert key is not None and key["id"] == "9"
    assert srv == "4"


def test_ss_url_matches_by_secret_even_when_name_differs(monkeypatch):
    """Precise matching is by secret, so a renamed key still matches."""
    renamed = dict(US_KEY, name="Someone Else 01.01.2027")
    _patch_fetch_env(monkeypatch, {"https://us.example.com/api": [renamed]})
    key, _bt, _srv = outline_svc.fetch_key_from_server("https://us.example.com/api", US_URL)
    assert key is not None and key["id"] == "9"


def test_plain_name_input_still_matches_by_name(monkeypatch):
    """Name lookups (no ss:// URL) keep working — no regression."""
    _patch_fetch_env(monkeypatch, {"https://jp.example.com/api": [JP_HSU_KEY]})
    key, _bt, srv = outline_svc.fetch_key_from_server("https://jp.example.com/api", "Hsu")
    assert key is not None and key["id"] == "7"
    assert srv == "3"


def test_hash_fragment_does_not_match_empty_named_key(monkeypatch):
    """'#Hsu' must not match a key with an empty name ("" in anything)."""
    _patch_fetch_env(monkeypatch, {"https://jp.example.com/api": [JP_EMPTY_KEY]})
    key, _bt, _srv = outline_svc.fetch_key_from_server("https://jp.example.com/api", "#Hsu")
    assert key is None


# ---------------------------------------------------------------------------
# Handler level: the whole data-check flow, JP checked before US
# ---------------------------------------------------------------------------

def _msg(text, chat_id=720000999):
    return SimpleNamespace(
        text=text,
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=chat_id, first_name="Hsu", last_name="", username=None),
    )


def test_data_check_shows_us_server_for_us_key(isolated_state, mock_bot, monkeypatch):
    """Pasting Hsu's US key shows US 🇺🇸, her name, her date and her usage —
    not the JP key's. JP is checked first and holds a stray empty-named key."""
    keys = {
        "https://sg1.example.com/api": [],
        "https://sg2.example.com/api": [],
        "https://jp.example.com/api": [JP_EMPTY_KEY],
        "https://us.example.com/api": [US_KEY],
    }
    usage = {"https://us.example.com/api": {"9": 570000000}}
    monkeypatch.setattr("requests.get", _fake_get_for(keys, usage))
    monkeypatch.setattr(M, "get_configured_servers", lambda: SERVERS)
    monkeypatch.setattr(outline_svc, "get_configured_servers", lambda: SERVERS)
    monkeypatch.setattr(outline_svc, "sync_keys_to_persistent_registry", lambda *a, **k: None)
    monkeypatch.setattr(outline_svc, "load_persistent_keys", lambda: {})

    M.handle_all_messages(_msg(US_URL))

    replies = [text for _cid, text in mock_bot.calls["reply_to"]]
    assert replies, mock_bot.calls
    reply = replies[-1]
    assert "Server : Server 4 (US) 🇺🇸" in reply, reply
    assert "JP" not in reply, reply
    assert "Hsu" in reply, reply
    assert "သက်တမ်းကုန်ဆုံးရက်: 1.1.2027" in reply, reply
    assert "0.57 GB" in reply, reply
