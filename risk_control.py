"""
多维风控矩阵 — Advanced Risk Control
===================================
功能：
1. Greeks 多维风控（Delta/Gamma/Theta/Vega 聚合阈值检查）
2. 相关性集中度控制（同品种/同板块/同方向超限）
3. 情景分析压力测试（标的波动 ±10%、IV 变化 ±20%）
4. 回撤控制（日/周/总回撤 + 动态止损线）
5. 保证金利用率监控（全局 + 单品种）
6. P&L 压力测试（极端行情下组合损失）
7. 冲突检查（不同维度止损不可有触发重叠）
8. 风险预算动态分配（基于账户权益的凯利准则变体）

依赖：
  - lifecycle.py: PositionManager, PositionState, ExitReason, RISK
  - realtime_data.py: 实时 Greeks 数据源
  - feishu_notify.py: 风险告警推送

依据：资深期权卖方风控框架
  - Taleb 杠铃策略：大部分仓位低风险，小部分对冲尾部风险
  - 凯利准则变体：基于胜率和盈亏比的动态仓位
  - 情景分析：标的波动 + IV 变化的组合压力测试
"""

import os
import json
import math
import time
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple, Any
from dataclasses import dataclass, field
from enum import Enum
from collections import defaultdict

from dotenv import load_dotenv

load_dotenv()

# 延迟导入，避免循环依赖
def _get_risk():
    """延迟获取 RISK 配置，避免循环导入"""
    from lifecycle import RISK
    return RISK

log = logging.getLogger("RiskControl")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False


# ======================================================================
# 扩展风控参数
# ======================================================================
class RiskLevel(Enum):
    """风险等级"""
    INFO = "INFO"                # 提示信息
    WARNING = "WARNING"          # 预警
    CRITICAL = "CRITICAL"        # 严重
    EMERGENCY = "EMERGENCY"      # 紧急（需立即处理）


@dataclass
class RiskAlert:
    """风险告警"""
    level: RiskLevel
    category: str                # 风控类别（GREEKS/CONCENTRATION/SCENARIO/DRAWDOWN/MARGIN/etc）
    message: str
    timestamp: str = ""
    position_id: str = ""
    symbol: str = ""
    current_value: float = 0.0
    threshold: float = 0.0
    suggestion: str = ""

    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def to_dict(self) -> Dict:
        return {
            "level": self.level.value,
            "category": self.category,
            "message": self.message,
            "timestamp": self.timestamp,
            "position_id": self.position_id,
            "symbol": self.symbol,
            "current_value": self.current_value,
            "threshold": self.threshold,
            "suggestion": self.suggestion,
        }

    def to_feishu_markdown(self) -> str:
        level_icon = {"INFO": "ℹ️", "WARNING": "⚠️", "CRITICAL": "🔴", "EMERGENCY": "🚨"}
        icon = level_icon.get(self.level.value, "ℹ️")
        return (
            f"{icon} **{self.category}** ({self.level.value})\n"
            f"{self.message}\n"
            f"{'  └─ 建议: ' + self.suggestion if self.suggestion else ''}"
        )


@dataclass
class ShockScenario:
    """情景分析场景定义"""
    name: str                                    # 场景名称
    underlying_shock: float                      # 标的波动比例（如 -0.10 = 跌10%）
    iv_shock: float                              # IV 变化比例（如 0.20 = IV 升20%）
    probability: float = 0.05                    # 发生概率（默认5%尾部事件）
    description: str = ""                        # 场景描述


@dataclass
class ConflictWarning:
    """风控规则冲突警告"""
    rule_a: str                                  # 规则A名称
    rule_b: str                                  # 规则B名称
    description: str                             # 冲突描述
    severity: RiskLevel = RiskLevel.WARNING
    suggestion: str = ""


# ======================================================================
# 默认情景场景
# ======================================================================
DEFAULT_SCENARIOS = [
    ShockScenario(name="温和上涨",   underlying_shock=0.05,  iv_shock=-0.10, probability=0.20, description="标的温和上涨5%，IV回落10%"),
    ShockScenario(name="温和下跌",   underlying_shock=-0.05, iv_shock=0.10,  probability=0.20, description="标的温和下跌5%，IV上升10%"),
    ShockScenario(name="大涨",      underlying_shock=0.10,  iv_shock=-0.15, probability=0.10, description="标的大涨10%，IV回落15%"),
    ShockScenario(name="大跌",      underlying_shock=-0.10, iv_shock=0.15,  probability=0.10, description="标的大跌10%，IV上升15%"),
    ShockScenario(name="暴涨+恐慌",  underlying_shock=0.15,  iv_shock=0.30,  probability=0.05, description="标的暴涨15%，IV飙升30%（尾部事件）"),
    ShockScenario(name="暴跌+恐慌",  underlying_shock=-0.15, iv_shock=0.30,  probability=0.05, description="标的暴跌15%，IV飙升30%（尾部事件）"),
    ShockScenario(name="IV崩溃",    underlying_shock=0.0,   iv_shock=-0.40, probability=0.05, description="IV暴跌40%（卖方最怕的快速降波）"),
    ShockScenario(name="双杀",      underlying_shock=-0.08, iv_shock=0.25,  probability=0.08, description="标的跌8% + IV升25%（Delta+IV双杀）"),
    ShockScenario(name="轧空",      underlying_shock=0.12,  iv_shock=0.20,  probability=0.03, description="标的暴涨12% + IV升20%（轧空行情）"),
]


