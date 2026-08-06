---
name: "tqsdk-official-strategies"
description: "【强制调用】任何涉及 TqSdk / tqsdk / TqApi / TargetPosTask / insert_order / get_quote / get_kline_serial / 期权 Greeks / OPTION_IMPV / OPTION_GREEKS / wait_update / 期货/期权交易策略代码编写时，必须先调用本 Skill 获取官方规范。覆盖：新策略编写、旧代码修改、代码审查、Bug 修复。"
---

# TqSdk 官方策略编码规范（强制约束）

> **⚠️ 本 Skill 是工作区内所有 TqSdk 代码的唯一权威参考，每次写 TqSdk 代码前必须调用。**
> 所有代码必须严格遵循 `ringoshinnytech/tqsdk-strategies` 仓库的规范和模式。

---

## 🤖 快速调用方式

### 方式 A: 直接用 Agent 名（推荐）
在对话中说：**「用 TqSdk Agent 写一个期权卖方扫描策略」** 或 **「让 TqSdk Agent 审查 trade_executor.py」**
→ Agent 自动执行三层机制：加载规范 → 编写代码 → 自动审计

### 方式 B: 触发 Skill 路由
任何涉及 TqSdk 关键词的请求，Skill 自动加载。

### 方式 C: 手动运行审计
```bash
python _audit_tqsdk.py        # 审计全部核心文件
```

---

## 【强制前置步骤】写任何代码前必须执行

### Step 1: 触发 Skill 路由
任何涉及 TqSdk 的请求，AI 必须**先调用本 Skill** 再编写代码。触发关键词包括但不限于：
- 写 TqSdk 策略 / 改 TqSdk 代码 / 修 TqSdk Bug
- TargetPosTask / insert_order / get_quote / get_kline_serial / wait_update
- OPTION_IMPV / OPTION_GREEKS / Greeks / IV / 期权隐含波动率
- TqApi / TqSim / TqKq / TqAccount / 期货交易 / 期权交易
- 期货/期权策略、做空、卖方、扫描、回测

### Step 2: 输出依据声明
代码开头必须标注：
```
# 依据：tqsdk-official-strategies SKILL.md 第X章 / 官方策略 XXX.py 示例
```

### Step 3: 红线校验（写完代码后自动执行）
写完代码后，AI 自动运行合规审计：
```bash
python _audit_tqsdk.py
```
如果审计不通过，必须修复违规项再交付。

---

## 一、参考策略库

