"""
期权卖方交易生命周期管理（资深框架级）
===================================
完整闭环：开仓 → 持仓监控 → 平仓 → 空仓等待 → 开仓

状态机设计：
  IDLE（空仓等待）→ 信号触发 → ENTRY（开仓中）
  → HOLDING（持仓监控）→ 条件触发 → EXIT（平仓中）
  → IDLE（空仓等待）

核心原则：
  - 信号驱动进场，规则驱动持仓，条件驱动离场
  - 每笔交易独立追踪，支持多品种并发持仓
  - 实时 Greeks 监控 + 风险阈值预警
  - 止损分为：价格止损、逻辑止损、时间止损
  - 止盈分为：目标价止盈、Theta 衰减止盈、IV 回落止盈

依据：天勤官方文档 + 资深期权卖方交易经验
"""

import os
import json
import math
import time
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, field
from enum import Enum

from dotenv import load_dotenv

log = logging.getLogger("Lifecycle")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False

load_dotenv()


# ----------------------------------------------------------------------
# 状态枚举
# ----------------------------------------------------------------------
class PositionState(Enum):
    """持仓生命周期状态"""
    IDLE = "IDLE"                    # 空仓等待
    SIGNAL_TRIGGERED = "SIGNAL_TRIGGERED"  # 进场信号触发
    ENTRY_PENDING = "ENTRY_PENDING"  # 等待开仓
    ENTRY_FILLED = "ENTRY_FILLED"    # 已开仓
    HOLDING = "HOLDING"              # 持仓监控中
    EXIT_SIGNAL = "EXIT_SIGNAL"      # 离场信号触发
    EXIT_PENDING = "EXIT_PENDING"    # 等待平仓
    EXIT_FILLED = "EXIT_FILLED"      # 已平仓
    STOPPED_OUT = "STOPPED_OUT"      # 止损出场
    ERROR = "ERROR"                  # 异常状态


class ExitReason(Enum):
    """离场原因"""
    PROFIT_TARGET = "PROFIT_TARGET"        # 止盈
    STOP_LOSS = "STOP_LOSS"                # 价格止损
    LOGIC_STOP = "LOGIC_STOP"              # 逻辑止损（IV回落/基本面变化）
    TIME_STOP = "TIME_STOP"                # 时间止损（DTE过短）
    IV_COLLAPSE = "IV_COLLAPSE"            # IV 暴跌
    DELTA_BREACH = "DELTA_BREACH"          # Delta 超限
    MARGIN_WARNING = "MARGIN_WARNING"      # 保证金预警
    MANUAL = "MANUAL"                      # 手动平仓
    FORCED = "FORCED"                      # 强制平仓（风控）


