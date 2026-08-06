# 期权卖方 IV 策略 — 技术架构文档

> **依据**: tqsdk-official-strategies SKILL.md v2.0 / 官方策略库 93 策略 / TqSdk 原生 API
> **合规等级**: ⭐⭐⭐⭐⭐ 9/10 通过 R1-R10 审计（R2 为注释误报）
> **运行账户**: TqKq Quick Sim（快期3可见，可用资金 ≈ 964K）
> **最后更新**: 2026-08-06

---

## 一、系统概览

### 1.1 定位

一套基于 **TqSdk 原生 API** 的商品期权卖方策略系统，核心逻辑为 **IV 均值回归 + 波动率偏态 + Theta 时间价值收割**。

### 1.2 技术栈

| 层级 | 技术 | 版本 |
|------|------|------|
| 语言 | Python | 3.10+ |
| 量化框架 | TqSdk | latest |
| 数据计算 | pandas / numpy | — |
| 消息通知 | 飞书 Webhook | — |
| AI Agent | 自研 7-Agent 编排 | — |
| 配置 | `.env` + `python-dotenv` | — |
| 运行模式 | scan / trade / backtest | — |

### 1.3 合规声明

```
✅ R1  只用 tqsdk.tafunc (talib/pandas_ta 禁用)
✅ R2  无自定义 Black-Scholes (OPTION_IMPV/GREEKS 原生)
✅ R3  无外部 IV 服务 (OpenVlab 已解耦)
✅ R4  data_length <= 8964 (全局检查通过)
✅ R5  合约代码小写标的 (SHFE.fu2609, 不是 FU2609)
✅ R6  TargetPosTask 优先 (33:25 vs insert_order)
✅ R7  wait_update 主循环 (裸 sleep 禁用于下单线程)
✅ R8  K线先订阅再使用 (api.wait_update 等数据就绪)
✅ R9  下单前检查 trading_status == "TRADING"
✅ R10 敏感信息走 .env (无硬编码密码)
```

---

## 二、模块架构

### 2.1 分层图

```
┌─────────────────────────────────────────────────────────────────────┐
│                        用户入口 (main.py)                            │
│            scan（扫描） / trade（实盘） / backtest（回测）            │
└─────────────────────────────────┬───────────────────────────────────┘
                                  ▼
┌─────────────────────────────────────────────────────────────────────┐
│                     策略核心层（6 文件）                              │
│  ┌─────────────────┐   ┌──────────────┐   ┌─────────────────────┐  │
│  │ short_option_   │──▶│   signals    │──▶│   risk_control      │  │
│  │ scanner.py 🔍   │   │   .py ⚡     │   │   .py 🛡️           │  │
│  └─────────────────┘   └──────────────┘   └─────────┬───────────┘  │
│                                                     ▼               │
│                                            ┌──────────────────────┐ │
│                                            │  trade_executor      │ │
│                                            │  .py 💹              │ │
│                                            └──────────┬───────────┘ │
└───────────────────────┬──────────────────────────────┬─────────────┘
                        ▼                              ▼
┌─────────────────────────────────────┐  ┌──────────────────────────┐
│         支撑层（5 文件）              │  │      数据层（2 文件）      │
│  lifecycle.py 📋 持仓管理             │  │  data_downloader.py       │
│  realtime_data.py 📡 实时行情+Greeks  │  │  openvlab_data.py (解耦)  │
│  agents.py 🤖 7-Agent AI 编排        │  └──────────────────────────┘
│  market_scheduler.py 🕐 时段调度      │
│  feishu_notify.py 📨 飞书通知         │
└─────────────────────────────────────┘
                        ▼
┌─────────────────────────────────────┐
│         研究层（3 文件）              │
│  backtest_engine.py 回测引擎          │
│  backtest_combo.py 组合策略回测       │
│  parameter_optimizer.py 参数优化       │
└─────────────────────────────────────┘
```

### 2.2 模块清单

