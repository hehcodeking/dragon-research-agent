# Internal module contract

Python 3.11+, standard library only. Paths rooted in this folder. Modules use plain JSON dictionaries with strict validation, ISO dates, timezone-aware Asia/Shanghai timestamps; money CNY, volume shares, percentage fields in percentage points. No silent real-to-demo fallback.

## Snapshot v1

`{schema_version:1, source:"demo"|"hithink"|"imported", trading_date:"YYYY-MM-DD", asof:"ISO timestamp", available_at:"ISO timestamp", coverage:{complete:bool, issues:[str]}, market:{limit_up_count:int|null, limit_down_count:int|null, broken_count:int|null, max_height:int|null}, stocks:[...], mark_quotes?:[...], provenance:{...}}`

Each stock: `symbol` full thscode, `name`, `price`, `prev_close`, `change_pct`, `turnover` (CNY), `turnover_pct`, `board_count`, `seal_money`, `max_seal_money`, `theme` (pool reason is only a proxy), `first_limit_time`, `is_st`, `is_new`, `suspended`, `quote_asof`, `limit_up`, `limit_down`. Optional/unavailable numbers and booleans must remain null. Values such as theme/board/seal come from limit-up pool and quote enrichment may be unavailable. Never infer missing ST/new as false. Preserve complete pool market counts, even if stocks are capped for quote enrichment. `coverage.complete` refers to all market pools, not quote availability. `available_at` cannot precede `asof`. Real historical pool availability is conservatively capture time unless independently recorded point-in-time data exist. Do not backdate capture availability. Research ranking covers 10cm main-board and 20cm ChiNext/STAR names. Only main-board `.SH` 600/601/603/605 or `.SZ` 000/001/002/003 supported for hypothetical execution; 20cm names may rank but stay execution-blocked.

## Adapter (owner: data agent)

`dragon_agent/data.py`: `HithinkClient(api_key=None, ...)`, `collect_snapshot(client, trading_date:str, max_symbols:int=30, extra_symbols=None) -> dict`, `credential_status() -> dict` (presence/source only), `load_snapshot(path) -> dict`, `save_json(path, value)`. `extra_symbols` only add quote-only `mark_quotes`; they never enter research ranking. Historical dates still cannot attach today's quotes. Class client offers `get(path, params=None)`, bounded retries/pagination. Document actual signature if different. Read credentials environment then documented user credential location without exposing values. Capture raw response evidence to optional local cache if useful. Tests in `tests/test_data.py`. Data adapter need not import strategy. No edits elsewhere.

## Strategy (owner: root)

`dragon_agent/strategy.py`: `analyze(snapshot, config=None, now=None, historical=False) -> dict`. Return report with regime, market stats, ranked candidates including reasons/exclusions, and research plans. No live orders. Configuration defaults in `config.py`. `report['candidates']` entries contain `symbol`, `name`, `score`, `eligible`, `reasons`, `exclusions`, `target_weight` (0..1), plus original feature fields. `report['regime']` contains `name`, `exposure_cap` (0..1), `allow_entries` bool. `report['blocked']` bool for structural/time/coverage failures. `historical=True` disables wall-clock stale check only, still rejects information available after decision asof; decisions use snapshot.available_at, preserve evidence.

## Simulation (owner: execution agent)

`dragon_agent/execution.py`: persistent `PaperBroker` API choose and document in module; main-board only, T+1, idempotent order IDs, cash/positions, fee/slippage, unknown limits reject, locked-board/suspension rejection, stale/future quotes validation, risk kill switch, max daily loss/max drawdown checks based on marked equity. Broker extension interface + disabled live adapter; no network order routing. Tests `tests/test_execution.py`.

`dragon_agent/backtest.py`: `replay(snapshots:list[dict], config:dict|None=None) -> dict`; import strategy lazily if necessary. Signals at snapshot available_at, fills strictly later on next provided session open. Snapshot stock optional OHLC fields `open`, `high`, `low`, `volume`; use next snapshot daily open as execution only, never next-day features to decide buys. Use explicit `limit_up`/`limit_down`, suspension and availability gates. Missing required execution fields skip, missing held symbol retains mark with explicit stale mark failure / block new buys. Liquidation exits for stop/trailing/max holding or regime, all based only on prior close then next open. Report equity curve, order audit, total return, max drawdown, fees, skipped counts, assumptions. This is daily replay only, no minute/backtest profitability claim. Independent frame validation if strategy unavailable. Demo fixtures root provides.

