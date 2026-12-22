"""Checks the maths on the made-up demo prices. Run: pip install pytest, then: python -m pytest"""
import os
import sys

os.environ["METALS_DEMO"] = "1"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import metals_agent as m
import pytest


@pytest.fixture(autouse=True)
def clean_state(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "MEMORY_FILE", str(tmp_path / "memory.json"))
    monkeypatch.setitem(m.MEMORY, "ratio_alerts_fired", [])
    monkeypatch.setitem(m.MEMORY, "local_prices", {})
    monkeypatch.setitem(m.MEMORY, "domestic_factor", {})


def test_ratio():
    assert m.get_gold_silver_ratio()["ratio_international"] == 80.0


def test_physical_gold_uses_the_dealer_price():
    prices = m.get_physical_metal_prices()
    per_gram = 4000 * 90 / m.OZ * 1.06 * m.LOCAL_MARKUP * m.SELL_HAIRCUT["gold"]
    gold = m.get_portfolio_valuation(prices)["holdings"]["Gold (physical)"]
    assert gold["current_value"] == pytest.approx(per_gram * 50, rel=1e-4)


def test_total_is_the_sum_of_holdings():
    v = m.get_portfolio_valuation()
    assert v["total_current_value"] == pytest.approx(sum(h["current_value"] for h in v["holdings"].values()), abs=0.1)


def test_what_if_moves_etfs_with_their_metal_only():
    now = m.get_physical_metal_prices()["gold"]["local_inr_per_gram"]
    r = m.what_if_simulator(gold_price_inr_per_gram=now * 2)["holdings"]
    assert r["HDFC Gold ETF"]["hypothetical_value"] == 2 * 200 * 110
    assert r["HDFC Silver ETF"]["hypothetical_value"] == 200 * 140
    assert r["Reliance Industries"]["hypothetical_value"] == 30 * 1500


def test_ladder_step_fires_once(monkeypatch):
    monkeypatch.setitem(m.DEMO_PRICES, "SI=F", (4000 / 86, 46.0))
    assert len(m.check_ratio_alert()["new_ladder_actions"]) == 1
    assert m.check_ratio_alert()["new_ladder_actions"] == []


def test_every_tool_claude_sees_actually_exists(monkeypatch):
    monkeypatch.setattr(m, "build_dashboard", lambda *a, **k: {"ok": True})
    args = {"get_indian_stock_prices": {"symbols": ["HDFCGOLD.NS"]},
            "set_local_prices": {"gold_inr_per_gram": 12000, "silver_inr_per_gram": 150}}
    assert len(m.tools) == 12
    for t in m.tools:
        out = m.run_tool(t["name"], args.get(t["name"], {}))
        assert "Unknown tool" not in str(out) and "failed" not in str(out)
