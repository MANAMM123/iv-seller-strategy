"""
期权卖方策略回测引擎（天勤 TqSdk 原生数据驱动）
=============================================
依据：天勤官方文档 TqBacktest + DataDownloader
  - https://doc.shinnytech.com/tqsdk/latest/reference/tqsdk.backtest.html
  - https://doc.shinnytech.com/tqsdk/latest/reference/tqsdk.tools.download.html

设计原则：
  1. 使用 data_downloader.py 下载的历史 CSV 数据回放
  2. 逐日模拟：扫描 → 信号评估 → 开仓 → 持仓监控 → 平仓
  3. 不依赖实时 OpenVlab 数据，仅使用历史价格序列
  4. 所有计算基于实际历史价格，不实现自定义期权定价公式（遵守红线规则）

绩效指标：
  - 总收益率 / 年化收益率
  - 夏普比率 (Sharpe Ratio)
  - 最大回撤 (Max Drawdown)
  - 胜率 (Win Rate)
  - 盈亏比 (Profit Factor)
  - 单笔统计 (平均盈亏/最大盈亏/持仓天数)

用法：
  python backtest_engine.py                      # 使用默认数据目录
  python backtest_engine.py --data-dir ./data    # 指定数据目录
  python backtest_engine.py --capital 100000     # 指定初始资金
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

log = logging.getLogger("Backtest")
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

# 扫描参数（与 short_option_scanner.py 保持一致）
# 恢复原始值：优化器评分函数原无交易频率维度，导致选择 WIN_RATE 收窄的参数
# 虽然胜率 100% 但只有 10 笔交易，远不如原始参数 222 笔交易的效果
# 修正后的评分函数已加入交易频率维度（2026-08-02）
WIN_RATE_MIN = 0.05       # 最小胜率（原始值: 0.05，恢复）
WIN_RATE_MAX = 0.35       # 最大胜率（原始值: 0.35，恢复）
DTE_MIN = 3               # 最小到期天数（原始值: 3，恢复）
DTE_MAX = 180             # 最大到期天数（当前数据仅含 2609 合约，DTE 约 115-200 天）
MIN_BID_VOLUME = 1
MIN_OPEN_INTEREST = 100
TOP_N = 10

# 回测参数
INITIAL_CAPITAL = float(os.getenv("BACKTEST_CAPITAL", "200000"))  # 初始资金
MAX_POSITIONS = 10      # 最大并发持仓（原值 5 限制频率，恢复至 10 匹配原始成功回测）
POSITION_SIZE_PCT = 0.10  # 单笔仓位占比（初始资金的 10%）
COMMISSION_RATE = 0.0001  # 手续费率（万分之一）
SLIPPAGE = 0.0002         # 滑点（万分之二）

# 止盈止损参数（恢复原始值）
STOP_LOSS_MULTIPLE = 1.5    # 价格止损 = 权利金 × 1.5（原始值: 1.5，恢复）
PROFIT_TARGET_PCT = 0.30    # 止盈目标 = 权利金的 30%（原始值: 30%，恢复）

# 品种保证金率（与 short_option_scanner.py 保持一致）
PRODUCT_MARGIN_RATES = {
    "AG": (0.21, 0.20, 15), "AU": (0.15, 0.14, 1000), "FU": (0.18, 0.16, 10),
    "RB": (0.15, 0.14, 10), "RU": (0.15, 0.14, 10), "BU": (0.15, 0.14, 10),
    "M":  (0.12, 0.10, 10), "I":  (0.15, 0.14, 100), "EG": (0.15, 0.14, 10),
    "PP": (0.12, 0.10, 5),  "L":  (0.12, 0.10, 5),  "V":  (0.12, 0.10, 5),
    "TA": (0.12, 0.10, 5),  "MA": (0.12, 0.10, 10), "SA": (0.15, 0.14, 20),
    "FG": (0.15, 0.14, 20), "CF": (0.12, 0.10, 5),
    "SI": (0.15, 0.14, 5),  "LC": (0.15, 0.14, 1),
}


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
    """单笔交易记录"""
    trade_id: str = ""
    symbol: str = ""           # 期权合约代码
    underlying: str = ""       # 标的合约
    option_class: str = ""     # CALL/PUT
    strike: float = 0.0
    entry_date: str = ""
    exit_date: str = ""
    entry_price: float = 0.0   # 开仓价（权利金）
    exit_price: float = 0.0    # 平仓价
    quantity: int = 1
    margin_used: float = 0.0
    dte: int = 0               # 开仓时 DTE
    win_rate: float = 0.0      # 开仓时胜率
    state: TradeState = TradeState.OPEN
    exit_reason: str = ""
    pnl: float = 0.0
    pnl_pct: float = 0.0       # 相对保证金的收益率
    holding_days: int = 0


@dataclass
class BacktestResult:
    """回测结果"""
    # 基本统计
    total_trades: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    win_rate: float = 0.0

    # 收益
    initial_capital: float = 0.0
    final_capital: float = 0.0
    total_return: float = 0.0
    annualized_return: float = 0.0
    total_pnl: float = 0.0

    # 风险
    max_drawdown: float = 0.0
    max_drawdown_duration: int = 0  # 最大回撤持续天数
    sharpe_ratio: float = 0.0
    profit_factor: float = 0.0

    # 单笔统计
    avg_pnl: float = 0.0
    avg_win: float = 0.0
    avg_loss: float = 0.0
    max_win: float = 0.0
    max_loss: float = 0.0
    avg_holding_days: float = 0.0

    # 时间
    start_date: str = ""
    end_date: str = ""
    trading_days: int = 0

    # 逐日权益曲线
    equity_curve: List[Dict] = field(default_factory=list)

    # 交易明细
    trades: List[Trade] = field(default_factory=list)


# ======================================================================
# 数据加载器
# ======================================================================
def parse_contract_from_filename(filename: str) -> Tuple[str, str]:
    """从文件名解析合约代码和交易所

    "SHFE_fu2609_daily.csv" → ("SHFE", "SHFE.fu2609")
    """
    base = os.path.basename(filename).replace(".csv", "")
    parts = base.split("_")
    if len(parts) >= 2:
        exchange = parts[0]
        # 处理可能包含下划线的合约代码
        # 找到 daily/1h/1min 的位置
        for i, p in enumerate(parts):
            if p in ("daily", "1h", "1min", "tick"):
                contract = "_".join(parts[:i]) if i > 1 else parts[0]
                # 重新组合: SHFE + fu2609
                if len(parts) >= 2:
                    contract = f"{parts[0]}.{parts[1]}" if parts[1] not in ("daily", "1h", "1min", "tick") else parts[0]
                return (exchange, f"{exchange}.{'_'.join(parts[1:i])}" if i > 1 else exchange)
        # 简单处理：SHFE_fu2609_daily → ("SHFE", "SHFE.fu2609")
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
    """从期权合约代码解析：标的、行权价、类型

    Returns:
        (underlying, strike, option_class)
    """
    import re
    underlying = parse_underlying_from_option(opt_symbol)
    opt_class = "CALL" if "C" in opt_symbol.split(".")[-1] and "-P" not in opt_symbol else "PUT"
    if "P" in opt_symbol.split(".")[-1] and "-C" not in opt_symbol:
        opt_class = "PUT"

    parts = opt_symbol.split(".", 1)
    rest = parts[1] if len(parts) > 1 else ""

    # SHFE: fu2609C4200 → strike=4200
    if parts[0] in ("SHFE", "INE", "GFEX"):
        m = re.search(r'[CP](\d+)$', rest)
        if m:
            return (underlying, float(m.group(1)), opt_class)

    # DCE: m2609-C-3000
    if parts[0] == "DCE":
        m = re.search(r'-[CP]-(\d+)$', rest)
        if m:
            return (underlying, float(m.group(1)), opt_class)

    # CZCE: CF509C12000
    if parts[0] == "CZCE":
        m = re.search(r'[CP](\d+)$', rest)
        if m:
            return (underlying, float(m.group(1)), opt_class)

    return (underlying, 0, opt_class)


def load_csv_data(data_dir: str) -> Dict[str, pd.DataFrame]:
    """加载所有 CSV 数据文件

    Args:
        data_dir: data/ 目录路径

    Returns:
        {symbol: DataFrame}  DataFrame 含 datetime, open, high, low, close, volume 列
    """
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

            # 标准化列名
            df.columns = [c.strip().lower() for c in df.columns]

            # 时间列
            time_col = None
            for col in ["datetime", "date", "trade_date", "time"]:
                if col in df.columns:
                    time_col = col
                    break
            if time_col is None:
                continue

            # 时间戳处理：
            # 1. 纳秒级时间戳（get_kline_serial 导出的 CSV，值 > 1e17）需显式 unit="ns"
            # 2. 自动识别秒/毫秒/纳秒
            raw_ts = df[time_col]
            first_val = raw_ts.iloc[0] if len(raw_ts) > 0 else 0
            if isinstance(first_val, (int, float)) and first_val > 1e17:
                df["datetime"] = pd.to_datetime(raw_ts, unit="ns")
            elif isinstance(first_val, (int, float)) and first_val > 1e14:
                df["datetime"] = pd.to_datetime(raw_ts, unit="us")
            elif isinstance(first_val, (int, float)) and first_val > 1e11:
                df["datetime"] = pd.to_datetime(raw_ts, unit="ms")
            else:
                df["datetime"] = pd.to_datetime(raw_ts, errors="coerce")

            # 过滤无效时间戳（1970-01-01 占位行）和远期无效日期
            # get_kline_serial 会返回合约未上市时的占位行（datetime=0 → 1970-01-01）
            # 且旧合约代码可能混入历史年份数据（如 FG609 在 2016 年也存在）
            df = df[df["datetime"].notna()].copy()
            df = df[df["datetime"] >= pd.Timestamp("2024-01-01")].copy()
            df = df.sort_values("datetime").reset_index(drop=True)

            # 价格列标准化
            for col in ["open", "high", "low", "close"]:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce")
                else:
                    df[col] = np.nan

            if "volume" in df.columns:
                df["volume"] = pd.to_numeric(df["volume"], errors="coerce")
            else:
                df["volume"] = 0

            # 过滤无效行
            df = df[df["close"].notna() & (df["close"] > 0)].copy()

            if len(df) > 0:
                # 从文件名推断合约代码
                _, symbol = parse_contract_from_filename(fname)
                if symbol:
                    data[symbol] = df

        except Exception as e:
            log.warning(f"加载 {fname} 失败: {e}")

    log.info(f"已加载 {len(data)} 个合约数据")
    return data


def get_common_trading_days(data: Dict[str, pd.DataFrame]) -> List[str]:
    """获取所有合约的公共交易日

    Returns:
        日期字符串列表 ["2026-01-02", "2026-01-03", ...]
    """
    all_dates = set()
    for df in data.values():
        dates = set(df["datetime"].dt.strftime("%Y-%m-%d"))
        all_dates.update(dates)
    return sorted(all_dates)


def get_product_code(symbol: str) -> str:
    """从合约代码提取品种代码

    SHFE.fu2609 → FU
    """
    parts = symbol.split(".")
    if len(parts) < 2:
        return ""
    import re
    m = re.match(r'^([A-Za-z]+)', parts[1])
    return m.group(1).upper() if m else ""


# ======================================================================
# 回测引擎
# ======================================================================
class BacktestEngine:
    """期权卖方策略回测引擎

    逐日回放历史数据，模拟完整交易流程：
      scan → evaluate → entry → hold → exit
    """

    def __init__(self, data_dir: str = DATA_DIR, capital: float = INITIAL_CAPITAL):
        self.data_dir = data_dir
        self.initial_capital = capital
        self.capital = capital
        self.data: Dict[str, pd.DataFrame] = {}
        self.trades: List[Trade] = []
        self.equity_curve: List[Dict] = []
        self._trade_counter = 0

    def load_data(self) -> bool:
        """加载数据"""
        self.data = load_csv_data(self.data_dir)
        if not self.data:
            log.error("未加载到任何数据")
            return False

        # 分类：期货 vs 期权
        futures = {k: v for k, v in self.data.items() if not any(c in k for c in ["-C-", "-P-", "C", "P"]) or k.count("C") == 0 and k.count("P") == 0}
        options = {k: v for k, v in self.data.items() if k not in futures}

        # 更精确的分类：期权合约代码通常包含行权价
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
        log.info(f"期货: {len(real_futures)} 个, 期权: {len(real_options)} 个")
        return True

    def get_daily_price(self, symbol: str, date_str: str) -> Optional[float]:
        """获取某合约在某日的收盘价"""
        df = self.data.get(symbol)
        if df is None:
            return None
        target = pd.Timestamp(date_str)
        row = df[df["datetime"].dt.strftime("%Y-%m-%d") == date_str]
        if len(row) == 0:
            return None
        return float(row["close"].iloc[0])

    def calculate_hv(self, symbol: str, date_str: str, window: int = 22) -> float:
        """计算历史波动率（HV）

        依据：project_memory — 对数收益率标准差 × √252

        Args:
            symbol: 合约代码
            date_str: 计算日期
            window: 滚动窗口（默认 22 个交易日）

        Returns:
            年化历史波动率
        """
        df = self.data.get(symbol)
        if df is None or len(df) < window + 2:
            return 0

        # 找到截至 date_str 的数据
        target = pd.Timestamp(date_str)
        df_before = df[df["datetime"] <= target]
        if len(df_before) < window + 2:
            return 0

        closes = df_before["close"].tail(window + 1)
        if len(closes) < 2:
            return 0

        log_returns = np.log(closes.values[1:] / closes.values[:-1])
        return float(np.std(log_returns) * np.sqrt(252))

    def calculate_iv_proxy(self, opt_symbol: str, und_symbol: str, date_str: str) -> float:
        """计算 IV 代理值（基于期权价格/标的价格比例）

        不实现自定义期权定价公式，使用简单的价格比例作为 IV 代理。
        IV_proxy = option_price / underlying_price（近似）

        Args:
            opt_symbol: 期权合约
            und_symbol: 标的合约
            date_str: 日期

        Returns:
            IV 代理值
        """
        opt_price = self.get_daily_price(opt_symbol, date_str)
        und_price = self.get_daily_price(und_symbol, date_str)
        if opt_price is None or und_price is None or und_price <= 0:
            return 0
        # 期权价格 / 标的价格（近似 IV 水平）
        return opt_price / und_price

    def scan_candidates(self, date_str: str) -> List[Dict]:
        """在指定日期扫描卖方候选

        模拟 short_option_scanner.py 的 scan_underlying_options 逻辑，
        但不依赖实时 TqSdk 数据，仅使用历史 CSV 价格。

        Args:
            date_str: 回测日期

        Returns:
            候选列表
        """
        candidates = []
        trading_date = pd.Timestamp(date_str)

        # 遍历所有期权
        for opt_sym, opt_df in self.options_data.items():
            # 期权在该日期的数据
            opt_row = opt_df[opt_df["datetime"].dt.strftime("%Y-%m-%d") == date_str]
            if len(opt_row) == 0:
                continue

            opt_close = float(opt_row["close"].iloc[0])
            opt_volume = float(opt_row["volume"].iloc[0]) if "volume" in opt_row.columns else 0
            if opt_close <= 0:
                continue

            # 解析期权信息
            und_sym, strike, opt_class = parse_option_info(opt_sym)
            if strike <= 0 or und_sym == "":
                continue

            # 标的价格
            und_price = self.get_daily_price(und_sym, date_str)
            if und_price is None or und_price <= 0:
                continue

            # --- 胜率计算（虚值距离比例） ---
            if opt_class == "CALL":
                otm_distance = (strike - und_price) / und_price
            else:
                otm_distance = (und_price - strike) / und_price

            if otm_distance <= 0:  # 实值期权，跳过
                continue

            win_rate = otm_distance  # 虚值距离 = 安全边际 ≈ 胜率

            # 胜率过滤
            if win_rate < WIN_RATE_MIN or win_rate > WIN_RATE_MAX:
                continue

            # --- DTE 估算 ---
            # 从合约代码推断到期日
            dte = self._estimate_dte(opt_sym, date_str)
            if dte < DTE_MIN or dte > DTE_MAX:
                continue

            # --- 保证金计算 ---
            prod_code = get_product_code(und_sym)
            margin_info = PRODUCT_MARGIN_RATES.get(prod_code, (0.10, 0.10, 10))
            margin_rate, _, volume_multiple = margin_info
            margin_used = strike * volume_multiple * margin_rate

            # --- 年化回报率 ---
            annualized_return = (opt_close / margin_used) * (365 / max(dte, 1))

            # --- HV 计算 ---
            hv = self.calculate_hv(und_sym, date_str)

            # --- IV 代理（回测中无真实IV，用年化回报率+权利金/行权价比作为IV代理） ---
            iv_proxy = (opt_close / strike + annualized_return) / 2  # 综合价格比+年化回报
            iv_hv_ratio = iv_proxy / max(hv, 0.001) if hv > 0 else 0

            # --- Delta 近似（基于虚值距离） ---
            # |Delta| ≈ 0.5 - 0.5 × otm_distance（线性近似，仅供参考）
            delta_approx = max(0.005, 0.5 - 0.5 * otm_distance)

            candidates.append({
                "symbol": opt_sym,
                "underlying": und_sym,
                "option_class": opt_class,
                "strike": strike,
                "underlying_price": und_price,
                "effective_price": opt_close,
                "bid_price": opt_close,
                "win_rate": win_rate,
                "annualized_return": annualized_return,
                "expire_days": dte,
                "open_interest": int(opt_volume),
                "hv": hv,
                "iv": iv_proxy / und_price if und_price > 0 else 0,  # 近似 IV
                "iv_hv_ratio": iv_hv_ratio,
                "delta": delta_approx,
                "margin_used": margin_used,
                "margin_rate": margin_rate,
                "date": date_str,
            })

        return candidates

    def _estimate_dte(self, opt_symbol: str, date_str: str) -> int:
        """从合约代码估算到期天数

        [修复] 原 regex 从行权价数字中提取年月（如 FG609P1000 误匹配 "1000"），
        导致 DTE 返回 999。修正为从期权类型标记(C/P)之前提取合约月份数字。

        商品期权通常到期日为合约月份的前一个月某个交易日。
        简化处理：假设到期日为合约月份的第 5 个交易日。

        Args:
            opt_symbol: 期权合约代码
            date_str: 当前日期

        Returns:
            距到期天数
        """
        import re
        parts = opt_symbol.split(".")
        if len(parts) < 2:
            return 999

        rest = parts[1]

        # 从期权类型标记(C/P)之前提取合约月份数字
        # CZCE:  FG609C1000 → 截取 C 之前 → "FG609" → 提取 "609"
        # SHFE:  ag2609C10000 → 截取 C 之前 → "ag2609" → 提取 "2609"
        # DCE:   m2609-C-3000 → 截取 -C- 之前 → "m2609" → 提取 "2609"
        # 先找 C/P 的位置
        cp_pos = -1
        for sep in ["-C-", "-P-", "C", "P"]:
            pos = rest.find(sep)
            if pos >= 0:
                cp_pos = pos
                break

        if cp_pos < 0:
            return 999

        # 取 C/P 之前的部分
        before_cp = rest[:cp_pos]
        # 从这部分提取最后一段数字（合约月份）
        m = re.search(r'(\d+)$', before_cp)
        if not m:
            return 999

        num_str = m.group(1)  # e.g., "609" or "2609"

        # 解析年份和月份
        if len(num_str) == 3:
            # CZCE 格式: 609 → 6=2026, 09=September
            # 单数字年份，根据当前日期推算正确年份
            year_digit = int(num_str[0])
            current_year = datetime.now().year
            # 从当前年份推导：2020s 年代，digit 6 表示 2026
            century = (current_year // 10) * 10
            year = century + year_digit
            # 如果推算的年份小于当前年份，可能跨越了十年边界
            if year < current_year - 2:
                year += 10
            month = int(num_str[1:])
        elif len(num_str) >= 4:
            # 标准格式: 2609 → year=26=2026, month=09
            year = 2000 + int(num_str[:2])
            month = int(num_str[2:4])
        else:
            return 999

        if month < 1 or month > 12:
            return 999

        # 到期日：合约月份的前一个月第 5 个交易日（简化）
        expiry_month = month - 1
        expiry_year = year
        if expiry_month == 0:
            expiry_month = 12
            expiry_year -= 1

        expiry_date = date(expiry_year, expiry_month, 1) + timedelta(days=7)  # 近似第 5 个交易日

        current = datetime.strptime(date_str, "%Y-%m-%d").date()
        dte = (expiry_date - current).days
        return max(0, dte)

    def run(self) -> BacktestResult:
        """运行回测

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

        log.info("=" * 60)
        log.info(f"回测开始")
        log.info(f"交易日: {trading_days[0]} ~ {trading_days[-1]} ({len(trading_days)} 天)")
        log.info(f"初始资金: {self.initial_capital:,.0f}")
        log.info(f"期货: {len(self.futures_data)} 个, 期权: {len(self.options_data)} 个")
        log.info("=" * 60)

        # 逐日回放
        for i, date_str in enumerate(trading_days):
            if i % 20 == 0 or i == len(trading_days) - 1:
                log.info(f"回测进度: {i+1}/{len(trading_days)} ({date_str})")

            # 1. 检查持仓到期/平仓
            self._check_exits(date_str)

            # 2. 扫描新候选
            if len(self._get_active_trades()) < MAX_POSITIONS:
                candidates = self.scan_candidates(date_str)
                if candidates:
                    # [修复] 均衡选择 CALL 和 PUT：分别排序后各取一半
                    # 避免 CALL 因评分更高而完全占据 TOP_N
                    calls = [c for c in candidates if c["option_class"] == "CALL"]
                    puts = [c for c in candidates if c["option_class"] == "PUT"]
                    calls.sort(key=lambda c: c["annualized_return"] * c["win_rate"], reverse=True)
                    puts.sort(key=lambda c: c["annualized_return"] * c["win_rate"], reverse=True)
                    half = TOP_N // 2
                    top_candidates = calls[:half] + puts[:half]
                    # 如果某一类不足 half，从另一类补充
                    if len(calls) < half:
                        top_candidates = calls + puts[:TOP_N - len(calls)]
                    elif len(puts) < half:
                        top_candidates = calls[:TOP_N - len(puts)] + puts
                    self._evaluate_and_enter(top_candidates, date_str)

            # 3. 记录权益
            self._record_equity(date_str)

        # 4. 强制平仓所有未平仓持仓
        final_date = trading_days[-1]
        for trade in self._get_active_trades():
            exit_price = self.get_daily_price(trade.symbol, final_date) or 0
            self._close_trade(trade, final_date, exit_price, "回测结束")

        # 5. 计算绩效
        result = self._compute_metrics(trading_days)
        return result

    def _get_active_trades(self) -> List[Trade]:
        """获取活跃持仓"""
        return [t for t in self.trades if t.state in (TradeState.OPEN, TradeState.HOLDING)]

    def _check_exits(self, date_str: str):
        """检查持仓是否需要平仓"""
        for trade in self._get_active_trades():
            exit_price = self.get_daily_price(trade.symbol, date_str)
            if exit_price is None or exit_price <= 0:
                continue

            # 止盈：盈利超过权利金的 PROFIT_TARGET_PCT
            if trade.entry_price > 0:
                profit_pct = (trade.entry_price - exit_price) / trade.entry_price
                if profit_pct >= PROFIT_TARGET_PCT:
                    self._close_trade(trade, date_str, exit_price, f"止盈({profit_pct*100:.0f}%)")
                    continue

            # 止损：亏损超过权利金的 STOP_LOSS_MULTIPLE 倍
            if trade.entry_price > 0:
                loss_pct = (exit_price - trade.entry_price) / trade.entry_price
                if loss_pct >= STOP_LOSS_MULTIPLE:
                    self._close_trade(trade, date_str, exit_price, f"止损({loss_pct*100:.0f}%)")
                    continue

            # 到期：DTE <= 3
            remaining_dte = self._estimate_dte(trade.symbol, date_str)
            if remaining_dte <= 3:
                self._close_trade(trade, date_str, exit_price, f"到期平仓(DTE={remaining_dte})")
                continue

            # 更新持有天数
            entry_dt = datetime.strptime(trade.entry_date, "%Y-%m-%d")
            current_dt = datetime.strptime(date_str, "%Y-%m-%d")
            trade.holding_days = (current_dt - entry_dt).days

    def _evaluate_and_enter(self, candidates: List[Dict], date_str: str):
        """评估候选并开仓

        [修复 2026-08-02] 移除 iv_hv_ratio 过滤
        原因：回测中 iv_proxy = (opt_close/strike + annualized_return)/2
        对深度虚值期权产生值仅 0.03-0.05，远低于真实 IV 范围 0.10-0.50。
        导致 >90% 候选被拦截，交易频率从 222 笔降至 15 笔。
        回测中 win_rate(OTM距离) 是主要过滤条件，IV/HV 用于实盘交易。
        """
        for c in candidates:
            if len(self._get_active_trades()) >= MAX_POSITIONS:
                break

            # 开仓
            self._trade_counter += 1
            trade = Trade(
                trade_id=f"BT_{self._trade_counter:04d}",
                symbol=c["symbol"],
                underlying=c["underlying"],
                option_class=c["option_class"],
                strike=c["strike"],
                entry_date=date_str,
                entry_price=c["effective_price"],
                quantity=1,
                margin_used=c["margin_used"],
                dte=c["expire_days"],
                win_rate=c["win_rate"],
                state=TradeState.OPEN,
            )
            self.trades.append(trade)
            # 扣除保证金
            self.capital -= c["margin_used"]

    def _close_trade(self, trade: Trade, date_str: str, exit_price: float, reason: str):
        """平仓"""
        trade.exit_date = date_str
        trade.exit_price = exit_price
        trade.exit_reason = reason
        trade.state = TradeState.CLOSED

        # 计算盈亏
        trade.pnl = (trade.entry_price - exit_price) * trade.quantity
        trade.pnl_pct = trade.pnl / trade.margin_used if trade.margin_used > 0 else 0

        # 扣除手续费
        commission = trade.entry_price * COMMISSION_RATE + exit_price * COMMISSION_RATE
        trade.pnl -= commission

        # 返还保证金 + 盈亏
        self.capital += trade.margin_used + trade.pnl

    def _record_equity(self, date_str: str):
        """记录当日权益"""
        unrealized = 0
        for trade in self._get_active_trades():
            current_price = self.get_daily_price(trade.symbol, date_str)
            if current_price and trade.entry_price > 0:
                unrealized += (trade.entry_price - current_price)

        total_equity = self.capital + unrealized
        self.equity_curve.append({
            "date": date_str,
            "equity": total_equity,
            "cash": self.capital,
            "unrealized": unrealized,
            "active_trades": len(self._get_active_trades()),
        })

    def _compute_metrics(self, trading_days: List[str]) -> BacktestResult:
        """计算绩效指标"""
        result = BacktestResult()
        result.trades = [t for t in self.trades if t.state == TradeState.CLOSED]
        result.total_trades = len(result.trades)

        if result.total_trades == 0:
            log.warning("无有效交易")
            return result

        # 胜率
        result.winning_trades = sum(1 for t in result.trades if t.pnl > 0)
        result.losing_trades = result.total_trades - result.winning_trades
        result.win_rate = result.winning_trades / result.total_trades if result.total_trades > 0 else 0

        # 盈亏
        result.total_pnl = sum(t.pnl for t in result.trades)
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
        pnls = [t.pnl for t in result.trades]
        result.avg_pnl = np.mean(pnls)
        wins = [t.pnl for t in result.trades if t.pnl > 0]
        losses = [t.pnl for t in result.trades if t.pnl <= 0]
        result.avg_win = np.mean(wins) if wins else 0
        result.avg_loss = np.mean(losses) if losses else 0
        result.max_win = max(pnls)
        result.max_loss = min(pnls)
        result.avg_holding_days = np.mean([t.holding_days for t in result.trades])

        # 盈亏比
        total_wins = sum(wins) if wins else 0
        total_losses = abs(sum(losses)) if losses else 1
        result.profit_factor = total_wins / total_losses if total_losses > 0 else float("inf")

        # 最大回撤（从权益曲线计算）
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

            # 夏普比率（日收益率）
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

        return result


