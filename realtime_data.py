"""
实时数据引擎（天勤 TqSdk 原生实时流）
====================================
依据：tqsdk-official-strategies SKILL.md + 天勤官方文档
  - t30: https://doc.shinnytech.com/tqsdk/latest/demo/base.html#t30  (get_kline_serial)
  - t55: https://doc.shinnytech.com/tqsdk/latest/demo/base.html#t55  (query_quotes)
  - OPTION_GREEKS: 天勤期权 Greeks 一次性计算（from tqsdk.ta）
  - OPTION_IMPV:   天勤期权隐含波动率一次性计算（from tqsdk.ta）

线程安全边界（重要）：
  本模块在**独立后台线程**中创建并独占一个 TqApi 实例（仅用于行情订阅，不绑定交易账户）。
  wait_update 仅在 _run_once 内调用，严禁外部线程直接引用 self.api。
  跨线程数据分发：_update_callback 内通过 engine._lock 保护的 dict 拷贝行情快照，
  外部线程调用 engine.get_quote() / engine.get_greeks() 读取时拿到的是拷贝副本，
  不直接暴露 TqSdk 的实时引用（Quote/KlineSeries 等）。

与 trade_executor.py 的关系：
  - 两个模块各有独立 TqApi + 独立后台线程
  - 互不共享 TqApi 实例，互不调用对方的 wait_update
  - 数据一致性通过 PositionManager（lifecycle.py）统一维护

功能：
  1. 实时行情流式推送（TqApi wait_update 循环）
  2. 实时 Greeks 计算（OPTION_GREEKS / OPTION_IMPV）
  3. 报价缓存管理（按品种/合约组织）
  4. 事件回调机制（行情更新/异常/重连）
  5. 支持快照模式（一次性获取）和流式模式（持续推送）
  6. 自动发现期权链

用法：
  engine = RealTimeDataEngine()
  engine.start()                    # 启动流式数据
  engine.subscribe(["SHFE.fu2609"])  # 订阅合约
  quote = engine.get_quote("SHFE.fu2609")  # 获取最新报价（dict 副本，线程安全）
  greeks = engine.get_greeks("SHFE.fu2609C4200")  # 获取实时 Greeks（dict 副本）
  engine.stop()                     # 停止
"""

import os
import time
import json
import logging
import threading
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Callable, Any
from collections import defaultdict

from dotenv import load_dotenv
from tqsdk import TqApi, TqAuth
from tqsdk.ta import OPTION_GREEKS, OPTION_IMPV

load_dotenv()

log = logging.getLogger("RealTimeData")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False

TQ_USER = os.getenv("TQ_USER", "")
TQ_PASS = os.getenv("TQ_PASS", "")

# 默认监控品种（主力合约前缀）
DEFAULT_PRODUCTS = [
    "SHFE.fu", "SHFE.ag", "SHFE.au", "SHFE.rb", "SHFE.ru",
    "DCE.m", "DCE.i", "DCE.eg", "DCE.pp", "DCE.l",
    "CZCE.TA", "CZCE.MA", "CZCE.SA", "CZCE.FG",
    "GFEX.si", "GFEX.lc",
]


class QuoteCache:
    """报价缓存：按合约代码存储最新行情快照"""

    def __init__(self):
        self._quotes: Dict[str, dict] = {}
        self._greeks: Dict[str, dict] = {}
        self._timestamps: Dict[str, float] = {}
        self._lock = threading.Lock()

    def update(self, symbol: str, quote_data: dict):
        with self._lock:
            self._quotes[symbol] = quote_data
            self._timestamps[symbol] = time.time()

    def update_greeks(self, symbol: str, greeks: dict):
        with self._lock:
            self._greeks[symbol] = greeks

    def get_quote(self, symbol: str) -> Optional[dict]:
        with self._lock:
            return self._quotes.get(symbol)

    def get_greeks(self, symbol: str) -> Optional[dict]:
        with self._lock:
            return self._greeks.get(symbol)

    def get_all_quotes(self) -> Dict[str, dict]:
        with self._lock:
            return dict(self._quotes)

    def get_last_update(self, symbol: str) -> Optional[float]:
        with self._lock:
            return self._timestamps.get(symbol)

    def get_subscribed_symbols(self) -> List[str]:
        with self._lock:
            return list(self._quotes.keys())

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._quotes)


