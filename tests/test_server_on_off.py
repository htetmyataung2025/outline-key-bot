from unittest.mock import patch
from bot_app.services.outline import get_enabled_servers, server_enabled

def test_enabled_default_on():
    assert server_enabled({"id":1}) is True
    assert server_enabled({"id":1,"enabled":True}) is True
    assert server_enabled({"id":1,"enabled":False}) is False

def test_enabled_filters_off():
    servers=[{"id":1,"api_url":"x"},{"id":5,"api_url":"y","enabled":False}]
    with patch("bot_app.services.outline.get_configured_servers",return_value=servers):
        assert [s["id"] for s in get_enabled_servers()]==[1]