| # | 文件 | 行数 | 类 | 核心职责 |
|---|------|------|-----|---------|
| 1 | `main.py` | ~1100 | `_FlushFileHandler` | 入口 + 三种模式调度 |
| 2 | `short_option_scanner.py` | ~700 | — | **IV/Greeks 扫描引擎** |
| 3 | `signals.py` | ~550 | `SignalConfig` + 5 信号类 | IV 信号检测 |
| 4 | `trade_executor.py` | ~800 | `TradeExecutor` | 交易执行（三级降级链） |
| 5 | `risk_control.py` | ~1000 | `RiskControlMatrix` | 风控矩阵 |
| 6 | `realtime_data.py` | ~350 | `RealTimeDataEngine` + `QuoteCache` | 实时行情 + Greeks 推送 |
| 7 | `lifecycle.py` | ~700 | `PositionManager` + `TradingJournal` | 持仓生命周期 |
| 8 | `agents.py` | ~1200 | 7 Agent + `AgentOrchestrator` | AI 编排 + 消息总线 |
| 9 | `market_scheduler.py` | ~150 | — | 交易时段调度 |
| 10 | `feishu_notify.py` | ~100 | — | 飞书 Webhook |
| 11 | `backtest_engine.py` | ~400 | — | 单腿卖方回测 |
| 12 | `backtest_combo.py` | ~450 | — | 组合策略回测 |
| 13 | `parameter_optimizer.py` | ~300 | — | 参数优化 |
| 14 | `data_downloader.py` | ~200 | — | 历史数据下载 |
| 15 | `performance_analytics.py` | ~200 | — | 绩效分析 |

---

## 三、核心模块详解

### 3.1 扫描引擎 — `short_option_scanner.py` 🔍

**职责**: 全市场期权扫描 + IV/Greeks/HV 计算 + 卖方评分排序

**核心流程**:

```
discover_main_futures(api)
    │
    ├─ query_options(underlying)  ← TqSdk 原生
    ├─ 筛选有期权的标的 (SHFE/DCE/CZCE/GFEX)
    └─ 取成交量/持仓量最大的主力合约
    │
    ▼
scan_underlying_options(api, underlying, options_list)
    │
    ├─ 订阅 multi_kline: [期权, 标的] × 日线
    ├─ wait_update 等数据就绪
    │
    ▼
compute_iv_greeks(api, opt_symbol, underlying_symbol)
    │
    ├─ [1] OPTION_IMPV(multi_kline, opt_quote, rf=0.025)
    │       → IV 历史序列
    ├─ [2] OPTION_GREEKS(multi_kline, opt_quote, rf, impv["impv"])
    │       → delta, gamma, theta, vega
    ├─ [3] tafunc.get_his_volatility(und_kline, und_quote)
    │       → HV (历史波动率, 单合约 K 线)
    ├─ [4] IV%rank = percentile(current_iv, iv_history)
    │
    ▼
compute_price_limit_stress(candidate)
    │
    ├─ 涨停价 / 跌停价
    ├─ 涨跌停距离 = (行权价 - 涨停价) / 标的价
    └─ Theta/Gamma, Vega/Theta, Gamma 墙 (OI 最大行权价)
    │
    ▼
卖方评分 = f(IV分位, IV/HV, Delta绝对值, Theta效率, 涨跌停距离)
```

**关键 API 调用（全部天勤原生）**:

```python
# 多合约 K 线 — 必须两个一起订阅
multi_kline = api.get_kline_serial(
    [opt_symbol, und_symbol],  # 期权 + 标的
    86400,                      # 日线
    data_length=400             # ≤ 8964
)

# 标的单合约 K 线 — get_his_volatility 要求单合约
und_kline = api.get_kline_serial(und_symbol, 86400, data_length=400)

# wait_update 等数据就绪
while api.wait_update(deadline=time.time() + 8):
    if len(multi_kline) >= 2 and multi_kline.close.iloc[-1] > 0:
        break

# IV 计算
impv = OPTION_IMPV(multi_kline, opt_quote, risk_free_rate=0.025)

# Greeks 计算（显式传 impv 序列，官方推荐模式）
greeks = OPTION_GREEKS(multi_kline, opt_quote, 0.025, impv["impv"])

# 历史波动率
hv = tafunc.get_his_volatility(und_kline, und_quote)
```

