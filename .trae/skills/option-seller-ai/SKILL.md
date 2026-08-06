---
name: "option-seller-ai"
description: "期权卖方AI交易系统插件。包含期权卖方策略扫描、信号评估、回测引擎、参数优化器、多维风控矩阵、知识库增强、AI Agent监控、飞书通知等完整模块。当用户提及期权卖方策略、回测、参数优化、风控矩阵、知识库、AI Agent监控、短宽跨式策略、卖方选股、期权扫描时使用。"
---

# 期权卖方AI交易系统 (Option Seller AI)

基于天勤 TqSdk 的期权卖方AI交易系统，覆盖完整交易生命周期：扫描 → 信号融合 → 生命周期管理 → 多维风控 → Agent监控 → 飞书通知。

## 路由请求

根据用户问题类型，选择对应的参考文档：

1. 读 [references/system-overview.md](references/system-overview.md) 了解系统整体架构、模块依赖、运行模式
2. 读 [references/backtest-engine.md](references/backtest-engine.md) 了解回测引擎、参数优化器、数据下载器
3. 读 [references/risk-control.md](references/risk-control.md) 了解多维风控矩阵（Greeks聚合、集中度、情景分析、回撤控制等8大维度）
4. 读 [references/knowledge-base.md](references/knowledge-base.md) 了解知识库增强（交易经验沉淀、多维查询、学习报告）

## 系统架构

```
short_option_scanner.py  →  信号扫描（IV/Delta/Theta/Gamma/到期日）
signals.py               →  信号融合（进场信号评估）
lifecycle.py             →  交易生命周期管理
backtest_engine.py       →  历史回测引擎
parameter_optimizer.py   →  参数优化器（Grid Search）
risk_control.py          →  多维风控矩阵（8大维度）
knowledge_base.py        →  知识库增强
performance_analytics.py →  绩效分析
agents.py                →  AI Agent系统（巡检/监控/根因/自愈/配置/问答）
feishu_notify.py         →  飞书通知
trade_executor.py        →  交易执行（SIMNOW）
data_downloader.py       →  历史数据下载
main.py                  →  系统集成入口
```

## 运行模式

- `python main.py scan` — 仅扫描，输出排名
- `python main.py trade` — 扫描 + 信号评估 + 开仓建议
- `python main.py live` — 完整闭环（扫描 + 信号 + 开仓 + Agent + 飞书通知）
- `python main.py download` — 下载历史数据（回测前置）
- `python main.py backtest` — 历史回测 + 绩效报告 + 飞书推送

## 核心设计原则

1. **天勤原生**：所有行情/交易/数据使用 TqSdk 原生 API，不自行实现 Black-Scholes
2. **卖方策略**：Delta 0.15-0.30 OTM 期权卖方，短宽跨式（Short Strangle）
3. **多维风控**：8大维度风控 + 情景分析 + 综合评分
4. **知识沉淀**：自动收集交易记录/风控告警/Agent洞察，生成学习报告
5. **参数优化**：Grid Search 回测驱动，多指标综合评分（频率/夏普/年化/回撤/盈亏比/胜率）