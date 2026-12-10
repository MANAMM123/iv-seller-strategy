# 实操任务：VRP 的 HV 口径升级（Single → YangZhang）

> **状态**：待执行（下一步）
> **目标**：把做空波动率溢价信号里的 HV 从单一口径升级为多估计器稳健版
> **依据**：Euan Sinclair《Volatility Trading》+ jasonstrimpel/volatility-trading
> **关联**：《圆桌会议期权策略知识集》第七篇、《期权波动率进阶书单与GitHub资料评估》第二节

---

## 一、为什么做这件事

当前 VRP 的计算口径：

```
VRP = IV(分钟级 260bar 日线分位) − HV(get_his_volatility，单合约日线)
```

问题：HV 只用了收盘到收盘（Raw estimator）的信息，**丢掉了日内高低点和隔夜跳空**。Sinclair 指出，Parkinson（高低价）效率约为 Raw 的 5 倍，YangZhang 同时吸收日内与隔夜，对商品期权常见跳空最稳健。

**升级后的口径**：

```
VRP_raw  = IV − HV_raw       （保留，做对照）
VRP_yz   = IV − HV_yangzhang （新增，做主信号）
两者同号 → 信号更可信；背离 → 触发人工复核
```

---

## 二、四种 estimator 对照（统一用标的日线 OHLC）

| 估计器 | 所需字段 | 特点 | 我们的用途 |
|--------|----------|------|-----------|
| Raw（close-close） | close | 信息最少，易失真 | 对照基准 |
| Parkinson | high, low | 高低价，效率高但忽略跳空 | 参考 |
| GarmanKlass | open, high, low, close | 四价全用 | 参考 |
| **YangZhang** | open, high, low, close | 含隔夜 & 漂移，商品跳空稳健 | **主信号** |

---

## 三、TqSdk 落地代码（严格按官方规范）

```python
import numpy as np
import pandas as pd
from tqsdk import TqApi, TqAuth

# 认证（独立 venv /root/.codebuddy/artifact/.../tqvenv）
api = TqApi(auth=TqAuth("13643057863", "******"))

underlying = "SHFE.cu2701"
kline = api.get_kline_serial(underlying, 86400, 200)  # 日线
api.wait_update()

# 关键：过滤空 K 线（历史踩坑：空数据扭曲分位）
df = kline[kline["close"] > 0].copy().tail(60)

# YangZhang estimator
def yangzhang_vol(df, n=20):
    d = df.tail(n + 1)
    o, h, l, c = d["open"].values, d["high"].values, d["low"].values, d["close"].values
    oc = np.log(c[1:] / o[1:])          # 开→收
    co = np.log(o[1:] / c[:-1])         # 收→开（隔夜）
    cc = np.log(c[1:] / c[:-1])         # 收→收
    k = 0.34 / (1.34 + (n + 1) / (3 * (n - 1)))
    var = np.var(oc, ddof=1) + k * np.var(co, ddof=1) + (1 - k) * np.var(cc, ddof=1)
    return np.sqrt(var * 252)

# Parkinson estimator（对照）
def parkinson_vol(df, n=20):
    d = df.tail(n)
    return np.sqrt(np.mean(np.square(np.log(d["high"] / d["low"]))) * 252 / (4 * np.log(2)))

hv_raw = df["close"].pct_change().tail(20).std() * np.sqrt(252)  # 简化对照
hv_yz = yangzhang_vol(df, 20)
hv_pk = parkinson_vol(df, 20)
print(f"HV_raw={hv_raw:.4f}  HV_parkinson={hv_pk:.4f}  HV_yangzhang={hv_yz:.4f}")
```

> 说明：YangZhang 也可以用 jasonstrimpel 库直接调（`from volatility.models.YangZhang import YangZhang`），自己实现是为了不引入额外依赖、且口径可控。两种实现应互相校验。

## 四、验证清单（必须逐条通过才算数）

- [ ] 与原 `get_his_volatility` 做交叉对账，Raw 口径数值应接近（差异 < 5%）
- [ ] YangZhang > Raw 时，检查是否由隔夜跳空贡献（打印 co 序列）
- [ ] 四所各挑 1 个主力品种（cu / m / lc / FG）跑通，确认无 KeyError('symbol1') 类问题
- [ ] VRP_raw 与 VRP_yz 同号比例统计，背离品种列入人工复核
- [ ] 把结果回填到品种状态档案（知识集第四篇）

## 五、预期产出

1. 一份四所主力品种的 `HV_raw / HV_parkinson / HV_yangzhang` 对照表
2. VRP 双口径信号清单（同号 / 背离）
3. 结论：YangZhang 是否显著改善了对 IV crush 衰竭的识别（对照知识集第六篇复扫结论）

## 六、风险提示

- estimator 只改变 HV 口径，**不改变 IV 的取数规范**（分钟准确 IV 代入日线 260bar 长期分布，见知识集第二篇坑 4）
- 样本窗口 n=20 是起点，需用 3 年 IV 分位 backlog 验证稳定性
- 商品期权流动性差异大， estimator 稳健 ≠ 信号可成交，仍需过微观结构关