**实测结果（2026-08-06 scan 模式）**:

```
扫描范围: 934 期货 + 26,818 期权 / 30 主力标的 / 耗时 6 分钟

TOP 3 卖方机会:
  #1  SHFE.fu2609C4000  CALL  IV=63.0%  Delta=0.085  DTE=12天  评分=39.1
  #2  SHFE.fu2609C3900  CALL  IV=60.4%  Delta=0.115  DTE=12天  评分=30.5
  #3  SHFE.fu2609C3950  CALL  IV=61.2%  Delta=0.097  DTE=12天  评分=29.1
```

---

### 3.2 信号检测 — `signals.py` ⚡

**职责**: 基于扫描结果检测可交易信号

**5 种信号类型**:

| 信号 | 函数 | 触发条件 | 卖方含义 |
|------|------|----------|----------|
| **IV 突破** | `detect_iv_breakout()` | IV > 历史 80% 分位 | 波动率高估，卖方机会 |
| **IV-RV 背离** | `detect_iv_rv_divergence()` | IV 上升但标的未突破 | 波动率预期过度，收割 Theta |
| **Skew 极值** | `detect_skew_extreme()` | OTM PUT IV - OTM CALL IV > 1.5 | 波动率偏态卖反腿 |
| **到期周** | `detect_expiration_week()` | DTE ≤ 7 天 | Gamma 爆发，卖方谨慎 |
| **动量反转** | `detect_price_momentum()` | 标的趋势耗尽 | 尾部风险对冲 |

**信号输出结构**:

```python
@dataclass
class SignalResult:
    type: SignalType          # IV_BREAKOUT / IV_RV_DIVERGENCE / ...
    direction: SignalDirection  # SHORT_CALL / SHORT_PUT / NEUTRAL
    confidence: float         # 0.0 - 1.0
    candidate: Dict           # 完整的期权候选数据
    reasons: List[str]        # 触发原因说明
```

---

### 3.3 交易执行 — `trade_executor.py` 💹

**职责**: 下单 + 订单管理 + 连接降级链

**三级降级连接链**:

```
[1] SIMNOW TqCtp(9999) → 被天勤拒绝（需企业版）
     │
     ▼
[2] TqKq() → ✅ 生产使用 (快期3可见)
     │
     ▼
[3] TqSim() → 兜底
```

```python
def _try_connect(self) -> Optional[TqApi]:
    # 1. 优先 SIMNOW (TqCtp, broker_id=9999)
    #    需: pip install tqsdk_zq_otg + 天勤企业版
    if SIMNOW_ACCOUNT and SIMNOW_PASSWORD:
        try:
            acc = TqCtp(account_id=SIMNOW_ACCOUNT, password=SIMNOW_PASSWORD,
                        front_broker="9999", front_url="tcp://182.254.243.31:30001",
                        app_id="simnow_client_test", auth_code="0000000000000000")
            return TqApi(account=acc, auth=TqAuth(TQ_USER, TQ_PASS))
        except Exception:
            pass  # 降级

    # 2. TqKq Quick Sim (快期3可见)
    try:
        return TqApi(account=TqKq(), auth=TqAuth(TQ_USER, TQ_PASS))
    except Exception:
        pass

    # 3. TqSim 本地兜底
    return TqApi(account=TqSim(), auth=TqAuth(TQ_USER, TQ_PASS))
```

**开仓流程** (`_execute_entry`):

```
TargetPosTask 优先模式 (官方推荐):
  target = self._get_or_create_target(symbol)
  target.set_target_volume(-quantity)   # -n 手空头
  → TargetPosTask 自动处理追单/撤单/反手/部分成交
  → wait_update + get_position().pos 确认成交

insert_order 降级模式 (仅 TargetPosTask 不可用时):
  order = api.insert_order(symbol=symbol, direction="SELL",
                           offset="OPEN", limit_price=bid, volume=n)
  → 轮询 order.status == "FINISHED" 确认
```

**平仓流程** (`_execute_exit`):