# ======================================================================
# 报告输出
# ======================================================================
def print_backtest_report(result: BacktestResult):
    """打印回测报告"""
    log.info("")
    log.info("=" * 70)
    log.info("期权卖方策略回测报告")
    log.info("=" * 70)

    log.info(f"\n📅 回测期间: {result.start_date} ~ {result.end_date} ({result.trading_days} 个交易日)")
    log.info(f"\n💰 资金:")
    log.info(f"  初始资金: {result.initial_capital:,.0f}")
    log.info(f"  最终资金: {result.final_capital:,.0f}")
    log.info(f"  总收益:   {result.total_return*100:+.2f}%")
    log.info(f"  年化收益: {result.annualized_return*100:+.2f}%")

    log.info(f"\n📊 交易统计:")
    log.info(f"  总交易:   {result.total_trades} 笔")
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

    log.info(f"\n⚠️ 风险指标:")
    log.info(f"  最大回撤:   {result.max_drawdown*100:.2f}%")
    log.info(f"  回撤持续:   {result.max_drawdown_duration} 天")
    log.info(f"  夏普比率:   {result.sharpe_ratio:.2f}")

    # 交易明细
    if result.trades:
        log.info(f"\n📋 最近 10 笔交易:")
        for t in result.trades[-10:]:
            log.info(f"  {t.entry_date} {t.symbol:<24} {t.option_class:<6} "
                     f"开={t.entry_price:.2f} 平={t.exit_price:.2f} "
                     f"盈={t.pnl:+.2f} ({t.pnl_pct*100:+.1f}%) "
                     f"持{t.holding_days}天 {t.exit_reason}")

    log.info("")
    log.info("=" * 70)


def save_backtest_report(result: BacktestResult, output_path: str = "backtest_report.json"):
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
    parser = argparse.ArgumentParser(description="期权卖方策略回测引擎")
    parser.add_argument("--data-dir", default=DATA_DIR, help="数据目录")
    parser.add_argument("--capital", type=float, default=INITIAL_CAPITAL, help="初始资金")
    parser.add_argument("--output", default="backtest_report.json", help="报告输出路径")
    args = parser.parse_args()

    # 测试：用模拟数据运行回测
    log.info("=" * 60)
    log.info("回测引擎自检")
    log.info("=" * 60)

    engine = BacktestEngine(data_dir=args.data_dir, capital=args.capital)

    if not engine.load_data():
        log.warning("未找到历史数据，请先运行 python data_downloader.py 下载数据")
        log.info("")
        log.info("提示：")
        log.info("  1. 先运行: python data_downloader.py --months 3")
        log.info("  2. 再运行: python backtest_engine.py --data-dir ./data")
        sys.exit(0)

    result = engine.run()
    print_backtest_report(result)
    save_backtest_report(result, args.output)

    log.info("自检完成")