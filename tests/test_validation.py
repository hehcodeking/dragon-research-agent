from contextlib import redirect_stdout
from copy import deepcopy
from datetime import date, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest

from dragon_agent.cli import main
from dragon_agent.validation import walk_forward

CFG = {"max_holding_days": 1}
SPEC = {"train_sessions": 6, "test_sessions": 4, "purge_sessions": 1,
        "min_folds": 3, "min_train_closed_trades": 1, "min_closed_trades": 3,
        "bootstrap_samples": 100, "bootstrap_block_sessions": 2}


def history(count=19, source="demo", attest=False):
    """Fictional rising sessions: used solely to exercise the validation path."""
    frames, day, previous = [], date(2026, 9, 1), 10.0
    while len(frames) < count:
        if day.weekday() < 5:
            closing, opening = round(previous * 1.01, 2), round(previous * 1.001, 2)
            at = day.isoformat() + "T15:00:00+08:00"
            provenance = {"disclaimer": "synthetic unittest fixture"}
            if attest:
                provenance["validation_evidence"] = {
                    "point_in_time": True, "calendar_complete": True, "survivorship_free": True,
                    "corporate_actions_handled": True, "source": "synthetic-test-only"}
            frames.append({"schema_version": 1, "source": source, "trading_date": day.isoformat(),
                "asof": at, "available_at": at, "coverage": {"complete": True},
                "market": {"limit_up_count": 70, "limit_down_count": 3, "broken_count": 10, "max_height": 5},
                "provenance": provenance, "stocks": [{"symbol": "600001.SH", "name": "虚构测试",
                    "price": closing, "open": opening, "prev_close": previous, "limit_up": round(previous * 1.1, 2),
                    "limit_down": round(previous * .9, 2), "quote_asof": at, "is_st": False, "is_new": False,
                    "suspended": False, "theme": "虚构测试题材", "board_count": 4,
                    "seal_money": 1e8, "max_seal_money": 1e8, "turnover": 1.5e9, "first_limit_time": "09:30",
                    "auction_amount": 8e7, "auction_asof": day.isoformat() + "T09:25:00+08:00"}]})
            previous = closing
        day += timedelta(days=1)
    return frames