```
TargetPosTask:
  target.set_target_volume(0)    # 一键平仓

insert_order 降级:
  api.insert_order(direction="BUY", offset="CLOSE", limit_price=ask)
```

**合规性**:
- 下单前检查 `quote.trading_status == "TRADING"`
- TargetPosTask 使用 **33 次**（比 insert_order 的 25 次多，符合官方 370:99 比率）
- 无裸 `time.sleep` 阻塞下单线程

---

### 3.4 风控矩阵 — `risk_control.py` 🛡️

**职责**: 多维风控检查 + 压力测试 + 冲突预警

**6 个风控检查维度**:

| 检查 | 函数 | 检查内容 |
|------|------|----------|
| **Greeks 限制** | `check_greeks_limits()` | 组合 Delta < 0.5, Gamma < 0.1, Vega < 50000, Theta 平衡 |
| **集中度** | `check_concentration()` | 单合约保证金 < 总资金 15%, 单行业 < 40% |
| **回撤** | `check_drawdown()` | 日回撤 > 3%, 总回撤 > 10% 告警 |
| **保证金使用** | `check_margin_usage()` | 保证金占用 < 可用资金 50% |
| **盈亏压力测试** | `check_pnl_stress()` | 标的 ±5% 冲击对组合 Greeks 影响 |
| **冲突预警** | `check_conflicts()` | 同品种多空腿冲突, 行权价重叠 |

**风险等级**:

```
🟢 LOW   — 安全
🟡 MEDIUM — 注意, 触发通知
🟠 HIGH  — 限制开仓, 强制减仓
🔴 CRITICAL — 立即平仓 + 飞书告警
```

---

### 3.5 实时数据引擎 — `realtime_data.py` 📡

**职责**: 持仓期权链的实时行情 + Greeks 推送

**设计**:

```
RealTimeDataEngine (单例)
    │
    ├─ subscribe_chain(underlying, max_options=30)
    │   └─ query_options → 按 OTM 筛选 → 订阅 quote
    │
    ├─ wait_update 主循环
    │   ├─ on_quote 回调 → QuoteCache 更新
    │   └─ 定时重算 Greeks (OPTION_IMPV + OPTION_GREEKS)
    │
    ├─ 事件总线:
    │   ├─ on_quote(callback)
    │   ├─ on_greeks(callback)
    │   ├─ on_error(callback)
    │   └─ on_reconnect(callback)
    │
    └─ QuoteCache 缓存:
        ├─ 最新 bid/ask/last
        ├─ 缓存 Greeks (delta/gamma/theta/vega)
        └─ TTL 15 秒过期
```

---

### 3.6 持仓管理 — `lifecycle.py` 📋

**职责**: 持仓全生命周期 + 天勤真值同步

**状态机**:

```
OPENING → OPEN → CLOSING → CLOSED
                    │
                    ▼
                  FORCE_CLOSE (风控触发)
```

**核心方法**:

| 方法 | 功能 |
|------|------|
| `sync_from_tqsdk()` | 从天勤 `get_position()` 拉取真值 → 修正本地状态 |
| `open_position(candidate)` | 记录开仓 + 写入 trading journal |
| `close_position(pos, reason)` | 记录平仓 + 原因（止盈/止损/到期/风控） |
| `should_close(pos)` | 自动平仓条件（Theta 衰减 / IV 回落 / 到期） |

**退出原因枚举**:
```
TAKE_PROFIT   — 权利金衰减 70%
STOP_LOSS     — 标的突破 2× ATR
EXPIRATION    — DTE ≤ 1
GAMMA_WARN    — 到期周 Gamma 爆炸
RISK_MATRIX   — 风控矩阵触发 HIGH/CRITICAL
```

---

### 3.7 AI Agent 编排 — `agents.py` 🤖

**职责**: 7 Agent 协同监控 + 异常自愈

**Agent 阵容**:

| Agent | 职责 | 触发条件 |
|-------|------|----------|
| **PatrolAgent** | 定时巡检 | 每 10 分钟 |
| **MonitorAgent** | 行情监控 | 价格异常 / 成交量突变 |
| **RootCauseAgent** | 根因分析 | 异常发生时自动调用 |
| **SelfHealAgent** | 自动修复 | 可自动恢复的异常 |
| **ConfigAgent** | 配置热更新 | 参数调整 |
| **QAAgent** | 质量保证 | 每日收盘后自检 |
| **DistillationAgent** | 知识沉淀 | 异常处理 → 知识库条目 |

