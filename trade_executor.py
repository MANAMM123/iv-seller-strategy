"""
交易执行引擎 — 信号到自动开平仓的完整链路
=========================================
依据：tqsdk-official-strategies SKILL.md + 天勤官方文档
  - insert_order: 原生下单接口
  - TargetPosTask: 目标净持仓管理器（优先于 insert_order）
  - wait_update: 事件循环驱动
  - get_quote: 实时行情获取

线程安全边界（重要）：
  本模块在**独立后台线程**中创建并独占一个 TqApi 实例。
  TqSdk 要求：每个线程独占一个 TqApi，wait_update 仅在本线程调用。
  严禁跨线程共享 TqApi / Quote / K线序列 / Account 等实时引用。
  跨线程通信通过 queue.Queue 或 threading.Event，对象仅限基本数据类型。

架构决策：
  - 独立下单连接 vs 数据订阅连接：分开 → 互不干扰、故障隔离
  - TargetPosTask 占比 ~60%，insert_order 保留用于网格/价差/期权组合

三级降级连接链（_try_connect）：
  SIMNOW TqCtp → TqKq 快期模拟 → TqSim 本地模拟

功能：
  1. 自动检测进场信号 → 风控校验 → 下单
  2. 持仓实时监控 → 离场信号 → 自动平仓
  3. 多品种并发持仓（受 PositionManager 约束）
  4. 飞书通知（开仓/平仓/风控预警）
  5. 独立下单连接，不干扰实时数据引擎

依赖：
  - lifecycle.py: 持仓管理 + 风控规则
  - signals.py: 进场信号融合
  - realtime_data.py: 行情数据源
  - feishu_notify.py: 通知
"""

import os
import time
import json
import logging
import threading
from datetime import datetime
from typing import Dict, List, Optional, Callable
from dotenv import load_dotenv

from tqsdk import TqApi, TqAuth, TqKq, TargetPosTask
try:
    from tqsdk import TqCtp
except ImportError:
    TqCtp = None  # tqsdk_zq_otg 未安装时降级

from lifecycle import RISK, PositionState, ExitReason

load_dotenv()

log = logging.getLogger("TradeExecutor")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False

TQ_USER = os.getenv("TQ_USER", "")
TQ_PASS = os.getenv("TQ_PASS", "")

# SIMNOW 仿真交易账户（可选）
# 依据：SIMNOW 官网 product.action + FAQ
# BrokerID: 9999, AppID: simnow_client_test, AuthCode: 0000000000000000 (16个0)
SIMNOW_ACCOUNT = os.getenv("SIMNOW_ACCOUNT", "")
SIMNOW_PASSWORD = os.getenv("SIMNOW_PASSWORD", "")

# SIMNOW CTP 直连参数（官方公布）
SIMNOW_BROKER_ID = "9999"
SIMNOW_APP_ID = "simnow_client_test"
SIMNOW_AUTH_CODE = "0000000000000000"
# 交易前置地址（三组线路，优先第一组）
SIMNOW_TRADE_FRONT = "tcp://182.254.243.31:30001"
SIMNOW_TRADE_FRONT_FALLBACK = [
    "tcp://182.254.243.31:30002",
    "tcp://182.254.243.31:30003",
]
SIMNOW_OTG_INSTALLED = TqCtp is not None  # tqsdk_zq_otg 是否可用

# 默认执行参数
CHECK_INTERVAL = 10          # 信号检查间隔（秒）
POSITION_CHECK_INTERVAL = 5   # 持仓检查间隔（秒）
TQSDK_SYNC_INTERVAL = 30      # 天勤持仓真值同步间隔（秒）— 感知外部手动平仓
ENTRY_SIGNAL_MIN = 1      # 至少 N 个信号确认才进场（降为1测试下单）
ORDER_TIMEOUT = 30        # 订单等待超时（秒）
MAX_SLIPPAGE = 0.05       # 最大滑点（权利金的 5%）
DEFAULT_QUANTITY = 1      # 默认开仓数量


