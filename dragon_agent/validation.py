"""Chronological walk-forward research. Never validates or enables live trading.

Parameters are selected from training replays only. Test folds do not overlap;
each starts flat with one preceding close for its first possible opening signal.
Fold returns are linked for comparison, not claimed as one continuous account.
"""
from copy import deepcopy
from datetime import datetime, time
from decimal import ROUND_DOWN
import hashlib
import itertools
import json
import math
import random

from .backtest import _validate_frame, replay
from .config import validate_config
from .execution import SH, ZERO, decimal, money, timestamp

DEFAULT_SPEC = {
    "train_sessions": 60, "test_sessions": 20, "purge_sessions": 3,
    "min_folds": 3, "min_train_closed_trades": 10, "min_closed_trades": 30,
    "min_positive_fold_ratio": .6, "stress_cost_multiplier": 2.0,
    "bootstrap_samples": 1000, "bootstrap_block_sessions": 5, "random_seed": 42,
}
GRID_KEYS = {"min_score", "min_turnover", "max_board_count", "stop_loss_pct",
             "take_profit_pct", "trailing_stop_pct", "max_holding_days", "max_entry_gap_pct"}
EVIDENCE_KEYS = ("point_in_time", "calendar_complete", "survivorship_free", "corporate_actions_handled")


def _digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _spec(values):
    if values is not None and not isinstance(values, dict):
        raise ValueError("验证设置必须是对象")
    if set(values or {}) - set(DEFAULT_SPEC):
        raise ValueError("未知验证设置")
    spec = {**DEFAULT_SPEC, **(values or {})}
    for key, value in spec.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"验证设置 {key} 必须为有限数值")
        if key not in ("min_positive_fold_ratio", "stress_cost_multiplier"):
            if type(value) is not int or value < (0 if key == "random_seed" else 1):
                raise ValueError(f"验证设置 {key} 必须为整数且在有效范围内")
    if not 0 < spec["min_positive_fold_ratio"] <= 1 or not 2 <= spec["stress_cost_multiplier"] <= 10:
        raise ValueError("正收益窗口比例应在 (0,1]；成本压力倍数应在 [2,10]")
    if spec["train_sessions"] < 2 or spec["test_sessions"] < 2:
        raise ValueError("训练和检验窗口至少包含两个会话")
    if not 100 <= spec["bootstrap_samples"] <= 10000:
        raise ValueError("bootstrap_samples 应在 100..10000")
    return spec


def _configs(base, grid):
    if grid is not None and not isinstance(grid, dict):
        raise ValueError("参数网格必须为对象，每项为数值数组")
    grid = grid or {}
    if set(grid) - GRID_KEYS:
        raise ValueError("网格只能调整研究参数，资金、费用和风险预算必须固定")
    if any(not isinstance(v, list) or not v for v in grid.values()):
        raise ValueError("网格的每项必须为非空数组")
    if math.prod(len(v) for v in grid.values()) > 32:
        raise ValueError("参数组合不能超过 32，避免无限搜索")
    keys = sorted(grid)
    configs, seen = [], set()
    for values in itertools.product(*(grid[k] for k in keys)):
        cfg = validate_config({**base, **dict(zip(keys, values))})
        digest = _digest(cfg)
        if digest not in seen:
            seen.add(digest)
            configs.append(cfg)
    return configs


def _cost_stress(cfg, multiplier):
    stressed = dict(cfg)
    for key in ("commission_rate", "min_commission", "stamp_tax_rate", "transfer_fee_rate", "slippage_bps"):
        stressed[key] *= multiplier
    return validate_config(stressed)


def _summary(result, cfg):
    metrics = deepcopy(result["metrics"])
    # Estimate final exit friction without fabricating an executable liquidation.
    reserve = ZERO
    for pos in result["final_state"]["positions"].values():
        mark, qty = decimal(pos["mark"]), pos["quantity"]
        fill = (mark * (1 - decimal(cfg["slippage_bps"]) / 10000)).quantize(decimal(".01"), rounding=ROUND_DOWN)
        notional = money(fill * qty)
        reserve += (mark - fill) * qty
        reserve += money(max(decimal(cfg["min_commission"]), notional * decimal(cfg["commission_rate"])))
        reserve += money(notional * decimal(cfg["stamp_tax_rate"]))
        reserve += money(notional * decimal(cfg["transfer_fee_rate"]))
    metrics.update(result_valid=result["result_valid"], open_positions=len(result["final_state"]["positions"]),
                   estimated_exit_cost=str(money(reserve)),
                   return_after_exit_cost_estimate=float((decimal(metrics["final_equity"]) - reserve) /
                                                        decimal(metrics["initial_capital"]) - 1),
                   execution_diagnostics=result["execution_diagnostics"])
    return metrics


