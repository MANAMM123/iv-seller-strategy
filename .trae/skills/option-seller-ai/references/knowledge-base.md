# 知识库增强

## 知识记录类型

### 1. TradeLesson (交易经验教训)
- 来源：生命周期中的交易记录 (TradingJournal)
- 内容：开仓/平仓价格、盈亏、持仓天数、退出原因
- 用途：事后分析、模式识别、策略优化

### 2. RiskEvent (风险事件)
- 来源：风控矩阵告警 (RiskControlMatrix)
- 内容：风险类别、级别、触发值、阈值
- 用途：风控回顾、规则优化、预警模式识别

### 3. MarketRegime (市场状态)
- 来源：运行期市场状态观察
- 内容：波动率水平、趋势方向、成交量特征
- 用途：市场环境分类、策略适应性分析

### 4. AgentInsight (Agent洞察)
- 来源：AI Agent 巡检/根因/自愈报告
- 内容：Agent 类型、发现问题、建议措施
- 用途：系统健康度评估、自动化运维

### 5. PerfSnapshot (绩效快照)
- 来源：绩效分析模块 (PerformanceAnalytics)
- 内容：日/周/月收益、回撤、夏普比率
- 用途：绩效跟踪、归因分析、报告生成

### 6. StrategyNote (策略笔记)
- 来源：手动录入或自动生成
- 内容：策略配置、参数调整、市场观察
- 用途：策略迭代记录、知识沉淀

## 数据收集

`collect_all()` 方法从所有模块收集数据：
1. 交易记录 → TradingJournal
2. 风控事件 → RiskControlMatrix
3. Agent 洞察 → AgentOrchestrator
4. 绩效快照 → PerformanceAnalytics
5. 市场状态 → PositionManager

## 多维查询

`query()` 支持以下过滤维度：
- `record_type`: 记录类型
- `days`: 最近 N 天
- `symbol`: 品种代码
- `tag`: 标签
- `keyword`: 关键字搜索

## 知识摘要

`generate_summary(days=7)` 生成最近 N 天的知识摘要：
- 各类型记录数量统计
- 盈亏分布和胜率
- 频繁交易品种
- 风险事件统计
- 关键洞察

## 存储

- 持久化存储：`knowledge_base.json`
- 自动保存：每次 collect_all 后自动保存
- 容量管理：保留最近 1000 条记录