# ----------------------------------------------------------------------
# 持仓追踪数据类
# ----------------------------------------------------------------------
@dataclass
class Position:
    """单笔持仓的完整追踪"""
    # 基本信息
    position_id: str = ""                    # 唯一ID
    symbol: str = ""                         # 期权合约代码
    underlying: str = ""                     # 标的合约
    option_class: str = ""                   # CALL/PUT
    direction: str = "SELL"                  # SELL/BUY
    entry_time: str = ""                     # 开仓时间
    entry_price: float = 0.0                 # 开仓价
    quantity: int = 1                        # 持仓量

    # 开仓时快照
    entry_underlying_price: float = 0.0      # 开仓时标的价格
    entry_strike: float = 0.0                # 行权价
    entry_iv: float = 0.0                    # 开仓时 IV
    entry_iv_pct: float = 0.0                # 开仓时 IV 分位
    entry_delta: float = 0.0                 # 开仓时 Delta
    entry_theta: float = 0.0                 # 开仓时 Theta
    entry_dte: int = 0                       # 开仓时 DTE
    entry_margin: float = 0.0                # 开仓时保证金

    # 风控参数
    stop_loss_price: float = 0.0             # 价格止损线（权利金的 N 倍）
    profit_target_pct: float = 0.50          # 止盈目标（权利金的 50%）
    max_dte: int = 3                         # 最小持有 DTE（到期前 3 天平仓）
    max_delta: float = 0.40                  # Delta 超限阈值
    iv_collapse_pct: float = -0.20           # IV 暴跌 20% 触发逻辑止损

    # 实时监控数据
    current_price: float = 0.0               # 当前价格
    current_underlying_price: float = 0.0    # 当前标的价格
    current_iv: float = 0.0                  # 当前 IV
    current_delta: float = 0.0               # 当前 Delta
    current_theta: float = 0.0               # 当前 Theta
    current_dte: int = 0                     # 当前 DTE
    unrealized_pnl: float = 0.0              # 浮动盈亏
    pnl_pct: float = 0.0                     # 盈亏百分比

    # 状态
    state: PositionState = PositionState.IDLE
    exit_reason: Optional[ExitReason] = None
    exit_time: str = ""
    exit_price: float = 0.0
    realized_pnl: float = 0.0

    # 日志
    event_log: List[Dict] = field(default_factory=list)
    alerts: List[str] = field(default_factory=list)

    def log_event(self, event: str, level: str = "INFO"):
        """记录事件"""
        entry = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "event": event,
            "level": level,
        }
        self.event_log.append(entry)
        if level == "WARNING":
            self.alerts.append(event)

    @property
    def holding_days(self) -> int:
        """持仓天数"""
        if not self.entry_time:
            return 0
        try:
            entry_dt = datetime.strptime(self.entry_time, "%Y-%m-%d %H:%M:%S")
            return (datetime.now() - entry_dt).days
        except ValueError:
            return 0

    @property
    def theta_decay_pnl(self) -> float:
        """Theta 衰减带来的理论收益"""
        if self.entry_dte <= 0 or self.current_dte <= 0:
            return 0
        days_passed = self.entry_dte - self.current_dte
        if days_passed <= 0:
            return 0
        # 理论收益 = 日均 Theta × 天数（近似）
        avg_theta = abs(self.entry_theta + self.current_theta) / 2
        return avg_theta * days_passed

    def to_dict(self) -> Dict:
        """序列化"""
        return {
            "position_id": self.position_id,
            "symbol": self.symbol,
            "underlying": self.underlying,
            "option_class": self.option_class,
            "direction": self.direction,
            "entry_time": self.entry_time,
            "entry_price": self.entry_price,
            "quantity": self.quantity,
            "entry_underlying_price": self.entry_underlying_price,
            "entry_strike": self.entry_strike,
            "entry_iv": self.entry_iv,
            "entry_iv_pct": self.entry_iv_pct,
            "entry_delta": self.entry_delta,
            "entry_theta": self.entry_theta,
            "entry_dte": self.entry_dte,
            "state": self.state.value,
            "unrealized_pnl": self.unrealized_pnl,
            "pnl_pct": self.pnl_pct,
            "realized_pnl": self.realized_pnl,
            "exit_reason": self.exit_reason.value if self.exit_reason else None,
            "holding_days": self.holding_days,
            "alerts": self.alerts[-5:] if self.alerts else [],
        }


# ----------------------------------------------------------------------
# 风控参数配置
# ----------------------------------------------------------------------
class RiskConfig:
    """风控参数（可通过 .env 覆盖）"""
    # 止损
    STOP_LOSS_MULTIPLE = 2.0             # 价格止损 = 权利金 × N
    PROFIT_TARGET_PCT = 0.50             # 止盈目标 = 权利金的 50%
    MAX_DELTA = 0.40                     # Delta 绝对值超限
    IV_COLLAPSE_PCT = -0.20              # IV 从开仓时下跌 20% → 逻辑止损
    MIN_DTE = 3                          # 最小持有 DTE
    MAX_POSITIONS = 10                   # 最大并发持仓（放宽到10个品种）
    MAX_MARGIN_USAGE = 0.60              # 最大保证金占用率
    MAX_SINGLE_POSITION_PCT = 0.15       # 单品种最大保证金占比

    # 动态止盈（Theta 衰减）
    THETA_PROFIT_DAYS = 5               # 持有 N 天后开始动态止盈
    THETA_PROFIT_THRESHOLD = 0.30       # Theta 衰减 > 30% 权利金 → 止盈


RISK = RiskConfig()


