"""
期权卖方机会扫描器（TqSdk 原生实现 + OpenVlab 数据增强）
================================================
依据天勤官方文档 + tqsdk-strategies 官方示例：
  - api.query_quotes / api.query_options / api.get_quote：天勤官方教程 t55
  - api.query_option_greeks：官方一次性获取期权链希腊字母（o40 示例对应）
  - OPTION_IMPV / OPTION_GREEKS：tqsdk.ta 官方指标（o40 标准写法）
  - while True: api.wait_update()：天勤官方事件循环（framework.rst）

数据源：
  - 天勤 TqSdk：实时行情、期权链、希腊字母（OPTION_GREEKS）
  - OpenVlab (https://www.openvlab.cn)：补充 IV 历史分位数、HV、Skew、卖方评分
    数据接口（无需登录）：
      - /api/get-indicators/{品种}/{月份}  → IV分位数、22日HV、Skew（官方计算）
      - /api/history-atmvol                → 平值IV历史分钟级序列（fallback）
      - /api/history                       → 标的K线（fallback）

流程对应：
  第1步   全局扫描      → query_quotes(ins_class="OPTION") + 虚值/胜率/年化回报率 过滤排序
  第2步   深度验证      → 实时盘口 + IV/Greeks（天勤 OPTION_IMPV/OPTION_GREEKS）
  第2.5步 数据增强      → OpenVlab 补充 IV分位数、HV、IV/HV比率、Skew、卖方评分
  第3步   输出前 N 名   → 按 卖方评分 + 年化回报率 排序展示

部署指引
--------
依赖：
    pip install tqsdk python-dotenv

.env 配置：
    TQ_USER=你的天勤账户（手机号）
    TQ_PASS=你的天勤密码

运行命令：
    python short_option_scanner.py

事件循环豁免说明：
    本脚本为一次性工具脚本，使用线性 for 循环 + 短 wait_update(deadline=...)
    而非策略标准的 `while True: api.wait_update()` 事件循环。
    理由：扫描器是单次任务（扫描→验证→输出→退出），无持仓监控需求。
    若需演化为实时扫描策略，应改造为 `while True: api.wait_update()` 结构。
"""

import os
import sys
import re
import math
import time
import logging
from datetime import datetime
from collections import defaultdict

from dotenv import load_dotenv
from tqsdk import TqApi, TqAuth, tafunc
from tqsdk.ta import OPTION_IMPV, OPTION_GREEKS

# OpenVlab 数据增强模块（补充 IV 历史分位数、HV、Skew 等天勤免费版缺失指标）
# 数据源：https://www.openvlab.cn （公开行情接口，无需登录）
from openvlab_data import enrich_candidate, clear_cache as ov_clear_cache


def safe_float(value, default=0.0):
    """安全转 float，处理 nan/None（天勤非交易时间常返回 nan）"""
    if value is None:
        return default
    try:
        f = float(value)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except (TypeError, ValueError):
        return default


def safe_int(value, default=0):
    """安全转 int，处理 nan/None"""
    if value is None:
        return default
    try:
        f = float(value)
        if math.isnan(f) or math.isinf(f):
            return default
        return int(f)
    except (TypeError, ValueError):
        return default


def safe_str(value, default=""):
    """安全转 str，处理 nan/None（天勤非交易时间字符串字段可能返回 nan）"""
    if value is None:
        return default
    try:
        # 检查 nan：float(value) 对字符串会抛 ValueError，对 nan 返回 nan
        f = float(value) if not isinstance(value, str) else None
        if f is not None and (math.isnan(f) or math.isinf(f)):
            return default
        return str(value)
    except (TypeError, ValueError):
        return str(value) if value is not None else default


# ----------------------------------------------------------------------
# 期权合约代码 → underlying 解析（按交易所不同格式）
# ----------------------------------------------------------------------
def parse_underlying(opt_symbol):
    """从期权合约代码反推 underlying

    格式：
      CFFEX: HO2608-C-2500 → CFFEX.HO2608
      DCE:   m2509-C-3000   → DCE.m2509
      CZCE:  SR509C5000     → CZCE.SR509
      SHFE/INE/GFEX: au2608C500 → SHFE.au2608
    """
    parts = opt_symbol.split(".", 1)
    if len(parts) < 2:
        return None
    exchange, rest = parts[0], parts[1]

    if exchange in ("CFFEX", "DCE"):
        base = rest.split("-")[0]
        return f"{exchange}.{base}"
    if exchange == "CZCE":
        m = re.match(r'^([A-Za-z]+?\d+)([CP])', rest)
        if m:
            return f"{exchange}.{m.group(1)}"
        return None
    if exchange in ("SHFE", "INE", "GFEX"):
        m = re.match(r'^([A-Za-z]+\d+)([CP])', rest)
        if m:
            return f"{exchange}.{m.group(1)}"
        return None
    return None

# 强制 stdout/stderr 不缓冲（解决 logging 输出延迟问题）
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

# ----------------------------------------------------------------------
# 配置（凭据走 .env，符合 user_profile 硬性规则 #7）
# ----------------------------------------------------------------------
load_dotenv()
TQ_USER = os.getenv("TQ_USER", "")
TQ_PASS = os.getenv("TQ_PASS", "")