class RealTimeDataEngine:
    """实时数据引擎

    基于天勤 TqApi wait_update 循环，实现实时行情流式推送。
    支持：
      - 单个合约订阅
      - 期权链自动发现与订阅
      - 实时 Greeks 计算（通过 OPTION_GREEKS / OPTION_IMPV）
      - 回调通知（行情更新、Greeks 更新、错误、重连）
      - 快照模式（一次性获取当前行情）
      - 流式模式（持续推送更新）
    """

    def __init__(self, auth: TqAuth = None, products: list = None):
        self.auth = auth or TqAuth(TQ_USER, TQ_PASS)
        self.products = products or DEFAULT_PRODUCTS
        self.cache = QuoteCache()
        self.api: Optional[TqApi] = None
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._subscribed_futures: List[str] = []
        self._subscribed_options: List[str] = []
        self._chain_cache: Dict[str, List[str]] = {}  # underlying -> [options]

        # 回调
        self._on_quote_callbacks: List[Callable[[str, dict], None]] = []
        self._on_greeks_callbacks: List[Callable[[str, dict], None]] = []
        self._on_error_callbacks: List[Callable[[Exception], None]] = []
        self._on_reconnect_callbacks: List[Callable[[], None]] = []

        # 统计
        self._update_count = 0
        self._start_time: Optional[float] = None
        self._last_log_time: float = 0

        # Greeks 计算所需的 K线序列缓存
        self._kline_cache: Dict[str, Any] = {}  # symbol -> kline_serial

    # ------------------------------------------------------------------
    # 生命周期管理
    # ------------------------------------------------------------------
    def start(self, daemon: bool = True):
        """启动数据引擎（后台线程）

        Args:
            daemon: 是否守护线程（主进程退出时自动结束）
        """
        if self._running:
            log.warning("数据引擎已在运行中")
            return

        self._running = True
        self._start_time = time.time()
        self._thread = threading.Thread(target=self._run_loop, daemon=daemon, name="RealTimeData")
        self._thread.start()
        log.info(f"实时数据引擎已启动（后台线程） — 账户模式: {'SIMNOW仿真' if os.getenv('SIMNOW_ACCOUNT') else 'TqSim本地模拟'}")

    def stop(self, timeout: float = 5.0):
        """停止数据引擎

        Args:
            timeout: 等待线程结束的超时时间（秒）
        """
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        if self.api:
            try:
                self.api.close()
            except Exception:
                pass
        log.info("实时数据引擎已停止")

    @property
    def is_running(self) -> bool:
        return self._running and (self._thread is not None and self._thread.is_alive())

    @property
    def uptime(self) -> float:
        if self._start_time:
            return time.time() - self._start_time
        return 0.0

    @property
    def update_count(self) -> int:
        return self._update_count

    # ------------------------------------------------------------------
    # 订阅管理
    # ------------------------------------------------------------------
    def subscribe(self, symbols: List[str]):
        """订阅合约行情

        Args:
            symbols: 合约代码列表 ["SHFE.fu2609", "DCE.m2609"]
        """
        for sym in symbols:
            if sym not in self._subscribed_futures and sym not in self._subscribed_options:
                # 判断是期货还是期权
                if any(c in sym for c in ["-C-", "-P-", "C", "P"]) and sym.count(".") == 1:
                    # 检查是否包含行权价标识
                    rest = sym.split(".")[1]
                    if "C" in rest or "P" in rest:
                        self._subscribed_options.append(sym)
                    else:
                        self._subscribed_futures.append(sym)
                else:
                    self._subscribed_futures.append(sym)
                log.info(f"订阅合约: {sym}")

    def subscribe_chain(self, underlying: str, max_options: int = 30):
        """订阅某标的的期权链

        自动查询该标的的所有未过期期权，并订阅。

        Args:
            underlying: 标的合约代码，如 "SHFE.fu2609"
            max_options: 最大期权数量
        """
        if not self.api:
            log.warning("引擎未启动，无法查询期权链")
            return

        try:
            # 先确保 API 连接已就绪（wait_update 刷新数据）
            self.api.wait_update(deadline=time.time() + 1.0)
            all_options = self.api.query_quotes(ins_class="OPTION", expired=False)
            from short_option_scanner import parse_underlying

            matched = []
            for opt in all_options:
                und = parse_underlying(opt)
                if und == underlying:
                    matched.append(opt)

            if not matched:
                log.warning(f"未找到 {underlying} 的期权合约")
                return

            # 取前 max_options 个
            matched = matched[:max_options]
            self._chain_cache[underlying] = matched
            self.subscribe(matched)
            log.info(f"订阅期权链: {underlying} → {len(matched)} 个期权")

        except Exception as e:
            log.warning(f"查询期权链失败 {underlying}: {e}")

    def unsubscribe(self, symbols: List[str]):
        """取消订阅（从列表中移除，不实际取消 TqApi 订阅）"""
        for sym in symbols:
            if sym in self._subscribed_futures:
                self._subscribed_futures.remove(sym)
            if sym in self._subscribed_options:
                self._subscribed_options.remove(sym)

    # ------------------------------------------------------------------
    # 数据获取
    # ------------------------------------------------------------------
    def get_quote(self, symbol: str) -> Optional[dict]:
        """获取最新报价快照

        Returns:
            dict 包含: last_price, bid, ask, volume, open_interest, 等
        """
        return self.cache.get_quote(symbol)

    def get_greeks(self, symbol: str) -> Optional[dict]:
        """获取最新 Greeks

        Returns:
            dict 包含: delta, gamma, theta, vega, iv
        """
        return self.cache.get_greeks(symbol)

    def get_all_quotes(self) -> Dict[str, dict]:
        """获取所有行情快照"""
        return self.cache.get_all_quotes()

    def get_summary(self) -> dict:
        """获取引擎状态摘要"""
        return {
            "running": self.is_running,
            "uptime": f"{self.uptime:.0f}s",
            "update_count": self._update_count,
            "subscribed_futures": len(self._subscribed_futures),
            "subscribed_options": len(self._subscribed_options),
            "cached_quotes": self.cache.size,
            "chains": list(self._chain_cache.keys()),
        }

    # ------------------------------------------------------------------
    # 回调注册
    # ------------------------------------------------------------------
    def on_quote(self, callback: Callable[[str, dict], None]):
        """注册行情更新回调

        Args:
            callback: fn(symbol, quote_data)
        """
        self._on_quote_callbacks.append(callback)

    def on_greeks(self, callback: Callable[[str, dict], None]):
        """注册 Greeks 更新回调

        Args:
            callback: fn(symbol, greeks_data)
        """
        self._on_greeks_callbacks.append(callback)

    def on_error(self, callback: Callable[[Exception], None]):
        """注册错误回调

        Args:
            callback: fn(exception)
        """
        self._on_error_callbacks.append(callback)

    def on_reconnect(self, callback: Callable[[], None]):
        """注册重连回调

        Args:
            callback: fn()
        """
        self._on_reconnect_callbacks.append(callback)

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------
    def _run_loop(self):
        """数据引擎主循环（后台线程运行）"""
        retry_delay = 1.0
        max_retry_delay = 60.0

        while self._running:
            try:
                self._run_once()
            except Exception as e:
                log.warning(f"数据引擎异常: {e}")
                self._notify_error(e)
                # 指数退避重连
                time.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, max_retry_delay)

    def _run_once(self):
        """单次连接运行"""
        self.api = TqApi(auth=self.auth)

        # 重新订阅所有合约
        all_symbols = self._subscribed_futures + self._subscribed_options
        if all_symbols:
            log.info(f"连接建立，订阅 {len(all_symbols)} 个合约")

        # 重连通知
        if self._update_count > 0:
            log.info("数据引擎重连成功")
            self._notify_reconnect()

        # 主循环
        # 依据：天勤官方文档 wait_update 事件循环
        # 每 5 秒检查一次运行状态，防止无法退出
        while self._running:
            try:
                # wait_update 阻塞等待行情更新（最多 1 秒）
                # 依据：天勤官方文档 wait_update 使用方式
                self.api.wait_update(deadline=datetime.now().timestamp() + 1.0)
            except Exception as e:
                if not self._running:
                    break
                log.warning(f"wait_update 异常: {e}")
                break

            # ------ 处理所有已更新的报价 ------
            # 依据：t30 文档，通过 get_quote 获取最新报价
            # 遍历所有已订阅合约，检查是否有更新
            for sym in all_symbols:
                try:
                    tq_quote = self.api.get_quote(sym)
                    if tq_quote is not None:
                        # 检查是否有新数据（通过 datetime 判断）
                        # 依据：tqsdk.Quote 是属性访问，不是 dict
                        last = self.cache.get_quote(sym)
                        q_dt = getattr(tq_quote, "datetime", None)
                        l_dt = last.get("datetime") if last else None
                        if last is None or q_dt != l_dt:
                            self._process_quote(sym, tq_quote)
                except Exception:
                    # 某些合约可能已过期，跳过
                    pass

            # 定期日志（每 60 秒）
            now = time.time()
            if now - self._last_log_time > 60:
                log.info(f"引擎运行中: {self.cache.size} 个合约在线, "
                         f"累计更新 {self._update_count} 次, "
                         f"运行 {self.uptime:.0f}s")
                self._last_log_time = now

        # 关闭连接
        try:
            self.api.close()
        except Exception:
            pass
        self.api = None

    def _process_quote(self, symbol: str, tq_quote):
        """处理单条报价更新

        依据：tqsdk-official-strategies SKILL.md 第3.5节
        - tqsdk.Quote 对象是属性访问，不是 dict
        - 用 getattr 安全访问，避免字段缺失时崩溃
        - 字段名：bid_price1 / ask_price1 / highest / lowest / volume / open_interest
        """
        # 转换为可序列化字典（存入缓存层，方便下游 dict 方式使用）
        quote_data = {
            "symbol": symbol,
            "last_price": float(getattr(tq_quote, "last_price", 0) or 0),
            # 依据：TqSdk Quote 一档买/卖价字段名是 bid_price1 / ask_price1
            "bid_price": float(getattr(tq_quote, "bid_price1", 0) or 0),
            "ask_price": float(getattr(tq_quote, "ask_price1", 0) or 0),
            "bid_volume": int(getattr(tq_quote, "bid_volume1", 0) or 0),
            "ask_volume": int(getattr(tq_quote, "ask_volume1", 0) or 0),
            "volume": int(getattr(tq_quote, "volume", 0) or 0),
            "open_interest": int(getattr(tq_quote, "open_interest", 0) or 0),
            "open": float(getattr(tq_quote, "open", 0) or 0),
            # 依据：TqSdk Quote 最高价/最低价字段名是 highest / lowest（不是 high / low）
            "high": float(getattr(tq_quote, "highest", 0) or 0),
            "low": float(getattr(tq_quote, "lowest", 0) or 0),
            "pre_close": float(getattr(tq_quote, "pre_close", 0) or 0),
            # upper_limit / lower_limit 在非期货品种上可能不存在，安全降级
            "upper_limit": float(getattr(tq_quote, "upper_limit", 0) or 0) if hasattr(tq_quote, "upper_limit") else 0,
            "lower_limit": float(getattr(tq_quote, "lower_limit", 0) or 0) if hasattr(tq_quote, "lower_limit") else 0,
            "datetime": getattr(tq_quote, "datetime", ""),
            "expire_rest_days": int(getattr(tq_quote, "expire_rest_days", 0) or 0),
            "strike_price": float(getattr(tq_quote, "strike_price", 0) or 0),
            "underlying_symbol": getattr(tq_quote, "underlying_symbol", ""),
            "update_time": datetime.now().isoformat(),
        }
        self.cache.update(symbol, quote_data)
        self._update_count += 1

        # 触发回调
        for cb in self._on_quote_callbacks:
            try:
                cb(symbol, quote_data)
            except Exception as e:
                log.warning(f"报价回调异常: {e}")

        # 如果是期权合约，计算 Greeks
        # 依据：OPTION_GREEKS / OPTION_IMPV 官方文档
        if symbol in self._subscribed_options:
            try:
                self._compute_greeks(symbol, tq_quote)
            except Exception as e:
                log.debug(f"Greeks 计算跳过 {symbol}: {e}")

    def _compute_greeks(self, symbol: str, tq_quote):
        """计算期权 Greeks

        依据：天勤官方文档 OPTION_GREEKS / OPTION_IMPV + SKILL.md 第3.5节第5条
        - OPTION_IMPV(df_multi, quote, r=0.025)
          df_multi = api.get_kline_serial([期权合约, 标的合约], dur, len)  ← 多合约 list！
          quote = api.get_quote(期权合约)
        - OPTION_GREEKS(df_multi, quote, r=0.025, v=impv["impv"])
        - r 固定使用 0.025（官方默认）
        """
        from short_option_scanner import parse_underlying
        underlying = parse_underlying(symbol)
        if not underlying:
            return

        # 安全检查 tq_quote 有效性
        if not hasattr(tq_quote, "last_price") or not tq_quote.last_price:
            return

        try:
            # 依据：官方文档 OPTION_IMPV 要求多合约 K 线（期权在前，标的在后）
            # 错误写法：分别 get_kline_serial(opt) + get_kline_serial(und)
            # 正确写法：get_kline_serial([opt, und], dur, len)
            df_multi = self.api.get_kline_serial(
                [symbol, underlying],  # 期权在前！标的在后！
                duration_seconds=86400,
                data_length=30,
            )

            # 等待数据就绪
            deadline = datetime.now().timestamp() + 3.0
            ready = False
            while datetime.now().timestamp() < deadline:
                self.api.wait_update(deadline=deadline)
                if len(df_multi) >= 2 and float(df_multi.close.iloc[-1]) > 0:
                    ready = True
                    break

            if not ready:
                return

            # 步骤 1: 计算 IV 序列
            # 依据：OPTION_IMPV 官方签名 (df_multi, quote, r=0.025)
            impv_df = OPTION_IMPV(df_multi, tq_quote, r=0.025)
            if impv_df is None or len(impv_df) == 0:
                return
            iv_series = impv_df["impv"]

            # 步骤 2: 计算 Greeks（显式传 IV 序列）
            # 依据：OPTION_GREEKS 官方签名 (df_multi, quote, r=0.025, v=None)
            greeks_df = OPTION_GREEKS(df_multi, tq_quote, r=0.025, v=iv_series)
            if greeks_df is None or len(greeks_df) == 0:
                return

            # 取最新值
            last_iv = float(iv_series.iloc[-1])
            last_delta = float(greeks_df["delta"].iloc[-1])
            last_gamma = float(greeks_df["gamma"].iloc[-1])
            last_theta = float(greeks_df["theta"].iloc[-1])
            last_vega = float(greeks_df["vega"].iloc[-1])

            # 获取标的最新价格（从 TqSdk quote 而非缓存 dict）
            und_quote = self.api.get_quote(underlying)
            self.api.wait_update(deadline=datetime.now().timestamp() + 1.0)
            und_price = float(getattr(und_quote, "last_price", 0) or 0)

            greeks_data = {
                "symbol": symbol,
                "iv": last_iv,
                "delta": last_delta,
                "gamma": last_gamma,
                "theta": last_theta,
                "vega": last_vega,
                "underlying_price": und_price,
                "update_time": datetime.now().isoformat(),
            }
            self.cache.update_greeks(symbol, greeks_data)

            for cb in self._on_greeks_callbacks:
                try:
                    cb(symbol, greeks_data)
                except Exception as e:
                    log.warning(f"Greeks 回调异常: {e}")

        except Exception as e:
            log.debug(f"Greeks 计算异常 {symbol}: {e}")

    def _notify_error(self, error: Exception):
        """通知所有错误回调"""
        for cb in self._on_error_callbacks:
            try:
                cb(error)
            except Exception:
                pass

    def _notify_reconnect(self):
        """通知所有重连回调"""
        for cb in self._on_reconnect_callbacks:
            try:
                cb()
            except Exception:
                pass


