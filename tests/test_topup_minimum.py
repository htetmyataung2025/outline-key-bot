"""Minimum top-up is 1,000 Ks everywhere (owner rule 2026-12-24)."""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_no_500_minimum_left():
    for rel in [
        "bot_app/handlers/menu.py",
        "bot_app/routes_app.py",
        "bot_app/routes_user.py",
        "mini_app/src/composables/useMiniApp.ts",
    ]:
        text = (ROOT / rel).read_text()
        assert "amount < 500" not in text and "amt < 500" not in text, rel
        assert "500 Ks" not in text.replace("5,000 Ks", ""), rel


def test_1000_minimum_present():
    assert "amt < 1000" in (ROOT / "bot_app/handlers/menu.py").read_text()
    assert "amount < 1000" in (ROOT / "bot_app/routes_app.py").read_text()
    assert "amount < 1000" in (ROOT / "bot_app/routes_user.py").read_text()
    assert (ROOT / "mini_app/src/composables/useMiniApp.ts").read_text().count("amount < 1000") == 2