**本地路径**: `g:\0725\tqsdk-strategies\strategies\` — **93 个官方策略**

### 按类别索引（快速查找）

#### 📈 趋势跟踪类（18 个）
| 文件 | 名称 | 核心 API |
|------|------|----------|
| 01_double_ma.py | 双均线 | `TargetPosTask` + `tafunc.ma/crossup/crossdown` |
| 05_turtle_trading.py | 海龟交易 | `TargetPosTask` + `tafunc.donchian` |
| 15_donchian_channel.py | 唐奇安通道 | `TargetPosTask` |
| 16_aroon_trend.py | Aroon 趋势 | `TargetPosTask` |
| 20_hull_ma.py | Hull MA | `TargetPosTask` |
| 25_multiperiod_ma.py | 多周期均线 | `TargetPosTask` |
| 30_supertrend.py | 超级趋势 | `TargetPosTask` + `tafunc.atr` |
| 41_bullish_ma_arrangement.py | 多头均线排列 | `TargetPosTask` |
| 43_ma_crossover.py | 均线交叉 | `TargetPosTask` |
| 44_guppy_ma_trend.py | Guppy 均线 | `TargetPosTask` |
| 45_trend_filtered_rsi.py | 趋势过滤 RSI | `TargetPosTask` |
| 64_kama_adaptive_trend.py | KAMA 自适应趋势 | `TargetPosTask` |
| 66_chande_momentum_trend.py | Chande 动量趋势 | `TargetPosTask` |
| 90_trailing_atr_pyramid.py | ATR 追踪加仓 | `TargetPosTask` + 加仓逻辑 |
| 92_drawdown_guard_trend.py | 回撤保护趋势 | `TargetPosTask` + 风控 |
| 06_macd_trend.py | MACD 趋势 | `TargetPosTask` + `tafunc.macd` |
| 07_kdj_signal.py | KDJ 信号 | `TargetPosTask` + `tafunc.kdj` |
| 29_adx_trend_filter.py | ADX 趋势过滤 | `TargetPosTask` + `tafunc.adx` |

#### 🔄 均值回归类（10 个）
| 文件 | 名称 | 核心 API |
|------|------|----------|
| 03_rsi_mean_reversion.py | RSI 均值回归 | `TargetPosTask` + `tafunc.rsi` |
| 11_mean_reversion_zscore.py | Z-Score 回归 | `TargetPosTask` |
| 17_stochastic_rsi.py | Stochastic RSI | `TargetPosTask` |
| 18_bollinger_mean_reversion.py | 布林回归 | `TargetPosTask` + `tafunc.boll` |
| 31_vwap_mean_reversion.py | VWAP 回归 | `TargetPosTask` |
| 33_boll_mean_reversion.py | 布林回归(2) | `TargetPosTask` |
| 42_bollinger_mean_reversion.py | 布林回归(3) | `TargetPosTask` |
| 69_intraday_vwap_band_reversion.py | VWAP 带回归 | `TargetPosTask` |
| 70_rsi_divergence_reversal.py | RSI 背离反转 | `TargetPosTask` |
| 74_mfi_money_flow_reversal.py | MFI 资金流反转 | `TargetPosTask` |

#### 💥 突破类（12 个）
| 文件 | 名称 | 核心 API |
|------|------|----------|
| 02_boll_breakout.py | 布林突破 | `TargetPosTask` |
| 04_dual_thrust.py | Dual Thrust | `TargetPosTask` |
| 08_cci_breakout.py | CCI 突破 | `TargetPosTask` |
| 09_atr_stop_loss.py | ATR 止损 | `TargetPosTask` + 止损 |
| 10_momentum_breakout.py | 动量突破 | `TargetPosTask` |
| 13_opening_range_breakout.py | 开盘区间突破 | `TargetPosTask` |
| 19_atr_channel_breakout.py | ATR 通道突破 | `TargetPosTask` |
| 24_r_breaker.py | R-Breaker | `TargetPosTask` |
| 28_volatility_breakout.py | 波动率突破 | `TargetPosTask` |
| 34_vwap_breakout.py | VWAP 突破 | `TargetPosTask` |
| 57_adaptive_volatility_breakout.py | 自适应波动突破 | `TargetPosTask` |
| 69_range_expansion_index.py | 区间扩张指数 | `TargetPosTask` |

#### 📊 网格 & 做市类（3 个）
| 文件 | 名称 | 核心 API |
|------|------|----------|
| 12_grid_trading.py | 网格交易 | `insert_order`（网格需要多空挂单） |
| 53_market_maker_hedge.py | 做市商对冲 | `insert_order` + OOP 多品种 |
| 54_multi_asset_long_short_hedge.py | 多资产对冲 | `TargetPosTask` / `insert_order` |

#### 🧮 多因子 & 组合类（12 个）
| 文件 | 名称 | 核心 API |
|------|------|----------|
| 27_multi_factor_ranking.py | 多因子排名 | `TargetPosTask` + 排名 |
| 46_multi_factor.py | 多因子综合 | `TargetPosTask` |
| 48_sector_rotation_multi_factor.py | 板块轮动多因子 | `TargetPosTask` |
| 49_mean_variance_portfolio.py | 均值方差组合 | `TargetPosTask` |
| 55_momentum_value_factor_composite.py | 动量价值复合 | `TargetPosTask` |
| 56_cross_section_multi_factor_ranking.py | 截面多因子排名 | `TargetPosTask` |
| 59_vol_momentum_composite.py | 波动动量复合 | `TargetPosTask` |
| 60_cross_section_ml_ranking.py | ML 截面排名 | `TargetPosTask` |
| 61_statistical_arbitrage.py | 统计套利 | `TargetPosTask` |
| 62_macro_factor_rotation.py | 宏观因子轮动 | `TargetPosTask` |
| 79_cross_section_risk_parity.py | 截面风险平价 | `TargetPosTask` |
| 82_liquidity_adjusted_momentum.py | 流动性调整动量 | `TargetPosTask` |

#### 🛡️ 对冲 & 价差类（10 个）
| 文件 | 名称 | 核心 API |
|------|------|----------|
| 47_cross_market_hedge.py | 跨市场对冲 | `TargetPosTask` / `insert_order` |
| 50_volatility_skew.py | 波动率偏态 | `insert_order`（期权/价差） |
| 51_term_structure.py | 期限结构 | `TargetPosTask` |
| 54_multi_asset_long_short_hedge.py | 多资产多空对冲 | `TargetPosTask` |
| 63_cross_industry_chain_hedge.py | 跨产业链对冲 | `TargetPosTask` |
| 84_calendar_spread_momentum.py | 日历价差动量 | `insert_order`（价差腿） |
| 85_crack_spread_monitor.py | 裂解价差监控 | `insert_order` |
| 86_intercommodity_ratio_reversion.py | 商品比率回归 | `TargetPosTask` |
| 87_pairs_beta_neutral.py | Beta 中性配对 | `TargetPosTask` |
| 88_cointegration_residual_breakout.py | 协整残差突破 | `TargetPosTask` |

#### 🧠 AI & 高级（14 个）
| 文件 | 名称 | 核心 API |
|------|------|----------|
| 52_multi_factor_ai_prediction.py | AI 多因子预测 | `TargetPosTask` + sklearn |
| 58_money_flow_rotation.py | 资金流轮动 | `TargetPosTask` |
| 65_fractal_dimension_breakout.py | 分形维度突破 | `TargetPosTask` |
| 67_squeeze_channel_breakout.py | 挤压通道突破 | `TargetPosTask` |
| 68_range_expansion_index.py | 区间扩张指数 | `TargetPosTask` |
| 71_boll_percent_b_reversion.py | 布林 %B 回归 | `TargetPosTask` |
| 72_volatility_contraction_reversion.py | 波动率收缩回归 | `TargetPosTask` |
| 73_atr_normalized_zscore.py | ATR 归一化 Z 分 | `TargetPosTask` |
| 75_volume_profile_value_area.py | 成交量分布价值区 | `TargetPosTask` |
| 76_open_interest_momentum.py | 持仓量动量 | `TargetPosTask` |
| 77_turnover_rate_breakout.py | 换手率突破 | `TargetPosTask` |
| 78_negative_volume_index.py | 负成交量指数 | `TargetPosTask` |
| 80_momentum_carry_composite.py | 动量 Carry 复合 | `TargetPosTask` |
| 81_term_structure_momentum_rotation.py | 期限结构动量轮动 | `TargetPosTask` |

#### 🎛️ 风控 & 仓位管理（6 个）
| 文件 | 名称 | 核心 API |
|------|------|----------|
| 83_regime_switching_allocation.py | 体制切换配置 | `TargetPosTask` |
| 89_time_window_breakout.py | 时间窗口突破 | `TargetPosTask` |
| 90_trailing_atr_pyramid.py | ATR 追踪加仓 | `TargetPosTask` |
| 91_volatility_target_position.py | 波动率目标仓位 | `TargetPosTask` |
| 92_drawdown_guard_trend.py | 回撤保护趋势 | `TargetPosTask` |
| 93_adaptive_position_sizing.py | 自适应仓位 | `TargetPosTask` |

---

## 二、TargetPosTask vs insert_order — 官方数据验证

> **关键结论：官方策略库中 TargetPosTask 是绝对主流。**
> - `TargetPosTask`: 370 次出现（每个策略平均 4 次）
> - `insert_order`: 99 次出现（主要在网格/价差/期权做市等少数复杂场景）

### 何时用什么

| 场景 | 推荐 | 原因 |
|------|------|------|
| 普通期货多空 | ✅ `TargetPosTask` | 自动处理追单/撤单/反手/部分成交 |
| 多品种组合 | ✅ `TargetPosTask` × N | 每个合约独立一个 TargetPosTask |
| 期权卖方（单腿） | ✅ `TargetPosTask` | 期权单腿也是标准合约 |
| 网格/挂单 | ⚠️ `insert_order` | 需要同时多空挂单 |
| 期权价差/组合 | ⚠️ `insert_order` | 腿间需要 OCO 或精确价差控制 |
| 手动控制撤单时机 | ⚠️ `insert_order` | TargetPosTask 自动撤单不可控 |

### TargetPosTask 标准模式（官方 01_double_ma.py 骨架）

```python
from tqsdk import TqApi, TqAuth, TqSim, TargetPosTask
from tqsdk.tafunc import ma, crossup, crossdown

