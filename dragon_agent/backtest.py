"""Daily, next-observed-session-open replay; never routes real orders.

replay(snapshots, config=None) returns metrics, equity_curve, orders,
signal_audit, final_state, assumptions, warnings and result_valid. Decisions
come from the preceding snapshot's available_at. Later daily close, high, low,
volume, theme and ranking features are never used for an opening buy decision.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, time
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from collections import Counter

from .execution import PaperBroker, SH, ZERO, decimal, iso_date, money, timestamp
from .config import validate_config
from .sentiment import opening_capacity_lots, sentiment_audit


def _validate_frame(frame):
    if not isinstance(frame, dict) or type(frame.get("schema_version")) is not int or frame.get("schema_version") != 1:
        raise ValueError("Every frame must be a snapshot v1 dictionary")
    if frame.get("source") not in ("demo", "hithink", "imported"):
        raise ValueError("Invalid frame source")
    day = iso_date(frame.get("trading_date"))
    asof = timestamp(frame.get("asof"))
    available = timestamp(frame.get("available_at"))
    if asof.date() != day:
        raise ValueError("Snapshot asof/trading_date mismatch")
    if available < asof:
        raise ValueError("Snapshot available_at precedes asof")
    if asof.time().replace(tzinfo=None) < time(15, 0):
        raise ValueError("Daily replay requires a completed closing snapshot at/after 15:00")
    if not isinstance(frame.get("stocks"), list):
        raise ValueError("Snapshot stocks must be a list")
    seen = set()
    for row in frame["stocks"]:
        if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
            raise ValueError("Each stock must identify its symbol")
        if row["symbol"] in seen:
            raise ValueError("Duplicate stock in frame")
        seen.add(row["symbol"])
        for field in ("price", "open", "high", "low", "prev_close", "limit_up", "limit_down"):
            if row.get(field) is not None:
                decimal(row[field], field, positive=True)
        if row.get("volume") is not None:
            decimal(row["volume"], "volume", nonnegative=True)
    marks = frame.get("mark_quotes")
    if marks is not None:
        if not isinstance(marks, list):
            raise ValueError("mark_quotes must be a list")
        mark_seen = set()
        for row in marks:
            if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
                raise ValueError("Each mark quote must identify its symbol")
            if row["symbol"] in mark_seen:
                raise ValueError("Duplicate mark quote in frame")
            mark_seen.add(row["symbol"])
            for field in ("price", "open", "high", "low", "prev_close", "limit_up", "limit_down"):
                if row.get(field) is not None:
                    decimal(row[field], field, positive=True)
            if row.get("volume") is not None:
                decimal(row["volume"], "volume", nonnegative=True)
    return day, asof, available


def _quote_rows(frame):
    rows = [row for row in frame.get("stocks", []) if isinstance(row, dict)]
    seen = {row.get("symbol") for row in rows}
    extra = frame.get("mark_quotes") if isinstance(frame.get("mark_quotes"), list) else []
    for row in extra:
        if isinstance(row, dict) and row.get("symbol") not in seen:
            rows.append(row)
            seen.add(row.get("symbol"))
    return rows


def _open_quotes(frame, at):
    result = {}
    for row in _quote_rows(frame):
        if row.get("open") is None:
            continue
        result[row["symbol"]] = {
            "symbol": row["symbol"], "price": row["open"], "prev_close": row.get("prev_close"),
            "limit_up": row.get("limit_up"), "limit_down": row.get("limit_down"),
            "is_st": row.get("is_st"), "is_new": row.get("is_new"),
            "suspended": row.get("suspended"), "quote_asof": at.isoformat(),
        }
    return result


def _close_quotes(frame):
    return {row["symbol"]: row for row in _quote_rows(frame)}


def _safe_quantity(status, quote, weight, config, cap, theme):
    price = decimal(quote["price"], "open", positive=True)
    equity = decimal(status["equity"])
    cash = decimal(status["cash"])
    market_value = decimal(status["market_value"])
    # Conservative post-trade headroom; final checks belong to PaperBroker.
    slip = decimal(config.get("slippage_bps", 5), "slippage_bps", nonnegative=True) / 10000
    fee = decimal(config.get("commission_rate", .0003), "commission_rate", nonnegative=True)
    fee += decimal(config.get("transfer_fee_rate", .00001), "transfer_fee_rate", nonnegative=True)
    cushion = decimal(config.get("min_commission", 5), "min_commission", nonnegative=True) + 2
    fill = (price * (1 + slip)).quantize(Decimal(".01"), rounding=ROUND_UP)
    friction = fill * fee + fill - price
    positions = status["positions"]
    stock_cap = decimal(config["max_stock_weight"])
    theme_cap = decimal(config["max_theme_weight"])
    trade_cap = decimal(config["max_trade_risk"])
    risk_cap = decimal(config["max_portfolio_risk"])
    loss = decimal(config["stop_loss_pct"]) + decimal(config["gap_risk_buffer"])
    theme_value = sum((decimal(p["mark"]) * p["quantity"] for p in positions.values()
                       if p.get("theme") == theme), ZERO)
    existing_risk = sum((decimal(p["mark"]) * p["quantity"] * max(loss, decimal(p.get("risk_fraction", loss)))
                         for p in positions.values()), ZERO)
    limits = [
        (cash - cushion) / (fill * (1 + fee)),
        (equity * weight - cushion) / (fill * (1 + fee)),
        (equity * stock_cap - stock_cap * cushion) / (price + stock_cap * friction),
        (equity * cap - market_value - cap * cushion) / (price + cap * friction),
        (equity * theme_cap - theme_value - theme_cap * cushion) / (price + theme_cap * friction),
        (equity * trade_cap - (1 + trade_cap) * cushion) / (fill * loss + (1 + trade_cap) * friction),
        (equity * risk_cap - existing_risk - (1 + risk_cap) * cushion) / (fill * loss + (1 + risk_cap) * friction),
    ]
    return int((max(ZERO, min(limits)) / 100).to_integral_value(rounding=ROUND_DOWN)) * 100


def trade_statistics(orders):
    """FIFO realized P&L including both sides' fees; open trades stay separate."""
    lots, closed = {}, []
    for order in orders:
        if order["status"] != "filled":
            continue
        symbol, qty = order["symbol"], order["quantity"]
        if order["side"] == "buy":
            lots.setdefault(symbol, []).append({"quantity": qty, "entry_date": order["execution_date"],
                "unit_cost": (decimal(order["notional"]) + decimal(order["fees"])) / qty})
            continue
        remaining, cost = qty, ZERO
        entry_dates = []
        for lot in lots.get(symbol, []):
            take = min(remaining, lot["quantity"])
            if take:
                cost += take * lot["unit_cost"]
                entry_dates.append(lot["entry_date"])
                lot["quantity"] -= take
                remaining -= take
        if remaining or cost <= 0:
            raise ValueError("Sell fill cannot be matched to buy lots")
        pnl = decimal(order["notional"]) - decimal(order["fees"]) - cost
        closed.append({"symbol": symbol, "entry_date": min(entry_dates), "exit_date": order["execution_date"],
                       "quantity": qty, "entry_cost": str(money(cost)), "net_pnl": str(money(pnl)),
                       "net_return": float(pnl / cost), "exit_reason": order["signal_reason"]})
    wins = [decimal(t["net_pnl"]) for t in closed if decimal(t["net_pnl"]) > 0]
    losses = [decimal(t["net_pnl"]) for t in closed if decimal(t["net_pnl"]) < 0]
    n = len(closed)
    return closed, {"closed_trades": n, "win_rate": len(wins) / n if n else None,
                    "realized_net_pnl": str(money(sum((decimal(t["net_pnl"]) for t in closed), ZERO))),
                    "expectancy_cny": float(sum((decimal(t["net_pnl"]) for t in closed), ZERO) / n) if n else None,
                    "profit_factor": float(sum(wins, ZERO) / -sum(losses, ZERO)) if losses else None,
                    "payoff_ratio": float((sum(wins, ZERO) / len(wins)) / (-sum(losses, ZERO) / len(losses))) if wins and losses else None}


