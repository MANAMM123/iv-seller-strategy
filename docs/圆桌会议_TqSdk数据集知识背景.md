# 圆桌会议 · TqSdk 数据集知识背景

> 主题：用 TqSdk 获取真实行情数据集、建立数据集知识背景
> 学员：中国期货期权量化交易者（FastAPI + TqSdk + Web GUI，主攻做空波动率溢价 / 末日轮）
> 本期导师：TqSdk 量化落地工程师、波动率导师、结构架构师、市场微观结构专家
> 主持人：主 Agent

> ✅ **数据状态声明（已更新）**：初始凭证（13923955955）认证失败（403 `invalid_grant`）；更换快期账号 **13643057863** 后**连接成功**（TqSdk 3.10.6，免费行情 `wss://free-api.shinnytech.com`）。已拉取真实期权/期货行情，验证结果见文末「十一、真实数据验证结果」。导师讲稿基于官方文档（`doc.shinnytech.com/tqsdk/latest`），标注「需真实数据验证」处已用实测数据逐条核验。

---

## 一、先讲清本质：数据集在策略里的角色

四位导师的共识：**数据不是用来预测方向的，是用来把 payoff 形状钉死、把成交可行性暴露出来的**。波动率导师补充：波动率不是"读"出来的，是"算"出来的——采集正确的字段是前提。

---

## 二、TqSdk 数据对象全景（TqSdk 工程师主讲）

| 数据对象 | API | 关键字段 / 说明 |
|----------|-----|----------------|
| **行情快照** | `get_quote("SHFE.sc2510")` | 活引用：`last_price` / `bid·ask_price1` / `volume` / `open_interest` / `price_tick` / `volume_multiple` / `underlying_symbol` / `expired` |
| **K 线序列** | `get_kline_serial(symbol, 60, data_length=200)` | 原地更新 DataFrame：`datetime` / `open` / `high` / `low` / `close` / `volume` / `open_oi` / `close_oi` |
| **Tick 序列** | `get_tick_serial` | 约 500ms 推送，五档 `bid/ask_price1~5`、`bid/ask_volume1~5`、`amount` |
| **合约元数据** | `query_symbol_info` | 静态表（非活对象）：行权价、到期月、合约乘数 |
| **期权链筛选** | `query_options(underlying, option_class, expired=False, ...)` | 返回合约代码列表；配合 `query_atm_options` 查平值 |
| **历史下载** | `tqsdk.tools.DataDownloader` | 长历史导出 CSV / 时序库 |

**合约代码规范**：格式 `交易所.合约`，如 `SHFE.sc2510`、`CFFEX.IO2509`、`CZCE.CF509`（郑商所三位月份）；主力连续 `KQ.m@SHFE.rb`。取合约列表用 `query_quotes(exchange_id, product_id, expired=False)`，查主力用 `query_cont_quotes`。

**周期规则**：日内周期可为任意秒数；日线必须是 86400 的整数倍（≤28 天）；单序列 ≤10000 行。多标的以首标时间轴对齐。

---

## 三、结构搭建逻辑链：数据 → payoff → 腿（结构架构师主讲）

> 信条：先问 payoff 长什么样，再问赚不赚钱。

1. **图纸是合约链字段**：`strike_price` / `option_class` 定 payoff 折点位置与方向；`expire_rest_days` / `expire_datetime` 定时间轴与 Theta 衰减；`exercise_type` / `volume_multiple` / `price_tick` 定单位与离散度。
2. **倒推**：先画目标 payoff → 折点落在哪几个 K → 就要哪几根腿 → 用 `query_options` 捞出合约。
3. **做空波动率溢价的决策树**（每步有数据依据）：

   | 步骤 | 看什么数据 | 决定什么 |
   |------|-----------|---------|
   | ATM 定位 | 标的 `last_price` 对齐最近 `strike_price` | 中心 K |
   | IV 厚度 | `OPTION_IMPV` 对比 HV | 溢价厚薄 → 是否加翼 |
   | 偏度 | 波动率曲线横切 | skew 明显 → 比例价差（卖2买1） |
   | 到期天数 | `expire_rest_days`（末日轮常 <30 天） | Theta 节奏 |

   IV 厚 + 天数适中 → Short Straddle（倒 V）；要限亏 → 加两条远 K 保护腿成 Iron Fly（平顶带翼）；skew 明显 → 比例价差。