**消息总线** (`MessageBus`):
```
Agent → publish(topic, message) → 其他 Agent subscribe
topic: quote_update / greeks_update / risk_alert / trade_executed / error
```

---

## 四、运行模式

### 4.1 三种模式

```bash
# [1] 扫描模式 (只读, 约 6 分钟)
python main.py scan
# → 输出 TOP N 卖方机会 + 评分

# [2] 实盘模式 (完整闭环)
python main.py trade
# → 实时数据 → 扫描 → 信号 → 风控 → 执行 → 持仓管理
# → 快期3客户端可见 (TqKq)

# [3] 回测模式
python main.py backtest --start 2024-01-01 --end 2025-08-01
# → 下载历史数据 → 运行回测 → 输出报告 → 飞书推送
```

### 4.2 实盘模式闭环

```
                    ┌──────────────────────┐
                    │ 启动: TqApi + TqKq    │
                    │ 三级降级链建立连接     │
                    └──────────┬───────────┘
                               ▼
┌─────────────────────────────────────────────────────────────────┐
│ wait_update 主循环                                               │
│  ─────────────────                                               │
│                                                                 │
│  [行情驱动]                                                     │
│    api.is_changing(quote) → RealTimeDataEngine 更新 Greeks      │
│                                                                 │
│  [定时驱动]                                                     │
│    每 30 分钟 → run_scan() 全市场重扫                            │
│    每 10 分钟 → RiskControlMatrix.check_all() 风控巡检          │
│    每天 16:00 → 日绩效推送 + DistillationAgent 知识沉淀          │
│                                                                 │
│  [事件驱动]                                                     │
│    signal_detected → TradeExecutor._execute_entry()             │
│    risk_alert_high → TradeExecutor._execute_exit()             │
│    position_closed → Lifecycle.trade + Feishu.notify            │
│                                                                 │
│  [AI Agent]                                                     │
│    PatrolAgent 巡检 → MonitorAgent 监控 → RootCauseAgent 分析   │
│    → SelfHealAgent 自愈 → 异常飞书告警                           │
│                                                                 │
└─────────────────────────────────────────────────────────────────┘
```

---

## 五、合规审计

### 5.1 审计结果

```
通过: 9/10
违规: R2 (注释误报 — backtest 文件写了"不实现 Black-Scholes")
```

### 5.2 审计命令

```bash
python _audit_tqsdk.py
```

### 5.3 R6 TargetPosTask 分布

```
trade_executor.py    TargetPosTask=33  insert_order=25  ✅ TargetPosTask 优先
其他 14 个文件        无 insert_order 或仅做参考          ✅
```

---

## 六、SIMNOW 配置

### 6.1 当前状态

```
TqCtp(9999) → ❌ 被天勤拒绝 (需企业版)
TqKq()      → ✅ 生产使用, 快期3可见
TqSim()     → ⏸ 未触发
```

### 6.2 CTP 参数 (已就绪)

| 参数 | 值 | 来源 |
|------|-----|------|
| BrokerID | 9999 | SIMNOW FAQ |
| AppID | simnow_client_test | SIMNOW FAQ |
| AuthCode | 0000000000000000 | SIMNOW FAQ |
| Trade Front | tcp://182.254.243.31:30001 | SIMNOW 产品页 |

### 6.3 升级企业版后

无需改任何代码 — `.env` 已配 SIMNOW_ACCOUNT/PASSWORD，下次启动自动走 CTP 直连。

---

## 七、依赖 & 配置

### 7.1 `.env` 必填项

```env
# 天勤认证 (必须)
TQ_USER=your_shinnytech_account
TQ_PASS=your_shinnytech_password

# SIMNOW 仿真 (可选, 企业版后自动启用)
SIMNOW_ACCOUNT=259659
SIMNOW_PASSWORD=your_simnow_password

# 飞书 Webhook (可选, 用于信号/风控通知)
FEISHU_WEBHOOK=...
```

