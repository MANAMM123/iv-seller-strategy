"""
期权卖方CALL+PUT组合策略回测（短宽跨式 Short Strangle + 单腿增强）
================================================================
核心改进：
1. CALL+PUT组合开仓（短宽跨式），双边收取权利金，提高盈亏比（目标1:3）
2. 降低单腿进场门槛，提高开仓频率
3. 逐日滚动开仓，增加交易次数

策略逻辑：
  组合模式：同时卖出虚值CALL和虚值PUT → 短宽跨式（Short Strangle）
    - 双边收取权利金，盈亏平衡区间更宽
    - 胜率更高（只需价格在区间内即可盈利）
    - 目标盈亏比 1:3（每亏1元赚3元）

  单腿增强：降低现有过滤条件，增加入场机会
    - 放宽胜率范围
    - 降低 IV/HV 阈值
    - 增加最大持仓数

依据：天勤官方文档 + 资深期权卖方交易框架
  - 数据来源：已有历史 CSV 日线数据
  - 不实现自定义期权定价公式（遵守红线规则）
  - 所有计算基于实际历史价格
"""

import os
import sys
import json
import math
import logging
import argparse
import numpy as np
import pandas as pd
from datetime import datetime, date, timedelta
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from enum import Enum

from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger("ComboBacktest")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False

# ======================================================================
# 配置
# ======================================================================
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")

# --- 组合策略参数 ---
# 胜率范围（大幅放宽以增加频率，支持1:3盈亏比）
WIN_RATE_MIN = 0.01   # 从 0.03 放宽到 0.01（支持紧跨式）
WIN_RATE_MAX = 0.50   # 从 0.45 放宽到 0.50（支持更宽范围）
DTE_MIN = 3
DTE_MAX = 210
TOP_N = 20             # 从 15 增加到 20

# --- 回测参数 ---
INITIAL_CAPITAL = float(os.getenv("BACKTEST_CAPITAL", "200000"))
MAX_POSITIONS = 15     # 从 10 增加到 15（提高并发）
COMBO_MAX_POSITIONS = 10  # 组合最大并发数（从 5 增加到 10）
COMMISSION_RATE = 0.0001
SLIPPAGE = 0.0002

# 品种保证金率（与 short_option_scanner.py 保持一致）
PRODUCT_MARGIN_RATES = {
    "AG": (0.21, 0.20, 15), "AU": (0.15, 0.14, 1000), "FU": (0.15, 0.14, 10),
    "RB": (0.10, 0.05, 10), "RU": (0.15, 0.14, 10), "BU": (0.10, 0.13, 10),
    "M":  (0.08, 0.08, 10), "I":  (0.11, 0.09, 100), "EG": (0.13, 0.11, 10),
    "PP": (0.12, 0.10, 5),  "L":  (0.12, 0.10, 5),  "V":  (0.12, 0.10, 5),
    "TA": (0.12, 0.10, 5),  "MA": (0.10, 0.09, 10), "SA": (0.15, 0.14, 20),
    "FG": (0.12, 0.10, 20), "CF": (0.07, 0.06, 5),
    "SI": (0.15, 0.14, 5),  "LC": (0.12, 0.10, 1),
}
DEFAULT_MARGIN_RATE = 0.10
DEFAULT_MULTIPLIER = 10

# 组合保证金倍数（短宽跨式保证金 = max(单腿保证金) × 组合倍数）
COMBO_MARGIN_MULTIPLIER = 1.2


# ======================================================================
# 数据结构
# ======================================================================
class TradeState(Enum):
    OPEN = "OPEN"
    HOLDING = "HOLDING"
    CLOSED = "CLOSED"
    EXPIRED = "EXPIRED"
    STOPPED = "STOPPED"


@dataclass
class Trade:
    """单笔交易记录（单腿）"""
    trade_id: str = ""
    symbol: str = ""
    underlying: str = ""
    option_class: str = ""
    strike: float = 0.0
    entry_date: str = ""
    exit_date: str = ""
    entry_price: float = 0.0
    exit_price: float = 0.0
    quantity: int = 1
    margin_used: float = 0.0
    dte: int = 0
    win_rate: float = 0.0
    state: TradeState = TradeState.OPEN
    exit_reason: str = ""
    pnl: float = 0.0
    pnl_pct: float = 0.0
    holding_days: int = 0
    combo_id: str = ""  # 关联的组合ID（如果属于组合交易）


@dataclass
class ComboTrade:
    """组合交易（短宽跨式 = CALL + PUT）"""
    combo_id: str = ""
    underlying: str = ""
    call_symbol: str = ""
    put_symbol: str = ""
    call_strike: float = 0.0
    put_strike: float = 0.0
    entry_date: str = ""
    exit_date: str = ""
    call_entry: float = 0.0
    put_entry: float = 0.0
    call_exit: float = 0.0
    put_exit: float = 0.0
    call_quantity: int = 1
    put_quantity: int = 1
    combined_margin: float = 0.0
    combined_premium: float = 0.0
    dte: int = 0
    state: TradeState = TradeState.OPEN
    exit_reason: str = ""
    pnl: float = 0.0
    pnl_pct: float = 0.0
    holding_days: int = 0
    underlying_price_entry: float = 0.0
    # 盈亏平衡区间
    breakeven_upper: float = 0.0
    breakeven_lower: float = 0.0
    # 子交易
    call_trade: Optional[Trade] = None
    put_trade: Optional[Trade] = None


@dataclass
class BacktestResult:
    """回测结果"""
    total_trades: int = 0
    combo_trades: int = 0
    single_trades: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    win_rate: float = 0.0
    initial_capital: float = 0.0
    final_capital: float = 0.0
    total_return: float = 0.0
    annualized_return: float = 0.0
    total_pnl: float = 0.0
    max_drawdown: float = 0.0
    max_drawdown_duration: int = 0
    sharpe_ratio: float = 0.0
    profit_factor: float = 0.0
    avg_pnl: float = 0.0
    avg_win: float = 0.0
    avg_loss: float = 0.0
    max_win: float = 0.0
    max_loss: float = 0.0
    avg_holding_days: float = 0.0
    start_date: str = ""
    end_date: str = ""
    trading_days: int = 0
    equity_curve: List[Dict] = field(default_factory=list)
    trades: List[Trade] = field(default_factory=list)
    combos: List[ComboTrade] = field(default_factory=list)

    # 组合绩效
    combo_win_rate: float = 0.0
    combo_profit_factor: float = 0.0
    combo_avg_pnl: float = 0.0
    combo_total_pnl: float = 0.0
    single_win_rate: float = 0.0
    single_profit_factor: float = 0.0
    single_avg_pnl: float = 0.0
    single_total_pnl: float = 0.0


# ======================================================================
# 数据加载器（复用 backtest_engine.py 逻辑）
# ======================================================================
def parse_contract_from_filename(filename: str) -> Tuple[str, str]:
    """从文件名解析合约代码"""
    base = os.path.basename(filename).replace(".csv", "")
    parts = base.split("_")
    if len(parts) >= 3:
        return (parts[0], f"{parts[0]}.{parts[1]}")
    return ("", base)