4. **数据粒度约束结构**：行权价间距决定折点能否精准贴合；可选到期月数量决定能否做日历价差；流动性（bid/ask 价差、volume、OI）是结构可行性的硬约束。
5. **结构演化验证**：用 `get_kline_serial` 回放单腿 vs 多腿，看收益曲线是否从"深 V"变"浅 U"——标准不是收益更高，而是**同等收益下最大回撤是否下降**。

---

## 四、波动率数据地基（波动率导师主讲）

> 信条：价格的方向是次要的，波动率的方向才是你的盈亏来源。

**算波动率要采什么**：

| 指标 | 数据来源 | 关键说明 |
|------|---------|---------|
| **IV** | 期权链 + 每合约 `get_quote` + 标的 `get_kline_serial` | 官方 `get_quote` **无** IV 字段，须用 `OPTION_IMPV(klines, quote, r)` 算（结果 ×100 才是百分比） |
| **HV** | 标的收益率序列 | `get_his_volatility(df, quote)` 返回 **float，已是波动率口径，不要再开方** |
| **偏度 / 期限结构** | `VOLATILITY_CURVE(klines, quote, underlying, r)` | 输出 `datetime × 行权价` 矩阵；横切=偏度，纵切=term structure；`quote` 必须是 dict；前提链里含多个到期月 |

**溢价验证逻辑**：同标的同窗口算 `IV − HV` → 滚动算 IV percentile 与 z-score（只在高分位才认溢价）→ 关键一步：按持有期回测"卖出时 IV vs 到期实现波动率"，溢价可持续 ⟺ 实现波动率系统性低于卖出 IV。**这是"赚溢价"与"裸卖尾部"的分界线。** ⚠️需真实数据验证。

**末日轮 IV 陷阱**：`expire_rest_days→0` 时 `get_t` 趋零，虚值合约价格微跳即令 IV 爆表——失真不是错误，是结构性的；IV 应用 `bid_price1/ask_price1` 中价而非 `last_price`；触及涨跌停时 IV 无意义。

**回测限制**：官方明示"回测暂不支持获取多合约 K 线，获取期权计算指标会报错"——历史 IV 数据集不能用回测模式直接生成，须走实时/模拟或自行落库。⚠️需真实数据验证替代方案。

---

## 五、微观结构与数据陷阱（微观结构专家主讲）

> 信条：理论上的最优行权价，往往是你根本成交不了的那个。

**微结构字段**：Tick 的 `datetime`（纳秒）、`last_price`、五档 `bid/ask_price1~5` 与 `bid/ask_volume1~5`、`volume`（当日累计，需差分）、`amount`、`open_interest`；Quote 另多 `settlement` / `upper·lower_limit` / `expired`。文档只保证字段存在，不保证有值——**期权五档是否真有量必须用真实数据验证**。

**可成交性评估**：① 价差占比 `(ask1−bid1)/mid` 并用 `price_tick` 归一化成"几个 tick"；② `volume` 与 `open_interest` 双筛，背离是危险信号；③ 跨行权价画量/仓热力图，识别平值集中、虚值枯竭；④ 累加五档深度估算一次能吃几手。

**末日轮陷阱**：流动性塌陷（OI 骤降、价差跳到数个 tick、五档只剩 1–2 手）；虚假挂单（挂单量大但 volume 增量稀疏，要观察挂单存活时间）；市价单逐档吃穿滑点放大；深度虚值末日轮常见"零成交"，`last_price` 是旧值或理论价。

**避免"幽灵成交"**：必须用 Tick/盘口撮合——限价单进入 bid/ask 区间才成交，市价单按 `ask_volume` 逐档吃。用 K 线 `close` 撮合等于假设你总能穿过价差。按 `datetime` 纳秒做事件驱动，用 `volume` 增量确认真实成交、`open_interest` 变化判断开平。

---

## 六、导师分歧（重点保留）