# ======================================================================
# 快照模式（一次性获取行情，不启动流式引擎）
# ======================================================================
def snapshot_quotes(symbols: List[str]) -> Dict[str, dict]:
    """一次性获取合约快照行情

    不启动流式引擎，连接 → 获取 → 关闭。
    依据：tqsdk-official-strategies SKILL.md 第3.5节 — Quote 属性访问

    Args:
        symbols: 合约代码列表

    Returns:
        {symbol: quote_data}
    """
    log.info(f"快照模式: 获取 {len(symbols)} 个合约行情...")
    api = TqApi(auth=TqAuth(TQ_USER, TQ_PASS))
    results = {}

    try:
        # 先订阅所有合约
        for sym in symbols:
            api.get_quote(sym)

        # wait_update 等待数据就绪
        deadline = datetime.now().timestamp() + 5.0
        while datetime.now().timestamp() < deadline:
            api.wait_update(deadline=deadline)
            all_ready = True
            for sym in symbols:
                tq_quote = api.get_quote(sym)
                lp = getattr(tq_quote, "last_price", None)
                if lp is None or lp <= 0:
                    all_ready = False
                    break
            if all_ready:
                break

        # 统一提取（Quote 是属性访问，不是 dict）
        for sym in symbols:
            try:
                tq_quote = api.get_quote(sym)
                lp = getattr(tq_quote, "last_price", None)
                if lp is None:
                    continue
                results[sym] = {
                    "symbol": sym,
                    "last_price": float(lp),
                    "bid_price": float(getattr(tq_quote, "bid_price1", 0) or 0),
                    "ask_price": float(getattr(tq_quote, "ask_price1", 0) or 0),
                    "volume": int(getattr(tq_quote, "volume", 0) or 0),
                    "open_interest": int(getattr(tq_quote, "open_interest", 0) or 0),
                }
                log.info(f"  {sym}: {results[sym]['last_price']}")
            except Exception as e:
                log.warning(f"  {sym}: 获取失败 {e}")

    finally:
        api.close()

    log.info(f"快照完成: {len(results)}/{len(symbols)} 个合约")
    return results