# ======================================================================
# 扩展风控配置
# ======================================================================
class ExtendedRiskConfig:
    """扩展风控参数（覆盖 + 补充 RISK 基础配置）"""

    # ---- Greeks 聚合阈值 ----
    MAX_TOTAL_DELTA = 3.0           # 总 Delta 绝对值上限（卖出看涨为正 Delta 敞口）
    MAX_TOTAL_GAMMA = -0.5          # 总 Gamma 上限（负数 = 卖方 Gamma 风险）
    MIN_TOTAL_THETA = 10.0          # 最小总 Theta/天（低于此值性价比不足）
    MAX_TOTAL_VEGA = 500.0          # 总 Vega 上限（波动率风险敞口）

    # ---- 集中度控制 ----
    MAX_SAME_UNDERLYING = 2         # 同标的最大持仓数
    MAX_SAME_SECTOR = 3             # 同板块最大持仓数（如化工板块）
    MAX_SAME_DIRECTION = 4          # 同方向最大持仓数（全卖CALL或全卖PUT）

    # ---- 回撤控制 ----
    MAX_DAILY_DRAWDOWN = 0.05       # 日最大回撤（5%）
    MAX_WEEKLY_DRAWDOWN = 0.10     # 周最大回撤（10%）
    MAX_TOTAL_DRAWDOWN = 0.20      # 累计最大回撤（20%）
    DRAWDOWN_HARD_STOP = 0.25      # 硬止损线（25%，触发全部平仓）

    # ---- 保证金 ----
    MAX_MARGIN_USAGE_HARD = 0.70   # 保证金利用率硬上限（70%）
    MARGIN_WARNING_LEVEL = 0.50    # 保证金预警线（50%）

    # ---- 风险预算 ----
    BASE_RISK_BUDGET = 0.02        # 基础风险预算（单笔 = 总权益的 2%）
    MAX_RISK_BUDGET = 0.05         # 最大风险预算（单笔 = 总权益的 5%）
    KELLY_FRACTION = 0.25          # 凯利准则分数（保守 = 0.25）

    # ---- 情景分析 ----
    SCENARIO_PNL_THRESHOLD = -0.15 # 情景亏损超过 15% 触发预警

    # ---- 账户权益 ----
    ACCOUNT_EQUITY = 200000        # 账户总权益（初始值，可动态更新）


RISK_EX = ExtendedRiskConfig()