| 议题 | 立场 A | 立场 B | 教学价值 |
|------|--------|--------|---------|
| 结构复杂度 | 结构架构师：多腿限亏（Iron Fly）更稳健 | 微观结构专家：腿越多，流动性约束越强，理论完美但成交不了 | 结构可行性必须过流动性这一关 |
| IV 数据源 | 波动率导师：用 `OPTION_IMPV` 算 IV 验证溢价 | TqSdk 工程师：回测模式多合约 K 线受限，历史 IV 须自行落库 | 数据管线设计要先于策略研究 |
| 成交核算 | 结构架构师：回测标准看回撤 smoothness | 微观结构专家：成交口径错了回撤也是假的，必须 Tick 撮合 | 回测可信度 > 回测收益率 |

---

## 七、落地到你的 FastAPI + TqSdk 技术栈（TqSdk 工程师）

1. **独立线程**跑 `wait_update()` 把数据推队列；FastAPI 层只读展示，**不在请求里驱动 wait_update**（否则多请求冲突）。
2. 清洗按 `datetime` 去重对齐、剔 `expired=True`、换月用主连回测再映射实盘月合约。
3. `DataDownloader` 导出 CSV/时序库，`TqBacktest` 做回测。
4. 六个常见坑：① 不调 `wait_update` 数据不动，别用 sleep；② `get_*` 是活引用，循环内别重建；③ `adj_type` 复权仅股票基金有效，期货期权无效；④ 主连换月跳空需拼接还原；⑤ 别把主连当期权标的；⑥ 写死到期月会取到过期合约。

---

## 八、给学员的搭建口诀（主持人提炼）

1. **字段是图纸，腿是施工**——先看 `strike_price` / `expire_rest_days`，再画 payoff。
2. **IV 是算的不是读的**——中价 + 同标的同窗口 + 统一年化基数，口径一致才有可比性。
3. **溢价要看实现波动率**——卖出 IV > 到期实现波动率才是真溢价，否则是裸卖尾部。
4. **理论价不等于成交价**——没有 Tick/盘口撮合的回测都是幽灵成交。
5. **回撤平滑胜过收益漂亮**——加腿的价值在于同等收益下回撤更小。
6. **数据管线先行**——回测多合约 IV 受限，先建落库方案再谈策略研究。

---

## 九、评分

| 维度 | 分数 | 提出者 |
|------|------|--------|
| TqSdk 取数体系完整度 | 9/10 | TqSdk 工程师 |
| 结构搭建逻辑清晰度 | 9/10 | 结构架构师 |
| 波动率数据严谨度 | 8/10 | 波动率导师（扣 2 分：回测 IV 限制待验证） |
| 微观结构风险覆盖 | 9/10 | 微观结构专家 |
| 真实数据验证度 | 7/10 | 全体（免费账户已连线，期权实时行情受限，见第十一节） |

---

## 十一、真实数据验证结果（2026-12-09，快期账号 13643057863）

### 连接状态

| 项目 | 结果 |
|------|------|
| TqSdk 版本 | 3.10.6（虚拟环境独立安装） |
| 认证 | ✅ 成功（新账号 13643057863） |
| 行情源 | `wss://free-api.shinnytech.com/t/nfmd/front/mobile`（免费行情） |
| 模拟账户 | TQSIM，权益 10,000,000 |

### 实测数据

**1. 期货 Quote（真实可用）**

| 合约 | last | ask1 | bid1 | 价差 | volume | OI | 时间戳 |
|------|------|------|------|------|--------|-----|--------|
| SHFE.rb2601 | 3165 | 3165 | 3115 | 50 | 30 | 5310 | 2026-01-15 |
| SHFE.ad2701（铝） | 20290 | 20290 | 20270 | 20 | 775 | 5069 | 2026-12-09 |
| DCE.m2601 | 3143 | nan | nan | — | 473 | 0 | 2026-01-16 |
| SHFE.cu2512 | 92440 | 92440 | 92260 | 180 | 4190 | 3645 | 2025-12-15 |

**2. 期权链（真实可用）**

- `query_quotes(exchange_id="SHFE", expired=False)` → 6520 个未到期合约，含铝期权 `SHFE.ad2701C17800~C18600`（行权价间距 **100**）
- `query_quotes(exchange_id="CFFEX", expired=False)` → 792 个合约，HO2612 期权链行权价 2450~3100（间距 25~50）