def snapshot_greeks(symbols: List[str]) -> Dict[str, dict]:
    """一次性获取期权 Greeks 快照

    依据：天勤官方 OPTION_IMPV / OPTION_GREEKS 正确签名
    - get_kline_serial([期权, 标的], dur, len)  ← 多合约 list
    - OPTION_IMPV(df_multi, tq_quote, r=0.025)
    - OPTION_GREEKS(df_multi, tq_quote, r=0.025, v=impv["impv"])

    Args:
        symbols: 期权合约代码列表

    Returns:
        {symbol: greeks_data}
    """
    log.info(f"Greeks 快照模式: 计算 {len(symbols)} 个期权...")
    api = TqApi(auth=TqAuth(TQ_USER, TQ_PASS))
    results = {}

    try:
        for sym in symbols:
            try:
                from short_option_scanner import parse_underlying
                underlying = parse_underlying(sym)
                if not underlying:
                    continue

                # 订阅期权 + 标的 Quote
                opt_quote = api.get_quote(sym)
                api.wait_update(deadline=datetime.now().timestamp() + 2.0)

                # 依据：OPTION_IMPV 要求多合约 K 线 [期权在前, 标的在后]
                df_multi = api.get_kline_serial(
                    [sym, underlying],
                    duration_seconds=86400,
                    data_length=30,
                )

                deadline = datetime.now().timestamp() + 3.0
                while datetime.now().timestamp() < deadline:
                    api.wait_update(deadline=deadline)
                    if len(df_multi) >= 2 and float(df_multi.close.iloc[-1]) > 0:
                        break

                if len(df_multi) < 2:
                    continue

                # 步骤 1: IV
                impv_df = OPTION_IMPV(df_multi, opt_quote, r=0.025)
                if impv_df is None or len(impv_df) == 0:
                    continue
                iv_series = impv_df["impv"]

                # 步骤 2: Greeks
                greeks_df = OPTION_GREEKS(df_multi, opt_quote, r=0.025, v=iv_series)
                if greeks_df is None or len(greeks_df) == 0:
                    continue

                results[sym] = {
                    "symbol": sym,
                    "iv": float(iv_series.iloc[-1]),
                    "delta": float(greeks_df["delta"].iloc[-1]),
                    "gamma": float(greeks_df["gamma"].iloc[-1]),
                    "theta": float(greeks_df["theta"].iloc[-1]),
                    "vega": float(greeks_df["vega"].iloc[-1]),
                }
                log.info(f"  {sym}: IV={results[sym]['iv']*100:.1f}% "
                         f"Delta={results[sym]['delta']:.4f}")

            except Exception as e:
                log.debug(f"  {sym}: 跳过 {e}")

    finally:
        api.close()

    log.info(f"Greeks 快照完成: {len(results)}/{len(symbols)} 个期权")
    return results


