"""Cross-session sentiment diagnostics and opening auction capacity helpers.

Research context only; relay metrics and promotion rates are not alpha claims.
"""
from __future__ import annotations

import math
from datetime import time

from .execution import timestamp


def _market_int(market, key):
    if not isinstance(market, dict):
        return None
    value = market.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if int(value) != value:
        return None
    return int(value)


def _board_rows(frame):
    rows = frame.get("stocks") if isinstance(frame.get("stocks"), list) else []
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
            continue
        result[row["symbol"]] = row
    return result


def session_feedback(previous, current):
    previous_market = previous.get("market") if isinstance(previous.get("market"), dict) else {}
    current_market = current.get("market") if isinstance(current.get("market"), dict) else {}
    prev_up = _market_int(previous_market, "limit_up_count")
    curr_up = _market_int(current_market, "limit_up_count")
    limit_up_change = (curr_up - prev_up) if prev_up is not None and curr_up is not None else None

    previous_rows, current_rows = _board_rows(previous), _board_rows(current)
    promoted = broken_height = observed = 0
    for symbol, row in previous_rows.items():
        board = row.get("board_count")
        if isinstance(board, bool) or not isinstance(board, (int, float)) or not math.isfinite(board):
            continue
        prior_height = int(board)
        if prior_height < 1:
            continue
        observed += 1
        next_board = current_rows.get(symbol, {}).get("board_count")
        if next_board is None:
            continue
        if isinstance(next_board, bool) or not isinstance(next_board, (int, float)) or not math.isfinite(next_board):
            continue
        height = int(next_board)
        if height >= prior_height + 1:
            promoted += 1
        elif height < prior_height:
            broken_height += 1

    tracked_changes = promoted + broken_height
    observed_promotion_rate = (promoted / tracked_changes) if tracked_changes else None
    listed_with_height = sum(
        1 for row in previous_rows.values()
        if isinstance(row.get("board_count"), (int, float)) and not isinstance(row.get("board_count"), bool)
        and int(row["board_count"]) >= 1)
    universe_truncated = prev_up is not None and listed_with_height < prev_up

    return {
        "signal_date": previous.get("trading_date"),
        "execution_date": current.get("trading_date"),
        "limit_up_change": limit_up_change,
        "promoted": promoted,
        "broken_height": broken_height,
        "observed_streak_names": observed,
        "observed_promotion_rate": observed_promotion_rate,
        "universe_truncated": universe_truncated,
        "note": "名单内连板高度变化不能代表全市场晋级率；截断名单会低估扩散" if universe_truncated else None,
    }


def sentiment_audit(frames):
    rows = [session_feedback(frames[index], frames[index + 1]) for index in range(len(frames) - 1)]
    changes = [row["limit_up_change"] for row in rows if row.get("limit_up_change") is not None]
    rates = [row["observed_promotion_rate"] for row in rows if row.get("observed_promotion_rate") is not None]
    return rows, {
        "pairs": len(rows),
        "mean_limit_up_change": (sum(changes) / len(changes)) if changes else None,
        "mean_observed_promotion_rate": (sum(rates) / len(rates)) if rates else None,
        "truncated_pairs": sum(1 for row in rows if row.get("universe_truncated")),
        "disclaimer": "连续会话统计仅作研究上下文，不是收益预测或交易优势证明。",
    }


def _auction_amount(row):
    if not isinstance(row, dict):
        return None, None
    opening = row.get("opening")
    if isinstance(opening, dict):
        if opening.get("auction_amount") is not None:
            return opening.get("auction_amount"), opening.get("auction_asof")
    if row.get("auction_amount") is not None:
        return row.get("auction_amount"), row.get("auction_asof")
    auction = row.get("auction")
    if isinstance(auction, dict) and auction.get("auction_amount") is not None:
        return auction.get("auction_amount"), auction.get("asof")
    return None, None