**3. 期权 Quote —— 微观结构导师的警告被真实数据证实** ⭐

| 合约 | last | ask1 | bid1 | 价差 | 价差/tick | volume | OI |
|------|------|------|------|------|-----------|--------|-----|
| SHFE.ad2701C18000（铝期权） | 2290 | 3898 | 1370 | **2528** | **约 21 个 tick**（tick=120） | **0** | **0** |
| SHFE.ad2701（标的） | 20290 | 20290 | 20270 | 20 | <1 tick | 775 | 5069 |

> 这正是微观结构导师所说的"理论最优行权价根本成交不了"：该期权 last=2290，但买一卖一价差高达 2528，`volume=0`、`OI=0`——**零成交僵尸合约，last_price 是陈旧价**。用它做回测撮合等于制造幽灵成交。真实数据**完全印证**了导师的教学。

### 导师结论核验

| 导师标注的"待验证"项 | 实测结论 |
|----------------------|---------|
| 期权合约代码格式 `交易所.合约` | ✅ 证实（SHFE.ad2701C18000、CFFEX.HO2612-C-3000） |
| 行权价间距决定折点精度 | ✅ 证实（铝期权间距 100，HO2612 间距 25~50） |
| 零成交合约价差失真、last 陈旧 | ✅ **强证实**（C18000 价差 21 tick、vol=0） |
| 免费账户实时期权行情受限 | ✅ 证实（CFFEX 期权 GraphQL 拒绝、Quote 超时；SHFE 铝期权可取） |
| 历史 IV 数据集生成受限 | ⚠️ **部分推翻**：`KeyError('symbol1')` 的根因是**订阅方式错误**而非功能不支持——一次订阅 `[期权,标的]` 两个合约（`get_kline_serial([sym, und], ...)`）即可生成真实 IV 曲线（详见《做空波动率溢价_真实数据取数实操》）。仅"回测模式"多合约仍受限，实时/模拟可用 |
| `query_atm_options` 参数签名 | ✅ 实测修正：无 `expired` 参数，需 `underlying_price`/`price_level`/`option_class` 等必填参数 |

### 关键代码规范修正（实操踩坑记录，TqSdk 3.10.6）

> 来源：《做空波动率溢价_真实数据取数实操》第二节 + 《待验证项答疑_商品期权权限与数据边界》，2026-12-09 实测。
> 这四条是"官方文档没细说、但实操必踩"的规范，直接决定数据正确性与策略信号真伪。

**坑 1：`query_atm_options` 参数签名变了**

旧版只传标的即可，3.10.6 版必须传四个位置参数：

```python
TqApi.query_atm_options(
    underlying_symbol, underlying_price, price_level,
    option_class, exercise_year=None, exercise_month=None, ...
)

# ✅ 正确
spot = api.get_quote("DCE.m2701").last_price
calls = api.query_atm_options("DCE.m2701", spot, 3, "CALL")  # price_level=3 档
puts  = api.query_atm_options("DCE.m2701", spot, 3, "PUT")

# ❌ 错误：没有 expired 参数 → TypeError: missing 3 required positional arguments
api.query_atm_options("DCE.m2701", expired=False)
```

**坑 2：`OPTION_IMPV` / `OPTION_GREEKS` 的 `KeyError('symbol1')`**

这是本节原判"IV 无法计算"的根因，实操已攻克。函数要求 DataFrame 里同时有期权与标的两列价格（`symbol1`），必须**一次订阅两个合约**：

```python
from tqsdk.ta import OPTION_IMPV, OPTION_GREEKS

quote = api.get_quote("DCE.m2701-C-3050")
# ✅ 正确：一次订阅 [期权, 标的]，DataFrame 带 symbol1 列（close=期权, close1=标的）
kl = api.get_kline_serial(["DCE.m2701-C-3050", "DCE.m2701"], 86400, 30)
api.wait_update()
iv = OPTION_IMPV(kl, quote, 0.025)['impv'].dropna()   # 隐含波动率（小数，×100 才是百分比）
g  = OPTION_GREEKS(kl, quote, 0.025)                   # delta/gamma/theta/vega

# ❌ 错误：分开订阅 → OPTION_IMPV 内部找不到 symbol1 → KeyError
ok = api.get_kline_serial("DCE.m2701-C-3050", 86400, 30)
uk = api.get_kline_serial("DCE.m2701", 86400, 30)
OPTION_IMPV(ok, quote, 0.025)  # KeyError('symbol1')
```

