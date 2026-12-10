# 期权波动率进阶书单与 GitHub 资料评估

> **版本** v1.0 · 2026-12-10
> **适用**：做空波动率溢价主线，四所商品期权（SHFE / CZCE / DCE / GFEX），TqSdk 3.10.6
> **来源**：GitHub 实搜（2026-12-10），按"能否直接喂进现有体系"筛选
> **关联**：《圆桌会议期权策略知识集》第七篇

---

## 一、GitHub 实搜总览

检索式：`options volatility trading` / `implied volatility surface` / `volatility arbitrage options` / `short volatility premium vrp`，按 star 降序。

| 仓库 | Stars | 定位 | 判断 |
|------|-------|------|------|
| jasonstrimpel/volatility-trading | 1977 | Euan Sinclair《Volatility Trading》 estimator 实现 | **直接吸收** |
| joaquinbejar/OptionStratLib | 275 | Rust 期权策略库 | 语言不符，了解 |
| FlashAlpha-lab/awesome-options-analytics | 52 | 期权分析资源清单（GEX/VEX/CHEX、0DTE、skew、term、VRP） | **书单来源**，注意商业推广 |
| anthonymakarewicz/volatility-trading | 50 | 美股期权系统化波动率研究 | 标的不符 |
| milenavuletic/VolGAN | 121 | 无套利 IV 曲面生成模型 | 方法借鉴 |
| yuba316/SABR_Volatility_Arbitrage | 27 | 50ETF 期权 SABR 波动率套利 | 国内标的，曲面方法可参考 |
| cantaro86/Financial-Models-Numerical-Methods | — | Jupyter：BS / Heston / 随机波动率 / 曲面建模 | **方法借鉴** |
| tfrmma/options-vrp-harvester | 3 | Derive.xyz 卖波动率机器人 | 标的不符 |

> 搜索结论：**真正能直接升级我们体系的只有一个**——jasonstrimpel 的 estimator 库。其余要么标的是美股/加密，要么是建模方法参考。

---

## 二、核心仓库：jasonstrimpel/volatility-trading

仓库描述：*A complete set of volatility estimators based on Euan Sinclair's Volatility Trading*。Python，master 分支，1977★。

目录结构（已实测）：

```
volatility/
├── volest.py                 # 统一入口
├── data.py
└── models/
    ├── Raw.py                # 收盘到收盘（我们现在用的口径）
    ├── Parkinson.py          # 高低价估计
    ├── GarmanKlass.py        # 开高低收
    ├── RogersSatchell.py     # 开高低收（考虑漂移）
    ├── YangZhang.py          # 开高低收 + 隔夜跳空（最稳健）
    ├── HodgesTompkins.py
    ├── Skew.py               # 收益偏度
    └── Kurtosis.py           # 收益峰度
```

### 为什么它对我们有价值

我们现在算 VRP 用的是 `get_his_volatility`（天勤返回的**单一口径 HV**）。Sinclair 的核心论点正是：**不同 estimator 对信息的利用效率差别很大**，只用 close-to-close 会漏掉日内高低点和隔夜跳空的信息。

- Raw（收盘到收盘）：信息最少，但最易算
- Parkinson（高低价）：效率约为 Raw 的 5 倍
- **YangZhang**：同时吸收日内与隔夜，对商品期权常见的跳空行情最稳健

**升级方向**：`VRP = IV − HV_single` → `VRP = IV − HV_YangZhang`，详细落地见《实操任务_VRP的HV口径升级》。

---

## 三、进阶书单（按已学进度排序）

书单来自 awesome-options-analytics 的 Educational Resources 章节，我按你已掌握的知识点重排了优先级。

| 书 | 作者 | 对接已学知识点 | 优先级 |
|----|------|----------------|--------|
| **Volatility Trading** | Euan Sinclair | VRP、HV 多种估计、卖方仓位与风险 | ★★★ 必读，与核心仓库配套 |
| **Option Volatility and Pricing** | Sheldon Natenberg | 曲面、skew、term structure、希腊字母 | ★★★ 体系理论底座（上次已推） |
| **The Volatility Surface** | Jim Gatheral | 曲面建模、无套利 SVI / SSVI | ★★ 已学曲面后的进阶 |
| **Dynamic Hedging** | Nassim Taleb | 高阶希腊字母、动态对冲、尾部风险 | ★★ 呼应《希腊字母高阶导与动态持仓管理》 |
| **Options, Futures, and Other Derivatives** | John Hull | 教材级查漏 | ★ 工具书，按章查不必通读 |

### 配套论文（读懂曲面建模的必读源头）

- Black & Scholes (1973) — 定价原点
- Merton (1973) — 连续分红与美式扩展
- Heston (1993) — 随机波动率模型
- **Gatheral & Jacquier (2014)** — Arbitrage-Free SVI Volatility Surfaces（无日历价差/蝶式套利）

### 配套 Notebook

`cantaro86/Financial-Models-Numerical-Methods`：Jupyter 集合，覆盖 BS、Heston、随机波动率、曲面建模，适合把书里的公式跑一遍。

---

## 四、资料分层：吸收 / 借鉴 / 了解

| 层级 | 资料 | 用法 |
|------|------|------|
| **A 直接吸收** | Sinclair《Volatility Trading》+ jasonstrimpel estimator 库 | 升级 VRP 的 HV 口径，进主线 |
| **B 方法借鉴** | cantaro86 Notebook、Gatheral 论文、VolGAN、SABR 50ETF 仓库 | 只取建模思想，用 TqSdk 在国内商品期权重验 |
| **C 了解即可** | 0DTE 美股、crypto VRP bot、QuantLib / py_vollib / arch | 看机制，不落地；TqSdk 已覆盖大部分计算 |

---

## 五、两个边界（必须记住）

1. **商业推广**：awesome-options-analytics 大量篇幅在推 FlashAlpha 商业 API（GEX/VEX/CHEX、0DTE flow）。看清单学术部分即可，不必被带货。
2. **模型适配**：SABR / Heston 这类随机波动率曲面模型诞生于美股与利率市场。**国内商品期权的流动性、行权价间距、到期结构都不支持精细曲面套利**——学建模思想可以，照搬参数不行。这也是我们坚持"所有信号必须经 TqSdk 真实行情验证"的原因。

---

## 六、结论

> 进阶主线：**Sinclair（HV/VRP 口径升级）→ Natenberg（曲面/希腊字母理论）→ Gatheral 或 Taleb 二选一（建模 or 动态对冲）**。
> 工具主线：**jasonstrimpel estimator 库进主线，cantaro86 Notebook 补建模**。
> 不变铁律：任何外部资料的观点，都要回到 TqSdk 真实行情上验证后才算数。