# ----------------------------------------------------------------------
# 持仓管理器
# ----------------------------------------------------------------------
class PositionManager:
    """持仓生命周期管理器

    管理所有持仓的状态转换、风控检查、离场信号检测。

    真值源：api.get_position(symbol) — 天勤官方持仓引用
      - pos_long  > 0 → 多头持仓（期货）
      - pos_short > 0 → 空头持仓（期货）
      - pos       != 0 → 净持仓量（期货）
    """

    def __init__(self, storage_path: str = "positions.json", api=None):
        self.positions: Dict[str, Position] = {}
        self.storage_path = storage_path
        self.api = api  # 天勤 TqApi 引用（运行时注入，用于真值校验）
        self._load()

    def set_api(self, api):
        """运行时注入 TqApi 引用，用于从天勤端同步持仓真值"""
        self.api = api
        log.info("PositionManager 已注入 TqApi，支持天勤持仓真值校验")

    def _load(self):
        """从持久化存储加载持仓"""
        if os.path.exists(self.storage_path):
            try:
                with open(self.storage_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for pid, pdata in data.items():
                    pos = Position(**{k: v for k, v in pdata.items() if k in Position.__dataclass_fields__})
                    pos.state = PositionState(pdata.get("state", "IDLE"))
                    self.positions[pid] = pos
                log.info(f"已加载 {len(self.positions)} 个持仓")
            except Exception as e:
                log.warning(f"加载持仓失败: {e}")

    def _save(self):
        """持久化持仓"""
        try:
            data = {pid: pos.to_dict() for pid, pos in self.positions.items()}
            with open(self.storage_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log.warning(f"保存持仓失败: {e}")

    # ------------------------------------------------------------------
    # 天勤真值校验（依据：accounts-and-trading.md → api.get_position）
    # ------------------------------------------------------------------
    def is_in_tqsdk(self, symbol: str) -> bool:
        """检查某合约在天勤端是否仍有真实持仓

        依据：天勤官方 accounts-and-trading.md
          - position.pos != 0 → 有净持仓
          - position.pos_long > 0 → 多头
          - position.pos_short > 0 → 空头
        """
        if not self.api:
            return True  # 无 api 引用时信任本地记录

        try:
            tq_pos = self.api.get_position(symbol)
            if tq_pos is None:
                return False
            pos_net = getattr(tq_pos, "pos", 0) or 0
            pos_long = getattr(tq_pos, "pos_long", 0) or 0
            pos_short = getattr(tq_pos, "pos_short", 0) or 0
            return (pos_net != 0) or (pos_long != 0) or (pos_short != 0)
        except Exception as e:
            log.warning(f"天勤持仓查询失败 {symbol}: {e}")
            return True  # 查询失败时信任本地记录

    def get_tqsdk_pos(self, symbol: str) -> Optional[object]:
        """获取天勤端 Position 对象（live reference）

        依据：天勤官方 accounts-and-trading.md
          - 返回的是 live reference，不是快照，随 wait_update() 自动刷新
        """
        if not self.api:
            return None
        try:
            return self.api.get_position(symbol)
        except Exception as e:
            log.warning(f"获取天勤 Position 失败 {symbol}: {e}")
            return None

    def sync_from_tqsdk(self) -> Dict:
        """从天勤端同步真实持仓 → 修复本地 json 的偏差

        依据：天勤官方 accounts-and-trading.md + 经验库 641997/1045225
          - api.get_position() 是唯一真值源
          - 不能在主线程调用 executor 后台线程的 wait_update()
            （wait_update 唯一调用点集中在天勤主循环线程）
          - executor 后台循环已持续 wait_update，Position 数据已是最新

        修复（2026-08-07）：加入天勤端全持仓反向扫描
          - 之前只做了"本地→天勤"单向检查，漏掉了天勤端新增持仓
          - 现在会扫描所有已订阅品种的期权链，发现未监控持仓

        Returns:
            同步结果统计 {"local_only": [], "tqsdk_only": [], "synced": []}
        """
        result = {"local_only": [], "tqsdk_only": [], "synced": []}

        if not self.api:
            log.warning("未注入 TqApi，跳过天勤持仓同步")
            return result

        # 注意：不调用 wait_update() — executor 后台循环已持续更新
        # 依据：经验库 1045225 → wait_update 唯一调用点集中在天勤主循环线程

        # 1. 遍历本地活跃持仓，检查天勤端是否仍存在
        for pid, pos in list(self.positions.items()):
            if pos.state not in (PositionState.HOLDING, PositionState.ENTRY_FILLED,
                                 PositionState.EXIT_SIGNAL):
                continue

            tq_pos = self.get_tqsdk_pos(pos.symbol)
            if tq_pos is None:
                result["local_only"].append(pos.symbol)
                log.warning(f"[同步修复] 本地有但天勤无持仓: {pos.symbol} → 标记为 EXIT_FILLED")
                pos.state = PositionState.EXIT_FILLED
                pos.exit_reason = ExitReason.FORCED
                pos.log_event(f"同步修复：天勤端无持仓，本地标记已平仓", "WARNING")
                continue

            pos_long = getattr(tq_pos, "pos_long", 0) or 0
            pos_short = getattr(tq_pos, "pos_short", 0) or 0
            tq_has_pos = (pos_long != 0) or (pos_short != 0)

            if not tq_has_pos:
                result["local_only"].append(pos.symbol)
                log.warning(f"[同步修复] 天勤端 {pos.symbol} pos=0 → 标记本地已平仓")
                pos.state = PositionState.EXIT_FILLED
                pos.exit_reason = ExitReason.FORCED
                pos.log_event(f"同步修复：天勤端 pos=0，本地标记已平仓", "WARNING")
            else:
                result["synced"].append(pos.symbol)

        # 2. 反向扫描：从天勤端发现本地未监控的持仓
        #    扫描所有已发现的期权合约（通过 discover_main_futures 逻辑）
        try:
            from short_option_scanner import discover_main_futures, MAX_OPTIONS_PER_UNDERLYING
            _futures, _und_opts = discover_main_futures(self.api)
            all_opt_symbols = []
            for _und, _opts in _und_opts.items():
                all_opt_symbols.extend(_opts[:MAX_OPTIONS_PER_UNDERLYING])

            local_symbols = set(self.positions.keys())
            scanned = 0
            for sym in all_opt_symbols:
                scanned += 1
                try:
                    tq_pos = self.api.get_position(sym)
                    tq_net = (getattr(tq_pos, "pos_long", 0) or 0) + (getattr(tq_pos, "pos_short", 0) or 0)
                    if tq_net == 0:
                        continue

                    # 有持仓！检查本地是否存在
                    _local_key = None
                    for pid, pos in self.positions.items():
                        if pos.symbol == sym:
                            _local_key = pid
                            break

                    if _local_key is None:
                        result["tqsdk_only"].append(sym)
                        pos_long = getattr(tq_pos, "pos_long", 0) or 0
                        pos_short = getattr(tq_pos, "pos_short", 0) or 0
                        q = self.api.get_quote(sym)
                        log.warning(
                            f"[反扫发现] 天勤有但本地无: {sym} "
                            f"L={pos_long} S={pos_short} margin={getattr(tq_pos, 'margin', 0):.0f} "
                            f"underlying={getattr(q, 'underlying_symbol', '?')} "
                            f"last={getattr(q, 'last_price', 0):.1f} OI={getattr(q, 'open_interest', 0)}"
                        )
                except Exception:
                    pass

            if result["tqsdk_only"]:
                log.warning(f"[反扫发现] 天勤端有 {len(result['tqsdk_only'])} 个未监控持仓: {result['tqsdk_only']}")
                # 注意：不自动创建 Position 对象（缺少开仓价格等关键信息）
                # 这些持仓需要手动处理，或由策略下次 create_position 时纳入管理
            log.info(f"反向扫描完成: 扫描 {scanned} 个期权合约, 发现 {len(result['tqsdk_only'])} 个未监控持仓")
        except Exception as e:
            log.warning(f"反向扫描失败（不影响核心功能）: {e}")

        self._save()

        total = len(result["local_only"]) + len(result["tqsdk_only"]) + len(result["synced"])
        log.info(f"天勤持仓同步完成: 本地有={len(result['synced'])}, "
                 f"本地多余={len(result['local_only'])}, "
                 f"天勤多余={len(result['tqsdk_only'])}")

        return result

    def create_position(self, candidate: Dict, quantity: int = 1) -> Optional[Position]:
        """从候选信号创建持仓

        Args:
            candidate: 扫描器输出的候选 dict（含信号融合结果）
            quantity: 开仓数量

        Returns:
            Position 或 None（风控拒绝）
        """
        # 风控1：最大持仓数
        active_count = sum(1 for p in self.positions.values()
                          if p.state in (PositionState.HOLDING, PositionState.ENTRY_FILLED))
        if active_count >= RISK.MAX_POSITIONS:
            log.warning(f"风控拒绝：已达最大持仓数 {RISK.MAX_POSITIONS}")
            return None

        # 风控2：单品种保证金占比
        candidate_margin = candidate.get("margin_used", 0) * quantity
        # 简化：拒绝保证金过大的单品种
        if candidate_margin > 0:
            # 这里需要知道总权益，简化处理
            pass

        pos_id = f"{candidate['symbol']}_{datetime.now().strftime('%Y%m%d%H%M%S')}"
        pos = Position(
            position_id=pos_id,
            symbol=candidate["symbol"],
            underlying=candidate.get("underlying", ""),
            option_class=candidate.get("option_class", ""),
            direction="SELL",
            entry_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            entry_price=candidate.get("effective_price", candidate.get("bid_price", 0)),
            quantity=quantity,
            entry_underlying_price=candidate.get("underlying_price", 0),
            entry_strike=candidate.get("strike", 0),
            entry_iv=candidate.get("iv", 0),
            entry_iv_pct=candidate.get("iv_percentile", 0),
            entry_delta=candidate.get("delta", 0),
            entry_theta=candidate.get("theta", 0),
            entry_dte=candidate.get("expire_days", 0),
            entry_margin=candidate_margin,
            state=PositionState.ENTRY_FILLED,
        )

        # 设置止损线
        entry_price = pos.entry_price
        pos.stop_loss_price = entry_price * RISK.STOP_LOSS_MULTIPLE

        pos.log_event(f"开仓 {pos.symbol} @ {entry_price:.2f} × {quantity}，"
                      f"标的={pos.entry_underlying_price:.2f}，"
                      f"IV={pos.entry_iv*100:.1f}%，IV分位={pos.entry_iv_pct:.1f}%，"
                      f"DTE={pos.entry_dte}，Delta={pos.entry_delta:.4f}")

        self.positions[pos_id] = pos
        self._save()
        log.info(f"新持仓: {pos.symbol} ID={pos_id}")
        return pos

    def update_position(self, pos_id: str, market_data: Dict) -> Optional[Position]:
        """更新持仓的实时数据 + 风控检查

        Args:
            pos_id: 持仓ID
            market_data: 实时行情数据 {"price": ..., "underlying_price": ..., "iv": ..., ...}

        Returns:
            更新后的 Position
        """
        pos = self.positions.get(pos_id)
        if not pos:
            return None
        if pos.state not in (PositionState.HOLDING, PositionState.ENTRY_FILLED):
            return pos

        # 更新实时数据
        pos.current_price = market_data.get("price", pos.current_price)
        pos.current_underlying_price = market_data.get("underlying_price", pos.current_underlying_price)
        pos.current_iv = market_data.get("iv", pos.current_iv)
        pos.current_delta = market_data.get("delta", pos.current_delta)
        pos.current_theta = market_data.get("theta", pos.current_theta)
        pos.current_dte = market_data.get("dte", pos.current_dte)

        # 浮动盈亏
        if pos.entry_price > 0:
            pos.unrealized_pnl = (pos.entry_price - pos.current_price) * pos.quantity
            pos.pnl_pct = pos.unrealized_pnl / (pos.entry_price * pos.quantity)

        pos.state = PositionState.HOLDING

        # 风控检查
        self._check_exit_signals(pos)

        self._save()
        return pos

    def _check_exit_signals(self, pos: Position):
        """检查离场信号（触发后自动标记）"""
        if pos.entry_price <= 0:
            return

        # 1. 止盈检查
        if pos.pnl_pct >= RISK.PROFIT_TARGET_PCT:
            pos.state = PositionState.EXIT_SIGNAL
            pos.exit_reason = ExitReason.PROFIT_TARGET
            pos.log_event(f"止盈触发: 盈利{pos.pnl_pct*100:.1f}% >= {RISK.PROFIT_TARGET_PCT*100:.0f}%", "WARNING")
            return

        # 2. 价格止损
        if pos.current_price >= pos.stop_loss_price:
            pos.state = PositionState.EXIT_SIGNAL
            pos.exit_reason = ExitReason.STOP_LOSS
            pos.log_event(f"止损触发: 价格{pos.current_price:.2f} >= 止损线{pos.stop_loss_price:.2f}", "WARNING")
            return

        # 3. Delta 超限
        if abs(pos.current_delta) > RISK.MAX_DELTA and pos.current_delta != 0:
            pos.state = PositionState.EXIT_SIGNAL
            pos.exit_reason = ExitReason.DELTA_BREACH
            pos.log_event(f"Delta超限: |Delta|={abs(pos.current_delta):.4f} > {RISK.MAX_DELTA}", "WARNING")
            return

        # 4. IV 暴跌（逻辑止损）
        if pos.entry_iv > 0 and pos.current_iv > 0:
            iv_change = (pos.current_iv - pos.entry_iv) / pos.entry_iv
            if iv_change <= RISK.IV_COLLAPSE_PCT:
                pos.state = PositionState.EXIT_SIGNAL
                pos.exit_reason = ExitReason.IV_COLLAPSE
                pos.log_event(f"IV暴跌: {iv_change*100:.1f}% (开仓{pos.entry_iv*100:.1f}%→当前{pos.current_iv*100:.1f}%)", "WARNING")
                return

        # 5. 时间止损（DTE过短）
        if pos.current_dte > 0 and pos.current_dte <= RISK.MIN_DTE:
            pos.state = PositionState.EXIT_SIGNAL
            pos.exit_reason = ExitReason.TIME_STOP
            pos.log_event(f"时间止损: DTE={pos.current_dte} <= {RISK.MIN_DTE}", "WARNING")
            return

        # 6. Theta 动态止盈（持有 N 天后，Theta 衰减超过阈值）
        if pos.holding_days >= RISK.THETA_PROFIT_DAYS:
            theta_profit = pos.theta_decay_pnl
            if pos.entry_price > 0 and theta_profit / pos.entry_price >= RISK.THETA_PROFIT_THRESHOLD:
                pos.state = PositionState.EXIT_SIGNAL
                pos.exit_reason = ExitReason.PROFIT_TARGET
                pos.log_event(f"Theta衰减止盈: 理论收益{theta_profit:.2f} >= 权利金{pos.entry_price:.2f}×{RISK.THETA_PROFIT_THRESHOLD*100:.0f}%", "WARNING")
                return

    def close_position(self, pos_id: str, exit_price: float = 0, reason: Optional[ExitReason] = None) -> Optional[Position]:
        """平仓

        Args:
            pos_id: 持仓ID
            exit_price: 平仓价（0 表示使用当前价）
            reason: 平仓原因

        Returns:
            已平仓的 Position
        """
        pos = self.positions.get(pos_id)
        if not pos:
            return None

        pos.exit_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        pos.exit_price = exit_price if exit_price > 0 else pos.current_price
        pos.exit_reason = reason or pos.exit_reason
        pos.state = PositionState.EXIT_FILLED

        if pos.exit_price > 0 and pos.entry_price > 0:
            pos.realized_pnl = (pos.entry_price - pos.exit_price) * pos.quantity

        pos.log_event(f"平仓 @ {pos.exit_price:.2f}，"
                      f"实盈={pos.realized_pnl:.2f}，"
                      f"原因={pos.exit_reason.value if pos.exit_reason else 'N/A'}")

        log.info(f"平仓: {pos.symbol} 实盈={pos.realized_pnl:.2f} 原因={pos.exit_reason.value if pos.exit_reason else 'N/A'}")
        self._save()
        return pos

    def get_active_positions(self) -> List[Position]:
        """获取活跃持仓

        依据：天勤官方 accounts-and-trading.md + 经验库 641997

        策略：
          - 启动时 sync_from_tqsdk() 已将本地与天勤端对齐
          - 运行期间信任本地记录，不再逐次调用 get_position()
          - 原因：订单下单后天勤端 pos 可能延迟刷新，激进清理导致无限循环
          - 天勤真值仅在以下场景使用：启动同步 + 开仓前双保险 + 启动 sync
        """
        active_states = (PositionState.HOLDING, PositionState.ENTRY_FILLED, PositionState.EXIT_SIGNAL)
        return [p for p in self.positions.values() if p.state in active_states]

    def get_alerts(self) -> List[Dict]:
        """获取所有持仓的告警"""
        alerts = []
        for pos in self.get_active_positions():
            if pos.alerts:
                alerts.append({
                    "position_id": pos.position_id,
                    "symbol": pos.symbol,
                    "alerts": pos.alerts[-3:],
                })
        return alerts

    def get_summary(self) -> Dict:
        """获取持仓摘要"""
        active = self.get_active_positions()
        total_pnl = sum(p.realized_pnl for p in self.positions.values())
        unrealized = sum(p.unrealized_pnl for p in active)

        return {
            "total_positions": len(self.positions),
            "active_positions": len(active),
            "exit_signal_count": sum(1 for p in active if p.state == PositionState.EXIT_SIGNAL),
            "total_realized_pnl": total_pnl,
            "total_unrealized_pnl": unrealized,
            "alerts": self.get_alerts(),
            "positions": [p.to_dict() for p in active],
        }


# ----------------------------------------------------------------------
# 交易日志
# ----------------------------------------------------------------------
class TradingJournal:
    """交易日志记录器"""

    def __init__(self, journal_path: str = "trading_journal.jsonl"):
        self.journal_path = journal_path

    def record(self, event: str, data: Dict = None):
        """记录交易事件"""
        entry = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "event": event,
            "data": data or {},
        }
        try:
            with open(self.journal_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            log.warning(f"写交易日志失败: {e}")

    def read_recent(self, n: int = 20) -> List[Dict]:
        """读取最近 N 条日志"""
        if not os.path.exists(self.journal_path):
            return []
        try:
            with open(self.journal_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            return [json.loads(line) for line in lines[-n:]]
        except Exception:
            return []

    def record_entry(self, pos) -> None:
        """记录开仓事件"""
        self.record("ENTRY", {
            "position_id": pos.position_id,
            "symbol": pos.symbol,
            "direction": pos.direction,
            "entry_price": pos.entry_price,
            "quantity": pos.quantity,
            "entry_underlying_price": pos.entry_underlying_price,
            "entry_iv": pos.entry_iv,
            "entry_delta": pos.entry_delta,
            "entry_theta": pos.entry_theta,
            "entry_dte": pos.entry_dte,
            "entry_margin": pos.entry_margin,
        })

    def record_exit(self, pos) -> None:
        """记录平仓事件"""
        self.record("EXIT", {
            "position_id": pos.position_id,
            "symbol": pos.symbol,
            "direction": pos.direction,
            "entry_price": pos.entry_price,
            "exit_price": pos.exit_price,
            "quantity": pos.quantity,
            "realized_pnl": pos.realized_pnl,
            "pnl_pct": pos.pnl_pct,
            "exit_reason": pos.exit_reason.value if pos.exit_reason else None,
            "holding_days": pos.holding_days,
            "entry_iv": pos.entry_iv,
            "entry_delta": pos.entry_delta,
            "entry_dte": pos.entry_dte,
        })


# ----------------------------------------------------------------------
# 自检
# ----------------------------------------------------------------------
if __name__ == "__main__":
    log.info("=" * 60)
    log.info("交易生命周期模块自检")
    log.info("=" * 60)

    # 测试持仓管理器
    pm = PositionManager(storage_path="test_positions.json")

    # 模拟开仓
    test_candidate = {
        "symbol": "SHFE.fu2609C4200",
        "underlying": "SHFE.fu2609",
        "option_class": "CALL",
        "strike": 4200.0,
        "underlying_price": 3625.0,
        "effective_price": 27.50,
        "bid_price": 27.50,
        "iv": 0.6581,
        "iv_percentile": 79.7,
        "delta": 0.1658,
        "theta": -1.13,
        "expire_days": 18,
        "margin_used": 6300.0,
        "win_rate": 0.1369,
        "annualized_return": 0.8851,
    }

    pos = pm.create_position(test_candidate, quantity=1)
    if pos:
        log.info(f"开仓成功: {pos.symbol} ID={pos.position_id}")
        log.info(f"  止损线: {pos.stop_loss_price:.2f}")

        # 模拟持仓更新
        market1 = {
            "price": 18.0,
            "underlying_price": 3580.0,
            "iv": 0.60,
            "delta": 0.12,
            "theta": -0.80,
            "dte": 15,
        }
        pm.update_position(pos.position_id, market1)
        log.info(f"更新后: 浮动盈亏={pos.unrealized_pnl:.2f} ({pos.pnl_pct*100:.1f}%)")

        # 模拟止盈触发
        market2 = {
            "price": 13.0,
            "underlying_price": 3550.0,
            "iv": 0.55,
            "delta": 0.08,
            "theta": -0.40,
            "dte": 10,
        }
        pm.update_position(pos.position_id, market2)
        log.info(f"更新后状态: {pos.state.value}")
        if pos.state == PositionState.EXIT_SIGNAL:
            log.info(f"  离场原因: {pos.exit_reason.value if pos.exit_reason else 'N/A'}")

            # 执行平仓
            pm.close_position(pos.position_id, exit_price=13.0)

    # 摘要
    summary = pm.get_summary()
    log.info(f"\n持仓摘要: {summary}")

    # 清理
    if os.path.exists("test_positions.json"):
        os.remove("test_positions.json")

    log.info("\n" + "=" * 60)
    log.info("自检完成")