def main():
    api = TqApi(account=TqSim(), auth=TqAuth("YOUR_ACCOUNT", "YOUR_PASSWORD"))
    kline = api.get_kline_serial("SHFE.rb2510", 3600, data_length=100)
    target_pos = TargetPosTask(api, "SHFE.rb2510")  # 在循环外创建

    while True:
        api.wait_update()
        if not api.is_changing(kline):
            continue

        ma_s = ma(kline.close, 5)
        ma_l = ma(kline.close, 20)

        if crossup(ma_s, ma_l).iloc[-1]:
            target_pos.set_target_volume(1)   # 做多 1 手
        elif crossdown(ma_s, ma_l).iloc[-1]:
            target_pos.set_target_volume(-1)  # 做空 1 手

    api.close()
```

### insert_order 罕见使用模式（网格/价差场景）

```python
# 只在确实需要同时挂多单和空单时使用
api.insert_order(symbol="SHFE.rb2510", direction="BUY",  offset="OPEN",
                 limit_price=3500, volume=1)
api.insert_order(symbol="SHFE.rb2510", direction="SELL", offset="OPEN",
                 limit_price=3600, volume=1)
```

---

## 三、编码规范（必须遵守）

### 1. 导入 — 只用官方包

```python
# ✅ 正确 — 官方导入
from tqsdk import TqApi, TqAuth, TqSim, TqKq, TqAccount, TargetPosTask
from tqsdk import TqScenario, OPTION_IMPV, OPTION_GREEKS
from tqsdk.tafunc import ma, ema, ma2, crossup, crossdown, hhv, llv, atr, std, tsi