def opening_capacity_lots(stock_row, session_day, participation, fill_price):
    amount, auction_asof = _auction_amount(stock_row)
    if amount is None:
        return None, "missing_opening_capacity"
    try:
        amount_value = float(amount)
    except (TypeError, ValueError):
        return None, "missing_opening_capacity"
    if amount_value <= 0:
        return 0, None
    if not auction_asof:
        return None, "missing_opening_capacity"
    try:
        stamp = timestamp(auction_asof)
    except ValueError:
        return None, "invalid_opening_capacity_asof"
    day = session_day.isoformat() if hasattr(session_day, "isoformat") else str(session_day)
    if stamp.date().isoformat() != day:
        return None, "invalid_opening_capacity_asof"
    if stamp.time().replace(tzinfo=None) > time(9, 30):
        return None, "invalid_opening_capacity_asof"
    try:
        price = float(fill_price)
    except (TypeError, ValueError):
        return 0, None
    if price <= 0:
        return 0, None
    max_notional = amount_value * float(participation)
    lots = int((max_notional / price) / 100) * 100
    return lots, None


def sentiment_feedback(prior_snapshots, current_snapshot, config):
    from .config import validate_config
    from .strategy import _regime, analyze

    cfg = validate_config(config)
    history = [snap for snap in (prior_snapshots or []) if isinstance(snap, dict)]
    disclaimer = "连续会话统计仅作研究上下文，不是收益预测或交易优势证明。"
    if not history:
        return {"sessions": 0, "note": "无连续历史快照，不提供情绪反馈", "disclaimer": disclaimer}

    regimes = []
    for snap in history:
        market = snap.get("market") if isinstance(snap.get("market"), dict) else {}
        regime = _regime(market, cfg)
        regimes.append({"trading_date": snap.get("trading_date"), "name": regime["name"],
                        "break_rate": regime["break_rate"], "allow_entries": regime["allow_entries"]})

    current_market = current_snapshot.get("market") if isinstance(current_snapshot.get("market"), dict) else {}
    current_regime = _regime(current_market, cfg)
    transition = None
    if regimes:
        previous = regimes[-1]
        if previous["name"] != current_regime["name"]:
            transition = {
                "from": previous["name"], "to": current_regime["name"],
                "hint": f"情绪状态由「{previous['name']}」转向「{current_regime['name']}」；需更多样本验证是否持续",
            }

    premiums = []
    height_feedback = {}
    chain = history + [current_snapshot]
    for index in range(len(chain) - 1):
        signal_snap, exec_snap = chain[index], chain[index + 1]
        report = analyze(signal_snap, cfg, now=signal_snap.get("available_at"), historical=True)
        next_rows = _board_rows(exec_snap)
        for row in report.get("candidates", []):
            if row.get("eligible") is not True:
                continue
            symbol = row["symbol"]
            quote = next_rows.get(symbol, {})
            open_price, prev_close = quote.get("open"), quote.get("prev_close")
            if (isinstance(open_price, (int, float)) and not isinstance(open_price, bool)
                    and isinstance(prev_close, (int, float)) and not isinstance(prev_close, bool) and prev_close > 0):
                premiums.append(float(open_price) / float(prev_close) - 1)
            height = row.get("board_count")
            if isinstance(height, bool) or not isinstance(height, (int, float)):
                continue
            bucket = height_feedback.setdefault(int(height), {"tracked": 0, "promoted": 0, "broken": 0, "missing": 0})
            bucket["tracked"] += 1
            next_height = quote.get("board_count")
            if next_height is None:
                bucket["missing"] += 1
            elif int(next_height) >= int(height) + 1:
                bucket["promoted"] += 1
            elif int(next_height) < int(height):
                bucket["broken"] += 1

    session_rows = [session_feedback(history[index], history[index + 1])
                    for index in range(len(history) - 1)]
    if history:
        session_rows.append(session_feedback(history[-1], current_snapshot))

    return {
        "sessions": len(history),
        "regime_history": regimes[-8:],
        "regime_transition": transition,
        "relay_premium": {
            "observations": len(premiums),
            "mean_open_premium": (sum(premiums) / len(premiums)) if premiums else None,
            "positive_ratio": (sum(value > 0 for value in premiums) / len(premiums)) if premiums else None,
        },
        "height_feedback": [
            {
                "board_count": height,
                "tracked": bucket["tracked"],
                "promotion_rate": bucket["promoted"] / bucket["tracked"] if bucket["tracked"] else None,
                "break_rate": bucket["broken"] / bucket["tracked"] if bucket["tracked"] else None,
                "missing_next_board": bucket["missing"],
            }
            for height, bucket in sorted(height_feedback.items())
        ],
        "session_feedback": session_rows[-3:],
        "disclaimer": disclaimer,
    }