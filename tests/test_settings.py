import pytest
from fastapi.testclient import TestClient

from stockbot.agent import overrides as ov
from stockbot.agent.service import all_profiles
from stockbot.config import Settings
from stockbot.db import SettingChange
from stockbot.web.app import create_app

from conftest import make_profile

TOML = """
[profiles.claude]
name = "Claude analyst"
strategy = "claude"
enabled = true
stop_loss_pct = 0.08
monthly_budget_usd = 4.0

[profiles.rules]
name = "Rules"
strategy = "rules"
enabled = true
stop_loss_pct = 0

[profiles.rules.options]
buy_threshold = 4
"""


def form(**kw):
    return {k: str(v) for k, v in kw.items()}


def test_save_layers_over_file_and_logs(session):
    rules = make_profile("rules", "rules", stop_loss_pct=0.0, options={"buy_threshold": 4})
    base = {"enabled": "on", "trade_times": rules.trade_times, "max_trades_per_run": "3", "max_trades_per_day": "6",
            "max_order_pct": "10", "max_position_pct": "20", "min_cash_pct": "5", "max_hold_days": "0",
            "earnings_blackout_days": "0", "sell_threshold": "-4", "buy_pct": "10", "rotation": "on",
            "skip_acquisition_targets": "on", "sell_acquisition_targets": "on"}
    changes = ov.save(session, rules, {**base, "stop_loss_pct": "8", "buy_threshold": "5", "max_trades_per_run": "5"})
    assert {k for k, _, _ in changes} == {"stop_loss_pct", "buy_threshold", "max_trades_per_run"}
    eff = ov.apply([rules], session)[0]
    assert eff.stop_loss_pct == 0.08 and eff.options["buy_threshold"] == 5 and eff.max_trades_per_run == 5
    assert rules.stop_loss_pct == 0.0  # defaults untouched
    assert session.query(SettingChange).count() == 3

    # Setting a value back to the file default removes the override but still logs it
    ov.save(session, rules, {**base, "stop_loss_pct": "0", "buy_threshold": "5", "max_trades_per_run": "5"})
    assert ov.overrides_for(session)["rules"].keys() == {"buy_threshold", "max_trades_per_run"}
    assert session.query(SettingChange).count() == 4

    assert ov.reset(session, rules) == 2
    assert ov.overrides_for(session) == {}
    assert ov.apply([rules], session)[0].max_trades_per_run == 3


def test_unchecked_box_turns_profile_off(session):
    p = make_profile("claude", "claude")
    ov.save(session, p, {"trade_times": p.trade_times})  # checkbox absent = off
    assert ov.apply([p], session)[0].enabled is False


def test_validation(session):
    p = make_profile("rules", "rules")
    with pytest.raises(ValueError, match="Pass times"):
        ov.save(session, p, {"enabled": "on", "trade_times": "9:45am"})
    with pytest.raises(ValueError, match="Stop-loss must be between"):
        ov.save(session, p, {"enabled": "on", "stop_loss_pct": "150"})
    with pytest.raises(ValueError, match="whole number"):
        ov.save(session, p, {"enabled": "on", "max_trades_per_run": "2.5"})
    with pytest.raises(ValueError, match="bigger than max per stock"):
        ov.save(session, p, {"enabled": "on", "max_order_pct": "30", "max_position_pct": "20"})
    assert ov.overrides_for(session) == {}  # nothing half-saved
    with pytest.raises(ValueError, match="Buy at score"):
        ov.save(session, p, {"enabled": "on", "buy_threshold": "9"})


def test_budget_field_only_for_claude():
    rules, claude = make_profile("rules", "rules"), make_profile("claude", "claude")
    assert not ov.BY_KEY["monthly_budget_usd"].applies(rules) and ov.BY_KEY["monthly_budget_usd"].applies(claude)
    assert not ov.BY_KEY["buy_threshold"].applies(claude)


def test_agent_and_dashboard_see_overrides(db_url, tmp_path):
    cfg = tmp_path / "profiles.toml"
    cfg.write_text(TOML)
    s = Settings(database_url=db_url, profiles_file=str(cfg))
    c = TestClient(create_app(s, market=None))

    page = c.get("/settings").text
    assert "Claude analyst" in page and "Rules" in page and "Change history" in page and "AI budget per month" in page

    rules_form = {"profile": "rules", "enabled": "on", "trade_times": "09:45,12:30,15:30", "max_trades_per_run": "5",
                  "max_trades_per_day": "15", "max_order_pct": "10", "max_position_pct": "20", "min_cash_pct": "5",
                  "stop_loss_pct": "8", "max_hold_days": "0", "earnings_blackout_days": "0",
                  "buy_threshold": "4", "sell_threshold": "-4", "buy_pct": "10", "rotation": "on", "premarket_review": "on",
                  "skip_acquisition_targets": "on", "sell_acquisition_targets": "on"}
    r = c.post("/settings/save", data=rules_form, follow_redirects=True)
    assert "Rules: saved" in r.text and "stop-loss 0% → 8%" in r.text and "File default: 0%" in r.text

    prof = {p.id: p for p in all_profiles(s)}["rules"]  # what the agent loads each minute
    assert prof.stop_loss_pct == 0.08 and prof.max_trades_per_run == 5 and prof.max_trades_per_day == 15

    bad = c.post("/settings/save", data={**rules_form, "stop_loss_pct": "abc"}, follow_redirects=True).text
    assert "Stop-loss must be a number" in bad

    r = c.post("/settings/reset", data={"profile": "rules"}, follow_redirects=True)
    assert "3 settings reset to profiles.toml" in r.text
    assert {p.id: p for p in all_profiles(s)}["rules"].stop_loss_pct == 0