# ======================================================================
# 多维风控矩阵 - 核心引擎
# ======================================================================
class RiskControlMatrix:
    """多维风控矩阵 - 核心引擎

    集成了 Greeks 风控、集中度控制、情景分析、回撤控制、
    保证金监控、冲突检查、风险预算分配等 8 大维度。

    Usage:
        rc = RiskControlMatrix(pm, engine, notifier, journal)
        alerts = rc.check_all()          # 全维度检查
        score = rc.comprehensive_score()  # 综合风控评分
        budget = rc.allocate_budget(candidate)  # 风险预算分配
    """

    def __init__(self, pm, engine=None, notifier=None, journal=None):
        """
        Args:
            pm: PositionManager 实例
            engine: RealTimeDataEngine 实例（可选，用于实时 Greeks）
            notifier: FeishuNotifier 实例（可选，用于告警推送）
            journal: TradingJournal 实例（可选，用于记录风控事件）
        """
        self.pm = pm
        self.engine = engine
        self.notifier = notifier
        self.journal = journal

        # 告警历史
        self.alert_history: List[RiskAlert] = []

        # 日PnL追踪（用于回撤计算）
        self._daily_pnl_log: Dict[str, float] = {}  # date -> realized_pnl
        self._equity_curve: List[Dict] = []          # 权益曲线

        # 冲突检查缓存
        self._conflict_cache: List[ConflictWarning] = []

    # ==================================================================
    # 1. Greeks 聚合风控
    # ==================================================================
    def check_greeks_limits(self) -> List[RiskAlert]:
        """检查 Greeks 聚合阈值

        计算所有活跃持仓的 Greeks 总和，与阈值比较。
        卖方 Greeks 含义：
          - Delta > 0: 净偏多，标的上涨赚钱
          - Gamma < 0: 卖方Gamma风险，标的大幅波动时亏损加速
          - Theta > 0: 时间价值衰减收益
          - Vega < 0: 波动率下降赚钱，上升亏损
        """
        alerts = []
        active = self.pm.get_active_positions()
        if not active:
            return alerts

        total_delta = 0.0
        total_gamma = 0.0
        total_theta = 0.0
        total_vega = 0.0

        for pos in active:
            # 尝试从实时引擎获取最新 Greeks
            greeks = None
            if self.engine:
                greeks = self.engine.get_greeks(pos.symbol)

            d = (greeks.get("delta", pos.current_delta) if greeks else pos.current_delta) * pos.quantity
            g = (greeks.get("gamma", 0) if greeks else 0) * pos.quantity
            t = (greeks.get("theta", pos.current_theta) if greeks else pos.current_theta) * pos.quantity
            v = (greeks.get("vega", 0) if greeks else 0) * pos.quantity

            total_delta += d
            total_gamma += g
            total_theta += t
            total_vega += v

        # Delta 检查
        if abs(total_delta) > RISK_EX.MAX_TOTAL_DELTA:
            alerts.append(RiskAlert(
                level=RiskLevel.CRITICAL,
                category="GREEKS_DELTA",
                message=f"总 Delta 敞口过大: {total_delta:+.2f} (上限 ±{RISK_EX.MAX_TOTAL_DELTA})",
                current_value=total_delta,
                threshold=RISK_EX.MAX_TOTAL_DELTA,
                suggestion="减少同方向持仓，或增加对冲仓位",
            ))

        # Gamma 检查（卖方 Gamma 应为负值）
        if total_gamma < RISK_EX.MAX_TOTAL_GAMMA:
            alerts.append(RiskAlert(
                level=RiskLevel.WARNING if total_gamma > RISK_EX.MAX_TOTAL_GAMMA * 1.5 else RiskLevel.CRITICAL,
                category="GREEKS_GAMMA",
                message=f"总 Gamma 风险: {total_gamma:+.4f} (阈值 {RISK_EX.MAX_TOTAL_GAMMA})，标的波动时亏损加速",
                current_value=total_gamma,
                threshold=RISK_EX.MAX_TOTAL_GAMMA,
                suggestion="Gamma 过大时，考虑减仓或买入虚值期权对冲",
            ))

        # Theta 检查
        if total_theta < RISK_EX.MIN_TOTAL_THETA:
            alerts.append(RiskAlert(
                level=RiskLevel.INFO,
                category="GREEKS_THETA",
                message=f"总 Theta 偏低: {total_theta:+.2f}/天 (最低 {RISK_EX.MIN_TOTAL_THETA})，时间价值收益不足",
                current_value=total_theta,
                threshold=RISK_EX.MIN_TOTAL_THETA,
                suggestion="考虑增加近月期权持仓以提升 Theta 收益",
            ))

        # Vega 检查
        if abs(total_vega) > RISK_EX.MAX_TOTAL_VEGA:
            direction = "下降" if total_vega < 0 else "上升"
            alerts.append(RiskAlert(
                level=RiskLevel.WARNING,
                category="GREEKS_VEGA",
                message=f"总 Vega 敞口: {total_vega:+.2f} (上限 {RISK_EX.MAX_TOTAL_VEGA})，IV {direction} 时影响较大",
                current_value=total_vega,
                threshold=RISK_EX.MAX_TOTAL_VEGA,
                suggestion="Vega 过大时减少期权持仓，或使用跨品种对冲",
            ))

        return alerts

    # ==================================================================
    # 2. 相关性集中度控制
    # ==================================================================
    def check_concentration(self) -> List[RiskAlert]:
        """检查集中度风险

        检查三个维度：
          1. 同标的持仓数（如多个 DCE.m2609 的期权）
          2. 同板块持仓数（如全部化工品种）
          3. 同方向持仓数（全部卖 CALL 或全部卖 PUT）
        """
        alerts = []
        active = self.pm.get_active_positions()
        if not active:
            return alerts

        # 统计
        by_underlying = defaultdict(int)
        by_direction = defaultdict(int)
        by_sector = defaultdict(int)

        # 品种 → 板块映射
        SECTOR_MAP = {
            "SHFE": "有色", "DCE": "化工", "CZCE": "化工", "GFEX": "化工",
            "CFFEX": "金融", "INE": "能源",
        }
        # 细分板块
        SUBSECTOR_MAP = {
            "ag": "贵金属", "au": "贵金属",
            "cu": "有色", "al": "有色", "zn": "有色", "pb": "有色", "ni": "有色", "sn": "有色",
            "rb": "黑色", "hc": "黑色", "i": "黑色", "jm": "黑色", "j": "黑色",
            "sc": "能源", "fu": "能源", "lu": "能源", "bu": "能源",
            "ma": "化工", "ta": "化工", "eg": "化工", "pp": "化工", "l": "化工", "v": "化工",
            "cf": "农产品", "oi": "农产品", "p": "农产品", "y": "农产品", "m": "农产品",
            "sr": "农产品", "ap": "农产品", "cj": "农产品", "jd": "农产品",
            "a": "农产品", "b": "农产品", "c": "农产品", "cs": "农产品",
        }

        for pos in active:
            by_underlying[pos.underlying] += 1
            by_direction[pos.direction] += 1

            # 板块判断
            exchange = pos.symbol.split(".")[0] if "." in pos.symbol else ""
            base = "".join(c for c in pos.symbol.split(".")[-1] if c.isalpha()).lower()[:2]
            sector = SUBSECTOR_MAP.get(base, SECTOR_MAP.get(exchange, "其他"))
            by_sector[sector] += 1

        # 同标的检查
        for und, count in by_underlying.items():
            if count > RISK_EX.MAX_SAME_UNDERLYING:
                alerts.append(RiskAlert(
                    level=RiskLevel.WARNING,
                    category="CONCENTRATION_UNDERLYING",
                    message=f"同标的持仓过多: {und} ({count} 个, 上限 {RISK_EX.MAX_SAME_UNDERLYING})",
                    current_value=count,
                    threshold=RISK_EX.MAX_SAME_UNDERLYING,
                    suggestion="减少同标的期权合约，避免单品种风险集中",
                ))

        # 同板块检查
        for sector, count in by_sector.items():
            if count > RISK_EX.MAX_SAME_SECTOR:
                alerts.append(RiskAlert(
                    level=RiskLevel.WARNING,
                    category="CONCENTRATION_SECTOR",
                    message=f"同板块持仓过多: {sector} ({count} 个, 上限 {RISK_EX.MAX_SAME_SECTOR})",
                    current_value=count,
                    threshold=RISK_EX.MAX_SAME_SECTOR,
                    suggestion="分散到不同板块品种，降低板块系统性风险",
                ))

        # 同方向检查
        for direction, count in by_direction.items():
            if count > RISK_EX.MAX_SAME_DIRECTION:
                alerts.append(RiskAlert(
                    level=RiskLevel.WARNING,
                    category="CONCENTRATION_DIRECTION",
                    message=f"同方向持仓过多: {direction} ({count} 个, 上限 {RISK_EX.MAX_SAME_DIRECTION})",
                    current_value=count,
                    threshold=RISK_EX.MAX_SAME_DIRECTION,
                    suggestion="考虑增加反向持仓做对冲，如卖出认沽期权",
                ))

        return alerts

    # ==================================================================
    # 3. 情景分析压力测试
    # ==================================================================
    def scenario_analysis(self, scenarios: List[ShockScenario] = None) -> List[Dict]:
        """情景分析压力测试

        对每个预设场景，计算组合在标的波动 + IV 变化下的理论 PnL。
        用于识别最坏情况下的损失。

        Args:
            scenarios: 情景列表（默认使用 DEFAULT_SCENARIOS）

        Returns:
            [{"scenario": ..., "pnl": ..., "pnl_pct": ..., "details": ...}, ...]
        """
        if scenarios is None:
            scenarios = DEFAULT_SCENARIOS

        active = self.pm.get_active_positions()
        if not active:
            return []

        results = []
        total_margin = sum(p.entry_margin * p.quantity for p in active)

        for scenario in scenarios:
            total_pnl = 0.0
            details = []

            for pos in active:
                # 获取当前 Greeks
                greeks = None
                if self.engine:
                    greeks = self.engine.get_greeks(pos.symbol)

                delta = (greeks.get("delta", pos.current_delta) if greeks else pos.current_delta)
                gamma = (greeks.get("gamma", 0) if greeks else 0)
                theta = (greeks.get("theta", pos.current_theta) if greeks else pos.current_theta)
                vega = (greeks.get("vega", 0) if greeks else 0)

                # 当前价格
                und_price = pos.current_underlying_price or pos.entry_underlying_price
                if und_price <= 0:
                    und_price = pos.entry_underlying_price

                # 计算 PnL 变化
                # 1. Delta 贡献：Delta × 标的波动金额
                delta_pnl = delta * (und_price * scenario.underlying_shock) * pos.quantity

                # 2. Gamma 贡献：0.5 × Gamma × 标的波动^2
                gamma_pnl = 0.5 * gamma * (und_price * scenario.underlying_shock) ** 2 * pos.quantity

                # 3. Vega 贡献：Vega × IV 变化
                vega_pnl = vega * scenario.iv_shock * pos.quantity

                # 4. Theta 贡献（1天）：Theta × 1
                theta_pnl = theta * 1 * pos.quantity

                # 总 PnL
                pos_pnl = delta_pnl + gamma_pnl + vega_pnl + theta_pnl
                total_pnl += pos_pnl

                details.append({
                    "symbol": pos.symbol,
                    "entry_price": pos.entry_price,
                    "delta_pnl": round(delta_pnl, 2),
                    "gamma_pnl": round(gamma_pnl, 2),
                    "vega_pnl": round(vega_pnl, 2),
                    "theta_pnl": round(theta_pnl, 2),
                    "total_pnl": round(pos_pnl, 2),
                })

            # 总亏损率（基于保证金）
            pnl_pct = total_pnl / max(total_margin, 1)

            results.append({
                "scenario_name": scenario.name,
                "description": scenario.description,
                "probability": scenario.probability,
                "underlying_shock": scenario.underlying_shock,
                "iv_shock": scenario.iv_shock,
                "total_pnl": round(total_pnl, 2),
                "pnl_pct": round(pnl_pct, 4),
                "details": details,
            })

        return results

    def _scenario_alerts(self, scenario_results: List[Dict]) -> List[RiskAlert]:
        """根据情景分析结果生成告警"""
        alerts = []
        for r in scenario_results:
            if r["pnl_pct"] < RISK_EX.SCENARIO_PNL_THRESHOLD:
                alerts.append(RiskAlert(
                    level=RiskLevel.CRITICAL,
                    category="SCENARIO",
                    message=f"情景[{r['scenario_name']}]: 预估亏损 {r['total_pnl']:+.2f} ({r['pnl_pct']*100:.1f}%) "
                            f"标的{r['underlying_shock']*100:+.0f}% IV{r['iv_shock']*100:+.0f}%",
                    current_value=r['pnl_pct'],
                    threshold=RISK_EX.SCENARIO_PNL_THRESHOLD,
                    suggestion="尾部风险过高，建议减仓或买入虚值期权对冲",
                ))

            # 即使是小概率事件，亏损过大也要预警
            if r["total_pnl"] < -5000:  # 亏损超过 5000
                alerts.append(RiskAlert(
                    level=RiskLevel.WARNING,
                    category="SCENARIO_PNL",
                    message=f"情景[{r['scenario_name']}]: 绝对亏损 {r['total_pnl']:+.2f}，概率 {r['probability']*100:.0f}%",
                    current_value=r['total_pnl'],
                    threshold=-5000,
                    suggestion="考虑缩小仓位或设置更紧的止损",
                ))

        return alerts

    # ==================================================================
    # 4. 回撤控制
    # ==================================================================
    def _update_equity_curve(self):
        """更新权益曲线（从日志或持仓计算）"""
        # 累计已实现盈亏
        total_realized = sum(p.realized_pnl for p in self.pm.positions.values())
        # 当前浮动盈亏
        total_unrealized = sum(p.unrealized_pnl for p in self.pm.get_active_positions())

        today = datetime.now().strftime("%Y-%m-%d")
        current_equity = RISK_EX.ACCOUNT_EQUITY + total_realized + total_unrealized

        # 更新日 PnL 日志
        if total_realized != 0:
            self._daily_pnl_log[today] = total_realized

        # 更新权益曲线
        self._equity_curve.append({
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "equity": current_equity,
            "realized_pnl": total_realized,
            "unrealized_pnl": total_unrealized,
        })

        # 只保留最近 365 天
        if len(self._equity_curve) > 365:
            self._equity_curve = self._equity_curve[-365:]

        return current_equity

    def check_drawdown(self) -> List[RiskAlert]:
        """检查回撤限制

        计算三个维度：
          1. 日回撤（今日已实现 + 浮动盈亏变化）
          2. 周回撤（近7天）
          3. 总回撤（从峰值到当前）
        """
        alerts = []
        current_equity = self._update_equity_curve()
        if not self._equity_curve:
            return alerts

        # 峰值
        peak_equity = max(e["equity"] for e in self._equity_curve)

        # 总回撤
        total_drawdown = (peak_equity - current_equity) / max(peak_equity, 1)
        if total_drawdown > RISK_EX.MAX_TOTAL_DRAWDOWN:
            alerts.append(RiskAlert(
                level=RiskLevel.CRITICAL,
                category="DRAWDOWN_TOTAL",
                message=f"总回撤: {total_drawdown*100:.2f}% (上限 {RISK_EX.MAX_TOTAL_DRAWDOWN*100:.0f}%)",
                current_value=total_drawdown,
                threshold=RISK_EX.MAX_TOTAL_DRAWDOWN,
                suggestion="已达到累计回撤上限，建议暂停新开仓并评估策略",
            ))
        elif total_drawdown > RISK_EX.DRAWDOWN_HARD_STOP:
            alerts.append(RiskAlert(
                level=RiskLevel.EMERGENCY,
                category="DRAWDOWN_HARD_STOP",
                message=f"硬止损触发: 总回撤 {total_drawdown*100:.2f}% >= {RISK_EX.DRAWDOWN_HARD_STOP*100:.0f}%",
                current_value=total_drawdown,
                threshold=RISK_EX.DRAWDOWN_HARD_STOP,
                suggestion="紧急！建议全部平仓并暂停交易",
            ))

        # 日回撤（基于日 PnL 日志）
        today = datetime.now().strftime("%Y-%m-%d")
        if today in self._daily_pnl_log:
            daily_pnl = self._daily_pnl_log[today]
            daily_drawdown = abs(daily_pnl) / max(current_equity, 1)
            if daily_drawdown > RISK_EX.MAX_DAILY_DRAWDOWN:
                alerts.append(RiskAlert(
                    level=RiskLevel.WARNING,
                    category="DRAWDOWN_DAILY",
                    message=f"日回撤: {daily_drawdown*100:.2f}% (今日盈亏 {daily_pnl:+.2f})",
                    current_value=daily_drawdown,
                    threshold=RISK_EX.MAX_DAILY_DRAWDOWN,
                    suggestion="今日亏损较大，建议检查持仓并考虑减仓",
                ))

        # 周回撤（近7天）
        week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
        week_pnl = sum(v for k, v in self._daily_pnl_log.items() if k >= week_ago)
        if week_pnl < 0:
            week_drawdown = abs(week_pnl) / max(current_equity, 1)
            if week_drawdown > RISK_EX.MAX_WEEKLY_DRAWDOWN:
                alerts.append(RiskAlert(
                    level=RiskLevel.WARNING,
                    category="DRAWDOWN_WEEKLY",
                    message=f"周回撤: {week_drawdown*100:.2f}% (近7天盈亏 {week_pnl:+.2f})",
                    current_value=week_drawdown,
                    threshold=RISK_EX.MAX_WEEKLY_DRAWDOWN,
                    suggestion="本周亏损较大，建议复盘策略并调整参数",
                ))

        return alerts

    # ==================================================================
    # 5. 保证金利用率监控
    # ==================================================================
    def check_margin_usage(self) -> List[RiskAlert]:
        """检查保证金利用率

        计算当前保证金占用占总权益的比例。
        """
        alerts = []
        active = self.pm.get_active_positions()
        if not active:
            return alerts

        total_margin = sum(p.entry_margin * p.quantity for p in active)
        total_equity = self._update_equity_curve()

        usage_rate = total_margin / max(total_equity, 1)

        if usage_rate > RISK_EX.MAX_MARGIN_USAGE_HARD:
            alerts.append(RiskAlert(
                level=RiskLevel.EMERGENCY,
                category="MARGIN_HARD",
                message=f"保证金利用率: {usage_rate*100:.1f}% (硬上限 {RISK_EX.MAX_MARGIN_USAGE_HARD*100:.0f}%)",
                current_value=usage_rate,
                threshold=RISK_EX.MAX_MARGIN_USAGE_HARD,
                suggestion="保证金利用率过高！立即减仓或追加保证金",
            ))
        elif usage_rate > RISK_EX.MARGIN_WARNING_LEVEL:
            alerts.append(RiskAlert(
                level=RiskLevel.WARNING,
                category="MARGIN_WARNING",
                message=f"保证金利用率: {usage_rate*100:.1f}% (预警线 {RISK_EX.MARGIN_WARNING_LEVEL*100:.0f}%)",
                current_value=usage_rate,
                threshold=RISK_EX.MARGIN_WARNING_LEVEL,
                suggestion="保证金利用率偏高，建议控制新开仓节奏",
            ))

        # 单品种保证金占比
        for pos in active:
            single_margin = pos.entry_margin * pos.quantity
            single_pct = single_margin / max(total_equity, 1)
            if single_pct > _get_risk().MAX_SINGLE_POSITION_PCT:
                alerts.append(RiskAlert(
                    level=RiskLevel.WARNING,
                    category="MARGIN_SINGLE",
                    message=f"单品种保证金占比过高: {pos.symbol} {single_pct*100:.1f}% "
                            f"(上限 {_get_risk().MAX_SINGLE_POSITION_PCT*100:.0f}%)",
                    current_value=single_pct,
                    threshold=_get_risk().MAX_SINGLE_POSITION_PCT,
                    suggestion=f"减少 {pos.symbol} 的仓位，或分散到其他品种",
                    position_id=pos.position_id,
                    symbol=pos.symbol,
                ))

        return alerts

    # ==================================================================
    # 6. P&L 压力测试
    # ==================================================================
    def check_pnl_stress(self) -> List[RiskAlert]:
        """P&L 压力测试

        检查：
          1. 单笔持仓亏损是否超过风险预算
          2. 总浮动亏损是否超过阈值
          3. 亏损速度（日亏损 vs 日Theta收益）
        """
        alerts = []
        active = self.pm.get_active_positions()
        if not active:
            return alerts

        total_equity = self._update_equity_curve()

        # 单笔亏损检查
        for pos in active:
            if pos.pnl_pct < -RISK_EX.BASE_RISK_BUDGET:
                alerts.append(RiskAlert(
                    level=RiskLevel.WARNING,
                    category="PNL_SINGLE",
                    message=f"单笔亏损超预算: {pos.symbol} 亏损 {pos.pnl_pct*100:.1f}% "
                            f"(预算 {RISK_EX.BASE_RISK_BUDGET*100:.0f}%)",
                    current_value=pos.pnl_pct,
                    threshold=-RISK_EX.BASE_RISK_BUDGET,
                    suggestion=f"检查 {pos.symbol} 是否需提前止损",
                    position_id=pos.position_id,
                    symbol=pos.symbol,
                ))

        # 总浮动亏损
        total_unrealized = sum(p.unrealized_pnl for p in active)
        if total_unrealized < 0 and abs(total_unrealized) / max(total_equity, 1) > RISK_EX.BASE_RISK_BUDGET * 2:
            alerts.append(RiskAlert(
                level=RiskLevel.WARNING,
                category="PNL_TOTAL",
                message=f"总浮动亏损过大: {total_unrealized:+.2f} "
                        f"({abs(total_unrealized)/max(total_equity,1)*100:.1f}%)",
                current_value=total_unrealized,
                threshold=-RISK_EX.BASE_RISK_BUDGET * 2 * total_equity,
                suggestion="考虑减仓降低风险暴露",
            ))

        # 亏损速度（Theta 收益 vs 浮动亏损）
        total_theta = sum(abs(p.current_theta) * p.quantity for p in active if p.current_theta < 0)
        if total_theta > 0 and total_unrealized < 0:
            days_to_recover = abs(total_unrealized) / max(total_theta, 0.01)
            if days_to_recover > 20:  # 需要 20 天以上 Theta 才能回本
                alerts.append(RiskAlert(
                    level=RiskLevel.INFO,
                    category="PNL_RECOVERY",
                    message=f"亏损恢复天数: {days_to_recover:.0f} 天 (Theta={total_theta:.2f}/天, 亏损={abs(total_unrealized):.2f})",
                    current_value=days_to_recover,
                    threshold=20,
                    suggestion="亏损恢复时间过长，考虑主动减仓",
                ))

        return alerts

    # ==================================================================
    # 7. 冲突检查
    # ==================================================================
    def check_conflicts(self) -> List[ConflictWarning]:
        """检查风控规则冲突

        确保不同维度的止损规则不会在同一条件下同时触发，
        导致重复平仓或互相抵消。

        已知冲突模式：
          - 价格止损 vs IV 逻辑止损：某些情况下，价格未到止损线但 IV 暴跌触发逻辑止损
          - Delta 超限 vs 价格止损：Delta 通常先于价格突破，导致双重止损
          - 时间止损 vs 止盈：到期前 Theta 快速衰减，可能同时触发止盈和时间止损
        """
        conflicts = []
        active = self.pm.get_active_positions()
        if not active:
            return conflicts

        # 检查每个持仓的止损参数重叠
        for pos in active:
            # 冲突1：价格止损 vs IV 逻辑止损
            # 当 IV 很高但价格未到止损线时，两个条件可能同时接近
            if pos.stop_loss_price > 0 and pos.entry_price > 0:
                stop_loss_pct = (pos.stop_loss_price - pos.entry_price) / pos.entry_price
                _r = _get_risk()
                iv_stop_pct = abs(_r.IV_COLLAPSE_PCT) if hasattr(_r, 'IV_COLLAPSE_PCT') else 0.20

                # 如果价格止损阈值和 IV 止损阈值接近，可能冲突
                if abs(stop_loss_pct - iv_stop_pct) < 0.05:
                    conflicts.append(ConflictWarning(
                        rule_a="STOP_LOSS_PRICE",
                        rule_b="IV_COLLAPSE",
                        description=f"{pos.symbol}: 价格止损 {stop_loss_pct*100:.0f}% 与 IV 止损 {iv_stop_pct*100:.0f}% 阈值接近，"
                                    f"可能同时触发导致重复平仓",
                        severity=RiskLevel.INFO,
                        suggestion="建议调整两止损阈值拉开 5% 以上差距，或设置优先级",
                    ))

            # 冲突2：止盈 vs 时间止损
            profit_target_price = pos.entry_price * (1 - RISK_PROFIT_TARGET_PCT)
            if profit_target_price > 0 and pos.current_dte <= _get_risk().MIN_DTE + 2:
                # 接近到期时，Theta 快速衰减可能同时触发止盈和时间止损
                conflicts.append(ConflictWarning(
                    rule_a="PROFIT_TARGET",
                    rule_b="TIME_STOP",
                    description=f"{pos.symbol}: 距到期仅 {pos.current_dte} 天，Theta 衰减可能同时触发止盈和时间止损",
                    severity=RiskLevel.INFO,
                    suggestion="建议设置时间止损优先级高于止盈，或到期前主动平仓",
                ))

            # 冲突3：Delta 超限 vs 价格止损
            if abs(pos.current_delta) > 0:
                delta_to_limit = abs(pos.current_delta) / _get_risk().MAX_DELTA
                price_to_stop = pos.current_price / max(pos.stop_loss_price, 0.001)
                if delta_to_limit > 0.8 and price_to_stop > 0.8:
                    # Delta 和价格都接近触发线
                    conflicts.append(ConflictWarning(
                        rule_a="DELTA_BREACH",
                        rule_b="STOP_LOSS_PRICE",
                        description=f"{pos.symbol}: Delta 已达阈值 {delta_to_limit*100:.0f}% 且价格已达止损线 "
                                    f"{price_to_stop*100:.0f}%，可能同一行情触发的双重信号",
                        severity=RiskLevel.WARNING,
                        suggestion="建议设置 Delta 检查优先级高于价格止损，或合并为一个条件",
                    ))

        # 缓存冲突结果
        self._conflict_cache = conflicts
        return conflicts

    # ==================================================================
    # 8. 风险预算动态分配
    # ==================================================================
    def allocate_budget(self, candidate: Dict) -> Dict:
        """动态风险预算分配

        基于凯利准则变体，结合以下因素计算单笔交易的风险预算：
          1. 胜率（win_rate）
          2. 盈亏比（由胜率推导）
          3. 当前持仓数
          4. 账户总权益
          5. 波动率环境（IV 分位）

        Args:
            candidate: 扫描器输出的候选 dict

        Returns:
            {"quantity": int, "risk_amount": float, "risk_pct": float,
             "kelly_pct": float, "adjusted_pct": float, "reason": str}
        """
        win_rate = candidate.get("win_rate", 0.5)
        iv_pct = candidate.get("iv_percentile", 50)
        total_equity = self._update_equity_curve()

        # 1. 凯利准则
        # Kelly% = (胜率 × 盈亏比 - (1 - 胜率)) / 盈亏比
        # 卖方策略：盈亏比 ≈ 胜率 / (1 - 胜率)（近似，实际由权利金/止损决定）
        if win_rate > 0 and win_rate < 1:
            payoff_ratio = win_rate / max(1 - win_rate, 0.01)
            kelly_pct = (win_rate * payoff_ratio - (1 - win_rate)) / max(payoff_ratio, 1)
            kelly_pct = max(0, kelly_pct)  # 非负
        else:
            kelly_pct = 0.01

        # 使用凯利分数（保守）
        kelly_adj = kelly_pct * RISK_EX.KELLY_FRACTION

        # 2. IV 分位调整
        # IV 分位越高 → 期权越贵 → 风险越大 → 减小仓位
        iv_factor = 1.0 - (iv_pct / 100) * 0.5  # IV 分位 100% 时仓位减半
        iv_factor = max(0.3, min(1.0, iv_factor))

        # 3. 持仓数调整
        active_count = len(self.pm.get_active_positions())
        position_factor = 1.0 - (active_count / max(_get_risk().MAX_POSITIONS, 1)) * 0.5
        position_factor = max(0.3, position_factor)

        # 4. 综合风险预算
        risk_pct = kelly_adj * iv_factor * position_factor
        risk_pct = max(RISK_EX.BASE_RISK_BUDGET, min(RISK_EX.MAX_RISK_BUDGET, risk_pct))

        # 5. 计算风险金额
        risk_amount = total_equity * risk_pct

        # 6. 数量计算
        margin_per_unit = candidate.get("margin_used", 0)
        if margin_per_unit > 0:
            quantity = max(1, int(risk_amount / max(margin_per_unit * risk_pct * 10, 1)))
        else:
            quantity = 1

        # 不超过最大持仓限制
        max_allowed = _get_risk().MAX_POSITIONS - active_count
        quantity = min(quantity, max_allowed)

        return {
            "quantity": max(1, quantity),
            "risk_amount": round(risk_amount, 2),
            "risk_pct": round(risk_pct, 4),
            "kelly_pct": round(kelly_pct, 4),
            "kelly_adj": round(kelly_adj, 4),
            "iv_factor": round(iv_factor, 4),
            "position_factor": round(position_factor, 4),
            "reason": f"胜率{win_rate*100:.0f}% IV分位{iv_pct:.0f}% 持仓{active_count}/{_get_risk().MAX_POSITIONS} 权益{total_equity:.0f}",
        }

    # ==================================================================
    # 9. 综合风控评分
    # ==================================================================
    def comprehensive_score(self) -> Dict:
        """生成综合风控评分

        Returns:
            dict 包含各维度评分和总分
        """
        score = {
            "total_score": 100,        # 满分 100
            "greeks_score": 100,
            "concentration_score": 100,
            "drawdown_score": 100,
            "margin_score": 100,
            "pnl_score": 100,
            "alerts_count": 0,
            "risk_level": "LOW",
            "details": {},
        }

        # 检查各维度
        all_alerts = []

        greeks = self.check_greeks_limits()
        all_alerts.extend(greeks)
        score["greeks_score"] = max(0, 100 - len(greeks) * 20)
        score["details"]["greeks"] = [a.to_dict() for a in greeks]

        concentration = self.check_concentration()
        all_alerts.extend(concentration)
        score["concentration_score"] = max(0, 100 - len(concentration) * 15)
        score["details"]["concentration"] = [a.to_dict() for a in concentration]

        drawdown = self.check_drawdown()
        all_alerts.extend(drawdown)
        score["drawdown_score"] = max(0, 100 - len(drawdown) * 25)
        score["details"]["drawdown"] = [a.to_dict() for a in drawdown]

        margin = self.check_margin_usage()
        all_alerts.extend(margin)
        score["margin_score"] = max(0, 100 - len(margin) * 20)
        score["details"]["margin"] = [a.to_dict() for a in margin]

        pnl = self.check_pnl_stress()
        all_alerts.extend(pnl)
        score["pnl_score"] = max(0, 100 - len(pnl) * 15)
        score["details"]["pnl"] = [a.to_dict() for a in pnl]

        # 加权总分
        weights = {
            "greeks_score": 0.25,
            "concentration_score": 0.15,
            "drawdown_score": 0.25,
            "margin_score": 0.20,
            "pnl_score": 0.15,
        }
        total = 0
        for k, w in weights.items():
            total += score[k] * w
        score["total_score"] = round(total, 1)

        # 风险等级
        if score["total_score"] >= 85:
            score["risk_level"] = "LOW"
        elif score["total_score"] >= 70:
            score["risk_level"] = "MODERATE"
        elif score["total_score"] >= 50:
            score["risk_level"] = "HIGH"
        else:
            score["risk_level"] = "CRITICAL"

        score["alerts_count"] = len(all_alerts)

        return score

    # ==================================================================
    # 10. 全维度检查（一键运行）
    # ==================================================================
    def check_all(self) -> List[RiskAlert]:
        """运行所有风控维度检查

        Returns:
            所有风险告警列表
        """
        all_alerts = []

        # 1. Greeks
        all_alerts.extend(self.check_greeks_limits())

        # 2. 集中度
        all_alerts.extend(self.check_concentration())

        # 3. 回撤
        all_alerts.extend(self.check_drawdown())

        # 4. 保证金
        all_alerts.extend(self.check_margin_usage())

        # 5. P&L 压力
        all_alerts.extend(self.check_pnl_stress())

        # 6. 情景分析
        scenario_results = self.scenario_analysis()
        all_alerts.extend(self._scenario_alerts(scenario_results))

        # 7. 冲突检查
        conflicts = self.check_conflicts()
        for c in conflicts:
            level = c.severity if hasattr(c.severity, 'value') else RiskLevel.INFO
            all_alerts.append(RiskAlert(
                level=level,
                category="CONFLICT",
                message=f"规则冲突: {c.rule_a} vs {c.rule_b} — {c.description}",
                suggestion=c.suggestion,
            ))

        # 按级别排序
        level_order = {"EMERGENCY": 0, "CRITICAL": 1, "WARNING": 2, "INFO": 3}
        all_alerts.sort(key=lambda a: level_order.get(a.level.value, 99))

        # 记录告警历史
        self.alert_history.extend(all_alerts)
        if len(self.alert_history) > 1000:
            self.alert_history = self.alert_history[-500:]

        return all_alerts

    # ==================================================================
    # 11. 飞书告警推送
    # ==================================================================
    def alert_risk(self, alerts: List[RiskAlert], push_all: bool = False):
        """推送风险告警到飞书

        Args:
            alerts: 风险告警列表
            push_all: 是否推送所有告警（默认只推送 WARNING 及以上）
        """
        if not self.notifier or not getattr(self.notifier, 'webhook_url', None):
            return

        critical = [a for a in alerts if a.level in (RiskLevel.EMERGENCY, RiskLevel.CRITICAL)]
        warnings = [a for a in alerts if a.level == RiskLevel.WARNING]

        # 紧急/严重告警 → 立即推送
        for alert in critical:
            try:
                self.notifier.send_trade_alert(
                    f"🚨 风控告警: {alert.category}",
                    alert.to_feishu_markdown(),
                    "error",
                )
                log.info(f"已推送紧急风控告警: {alert.category} — {alert.message[:50]}")
            except Exception as e:
                log.warning(f"推送风控告警失败: {e}")

        # 预警 → 汇总推送
        if warnings:
            lines = ["**⚠️ 风控预警汇总**\n"]
            for w in warnings[:5]:  # 最多5条
                lines.append(w.to_feishu_markdown())
            if len(warnings) > 5:
                lines.append(f"\n... 还有 {len(warnings) - 5} 条预警")

            try:
                self.notifier.send_trade_alert("风控预警", "\n".join(lines), "warning")
            except Exception as e:
                log.warning(f"推送风控预警失败: {e}")

        # 所有告警统计
        if push_all and alerts:
            total = len(alerts)
            by_level = defaultdict(int)
            for a in alerts:
                by_level[a.level.value] += 1
            stats = ", ".join(f"{k}={v}" for k, v in sorted(by_level.items()))
            try:
                self.notifier.send_text(f"📊 风控检查完成: {total} 条告警 ({stats})")
            except Exception:
                pass

    # ==================================================================
    # 12. 状态查询
    # ==================================================================
    def get_status(self) -> dict:
        """获取风控矩阵状态摘要"""
        score = self.comprehensive_score()
        active = self.pm.get_active_positions()

        total_margin = sum(p.entry_margin * p.quantity for p in active)
        total_equity = self._update_equity_curve()
        margin_usage = total_margin / max(total_equity, 1)

        return {
            "total_score": score["total_score"],
            "risk_level": score["risk_level"],
            "alerts_count": score["alerts_count"],
            "active_positions": len(active),
            "margin_usage": round(margin_usage * 100, 1),
            "total_equity": round(total_equity, 2),
            "total_margin": round(total_margin, 2),
            "greeks_score": score["greeks_score"],
            "drawdown_score": score["drawdown_score"],
            "margin_score": score["margin_score"],
            "conflicts_count": len(self._conflict_cache),
            "alert_history_count": len(self.alert_history),
        }


