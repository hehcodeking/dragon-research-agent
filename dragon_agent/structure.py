"""Board bands, relative rank, and pool-derived V2 structure — no order authority."""
from collections import Counter
import math
import re


WIDTH_10 = re.compile(r"(?:(?:600|601|603|605)\d{3}\.SH|(?:000|001|002|003)\d{3}\.SZ)\Z")
WIDTH_20 = re.compile(r"(?:(?:688|689)\d{3}\.SH|(?:300|301)\d{3}\.SZ)\Z")


def _finite(value, minimum=None, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if minimum is not None and value < minimum:
        return None
    if integer and int(value) != value:
        return None
    return int(value) if integer else value


def limit_band(symbol):
    text = str(symbol)
    if WIDTH_20.fullmatch(text):
        return "20cm"
    if WIDTH_10.fullmatch(text):
        return "10cm"
    return None


def in_research_universe(symbol):
    return limit_band(symbol) in ("10cm", "20cm")


def main_board(symbol):
    return limit_band(symbol) == "10cm"


def relative_leader_points(height, max_height, maximum=30):
    """Score 身位 relative to the market high board, not raw consecutive days."""
    if height is None or max_height is None or max_height < 1:
        return 0.0, "市场最高板或个股连板未知，无法定身位"
    if height < 1:
        return 0.0, "尚未形成连板身位"
    gap = max_height - height
    if gap < 0:
        return 0.0, "个股连板高于市场最高板，数据矛盾"
    if gap == 0:
        points = 0.8 * maximum if height >= 5 else maximum
        label = "市场最高板" + ("（高位，核按钮风险上升）" if height >= 5 else "")
        return points, label
    if gap == 1:
        return 22 / 30 * maximum, "次高板"
    if gap == 2:
        return 14 / 30 * maximum, "落后两板"
    return 4 / 30 * maximum, "非身位核心"


def ladder_label(heights):
    if not heights:
        return None
    uniq, mx = sorted(set(heights)), max(heights)
    has_mid = any(2 <= value <= mx - 1 for value in uniq)
    has_low = any(value <= 2 for value in uniq)
    if mx >= 4 and has_mid and has_low and len(uniq) >= 3:
        return "梯队完整"
    if mx >= 4 and has_mid:
        return "有高标+中位，但断层明显"
    if mx >= 3:
        return "只有单一高标"
    return "无梯队"


def market_position_label(height, max_height, theme_max=None):
    if height is None or max_height is None:
        return None
    if height == max_height:
        return "市场最高板"
    if theme_max is not None and height == theme_max and height < max_height:
        return "板块最高板但非市场高标"
    if height == max_height - 1:
        return "次高板"
    return "非身位核心"


def auction_amount_ratio_fraction(ratio):
    """Map R=auction/yesterday turnover to 0..1 using the V2 amount-ratio curve."""
    if ratio is None:
        return None
    if ratio < 0.005 or ratio > 0.06:
        return 0.0
    if ratio <= 0.01:
        return 1 / 6
    if ratio <= 0.02:
        return 3 / 6
    if ratio <= 0.03:
        return 5 / 6
    return 1.0


def build_previous_structure(merged, complete):
    """Summarise the full prior limit-up universe; truncated quote lists must not replace it."""
    heights, themes, theme_heights = [], Counter(), {}
    bands = Counter()
    if not isinstance(merged, dict):
        return {"complete": False, "universe_size": 0, "max_height": None,
                "theme_counts": {}, "theme_heights": {}, "band_counts": {}}
    for symbol, parts in merged.items():
        band = limit_band(symbol)
        if band:
            bands[band] += 1
        up = parts.get("up") if isinstance(parts, dict) else None
        if not isinstance(up, dict):
            continue
        height = _finite(up.get("continue_day_cnt"), 0, integer=True)
        if height is not None:
            heights.append(height)
        theme = up.get("limit_up_reason")
        if isinstance(theme, str) and theme.strip():
            themes[theme] += 1
            if height is not None:
                theme_heights.setdefault(theme, []).append(height)
    return {
        "complete": complete is True and bool(heights),
        "universe_size": len(merged),
        "max_height": max(heights) if heights else None,
        "theme_counts": dict(themes),
        "theme_heights": {key: sorted(values) for key, values in theme_heights.items()},
        "band_counts": dict(bands),
        "note": "结构来自上一交易日完整涨停池；报价截断名单不能替代全市场身位或题材家数",
    }


def select_watch_symbols(merged, limit):
    """Keep 10cm and 20cm ladders; do not fill the quota with main-board seals only."""
    if not isinstance(merged, dict) or type(limit) is not int or limit < 1:
        return []

    def sort_key(symbol):
        up = (merged.get(symbol) or {}).get("up") or {}
        height = _finite(up.get("continue_day_cnt"), 0, integer=True) or 0
        seal = _finite(up.get("seal_money"), 0) or 0
        return (-height, -seal, symbol)

    cm20 = sorted((s for s in merged if limit_band(s) == "20cm"), key=sort_key)
    cm10 = sorted((s for s in merged if limit_band(s) == "10cm"), key=sort_key)
    n20 = min(len(cm20), max(limit // 3, 1) if cm20 else 0, limit)
    picked = cm20[:n20]
    remaining = limit - len(picked)
    picked.extend(cm10[:remaining])
    if len(picked) < limit:
        extra = [s for s in cm20[n20:] + cm10[remaining:] if s not in picked]
        picked.extend(extra[: limit - len(picked)])
    return picked[:limit]


def derived_auction_factors(frame, stock, captured_iso):
    """Objective prior-pool facts only. Never invent qualitative leadership."""
    structure = frame.get("structure") if isinstance(frame.get("structure"), dict) else {}
    if structure.get("complete") is not True:
        return {}
    previous = stock.get("previous") if isinstance(stock.get("previous"), dict) else {}
    height = _finite(previous.get("board_count"), 0, integer=True)
    max_height = _finite(structure.get("max_height"), 0, integer=True)
    theme = stock.get("theme") if isinstance(stock.get("theme"), str) and stock.get("theme") else None
    counts = structure.get("theme_counts") if isinstance(structure.get("theme_counts"), dict) else {}
    ladders = structure.get("theme_heights") if isinstance(structure.get("theme_heights"), dict) else {}
    theme_heights = ladders.get(theme) if theme else None
    theme_max = max(theme_heights) if isinstance(theme_heights, list) and theme_heights else None
    source = str(frame.get("source")) + ":previous_limit_up_pool_structure"
    result = {}
    position = market_position_label(height, max_height, theme_max)
    if position:
        result["market_position"] = _derived(position, source, captured_iso)
    if theme and isinstance(counts.get(theme), int):
        result["theme_limit_count"] = _derived(counts[theme], source, captured_iso)
    label = ladder_label(theme_heights) if isinstance(theme_heights, list) else None
    if label:
        result["theme_ladder"] = _derived(label, source, captured_iso)
    return result


def _derived(value, source, captured_iso):
    return {"value": value, "source": source, "observed_at": captured_iso, "available_at": captured_iso}


def environment_ok(stage, groups):
    name, need, floor = (("市场情绪", 20, 8) if stage == "auction_0925"
                         else ("市场实时情绪", 15, 6))
    group = groups.get(name) if isinstance(groups, dict) else None
    if not isinstance(group, dict) or group.get("available_points", 0) < need:
        return None
    return group.get("score", 0) >= floor


def groups_by_category(scored):
    groups = scored.get("groups") if isinstance(scored, dict) else None
    if not isinstance(groups, list):
        return {}
    return {item.get("key"): item for item in groups if isinstance(item, dict) and item.get("key")}


def annotate_environment(stage, scored):
    """Mark a frozen V2 stage when market emotion is complete but too weak."""
    if not isinstance(scored, dict):
        return scored
    ok = environment_ok(stage, groups_by_category(scored))
    scored["environment_ok"] = ok
    if scored.get("vetoes"):
        return scored
    if ok is False:
        scored["status"] = "environment_blocked"
        scored["status_text"] = "市场情绪门禁未通过；个股高分不能单独放行"
        scored["grade"] = "环境不足"
    return scored


def governing_v2_stage(stages):
    """After 10:00 is frozen, that stage owns the watch decision. 9:25 cannot override it."""
    if not isinstance(stages, dict):
        return None, None
    intraday = stages.get("intraday_1000")
    if isinstance(intraday, dict):
        return "intraday_1000", intraday
    auction = stages.get("auction_0925")
    if isinstance(auction, dict):
        return "auction_0925", auction
    return None, None


def stage_can_promote(stage):
    return (isinstance(stage, dict) and stage.get("status") == "complete" and stage.get("complete") is True
            and not stage.get("vetoes") and isinstance(stage.get("score"), (int, float))
            and not isinstance(stage.get("score"), bool) and stage.get("score") >= 80
            and stage.get("environment_ok") is True)


def decide_watch_action(candidate, blocked=False):
    """V2 (plus hard vetoes) owns 重点观察. Feature diagnostics never promote."""
    if candidate.get("action") == "回避":
        candidate["recommendation_eligible"] = False
        return candidate
    stages = candidate.get("model_v2") if isinstance(candidate.get("model_v2"), dict) else {}
    auction, intraday = stages.get("auction_0925"), stages.get("intraday_1000")
    for stage in (auction, intraday):
        if isinstance(stage, dict) and stage.get("vetoes"):
            candidate.update(action="回避", recommendation_eligible=False)
            return candidate
    if (blocked or candidate.get("exclusions")
            or candidate.get("individual_quote_fresh") is False):
        candidate.update(action="等待确认", recommendation_eligible=False)
        return candidate
    _, stage = governing_v2_stage(stages)
    if isinstance(stage, dict) and (stage.get("status") == "environment_blocked" or stage.get("environment_ok") is False):
        candidate.update(action="等待确认", recommendation_eligible=False)
        return candidate
    if stage_can_promote(stage):
        candidate.update(action="重点观察", recommendation_eligible=True)
        return candidate
    candidate.update(action="等待确认", recommendation_eligible=False)
    return candidate


def _watch_sort_key(candidate):
    if not isinstance(candidate, dict):
        return (3, 0, 0, "")
    action_rank = {"重点观察": 0, "等待确认": 1, "回避": 2}.get(candidate.get("action"), 3)
    stages = candidate.get("model_v2") if isinstance(candidate.get("model_v2"), dict) else {}
    v2 = 0.0
    for key in ("intraday_1000", "auction_0925"):
        stage = stages.get(key)
        if isinstance(stage, dict) and isinstance(stage.get("score"), (int, float)):
            v2 = max(v2, float(stage["score"]))
    diagnostic = candidate.get("score") if isinstance(candidate.get("score"), (int, float)) else 0
    return (action_rank, -v2, -float(diagnostic), str(candidate.get("symbol") or ""))


def apply_watch_actions(report):
    """Rewrite watchlist actions after V2 evidence is attached."""
    if not isinstance(report, dict):
        return report
    blocked = report.get("blocked") is True
    for candidate in report.get("candidates", []):
        if not isinstance(candidate, dict):
            continue
        candidate.setdefault("diagnostic_score", candidate.get("score"))
        candidate["score_role"] = "feature_diagnostics"
        decide_watch_action(candidate, blocked=blocked)
    if isinstance(report.get("candidates"), list):
        report["candidates"] = sorted(report["candidates"], key=_watch_sort_key)
    summary = report.get("summary")
    if isinstance(summary, dict):
        summary["actions"] = dict(Counter(
            row.get("action") for row in report.get("candidates", []) if isinstance(row, dict)))
    report["watch_policy"] = {
        "owner": "model_v2",
        "diagnostics": "realtime_feature_scores",
        "promotion": "governing V2 stage complete score >= 80, environment verified, no veto, research gates passed",
        "governing_stage": "intraday_1000 after freeze, otherwise auction_0925",
        "execution_ready": False,
    }
    return report