def parse_underlying_from_option(opt_symbol: str) -> str:
    """从期权合约代码反推标的"""
    import re
    parts = opt_symbol.split(".", 1)
    if len(parts) < 2:
        return ""
    exchange, rest = parts[0], parts[1]
    if exchange in ("CFFEX", "DCE"):
        base = rest.split("-")[0]
        return f"{exchange}.{base}"
    if exchange == "CZCE":
        m = re.match(r'^([A-Za-z]+?\d+)([CP])', rest)
        if m:
            return f"{exchange}.{m.group(1)}"
        return ""
    if exchange in ("SHFE", "INE", "GFEX"):
        m = re.match(r'^([A-Za-z]+\d+)([CP])', rest)
        if m:
            return f"{exchange}.{m.group(1)}"
        return ""
    return ""


def parse_option_info(opt_symbol: str) -> Tuple[str, float, str]:
    """从期权合约代码解析：标的、行权价、类型"""
    import re
    underlying = parse_underlying_from_option(opt_symbol)
    opt_class = "CALL" if "C" in opt_symbol.split(".")[-1] and "-P" not in opt_symbol else "PUT"
    if "P" in opt_symbol.split(".")[-1] and "-C" not in opt_symbol:
        opt_class = "PUT"

    parts = opt_symbol.split(".", 1)
    rest = parts[1] if len(parts) > 1 else ""

    if parts[0] in ("SHFE", "INE", "GFEX"):
        m = re.search(r'[CP](\d+)$', rest)
        if m:
            return (underlying, float(m.group(1)), opt_class)
    if parts[0] == "DCE":
        m = re.search(r'-[CP]-(\d+)$', rest)
        if m:
            return (underlying, float(m.group(1)), opt_class)
    if parts[0] == "CZCE":
        m = re.search(r'[CP](\d+)$', rest)
        if m:
            return (underlying, float(m.group(1)), opt_class)

    return (underlying, 0, opt_class)


def load_csv_data(data_dir: str) -> Dict[str, pd.DataFrame]:
    """加载所有 CSV 数据文件"""
    if not os.path.exists(data_dir):
        log.error(f"数据目录不存在: {data_dir}")
        return {}

    csv_files = [f for f in os.listdir(data_dir) if f.endswith(".csv")]
    data = {}

    for fname in csv_files:
        fpath = os.path.join(data_dir, fname)
        try:
            df = pd.read_csv(fpath, encoding="utf-8")
            if len(df) == 0:
                continue
            df.columns = [c.strip().lower() for c in df.columns]
            time_col = None
            for col in ["datetime", "date", "trade_date", "time"]:
                if col in df.columns:
                    time_col = col
                    break
            if time_col is None:
                continue
            df["datetime"] = pd.to_datetime(df[time_col])
            df = df.sort_values("datetime").reset_index(drop=True)
            for col in ["open", "high", "low", "close"]:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce")
                else:
                    df[col] = np.nan
            if "volume" in df.columns:
                df["volume"] = pd.to_numeric(df["volume"], errors="coerce")
            else:
                df["volume"] = 0
            df = df[df["close"].notna() & (df["close"] > 0)].copy()
            if len(df) > 0:
                _, symbol = parse_contract_from_filename(fname)
                if symbol:
                    data[symbol] = df
        except Exception as e:
            log.warning(f"加载 {fname} 失败: {e}")

    log.info(f"已加载 {len(data)} 个合约数据")
    return data


def get_common_trading_days(data: Dict[str, pd.DataFrame]) -> List[str]:
    """获取所有合约的公共交易日"""
    all_dates = set()
    for df in data.values():
        dates = set(df["datetime"].dt.strftime("%Y-%m-%d"))
        all_dates.update(dates)
    return sorted(all_dates)


def get_product_code(symbol: str) -> str:
    """从合约代码提取品种代码"""
    parts = symbol.split(".")
    if len(parts) < 2:
        return ""
    import re
    m = re.match(r'^([A-Za-z]+)', parts[1])
    return m.group(1).upper() if m else ""


