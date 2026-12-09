# VoV（波动率的波动率）专题学习卡

> **主讲**：波动率导师（理论·曲面·交易）＋ TqSdk 工程师（度量·代码·落地）
> **一句话内核**：**Vega 赌 IV 的方向，Vomma 赌 IV 的变化幅度。** 前者是一阶，后者是波动率的波动率——被卖方最常漏掉的一维。

---

## 一、VoV 到底是什么（两层）

| 层 | 含义 | 要点 |
|---|---|---|
| 统计层 | σ_t 是随机过程：均值回复(κ)、聚类、跳跃；VoV = σ_t 自身的波动率 | 不是标的收益率的波动率 |
| 市场层 | IV 曲面**扭曲/旋转**的剧烈程度，而非整体平移 | 平移是 Vega，扭曲才是 VoV |

BSM 常数 σ 假设在此破产（σ 恒定则曲面平、VoV=0）。Heston 把方差做成 CIR：`dv=κ(θ−v)dt+ξ√v dW`，**ξ = vol-of-vol** 定价 smile 曲率，ρ 定价 skew 斜率，κ 定价 term 转弯速度，Feller 条件 `2κθ≥ξ²`。

## 二、用哪个希腊字母度量 VoV

| 层 | 希腊字母 | 定义 | 关键性质 |
|---|---|---|---|
| 一阶 | Vomma/Volga | ∂Vega/∂σ = ∂²V/∂σ² = Vega·d₁d₂/σ | **ATM 处 d₁d₂≈0 → Vomma≈0**；虚值翼 \|d\| 同号且大 → Vomma 大且正 |
| 二阶 | Ultima | ∂Vomma/∂σ = ∂³V/∂σ³ | 大冲击下的凸性加速 |

**反直觉结论（最值钱的一句）**：卖跨式（ATM）的 Vomma≈0——**你其实没把 VoV 装进碗里**，卖的是 Vega+Gamma。真正承载 VoV 的是虚值翼，所以：做多 VoV 用宽跨/蝶式（跨式 ATM Vomma≈0 只拿到 Vega）；OTM Put 系统性偏贵＝**convexity/Volga premium**，做市商用 vanna-volga 法对尾部凸性收费。

## 三、曲面视角下的 VoV

| 维度 | VoV 表现 |
|---|---|
| skew 曲率 | ξ 越大 smile 越弯；Butterfly（买翼卖 ATM）是纯 VoV 载体 |
| term 曲率 | 近月翼最敏感；事件前近月 BF 抬头、远月不动＝局部 VoV 抬升 |
| sticky strike / delta | sticky strike 下 delta 对冲后仍留 Vomma 裸口；sticky delta 下 VoV 藏在 d₁d₂ 变化里 |
| 事件 | 前：IV 与 VoV 同升、曲面变陡；后：IV crush 时 Vomma 塌陷，翼跌得比线性 Vega 预测更狠 |

## 四、VoV 怎么从数据里量出来（工程师核心）

VoV 不是行情字段、也不是 `OPTION_GREEKS` 输出（**只有五列，无高阶 Greek**），必须用三类代理：

| 代理 | 做法 | 关键 API / 坑 |
|---|---|---|
| **a. 希腊字母** | Vomma=∂Vega/∂σ、Ultima=∂²Vega/∂σ²，中心差分自算 | `get_vega(series,k,r,v,t)` **无 option_class 参数**，量纲是"每单位 σ(1.0=100%)"不是每 1% |
| **b. 曲面曲率**（可交易的市场隐含 VoV） | 同到期 `K-1/K/K+1` 三点 IV 二阶差＝smile 曲率；跨月 `iv_near−iv_far`＝term 曲率 | `VOLATILITY_CURVE()` 直接返回"以行权价为列"的 IV 横截面；`OPTION_IMPV` 返回单腿 impv |
| **c. 实现值** | `OPTION_IMPV` 的 impv 序列滚动 std＝realized VoV，与 HV 对比 | `get_his_volatility()` 返回 **float 且已开方**，喂 BS/差分直接用，不要再 sqrt |

**组合净 Vomma** = Σ(方向×手数×乘数)×单腿 Vomma。Vega 中性只锁一阶：两腿 ATM Vega 相消但 Vomma 同号残留——卖跨+买宽跨可做到 Vega≈0 而 Vomma 反向叠加，看似中性实则裸押"波动率会动"。这是做空波动率溢价最易漏掉的二阶敞口。