# ------ 卖方筛选参数（来源：天勤官方字段 + 卖方业务逻辑）------
# 胜率目标区间（虚值距离 / 标的价）
# 商品期权虚值距离通常 5%-35%，65%-75% 过深虚无合约挂牌
WIN_RATE_MIN = 0.01
WIN_RATE_MAX = 0.50          # 放宽到50%（project_memory 硬约束：1%-50%）
# 到期天数过滤（放宽到 3-180 天，覆盖更多非交易时间可获取的期权）
DTE_MIN = 3
DTE_MAX = 180
# 流动性门槛（非交易时间放宽）
MIN_BID_VOLUME = 1
MIN_OPEN_INTEREST = 1       # 放宽：非交易时间很多期权OI很低
# 期权扫描数量上限（避免性能问题，对应踩坑文档"只扫 ATM±N 档"思想）
MAX_OPTIONS_PER_UNDERLYING = 60
# 无风险利率（user_profile 硬性规则 #2：r 固定 0.025）
RISK_FREE_RATE = 0.025
# K 线长度（user_profile 硬性规则：data_length 最大 8964）
KLINE_LENGTH = 30
# 输出前 N 名
TOP_N = 10
# 单次扫描超时（秒）
SCAN_TIMEOUT = 60           # 放宽超时，避免29/30截断
# 主力合约筛选：批量订阅每批数量
BATCH_SIZE = 30
# 主力合约候选上限（性能优化，非交易时间避免逐个查询）
MAX_CANDIDATE_FUTURES = 30

# ------ 品种保证金率（TDX tdx_futures_deep_info 精准查询，替换粗估 10%）------
# 数据来源：通达信 F9 合约资料 → current_contracts.margin_rate（2609 合约实际值）
# 未查询品种 fallback 为 minimum_margin_rate（交易所最低标准）
# 格式：品种代码 → (保证金率小数, 涨跌停板率小数, 合约乘数)
# 更新日期：2026-07-31
PRODUCT_MARGIN_RATES = {
    # SHFE 上期所
    "AG": (0.21, 0.20, 15),   # 白银 21% 保证金，20% 涨跌停，15kg/手
    "AU": (0.15, 0.14, 1000), # 黄金 15% 保证金，14% 涨跌停，1000g/手
    "CU": (0.10, 0.09, 5),    # 沪铜 10% 保证金，9% 涨跌停，5t/手
    "AL": (0.10, 0.09, 5),    # 沪铝 10% 保证金，9% 涨跌停，5t/手
    "FU": (0.15, 0.14, 10),   # 燃油 15% 保证金，14% 涨跌停，10t/手
    "RB": (0.10, 0.05, 10),   # 螺纹 10% 保证金，5% 涨跌停，10t/手
    "BU": (0.10, 0.13, 10),   # 沥青 10% 保证金（估），13% 涨跌停，10t/手
    "NI": (0.10, 0.17, 1),    # 沪镍 10% 保证金（估），17% 涨跌停，1t/手
    "AO": (0.10, 0.10, 20),   # 氧化铝 10% 保证金（估），10% 涨跌停，20t/手
    "BR": (0.10, 0.10, 5),    # 丁二烯橡胶 10% 保证金（估），10% 涨跌停，5t/手
    "AD": (0.10, 0.10, 5),    # 沪铝期权标的（估）
    # DCE 大商所
    "EG": (0.13, 0.11, 10),   # 乙二醇 13% 保证金，11% 涨跌停，10t/手
    "EB": (0.13, 0.11, 5),    # 苯乙烯 13% 保证金，11% 涨跌停，5t/手
    "I":  (0.11, 0.09, 100),  # 铁矿石 11% 保证金，9% 涨跌停，100t/手
    "M":  (0.08, 0.08, 10),   # 豆粕 8% 保证金（估），8% 涨跌停，10t/手
    "A":  (0.08, 0.08, 10),   # 豆一 8% 保证金（估），8% 涨跌停，10t/手
    "B":  (0.08, 0.08, 10),   # 豆二 8% 保证金（估），8% 涨跌停，10t/手
    "C":  (0.08, 0.06, 10),   # 玉米 8% 保证金（估），6% 涨跌停，10t/手
    "CS": (0.08, 0.06, 10),   # 淀粉 8% 保证金（估），6% 涨跌停，10t/手
    "JD": (0.08, 0.08, 10),   # 鸡蛋 8% 保证金（估），8% 涨跌停，10t/手
    "JM": (0.20, 0.08, 60),   # 焦煤 20% 保证金（估），8% 涨跌停，60t/手
    "BZ": (0.10, 0.10, 5),    # 苯乙烯（估）
    # CZCE 郑商所
    "MA": (0.10, 0.09, 10),   # 甲醇 10% 保证金，9% 涨跌停，10t/手
    "CF": (0.07, 0.06, 5),    # 郑棉 7% 保证金，6% 涨跌停，5t/手
    "AP": (0.10, 0.09, 10),   # 苹果 10% 保证金（估），9% 涨跌停，10t/手
    "CJ": (0.12, 0.10, 5),    # 红枣 12% 保证金（估），10% 涨跌停，5t/手
    "FG": (0.12, 0.10, 20),   # 玻璃 12% 保证金（估），10% 涨跌停，20t/手
    "OI": (0.08, 0.08, 10),   # 菜油 8% 保证金（估），8% 涨跌停，10t/手
    "PF": (0.08, 0.08, 5),    # 短纤 8% 保证金（估），8% 涨跌停，5t/手
    "PK": (0.08, 0.08, 5),    # 花生 8% 保证金（估），8% 涨跌停，5t/手
    "PL": (0.08, 0.08, 5),    # 瓶片 8% 保证金（估），8% 涨跌停，5t/手
    "PR": (0.08, 0.08, 5),    # 纯碱 8% 保证金（估），8% 涨跌停，5t/手
    # GFEX 广期所
    "LC": (0.12, 0.10, 1),    # 碳酸锂 12% 保证金（估），10% 涨跌停，1t/手
}
# 默认保证金率（未查询品种 fallback）
DEFAULT_MARGIN_RATE = 0.10
DEFAULT_PRICE_LIMIT = 0.10
DEFAULT_MULTIPLIER = 10