def _link(results, configs):
    capital, peak, drawdown = 1.0, 1.0, 0.0
    sessions, trades, pnl, returns = 0, 0, 0.0, []
    positives = 0
    for result, cfg in zip(results, configs):
        summary = _summary(result, cfg)
        initial = float(result["metrics"]["initial_capital"])
        for point in result["equity_checkpoints"]:
            linked = capital * float(point["equity"]) / initial
            peak = max(peak, linked)
            drawdown = max(drawdown, 1 - linked / peak)
        daily_equity = [float(p["equity"]) for p in result["equity_curve"]]
        daily_equity[-1] -= float(summary["estimated_exit_cost"])
        returns.extend(b / a - 1 for a, b in zip(daily_equity, daily_equity[1:]))
        ret = summary["return_after_exit_cost_estimate"]
        capital *= 1 + ret
        drawdown = max(drawdown, 1 - capital / peak)
        positives += ret > 0
        sessions += len(daily_equity) - 1  # Leading close is only a signal seed.
        trades += summary["closed_trades"]
        pnl += float(summary["realized_net_pnl"])
    return {"linked_independent_fold_return": capital - 1, "max_observed_drawdown": drawdown,
            "test_sessions": sessions, "closed_trades": trades,
            "realized_net_pnl_sum": round(pnl, 2),
            "positive_fold_ratio": positives / len(results) if results else None,
            "all_replays_valid": bool(results) and all(r["result_valid"] for r in results)}, returns


def _block_interval(returns, spec):
    if len(returns) < 2:
        return None
    generator = random.Random(spec["random_seed"])
    n, size = len(returns), min(spec["bootstrap_block_sessions"], len(returns))
    means = []
    for _ in range(spec["bootstrap_samples"]):
        sample = []
        while len(sample) < n:
            start = generator.randrange(n)
            sample.extend(returns[(start + k) % n] for k in range(size))
        means.append(sum(sample[:n]) / n)
    means.sort()
    return {"method": "circular moving blocks; exploratory, no multiple-testing correction",
            "block_sessions": size, "samples": spec["bootstrap_samples"],
            "lower_95": means[int(.025 * len(means))], "upper_95": means[int(.975 * len(means))],
            "mean_observed_daily_return": sum(returns) / n}


