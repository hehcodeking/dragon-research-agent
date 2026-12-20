"""Decision-chain, band, and pool-structure regressions. Synthetic only."""
import unittest

from dragon_agent.demo import demo_snapshots, realtime_demo_frame
from dragon_agent.model_v2 import V2Tracker
from dragon_agent.realtime import recommend_realtime
from dragon_agent.strategy import analyze
from dragon_agent.structure import (
    apply_watch_actions, build_previous_structure, decide_watch_action,
    relative_leader_points, select_watch_symbols,
)
from dragon_agent.v2_demo import attach_v2_demo
from test_model_v2 import assessments, attach, frame
from test_strategy_review import snapshot


class StructureTests(unittest.TestCase):
    def test_relative_rank_penalises_isolated_high_boards(self):
        high, _ = relative_leader_points(5, 5)
        mid, _ = relative_leader_points(3, 5)
        self.assertEqual(high, 24)
        self.assertLess(mid, high)
        self.assertEqual(relative_leader_points(4, 4)[0], 30)
        self.assertEqual(relative_leader_points(0, 4)[1], "尚未形成连板身位")
        self.assertIn("未知", relative_leader_points(None, 4)[1])

    def test_watch_selection_keeps_a_twenty_cm_quota(self):
        merged = {
            "600001.SH": {"up": {"continue_day_cnt": 5, "seal_money": 9e8}},
            "600002.SH": {"up": {"continue_day_cnt": 4, "seal_money": 8e8}},
            "600003.SH": {"up": {"continue_day_cnt": 3, "seal_money": 7e8}},
            "300001.SZ": {"up": {"continue_day_cnt": 2, "seal_money": 1e8}},
            "688001.SH": {"up": {"continue_day_cnt": 2, "seal_money": 1e8}},
        }
        picked = select_watch_symbols(merged, 3)
        self.assertEqual(len(picked), 3)
        self.assertTrue(any(symbol.startswith(("300", "688")) for symbol in picked))
        structure = build_previous_structure(merged, True)
        self.assertEqual(structure["max_height"], 5)
        self.assertEqual(structure["band_counts"]["20cm"], 2)

    def test_feature_scores_cannot_promote_without_v2(self):
        report = recommend_realtime(realtime_demo_frame(), now=realtime_demo_frame()["available_at"])
        self.assertTrue(all(row["action"] != "重点观察" for row in report["candidates"]))
        promoted = attach_v2_demo(realtime_demo_frame(), report)
        self.assertTrue(any(row["action"] == "重点观察" for row in promoted["candidates"]))
        self.assertEqual(promoted["candidates"][0]["action"], "重点观察")
        self.assertTrue(all(row["execution_ready"] is False and row["target_weight"] == 0
                            for row in promoted["candidates"]))

    def test_complete_v2_can_promote_research_watch_only(self):
        result = attach(V2Tracker(), frame(), assessments())
        row = result["candidates"][0]
        self.assertEqual(row["action"], "重点观察")
        self.assertTrue(row["recommendation_eligible"])
        self.assertFalse(row["execution_ready"])
        self.assertEqual(row["model_v2"]["auction_0925"]["environment_ok"], True)

    def test_intraday_stage_owns_watch_after_freeze(self):
        auction = {"status": "complete", "complete": True, "score": 95, "environment_ok": True, "vetoes": []}
        weak_intraday = {"status": "complete", "complete": True, "score": 72, "environment_ok": True, "vetoes": []}
        partial_intraday = {"status": "partial", "complete": False, "score": 40, "environment_ok": True, "vetoes": []}
        strong_intraday = {"status": "complete", "complete": True, "score": 91, "environment_ok": True, "vetoes": []}
        self.assertEqual(decide_watch_action({
            "action": "等待确认", "exclusions": [],
            "model_v2": {"auction_0925": auction, "intraday_1000": weak_intraday}})["action"], "等待确认")
        self.assertEqual(decide_watch_action({
            "action": "等待确认", "exclusions": [],
            "model_v2": {"auction_0925": auction, "intraday_1000": partial_intraday}})["action"], "等待确认")
        self.assertEqual(decide_watch_action({
            "action": "等待确认", "exclusions": [],
            "model_v2": {"auction_0925": {"status": "complete", "complete": True, "score": 70,
                                          "environment_ok": True, "vetoes": []},
                         "intraday_1000": strong_intraday}})["action"], "重点观察")

    def test_blocked_or_excluded_candidates_are_not_promoted(self):
        candidate = {"action": "等待确认", "exclusions": ["缺少行情"],
                     "model_v2": {"auction_0925": {"status": "complete", "complete": True,
                                                   "score": 95, "environment_ok": True, "vetoes": []}}}
        self.assertEqual(decide_watch_action(candidate)["action"], "等待确认")
        report = {"blocked": True, "candidates": [{
            "action": "等待确认", "score": 90, "exclusions": [],
            "model_v2": {"auction_0925": {"status": "complete", "complete": True,
                                          "score": 95, "environment_ok": True, "vetoes": []}},
        }], "summary": {}}
        self.assertEqual(apply_watch_actions(report)["candidates"][0]["action"], "等待确认")

    def test_twenty_cm_can_rank_but_cannot_become_paper_ready(self):
        value = snapshot()
        value["stocks"][0].update(symbol="300001.SZ", limit_up=13.2, limit_down=8.8)
        row = next(item for item in analyze(value, now="2026-09-30T15:02:00+08:00")["candidates"]
                   if item["symbol"] == "300001.SZ")
        self.assertTrue(row["eligible"])
        self.assertFalse(row["execution_ready"])
        self.assertTrue(any("主板" in item for item in row["execution_blocks"]))

    def test_demo_replay_universe_uses_twenty_percent_limits_for_star_market(self):
        star = next(row for row in demo_snapshots()[0]["stocks"] if row["symbol"] == "688001.SH")
        self.assertAlmostEqual(star["limit_up"] / star["prev_close"], 1.2, places=2)
