"""Sentiment continuity and opening-capacity evidence stay fail-closed."""
from copy import deepcopy
from unittest.mock import patch
import unittest

from dragon_agent.backtest import replay
from dragon_agent.demo import demo_snapshots
from dragon_agent.sentiment import opening_capacity_lots, session_feedback
from test_backtest import frame, signals, ZERO_COST


class SentimentTests(unittest.TestCase):
    def test_promotion_uses_listed_names_and_flags_truncated_universe(self):
        previous = {
            "trading_date": "2026-09-28",
            "market": {"limit_up_count": 40, "limit_down_count": 4, "broken_count": 8, "max_height": 5},
            "stocks": [{"symbol": "600001.SH", "board_count": 3}, {"symbol": "600002.SH", "board_count": 2}],
        }
        current = {
            "trading_date": "2026-09-29",
            "market": {"limit_up_count": 28, "limit_down_count": 9, "broken_count": 11, "max_height": 4},
            "stocks": [{"symbol": "600001.SH", "board_count": 4}, {"symbol": "600002.SH", "board_count": 0}],
        }
        row = session_feedback(previous, current)
        self.assertEqual(row["limit_up_change"], -12)
        self.assertEqual(row["promoted"], 1)
        self.assertEqual(row["broken_height"], 1)
        self.assertEqual(row["observed_promotion_rate"], 0.5)
        self.assertTrue(row["universe_truncated"])

    def test_missing_market_counts_stay_missing(self):
        row = session_feedback({"trading_date": "2026-09-28", "market": {}, "stocks": []},
                               {"trading_date": "2026-09-29", "market": {}, "stocks": []})
        self.assertIsNone(row["limit_up_change"])
        self.assertIsNone(row["observed_promotion_rate"])

    def test_capacity_ignores_full_day_volume_and_rejects_late_auction(self):
        lots, reason = opening_capacity_lots(
            {"auction_amount": 100_000, "auction_asof": "2026-09-29T09:25:00+08:00", "volume": 9e9},
            "2026-09-29", 0.05, 10)
        self.assertEqual(lots, 500)
        self.assertIsNone(reason)
        missing, missing_reason = opening_capacity_lots({"volume": 9e9, "turnover": 9e9}, "2026-09-29", 0.05, 10)
        self.assertIsNone(missing)
        self.assertEqual(missing_reason, "missing_opening_capacity")
        late, late_reason = opening_capacity_lots(
            {"auction_amount": 1e9, "auction_asof": "2026-09-29T09:31:00+08:00"}, "2026-09-29", 0.05, 10)
        self.assertIsNone(late)
        self.assertEqual(late_reason, "invalid_opening_capacity_asof")

    def test_replay_skips_buys_without_auction_and_keeps_continuous_cash_baseline(self):
        frames = [frame("2026-09-28"), frame("2026-09-29")]
        missing = deepcopy(frames)
        missing[1]["stocks"][0].pop("auction_amount")
        missing[1]["stocks"][0].pop("auction_asof")
        with patch("dragon_agent.strategy.analyze", side_effect=signals):
            skipped = replay(missing, ZERO_COST)
            filled = replay(frames, ZERO_COST)
        self.assertEqual(skipped["orders"][0]["reason"], "missing_opening_capacity")
        self.assertEqual(skipped["metrics"]["filled_orders"], 0)
        self.assertEqual(filled["account_mode"], "continuous")
        self.assertEqual(filled["metrics"]["cash_baseline_return"], 0.0)
        self.assertEqual(filled["metrics"]["excess_vs_cash"], filled["metrics"]["total_return"])
        self.assertGreaterEqual(len(filled["sentiment_audit"]), 1)

    def test_demo_replay_records_sentiment_and_cash_comparison(self):
        result = replay(demo_snapshots())
        self.assertEqual(result["account_mode"], "continuous")
        self.assertEqual(len(result["sentiment_audit"]), 11)
        self.assertIn("excess_vs_cash", result["metrics"])

    def test_cold_start_resets_account_and_benchmark_optional(self):
        frames = [frame("2026-09-28"), frame("2026-09-29"), frame("2026-09-30")]
        with patch("dragon_agent.strategy.analyze", side_effect=signals):
            continuous = replay(frames, ZERO_COST, benchmark_cold_start=True)
            cold = replay(frames, ZERO_COST, continuous=False)
        self.assertEqual(continuous["account_mode"], "continuous")
        self.assertEqual(cold["account_mode"], "cold_start")
        self.assertIn("benchmark_cold_start", continuous)
        self.assertEqual(continuous["benchmark_cold_start"]["account_mode"], "cold_start")


if __name__ == "__main__":
    unittest.main()