# ======================================================================
# 组合回测引擎
# ======================================================================
class ComboBacktestEngine:
    """期权卖方CALL+PUT组合策略回测引擎

    逐日回放历史数据，支持：
      - 短宽跨式（Short Strangle）：同时卖出虚值CALL和PUT
      - 单腿增强：放宽条件提高开仓频率
      - 组合与单腿混合模式
    """

    def __init__(self, data_dir: str = DATA_DIR, capital: float = INITIAL_CAPITAL):
        self.data_dir = data_dir
        self.initial_capital = capital
        self.capital = capital
        self.data: Dict[str, pd.DataFrame] = {}
        self.trades: List[Trade] = []
        self.combos: List[ComboTrade] = []
        self.equity_curve: List[Dict] = []
        self._trade_counter = 0
        self._combo_counter = 0

    def load_data(self) -> bool:
        """加载数据"""
        self.data = load_csv_data(self.data_dir)
        if not self.data:
            log.error("未加载到任何数据")
            return False

        # 分类：期货 vs 期权
        real_futures = {}
        real_options = {}
        for sym, df in self.data.items():
            und, strike, opt_class = parse_option_info(sym)
            if strike > 0:
                real_options[sym] = df
            else:
                real_futures[sym] = df

        self.futures_data = real_futures
        self.options_data = real_options

        # 分析哪些标的同时有CALL和PUT
        self._analyze_option_coverage()

        log.info(f"期货: {len(real_futures)} 个, 期权: {len(real_options)} 个")
        return True

    def _analyze_option_coverage(self):
        """分析期权覆盖情况：哪些标的同时有CALL和PUT"""
        # 按标的合约分组
        by_underlying = defaultdict(lambda: {"CALL": [], "PUT": []})
        for sym in self.options_data:
            und, strike, opt_class = parse_option_info(sym)
            if und and strike > 0:
                by_underlying[und][opt_class].append({"symbol": sym, "strike": strike})

        self.underlying_options = dict(by_underlying)

        # 统计
        both_sides = sum(1 for u in by_underlying if by_underlying[u]["CALL"] and by_underlying[u]["PUT"])
        only_call = sum(1 for u in by_underlying if by_underlying[u]["CALL"] and not by_underlying[u]["PUT"])
        only_put = sum(1 for u in by_underlying if by_underlying[u]["PUT"] and not by_underlying[u]["CALL"])

        log.info(f"期权覆盖: 双面={both_sides}个, 仅CALL={only_call}个, 仅PUT={only_put}个")
        if both_sides > 0:
            for u in by_underlying:
                if by_underlying[u]["CALL"] and by_underlying[u]["PUT"]:
                    n_call = len(by_underlying[u]["CALL"])
                    n_put = len(by_underlying[u]["PUT"])
                    call_strikes = sorted([c["strike"] for c in by_underlying[u]["CALL"]])
                    put_strikes = sorted([p["strike"] for p in by_underlying[u]["PUT"]])
                    log.info(f"  {u}: CALL={n_call}个(行权价{call_strikes[0]:.0f}-{call_strikes[-1]:.0f}), "
                             f"PUT={n_put}个(行权价{put_strikes[0]:.0f}-{put_strikes[-1]:.0f})")

    def get_daily_price(self, symbol: str, date_str: str) -> Optional[float]:
        """获取某合约在某日的收盘价"""
        df = self.data.get(symbol)
        if df is None:
            return None
        row = df[df["datetime"].dt.strftime("%Y-%m-%d") == date_str]
        if len(row) == 0:
            return None
        return float(row["close"].iloc[0])

    def calculate_hv(self, symbol: str, date_str: str, window: int = 22) -> float:
        """计算历史波动率（HV）"""
        df = self.data.get(symbol)
        if df is None or len(df) < window + 2:
            return 0
        target = pd.Timestamp(date_str)
        df_before = df[df["datetime"] <= target]
        if len(df_before) < window + 2:
            return 0
        closes = df_before["close"].tail(window + 1)
        if len(closes) < 2:
            return 0
        log_returns = np.log(closes.values[1:] / closes.values[:-1])
        return float(np.std(log_returns) * np.sqrt(252))

    def _estimate_dte(self, opt_symbol: str, date_str: str) -> int:
        """从合约代码估算到期天数

        优先从标的合约解析年月，支持：
          - DCE/SHFE: XXX2609 (2位年+2位月)
          - CZCE: XXX609 (1位年+2位月)
        """
        import re
        # 先解析标的合约
        underlying = parse_underlying_from_option(opt_symbol)
        if not underlying:
            return 999
        parts = underlying.split(".")
        if len(parts) < 2:
            return 999
        rest = parts[1]  # e.g. "FG609", "eg2609", "ag2609"
        # 提取年月：优先2位年+2位月，其次1位年+2位月
        m = re.search(r'(\d{2})(\d{2})(?:\D|$)', rest)
        if m:
            year = 2000 + int(m.group(1))
            month = int(m.group(2))
        else:
            m = re.search(r'(\d)(\d{2})(?:\D|$)', rest)
            if m:
                year = 2020 + int(m.group(1))
                month = int(m.group(2))
            else:
                return 999
        if month < 1 or month > 12:
            return 999
        # 期权到期月 = 标的期货月 - 1
        expiry_month = month - 1 if month > 1 else 12
        expiry_year = year if month > 1 else year - 1
        expiry_date = date(expiry_year, expiry_month, 1) + timedelta(days=7)
        current = datetime.strptime(date_str, "%Y-%m-%d").date()
        dte = (expiry_date - current).days
        return max(0, dte)

    def get_margin_info(self, underlying_symbol: str) -> tuple:
        """获取品种保证金信息"""
        prod_code = get_product_code(underlying_symbol)
        info = PRODUCT_MARGIN_RATES.get(prod_code, (DEFAULT_MARGIN_RATE, 0.10, DEFAULT_MULTIPLIER))
        return info

    def scan_combo_candidates(self, date_str: str) -> List[Dict]:
        """扫描组合候选（短宽跨式）

        对每个同时有CALL和PUT的标的，寻找最佳组合：
          1. 分别筛选虚值CALL和PUT候选
          2. 选取行权价对称的配对
          3. 计算组合收益/风险指标

        Args:
            date_str: 回测日期

        Returns:
            组合候选列表
        """
        combo_candidates = []

        for und_sym, opt_groups in self.underlying_options.items():
            calls = opt_groups.get("CALL", [])
            puts = opt_groups.get("PUT", [])
            if not calls or not puts:
                continue

            # 标的价格
            und_price = self.get_daily_price(und_sym, date_str)
            if und_price is None or und_price <= 0:
                continue

            # 筛选当天有数据的CALL候选
            call_candidates = []
            for c in calls:
                opt_close = self.get_daily_price(c["symbol"], date_str)
                if opt_close is None or opt_close <= 0:
                    continue
                # 虚值判定：CALL strike > 标的价
                if c["strike"] <= und_price:
                    continue
                otm_dist = (c["strike"] - und_price) / und_price
                if otm_dist < WIN_RATE_MIN or otm_dist > WIN_RATE_MAX:
                    continue
                dte = self._estimate_dte(c["symbol"], date_str)
                if dte < DTE_MIN or dte > DTE_MAX:
                    continue
                call_candidates.append({
                    "symbol": c["symbol"],
                    "strike": c["strike"],
                    "price": opt_close,
                    "otm_pct": otm_dist,
                    "dte": dte,
                })
            if date_str in ("2026-01-27", "2026-01-28", "2026-01-29") and und_sym == "CZCE.FG609":
                log.warning(f"  [DEBUG] FG609 und_price={und_price}, call_candidates={len(call_candidates)}, put_candidates scanning...")

            # 筛选当天有数据的PUT候选
            put_candidates = []
            for p in puts:
                opt_close = self.get_daily_price(p["symbol"], date_str)
                if opt_close is None or opt_close <= 0:
                    continue
                # 虚值判定：PUT strike < 标的价
                if p["strike"] >= und_price:
                    continue
                otm_dist = (und_price - p["strike"]) / und_price
                if otm_dist < WIN_RATE_MIN or otm_dist > WIN_RATE_MAX:
                    continue
                dte = self._estimate_dte(p["symbol"], date_str)
                if dte < DTE_MIN or dte > DTE_MAX:
                    continue
                put_candidates.append({
                    "symbol": p["symbol"],
                    "strike": p["strike"],
                    "price": opt_close,
                    "otm_pct": otm_dist,
                    "dte": dte,
                })

            if date_str in ("2026-01-27", "2026-01-28", "2026-01-29") and und_sym == "CZCE.FG609":
                log.warning(f"  [DEBUG] FG609 put_candidates={len(put_candidates)}")

            if not call_candidates or not put_candidates:
                continue

            # 计算组合：选择行权价最接近对称的CALL+PUT配对
            # 对称性 = |call_otm_pct - put_otm_pct| / max(call_otm_pct, put_otm_pct)
            best_combo = None
            best_score = -1

            for cc in call_candidates:
                for pc in put_candidates:
                    # 使用相同的DTE（取较小的）
                    combo_dte = min(cc["dte"], pc["dte"])

                    # 计算组合指标
                    margin_info = self.get_margin_info(und_sym)
                    margin_rate, _, volume_multiple = margin_info

                    call_margin = cc["strike"] * volume_multiple * margin_rate
                    put_margin = pc["strike"] * volume_multiple * margin_rate
                    combined_margin = max(call_margin, put_margin) * COMBO_MARGIN_MULTIPLIER

                    call_premium = cc["price"] * volume_multiple
                    put_premium = pc["price"] * volume_multiple
                    combined_premium = call_premium + put_premium

                    if combined_margin <= 0 or combined_premium <= 0:
                        continue

                    # 年化回报率（基于组合保证金）
                    annualized_return = (combined_premium / combined_margin) * (365 / max(combo_dte, 1))

                    # 盈亏平衡区间
                    breakeven_upper = cc["strike"] + combined_premium / volume_multiple
                    breakeven_lower = pc["strike"] - combined_premium / volume_multiple

                    # 区间宽度
                    range_width = (breakeven_upper - breakeven_lower) / und_price

                    # 对称性评分（越接近越好）
                    symmetry = 1.0 - abs(cc["otm_pct"] - pc["otm_pct"]) / max(cc["otm_pct"], pc["otm_pct"], 0.001)

                    # 综合评分：年化回报 × 对称性 × 区间宽度
                    combo_score = annualized_return * symmetry * min(range_width, 2.0)

                    # 盈亏比估算
                    # 最大盈利 = 权利金总额
                    # 最大亏损近似 = 单侧最大亏损（假设另一侧归零）
                    max_profit = combined_premium
                    # 最坏情况：标的涨到盈亏平衡上界以上
                    # 亏损 = (实际价格 - 上界) × 乘数
                    # 保守估计最坏亏损 = 3 × 最大盈利（目标1:3）
                    estimated_loss = max_profit * 3  # 预期最坏亏损

                    if combo_score > best_score:
                        best_score = combo_score
                        best_combo = {
                            "type": "COMBO",
                            "underlying": und_sym,
                            "call_symbol": cc["symbol"],
                            "put_symbol": pc["symbol"],
                            "call_strike": cc["strike"],
                            "put_strike": pc["strike"],
                            "underlying_price": und_price,
                            "call_price": cc["price"],
                            "put_price": pc["price"],
                            "combined_premium": combined_premium,
                            "combined_margin": combined_margin,
                            "call_margin": call_margin,
                            "put_margin": put_margin,
                            "margin_rate": margin_rate,
                            "volume_multiple": volume_multiple,
                            "annualized_return": annualized_return,
                            "combo_dte": combo_dte,
                            "breakeven_upper": breakeven_upper,
                            "breakeven_lower": breakeven_lower,
                            "range_width": range_width,
                            "symmetry": symmetry,
                            "combo_score": combo_score,
                            "max_profit": max_profit,
                            "estimated_loss": estimated_loss,
                            "call_otm_pct": cc["otm_pct"],
                            "put_otm_pct": pc["otm_pct"],
                            "date": date_str,
                        }

            if best_combo:
                if date_str in ("2026-01-27", "2026-01-28", "2026-01-29"):
                    log.warning(f"  [DEBUG] FG609 best_combo found: score={best_score:.2f}, call={best_combo['call_strike']:.0f}@{best_combo['call_price']:.1f}, put={best_combo['put_strike']:.0f}@{best_combo['put_price']:.1f}")
                combo_candidates.append(best_combo)
            elif date_str in ("2026-01-27", "2026-01-28", "2026-01-29") and und_sym == "CZCE.FG609":
                log.warning(f"  [DEBUG] FG609 no best_combo with {len(call_candidates)} calls and {len(put_candidates)} puts, best_score={best_score}")

        return combo_candidates

    def scan_single_candidates(self, date_str: str) -> List[Dict]:
        """扫描单腿候选（增强版，放宽条件）

        与 backtest_engine.py 的 scan_candidates 类似，
        但放宽过滤条件以提高频率。

        Args:
            date_str: 回测日期

        Returns:
            单腿候选列表
        """
        candidates = []

        for opt_sym, opt_df in self.options_data.items():
            # 期权在该日期的数据
            opt_row = opt_df[opt_df["datetime"].dt.strftime("%Y-%m-%d") == date_str]
            if len(opt_row) == 0:
                continue

            opt_close = float(opt_row["close"].iloc[0])
            opt_volume = float(opt_row["volume"].iloc[0]) if "volume" in opt_row.columns else 0
            if opt_close <= 0:
                continue

            und_sym, strike, opt_class = parse_option_info(opt_sym)
            if strike <= 0 or und_sym == "":
                continue

            und_price = self.get_daily_price(und_sym, date_str)
            if und_price is None or und_price <= 0:
                continue

            # 胜率计算（虚值距离比例）
            if opt_class == "CALL":
                otm_distance = (strike - und_price) / und_price
            else:
                otm_distance = (und_price - strike) / und_price

            if otm_distance <= 0:
                continue

            win_rate = otm_distance

            # 放宽胜率过滤
            if win_rate < WIN_RATE_MIN or win_rate > WIN_RATE_MAX:
                continue

            # DTE 估算
            dte = self._estimate_dte(opt_sym, date_str)
            if dte < DTE_MIN or dte > DTE_MAX:
                continue

            # 保证金计算
            prod_code = get_product_code(und_sym)
            margin_info = PRODUCT_MARGIN_RATES.get(prod_code, (DEFAULT_MARGIN_RATE, 0.10, DEFAULT_MULTIPLIER))
            margin_rate, _, volume_multiple = margin_info
            margin_used = strike * volume_multiple * margin_rate

            # 年化回报率
            premium = opt_close * volume_multiple
            annualized_return = (premium / margin_used) * (365 / max(dte, 1))

            candidates.append({
                "symbol": opt_sym,
                "underlying": und_sym,
                "option_class": opt_class,
                "strike": strike,
                "underlying_price": und_price,
                "effective_price": opt_close,
                "premium": premium,
                "win_rate": win_rate,
                "annualized_return": annualized_return,
                "expire_days": dte,
                "open_interest": int(opt_volume),
                "margin_used": margin_used,
                "margin_rate": margin_rate,
                "volume_multiple": volume_multiple,
                "date": date_str,
            })

        return candidates

    def run(self, enable_combo: bool = True, enable_single: bool = True) -> BacktestResult:
        """运行回测

        Args:
            enable_combo: 是否启用组合策略（短宽跨式）
            enable_single: 是否启用单腿增强策略

        Returns:
            BacktestResult
        """
        if not self.data:
            if not self.load_data():
                return BacktestResult()

        trading_days = get_common_trading_days(self.data)
        if len(trading_days) < 10:
            log.error("交易日不足 10 天，无法回测")
            return BacktestResult()

        log.info("=" * 70)
        log.info(f"CALL+PUT组合策略回测")
        log.info(f"交易日: {trading_days[0]} ~ {trading_days[-1]} ({len(trading_days)} 天)")
        log.info(f"初始资金: {self.initial_capital:,.0f}")
        log.info(f"组合模式: {'启用' if enable_combo else '禁用'}")
        log.info(f"单腿模式: {'启用' if enable_single else '禁用'}")
        log.info(f"期货: {len(self.futures_data)} 个, 期权: {len(self.options_data)} 个")
        log.info("=" * 70)

        # 逐日回放
        for i, date_str in enumerate(trading_days):
            if i % 20 == 0 or i == len(trading_days) - 1:
                log.info(f"回测进度: {i+1}/{len(trading_days)} ({date_str})")

            # 1. 检查持仓到期/平仓
            self._check_exits(date_str)

            # 2. 开新仓
            active_combos = self._get_active_combos()
            active_trades = self._get_active_trades()

            # 先开组合
            if enable_combo and len(active_combos) < COMBO_MAX_POSITIONS:
                combo_candidates = self.scan_combo_candidates(date_str)
                if date_str in ("2026-01-27", "2026-01-28", "2026-01-29"):
                    log.warning(f"  [DEBUG] Combo candidates on {date_str}: {len(combo_candidates)}")
                if combo_candidates:
                    combo_candidates.sort(key=lambda c: c["combo_score"], reverse=True)
                    for combo in combo_candidates:
                        if len(self._get_active_combos()) >= COMBO_MAX_POSITIONS:
                            break
                        if self.capital < combo["combined_margin"] * 1.5:
                            if date_str == "2026-01-26":
                                log.warning(f"  [DEBUG] Capital insufficient: {self.capital:.0f} < {combo['combined_margin']*1.5:.0f}")
                            continue
                        self._enter_combo(combo, date_str)

            # 再开单腿
            if enable_single and len(self._get_active_trades()) < MAX_POSITIONS:
                single_candidates = self.scan_single_candidates(date_str)
                if single_candidates:
                    single_candidates.sort(key=lambda c: c["annualized_return"] * c["win_rate"], reverse=True)
                    for c in single_candidates[:TOP_N]:
                        if len(self._get_active_trades()) >= MAX_POSITIONS:
                            break
                        if self.capital < c["margin_used"] * 1.5:
                            continue
                        self._enter_single(c, date_str)

            # 3. 记录权益
            self._record_equity(date_str)

        # 4. 强制平仓所有未平仓持仓
        final_date = trading_days[-1]
        for combo in self._get_active_combos():
            self._close_combo(combo, final_date, "回测结束")
        for trade in self._get_active_trades():
            exit_price = self.get_daily_price(trade.symbol, final_date) or 0
            self._close_trade(trade, final_date, exit_price, "回测结束")

        # 5. 计算绩效
        result = self._compute_metrics(trading_days)
        return result

    def _get_active_trades(self) -> List[Trade]:
        """获取活跃单腿持仓"""
        return [t for t in self.trades if t.state in (TradeState.OPEN, TradeState.HOLDING) and not t.combo_id]

    def _get_active_combos(self) -> List[ComboTrade]:
        """获取活跃组合持仓"""
        return [c for c in self.combos if c.state in (TradeState.OPEN, TradeState.HOLDING)]

    def _enter_combo(self, combo_info: dict, date_str: str):
        """开组合仓位（短宽跨式）"""
        self._combo_counter += 1
        combo_id = f"CB_{self._combo_counter:04d}"

        # 创建子交易
        margin_info = self.get_margin_info(combo_info["underlying"])
        _, _, volume_multiple = margin_info

        call_trade = Trade(
            trade_id=f"{combo_id}_C",
            symbol=combo_info["call_symbol"],
            underlying=combo_info["underlying"],
            option_class="CALL",
            strike=combo_info["call_strike"],
            entry_date=date_str,
            entry_price=combo_info["call_price"],
            quantity=1,
            margin_used=combo_info["call_margin"],
            dte=combo_info["combo_dte"],
            win_rate=combo_info["call_otm_pct"],
            state=TradeState.OPEN,
            combo_id=combo_id,
        )
        put_trade = Trade(
            trade_id=f"{combo_id}_P",
            symbol=combo_info["put_symbol"],
            underlying=combo_info["underlying"],
            option_class="PUT",
            strike=combo_info["put_strike"],
            entry_date=date_str,
            entry_price=combo_info["put_price"],
            quantity=1,
            margin_used=combo_info["put_margin"],
            dte=combo_info["combo_dte"],
            win_rate=combo_info["put_otm_pct"],
            state=TradeState.OPEN,
            combo_id=combo_id,
        )

        combo = ComboTrade(
            combo_id=combo_id,
            underlying=combo_info["underlying"],
            call_symbol=combo_info["call_symbol"],
            put_symbol=combo_info["put_symbol"],
            call_strike=combo_info["call_strike"],
            put_strike=combo_info["put_strike"],
            entry_date=date_str,
            call_entry=combo_info["call_price"],
            put_entry=combo_info["put_price"],
            call_quantity=1,
            put_quantity=1,
            combined_margin=combo_info["combined_margin"],
            combined_premium=combo_info["combined_premium"],
            dte=combo_info["combo_dte"],
            state=TradeState.OPEN,
            underlying_price_entry=combo_info["underlying_price"],
            breakeven_upper=combo_info["breakeven_upper"],
            breakeven_lower=combo_info["breakeven_lower"],
            call_trade=call_trade,
            put_trade=put_trade,
        )

        self.trades.append(call_trade)
        self.trades.append(put_trade)
        self.combos.append(combo)
        self.capital -= combo_info["combined_margin"]

        call_otm = combo_info["call_otm_pct"] * 100
        put_otm = combo_info["put_otm_pct"] * 100
        log.info(f"  [开组合] {combo_id} {combo_info['underlying']} "
                 f"卖CALL {combo_info['call_strike']:.0f}({combo_info['call_price']:.1f}, OTM={call_otm:.1f}%) + "
                 f"卖PUT {combo_info['put_strike']:.0f}({combo_info['put_price']:.1f}, OTM={put_otm:.1f}%) "
                 f"权利金={combo_info['combined_premium']:.1f} 保证金={combo_info['combined_margin']:.0f} "
                 f"区间=[{combo_info['breakeven_lower']:.1f}, {combo_info['breakeven_upper']:.1f}] "
                 f"年化={combo_info['annualized_return']*100:.1f}%")

    def _enter_single(self, candidate: dict, date_str: str):
        """开单腿仓位"""
        self._trade_counter += 1
        trade = Trade(
            trade_id=f"ST_{self._trade_counter:04d}",
            symbol=candidate["symbol"],
            underlying=candidate["underlying"],
            option_class=candidate["option_class"],
            strike=candidate["strike"],
            entry_date=date_str,
            entry_price=candidate["effective_price"],
            quantity=1,
            margin_used=candidate["margin_used"],
            dte=candidate["expire_days"],
            win_rate=candidate["win_rate"],
            state=TradeState.OPEN,
        )
        self.trades.append(trade)
        self.capital -= candidate["margin_used"]
        log.info(f"  [开单腿] {trade.trade_id} {candidate['symbol']:<20} "
                 f"权利金={candidate['effective_price']:.1f} 保证金={candidate['margin_used']:.0f} "
                 f"年化={candidate['annualized_return']*100:.1f}% 胜率={candidate['win_rate']*100:.1f}%")

    def _check_exits(self, date_str: str):
        """检查组合和单腿持仓是否需要平仓

        盈亏比设计（目标 1:3）：
          - 止盈 = 权利金的 50% → 盈利 1 单位
          - 止损 = 权利金的 150% → 亏损 3 单位
          - 硬止损 = 保证金的 15% → 安全网
          - 最大持仓 45 天 → 防止长期占用资金
        """
        # 检查组合
        for combo in self._get_active_combos():
            call_price = self.get_daily_price(combo.call_symbol, date_str)
            put_price = self.get_daily_price(combo.put_symbol, date_str)
            if call_price is None or put_price is None:
                continue

            # 组合盈亏 = (CALL_entry - CALL_current) + (PUT_entry - PUT_current)
            call_pnl = combo.call_entry - call_price
            put_pnl = combo.put_entry - put_price
            total_pnl = call_pnl + put_pnl
            total_pnl_pct = total_pnl / combo.combined_margin if combo.combined_margin > 0 else 0
            premium_pct = total_pnl / combo.combined_premium if combo.combined_premium > 0 else 0

            # 止盈：盈利超过权利金的 50%（目标盈利）
            if premium_pct >= 0.50:
                self._close_combo(combo, date_str, f"止盈({premium_pct*100:.0f}%)")
                continue

            # 止损(1:3)：亏损超过权利金的 150%（亏损 = 3 × 盈利 = 3 × 0.5倍权利金）
            if premium_pct <= -1.50:
                self._close_combo(combo, date_str, f"止损({premium_pct*100:.0f}%)")
                continue

            # 硬止损：亏损超过保证金的 15%（安全网，防止长期亏损）
            if total_pnl_pct <= -0.15:
                self._close_combo(combo, date_str, f"硬止损({total_pnl_pct*100:.0f}%)")
                continue

            # 单腿止损：任一腿价格翻倍以上
            call_loss_pct = (call_price - combo.call_entry) / combo.call_entry if combo.call_entry > 0 else 0
            put_loss_pct = (put_price - combo.put_entry) / combo.put_entry if combo.put_entry > 0 else 0
            if call_loss_pct >= 2.0 or put_loss_pct >= 2.0:
                reason = f"CALL损{call_loss_pct*100:.0f}%" if call_loss_pct >= 2.0 else f"PUT损{put_loss_pct*100:.0f}%"
                self._close_combo(combo, date_str, reason)
                continue

            # 到期：DTE <= 3
            remaining_dte = self._estimate_dte(combo.call_symbol, date_str)
            if remaining_dte <= 3:
                self._close_combo(combo, date_str, f"到期(DTE={remaining_dte})")
                continue

            # 最大持仓限制：45天（防止长期占用资金）
            entry_dt = datetime.strptime(combo.entry_date, "%Y-%m-%d")
            current_dt = datetime.strptime(date_str, "%Y-%m-%d")
            combo.holding_days = (current_dt - entry_dt).days
            if combo.holding_days >= 45:
                self._close_combo(combo, date_str, f"超期({combo.holding_days}天)")
                continue

        # 检查单腿持仓
        for trade in self._get_active_trades():
            exit_price = self.get_daily_price(trade.symbol, date_str)
            if exit_price is None or exit_price <= 0:
                continue

            # 止盈：盈利超过权利金的 50%
            if trade.entry_price > 0:
                profit_pct = (trade.entry_price - exit_price) / trade.entry_price
                if profit_pct >= 0.50:
                    self._close_trade(trade, date_str, exit_price, f"止盈({profit_pct*100:.0f}%)")
                    continue

            # 止损：亏损超过权利金的 150%（1:3 盈亏比）
            if trade.entry_price > 0:
                loss_pct = (exit_price - trade.entry_price) / trade.entry_price
                if loss_pct >= 1.50:
                    self._close_trade(trade, date_str, exit_price, f"止损({loss_pct*100:.0f}%)")
                    continue

            # 到期
            remaining_dte = self._estimate_dte(trade.symbol, date_str)
            if remaining_dte <= 3:
                self._close_trade(trade, date_str, exit_price, f"到期(DTE={remaining_dte})")
                continue

            entry_dt = datetime.strptime(trade.entry_date, "%Y-%m-%d")
            current_dt = datetime.strptime(date_str, "%Y-%m-%d")
            trade.holding_days = (current_dt - entry_dt).days

    def _close_combo(self, combo: ComboTrade, date_str: str, reason: str):
        """平组合仓位"""
        call_exit = self.get_daily_price(combo.call_symbol, date_str) or 0
        put_exit = self.get_daily_price(combo.put_symbol, date_str) or 0

        combo.call_exit = call_exit
        combo.put_exit = put_exit
        combo.exit_date = date_str
        combo.exit_reason = reason
        combo.state = TradeState.CLOSED

        # 组合盈亏
        call_pnl = (combo.call_entry - call_exit) * combo.call_quantity
        put_pnl = (combo.put_entry - put_exit) * combo.put_quantity
        combo.pnl = call_pnl + put_pnl
        combo.pnl_pct = combo.pnl / combo.combined_margin if combo.combined_margin > 0 else 0

        # 更新子交易
        if combo.call_trade:
            self._close_trade(combo.call_trade, date_str, call_exit, reason)
            combo.call_trade.pnl = call_pnl
        if combo.put_trade:
            self._close_trade(combo.put_trade, date_str, put_exit, reason)
            combo.put_trade.pnl = put_pnl

        # 返还保证金 + 盈亏
        self.capital += combo.combined_margin + combo.pnl

        entry_dt = datetime.strptime(combo.entry_date, "%Y-%m-%d")
        current_dt = datetime.strptime(date_str, "%Y-%m-%d")
        combo.holding_days = (current_dt - entry_dt).days

        log.info(f"  [平组合] {combo.combo_id} 盈亏={combo.pnl:+.1f} ({combo.pnl_pct*100:+.1f}%) "
                 f"原因={reason} 持{combo.holding_days}天")

    def _close_trade(self, trade: Trade, date_str: str, exit_price: float, reason: str):
        """平单腿仓位"""
        trade.exit_date = date_str
        trade.exit_price = exit_price
        trade.exit_reason = reason
        trade.state = TradeState.CLOSED

        if not trade.combo_id:  # 只有独立单腿才计算盈亏（组合的由组合管理）
            trade.pnl = (trade.entry_price - exit_price) * trade.quantity
            trade.pnl_pct = trade.pnl / trade.margin_used if trade.margin_used > 0 else 0
            commission = trade.entry_price * COMMISSION_RATE + exit_price * COMMISSION_RATE
            trade.pnl -= commission
            self.capital += trade.margin_used + trade.pnl

            entry_dt = datetime.strptime(trade.entry_date, "%Y-%m-%d")
            current_dt = datetime.strptime(date_str, "%Y-%m-%d")
            trade.holding_days = (current_dt - entry_dt).days

    def _record_equity(self, date_str: str):
        """记录当日权益"""
        unrealized = 0
        margin_locked = 0

        # 组合未实现盈亏
        for combo in self._get_active_combos():
            call_price = self.get_daily_price(combo.call_symbol, date_str)
            put_price = self.get_daily_price(combo.put_symbol, date_str)
            if call_price and put_price:
                unrealized += (combo.call_entry - call_price) + (combo.put_entry - put_price)
            margin_locked += combo.combined_margin

        # 单腿未实现盈亏
        for trade in self._get_active_trades():
            current_price = self.get_daily_price(trade.symbol, date_str)
            if current_price and trade.entry_price > 0:
                unrealized += (trade.entry_price - current_price)
            margin_locked += trade.margin_used

        total_equity = self.capital + unrealized
        self.equity_curve.append({
            "date": date_str,
            "equity": total_equity,
            "cash": self.capital,
            "unrealized": unrealized,
            "margin_locked": margin_locked,
            "active_combos": len(self._get_active_combos()),
            "active_trades": len(self._get_active_trades()),
        })

    def _compute_metrics(self, trading_days: List[str]) -> BacktestResult:
        """计算绩效指标"""
        result = BacktestResult()

        # 组合交易
        closed_combos = [c for c in self.combos if c.state == TradeState.CLOSED]
        # 单腿交易（非组合）
        closed_trades = [t for t in self.trades if t.state == TradeState.CLOSED and not t.combo_id]

        result.combo_trades = len(closed_combos)
        result.single_trades = len(closed_trades)
        result.total_trades = result.combo_trades + result.single_trades

        if result.total_trades == 0:
            log.warning("无有效交易")
            return result

        # 所有交易合并统计
        all_trades = []

        # 组合交易作为一笔
        for c in closed_combos:
            all_trades.append({
                "type": "combo",
                "id": c.combo_id,
                "pnl": c.pnl,
                "pnl_pct": c.pnl_pct,
                "holding_days": c.holding_days,
                "entry_date": c.entry_date,
                "exit_date": c.exit_date,
                "exit_reason": c.exit_reason,
                "underlying": c.underlying,
                "detail": f"{c.call_symbol}@{c.call_entry:.1f}+{c.put_symbol}@{c.put_entry:.1f}",
            })

        for t in closed_trades:
            all_trades.append({
                "type": "single",
                "id": t.trade_id,
                "pnl": t.pnl,
                "pnl_pct": t.pnl_pct,
                "holding_days": t.holding_days,
                "entry_date": t.entry_date,
                "exit_date": t.exit_date,
                "exit_reason": t.exit_reason,
                "underlying": t.underlying,
                "detail": f"{t.symbol}@{t.entry_price:.1f}",
            })

        # 胜率
        result.winning_trades = sum(1 for t in all_trades if t["pnl"] > 0)
        result.losing_trades = result.total_trades - result.winning_trades
        result.win_rate = result.winning_trades / result.total_trades if result.total_trades > 0 else 0

        # 盈亏
        result.total_pnl = sum(t["pnl"] for t in all_trades)
        result.initial_capital = self.initial_capital
        result.final_capital = self.initial_capital + result.total_pnl
        result.total_return = result.total_pnl / result.initial_capital if result.initial_capital > 0 else 0

        # 年化收益率
        if trading_days:
            start_dt = datetime.strptime(trading_days[0], "%Y-%m-%d")
            end_dt = datetime.strptime(trading_days[-1], "%Y-%m-%d")
            years = (end_dt - start_dt).days / 365.25
            if years > 0:
                result.annualized_return = (result.final_capital / result.initial_capital) ** (1 / years) - 1

        # 单笔统计
        pnls = [t["pnl"] for t in all_trades]
        result.avg_pnl = np.mean(pnls) if pnls else 0
        wins = [t["pnl"] for t in all_trades if t["pnl"] > 0]
        losses = [t["pnl"] for t in all_trades if t["pnl"] <= 0]
        result.avg_win = np.mean(wins) if wins else 0
        result.avg_loss = np.mean(losses) if losses else 0
        result.max_win = max(pnls) if pnls else 0
        result.max_loss = min(pnls) if pnls else 0
        result.avg_holding_days = np.mean([t["holding_days"] for t in all_trades]) if all_trades else 0

        # 盈亏比
        total_wins = sum(wins) if wins else 0
        total_losses = abs(sum(losses)) if losses else 1
        result.profit_factor = total_wins / total_losses if total_losses > 0 else float("inf")

        # 组合单独统计
        combo_pnls = [c.pnl for c in closed_combos]
        if combo_pnls:
            combo_wins = [p for p in combo_pnls if p > 0]
            combo_losses = [p for p in combo_pnls if p <= 0]
            result.combo_win_rate = len(combo_wins) / len(combo_pnls) if combo_pnls else 0
            result.combo_total_pnl = sum(combo_pnls)
            result.combo_avg_pnl = np.mean(combo_pnls)
            combo_total_wins = sum(combo_wins) if combo_wins else 0
            combo_total_losses = abs(sum(combo_losses)) if combo_losses else 1
            result.combo_profit_factor = combo_total_wins / combo_total_losses if combo_total_losses > 0 else float("inf")

        # 单腿单独统计
        single_pnls = [t.pnl for t in closed_trades]
        if single_pnls:
            single_wins = [p for p in single_pnls if p > 0]
            single_losses = [p for p in single_pnls if p <= 0]
            result.single_win_rate = len(single_wins) / len(single_pnls) if single_pnls else 0
            result.single_total_pnl = sum(single_pnls)
            result.single_avg_pnl = np.mean(single_pnls)
            single_total_wins = sum(single_wins) if single_wins else 0
            single_total_losses = abs(sum(single_losses)) if single_losses else 1
            result.single_profit_factor = single_total_wins / single_total_losses if single_total_losses > 0 else float("inf")

        # 最大回撤
        if self.equity_curve:
            equities = [e["equity"] for e in self.equity_curve]
            peak = equities[0]
            max_dd = 0
            max_dd_duration = 0
            current_dd_duration = 0
            for eq in equities[1:]:
                if eq > peak:
                    peak = eq
                    current_dd_duration = 0
                else:
                    dd = (peak - eq) / peak
                    if dd > max_dd:
                        max_dd = dd
                    current_dd_duration += 1
                    if current_dd_duration > max_dd_duration:
                        max_dd_duration = current_dd_duration
            result.max_drawdown = max_dd
            result.max_drawdown_duration = max_dd_duration

            # 夏普比率
            daily_returns = []
            for i in range(1, len(equities)):
                if equities[i - 1] > 0:
                    daily_returns.append((equities[i] - equities[i - 1]) / equities[i - 1])
            if daily_returns:
                avg_daily = np.mean(daily_returns)
                std_daily = np.std(daily_returns)
                if std_daily > 0:
                    result.sharpe_ratio = (avg_daily / std_daily) * np.sqrt(252)

        result.start_date = trading_days[0] if trading_days else ""
        result.end_date = trading_days[-1] if trading_days else ""
        result.trading_days = len(trading_days)
        result.equity_curve = self.equity_curve

        # 保存交易明细
        result.trades = [t for t in self.trades if t.state == TradeState.CLOSED]
        result.combos = closed_combos

        return result