# ❌ 禁止
import talib, ta, pandas_ta          # 第三方 TA 库
# ❌ 禁止
# 自定义封装 TqApi 或 monkey-patch
```

### 2. 合约代码格式

| 类型 | 格式 | 示例 |
|------|------|------|
| 期货 | `EXCHANGE.code` (小写标的) | `SHFE.rb2510`, `DCE.m2505`, `INE.sc2501` |
| 主力连续 | `KQ.m@EXCHANGE.contract` | `KQ.m@SHFE.rb`, `KQ.m@DCE.m` |
| 上期所期权 | `EXCHANGE.codeCallPutStrike` | `SHFE.rb2510C3500`, `SHFE.rb2510P3500` |
| DCE 期权 | `EXCHANGE.code-C/P-strike` | `DCE.jm2610-C-1280`, `DCE.jm2610-P-1200` |
| CZCE 期权 | `EXCHANGE.codeCallPutStrike` | `CZCE.SA609C6800` |
| GFEX 期权 | `EXCHANGE.codeCallPutStrike` | `GFEX.SI2506C7000` |

### 3. K 线订阅 — 先订阅再使用

```python
# ✅ 标准模式：先订阅，再 wait_update 等数据就绪
quote = api.get_quote("SHFE.rb2510")
kline = api.get_kline_serial("SHFE.rb2510", 3600, data_length=200)  # max 8964！

while api.wait_update(deadline=datetime.now().timestamp() + 5):
    if len(kline) >= 2 and kline.close.iloc[-1] > 0:
        break
```

### 4. wait_update 主循环 — 官方标准

```python
# ✅ 所有官方策略的通用模式
while True:
    api.wait_update()           # 阻塞等待任意数据更新

    if api.is_changing(kline):  # 判断哪些数据变了
        # 只在数据变化时重算指标/触发信号
        target_pos.set_target_volume(...)
```

带 deadline 的变体（需要定期执行非行情驱动的逻辑）：

```python
while True:
    try:
        api.wait_update(deadline=datetime.now().timestamp() + 1.0)
    except Exception:
        continue

    now = time.time()
    if now - last_rotation_time > 60:  # 每 60 秒做一次轮动
        last_rotation_time = now
        # ... 定期检查逻辑 ...
```

### 5. 期权 Greeks/IV — 原生计算（我们系统的核心）

```python
# ✅ OPTION_IMPV / OPTION_GREEKS 官方用法
from tqsdk import OPTION_IMPV, OPTION_GREEKS

# 多合约 K 线：[期权, 标的] 一起订阅
multi_kline = api.get_kline_serial(
    [opt_symbol, und_symbol],  # 必须两个一起！
    86400,                     # 日线
    data_length=400
)

# 标的单独 K 线（用于 tafunc.get_his_volatility，要求单合约）
und_kline = api.get_kline_serial(und_symbol, 86400, data_length=400)

# wait_update 等数据就绪
while api.wait_update(deadline=datetime.now().timestamp() + 8):
    if len(multi_kline) >= 2 and multi_kline.close.iloc[-1] > 0:
        break

# 步骤 1：计算 IV 序列
impv = OPTION_IMPV(multi_kline, opt_quote, risk_free_rate=0.025)