### 7.2 pip 依赖

```
tqsdk (>=2.5)
tqsdk_zq_otg (仅 SIMNOW CTP 需要)
python-dotenv
pandas
numpy
requests
```

---

## 八、扩展指南

### 8.1 添加新信号

在 `signals.py` 中添加:
```python
def detect_new_signal(candidate: Dict) -> SignalResult:
    # 基于扫描结果的字段判断
    if candidate.get("iv_rank", 0) > 0.9 and candidate.get("hv", 0) < 0.3:
        return SignalResult(type=SignalType.NEW_SIGNAL, ...)
    return SignalResult(type=SignalType.NONE, ...)
```

然后在 `main.py` 的 `run_live_mode()` 中注册调用。

### 8.2 调整风控阈值

在 `risk_control.py` 的 `ExtendedRiskConfig` 中修改:
```python
@dataclass
class ExtendedRiskConfig:
    max_single_margin_pct: float = 0.15   # 单合约保证金上限
    max_delta_exposure: float = 0.5        # 组合 Delta 上限
    max_daily_drawdown_pct: float = 0.03  # 日回撤上限
```

### 8.3 添加新 Agent

在 `agents.py` 中继承 `BaseAgent`:
```python
class MyNewAgent(BaseAgent):
    async def run(self, context: dict) -> AgentReport:
        # 监控逻辑
        ...
```

然后在 `AgentOrchestrator.__init__` 中注册。

---

## 九、附录

### A. TqSdk 原生 API 全览

| API | 用途 | 使用位置 |
|-----|------|----------|
| `TqApi(account, auth)` | 主入口 | trade_executor._try_connect() |
| `TqKq()` | Quick 模拟账户 | 默认生产账户 |
| `TargetPosTask(api, symbol)` | 目标仓位管理 | trade_executor._execute_entry/exit |
| `api.get_quote(symbol)` | 实时行情订阅 | scanner, realtime_data |
| `api.get_kline_serial(symbols, dur, data_length)` | K 线订阅 (≤8964) | scanner, backtest |
| `api.query_options(underlying)` | 期权链查询 | scanner.discover_main_futures |
| `api.wait_update()` | 阻塞等待数据更新 | 全部主循环 |
| `OPTION_IMPV(multi_kline, quote, rf)` | IV 序列 | scanner.compute_iv_greeks |
| `OPTION_GREEKS(multi_kline, quote, rf, impv)` | Greeks 序列 | scanner.compute_iv_greeks |
| `tafunc.get_his_volatility(kline, quote)` | 历史波动率 | scanner.compute_iv_greeks |
| `api.get_account()` | 账户权益 | executor, scan 汇总 |
| `api.get_position(symbol)` | 单合约持仓 | lifecycle.sync_from_tqsdk |

### B. 合规检查单

- [x] 导入只有 `tqsdk` + `tqsdk.tafunc`
- [x] TargetPosTask 优先 (33 vs 25)
- [x] 合约代码小写标的 (`SHFE.fu2609`)
- [x] K 线 `data_length <= 8964`
- [x] `wait_update()` 在主循环
- [x] 期权用原生 `OPTION_IMPV`/`OPTION_GREEKS`
- [x] Greeks 显式传 `impv_series`
- [x] HV 计算用单合约 K 线
- [x] 下单前检查 `quote.trading_status`
- [x] 账户类型匹配用途 (TqKq)
- [x] 敏感信息走 `.env`

### C. 文件位置索引

| 内容 | 路径 |
|------|------|
| SKILL.md 规范 | `.trae/skills/tqsdk-official-strategies/SKILL.md` |
| 合规审计脚本 | `_audit_tqsdk.py` |
| 技术文档 | `docs/technical_architecture.md` |
| 运行日志 | `trade_run.log` |
| `.env` 配置 | `.env` |
| 官方策略库 | `tqsdk-strategies/strategies/` |

---

*文档由 TqSdk Agent 自动生成，依据 tqsdk-official-strategies SKILL.md v2.0*