class ValidationTests(unittest.TestCase):
    def run_validation(self, frames=None, **kwargs):
        return walk_forward(frames if frames is not None else history(), CFG,
                            kwargs.pop("grid", {"min_score": [65, 95]}), kwargs.pop("settings", SPEC), **kwargs)

    def test_test_intervals_do_not_overlap_and_purge_is_explicit(self):
        result = self.run_validation()
        self.assertEqual(len(result["folds"]), 3)
        for fold in result["folds"]:
            self.assertEqual(fold["status"], "tested")
            self.assertLess(fold["train_end"], fold["purged_dates"][0])
            self.assertLess(fold["purged_dates"][-1], fold["test_start"])
        for first, second in zip(result["folds"], result["folds"][1:]):
            self.assertLess(first["test_end"], second["test_start"])
        self.assertEqual(result["oos"]["test_sessions"], 12)

    def test_first_selection_is_unchanged_by_future_test_features(self):
        frames = history()
        original = self.run_validation(frames)
        changed = deepcopy(frames)
        for frame in changed[7:]:
            frame["stocks"][0].update(theme="未来修订", board_count=0, seal_money=0)
        other = self.run_validation(changed)
        self.assertEqual(original["folds"][0]["training_candidates"], other["folds"][0]["training_candidates"])
        self.assertEqual(original["folds"][0]["selected_config_hash"], other["folds"][0]["selected_config_hash"])
        self.assertNotEqual(original["input_hash"], other["input_hash"])

    def test_synthetic_returns_never_pass_evidence_gate(self):
        result = self.run_validation(history(attest=True))
        self.assertGreater(result["oos"]["linked_independent_fold_return"], 0)
        self.assertEqual(result["research_gate"], "insufficient_evidence")
        self.assertIn("synthetic_data_is_not_performance_evidence", result["data_issues"])
        self.assertFalse(result["live_ready"])

    def test_missing_provenance_is_explicit_even_for_imported_data(self):
        result = self.run_validation(history(source="imported"))
        self.assertEqual(result["research_gate"], "insufficient_evidence")
        self.assertIn("missing_data_attestation:point_in_time", result["data_issues"])
        self.assertIn("missing_data_attestation:survivorship_free", result["data_issues"])

    def test_integer_truth_is_not_accepted_as_data_evidence(self):
        frames = history(source="imported", attest=True)
        frames[0]["provenance"]["validation_evidence"]["point_in_time"] = 1
        result = self.run_validation(frames)
        self.assertFalse(result["checks"]["data_attestations_present"])

    def test_missing_held_mark_invalidates_test_and_research_gate(self):
        frames = history(source="imported", attest=True)
        frames[8]["stocks"][0]["open"] = None
        frames[8]["stocks"][0]["price"] = None
        result = self.run_validation(frames)
        self.assertFalse(result["folds"][0]["test"]["result_valid"])
        self.assertFalse(result["checks"]["valid_marks"])
        self.assertNotEqual(result["research_gate"], "candidate_for_forward_paper")

    def test_declarations_only_allow_forward_paper_consideration(self):
        result = self.run_validation(history(source="imported", attest=True))
        self.assertEqual(result["research_gate"], "candidate_for_forward_paper")
        self.assertFalse(result["live_ready"])
        self.assertTrue(all(result["checks"].values()))

    def test_cost_stress_replays_fees_and_reserves_terminal_exit_friction(self):
        result = self.run_validation()
        for fold in result["folds"]:
            self.assertGreater(float(fold["stress"]["total_fees"]), float(fold["test"]["total_fees"]))
        self.assertLess(result["cost_stress"]["linked_independent_fold_return"], result["oos"]["linked_independent_fold_return"])

    def test_too_short_history_is_insufficient_not_zero_risk_proof(self):
        result = walk_forward(history(4), CFG)
        self.assertEqual(result["folds"], [])
        self.assertFalse(result["checks"]["enough_folds"])
        self.assertIsNone(result["exploratory_daily_mean_interval"])
        self.assertEqual(result["research_gate"], "insufficient_evidence")

    def test_no_training_edge_does_not_fall_back_to_trading_defaults(self):
        result = self.run_validation(grid={"min_score": [100]})
        self.assertTrue(all(f["status"] == "no_training_candidate" for f in result["folds"]))
        self.assertEqual(result["oos"]["closed_trades"], 0)
        self.assertFalse(result["checks"]["all_folds_have_training_candidate"])

    def test_late_captured_training_cannot_be_used_for_test_selection(self):
        frames = history()
        for frame in frames[:6]:
            frame["available_at"] = "2026-10-01T15:00:00+08:00"
        result = self.run_validation(frames)
        self.assertEqual(result["folds"][0]["status"], "no_training_candidate")

    def test_protocol_and_bootstrap_are_reproducible_without_mutating_inputs(self):
        frames, cfg, grid, spec = history(), deepcopy(CFG), {"min_score": [65, 95]}, deepcopy(SPEC)
        original = deepcopy((frames, cfg, grid, spec))
        one = walk_forward(frames, cfg, grid, spec)
        two = walk_forward(frames, cfg, grid, spec)
        self.assertEqual(one, two)
        self.assertEqual((frames, cfg, grid, spec), original)

    def test_grid_cannot_search_risk_budgets_or_unbounded_combinations(self):
        for grid in ({"max_trade_risk": [.01]}, {"commission_rate": [0]}, {"min_score": []},
                     {"min_score": list(range(33))}, {"min_score": [True]}):
            with self.subTest(grid=grid), self.assertRaises(ValueError):
                self.run_validation(grid=grid)

    def test_invalid_settings_and_too_short_purge_are_rejected(self):
        for changes in ({"train_sessions": True}, {"test_sessions": 1}, {"stress_cost_multiplier": 1},
                        {"bootstrap_samples": 10}, {"min_folds": float("nan")}, {"unknown": 5}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.run_validation(settings={**SPEC, **changes})
        with self.assertRaises(ValueError):
            self.run_validation(grid={"max_holding_days": [3]})

    def test_cli_runs_offline_and_exports_explicit_insufficient_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "history.json"
            source.write_text(json.dumps(history(4)), encoding="utf-8")
            output = io.StringIO()
            with redirect_stdout(output):
                code = main(["validate", "--input", str(source), "--out", str(root / "output")])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["research_gate"], "insufficient_evidence")
            self.assertTrue((root / "output" / "validation.json").exists())


if __name__ == "__main__":
    unittest.main()