# 为方便引用，暴露常用常量
RISK_PROFIT_TARGET_PCT = 0.50  # 用于冲突检查


# ======================================================================
# 自检
# ======================================================================
if __name__ == "__main__":
    log.info("=" * 60)
    log.info("多维风控矩阵自检")
    log.info("=" * 60)

    from lifecycle import PositionManager, TradingJournal, Position, PositionState, ExitReason, RISK

    pm = PositionManager(storage_path="test_risk_positions.json")

    # 模拟创建几个持仓
    test_positions = [
        {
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
        },
        {
            "symbol": "DCE.eg2609-C-5600",
            "underlying": "DCE.eg2609",
            "option_class": "CALL",
            "strike": 5600.0,
            "underlying_price": 5012.0,
            "effective_price": 35.50,
            "bid_price": 35.50,
            "iv": 0.5061,
            "iv_percentile": 88.1,
            "delta": 0.1663,
            "theta": -1.45,
            "expire_days": 17,
            "margin_used": 5800.0,
            "win_rate": 0.1050,
            "annualized_return": 1.047,
        },
        {
            "symbol": "SHFE.fu2609C4150",
            "underlying": "SHFE.fu2609",
            "option_class": "CALL",
            "strike": 4150.0,
            "underlying_price": 3625.0,
            "effective_price": 35.50,
            "bid_price": 35.50,
            "iv": 0.6524,
            "iv_percentile": 79.7,
            "delta": 0.1854,
            "theta": -1.32,
            "expire_days": 17,
            "margin_used": 6300.0,
            "win_rate": 0.1265,
            "annualized_return": 1.2244,
        },
    ]

    for i, tc in enumerate(test_positions):
        pos = pm.create_position(tc, quantity=1)
        if pos:
            log.info(f"持仓{i+1}: {pos.symbol} Delta={pos.entry_delta:.4f} IV={pos.entry_iv*100:.1f}%")

    # 初始化风控矩阵
    rc = RiskControlMatrix(pm)

    # 1. 测试集中度检查
    log.info("\n--- 集中度检查 ---")
    concentration = rc.check_concentration()
    for a in concentration:
        log.info(f"  [{a.level.value}] {a.category}: {a.message}")
    if not concentration:
        log.info("  (无告警)")

    # 2. 测试保证金检查
    log.info("\n--- 保证金检查 ---")
    margin = rc.check_margin_usage()
    for a in margin:
        log.info(f"  [{a.level.value}] {a.category}: {a.message}")
    if not margin:
        log.info("  (无告警)")

    # 3. 测试情景分析
    log.info("\n--- 情景分析 ---")
    scenarios = rc.scenario_analysis()
    for s in scenarios:
        log.info(f"  {s['scenario_name']:8s} (标的{s['underlying_shock']*100:+.0f}% IV{s['iv_shock']*100:+.0f}%): "
                 f"盈亏 {s['total_pnl']:+.2f} ({s['pnl_pct']*100:.1f}%)")

    # 4. 测试 GREEKS 检查
    log.info("\n--- Greeks 聚合检查 ---")
    greeks = rc.check_greeks_limits()
    for a in greeks:
        log.info(f"  [{a.level.value}] {a.category}: {a.message}")
    if not greeks:
        log.info("  (无告警)")

    # 5. 测试冲突检查
    log.info("\n--- 冲突检查 ---")
    conflicts = rc.check_conflicts()
    for c in conflicts:
        log.info(f"  [{c.severity.value}] {c.rule_a} vs {c.rule_b}: {c.description[:60]}...")
    if not conflicts:
        log.info("  (无冲突)")

    # 6. 测试风险预算
    log.info("\n--- 风险预算 ---")
    budget = rc.allocate_budget(test_positions[0])
    log.info(f"  {budget['reason']}")
    log.info(f"  数量: {budget['quantity']} 手")
    log.info(f"  风险金额: {budget['risk_amount']:.2f} ({budget['risk_pct']*100:.2f}%)")
    log.info(f"  凯利: {budget['kelly_pct']*100:.1f}% → 调整后 {budget['kelly_adj']*100:.1f}%")

    # 7. 综合评分
    log.info("\n--- 综合风控评分 ---")
    score = rc.comprehensive_score()
    log.info(f"  总分: {score['total_score']}/100 (等级: {score['risk_level']})")
    log.info(f"  Greeks: {score['greeks_score']} | 集中度: {score['concentration_score']}")
    log.info(f"  回撤: {score['drawdown_score']} | 保证金: {score['margin_score']} | PnL: {score['pnl_score']}")

    # 8. 全维度检查
    log.info("\n--- 全维度检查 ---")
    all_alerts = rc.check_all()
    log.info(f"  共 {len(all_alerts)} 条告警")
    for a in all_alerts[:5]:
        log.info(f"  [{a.level.value}] {a.category}: {a.message[:60]}")
    if len(all_alerts) > 5:
        log.info(f"  ... 还有 {len(all_alerts) - 5} 条")

    # 9. 状态摘要
    log.info("\n--- 风控状态 ---")
    status = rc.get_status()
    log.info(f"  总分: {status['total_score']} | 等级: {status['risk_level']}")
    log.info(f"  保证金: {status['margin_usage']}% | 权益: {status['total_equity']:.0f}")
    log.info(f"  告警: {status['alerts_count']} | 冲突: {status['conflicts_count']}")

    # 清理
    import os as _os
    if _os.path.exists("test_risk_positions.json"):
        _os.remove("test_risk_positions.json")

    log.info("\n" + "=" * 60)
    log.info("自检完成")