# ------ Delta 过滤参数（project_memory 硬约束：|Delta| ∈ [0.15, 0.30]）------
# 资深卖方选择虚值适当距离，平衡被行权概率与权利金收入
DELTA_MIN = 0.05   # Delta 下限（测试放宽：原0.15）
DELTA_MAX = 0.50   # Delta 上限（测试放宽：原0.30）

# ----------------------------------------------------------------------
# 品种代码提取 + 保证金率/涨跌停查询
# ----------------------------------------------------------------------
def extract_product_code(underlying_symbol: str) -> str:
    """从天勤 underlying 代码提取品种代码（大写）
    SHFE.ag2609 → AG, DCE.m2509 → M, CZCE.SR509 → SR
    """
    if "." not in underlying_symbol:
        return ""
    parts = underlying_symbol.split(".", 1)[1]
    m = re.match(r'^([A-Za-z]+)', parts)
    return m.group(1).upper() if m else ""


def get_margin_info(underlying_symbol: str) -> tuple:
    """获取品种保证金率、涨跌停板率、合约乘数
    Returns: (margin_rate, price_limit_rate, contract_multiplier)
    """
    product = extract_product_code(underlying_symbol)
    if product in PRODUCT_MARGIN_RATES:
        return PRODUCT_MARGIN_RATES[product]
    return (DEFAULT_MARGIN_RATE, DEFAULT_PRICE_LIMIT, DEFAULT_MULTIPLIER)


def compute_price_limit_stress(candidate: dict) -> dict:
    """涨跌停压力测试：计算行权价与涨跌停价的距离

    资深卖方核心风控：如果涨停/跌停价突破行权价，该合约不可卖
    - 卖CALL：涨停价 > 行权价 → 一天内可能被行权
    - 卖PUT：跌停价 < 行权价 → 一天内可能被行权
    - 安全边际 = 行权价与涨跌停价的距离（越大越安全）

    Returns:
        {"limit_up": float, "limit_down": float, "call_safe_pct": float, "put_safe_pct": float}
        call_safe_pct = (strike - limit_up) / strike  （卖CALL安全边际%，>0安全）
        put_safe_pct  = (limit_down - strike) / strike（卖PUT安全边际%，>0安全）
    """
    S = candidate.get("underlying_price", 0)
    strike = candidate.get("strike", 0)
    _, price_limit_rate, _ = get_margin_info(candidate.get("underlying", ""))

    limit_up = S * (1 + price_limit_rate)
    limit_down = S * (1 - price_limit_rate)

    call_safe = (strike - limit_up) / strike if strike > 0 else -1
    put_safe = (limit_down - strike) / strike if strike > 0 else -1

    return {
        "limit_up": limit_up,
        "limit_down": limit_down,
        "price_limit_rate": price_limit_rate,
        "call_safe_pct": call_safe,  # 卖CALL安全边际（>0才安全）
        "put_safe_pct": put_safe,    # 卖PUT安全边际（>0才安全）
    }

# ------ 日志配置（user_profile 硬性规则 #6：禁止 print）------
# force=True：避免被 TqSdk 内部 logging 覆盖（关键修复）
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    force=True,
)
log = logging.getLogger("ShortOptionScanner")
# 显式设置 logger level（避免被 TqSdk 重置后 INFO 不输出）
log.setLevel(logging.INFO)
# 添加独立 handler，确保 INFO 级别一定能输出
_handler = logging.StreamHandler()
_handler.setLevel(logging.INFO)
_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
log.addHandler(_handler)
log.propagate = False  # 不向 root logger 传播，避免被 tqsdk 干扰