## Integration (owner: root)

## v0.5.0 watch-policy and structure additions

Realtime nine-factor scores are diagnostics only. `recommend_realtime` never emits `重点观察`. After V2 attach, `structure.apply_watch_actions` may promote a candidate only when the governing frozen stage is complete, score >= 80, `environment_ok` is true, no veto fired, and research exclusions are empty. After `intraday_1000` is frozen, that stage owns the watch decision; a stronger 9:25 score cannot override a weaker or incomplete 10:00 record. Paper execution remains main-board only.

## v0.6.0 capacity, sentiment and cash-baseline additions

Daily replay buys require `auction_amount` and `auction_asof` on the execution-session row, with asof on that date and no later than 09:30. Size is capped by `max_auction_participation` of auction amount only. Missing or late auction evidence skips the buy. Full-day volume is never used as opening capacity.

`replay(snapshots, config=None, *, continuous=True, benchmark_cold_start=False)` keeps one continuous paper account by default (`account_mode=continuous`). `--no-continuous` resets flat at each session open (`cold_start`). Optional `benchmark_cold_start` compares metrics to a cold-start replay on the same timeline. Reports `cash_baseline_return=0`, `excess_vs_cash`, and `sentiment_audit` from consecutive closing snapshots. Truncated research lists stay flagged. Walk-forward validate remains cold-start per window.

`analyze(..., prior_snapshots=None)` may attach `sentiment_feedback` and `regime.transition_hint`. `realtime --mark-symbols` / `--ledger` mirror `collect` mark-quote enrichment.

## v0.5.1 confirmation and mark-quote additions

`collect --mark-symbols` and an existing paper ledger can request extra current-day quotes into `snapshot.mark_quotes`. Replay uses those marks when a held or previously eligible name is absent from the next research list. Missing marks still stay missing; capacity is still not inferred from full-day volume.

`structure.py` supplies 10cm/20cm bands, relative board rank, previous-pool structure, and 20cm-aware watchlist truncation. V2 may auto-fill `market_position`, `theme_limit_count` and `theme_ladder` from a complete previous limit-up pool; qualitative leadership fields stay missing without attributed evidence.

`replay()` adds `relay_audit` / `relay_metrics` for next-session open premium of prior eligible names. This is not a fill model and must not use same-day close or full-day volume as opening capacity.

## v0.4.0 risk and validation additions

Research config adds `max_trade_risk=.005`, `max_portfolio_risk=.015`, `gap_risk_buffer=.02`, `max_entry_gap_pct=.03`. Risk budgets are fractions of equity under an explicit stop-plus-gap scenario, never guaranteed loss caps. Research target weights are floored, then the broker rechecks post-trade equity and costs.

`PaperBroker.submit(..., exposure_cap=None, theme=None, max_entry_price=None)` freezes entry theme and risk fraction. Buys without known themes reject; legacy unknown-theme holdings freeze new entries but permit valid liquidation. Explicit theme/price/exposure constraints participate in the idempotency fingerprint. Newly risk-flagged holdings may reduce risk when otherwise executable; suspension, T+1, stale/future quotes and lower-limit no-fill still apply.

`replay()` requires full closing snapshots at/after 15:00, freezes prior signal themes and entry ceilings, sizes with existing portfolio/theme/risk headroom, and adds `closed_trades`, realized trade metrics, `execution_diagnostics`, and opening/order/closing `equity_checkpoints`.

`validation.walk_forward(snapshots, config=None, grid=None, settings=None)` returns training-only parameter selection, purged nonoverlapping cold-account test folds, doubled-cost replays, terminal exit-cost estimates, exploratory block intervals, source-attestation checks and hashes. `validation.markdown_report(result)` generates a Chinese companion. The CLI `validate` saves validation.json/md; exit code 0 means the report was produced, not that the research gate passed. `live_ready` is always false. See docs/validation.md for exact limitations.

### Original integration ownership record

CLI, demo fixture, README, dashboard HTML generator, integration tests. Other agents send module API and limitations when complete. Avoid editing shared files except assigned files. Runtime Python `/Users/heh/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3`.
