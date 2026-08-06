# 系统整体架构

## 模块依赖关系

```
main.py (集成入口)
├── short_option_scanner.py  — 扫描引擎（天勤+OpenVlab）
│   ├── IV/HV比率计算
│   ├── Delta/Theta/Gamma/到期日筛选
│   └── 短宽跨式候选组合
├── signals.py               — 进场信号融合
│   ├── 信号类型：IV突破/背离/偏度/末日轮/异动
│   └── FusionResult 综合评分
├── lifecycle.py             — 交易生命周期
│   ├── PositionManager：开仓→持仓→平仓→空仓
│   ├── TradingJournal：交易日志
│   └── PositionState / ExitReason 枚举
├── backtest_engine.py       — 历史回测引擎
│   ├── 逐日回放（CSV历史数据）
│   ├── CALL/PUT均衡筛选
│   └── 绩效指标计算
├── parameter_optimizer.py   — 参数优化器
│   ├── Grid Search 三级搜索（quick/coarse/fine）
│   └── 多指标综合评分 + 敏感度分析
├── risk_control.py          — 多维风控矩阵
│   ├── 8大维度风控检查
│   ├── 情景分析压力测试
│   └── 综合风控评分
├── knowledge_base.py        — 知识库增强
│   ├── 5种知识记录类型
│   ├── 多维查询接口
│   └── 自动学习报告
├── performance_analytics.py — 绩效分析
│   ├── 日/周/月绩效快照
│   └── 日报生成
├── agents.py                — AI Agent系统
│   ├── PatrolAgent: 定时巡检
│   ├── MonitorAgent: 实时监控
│   ├── RootCauseAgent: 根因分析
│   ├── SelfHealAgent: 自愈
│   ├── ConfigAgent: 配置建议
│   └── QAAgent: 问答
├── feishu_notify.py         — 飞书通知
│   ├── 交易告警推送
│   ├── 日报推送
│   └── 风控告警推送
├── trade_executor.py        — 交易执行（SIMNOW）
├── data_downloader.py       — 历史数据下载
└── realtime_data.py         — 实时数据引擎
```

## 运行模式详情

### `python main.py scan`
- 调用 short_option_scanner 扫描所有可交易期权
- 计算 IV/HV、Delta、Theta、Gamma、年化收益率、到期日
- 按综合评分排序输出 TOP N 候选

### `python main.py trade`
- 扫描 + 评估 signals.py 中的进场信号
- 输出开仓建议（含风险提示）
- 不实际入场

### `python main.py live`
- 完整闭环流程
- 启动风控定时检查线程（每10分钟）
- 启动知识库收集线程（每30分钟）
- 启动 Agent 巡检线程（每60分钟）
- 对接飞书通知

### `python main.py backtest`
- 使用 history CSV 数据逐日回放
- 计算绩效指标：总收益率/年化/夏普/最大回撤/胜率/盈亏比
- 输出回测报告 JSON

## 配置参数

关键参数在 `backtest_engine.py` 中定义：

| 参数 | 说明 | 默认值 |
|------|------|--------|
| WIN_RATE_MIN | 最小胜率 | 0.05 |
| WIN_RATE_MAX | 最大胜率 | 0.35 |
| DTE_MIN | 最小到期天数 | 3 |
| DTE_MAX | 最大到期天数 | 180 |
| MAX_POSITIONS | 最大并发持仓 | 10 |
| STOP_LOSS_MULTIPLE | 止损倍数(权利金) | 1.5 |
| PROFIT_TARGET_PCT | 止盈目标(权利金比例) | 0.30 |
| INITIAL_CAPITAL | 初始资金 | 200,000 |
| POSITION_SIZE_PCT | 单笔仓位占比 | 10% |

## 品种保证金率

在 `PRODUCT_MARGIN_RATES` 中定义，包含：
- AG, AU, FU, RB, RU, BU (上期所)
- M, I, EG, PP, L, V (大商所)
- TA, MA, SA, FG, CF (郑商所)
- SI, LC (广期所)

每项包含：(投机保证金率, 套保保证金率, 合约乘数)