def replay(snapshots: list[dict], config: dict | None = None, *, continuous: bool = True,
           benchmark_cold_start: bool = False) -> dict:
    """Replay input order strictly; no inferred days, bars, prices or fills.

    One snapshot describes one observed daily session. Capture-time historical
    snapshots cannot retroactively trade: their available_at must precede the
    next observed session open. An invalid snapshot raises ValueError. Missing
    execution fields create audited skips, never demo-data substitution.

    ``continuous=True`` (default) keeps one paper account across sessions.
    ``continuous=False`` resets to a flat account at each session open, similar
    to walk-forward fold starts but still on one supplied timeline.
    """
    result = _replay_impl(snapshots, config, continuous=continuous)
    if benchmark_cold_start and continuous:
        cold = _replay_impl(snapshots, config, continuous=False)
        result["benchmark_cold_start"] = {
            "account_mode": cold["account_mode"],
            "metrics": cold["metrics"],
            "result_valid": cold["result_valid"],
        }
    return result


def replay_continuous(snapshots: list[dict], config: dict | None = None, **kwargs) -> dict:
    """Convenience alias for ``replay(..., continuous=True)``."""
    return replay(snapshots, config, continuous=True, **kwargs)


def _replay_impl(snapshots: list[dict], config: dict | None, *, continuous: bool) -> dict:
    from .strategy import analyze

    cfg = validate_config(config)
    if not isinstance(snapshots, list) or not snapshots:
        raise ValueError("replay requires a nonempty list of snapshots")
    frames = deepcopy(snapshots)
    validated = [_validate_frame(frame) for frame in frames]
    dates = [item[0] for item in validated]
    if any(right <= left for left, right in zip(dates, dates[1:])):
        raise ValueError("Snapshots must have unique, strictly increasing trading dates")
    for key, default in (("stop_loss_pct", .05), ("take_profit_pct", .15), ("trailing_stop_pct", .06)):
        if not ZERO < decimal(cfg.get(key, default), key) <= 1:
            raise ValueError(f"{key}: must be in (0, 1]")
    holding_limit = cfg.get("max_holding_days", 3)
    if isinstance(holding_limit, bool) or not isinstance(holding_limit, int) or holding_limit < 1:
        raise ValueError("max_holding_days: positive integer required")
    broker = PaperBroker(config=cfg)
    orders, curve, signal_audit, warnings, checkpoints = [], [], [], [], []
    pending, held_sessions, high_marks = [], {}, {}
    max_drawdown = ZERO
    stale_seen = False
    sources = sorted({frame["source"] for frame in frames})
    relay_audit, prior_candidates = [], []
    participation = cfg["max_auction_participation"]

    for index, frame in enumerate(frames):
        day, close_at, available_at = validated[index]
        day_string = day.isoformat()
        open_at = datetime.combine(day, time(9, 30), SH)
        if close_at < open_at:
            raise ValueError("Daily replay requires snapshot asof at/after session open")
        if index > 0 and not continuous:
            broker = PaperBroker(config=cfg)
            held_sessions, high_marks = {}, {}
            warnings.append(f"{day_string}: cold-start account reset; cross-session holdings not carried")
        if index:
            next_rows = {row["symbol"]: row for row in _quote_rows(frame)}
            for item in prior_candidates:
                row = next_rows.get(item["symbol"], {})
                open_price, prev_close = row.get("open"), row.get("prev_close")
                limit_up = row.get("limit_up")
                premium = None
                if (isinstance(open_price, (int, float)) and not isinstance(open_price, bool)
                        and isinstance(prev_close, (int, float)) and not isinstance(prev_close, bool)
                        and prev_close > 0):
                    premium = float(open_price) / float(prev_close) - 1
                locked = (isinstance(open_price, (int, float)) and isinstance(limit_up, (int, float))
                          and not isinstance(open_price, bool) and not isinstance(limit_up, bool)
                          and open_price >= limit_up)
                relay_audit.append({
                    "signal_date": item["signal_date"], "execution_date": day_string,
                    "symbol": item["symbol"], "board_count": item.get("board_count"),
                    "theme": item.get("theme"), "open_premium": premium,
                    "opened_at_limit_up": locked if open_price is not None else None,
                    "missing_next_open": open_price is None,
                })
            quotes = _open_quotes(frame, open_at)
            open_risk = broker.mark_market(quotes, day_string, open_at)
            checkpoints.append({"asof": open_at.isoformat(), "phase": "open", "equity": open_risk["equity"]})
            max_drawdown = max(max_drawdown, decimal(open_risk["drawdown"]))
            if "stale_position_marks" in open_risk["reasons"]:
                stale_seen = True
                warnings.append(f"{day_string}: missing/invalid held-symbol opening mark; previous mark retained and buys frozen")
            for ordinal, plan in enumerate(pending):
                symbol, side = plan["symbol"], plan["side"]
                order_id = f"replay:{plan['signal_date']}:{day_string}:{side}:{symbol}:{ordinal}"
                common = {"order_id": order_id, "symbol": symbol, "side": side,
                          "signal_date": plan["signal_date"], "signal_available_at": plan["available_at"],
                          "asof": open_at.isoformat(), "execution_date": day_string,
                          "signal_reason": plan["reason"], "target_weight": plan.get("target_weight")}
                reason = None
                status = broker.status()
                if timestamp(plan["available_at"]) >= open_at:
                    reason = "signal_not_available_before_next_session_open"
                elif symbol not in quotes:
                    reason = "missing_next_session_open"
                elif side == "buy" and symbol in status["positions"]:
                    reason = "already_held_no_pyramiding"
                elif side == "sell" and symbol not in status["positions"]:
                    reason = "position_already_closed"
                if reason:
                    orders.append({**common, "status": "skipped", "reason": reason, "fees": "0.00"})
                    continue
                if side == "sell":
                    qty = status["positions"][symbol]["sellable_quantity"]
                else:
                    qty = _safe_quantity(status, quotes[symbol], decimal(plan["target_weight"]), cfg,
                                         decimal(plan["exposure_cap"]), plan.get("theme"))
                if qty <= 0:
                    orders.append({**common, "status": "skipped", "reason": "no_affordable_lot_or_sellable_shares", "fees": "0.00"})
                    continue
                if side == "buy":
                    slip = decimal(cfg.get("slippage_bps", 5), "slippage_bps", nonnegative=True) / 10000
                    fill = (decimal(quotes[symbol]["price"], "open", positive=True) * (1 + slip)).quantize(
                        Decimal(".01"), rounding=ROUND_UP)
                    lots, cap_reason = opening_capacity_lots(
                        next_rows.get(symbol), day, participation, fill)
                    if cap_reason:
                        orders.append({**common, "status": "skipped", "reason": cap_reason, "fees": "0.00"})
                        continue
                    if lots <= 0:
                        orders.append({**common, "status": "skipped", "reason": "opening_capacity_insufficient",
                                       "fees": "0.00"})
                        continue
                    if qty > lots:
                        common["capacity_capped"] = True
                        common["capacity_lots"] = lots
                        qty = lots
                order = broker.submit(order_id, symbol, side, qty, quotes[symbol], open_at,
                                      exposure_cap=plan.get("exposure_cap"), theme=plan.get("theme"),
                                      max_entry_price=plan.get("max_entry_price"))
                orders.append({**order, **common})
                checkpoints.append({"asof": open_at.isoformat(), "phase": "order", "equity": broker.status()["equity"]})
                if order["status"] == "filled":
                    if side == "buy":
                        held_sessions[symbol] = 0
                        high_marks[symbol] = decimal(order["fill_price"])
                    else:
                        held_sessions.pop(symbol, None)
                        high_marks.pop(symbol, None)
                max_drawdown = max(max_drawdown, decimal(broker.status()["risk"]["drawdown"]))

        close_risk = broker.mark_market(_close_quotes(frame), day_string, close_at)
        state = broker.status()
        checkpoints.append({"asof": close_at.isoformat(), "phase": "close", "equity": state["equity"]})
        max_drawdown = max(max_drawdown, decimal(close_risk["drawdown"]))
        if state["stale_marks"]:
            stale_seen = True
            warnings.append(f"{day_string}: missing/invalid held-symbol close mark; equity includes stale prices")
        curve.append({"trading_date": day_string, "asof": close_at.isoformat(),
                      "equity": state["equity"], "cash": state["cash"], "market_value": state["market_value"],
                      "drawdown": close_risk["drawdown"], "daily_loss": close_risk["daily_loss"],
                      "stale_marks": list(state["stale_marks"]), "allow_entries": close_risk["allow_entries"],
                      "positions": {symbol: pos["quantity"] for symbol, pos in state["positions"].items()}})
        report = analyze(frame, cfg, now=available_at, historical=True)
        signal_audit.append({"trading_date": day_string, "available_at": available_at.isoformat(),
                             "blocked": bool(report.get("blocked", True)), "regime": deepcopy(report.get("regime", {})),
                             "eligible_symbols": [row["symbol"] for row in report.get("candidates", []) if row.get("eligible") is True]})
        prior_candidates = [{"symbol": row["symbol"], "signal_date": day_string,
                             "board_count": row.get("board_count"), "theme": row.get("theme")}
                            for row in report.get("candidates", []) if row.get("eligible") is True]
        pending = []
        regime = report.get("regime", {})
        valid_signal = report.get("blocked") is False
        cap = min(decimal(cfg.get("max_exposure", .6)), decimal(regime.get("exposure_cap", 0), "regime exposure_cap", nonnegative=True))
        for symbol, pos in state["positions"].items():
            held_sessions[symbol] = held_sessions.get(symbol, 0) + 1
            if symbol in state["stale_marks"]:
                continue
            mark = decimal(pos["mark"])
            high_marks[symbol] = max(high_marks.get(symbol, mark), mark)
            cost = decimal(pos["average_cost"])
            reasons = []
            if mark <= cost * (1 - decimal(cfg.get("stop_loss_pct", .05))): reasons.append("close_stop_loss")
            if mark >= cost * (1 + decimal(cfg.get("take_profit_pct", .15))): reasons.append("close_take_profit")
            if mark <= high_marks[symbol] * (1 - decimal(cfg.get("trailing_stop_pct", .06))): reasons.append("close_trailing_stop")
            if held_sessions[symbol] >= holding_limit: reasons.append("max_observed_holding_sessions")
            if valid_signal and regime.get("allow_entries") is False: reasons.append("regime_exit")
            if state["daily_halted"] or state["drawdown_halted"]: reasons.append("portfolio_risk_exit")
            if reasons:
                pending.append({"symbol": symbol, "side": "sell", "signal_date": day_string,
                                "available_at": available_at.isoformat(), "reason": ",".join(reasons)})
        if valid_signal and regime.get("allow_entries") is True and close_risk["allow_entries"]:
            signal_rows = {row["symbol"]: row for row in frame["stocks"]}
            for candidate in report.get("candidates", []):
                if candidate.get("eligible") is not True or candidate.get("symbol") in state["positions"]:
                    continue
                if signal_rows.get(candidate.get("symbol"), {}).get("price") is None:
                    warnings.append(f"{day_string}: candidate lacks a signal-time price; no entry plan generated")
                    continue
                weight = decimal(candidate.get("target_weight", 0), "target_weight", nonnegative=True)
                if weight <= 0:
                    continue
                if weight > 1:
                    raise ValueError("target_weight must be at most 1")
                pending.append({"symbol": candidate["symbol"], "side": "buy", "signal_date": day_string,
                                "available_at": available_at.isoformat(), "reason": "prior_available_snapshot_candidate",
                                "target_weight": float(weight), "exposure_cap": float(cap),
                                "theme": candidate.get("theme", signal_rows[candidate["symbol"]].get("theme")),
                                "max_entry_price": str(decimal(signal_rows[candidate["symbol"]]["price"]) *
                                                       (1 + decimal(cfg["max_entry_gap_pct"])))})

    state = broker.status()
    initial = decimal(state["initial_capital"])
    counts = {key: sum(order["status"] == key for order in orders) for key in ("filled", "rejected", "skipped")}
    closed_trades, trade_metrics = trade_statistics(orders)
    premiums = [row["open_premium"] for row in relay_audit if row["open_premium"] is not None]
    relay_metrics = {
        "observations": len(relay_audit),
        "priced_opens": len(premiums),
        "mean_open_premium": (sum(premiums) / len(premiums)) if premiums else None,
        "positive_open_premium_ratio": (sum(value > 0 for value in premiums) / len(premiums)) if premiums else None,
        "limit_up_open_ratio": (
            sum(row["opened_at_limit_up"] is True for row in relay_audit) / len(relay_audit)
            if relay_audit else None),
        "missing_next_open": sum(row["missing_next_open"] for row in relay_audit),
    }
    if pending:
        warnings.append("Final-session signals remain pending: no later supplied session exists")
    if len(frames) < 2:
        warnings.append("At least two sessions are required to observe a signal followed by a possible fill")
    assumptions = [
        "Research simulation only; no profit guarantee, live connection or real orders.",
        "Signals use prior snapshot available_at; each fills only at the immediately next supplied session open if strictly later.",
        "Input sessions are authoritative observed sessions; no exchange holiday calendar or missing sessions are inferred.",
        "Daily open is treated as observable at 09:30; explicit daily price limits and normal/ST/new/suspension flags must describe metadata known at that session open.",
        "A daily source captured later does not itself prove historical point-in-time availability; imported signal available_at must be independently supported.",
        "No opening buy at upper limit or opening sell at lower limit; no queue-position, intraday high/low or future daily-volume assumptions.",
        "Opening buys require auction_amount and auction_asof no later than 09:30; size is capped by max_auction_participation of that auction amount. Full-day volume is never used as opening capacity.",
        "Missing auction evidence skips the buy; it does not fall back to unlimited fills. Queue position, partial fills and intraday stop execution remain unmodeled.",
        "Entry themes and maximum entry prices are frozen from the prior signal, never inferred from the next close. Cross-day theme and loss budgets are rechecked after costs.",
        "Risk budgets use stop_loss_pct + gap_risk_buffer; these assumptions do not cap actual loss during gaps, T+1 or consecutive limit-downs.",
        "Buys require 100-share lots; T+1 is enforced by dated lots; costs and adverse tick-rounded slippage are configurable estimates.",
        "Stops, take-profit, trailing exits and risk exits are decided at daily close and attempted at the next supplied open; losses may exceed thresholds on gaps/limit-down days.",
        "Missing held-symbol marks retain the previous price, invalidate performance confidence, and freeze new entries.",
        "Final holdings are marked, not forcibly liquidated; hypothetical final exit costs are not deducted.",
        "Relay audit measures next-session open premium of prior eligible research names; it is not a fill or profit claim.",
        "Sentiment audit compares consecutive closing market counts and observed promotion of listed streak names; truncated lists are flagged and not extrapolated.",
        "Continuous replay keeps one paper account across sessions; cold-start replay resets flat at each session open.",
        "Walk-forward validate still uses independent cold folds with linked metrics, not one rolling account.",
        "Excess versus cash compares the paper equity path with holding cash; it is not alpha.",
    ]
    feedback_rows, feedback_metrics = sentiment_audit(frames)
    total_return = float(decimal(state["equity"]) / initial - 1)
    return {"schema_version": 1, "mode": "daily_paper_replay", "sources": sources,
            "account_mode": "continuous" if continuous else "cold_start",
            "result_valid": not stale_seen, "performance_interpretation": "illustrative; not validated profitability",
            "metrics": {"initial_capital": str(money(initial)), "final_equity": state["equity"],
                        "total_return": total_return,
                        "max_drawdown": float(max_drawdown), "total_fees": state["total_fees"],
                        "sessions": len(frames), "filled_orders": counts["filled"],
                        "rejected_orders": counts["rejected"], "skipped_orders": counts["skipped"],
                        "cash_baseline_return": 0.0,
                        "excess_vs_cash": total_return,
                        **trade_metrics},
            "equity_curve": curve, "orders": orders, "signal_audit": signal_audit,
            "equity_checkpoints": checkpoints,
            "closed_trades": closed_trades,
            "relay_audit": relay_audit, "relay_metrics": relay_metrics,
            "sentiment_audit": feedback_rows, "sentiment_metrics": feedback_metrics,
            "execution_diagnostics": dict(Counter(o["reason"] for o in orders if o["status"] != "filled")),
            "pending_signals": pending, "final_state": state,
            "assumptions": assumptions, "warnings": list(dict.fromkeys(warnings))}