def walk_forward(snapshots, config=None, grid=None, settings=None):
    """Run fixed rolling train / purge / unseen test folds, with a cold account.

    Provenance declarations are required for a paper-research gate. They are
    caller attestations, not independent verification of any data provider.
    """
    cfg, spec = validate_config(config), _spec(settings)
    configs = _configs(cfg, grid)
    if spec["purge_sessions"] < max(c["max_holding_days"] for c in configs):
        raise ValueError("隔离会话数不能少于所有候选参数的最长持有会话数")
    stressed_configs = [_cost_stress(c, spec["stress_cost_multiplier"]) for c in configs]
    if not isinstance(snapshots, list) or not snapshots:
        raise ValueError("验证需要非空历史快照数组")
    frames = deepcopy(snapshots)
    validated = [_validate_frame(f) for f in frames]
    days = [v[0] for v in validated]
    if any(b <= a for a, b in zip(days, days[1:])):
        raise ValueError("历史会话必须唯一且严格递增")
    data_issues = set()
    for frame in frames:
        if frame["source"] == "demo":
            data_issues.add("synthetic_data_is_not_performance_evidence")
        evidence = frame.get("provenance", {}).get("validation_evidence", {}) if isinstance(frame.get("provenance"), dict) else {}
        if not isinstance(evidence, dict):
            evidence = {}
        for key in EVIDENCE_KEYS:
            if evidence.get(key) is not True:
                data_issues.add("missing_data_attestation:" + key)
        if not isinstance(evidence.get("source"), str) or not evidence["source"].strip():
            data_issues.add("missing_data_attestation:source")
        if not isinstance(frame.get("coverage"), dict) or frame["coverage"].get("complete") is not True:
            data_issues.add("incomplete_market_coverage")
    folds, tests, stresses, selected_configs, selected_stressed = [], [], [], [], []
    start = spec["train_sessions"] + spec["purge_sessions"]
    while start + spec["test_sessions"] <= len(frames):
        train_end = start - spec["purge_sessions"]
        train_start = train_end - spec["train_sessions"]
        train = frames[train_start:train_end]
        test_end = start + spec["test_sessions"]
        test_open = datetime.combine(days[start], time(9, 30), SH)
        fold = {"fold": len(folds) + 1, "train_start": days[train_start].isoformat(),
                "train_end": days[train_end - 1].isoformat(), "test_start": days[start].isoformat(),
                "test_end": days[test_end - 1].isoformat(),
                "purged_dates": [d.isoformat() for d in days[train_end:start]], "training_candidates": []}
        best = None
        for candidate_index, candidate_cfg in enumerate(configs):
            result = replay(train, candidate_cfg)
            summary = _summary(result, candidate_cfg)
            eligible = (result["result_valid"] and summary["closed_trades"] >= spec["min_train_closed_trades"]
                        and summary["max_drawdown"] < cfg["max_drawdown"]
                        and summary["return_after_exit_cost_estimate"] > 0
                        and all(timestamp(f["available_at"]) < test_open for f in train))
            objective = summary["return_after_exit_cost_estimate"] - summary["max_drawdown"] if eligible else None
            fold["training_candidates"].append({"candidate_index": candidate_index, "config_hash": _digest(candidate_cfg),
                                                  "eligible": eligible, "objective": objective, "metrics": summary})
            if eligible and (best is None or objective > best[0]):
                best = objective, candidate_index
        if best is None:
            fold.update(status="no_training_candidate", selected_config=None, test=None, stress=None)
        else:
            index = best[1]
            selected, stressed = configs[index], stressed_configs[index]
            # Purged prior close may seed the test signal, but never fit parameters.
            test_frames = frames[start - 1:test_end]
            result, pressure = replay(test_frames, selected), replay(test_frames, stressed)
            fold.update(status="tested", selected_config=deepcopy(selected), selected_config_hash=_digest(selected),
                        selected_candidate_index=index, test=_summary(result, selected), stress=_summary(pressure, stressed))
            tests.append(result)
            stresses.append(pressure)
            selected_configs.append(selected)
            selected_stressed.append(stressed)
        folds.append(fold)
        start = test_end
    aggregate, daily_returns = _link(tests, selected_configs)
    stress_aggregate, _ = _link(stresses, selected_stressed)
    interval = _block_interval(daily_returns, spec)
    checks = {
        "data_attestations_present": not data_issues,
        "enough_folds": len(folds) >= spec["min_folds"],
        "all_folds_have_training_candidate": bool(folds) and len(tests) == len(folds),
        "valid_marks": aggregate["all_replays_valid"] and stress_aggregate["all_replays_valid"],
        "enough_closed_trades": aggregate["closed_trades"] >= spec["min_closed_trades"],
        "positive_after_exit_cost_estimate": aggregate["linked_independent_fold_return"] > 0,
        "positive_under_cost_stress": stress_aggregate["linked_independent_fold_return"] > 0,
        "drawdown_within_budget": max(aggregate["max_observed_drawdown"], stress_aggregate["max_observed_drawdown"]) < cfg["max_drawdown"],
        "enough_positive_folds": (aggregate["positive_fold_ratio"] or 0) >= spec["min_positive_fold_ratio"],
        "exploratory_mean_lower_bound_positive": interval is not None and interval["lower_95"] > 0,
    }
    insufficient = (bool(data_issues) or not checks["enough_folds"] or not checks["enough_closed_trades"])
    status = "insufficient_evidence" if insufficient else ("candidate_for_forward_paper" if all(checks.values()) else "research_checks_failed")
    return {"schema_version": 1, "mode": "walk_forward_research", "sources": sorted({f["source"] for f in frames}),
            "research_gate": status, "live_ready": False,
            "settings": spec, "base_config": cfg, "candidate_configs": configs,
            "protocol_hash": _digest({"config": cfg, "grid": grid or {}, "settings": spec}),
            "input_hash": _digest(frames), "folds": folds, "oos": aggregate, "cost_stress": stress_aggregate,
            "exploratory_daily_mean_interval": interval, "checks": checks,
            "data_issues": sorted(data_issues), "failed_checks": [k for k, v in checks.items() if not v],
            "unused_tail_sessions": len(frames) - start if folds else len(frames),
            "assumptions": [
                "Fixed rolling training windows; selection objective = net return after estimated exit costs minus observed drawdown. Test data never chooses parameters.",
                "Training and test outcomes are separated by purge_sessions. Test windows do not overlap; the preceding close only seeds a causal signal.",
                "Every fold starts flat, ends marked, and reserves estimated exit costs. Linking independent fold returns is not a continuous account or a forced exit.",
                "Cost pressure multiplies commission, minimum commission, tax, transfer fees and slippage, then replays sizing and fills; zero assumptions remain zero.",
                "Historical availability, full trading calendar, delisted universe and corporate-action handling require source-backed caller attestations; these are not independently verified.",
                "Bootstrap interval is exploratory: selected trials, regime dependence and fold resets limit interpretation. It is not a corrected statistical proof of alpha.",
                "Daily replay cannot validate V2 auction/intraday evidence, opening liquidity, queues, partial fills or continuous cross-fold risk. Passing only permits consideration of prospective paper research.",
                "Filters and risk budgets are engineering assumptions, not calibrated guarantees of profitability. Retuning after reading OOS results spends that holdout.",
            ]}