# ======================================================================
# 报告输出
# ======================================================================
def print_backtest_report(result: BacktestResult):
    """打印回测报告"""
    log.info("")
    log.info("=" * 80)
    log.info("期权卖方CALL+PUT组合策略回测报告")
    log.info("=" * 80)

    log.info(f"\n📅 回测期间: {result.start_date} ~ {result.end_date} ({result.trading_days} 个交易日)")
    log.info(f"\n💰 资金:")
    log.info(f"  初始资金: {result.initial_capital:,.0f}")
    log.info(f"  最终资金: {result.final_capital:,.0f}")
    log.info(f"  总收益:   {result.total_return*100:+.2f}%")
    log.info(f"  年化收益: {result.annualized_return*100:+.2f}%")

    log.info(f"\n📊 交易统计:")
    log.info(f"  总交易:   {result.total_trades} 笔")
    log.info(f"  组合交易: {result.combo_trades} 笔（短宽跨式 Short Strangle）")
    log.info(f"  单腿交易: {result.single_trades} 笔")
    log.info(f"  盈利:     {result.winning_trades} 笔")
    log.info(f"  亏损:     {result.losing_trades} 笔")
    log.info(f"  胜率:     {result.win_rate*100:.1f}%")
    log.info(f"  盈亏比:   {result.profit_factor:.2f}")

    log.info(f"\n📈 单笔统计:")
    log.info(f"  平均盈亏:   {result.avg_pnl:+.2f}")
    log.info(f"  平均盈利:   {result.avg_win:+.2f}")
    log.info(f"  平均亏损:   {result.avg_loss:+.2f}")
    log.info(f"  最大盈利:   {result.max_win:.2f}")
    log.info(f"  最大亏损:   {result.max_loss:.2f}")
    log.info(f"  平均持仓:   {result.avg_holding_days:.1f} 天")

    log.info(f"\n📊 组合策略绩效（短宽跨式 Short Strangle）:")
    if result.combo_trades > 0:
        log.info(f"  组合交易:   {result.combo_trades} 笔")
        log.info(f"  组合胜率:   {result.combo_win_rate*100:.1f}%")
        log.info(f"  组合盈亏比: {result.combo_profit_factor:.2f}")
        log.info(f"  组合总盈亏: {result.combo_total_pnl:+.2f}")
        log.info(f"  组合平均:   {result.combo_avg_pnl:+.2f}")
    else:
        log.info("  （无组合交易）")

    log.info(f"\n📊 单腿策略绩效:")
    if result.single_trades > 0:
        log.info(f"  单腿交易:   {result.single_trades} 笔")
        log.info(f"  单腿胜率:   {result.single_win_rate*100:.1f}%")
        log.info(f"  单腿盈亏比: {result.single_profit_factor:.2f}")
        log.info(f"  单腿总盈亏: {result.single_total_pnl:+.2f}")
        log.info(f"  单腿平均:   {result.single_avg_pnl:+.2f}")
    else:
        log.info("  （无双腿交易）")

    log.info(f"\n⚠️ 风险指标:")
    log.info(f"  最大回撤:   {result.max_drawdown*100:.2f}%")
    log.info(f"  回撤持续:   {result.max_drawdown_duration} 天")
    log.info(f"  夏普比率:   {result.sharpe_ratio:.2f}")

    # 组合交易明细
    if result.combos:
        log.info(f"\n📋 组合交易明细:")
        for c in result.combos:
            log.info(f"  {c.entry_date} {c.combo_id} {c.underlying:<12} "
                     f"CALL={c.call_strike:.0f}@{c.call_entry:.1f} PUT={c.put_strike:.0f}@{c.put_entry:.1f} "
                     f"盈={c.pnl:+.1f} ({c.pnl_pct*100:+.1f}%) 持{c.holding_days}天 {c.exit_reason}")

    # 单腿交易明细
    single_trades = [t for t in result.trades if not t.combo_id]
    if single_trades:
        log.info(f"\n📋 最近 10 笔单腿交易:")
        for t in single_trades[-10:]:
            log.info(f"  {t.entry_date} {t.symbol:<24} {t.option_class:<6} "
                     f"开={t.entry_price:.2f} 平={t.exit_price:.2f} "
                     f"盈={t.pnl:+.2f} ({t.pnl_pct*100:+.1f}%) 持{t.holding_days}天 {t.exit_reason}")

    log.info("")
    log.info("=" * 80)


