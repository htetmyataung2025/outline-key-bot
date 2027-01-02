"""Monthly cost vs profit card (owner request 2027-01-02).

Profit = approved top-up inflow - fixed monthly server cost
(owner set exactly 156,000 Ks/month including the backend).
"""


def _mock(monkeypatch, inflow, cfg):
    import bot_app.routes_admin as ra
    import bot_app.services.settings as settings

    monkeypatch.setattr(ra, "_topup_monthly_data", lambda: {
        "month": "2027-01", "month_label": "January 2027",
        "total_ks": inflow, "count": 7, "as_of": "2027-01-02 19:15:00",
    })
    monkeypatch.setattr(settings, "get_system_settings",
                        lambda *a, **k: {"profit_config": cfg})
    return ra


def test_profit_default_cost_156000(monkeypatch):
    ra = _mock(monkeypatch, 25000, {})
    data = ra._profit_monthly_data()
    assert data["inflow_ks"] == 25000
    assert data["cost_ks"] == 156000
    assert data["profit_ks"] == 25000 - 156000
    assert len(data["breakdown"]) == 5


def test_profit_custom_cost(monkeypatch):
    ra = _mock(monkeypatch, 579000, {"monthly_cost_ks": 156000})
    data = ra._profit_monthly_data()
    assert data["profit_ks"] == 423000


def test_profit_bad_cost_falls_back(monkeypatch):
    ra = _mock(monkeypatch, 1000, {"monthly_cost_ks": "junk"})
    assert ra._profit_monthly_data()["cost_ks"] == 156000