def markdown_report(result):
    """Small human-readable companion to the complete JSON audit."""
    labels = {"insufficient_evidence": "证据不足", "research_checks_failed": "研究筛选未通过",
              "candidate_for_forward_paper": "可考虑前瞻模拟验证"}
    pct = lambda v: "—" if v is None else f"{v:.2%}"
    oos, pressure = result["oos"], result["cost_stress"]
    has_test = oos["test_sessions"] > 0
    lines = ["# 滚动样本外研究报告", "", f"结论：**{labels[result['research_gate']]}**。实盘就绪：否。", "",
             "本报告评价日线规则研究。收益为独立窗口模拟结果，不能据此断言稳定盈利。", "",
             "| 检查 | 结果 |", "|---|---:|",
             f"| 已规划 / 实际检验窗口 | {len(result['folds'])} / {sum(f['status'] == 'tested' for f in result['folds'])} |",
             f"| 实际检验会话 | {oos['test_sessions']} |",
             f"| 已平仓交易 | {oos['closed_trades']} |",
             f"| 链接独立窗口收益（含末期退出费用估计） | {pct(oos['linked_independent_fold_return'] if has_test else None)} |",
             f"| 成本压力收益 | {pct(pressure['linked_independent_fold_return'] if has_test else None)} |",
             f"| 最大已观察回撤 | {pct(oos['max_observed_drawdown'] if has_test else None)} |",
             f"| 正收益窗口比例 | {pct(oos['positive_fold_ratio'])} |", ""]
    if not has_test:
        lines.extend(["**尚未产生检验窗口：收益和回撤不具备评价意义，表中以 — 表示。**", ""])
    if "demo" in result["sources"]:
        lines.extend(["**含合成演示数据：不能作为真实业绩证据。**", ""])
    if result["data_issues"]:
        lines.extend(["数据缺口：", "", *["- " + key for key in result["data_issues"]], ""])
    lines.extend(["检查项：", "", *[f"- {'通过' if passed else '未通过'}：{key}"
                                      for key, passed in result["checks"].items()], "",
                  "| 窗口 | 训练区间 | 检验区间 | 状态 | 样本外收益 | 压力收益 | 平仓交易 |",
                  "|---|---|---|---|---:|---:|---:|"])
    for fold in result["folds"]:
        test, stress = fold["test"] or {}, fold["stress"] or {}
        lines.append(f"| {fold['fold']} | {fold['train_start']}～{fold['train_end']} | "
                     f"{fold['test_start']}～{fold['test_end']} | {fold['status']} | "
                     f"{pct(test.get('return_after_exit_cost_estimate'))} | "
                     f"{pct(stress.get('return_after_exit_cost_estimate'))} | {test.get('closed_trades', '—')} |")
    lines.extend(["", "每个窗口从空仓开始，前一收盘只用于首次信号。窗口之间没有连续账户持仓；末期费用为估计，未虚构平仓。", "",
                  "历史可得性、交易日完整性、退市样本和复权处理的声明需要原始来源支持，程序不能独立证明声明属实。", "",
                  "通过筛选也只支持继续前瞻模拟观察。Bootstrap 区间为探索性统计，未做多重参数搜索校正，不能证明投资优势。", "",
                  f"协议 SHA-256：`{result['protocol_hash']}`", "",
                  f"输入 SHA-256：`{result['input_hash']}`", ""])
    return "\n".join(lines)