def save_backtest_report(result: BacktestResult, output_path: str = "backtest_combo_report.json"):
    """保存回测报告到 JSON"""
    report = {
        "start_date": result.start_date,
        "end_date": result.end_date,
        "trading_days": result.trading_days,
        "initial_capital": result.initial_capital,
        "final_capital": result.final_capital,
        "total_return": result.total_return,
        "annualized_return": result.annualized_return,
        "total_trades": result.total_trades,
        "combo_trades": result.combo_trades,
        "single_trades": result.single_trades,
        "winning_trades": result.winning_trades,
        "losing_trades": result.losing_trades,
        "win_rate": result.win_rate,
        "sharpe_ratio": result.sharpe_ratio,
        "max_drawdown": result.max_drawdown,
        "profit_factor": result.profit_factor,
        "avg_pnl": result.avg_pnl,
        "avg_win": result.avg_win,
        "avg_loss": result.avg_loss,
        "avg_holding_days": result.avg_holding_days,
        "combo_win_rate": result.combo_win_rate,
        "combo_profit_factor": result.combo_profit_factor,
        "combo_total_pnl": result.combo_total_pnl,
        "combo_avg_pnl": result.combo_avg_pnl,
        "single_win_rate": result.single_win_rate,
        "single_profit_factor": result.single_profit_factor,
        "single_total_pnl": result.single_total_pnl,
        "single_avg_pnl": result.single_avg_pnl,
        "combos": [
            {
                "combo_id": c.combo_id,
                "underlying": c.underlying,
                "call_symbol": c.call_symbol,
                "put_symbol": c.put_symbol,
                "call_strike": c.call_strike,
                "put_strike": c.put_strike,
                "entry_date": c.entry_date,
                "exit_date": c.exit_date,
                "call_entry": c.call_entry,
                "put_entry": c.put_entry,
                "call_exit": c.call_exit,
                "put_exit": c.put_exit,
                "pnl": c.pnl,
                "pnl_pct": c.pnl_pct,
                "holding_days": c.holding_days,
                "exit_reason": c.exit_reason,
                "breakeven_upper": c.breakeven_upper,
                "breakeven_lower": c.breakeven_lower,
            }
            for c in result.combos
        ],
        "trades": [
            {
                "symbol": t.symbol,
                "option_class": t.option_class,
                "entry_date": t.entry_date,
                "exit_date": t.exit_date,
                "entry_price": t.entry_price,
                "exit_price": t.exit_price,
                "pnl": t.pnl,
                "pnl_pct": t.pnl_pct,
                "holding_days": t.holding_days,
                "exit_reason": t.exit_reason,
                "combo_id": t.combo_id,
            }
            for t in result.trades
        ],
    }
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    log.info(f"回测报告已保存: {output_path}")


# ======================================================================
# 自检 & CLI
# ======================================================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="期权卖方CALL+PUT组合策略回测")
    parser.add_argument("--data-dir", default=DATA_DIR, help="数据目录")
    parser.add_argument("--capital", type=float, default=INITIAL_CAPITAL, help="初始资金")
    parser.add_argument("--output", default="backtest_combo_report.json", help="报告输出路径")
    parser.add_argument("--combo-only", action="store_true", help="仅组合模式（不开启单腿）")
    parser.add_argument("--single-only", action="store_true", help="仅单腿模式（不开启组合）")
    args = parser.parse_args()

    enable_combo = not args.single_only
    enable_single = not args.combo_only

    log.info("=" * 60)
    log.info("CALL+PUT组合策略回测引擎自检")
    log.info("=" * 60)

    engine = ComboBacktestEngine(data_dir=args.data_dir, capital=args.capital)

    if not engine.load_data():
        log.warning("未找到历史数据，请先运行 python data_downloader.py 下载数据")
        sys.exit(0)

    result = engine.run(enable_combo=enable_combo, enable_single=enable_single)
    print_backtest_report(result)
    save_backtest_report(result, args.output)

    log.info("自检完成")