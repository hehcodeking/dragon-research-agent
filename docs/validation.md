# 风险预算与滚动验证

`validate` 评价日线 `strategy.analyze`，不评价 V2 的 9:25/10:00 盘中决策。输入为按交易日严格递增的 Snapshot v1 数组，必须是至少 15:00 的完整收盘快照，逐股成交数据和持仓估值须符合原有门禁。

## 运行

```bash
./run.command demo --out reports/demo
./run.command validate --input reports/demo/history.json --out reports/validation-demo

./run.command --config config.example.json validate --input your-pit-history.json \
  --grid examples/validation-grid.json --settings examples/validation-settings.json \
  --out reports/validation
```

演示只有 12 个合成会话，默认协议至少需要 123 个会话，并需要实际产生足够已平仓交易。证据不足会导出明确结论，CLI 返回 0 表示报告成功生成，不表示验证通过；请读取 `research_gate` 和 `checks`。

## 选参和检验

固定滚动训练窗 60 会话 → 隔离 3 会话 → 检验 20 会话，随后移动 20 会话继续。检验窗口互不重叠，后来窗口可按真实时间使用此前已发生的资料训练；同一窗口的后续检验结果不参与当次选参。

隔离长度不能短于网格中最大的 `max_holding_days`。前一收盘可作为检验首日信号种子，但不属于当次训练。每个窗口的账户从空仓开始，没有跨窗口持仓；末期持仓估计退出费用但不伪造成交。链接窗口收益仅用于研究比较。独立的 `replay` 命令保持连续纸面账户，并报告相对现金超额；这与冷启动检验窗口不是同一口径。

最多 32 组参数，允许调整 `min_score`、`min_turnover`、`max_board_count`、`stop_loss_pct`、`take_profit_pct`、`trailing_stop_pct`、`max_holding_days`、`max_entry_gap_pct`。资金、费用、单笔/组合风险预算和硬仓位上限固定。重复组合去重，排序和并列选择保持确定性。

训练候选需要有效估值、至少 10 笔已平仓交易、正的扣除末期退出费用估计后的收益及低于固定回撤门限的回撤。目标为该净收益减回撤。无合格候选时窗口保持“无训练候选”，不默认换一个策略做后续交易。

所选参数冻结后，独立检验和压力分别重放。默认把佣金、最低佣金、卖出税、过户费、滑点乘二；零费率仍为零。这是压力情景，不是对真实税率的预测。大小不同的订单、取整和费用均重新计算。

## 数据证据

每个真实历史快照可增加：

```json
{
  "provenance": {
    "validation_evidence": {
      "point_in_time": false,
      "calendar_complete": false,
      "survivorship_free": false,
      "corporate_actions_handled": false,
      "source": "实际供应商、原始记录位置与处理方法"
    }
  }
}
```

示例故意为 false。只有有对应证据时才声明 true；缺失、null、1、字符串 true 均不通过。

- `point_in_time`：特征按当时首次可得值保存，时间证据可信；今天下载的历史修订值不能倒填。
- `calendar_complete`：区间与真实交易日历核对，不把漏采交易日当成休市。
- `survivorship_free`：不使用今天仍存续或今天已知的龙头名单筛掉过去失败/退市股票。
- `corporate_actions_handled`：持仓数量、现金、前收盘、价格限制和估值在公司行动区间一致；项目没有完整公司行动账本。无相关事件也需说明区间核验依据。
- `source`：能定位实际数据和处理证据，不写 API Key。

程序校验存在和类型，不能独立认证声明真实。`source=demo` 始终不能通过真实证据门禁；导入标签也不自动赋予真实性。候选范围与持仓行情应同时完整，漏掉持仓会使回放结果无效。

## 输出

`validation.json` 保存训练候选、所选配置、逐窗口样本外/压力指标、失败检查、输入和协议 SHA-256；`validation.md` 为中文阅读版。哈希便于复现，不证明内容真实，也不防止再次搜索参数。

默认筛选：至少 3 个窗口、30 笔已平仓交易，所有窗口有训练候选，估值有效，扣末期费用后模拟收益和压力收益为正，压力与普通已观察回撤低于预算，至少 60% 窗口为正。另提供循环移动块重采样的每日平均收益探索性区间，默认 1,000 次、5 会话块和固定种子；其下界为正也是研究筛选条件。

门限不是经过市场校准的盈利准入标准。短样本、参数搜索、依赖性、账户重置和市场状态变化限制区间解释；未实施 PBO/CSCV 或多重试验校正。看到样本外结果后改规则，需要新的最终留存数据。

`research_gate` 为“证据不足”“研究筛选未通过”或“可考虑前瞻模拟验证”。`live_ready=false` 始终成立。日线缺开盘容量、盘口排队和盘中止损，无法验证完整实盘收益。

## 账本兼容

买入可显式传入 `theme` 和 `max_entry_price`，也可从报价读取题材。回放使用前一个信号的题材和价格上限，不从下一日收盘标签选择。

```json
{
  "theme": "入场时核验的题材代理",
  "max_entry_price": 10.30,
  "exposure_cap": 0.35
}
```

门禁同时检查 `prev_close × (1 + max_entry_gap_pct)` 和显式上限，取更严者，包含不利滑点。已有持仓加仓不能改标签规避集中度。同一 ID 的显式题材、价格或仓位约束改变会报幂等冲突。

旧账本没有题材时暂停新增仓位，仍可在停牌、T+1、价格和时效门禁通过时减仓；不静默补齐历史题材。新增风险按成交后权益、已有持仓和费用复核。0.5%/1.5% 为假设亏损预算，不能保证实际亏损受限。