```python
# Vomma/Ultima 中心差分（官方无原生高阶 API）
def vomma_ultima(S, k, r, sig, t, h):
    vp = tafunc.get_vega(S, k, r, sig + h, t).iloc[-1]
    v0 = tafunc.get_vega(S, k, r, sig,     t).iloc[-1]
    vm = tafunc.get_vega(S, k, r, sig - h, t).iloc[-1]
    return (vp - vm) / (2 * h), (vp - 2 * v0 + vm) / (h * h)
# 曲率：iv[K-1] - 2*iv[K] + iv[K+1]；h ≈ 0.05σ 且下限 0.005
# 必须：wait_update(deadline=...)、datetime>0 过滤、[期权,标的] 订阅
```

## 五、交易应用与实测

| 结构 | VoV 敞口 | 逻辑 |
|---|---|---|
| Long Volga（买虚值翼/宽跨） | +Vomma | 赌 IV 大幅波动或曲面变陡，成本 Theta |
| Short Volga（卖虚值翼） | −Vomma | 收 convexity premium，尾部凸性裸露 |
| 卖跨式 | Vomma≈0 | 卖 Vega+Gamma，VoV 不在碗里 |
| 卖宽跨+买翼（Iron Condor） | 净 Vomma≈0 甚至转正 | 买翼把尾部凸性买回，与裸卖宽跨完全不同 |

**VVIX 类比**：VIX 期权的隐含波动率，长期均值≈86，>120 恐慌、<70 自满，回复半衰期 5–8 天（比 VIX 快约 40%）。商品无 VVIX，四个替代观察：① 25Δ Butterfly=`(IV₂₅C+IV₂₅P)/2−IV_ATM` 时序；② wing 与 ATM 的日 IV 变动差；③ 历史 IV 滚动标准差；④ vanna-volga 反演曲率。

| 品种 | 数据 | VoV 特征与含义 |
|---|---|---|
| 豆粕 M2701 | Put IV 29.38% vs Call 13.73%；翼 IV 高但价差大 | put 翼 Volga premium 显著，但高 IV 掺流动性水分——别当免费 edge，做曲面相对价值并扣价差 |
| 碳酸锂 LC | HV 53% vs ATM IV 36–40%（VRP −13~−17） | 涨跌停截断路径→统计 VoV 高；IV<HV 无溢价可收、动态对冲失效——不裸卖，要交易 VoV 应买翼 |

**真 edge vs 陷阱**：可交易的是"事件前 VoV 抬升（曲面变陡＋BF 走阔＋量能配合）"；陷阱是"流动性虚高 IV（价差宽、持仓薄、报价不动＝纸面富贵）"。判据：**IV 信号须"变动＋可成交"双确认**。

## 六、导师分歧

- **vs 风控官/架构师**：净 Vega=0 对 VoV 无意义——同 Vega 的跨式与宽跨，Vomma 可差一个数量级；对称结构在豆粕 put/call 差 15 点的偏斜下名义中性、实际负 Vomma，翼权重须按 **Vomma 而非 Vega** 配平。
- **工程师补充**：VoV 是二阶量、天然滞后，信号常出现在波动率已动完之后——**适合做风控滤镜而非主信号**（信号可执行性只给 6/10）。

## 七、VoV 学习口诀

> **Vega 赌方向，Vomma 赌幅度；ATM 无 VoV，翼上才有凸性。**
> **卖跨没收 VoV，铁鹰把凸性买回；Vega 中性≠VoV 中性。**
> **波动看曲率（BF＋term），成交要双确认；二阶天然滞后，只做滤镜不做主信号。**

## 八、评分

| 维度 | 分数 | 提出者 |
|---|---|---|
| VoV 教学清晰度 | 9/10 | 波动率导师 |
| VoV 实战相关性 | 8/10 | 波动率导师 |
| VoV 代码可落地性 | 8/10 | 工程师 |
| VoV 信号可执行性 | 6/10 | 工程师（二阶噪声大、滞后明显） |

*概念核校：Heston (1993) vol-of-vol ξ、Vanna-Volga 定价法、CBOE VVIX、Wikipedia "Volatility of volatility"。*