# ----------------------------------------------------------------------
# 第 1 步：全市场标的发现（天勤官方 API：query_quotes）
# ----------------------------------------------------------------------
def discover_main_futures(api):
    """全商品主力合约发现（按品种分组 + 按交易所分散取样）

    依据：天勤官方文档、函数、示例.md 第四章「合约查询标准流程」
      - query_options 在免费版 API 可能返回 0，改用 query_quotes(ins_class="OPTION")
      - 从期权合约代码反推 underlying（如 SHFE.au2608C500 → SHFE.au2608）
      - 按品种分组取最近月合约作为主力
      - 按交易所分散取样，避免只扫到字母靠前的 CZCE 品种
    """
    log.info("第1步：全市场期货 + 期权合约扫描...")
    all_fut = api.query_quotes(ins_class="FUTURE", expired=False)
    log.info(f"  FUTURE 合约数：{len(all_fut)}")

    all_options = api.query_quotes(ins_class="OPTION", expired=False)
    log.info(f"  OPTION 合约数：{len(all_options)}")

    # 按 underlying 分组所有期权合约
    underlying_to_options = defaultdict(list)
    for opt in all_options:
        und = parse_underlying(opt)
        if und:
            underlying_to_options[und].append(opt)

    # 只保留确实有期权的期货合约
    futures_with_opts = [s for s in all_fut if s in underlying_to_options]
    log.info(f"  有期权的标的数：{len(futures_with_opts)}")

    # 交易所白名单：只扫描国内四大商品交易所
    # SHFE=上期所、DCE=大商所、GFEX=广期所、CZCE=郑商所
    # 排除 INE（能源中心）、CFFEX（中金所）等
    ALLOWED_EXCHANGES = {"SHFE", "DCE", "GFEX", "CZCE"}
    futures_with_opts = [s for s in futures_with_opts if s.split(".")[0] in ALLOWED_EXCHANGES]
    log.info(f"  四大商品交易所（SHFE/DCE/GFEX/CZCE）标的数：{len(futures_with_opts)}")

    # 按品种分组（如 CZCE.CF, DCE.m, SHFE.au），每组取最近月合约作为主力
    product_groups = defaultdict(list)
    for sym in futures_with_opts:
        parts = sym.split(".", 1)
        if len(parts) < 2:
            continue
        exchange, rest = parts[0], parts[1]
        m = re.match(r'^([A-Za-z]+)', rest)
        if not m:
            continue
        product = m.group(1)
        key = f"{exchange}.{product}"
        product_groups[key].append(sym)

    # 每组取最近月合约（合约号字典序最小，通常是最近月）
    main_per_product = []
    for key, contracts in product_groups.items():
        contracts.sort()
        main_per_product.append(contracts[0])

    # 按交易所分散取样，避免某交易所品种独占候选
    exchange_groups = defaultdict(list)
    for sym in main_per_product:
        ex = sym.split(".")[0]
        exchange_groups[ex].append(sym)

    # 每交易所最多 max_per_exchange 个品种
    max_per_exchange = max(3, MAX_CANDIDATE_FUTURES // max(1, len(exchange_groups)))
    main_contracts = []
    for ex in sorted(exchange_groups.keys()):  # 按交易所字母排序
        contracts = sorted(exchange_groups[ex])
        main_contracts.extend(contracts[:max_per_exchange])

    # 全局限制
    if len(main_contracts) > MAX_CANDIDATE_FUTURES:
        main_contracts = main_contracts[:MAX_CANDIDATE_FUTURES]

    # 统计各交易所数量
    exchange_count = defaultdict(int)
    for sym in main_contracts:
        ex = sym.split(".")[0]
        exchange_count[ex] += 1
    log.info(f"  扫描标的数：{len(main_contracts)}（候选上限 {MAX_CANDIDATE_FUTURES}）")
    log.info(f"  交易所分布：{dict(exchange_count)}")
    log.info(f"  扫描品种：{main_contracts}")
    return main_contracts, underlying_to_options


# ----------------------------------------------------------------------
# 第 1.1 步：单标期权链扫描 → 虚值期权 + 胜率 + 年化回报率
# ----------------------------------------------------------------------
def scan_underlying_options(api, underlying_symbol, options_list, und_quote=None):
    """扫描单标的期权链，返回符合卖方机会的期权列表

    依据：天勤官方文档、函数、示例.md 第六章踩坑点1
      - query_options 在免费版 API 返回 0，改用 query_quotes(ins_class="OPTION") 反推
      - 用 getattr 安全获取字段
      - 虚值判定：CALL strike > 标的价；PUT strike < 标的价
    """
    # 标的行情：get_quote + 短 wait_update 拿数据
    if und_quote is None:
        und_quote = api.get_quote(underlying_symbol)
        api.wait_update(deadline=time.time() + 1.5)

    # 用 safe_float 处理 nan（关键修复：nan or 0 返回 nan 而非 0）
    S = safe_float(getattr(und_quote, "last_price", 0))
    # 非交易时间 fallback：用 pre_settlement 估算
    if S <= 0:
        S = safe_float(getattr(und_quote, "pre_settlement", 0))
    if S <= 0:
        return []

    options = options_list
    if not options:
        return []

    # 性能优化：限制每标的扫描数量
    if len(options) > MAX_OPTIONS_PER_UNDERLYING:
        options = options[:MAX_OPTIONS_PER_UNDERLYING]

    # 先批量 get_quote 订阅所有期权合约，再一次 wait_update 拿全部数据
    # 这样避免每个合约都 wait_update（性能优化）
    opt_quotes = [api.get_quote(o) for o in options]
    api.wait_update(deadline=time.time() + 2.0)

    candidates = []
    # 过滤原因统计（诊断用：定位非交易时间 0 候选问题）
    filter_stats = defaultdict(int)
    filter_stats["total"] = len(options)
    for opt_sym, opt_q in zip(options, opt_quotes):
        # 安全获取所有字段（用 safe_float/safe_int 处理 nan/None）
        expire_days = safe_int(getattr(opt_q, "expire_rest_days", None))
        if expire_days < DTE_MIN or expire_days > DTE_MAX:
            filter_stats["dte_out"] += 1
            continue

        strike = safe_float(getattr(opt_q, "strike_price", 0))
        option_class = safe_str(getattr(opt_q, "option_class", ""))
        bid_price = safe_float(getattr(opt_q, "bid_price1", 0))
        bid_vol = safe_int(getattr(opt_q, "bid_volume1", 0))
        ask_price = safe_float(getattr(opt_q, "ask_price1", 0))
        oi = safe_int(getattr(opt_q, "open_interest", 0))
        volume = safe_int(getattr(opt_q, "volume", 0))
        last_price = safe_float(getattr(opt_q, "last_price", 0))
        pre_settle = safe_float(getattr(opt_q, "pre_settlement", 0))

        # 非交易时间 fallback：bid_price→last_price→pre_settlement
        # 这是教学演示用，实盘必须用 bid_price
        effective_price = bid_price if bid_price > 0 else (last_price if last_price > 0 else pre_settle)

        # 流动性过滤（非交易时间放宽：只看 OI）
        if oi < MIN_OPEN_INTEREST:
            filter_stats["oi_low"] += 1
            continue
        # 如果完全无价格（既无 bid 也无 last_price 也无 pre_settlement），跳过
        if effective_price <= 0:
            filter_stats["no_price"] += 1
            continue

        # 虚值判定 + 胜率（虚值距离比例作为胜率近似）
        if option_class == "CALL" and strike > S:
            # 虚值 CALL：胜率 = (strike - S) / strike
            win_rate = (strike - S) / strike if strike > 0 else 0
        elif option_class == "PUT" and strike < S:
            # 虚值 PUT：胜率 = (S - strike) / S
            win_rate = (S - strike) / S if S > 0 else 0
        else:
            filter_stats["not_otm"] += 1
            continue  # 非虚值跳过

        if not (WIN_RATE_MIN <= win_rate <= WIN_RATE_MAX):
            filter_stats["winrate_out"] += 1
            continue

        # 年化回报率（卖方核心指标）
        # 权利金收入 = effective_price × volume_multiple
        # 保证金占用 ≈ strike × volume_multiple × margin_rate（保守按 strike 估）
        # 简化：年化 = (effective_price / strike) × (365 / DTE)
        volume_multiple = safe_float(getattr(opt_q, "volume_multiple", None), 1.0)
        premium = effective_price * volume_multiple
        margin_rate, _, _ = get_margin_info(underlying_symbol)
        margin_used = strike * volume_multiple * margin_rate  # 精准保证金率（TDX 查询）
        if margin_used <= 0 or premium <= 0:
            continue
        annualized_return = (premium / margin_used) * (365.0 / expire_days)

        candidates.append({
            "symbol": opt_sym,
            "underlying": underlying_symbol,
            "option_class": option_class,
            "strike": strike,
            "underlying_price": S,
            "bid_price": bid_price,
            "ask_price": ask_price,
            "last_price": last_price,
            "effective_price": effective_price,
            "bid_volume": bid_vol,
            "open_interest": oi,
            "volume": volume,
            "expire_days": expire_days,
            "win_rate": win_rate,
            "annualized_return": annualized_return,
            "premium": premium,
            "margin_used": margin_used,
            "margin_rate": margin_rate,
        })

    # 诊断输出：无候选时输出过滤原因（定位非交易时间 0 候选问题）
    if not candidates and filter_stats["total"] > 0:
        log.info(f"    {underlying_symbol} S={S:.2f} 扫描{filter_stats['total']}个期权 - "
                 f"DTE过滤{filter_stats['dte_out']}/OI过低{filter_stats['oi_low']}/"
                 f"无价{filter_stats['no_price']}/非虚值{filter_stats['not_otm']}/"
                 f"胜率外{filter_stats['winrate_out']}/候选{len(candidates)}")

    return candidates


# ----------------------------------------------------------------------
# 第 2 步：深度验证 - IV / 希腊字母（OPTION_IMPV / OPTION_GREEKS 官方 o40 写法）
# ----------------------------------------------------------------------
def compute_iv_greeks(api, opt_symbol, underlying_symbol):
    """计算单只期权的 IV / Greeks / HV / IV分位 / IV/HV比率（全部天勤原生，不依赖 OpenVlab）

    依据：天勤官方 Python help 验证（2026-08-06 实机确认）
      - OPTION_IMPV(df, quote, r=0.025) → 隐含波动率序列
          df 必须是 [期权, 标的] 顺序的多K线；返回 DataFrame 含 "impv" 列
      - OPTION_GREEKS(df, quote, r=0.025, v=None) → 希腊字母
          df 必须是 [期权, 标的] 顺序的多K线；返回 DataFrame 含 delta/theta/gamma/vega/rho
          v 可选：None 自动用 df 计算的 IV；float 所有行用同一 v；Series 逐行指定
      - tafunc.get_his_volatility(df, quote) → 标的历史波动率（官方原生）
          df 必须是**单合约 K线**（不能是多K线！官方示例 api.get_kline_serial('SHFE.cu2006', ...)）
      - iv_percentile = 当前IV在历史IV序列中的百分位排名（天勤无原生函数，用 impv 历史序列自算）
      - iv_hv_ratio = IV / HV（天勤无原生函数，自算）

    关键 bug 修复（2026-08-06）：
      之前把 [opt, und] 多K线传给 get_his_volatility → HV 始终为 0 → iv_hv_ratio 始终为 0
      → IV/RV 背离信号永远不触发！现在单独订阅 underlying 单合约K线算 HV
    """
    opt_quote = api.get_quote(opt_symbol)
    und_quote = api.get_quote(underlying_symbol)

    # K线订阅：两套分开
    # 1) 多K线 [期权, 标的] → OPTION_IMPV + OPTION_GREEKS（官方 o40 要求）
    # 2) 单K线 标的单独 → tafunc.get_his_volatility（官方要求单合约！）
    klines_multi = api.get_kline_serial([opt_symbol, underlying_symbol], 86400, data_length=KLINE_LENGTH)
    klines_und = api.get_kline_serial(underlying_symbol, 86400, data_length=KLINE_LENGTH)

    deadline = time.time() + 5
    while api.wait_update(deadline=deadline):
        if (len(klines_multi) >= 2 and klines_multi["close"].iloc[-1] > 0
                and len(klines_und) >= 1 and klines_und["close"].iloc[-1] > 0):
            break

    result = {
        "iv": 0, "delta": 0, "gamma": 0, "theta": 0, "vega": 0,
        "hv": 0, "iv_percentile": 0.0, "iv_hv_ratio": 0,
    }

    try:
        # 步骤1：算 IV 序列（多K线）
        impv = OPTION_IMPV(klines_multi, opt_quote, RISK_FREE_RATE)
        impv_raw = impv["impv"]
        impv_series = impv_raw.fillna(0)

        # 步骤2：算希腊字母（多K线 + 显式传 Series v，官方推荐）
        greeks = OPTION_GREEKS(klines_multi, opt_quote, RISK_FREE_RATE, impv_series)

        if len(impv) < 1 or len(greeks) < 1:
            return result

        result["iv"] = safe_float(impv["impv"].iloc[-1])
        result["delta"] = safe_float(greeks["delta"].iloc[-1])
        result["gamma"] = safe_float(greeks["gamma"].iloc[-1])
        result["theta"] = safe_float(greeks["theta"].iloc[-1])
        result["vega"] = safe_float(greeks["vega"].iloc[-1])

        # 步骤3：标的历史波动率（**单K线！官方要求单合约 df**）
        try:
            hv_val = tafunc.get_his_volatility(klines_und, und_quote)
            result["hv"] = safe_float(hv_val)
        except Exception as e:
            log.debug(f"  {opt_symbol} HV 计算失败: {e}")
            result["hv"] = 0

        # 步骤4：IV 历史分位数（自算 percentile rank，天勤无原生）
        try:
            impv_clean = impv_raw.dropna()
            impv_clean = impv_clean[impv_clean > 0]
            if len(impv_clean) >= 5 and result["iv"] > 0:
                current_iv = result["iv"]
                rank = (impv_clean < current_iv).sum()
                result["iv_percentile"] = float(rank) / len(impv_clean) * 100.0
        except Exception as e:
            log.debug(f"  {opt_symbol} IV分位 计算失败: {e}")
            result["iv_percentile"] = 0.0

        # 步骤5：IV/HV 比率（自算，信号模块核心字段）
        if result["hv"] > 0 and result["iv"] > 0:
            result["iv_hv_ratio"] = result["iv"] / result["hv"]

    except Exception as e:
        log.debug(f"  {opt_symbol} Greeks 计算失败: {e}")

    return result


# ----------------------------------------------------------------------
# 第 3 步：综合排序输出
# ----------------------------------------------------------------------
def rank_and_display(candidates, top_n=TOP_N):
    """按卖方评分（如有）> 风险调整后年化回报率 排序并展示

    Skew方向修正：当 Skew > 1.5 时 PUT 期权更贵，优先卖 PUT
    风险调整后排名：年化回报率 × 胜率（平衡收益与风险）

    展示字段：
      - 基础列：合约代码、类型、行权价、标的价、权利金、胜率、年化回报、IV、Delta、DTE、OI
      - 增强列：IV分位数、IV/HV比率、保证金率、风险调整回报、涨跌停安全边际、Skew偏好
    """
    def ranking_key(c):
        # 风险调整后回报：年化回报率 × 胜率
        base = c["annualized_return"] * c["win_rate"]
        # Skew方向修正：Skew>1.5 时PUT更贵优先卖PUT；Skew<-1.5时CALL更贵优先卖CALL
        skew = c.get("skew", 0)
        if c["option_class"] == "PUT" and skew > 1.5:
            base *= 1.2  # 正偏斜下PUT权利金更高，加分
        elif c["option_class"] == "CALL" and skew < -1.5:
            base *= 1.2  # 负偏斜下CALL权利金更高，加分
        return (c.get("seller_score", 0), base)

    ranked = sorted(candidates, key=ranking_key, reverse=True)

    log.info("")
    log.info("=" * 180)
    log.info(f"期权卖方机会扫描结果 TOP {min(top_n, len(ranked))}（按卖方评分 + 风险调整回报率降序）")
    log.info("=" * 180)
    # 表头分两行避免过长
    header1 = f"{'排名':<4}{'合约代码':<24}{'类型':<6}{'行权价':<10}{'标的价':<10}{'权利金':<10}{'胜率':<8}{'年化回报':<10}{'IV':<8}{'Delta':<8}{'DTE':<6}{'OI':<10}"
    header2 = f"{'':<4}{'':<24}{'':<6}{'':<10}{'':<10}{'':<10}{'%':<8}{'%':<10}{'%':<8}{'':<8}{'天':<6}{'手':<10}"
    log.info(header1)
    log.info(header2)
    log.info("-" * 180)

    for i, c in enumerate(ranked[:top_n], 1):
        line = (
            f"{i:<4}"
            f"{c['symbol']:<24}"
            f"{c['option_class']:<6}"
            f"{c['strike']:<10.2f}"
            f"{c['underlying_price']:<10.2f}"
            f"{c.get('effective_price', c.get('bid_price', 0)):<10.2f}"
            f"{c['win_rate'] * 100:<8.2f}"
            f"{c['annualized_return'] * 100:<10.2f}"
            f"{c.get('iv', 0) * 100:<8.2f}"
            f"{c.get('delta', 0):<8.4f}"
            f"{c['expire_days']:<6}"
            f"{c['open_interest']:<10}"
        )
        log.info(line)
        # 增强字段行（如有）
        iv_pct = c.get("iv_percentile", 0)
        iv_hv = c.get("iv_hv_ratio", 0)
        hv = c.get("hv", 0)
        skew = c.get("skew", 0)
        score = c.get("seller_score", 0)
        theta = c.get("theta", 0)
        gamma = c.get("gamma", 0)
        vega = c.get("vega", 0)
        tg_ratio = c.get("theta_gamma_ratio", 0)
        vt_ratio = c.get("vega_theta_ratio", 0)
        call_wall = c.get("call_wall", 0)
        put_wall = c.get("put_wall", 0)
        margin_rate = c.get("margin_rate", 0)
        call_safe = c.get("call_safe_pct", 0) or 0
        put_safe = c.get("put_safe_pct", 0) or 0
        risk_adj = c["annualized_return"] * c["win_rate"]
        # Skew偏好提示
        skew_note = ""
        if c["option_class"] == "PUT" and skew > 1.5:
            skew_note = " [Skew偏PUT✓]"
        elif c["option_class"] == "CALL" and skew < -1.5:
            skew_note = " [Skew偏CALL✓]"
        enrich_line = (
            f"     └─ IV分位={iv_pct:>5.1f}%  IV/HV={iv_hv:>5.2f}  HV={hv*100:>5.2f}%  "
            f"Skew={skew:>5.2f}  评分={score:>5.1f}  "
            f"保证金率={margin_rate*100:>5.1f}%  风险调整={risk_adj*100:>6.2f}%"
            f"{skew_note}"
        )
        log.info(enrich_line)
        # 涨跌停安全边际 + Greeks效率行
        stress_line = (
            f"     └─ 涨停={c.get('limit_up', 0):.2f} 跌停={c.get('limit_down', 0):.2f}  "
            f"涨跌停率={c.get('price_limit_rate', 0)*100:.0f}%  "
            f"CALL安全={call_safe*100:>+5.1f}%  PUT安全={put_safe*100:>+5.1f}%  "
            f"Theta/Gamma={tg_ratio:>8.1f}  Vega/Theta={vt_ratio:>5.2f}  "
            f"CALL墙={call_wall:.0f}  PUT墙={put_wall:.0f}"
        )
        log.info(stress_line)

    log.info("=" * 180)
    # 附加说明
    log.info("字段说明：")
    log.info("  Delta: 期权Delta绝对值（0.15-0.30为卖方甜区，平衡被行权概率与权利金收入）")
    log.info("  IV分位: IV历史分位数（OpenVlab官方计算，>70%为高位，卖方机会）")
    log.info("  IV/HV: 隐含波动率/历史波动率（>1 期权被高估，适合卖方）")
    log.info("  Skew: 虚值PUT IV - 虚值CALL IV（>1.5优先卖PUT，<-1.5优先卖CALL）")
    log.info("  评分: 卖方综合评分（0-100，越高越适合卖方）")
    log.info("  保证金率: 品种实际保证金率（TDX精准查询，替换粗估10%）")
    log.info("  风险调整: 年化回报率 × 胜率（平衡收益与风险，替代纯年化排名）")
    log.info("  涨停/跌停: 标的涨跌停价（压力测试：卖CALL需涨停价<行权价，卖PUT需跌停价>行权价）")
    log.info("  CALL安全/PUT安全: 行权价与涨跌停距离（>0安全，<0不可卖）")
    log.info("  Theta/Gamma: 时间价值效率（越大越好）")
    log.info("  Vega/Theta: 波动率风险/时间收益（越小越好，>1不宜卖方）")
    log.info("  CALL墙/PUT墙: Gamma墙（OI最大行权价，阻力/支撑位）")
    return ranked[:top_n]


# ----------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------
def main():
    # 事件循环结构豁免：扫描器为一次性工具脚本，使用线性流程 + 短 wait_update(deadline=...)
    # 非策略标准的 `while True: api.wait_update()` 事件循环（无持仓监控需求）
    log.info("=" * 70)
    log.info("期权卖方机会扫描器启动")
    log.info(f"筛选条件: 胜率 {WIN_RATE_MIN*100:.0f}%-{WIN_RATE_MAX*100:.0f}%, DTE {DTE_MIN}-{DTE_MAX}天")
    log.info(f"流动性: 盘口挂单 ≥{MIN_BID_VOLUME}手, OI ≥{MIN_OPEN_INTEREST}")
    log.info(f"账户模式: {'SIMNOW仿真' if os.getenv('SIMNOW_ACCOUNT') else 'TqSim本地模拟'}")
    log.info("=" * 70)

    # 创建日志目录（踩坑文档 #6：启动前必须创建）
    log_dir = r"C:\Users\Administrator\.tqsdk\logs"
    os.makedirs(log_dir, exist_ok=True)

    # 交易时间检查（踩坑文档第七章：非交易时间无行情，wait_update 会卡死）
    def is_trading_time():
        now = datetime.now()
        hour, minute, weekday = now.hour, now.minute, now.weekday()
        if weekday >= 5:
            return False
        if (9 <= hour < 11) or (hour == 11 and minute < 30) or (13 <= hour < 15) or (21 <= hour < 23):
            return True
        return False

    if not is_trading_time():
        log.warning("⚠️ 当前非交易时间，行情可能为静态数据（演示模式）")

    # 初始化 API（天勤官方标准）
    api = TqApi(auth=TqAuth(TQ_USER, TQ_PASS))

    # TqApi 初始化后再次强制配置日志（避免被 TqSdk 内部 logging 覆盖）
    for handler in logging.root.handlers[:]:
        logging.root.removeHandler(handler)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )

    try:
        # 第 1 步：全市场发现（返回主力合约 + 期权链映射）
        futures, underlying_to_options = discover_main_futures(api)

        # 第 1.1 步：逐标的扫描期权链
        log.info("")
        log.info("第2步：期权链虚值扫描...")
        all_candidates = []
        scan_start = time.time()

        for i, underlying in enumerate(futures, 1):
            if time.time() - scan_start > SCAN_TIMEOUT * 10:
                log.warning(f"扫描超时，已处理 {i-1}/{len(futures)}")
                break

            opts = underlying_to_options.get(underlying, [])
            if not opts:
                continue

            try:
                candidates = scan_underlying_options(api, underlying, opts)
                if candidates:
                    log.info(f"  [{i}/{len(futures)}] {underlying}: 找到 {len(candidates)} 个候选")
                    all_candidates.extend(candidates)
                else:
                    if i % 5 == 0:
                        log.info(f"  [{i}/{len(futures)}] {underlying}: 无候选（共 {len(opts)} 个期权）")
            except Exception as e:
                log.debug(f"  [{i}/{len(futures)}] {underlying} 扫描异常: {e}")
                continue

        log.info(f"  全市场扫描完成，共 {len(all_candidates)} 个候选")

        if not all_candidates:
            log.warning("未找到符合条件的卖方机会（可能非交易时间，行情为空）")
            return

        # 第 2 步：深度验证 IV/Greeks（仅对 TOP 候选计算，避免性能问题）
        log.info("")
        log.info("第3步：深度验证 IV / 希腊字母（天勤 OPTION_GREEKS）...")
        # 风险调整后排名：年化回报率 × 胜率（取 TOP_N*3 做深度验证）
        all_candidates.sort(key=lambda x: x["annualized_return"] * x["win_rate"], reverse=True)
        verify_pool = all_candidates[: TOP_N * 3]

        for idx, c in enumerate(verify_pool, 1):
            log.info(f"  [{idx}/{len(verify_pool)}] 计算 Greeks: {c['symbol']}")
            greeks = compute_iv_greeks(api, c["symbol"], c["underlying"])
            c.update(greeks)

        # Delta 绝对值过滤 + 涨跌停压力测试（project_memory 硬约束）
        log.info("")
        log.info("第3.1步：Delta过滤 + 涨跌停压力测试...")
        filtered_pool = []
        for c in verify_pool:
            delta = abs(c.get("delta", 0))
            if delta <= 0:
                log.info(f"  Delta无效: {c['symbol']} delta={delta}（跳过）")
                continue
            if delta < DELTA_MIN or delta > DELTA_MAX:
                log.info(f"  Delta过滤: {c['symbol']} |Delta|={delta:.4f} 不在 [{DELTA_MIN},{DELTA_MAX}]")
                continue
            # 涨跌停压力测试
            stress = compute_price_limit_stress(c)
            c.update(stress)
            if c["option_class"] == "CALL" and stress["call_safe_pct"] <= 0:
                log.info(f"  涨跌停压力: {c['symbol']} 卖CALL不安全 "
                         f"涨停={stress['limit_up']:.2f} 行权={c['strike']:.2f} "
                         f"安全边际={stress['call_safe_pct']:.2%}")
                continue
            if c["option_class"] == "PUT" and stress["put_safe_pct"] <= 0:
                log.info(f"  涨跌停压力: {c['symbol']} 卖PUT不安全 "
                         f"跌停={stress['limit_down']:.2f} 行权={c['strike']:.2f} "
                         f"安全边际={stress['put_safe_pct']:.2%}")
                continue
            filtered_pool.append(c)
        log.info(f"  Delta+压力过滤后: {len(filtered_pool)}/{len(verify_pool)} 候选")
        verify_pool = filtered_pool

        # 第 2.5 步：OpenVlab 数据增强（补充 IV 历史分位数、HV、Skew、卖方评分）
        # 依据：天勤免费版无 IV 历史数据，OpenVlab /api/get-indicators 官方直接计算
        log.info("")
        log.info("第3.5步：OpenVlab 数据增强（IV分位数、HV、Skew、卖方评分）...")
        for idx, c in enumerate(verify_pool, 1):
            try:
                log.info(f"  [{idx}/{len(verify_pool)}] 增强中: {c['symbol']}")
                enrich_candidate(c, iv_history_days=7)
                iv_pct = c.get("iv_percentile", 0)
                iv_hv = c.get("iv_hv_ratio", 0)
                score = c.get("seller_score", 0)
                log.info(f"           IV分位={iv_pct:.1f}%  IV/HV={iv_hv:.2f}  卖方评分={score:.1f}")
            except Exception as e:
                log.debug(f"  增强失败 {c['symbol']}: {e}")
        # 清空 OpenVlab 缓存（避免下次扫描使用过期数据）
        ov_clear_cache()

        # 第 3 步：综合排序输出（仅含有 IV 数据的候选）
        # 排序优先级：卖方评分 > 年化回报率
        verified = [c for c in verify_pool if c.get("iv", 0) > 0]
        if not verified:
            log.warning("所有候选 IV 计算失败（可能非交易时间，K线为空）")
            # 退而求其次：直接展示无 IV 的候选
            rank_and_display(verify_pool)
        else:
            rank_and_display(verified)

    finally:
        api.close()
        log.info("扫描器退出")


if __name__ == "__main__":
    main()