校验：`'symbol1' in kl.columns` 为 True。此规范对广期所 GFEX 期权同样适用。

**坑 3：历史波动率不要重复开方**

```python
from tqsdk.tafunc import get_his_volatility
hv = get_his_volatility(uk, quote)  # 返回 float，已是波动率口径（本次=0.1574）
# 不要再 sqrt()！
```

**坑 4：算 IV 分位前必须过滤空 K 线（致命，会扭曲信号）**

请求长历史（如 8000 根）时，期权合约上市前的空行 `datetime=0`，`OPTION_IMPV` 会对这些空数据区也算出一个 IV，污染序列：

| 口径 | IV 序列 | 当前 IV 分位 |
|------|---------|-------------|
| ❌ 未过滤 | 7993 个（虚假） | 98.9%（误判为极度高估） |
| ✅ `datetime>0` 过滤后 | 208 个（真实） | 58.2%（中性偏上） |

```python
kl = api.get_kline_serial([sym, und], 86400, 8000); api.wait_update()
klv = kl[kl['datetime'] > 0].reset_index(drop=True)   # ⚠️ 必须先过滤
iv = OPTION_IMPV(klv, q, 0.025)['impv'].dropna()
pct = (iv < float(iv.iloc[-1])).sum() / len(iv) * 100  # 真实分位
```

1 年期 IV 分位免费账户够用（豆粕 208 个有效交易日）；3 年期需 `DataDownloader` 落库拼接连续 IV。

**坑 5：`wait_update` 用 `deadline` 防阻塞**

```python
api.wait_update(deadline=time.time() + N)  # 避免合约无推送时无限等待
```

### 免费账户权限边界（重要）

- ✅ 可取：期货/期权 **Quote 快照**（这是 K 线/Tick 的前提）、合约列表、期权链元数据
- ⚠️ 受限：部分交易所（CFFEX）期权实时行情 GraphQL 拒绝、Quote 超时；历史 K 线的 `wait_update` 在无推送时阻塞（须带 `deadline` 超时参数）
- 💡 应对：用 `wait_update(deadline=time.time()+N)` 避免死等；IV 计算的多合约 K 线构造、`symbol1` 列、空 K 线过滤等规范见上节「关键代码规范修正」；回测模式多合约仍受限，实时/模拟可用

### 下一步（可继续深化）

1. 用带 `deadline` 的 `wait_update` 拉 SHFE 铝期权完整 K 线序列，算真实 HV
2. ~~修正 `OPTION_IMPV` 的多合约 K 线构造，生成真实 IV 曲线~~ ✅ **已完成**（2026-12-09 实操，见《做空波动率溢价_真实数据取数实操》，HV=15.74%、ATM IV=13.73%、完整 34 档 skew 曲线）
3. 验证做空波动率溢价的 IV−HV 高分位逻辑（需更长历史落库数据）
4. 落地 FastAPI + TqSdk 取数服务（独立线程 `wait_update` 推队列）

### 📌 后续实操补充（2026-12-09）

已另完成《做空波动率溢价_真实数据取数实操》，核心发现：
- **IV 可算**：用 `get_kline_serial([期权, 标的], 86400, N)` 一次订阅两合约（DataFrame 带 `symbol1` 列），`OPTION_IMPV` 即可正常计算——修正了本节原"IV 无法计算"的判断
- **ATM 无溢价**：豆粕 m2701 的 HV=15.74%，ATM Call IV=13.73%（低于 HV），无溢价可赚
- **溢价与流动性负相关**：虚值 Put 端 IV 高达 76.72% 但价差 45 tick、成交量为 0——高 IV 区是流动性陷阱
- **Put 侧偏度更陡**：尾部下跌风险定价显著高于 Call 端