class TradeExecutor:
    """交易执行引擎

    在后台线程中运行，独立 TqApi 连接用于下单。
    从实时数据引擎获取信号，从 PositionManager 管理持仓。

    Usage:
        executor = TradeExecutor(engine, pm, notifier, journal)
        executor.start()
        ...
        executor.stop()
    """

    def __init__(self, engine, pm, notifier, journal,
                 entry_min_signals: int = ENTRY_SIGNAL_MIN,
                 quantity: int = DEFAULT_QUANTITY):
        """
        Args:
            engine: RealTimeDataEngine 实例（行情数据源）
            pm: PositionManager 实例（持仓管理）
            notifier: FeishuNotifier 实例（通知）
            journal: TradingJournal 实例（交易日志）
            entry_min_signals: 最少信号数才进场
            quantity: 默认开仓数量
        """
        self.engine = engine
        self.pm = pm
        self.notifier = notifier
        self.journal = journal
        self.entry_min_signals = entry_min_signals
        self.quantity = quantity

        self.api: Optional[TqApi] = None
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._candidates_cache: List[Dict] = []  # 外部注入的候选列表
        self._candidates_lock = threading.Lock()
        self._pending_orders: Dict[str, dict] = {}  # symbol -> order info (legacy insert_order 模式)
        self._cooldown_until: Dict[str, float] = {}  # symbol -> 下次允许开仓的时间戳（防无限循环）
        self._cooldown_seconds = 120  # 同一 symbol 开仓后冷却 120 秒
        self._targets: Dict[str, TargetPosTask] = {}  # symbol -> TargetPosTask (官方推荐)
        self._target_initialized: set = set()  # 已初始化过 TargetPosTask 的 symbol

        # 统计
        self._stats = {
            "signals_checked": 0,
            "entries_attempted": 0,
            "entries_filled": 0,
            "entries_rejected": 0,
            "exits_executed": 0,
            "errors": 0,
        }

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self):
        """启动交易执行引擎（后台线程）"""
        if self._running:
            log.warning("交易执行引擎已在运行")
            return

        self._running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="TradeExecutor")
        self._thread.start()
        log.info("交易执行引擎已启动（后台线程）")

    def stop(self, timeout: float = 5.0):
        """停止交易执行引擎"""
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        if self.api:
            try:
                self.api.close()
            except Exception:
                pass
        log.info("交易执行引擎已停止")

    def _try_connect(self) -> Optional[TqApi]:
        """建立交易连接（三级降级链）

        依据：SIMNOW 官网 product.action + FAQ + 天勤官方 account-type-matrix.md

        连接优先级：
          [1] SIMNOW CTP 直连 (TqCtp, broker=9999) — 需安装 tqsdk_zq_otg
          [2] TqKq Quick 模拟 (快期3可见)
          [3] TqSim 本地模拟 (仅本进程可见)
        """
        if not TQ_USER or not TQ_PASS:
            log.warning("未配置天勤账号 TQ_USER/TQ_PASS，无法建立交易连接")
            return None

        # ============================================================
        # [1] SIMNOW CTP 直连（最高优先级，真实仿真环境）
        # 依据：SIMNOW 官网 — BrokerID=9999, AppID=simnow_client_test
        #       AuthCode=0000000000000000, TradeFront=tcp://182.254.243.31:30001
        # 注意：需要 pip install tqsdk_zq_otg (CTP OT 网关)
        # ============================================================
        if TqCtp is not None and SIMNOW_ACCOUNT and SIMNOW_PASSWORD:
            log.info("尝试 SIMNOW CTP 直连 (broker=9999, otg已安装)...")
            all_fronts = [SIMNOW_TRADE_FRONT] + SIMNOW_TRADE_FRONT_FALLBACK
            for front_url in all_fronts:
                try:
                    account = TqCtp(
                        account_id=SIMNOW_ACCOUNT,
                        password=SIMNOW_PASSWORD,
                        front_broker=SIMNOW_BROKER_ID,
                        front_url=front_url,
                        app_id=SIMNOW_APP_ID,
                        auth_code=SIMNOW_AUTH_CODE,
                    )
                    api = TqApi(
                        account=account,
                        auth=TqAuth(TQ_USER, TQ_PASS),
                    )
                    api.wait_update(deadline=time.time() + 8.0)
                    acc = api.get_account()
                    log.info(f"✅ 下单连接已建立 (SIMNOW CTP直连: {SIMNOW_ACCOUNT}) — 权益={acc.balance:.2f}  前置={front_url}")
                    return api
                except Exception as e:
                    log.warning(f"SIMNOW 前置 {front_url} 连接失败: {e}")
                    try:
                        api.close()
                    except Exception:
                        pass
            log.warning("所有 SIMNOW 前置均失败，降级到 TqKq")
        elif TqCtp is None:
            log.info("跳过 SIMNOW (tqsdk_zq_otg 未安装)")
        elif not SIMNOW_ACCOUNT or not SIMNOW_PASSWORD:
            log.info("跳过 SIMNOW (未配置 SIMNOW_ACCOUNT/SIMNOW_PASSWORD)")

        # ============================================================
        # [2] TqKq Quick 模拟
        # 依据：account-type-matrix.md — 快期3客户端可见
        # ============================================================
        try:
            api = TqApi(
                account=TqKq(),
                auth=TqAuth(TQ_USER, TQ_PASS),
            )
            api.wait_update(deadline=time.time() + 5.0)
            account = api.get_account()
            log.info(f"✅ 下单连接已建立 (TqKq Quick模拟: {TQ_USER}) — 权益={account.balance:.2f}")
            return api
        except Exception as e:
            log.warning(f"TqKq 连接失败: {e}，降级到 TqSim 本地模拟")
            try:
                api.close()
            except Exception:
                pass

        # ============================================================
        # [3] TqSim 本地模拟（兜底）
        # 依据：天勤官方 — 仅本进程可见，用于开发测试
        # ============================================================
        try:
            from tqsdk import TqSim
            api = TqApi(
                account=TqSim(),
                auth=TqAuth(TQ_USER, TQ_PASS),
            )
            api.wait_update(deadline=time.time() + 3.0)
            account = api.get_account()
            log.info(f"✅ 下单连接已建立 (TqSim 本地模拟) — 权益={account.balance:.2f}")
            return api
        except Exception as e:
            log.warning(f"TqSim 也连接失败: {e}")

        return None

    def _get_or_create_target(self, symbol: str) -> Optional[TargetPosTask]:
        """懒加载获取或创建 TargetPosTask（官方推荐的目标仓位管理器）

        依据：天勤官方 tqsdk-strategies 规范（370 次 TargetPosTask vs 99 次 insert_order）
        - TargetPosTask 自动处理追单/撤单/反手/部分成交
        - 创建后缓存在 self._targets dict 中复用
        - 优先 TargetPosTask，insert_order 仅在特殊场景降级使用

        Args:
            symbol: 合约代码

        Returns:
            TargetPosTask 实例，或 None（创建失败）
        """
        if not self.api:
            return None

        if symbol in self._targets:
            return self._targets[symbol]

        try:
            # 先订阅合约（TargetPosTask 要求合约已订阅）
            _ = self.api.get_quote(symbol)
            self.api.wait_update(deadline=datetime.now().timestamp() + 3.0)

            # 创建 TargetPosTask（官方标准：在主循环外创建）
            target = TargetPosTask(self.api, symbol)
            self._targets[symbol] = target
            self._target_initialized.add(symbol)
            log.debug(f"📌 创建 TargetPosTask: {symbol}")
            return target
        except Exception as e:
            log.warning(f"TargetPosTask 创建失败 {symbol}: {e}（将降级 insert_order）")
            return None

    @property
    def is_running(self) -> bool:
        return self._running and (self._thread is not None and self._thread.is_alive())

    @property
    def stats(self) -> dict:
        return dict(self._stats)

    # ------------------------------------------------------------------
    # 候选注入
    # ------------------------------------------------------------------
    def update_candidates(self, candidates: List[Dict], actionables: List[Dict]):
        """更新候选列表（由扫描器回调注入）

        Args:
            candidates: 全量候选列表
            actionables: 通过信号筛选的可操作列表
        """
        with self._candidates_lock:
            self._candidates_cache = actionables or candidates
        log.info(f"交易引擎收到 {len(self._candidates_cache)} 个可操作候选")

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    def _run_loop(self):
        """执行引擎主循环

        依据：tqsdk-official-strategies SKILL.md 第 4 章
        - 每个线程独占一个 TqApi 实例，wait_update 仅在本线程调用
        - 连接失败时指数退避重连，避免 tight loop
        """
        retry_delay = 1.0
        max_retry_delay = 60.0

        while self._running:
            connected = False
            try:
                connected = self._run_once()
                # _run_once 正常结束意味着连接断开
            except Exception as e:
                import traceback
                log.warning(f"执行引擎异常: {e}\n{traceback.format_exc()}")
                self._stats["errors"] += 1

            if connected:
                retry_delay = 1.0  # 连接成功，重置退避
            else:
                retry_delay = min(retry_delay * 2, max_retry_delay)

            time.sleep(retry_delay)

    def _run_once(self) -> bool:
        """单次连接运行

        依据：tqsdk-official-strategies SKILL.md 第 4.5 节
        _try_connect() 已内置完整三级降级链 (SIMNOW → TqKq → TqSim)，
        若全部失败返回 None，表示网络层已完全不可用。

        Returns:
            bool: True = 本次成功建立过连接，False = 所有方案均失败
        """
        self.api = self._try_connect()
        if self.api is None:
            log.error("⚠️ 所有连接方案均失败（SIMNOW/TqKq/TqSim），等待后重试")
            return False

        last_check_time = 0
        last_pos_check_time = 0
        last_sync_time = 0

        while self._running:
            try:
                self.api.wait_update(deadline=datetime.now().timestamp() + 1.0)
            except Exception:
                break

            now = time.time()

            # ---- 每隔 CHECK_INTERVAL 检查进场信号 ----
            if now - last_check_time >= CHECK_INTERVAL:
                last_check_time = now
                self._check_entry_signals()

            # ---- 每隔 POSITION_CHECK_INTERVAL 检查持仓 ----
            if now - last_pos_check_time >= POSITION_CHECK_INTERVAL:
                last_pos_check_time = now
                self._check_positions()

            # ---- 每隔 TQSDK_SYNC_INTERVAL 从天勤端同步持仓真值 ----
            # 依据：天勤官方 accounts-and-trading.md + 经验库 611753
            # 感知快期3客户端等外部操作导致的持仓变化
            if now - last_sync_time >= TQSDK_SYNC_INTERVAL:
                last_sync_time = now
                try:
                    sync = self.pm.sync_from_tqsdk()
                    fixed = len(sync.get("local_only", []))
                    if fixed > 0:
                        log.warning(f"[持仓同步] 检测到 {fixed} 个外部平仓，已修复本地记录")
                except Exception as e:
                    log.debug(f"天勤持仓同步异常: {e}")

        # 关闭连接
        try:
            self.api.close()
        except Exception:
            pass
        self.api = None

        return True  # 本次连接曾成功建立，标记为连接型退出（非启动失败）

    # ------------------------------------------------------------------
    # 进场信号检查
    # ------------------------------------------------------------------
    def _check_entry_signals(self):
        """检查候选列表，判断是否进场

        依据：天勤官方 accounts-and-trading.md + 经验库 641997/1045225

        关键设计：
          - 运行期间信任本地记录，不逐次调 get_position()（订单撮合有延迟）
          - 用冷却期 + pending_orders 防同一 symbol 无限重复开仓
          - 启动时 sync_from_tqsdk 已将本地与天勤对齐
        """
        with self._candidates_lock:
            candidates = list(self._candidates_cache)

        if not candidates:
            return

        self._stats["signals_checked"] += 1
        active_count = len(self.pm.get_active_positions())
        now = time.time()

        for c in candidates:
            symbol = c["symbol"]

            # 1) 本地已有持仓（信任本地记录）
            if any(p.symbol == symbol for p in self.pm.get_active_positions()):
                continue

            # 2) 冷却期：防止同一 symbol 无限循环开仓
            cooldown_end = self._cooldown_until.get(symbol, 0)
            if now < cooldown_end:
                continue

            # 3) pending order：同一 symbol 有未完成订单
            if symbol in self._pending_orders:
                continue

            # 4) 检查是否已达最大持仓
            if active_count >= RISK.MAX_POSITIONS:
                log.info(f"已达最大持仓数 {RISK.MAX_POSITIONS}，跳过进场")
                break

            fusion = c.get("_fusion")
            if not fusion:
                continue

            # 信号门槛：极端卖方 或 (强烈卖方 + 信号数达标)
            should_enter = False
            if fusion.is_extreme_sell:
                should_enter = True
                log.info(f"极端卖方信号: {symbol} 信号数={fusion.signal_count}")
            elif fusion.is_strong_sell and fusion.signal_count >= self.entry_min_signals:
                should_enter = True
                log.info(f"强烈卖方信号: {symbol} 信号数={fusion.signal_count}")

            if not should_enter:
                continue

            # 执行开仓
            self._execute_entry(c)
            active_count += 1

    # ------------------------------------------------------------------
    # 开仓执行
    # ------------------------------------------------------------------
    def _execute_entry(self, candidate: Dict):
        """执行开仓（风控校验 → 创建持仓 → 下单）

        依据：天勤官方规范
        - TargetPosTask 优先 (tqsdk-strategies 370 次使用频率)
        - insert_order 降级 (仅 TargetPosTask 创建失败时)
        - trading_status 交易时段守卫
        - SELL OPEN 卖出开仓为空头

        防无限循环设计：
          - 下单前设置 _cooldown_until（120秒冷却期）
          - 冷却期到期后才会再次尝试
        """
        symbol = candidate["symbol"]
        self._stats["entries_attempted"] += 1

        # 0. 设置冷却期（防同一 symbol 无限循环开仓）
        self._cooldown_until[symbol] = time.time() + self._cooldown_seconds

        # 1. 风控校验（通过 PositionManager）
        pos = self.pm.create_position(candidate, quantity=self.quantity)
        if not pos:
            self._stats["entries_rejected"] += 1
            log.info(f"风控拒绝开仓: {symbol}")
            return

        # 2. 获取最新行情
        bid_price = candidate.get("effective_price", candidate.get("bid_price", 0))
        if bid_price <= 0:
            quote = self.engine.get_quote(symbol)
            if quote:
                bid_price = quote.get("bid_price", 0) or quote.get("last_price", 0)
            if bid_price <= 0:
                log.warning(f"开仓失败 {symbol}: 无效价格")
                self.pm.close_position(pos.position_id, reason=ExitReason.FORCED)
                self._stats["entries_rejected"] += 1
                self._cooldown_until.pop(symbol, None)
                return

        # 3. 强制订阅合约 + 交易时段守卫
        # 依据：天勤官方 accounts-and-trading.md — 下单前必须先 get_quote 订阅
        try:
            _ = self.api.get_quote(symbol)
            self.api.wait_update(deadline=datetime.now().timestamp() + 2.0)
        except Exception as e:
            log.warning(f"订阅 {symbol} 失败: {e}")

        # 依据：天勤官方 — quote.trading_status 指示当前合约交易状态
        try:
            q = self.api.get_quote(symbol)
            self.api.wait_update(deadline=datetime.now().timestamp() + 1.0)
            status = getattr(q, "trading_status", "") or ""
            if status and status != "TRADING":
                log.info(f"⏸ {symbol} 当前非交易时段 (trading_status={status})，跳过下单")
                self.pm.close_position(pos.position_id, reason=ExitReason.FORCED)
                self._stats["entries_rejected"] += 1
                self._cooldown_until.pop(symbol, None)
                return
        except Exception as e:
            log.debug(f"交易时段检查 {symbol} 异常: {e}")

        # 4. 下单：TargetPosTask 优先，insert_order 降级
        target = self._get_or_create_target(symbol)
        filled = False
        used_target = False

        if target is not None:
            # === 官方推荐：TargetPosTask ===
            # 依据：tqsdk-strategies — 370 次 TargetPosTask 使用频率
            # 空头目标 = -quantity，自动追价/撤单/处理部分成交
            try:
                log.info(f"开仓 (TargetPosTask): {symbol} 目标仓位={-self.quantity} (空头)")
                target.set_target_volume(-self.quantity)
                used_target = True

                # 等待成交：用 get_position() 轮询确认实际仓位
                # 依据：天勤官方 TargetPosTask 示例 — set_target_volume 后通过 position.pos 确认
                deadline = time.time() + ORDER_TIMEOUT
                while time.time() < deadline and self._running:
                    try:
                        self.api.wait_update(deadline=datetime.now().timestamp() + 0.5)
                    except Exception:
                        break

                    try:
                        tq_pos = self.api.get_position(symbol)
                        self.api.wait_update(deadline=datetime.now().timestamp() + 0.3)
                        actual_pos = getattr(tq_pos, "pos", 0) or 0
                        # 空头：pos <= -quantity 表示已达到目标
                        if actual_pos <= -self.quantity:
                            filled = True
                            # 估算成交价：用当前 quote 的 mark_price 作为参考
                            try:
                                q2 = self.api.get_quote(symbol)
                                avg_price = getattr(q2, "mark_price", bid_price) or bid_price
                            except Exception:
                                avg_price = bid_price
                            pos.entry_price = avg_price
                            log.info(f"开仓成交 (TargetPosTask): {symbol} 实际仓位={actual_pos} @ {avg_price:.2f}")
                            break
                    except Exception as e:
                        log.debug(f"查仓 {symbol} 异常: {e}")

            except Exception as e:
                log.warning(f"TargetPosTask 开仓异常 {symbol}: {e}，降级 insert_order")
                used_target = False

        if not filled and not used_target:
            # === 降级：insert_order ===
            # 依据：天勤官方 accounts-and-trading.md — direction/offset/limit_price
            log.info(f"开仓 (insert_order降级): {symbol} SELL OPEN {self.quantity}手 @ {bid_price:.2f}")
            order = self.api.insert_order(
                symbol=symbol,
                direction="SELL",
                offset="OPEN",
                limit_price=bid_price,
                volume=self.quantity,
            )

            if order is None:
                log.warning(f"开仓失败 {symbol}: insert_order 返回 None")
                self.pm.close_position(pos.position_id, reason=ExitReason.FORCED)
                self._stats["entries_rejected"] += 1
                self._cooldown_until.pop(symbol, None)
                return

            self._pending_orders[symbol] = {"order_id": order.order_id, "start": time.time()}

            deadline = time.time() + ORDER_TIMEOUT
            while time.time() < deadline and self._running:
                try:
                    self.api.wait_update(deadline=datetime.now().timestamp() + 0.5)
                except Exception:
                    break

                if order.is_error == True:
                    log.warning(f"开仓订单异常: {order.last_msg}")
                    break

                if order.is_dead == True or order.status in ("FINISHED", "FAILED", "CANCELED"):
                    records = order.trade_records
                    if records:
                        filled = True
                        prices = [float(r.get("price", bid_price)) for r in records.values()]
                        avg_price = sum(prices) / len(prices) if prices else bid_price
                        pos.entry_price = avg_price
                        log.info(f"开仓成交 (insert_order): {symbol} @ {avg_price:.2f}")
                    break

            if not filled:
                try:
                    self.api.cancel_order(order)
                except Exception:
                    pass

            self._pending_orders.pop(symbol, None)

        # 5. 结果处理
        if filled:
            self._stats["entries_filled"] += 1
            pos.state = PositionState.HOLDING
            self._cooldown_until.pop(symbol, None)
            log.info(f"✅ 开仓成功: {symbol} ID={pos.position_id} (mode={'TargetPosTask' if used_target else 'insert_order'})")

            # 飞书通知
            if self.notifier and getattr(self.notifier, 'webhook_url', None):
                fusion = candidate.get("_fusion")
                signal_info = fusion.summary if fusion else "信号驱动"
                msg = (
                    f"**开仓通知**\n"
                    f"合约: {symbol}\n"
                    f"方向: 卖出开仓\n"
                    f"价格: {pos.entry_price:.2f}\n"
                    f"数量: {self.quantity}手\n"
                    f"标的: {pos.entry_underlying_price:.2f}\n"
                    f"IV: {pos.entry_iv*100:.1f}% | Delta: {pos.entry_delta:.4f}\n"
                    f"DTE: {pos.entry_dte}天\n"
                    f"信号: {signal_info}"
                )
                self.notifier.send_trade_alert("开仓", msg, "info", cooldown_key=f"trade_open_{symbol}")

            if self.journal:
                self.journal.record_entry(pos)

        else:
            log.warning(f"开仓超时/失败: {symbol}")
            self.pm.close_position(pos.position_id, reason=ExitReason.FORCED)
            self._stats["entries_rejected"] += 1

    # ------------------------------------------------------------------
    # 持仓监控
    # ------------------------------------------------------------------
    def _check_positions(self):
        """检查所有活跃持仓，更新实时数据并检测离场信号"""
        active = self.pm.get_active_positions()
        if not active:
            return

        for pos in active:
            try:
                # 从实时引擎获取最新 Greeks
                greeks = self.engine.get_greeks(pos.symbol)
                quote = self.engine.get_quote(pos.symbol)

                market_data = {}
                if quote:
                    market_data["price"] = quote.get("last_price", pos.current_price)
                    market_data["underlying_price"] = 0
                    # 获取标的行情
                    und_quote = self.engine.get_quote(pos.underlying)
                    if und_quote:
                        market_data["underlying_price"] = und_quote.get("last_price", 0)

                if greeks:
                    market_data["iv"] = greeks.get("iv", pos.current_iv)
                    market_data["delta"] = greeks.get("delta", pos.current_delta)
                    market_data["theta"] = greeks.get("theta", pos.current_theta)

                # DTE 更新
                if quote:
                    expire_days = quote.get("expire_rest_days", pos.current_dte)
                    if expire_days is not None:
                        market_data["dte"] = int(expire_days)

                if not market_data:
                    continue

                # 更新持仓（内部自动检查离场信号）
                updated = self.pm.update_position(pos.position_id, market_data)
                if not updated:
                    continue

                # 如果触发了离场信号，执行平仓
                if updated.state in (PositionState.EXIT_SIGNAL,
                                     PositionState.EXIT_PENDING):
                    self._execute_exit(updated)

            except Exception as e:
                log.debug(f"持仓检查异常 {pos.symbol}: {e}")

    # ------------------------------------------------------------------
    # 平仓执行
    # ------------------------------------------------------------------
    def _execute_exit(self, pos):
        """执行平仓（目标仓位设为 0）

        依据：天勤官方规范
        - TargetPosTask 优先: set_target_volume(0) 自动平仓
        - insert_order 降级: BUY CLOSE 买入平仓
        """
        symbol = pos.symbol
        self._stats["exits_executed"] += 1

        reason = pos.exit_reason.value if pos.exit_reason else "手动"
        log.info(f"平仓: {symbol} 原因={reason}")

        # 获取最新 ask 价
        quote = self.engine.get_quote(symbol)
        exit_price = 0
        if quote:
            exit_price = quote.get("ask_price", 0) or quote.get("last_price", 0)

        if exit_price <= 0:
            exit_price = pos.current_price or pos.entry_price

        # 强制订阅合约
        try:
            _ = self.api.get_quote(symbol)
            self.api.wait_update(deadline=datetime.now().timestamp() + 2.0)
        except Exception as e:
            log.warning(f"订阅 {symbol} 失败: {e}")

        # 下单平仓：TargetPosTask 优先，insert_order 降级
        target = self._get_or_create_target(symbol)
        filled = False
        used_target = False
        filled_price = exit_price

        if target is not None:
            # === 官方推荐：TargetPosTask set_target_volume(0) ===
            # 依据：tqsdk-strategies — 平仓设目标为 0，自动处理 BUY CLOSE
            try:
                log.info(f"平仓 (TargetPosTask): {symbol} 目标仓位=0")
                target.set_target_volume(0)
                used_target = True

                deadline = time.time() + ORDER_TIMEOUT
                while time.time() < deadline and self._running:
                    try:
                        self.api.wait_update(deadline=datetime.now().timestamp() + 0.5)
                    except Exception:
                        break

                    try:
                        tq_pos = self.api.get_position(symbol)
                        self.api.wait_update(deadline=datetime.now().timestamp() + 0.3)
                        actual_pos = getattr(tq_pos, "pos", 0) or 0
                        if actual_pos == 0:
                            filled = True
                            try:
                                q2 = self.api.get_quote(symbol)
                                filled_price = getattr(q2, "mark_price", exit_price) or exit_price
                            except Exception:
                                filled_price = exit_price
                            log.info(f"平仓成交 (TargetPosTask): {symbol} 实际仓位=0 @ {filled_price:.2f}")
                            break
                    except Exception as e:
                        log.debug(f"查仓 {symbol} 异常: {e}")

            except Exception as e:
                log.warning(f"TargetPosTask 平仓异常 {symbol}: {e}，降级 insert_order")
                used_target = False

        if not filled and not used_target:
            # === 降级：insert_order BUY CLOSE ===
            # 依据：天勤官方 accounts-and-trading.md — direction="BUY", offset="CLOSE"
            try:
                log.info(f"平仓 (insert_order降级): {symbol} BUY CLOSE @ {exit_price:.2f}")
                order = self.api.insert_order(
                    symbol=symbol,
                    direction="BUY",
                    offset="CLOSE",
                    limit_price=exit_price * (1 + MAX_SLIPPAGE),
                    volume=pos.quantity,
                )

                if order is None:
                    log.warning(f"平仓失败 {symbol}: insert_order 返回 None")
                    self.pm.close_position(pos.position_id, exit_price=exit_price, reason=ExitReason.FORCED)
                    return

                deadline = time.time() + ORDER_TIMEOUT
                while time.time() < deadline and self._running:
                    try:
                        self.api.wait_update(deadline=datetime.now().timestamp() + 0.5)
                    except Exception:
                        break

                    if order.is_error == True:
                        log.warning(f"平仓订单异常: {order.last_msg}")
                        break

                    if order.is_dead == True or order.status in ("FINISHED", "FAILED", "CANCELED"):
                        records = order.trade_records
                        if records:
                            prices = [float(r.get("price", exit_price)) for r in records.values()]
                            filled_price = sum(prices) / len(prices) if prices else exit_price
                            filled = True
                        break

            except Exception as e:
                log.warning(f"平仓 insert_order 异常 {symbol}: {e}")
                self._stats["errors"] += 1

        if filled or used_target:
            # TargetPosTask 可能已平仓，但超时未检测到；insert_order 成交
            self.pm.close_position(pos.position_id, exit_price=filled_price, reason=pos.exit_reason)

            pnl = pos.realized_pnl
            log.info(f"✅ 平仓完成: {symbol} @ {filled_price:.2f} 盈亏={pnl:+.2f} (mode={'TargetPosTask' if used_target else 'insert_order'})")

            # 飞书通知
            if self.notifier and getattr(self.notifier, 'webhook_url', None):
                msg = (
                    f"**平仓通知**\n"
                    f"合约: {symbol}\n"
                    f"方向: 买入平仓\n"
                    f"价格: {filled_price:.2f}\n"
                    f"开仓价: {pos.entry_price:.2f}\n"
                    f"盈亏: **{pnl:+.2f}** ({pos.pnl_pct*100:+.1f}%)\n"
                    f"原因: {reason}\n"
                    f"持仓: {pos.holding_days}天"
                )
                self.notifier.send_trade_alert("平仓", msg, "info" if pnl >= 0 else "warning", cooldown_key=f"trade_close_{symbol}")

            if self.journal:
                self.journal.record_exit(pos)

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------
    def get_status(self) -> dict:
        """获取执行引擎状态摘要"""
        with self._candidates_lock:
            n_candidates = len(self._candidates_cache)

        active = self.pm.get_active_positions()
        return {
            "running": self.is_running,
            "candidates_pending": n_candidates,
            "active_positions": len(active),
            "stats": dict(self._stats),
            "positions": [
                {
                    "symbol": p.symbol,
                    "direction": p.direction,
                    "entry_price": p.entry_price,
                    "pnl_pct": p.pnl_pct,
                    "state": p.state.value,
                    "dte": p.current_dte,
                    "delta": p.current_delta,
                }
                for p in active
            ],
        }


# ======================================================================
# 自检 & CLI
# ======================================================================
if __name__ == "__main__":
    print("=" * 60)
    print("交易执行引擎自检")
    print("=" * 60)
    print("请通过 main.py 启动完整系统")
    print()
    print("运行方式:")
    print("  python main.py live")
    print("=" * 60)