# 回测引擎与参数优化器

## backtest_engine.py

### 核心功能
- 使用 `data_downloader.py` 下载的历史 CSV 数据逐日回放
- 逐日模拟：扫描 → 信号评估 → 开仓 → 持仓监控 → 平仓
- 不依赖实时 OpenVlab 数据，仅使用历史价格序列
- 所有计算基于实际历史价格，不实现 Black-Scholes（遵守红线规则）

### 数据结构
- `Trade`: 单笔交易记录（symbol/entry_price/exit_price/pnl/margin_used等）
- `BacktestResult`: 回测结果汇总（含权益曲线、交易明细）

### 关键方法

#### `run() -> BacktestResult`
1. 加载所有 CSV 数据
2. 获取共同交易日（所有合约都有数据的日期）
3. 逐日回放：
   - 检查持仓到期/平仓 (`_check_exits`)
   - 扫描新候选 (`scan_candidates`)
   - CALL/PUT 均衡选择（各取一半 TOP_N）
   - 评估并开仓 (`_evaluate_and_enter`)
   - 记录权益 (`_record_equity`)
4. 强制平仓所有未平仓持仓
5. 计算绩效指标

#### `_check_exits(date_str)`
- 止盈：盈利超过权利金的 PROFIT_TARGET_PCT
- 止损：亏损超过权利金的 STOP_LOSS_MULTIPLE 倍
- 到期：DTE <= 3 天

#### `_evaluate_and_enter(candidates, date_str)`
- 移除 iv_hv_ratio 过滤（回测中 iv_proxy 不准确）
- 仅依赖 win_rate(OTM距离) 作为主要过滤条件
- 按 MAX_POSITIONS 限制并发持仓

### 候选筛选逻辑
1. 从 CSV 数据中获取当日各合约价格
2. 计算 win_rate = (strike - price) / strike (简化的 OTM 安全边际)
3. 过滤条件：WIN_RATE_MIN <= win_rate <= WIN_RATE_MAX
4. 过滤条件：DTE_MIN <= expire_days <= DTE_MAX
5. 过滤条件：最小成交量、最小持仓量
6. 排序：annualized_return * win_rate (风险调整回报)
7. CALL/PUT 均衡：分别排序后各取一半 TOP_N

### 绩效指标
- 总收益率 / 年化收益率
- 夏普比率
- 最大回撤 / 回撤持续天数
- 胜率 / 盈亏比
- 单笔统计（平均盈亏/最大盈亏/持仓天数）

## parameter_optimizer.py

### 三级搜索空间

| 模式 | 参数数 | 组合数 | 说明 |
|------|--------|--------|------|
| quick | 5 | 3^5=243 | 仅最关键的参数 |
| coarse | 7 | 3^7=2187 | 默认搜索 |
| fine | 7 | 4-5^7 | 精细搜索 |

### 参数定义
- `DTE_MIN`: 最小到期天数 [3, 7, 14]
- `DTE_MAX`: 最大到期天数 [60, 90, 180]
- `WIN_RATE_MIN`: 最小胜率 [0.03, 0.05, 0.08]
- `WIN_RATE_MAX`: 最大胜率 [0.25, 0.35, 0.45]
- `STOP_LOSS`: 止损倍数 [1.5, 2.0, 3.0]
- `PROFIT_TARGET`: 止盈目标 [0.30, 0.50, 0.70]
- `MAX_POSITIONS`: 最大并发持仓 [5, 10, 15]

### 综合评分函数

评分维度（加权）：
- 交易频率 (20%) — 目标 200+ 笔交易满分
- 夏普比率 (20%) — 目标 2.0 满分
- 年化收益率 (20%) — 目标 20% 满分
- 最大回撤 (20%) — 5% 回撤满分，25% 回撤 0 分
- 盈亏比 (15%) — 目标 3.0 满分
- 胜率 (5%) — 目标 70% 满分

### 敏感度分析
对每个参数，固定其他参数取平均值，观察该参数变化对评分的影响。
输出：最佳值、分数范围、各值平均分。

## data_downloader.py

### 功能
- 使用 TqSdk DataDownloader 下载历史日线数据
- 期货主力合约 + 对应期权合约
- 均衡采样 CALL/PUT（每个标的 8 个 CALL + 7 个 PUT）
- 支持多品种（FG, MA, SA, TA, AG, AU, FU, RB, RU, M, I, EG, PP, L, SI, LC 等）