# 步骤 2：计算 Greeks（显式传 impv 序列，官方推荐）
greeks = OPTION_GREEKS(multi_kline, opt_quote, 0.025, impv["impv"])

# 步骤 3：取最新值
iv      = impv["impv"].iloc[-1]           # 隐含波动率
delta   = greeks["delta"].iloc[-1]         # Delta
gamma   = greeks["gamma"].iloc[-1]         # Gamma
theta   = greeks["theta"].iloc[-1]         # Theta
vega    = greeks["vega"].iloc[-1]          # Vega

# 步骤 4：历史波动率（HV，tafunc 原生）
hv = tafunc.get_his_volatility(und_kline, und_quote)  # 单合约 K 线！

# ❌ 禁止
# 手动实现 Black-Scholes
# 从外部服务（OpenVlab 等）获取 IV
# 用多合约 K 线算 HV
```

### 6. 账户类型选择

| 类型 | 用途 | 快期3可见 | 备注 |
|------|------|-----------|------|
| `TqSim()` | 本地开发测试 | ❌ | 数据仅在进程内 |
| `TqKq()` | Quick 模拟 | ✅ | **我们系统用这个** |
| `TqAccount(user, pwd, broker)` | 实盘 | ✅ | 需要期货公司 |
| `TqCtp(...)` | CTP 直连 | ✅ | **企业版**才能用 |
| SIMNOW (259659) | 上期所仿真 | ✅ | 需 TqCtp / Enterprise |

```python
# ✅ 我们系统的连接方式（优先 TqKq，降级 TqSim）
api = TqApi(account=TqKq(), auth=TqAuth(os.getenv("TQ_USER"), os.getenv("TQ_PASS")))

