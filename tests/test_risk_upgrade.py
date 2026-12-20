from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from dragon_agent.backtest import replay, trade_statistics
from dragon_agent.config import validate_config
from dragon_agent.execution import PaperBroker
from dragon_agent.strategy import analyze
from test_backtest import frame, signals, ZERO_COST as REPLAY_COST
from unittest.mock import patch

AT1 = "2026-09-28T09:30:00+08:00"
AT2 = "2026-09-29T09:30:00+08:00"
ZERO_COST = {"slippage_bps": 0, "commission_rate": 0, "min_commission": 0,
             "stamp_tax_rate": 0, "transfer_fee_rate": 0}


def quote(symbol="600001.SH", at=AT1, **changes):
    return {"symbol": symbol, "price": 10, "prev_close": 10, "limit_up": 11,
            "limit_down": 9, "is_st": False, "is_new": False, "suspended": False,
            "quote_asof": at, "theme": "题材甲", **changes}


class RiskUpgradeTests(unittest.TestCase):
    def test_default_trade_budget_is_enforced_after_friction(self):
        zero = PaperBroker(config=ZERO_COST)
        self.assertEqual(zero.submit("fit", "600001.SH", "buy", 700, quote(), AT1)["status"], "filled")
        too_big = PaperBroker(config=ZERO_COST).submit("large", "600001.SH", "buy", 800, quote(), AT1)
        self.assertEqual(too_big["reason"], "max_trade_risk")
        # The same 700 shares breach the budget once adverse ticks and fees count.
        self.assertEqual(PaperBroker().submit("friction", "600001.SH", "buy", 700, quote(), AT1)["reason"], "max_trade_risk")
        self.assertEqual(PaperBroker().submit("smaller", "600001.SH", "buy", 600, quote(), AT1)["status"], "filled")

    def test_cross_day_theme_cap_survives_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.json"
            cfg = {**ZERO_COST, "max_theme_weight": .1}
            first = PaperBroker(path, cfg)
            self.assertEqual(first.submit("first", "600001.SH", "buy", 700, quote(), AT1)["status"], "filled")
            second = PaperBroker(path, cfg)
            second.mark_market([quote(at=AT2)], "2026-09-29", AT2)
            rejected = second.submit("same-theme", "600002.SH", "buy", 400, quote("600002.SH", AT2), AT2)
            self.assertEqual(rejected["reason"], "max_theme_weight")
            other = second.submit("other-theme", "600002.SH", "buy", 400,
                                  quote("600002.SH", AT2, theme="题材乙"), AT2)
            self.assertEqual(other["status"], "filled")
            self.assertAlmostEqual(second.status()["risk"]["theme_weights"]["题材甲"], .07)

    def test_portfolio_risk_is_checked_across_individually_safe_entries(self):
        broker = PaperBroker(config={**ZERO_COST, "max_positions": 4})
        for i in range(3):
            symbol = f"60000{i}.SH"
            self.assertEqual(broker.submit(str(i), symbol, "buy", 700, quote(symbol), AT1)["status"], "filled")
        rejected = broker.submit("fourth", "600003.SH", "buy", 700, quote("600003.SH"), AT1)
        self.assertEqual(rejected["reason"], "max_portfolio_risk")
        self.assertAlmostEqual(broker.status()["risk"]["planned_portfolio_risk"], .0147)

    def test_unknown_theme_rejects_entry_and_legacy_holding_remains_sellable(self):
        broker = PaperBroker(config=ZERO_COST)
        self.assertEqual(broker.submit("unknown", "600001.SH", "buy", 100, quote(theme=None), AT1)["reason"], "theme_required_for_buy")
        broker.submit("known", "600001.SH", "buy", 100, quote(), AT1)
        legacy = broker.status()
        legacy["positions"]["600001.SH"].pop("theme")
        legacy["positions"]["600001.SH"].pop("risk_fraction")
        restored = PaperBroker(config=ZERO_COST, state=legacy)
        restored.mark_market([quote(at=AT2)], "2026-09-29", AT2)
        self.assertIn("unknown_position_themes", restored.status()["risk"]["reasons"])
        self.assertEqual(restored.submit("exit", "600001.SH", "sell", 100, quote(at=AT2, is_st=True), AT2)["status"], "filled")

    def test_theme_cannot_be_changed_to_evade_concentration(self):
        broker = PaperBroker(config=ZERO_COST)
        broker.submit("first", "600001.SH", "buy", 100, quote(), AT1)
        changed = broker.submit("rename", "600001.SH", "buy", 100, quote(theme="题材乙"), AT1)
        self.assertEqual(changed["reason"], "theme_change_requires_flat_position")

    def test_reducing_configured_stop_does_not_erase_existing_risk_assumption(self):
        first = PaperBroker(config={**ZERO_COST, "stop_loss_pct": .1})
        self.assertEqual(first.submit("first", "600001.SH", "buy", 300, quote(), AT1)["status"], "filled")
        restored = PaperBroker(config=ZERO_COST, state=first.status())
        added = restored.submit("add", "600001.SH", "buy", 200, quote(), AT1)
        self.assertEqual(added["reason"], "max_trade_risk")
        self.assertEqual(restored.status()["positions"]["600001.SH"]["quantity"], 300)

    def test_gap_cap_checks_boundary_and_fill_price(self):
        broker = PaperBroker(config=ZERO_COST)
        self.assertEqual(broker.submit("boundary", "600001.SH", "buy", 100, quote(price=10.3), AT1)["status"], "filled")
        self.assertEqual(PaperBroker(config=ZERO_COST).submit("above", "600001.SH", "buy", 100, quote(price=10.31), AT1)["reason"], "entry_gap_limit")
        self.assertEqual(PaperBroker().submit("tick", "600001.SH", "buy", 100, quote(price=10.3), AT1)["reason"], "entry_gap_limit")
        self.assertEqual(PaperBroker(config=ZERO_COST).submit("signal-cap", "600001.SH", "buy", 100,
                         quote(price=10.21), AT1, max_entry_price=10.2)["reason"], "entry_gap_limit")

    def test_idempotency_includes_explicit_theme_and_risk_limits(self):
        broker = PaperBroker(config=ZERO_COST)
        broker.submit("same", "600001.SH", "buy", 100, quote(), AT1, theme="题材甲", max_entry_price=10.3, exposure_cap=.2)
        for changes in ({"theme": "题材乙"}, {"max_entry_price": 10.5}, {"exposure_cap": .6}):
            args = {"theme": "题材甲", "max_entry_price": 10.3, "exposure_cap": .2, **changes}
            with self.assertRaises(ValueError):
                broker.submit("same", "600001.SH", "buy", 100, quote(), AT1, **args)

    def test_equivalent_numeric_risk_limits_are_idempotent(self):
        broker = PaperBroker(config=ZERO_COST)
        first = broker.submit("same", "600001.SH", "buy", 100, quote(), AT1,
                              theme="题材甲", max_entry_price="10.30", exposure_cap="0.20")
        retry = broker.submit("same", "600001.SH", "buy", 100, quote(price=10.1), AT1,
                              theme="题材甲", max_entry_price=10.3, exposure_cap=.2)
        self.assertEqual(first, retry)

    def test_stop_or_buffer_expansion_reduces_research_budget(self):
        from dragon_agent.demo import demo_snapshots
        snapshot = demo_snapshots()[0]
        base = analyze(snapshot, now=snapshot["available_at"], historical=True)
        wide = analyze(snapshot, {"stop_loss_pct": .1}, now=snapshot["available_at"], historical=True)
        for report in (base, wide):
            selected = [r for r in report["candidates"] if r["target_weight"]]
            self.assertTrue(selected)
            self.assertTrue(all(r["planned_equity_risk"] <= .005 for r in selected))
            self.assertLessEqual(sum(r["planned_equity_risk"] for r in selected), .015)
        self.assertLess(wide["candidates"][0]["target_weight"], base["candidates"][0]["target_weight"])

    def test_invalid_risk_settings_are_rejected(self):
        for cfg in ({"max_trade_risk": .02}, {"gap_risk_buffer": -.01}, {"gap_risk_buffer": True},
                    {"gap_risk_buffer": .99}, {"max_entry_gap_pct": 1.1}, {"max_portfolio_risk": 0}):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                validate_config(cfg)

    def test_replay_freezes_prior_theme_and_entry_ceiling(self):
        frames = [frame("2026-09-28", theme="原题材"), frame("2026-09-29", theme="未来题材")]
        with patch("dragon_agent.strategy.analyze", side_effect=signals):
            result = replay(frames, REPLAY_COST)
        self.assertEqual(result["final_state"]["positions"]["600001.SH"]["theme"], "原题材")
        self.assertEqual(result["orders"][0]["request"]["max_entry_price"], "10.3")
        self.assertLessEqual(result["final_state"]["risk"]["theme_weights"]["原题材"], .35)

    def test_replay_sizes_down_against_existing_theme_instead_of_overshooting(self):
        frames = [frame("2026-09-28"), frame("2026-09-29"), frame("2026-09-30")]
        extra = deepcopy(frames[1]["stocks"][0])
        extra["symbol"] = "600002.SH"
        frames[1]["stocks"].append(extra)
        extra_next = deepcopy(frames[2]["stocks"][0])
        extra_next["symbol"] = "600002.SH"
        frames[2]["stocks"].append(extra_next)
        with patch("dragon_agent.strategy.analyze", side_effect=signals):
            result = replay(frames, {**REPLAY_COST, "max_theme_weight": .25})
        buys = [o for o in result["orders"] if o["side"] == "buy" and o["status"] == "filled"]
        self.assertEqual(len(buys), 2)
        self.assertLess(buys[1]["quantity"], buys[0]["quantity"])
        self.assertLessEqual(result["final_state"]["risk"]["theme_weights"]["合成主题"], .25)

    def test_intraday_snapshot_cannot_masquerade_as_daily_close(self):
        sample = frame("2026-09-28")
        sample["asof"] = sample["available_at"] = "2026-09-28T10:00:00+08:00"
        with self.assertRaises(ValueError):
            replay([sample])

    def test_realized_statistics_include_both_fees_and_exclude_open_lots(self):
        orders = [{"symbol": "600001.SH", "side": "buy", "quantity": 100, "status": "filled",
                   "notional": "1000", "fees": "5", "execution_date": "2026-09-28"},
                  {"symbol": "600001.SH", "side": "sell", "quantity": 100, "status": "filled",
                   "notional": "1100", "fees": "5", "execution_date": "2026-09-29", "signal_reason": "test"},
                  {"symbol": "600002.SH", "side": "buy", "quantity": 100, "status": "filled",
                   "notional": "1000", "fees": "5", "execution_date": "2026-09-29"}]
        trades, metrics = trade_statistics(orders)
        self.assertEqual(metrics["closed_trades"], 1)
        self.assertEqual(metrics["realized_net_pnl"], "90.00")
        self.assertAlmostEqual(trades[0]["net_return"], 90 / 1005)
        self.assertIsNone(metrics["profit_factor"])


if __name__ == "__main__":
    unittest.main()