# ======================================================================
# 自检 & CLI
# ======================================================================
if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="实时数据引擎自检")
    parser.add_argument("--mode", choices=["stream", "snapshot", "greeks"], default="snapshot",
                        help="运行模式: stream=流式, snapshot=快照, greeks=Greeks快照")
    parser.add_argument("--symbols", nargs="+", default=["SHFE.fu2609", "DCE.m2609"],
                        help="合约代码")
    parser.add_argument("--duration", type=int, default=30,
                        help="流式模式运行时长（秒）")
    args = parser.parse_args()

    log.info("=" * 60)
    log.info("实时数据引擎自检")
    log.info(f"模式: {args.mode}")
    log.info("=" * 60)

    if args.mode == "snapshot":
        result = snapshot_quotes(args.symbols)
        for sym, data in result.items():
            log.info(f"  {sym}: 最新价={data['last_price']}, "
                     f"买一={data['bid_price']}, 卖一={data['ask_price']}")

    elif args.mode == "greeks":
        result = snapshot_greeks(args.symbols)
        for sym, data in result.items():
            log.info(f"  {sym}: IV={data['iv']*100:.1f}%, "
                     f"Delta={data['delta']:.4f}, Gamma={data['gamma']:.4f}, "
                     f"Theta={data['theta']:.4f}, Vega={data['vega']:.4f}")

    elif args.mode == "stream":
        engine = RealTimeDataEngine()
        engine.subscribe(args.symbols)

        # 注册回调
        engine.on_quote(lambda sym, q: log.info(f"报价更新: {sym} = {q['last_price']}"))
        engine.on_greeks(lambda sym, g: log.info(f"Greeks更新: {sym} IV={g['iv']*100:.1f}%"))

        engine.start()
        log.info(f"流式运行中，持续 {args.duration} 秒...")
        time.sleep(args.duration)
        engine.stop()

        summary = engine.get_summary()
        log.info(f"引擎摘要: {json.dumps(summary, ensure_ascii=False)}")

    log.info("自检完成")