# ⚠️ SIMNOW 需要企业版 TqCtp
# SIMNOW 账户（上期所 259659）在 TqApi 中不能直接用
# 需要购买天勤企业版后通过 TqCtp 连接
```

---

## 四、硬规则（违反任意一条即禁止运行）

| # | 规则 | 原因 |
|---|------|------|
| 1 | 不用第三方 TA 库 | 官方只用 `tqsdk.tafunc` |
| 2 | 不用自定义 Black-Scholes | 官方提供 `OPTION_IMPV`/`OPTION_GREEKS` |
| 3 | 不用外部 IV 服务 | 官方 `OPTION_IMPV` 完全够用 |
| 4 | `data_length <= 8964` | TqSdk 硬限制 |
| 5 | 合约代码小写标的 | `SHFE.fu2609` 不是 `SHFE.FU2609` |
| 6 | `TargetPosTask` 优先 | 官方数据：370 vs 99 次 |
| 7 | `wait_update()` 主循环 | 不用裸 `time.sleep()` 阻塞 TqApi 上下文 |
| 8 | K 线先订阅再使用 | 必须 `wait_update` 等数据就绪 |
| 9 | 下单前检查 `trading_status` | 避免非交易时段报错 |
| 10 | 敏感信息走 `.env` | 不硬编码密码 |

---

## 五、API 速查

### 行情 & 数据

| API | 用途 |
|-----|------|
| `api.get_quote(symbol)` | 订阅实时行情 Quote |
| `api.get_kline_serial(symbol, dur, data_length=N)` | 订阅 K 线（N ≤ 8964） |
| `api.get_tick_serial(symbol, N)` | 订阅 Tick 序列 |
| `api.query_options(underlying, expired=False)` | 查询期权链 |
| `api.query_quotes(..., expired=False)` | 查询合约列表 |

### 交易 & 仓位

| API | 用途 |
|-----|------|
| `TargetPosTask(api, symbol)` | **推荐** 目标仓位管理器 |
| `api.insert_order(...)` | 原始下单（特殊场景） |
| `api.cancel_order(order)` | 撤单 |
| `api.get_account()` | 账户权益/保证金 |
| `api.get_position(symbol)` | 单合约持仓 |
| `api.get_order(order_id)` | 查询委托 |
| `api.get_trade(trade_id)` | 查询成交 |

### 时间控制

| API | 用途 |
|-----|------|
| `api.wait_update()` | 阻塞等待任意数据更新 |
| `api.wait_update(deadline=...)` | 带超时的 wait_update |
| `api.is_changing(obj)` | 判断对象是否变化 |
| `api.is_changing(obj, key=...)` | 判断特定字段变化 |

### 期权专用

| API | 用途 |
|-----|------|
| `OPTION_IMPV(multi_kline, quote, rf)` | 隐含波动率序列 |
| `OPTION_GREEKS(multi_kline, quote, rf, impv_series)` | 希腊字母序列 |
| `tafunc.get_his_volatility(single_kline, quote)` | 历史波动率 |

### tafunc 常用指标

```python
from tqsdk.tafunc import (
    ma, ema, ma2,                 # 均线
    crossup, crossdown,           # 金叉/死叉
    hhv, llv,                     # 最高/最低
    atr, std,                     # ATR/标准差
    rsi, roc,                     # RSI/变化率
    macd, kdj,                    # MACD/KDJ
    boll, bollband,               # 布林带
    sar,                          # SAR
    donchian,                     # 唐奇安通道
    get_his_volatility,           # 历史波动率
)
```

---

## 六、验证清单（运行 TqSdk 代码前必查）

- [ ] 导入只有 `tqsdk` + `tqsdk.tafunc`
- [ ] TargetPosTask 优先，insert_order 只在网格/价差场景
- [ ] 合约代码小写标的（`SHFE.fu2609` 不是 `FU2609`）
- [ ] K 线 `data_length <= 8964`
- [ ] `wait_update()` 在主循环
- [ ] 期权用原生 `OPTION_IMPV`/`OPTION_GREEKS`
- [ ] Greeks 显式传 `impv_series`
- [ ] HV 计算用单合约 K 线
- [ ] 下单前检查 `quote.trading_status`
- [ ] 账户类型匹配用途（TqKq 用于快期3可见）

---

## 七、官方资源

- **官方文档**: https://doc.shinnytech.com/tqsdk/latest/
- **GitHub 主仓库**: https://github.com/shinnytech/tqsdk-python
- **策略仓库**: https://github.com/ringoshinnytech/tqsdk-strategies
- **Skill API 参考**: `.trae/skills/tqsdk-trading-and-data/references/`
- **账户中心**: https://account.shinnytech.com/
- **快期3客户端**: 需下载快期 v3 查看 TqKq 持仓

---

## 八、我们系统的扩展（超出官方的部分）

官方策略库以期货为主，我们的期权卖方系统在此基础上增加了：

| 扩展 | 依据 | 实现 |
|------|------|------|
| 期权 IV/HV/IV分位 | 官方 `OPTION_IMPV` + `tafunc.get_his_volatility` | `short_option_scanner.compute_iv_greeks()` |
| IV/RV 背离信号 | 官方指标组合 | `signals.detect_iv_rv_divergence()` |
| 多维风控矩阵 | 官方 Greeks + 组合计算 | `risk_control.py` |
| 参数优化器 | 官方回测 + Grid Search | `optimizer.py` |
| 持仓定期同步 | 官方 `api.get_position()` | `lifecycle.sync_from_tqsdk()` |

**所有扩展都必须构建在官方 API 之上，不能绕过或替换官方实现。**

---

## 九、合规审计钩子（自动执行）

### 审计脚本位置
```
g:\0725\_audit_tqsdk.py
```

### 触发时机
AI 每次完成 TqSdk 代码编写/修改后，必须**自动执行**：
```bash
python _audit_tqsdk.py
```

### 审计覆盖 10 条硬规则

| 规则 | 检查内容 | 严重程度 |
|------|----------|----------|
| R1 | 禁用第三方 TA 库 (talib/pandas_ta) | 🔴 违规禁止 |
| R2 | 禁用自定义 Black-Scholes 实现 | 🔴 违规禁止 |
| R3 | 禁用运行时调用外部 IV 服务 (OpenVlab) | 🔴 违规禁止 |
| R4 | `data_length <= 8964` | 🔴 TqSdk 硬限制 |
| R5 | 合约代码标的部分必须小写 | 🟠 风格强制 |
| R6 | TargetPosTask 优先 (370 vs 99) | 🔴 官方推荐 |
| R7 | wait_update 主循环，禁裸 sleep 下单 | 🟠 模式强制 |
| R8 | K 线先订阅再使用，等数据就绪 | 🟡 运行安全 |
| R9 | 下单前检查 `quote.trading_status == "TRADING"` | 🟡 运行安全 |
| R10 | 敏感信息走 `.env`，不硬编码 | 🟡 安全规范 |

### 审计不通过时的处理
1. AI 输出违规清单（按 R6 → R3 → R2 → R5 严重度排序）
2. 逐条修复
3. 修复后重新跑审计确认
4. 全部通过后才交付
