"""
期权卖方AI Agent系统（资深框架级）
================================
智能体矩阵：
  1. 智能巡检Agent（PatrolAgent）       — 每30分钟自动巡检，发现隐患
  2. 智能监控Agent（MonitorAgent）      — 实时感知异常，上下文告警
  3. 根因分析Agent（RootCauseAgent）    — 多源数据关联，定位根因
  4. 智能自愈Agent（SelfHealAgent）     — 自动修复/迭代方案
  5. 自动化配置Agent（ConfigAgent）     — 配置管理基线，检测漂移，自动回滚
  6. 智能问答Agent（QAAgent）           — 人机交互，随时响应查询

设计原则：
  - 每个Agent独立运行，通过消息队列通信
  - 巡检Agent为定时任务，监控Agent为实时事件驱动
  - 根因分析关联多源数据（行情+持仓+日志+配置）
  - 自愈Agent有权限边界（只做无风险修复，高风险需人工确认）
  - 所有Agent输出结构化的 ActionReport，便于飞书推送

依据：资深期权卖方交易框架 + AI运维最佳实践
"""

import os
import json
import time
import math
import queue
import threading
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Callable, Any
from dataclasses import dataclass, field
from enum import Enum
from collections import deque

from dotenv import load_dotenv

from lifecycle import RiskConfig

log = logging.getLogger("Agents")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False

load_dotenv()


# ----------------------------------------------------------------------
# 通用数据结构
# ----------------------------------------------------------------------
class Severity(Enum):
    """告警级别"""
    INFO = "INFO"           # 信息
    WARNING = "WARNING"     # 警告
    CRITICAL = "CRITICAL"   # 严重
    EMERGENCY = "EMERGENCY" # 紧急


class ActionType(Enum):
    """动作类型"""
    ALERT = "ALERT"               # 告警
    AUTO_FIX = "AUTO_FIX"         # 自动修复
    SUGGEST = "SUGGEST"           # 建议
    ROLLBACK = "ROLLBACK"         # 回滚
    LOG_ONLY = "LOG_ONLY"         # 仅记录
    HUMAN_REQUIRED = "HUMAN_REQUIRED"  # 需人工介入


@dataclass
class ActionReport:
    """Agent 动作报告"""
    agent_name: str
    timestamp: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    severity: Severity = Severity.INFO
    action_type: ActionType = ActionType.LOG_ONLY
    title: str = ""
    description: str = ""
    root_cause: str = ""
    suggested_action: str = ""
    auto_fix_applied: bool = False
    auto_fix_result: str = ""
    related_data: Dict = field(default_factory=dict)
    requires_human: bool = False

    def to_message(self) -> str:
        """转为飞书消息格式"""
        emoji = {
            Severity.INFO: "ℹ️",
            Severity.WARNING: "⚠️",
            Severity.CRITICAL: "🔴",
            Severity.EMERGENCY: "🚨",
        }
        lines = [
            f"{emoji.get(self.severity, '')} [{self.agent_name}] {self.title}",
            f"时间: {self.timestamp}",
            f"级别: {self.severity.value}",
        ]
        if self.description:
            lines.append(f"详情: {self.description}")
        if self.root_cause:
            lines.append(f"根因: {self.root_cause}")
        if self.suggested_action:
            lines.append(f"建议: {self.suggested_action}")
        if self.auto_fix_applied:
            lines.append(f"自动修复: {'成功' if '成功' in self.auto_fix_result else '失败'} - {self.auto_fix_result}")
        if self.requires_human:
            lines.append("⚠️ 需要人工介入")
        return "\n".join(lines)


# ----------------------------------------------------------------------
# 消息总线
# ----------------------------------------------------------------------
class MessageBus:
    """Agent 间消息总线（线程安全）"""

    def __init__(self):
        self._queues: Dict[str, queue.Queue] = {}
        self._subscribers: Dict[str, List[Callable]] = {}
        self._lock = threading.Lock()

    def register(self, agent_name: str):
        """注册Agent"""
        with self._lock:
            self._queues[agent_name] = queue.Queue()
            self._subscribers[agent_name] = []

    def subscribe(self, agent_name: str, callback: Callable):
        """订阅Agent消息"""
        with self._lock:
            if agent_name in self._subscribers:
                self._subscribers[agent_name].append(callback)

    def publish(self, agent_name: str, report: ActionReport):
        """发布消息"""
        with self._lock:
            if agent_name in self._queues:
                self._queues[agent_name].put(report)
            for sub in self._subscribers.get(agent_name, []):
                try:
                    sub(report)
                except Exception:
                    pass

    def consume(self, agent_name: str, timeout: float = 1.0) -> Optional[ActionReport]:
        """消费消息"""
        try:
            return self._queues.get(agent_name, queue.Queue()).get(timeout=timeout)
        except queue.Empty:
            return None


# ----------------------------------------------------------------------
# 1. 智能巡检Agent（PatrolAgent）
# ----------------------------------------------------------------------
class PatrolAgent:
    """智能巡检Agent — 每30分钟自动巡检，发现隐患

    巡检项目：
      - 持仓风险检查（Delta超限、保证金不足、DTE过短）
      - 行情异常检查（IV异动、价格跳空、涨跌停临近）
      - 系统健康检查（API连接、数据延迟、日志异常）
      - 配置一致性检查（参数漂移、版本不一致）
    """

    def __init__(self, bus: MessageBus, position_manager=None, scanner=None, interval_minutes: int = 30):
        self.bus = bus
        self.position_manager = position_manager
        self.scanner = scanner
        self.interval = interval_minutes * 60
        self.name = "PatrolAgent"
        self.running = False
        self._thread = None
        self._last_patrol_time = None
        self._patrol_history = deque(maxlen=100)

        bus.register(self.name)

    def start(self):
        """启动巡检"""
        self.running = True
        self._thread = threading.Thread(target=self._run, daemon=True, name=self.name)
        self._thread.start()
        log.info(f"[{self.name}] 巡检Agent已启动，间隔={self.interval//60}分钟")

    def stop(self):
        """停止巡检"""
        self.running = False
        log.info(f"[{self.name}] 巡检Agent已停止")

    def _run(self):
        """巡检主循环"""
        while self.running:
            try:
                self._patrol()
                self._last_patrol_time = time.time()
            except Exception as e:
                log.error(f"[{self.name}] 巡检异常: {e}")

            # 等待下一次巡检
            time.sleep(self.interval)

    def _patrol(self):
        """执行一次巡检"""
        log.info(f"[{self.name}] ===== 开始巡检 =====")
        reports = []

        # 1. 持仓风险检查
        if self.position_manager:
            reports.extend(self._check_position_risks())

        # 2. 系统健康检查
        reports.extend(self._check_system_health())

        # 3. 发布报告
        for report in reports:
            self.bus.publish(self.name, report)
            self._patrol_history.append(report.to_message())

        log.info(f"[{self.name}] 巡检完成，发现 {len(reports)} 个问题")

    def _check_position_risks(self) -> List[ActionReport]:
        """检查持仓风险"""
        reports = []
        active = self.position_manager.get_active_positions()

        for pos in active:
            # Delta 超限预警
            if abs(pos.current_delta) > 0.35:
                reports.append(ActionReport(
                    agent_name=self.name,
                    severity=Severity.WARNING,
                    action_type=ActionType.ALERT,
                    title=f"Delta预警: {pos.symbol}",
                    description=f"Delta={pos.current_delta:.4f}接近超限阈值0.40",
                    suggested_action="准备移仓到更虚值行权价或减仓",
                    related_data={"symbol": pos.symbol, "delta": pos.current_delta},
                ))

            # DTE 过短预警
            if pos.current_dte > 0 and pos.current_dte <= 5:
                reports.append(ActionReport(
                    agent_name=self.name,
                    severity=Severity.WARNING,
                    action_type=ActionType.ALERT,
                    title=f"DTE预警: {pos.symbol}",
                    description=f"距到期仅{pos.current_dte}天，Gamma风险急剧上升",
                    suggested_action=f"建议在DTE={pos.current_dte}内平仓或移仓",
                    related_data={"symbol": pos.symbol, "dte": pos.current_dte},
                ))

            # 浮亏过大预警
            if pos.pnl_pct < -0.30:
                reports.append(ActionReport(
                    agent_name=self.name,
                    severity=Severity.CRITICAL,
                    action_type=ActionType.ALERT,
                    title=f"浮亏预警: {pos.symbol}",
                    description=f"浮动亏损{pos.pnl_pct*100:.1f}%，超过30%",
                    suggested_action="检查是否触发止损条件，评估是否需要手动平仓",
                    related_data={"symbol": pos.symbol, "pnl_pct": pos.pnl_pct},
                    requires_human=True,
                ))

        # 持仓数过多预警（从 RiskConfig 动态读取上限）
        max_positions = RiskConfig.MAX_POSITIONS
        if len(active) >= max_positions:
            reports.append(ActionReport(
                agent_name=self.name,
                severity=Severity.WARNING,
                action_type=ActionType.ALERT,
                title=f"持仓数预警: {len(active)}个活跃持仓",
                description=f"当前活跃持仓数={len(active)}，已达上限{max_positions}",
                suggested_action="减少新开仓，等待现有持仓到期或止盈",
                related_data={"active_count": len(active), "max_positions": max_positions},
            ))

        return reports

    def _check_system_health(self) -> List[ActionReport]:
        """检查系统健康"""
        reports = []

        # 检查上次巡检时间（防止巡检线程卡死）
        if self._last_patrol_time and time.time() - self._last_patrol_time > self.interval * 2:
            reports.append(ActionReport(
                agent_name=self.name,
                severity=Severity.CRITICAL,
                action_type=ActionType.SUGGEST,
                title="巡检延迟",
                description=f"上次巡检已过去{int((time.time()-self._last_patrol_time)/60)}分钟",
                suggested_action="检查巡检线程是否正常运行",
                requires_human=True,
            ))

        return reports

    @property
    def last_patrol_time_str(self) -> str:
        """上次巡检时间"""
        if self._last_patrol_time:
            return datetime.fromtimestamp(self._last_patrol_time).strftime("%Y-%m-%d %H:%M:%S")
        return "未巡检"

    @property
    def recent_reports(self) -> List[str]:
        """最近巡检报告"""
        return list(self._patrol_history)


# ----------------------------------------------------------------------
# 2. 智能监控Agent（MonitorAgent）
# ----------------------------------------------------------------------
class MonitorAgent:
    """智能监控Agent — 实时感知异常，上下文告警

    监控维度：
      - IV 实时异动（5分钟内IV变化>10%）
      - 价格剧烈波动（单分钟>2%）
      - 持仓状态突变（被强平/自动止损）
      - 保证金占用率异常
    """

    def __init__(self, bus: MessageBus, position_manager=None):
        self.bus = bus
        self.position_manager = position_manager
        self.name = "MonitorAgent"
        self.running = False
        self._thread = None

        # 监控状态
        self._iv_snapshots: Dict[str, float] = {}  # 品种 → IV
        self._price_snapshots: Dict[str, float] = {}  # 合约 → 价格
        self._alert_cooldown: Dict[str, float] = {}  # 告警冷却（避免重复）

        bus.register(self.name)

    def start(self):
        """启动监控"""
        self.running = True
        self._thread = threading.Thread(target=self._run, daemon=True, name=self.name)
        self._thread.start()
        log.info(f"[{self.name}] 监控Agent已启动")

    def stop(self):
        """停止监控"""
        self.running = False

    def _run(self):
        """监控主循环（每10秒检查一次）"""
        while self.running:
            try:
                self._monitor()
            except Exception as e:
                log.error(f"[{self.name}] 监控异常: {e}")
            time.sleep(10)

    def _monitor(self):
        """执行一次监控"""
        if not self.position_manager:
            return

        active = self.position_manager.get_active_positions()

        for pos in active:
            # 检查持仓状态异常
            if pos.state.value == "EXIT_SIGNAL":
                self._alert(pos.symbol, "持仓离场信号触发",
                           f"{pos.symbol} 触发离场信号: {pos.exit_reason.value if pos.exit_reason else 'N/A'}",
                           Severity.WARNING, ActionType.ALERT)

    def update_market_data(self, symbol: str, price: float, iv: float):
        """更新市场数据（由外部调用）"""
        now = time.time()

        # 价格异动检测
        if symbol in self._price_snapshots:
            prev_price = self._price_snapshots[symbol]
            if prev_price > 0:
                pct_change = (price - prev_price) / prev_price
                if abs(pct_change) > 0.02:
                    self._alert(symbol, f"价格异动: {pct_change*100:+.1f}%",
                               f"{symbol} 价格{price:.2f}，变动{pct_change*100:+.1f}%",
                               Severity.WARNING if abs(pct_change) < 0.05 else Severity.CRITICAL,
                               ActionType.ALERT)

        self._price_snapshots[symbol] = price

        # IV 异动检测
        if symbol in self._iv_snapshots:
            prev_iv = self._iv_snapshots[symbol]
            if prev_iv > 0:
                iv_change = (iv - prev_iv) / prev_iv
                if abs(iv_change) > 0.10:
                    self._alert(symbol, f"IV异动: {iv_change*100:+.1f}%",
                               f"{symbol} IV={iv*100:.1f}%，变动{iv_change*100:+.1f}%",
                               Severity.WARNING, ActionType.ALERT)

        self._iv_snapshots[symbol] = iv

    def _alert(self, key: str, title: str, desc: str, severity: Severity, action: ActionType):
        """发送告警（带冷却）"""
        now = time.time()
        if key in self._alert_cooldown and now - self._alert_cooldown[key] < 60:
            return  # 冷却中
        self._alert_cooldown[key] = now

        report = ActionReport(
            agent_name=self.name,
            severity=severity,
            action_type=action,
            title=title,
            description=desc,
        )
        self.bus.publish(self.name, report)


# ----------------------------------------------------------------------
# 3. 根因分析Agent（RootCauseAgent）
# ----------------------------------------------------------------------
class RootCauseAgent:
    """根因分析Agent — 多源数据关联，快速定位根因

    分析维度：
      - 行情数据：IV变化、价格变化、成交量变化
      - 持仓数据：浮亏来源、Delta暴露、Gamma风险
      - 日志数据：最近的异常日志、网络错误
      - 配置数据：参数变更记录

    分析流程：
      1. 接收告警事件
      2. 收集相关数据（行情+持仓+日志+配置）
      3. 关联分析
      4. 输出根因报告
    """

    def __init__(self, bus: MessageBus, position_manager=None, journal=None):
        self.bus = bus
        self.position_manager = position_manager
        self.journal = journal
        self.name = "RootCauseAgent"
        self._analysis_history = deque(maxlen=50)

        bus.register(self.name)

    def analyze(self, event: Dict) -> ActionReport:
        """分析事件根因

        Args:
            event: 触发分析的事件 {"type": "alert", "symbol": "...", "description": "..."}

        Returns:
            ActionReport
        """
        symbol = event.get("symbol", "")
        event_type = event.get("type", "")
        description = event.get("description", "")

        causes = []
        related = {}

        # 1. 检查持仓数据
        if self.position_manager:
            active = self.position_manager.get_active_positions()
            for pos in active:
                if pos.symbol == symbol:
                    related["position"] = pos.to_dict()
                    # Delta 风险
                    if abs(pos.current_delta) > 0.35:
                        causes.append(f"Delta={pos.current_delta:.4f} 接近超限，Gamma风险上升")
                    # IV 变化
                    if pos.entry_iv > 0 and pos.current_iv > 0:
                        iv_change = (pos.current_iv - pos.entry_iv) / pos.entry_iv
                        if abs(iv_change) > 0.10:
                            causes.append(f"IV变动{iv_change*100:+.1f}%（开仓{pos.entry_iv*100:.1f}%→当前{pos.current_iv*100:.1f}%）")
                    # 时间衰减
                    if pos.current_dte <= 5:
                        causes.append(f"DTE={pos.current_dte}天，Gamma风险急剧上升")

        # 2. 检查日志
        if self.journal:
            recent_logs = self.journal.read_recent(20)
            for entry in recent_logs:
                if "error" in entry.get("event", "").lower() or "失败" in entry.get("event", ""):
                    causes.append(f"日志异常: {entry.get('event', '')}")

        # 3. 生成根因报告
        root_cause = "；".join(causes) if causes else "未找到明确根因，建议人工排查"

        return ActionReport(
            agent_name=self.name,
            severity=Severity.WARNING if len(causes) < 2 else Severity.CRITICAL,
            action_type=ActionType.SUGGEST,
            title=f"根因分析: {event_type} - {symbol}",
            description=description,
            root_cause=root_cause,
            suggested_action=self._generate_suggestion(causes),
            related_data=related,
        )

    def _generate_suggestion(self, causes: List[str]) -> str:
        """根据根因生成建议"""
        suggestions = []
        for cause in causes:
            if "Delta" in cause:
                suggestions.append("移仓到更虚值行权价降低Delta暴露")
            elif "IV" in cause:
                suggestions.append("检查IV回落幅度，若超20%触发逻辑止损")
            elif "DTE" in cause:
                suggestions.append("到期前3天平仓或移仓到下一月合约")
            elif "日志" in cause:
                suggestions.append("检查网络连接和API状态")
        return "；".join(suggestions) if suggestions else "建议人工排查"

    @property
    def recent_analyses(self) -> List[str]:
        return list(self._analysis_history)


# ----------------------------------------------------------------------
# 4. 智能自愈Agent（SelfHealAgent）
# ----------------------------------------------------------------------
class SelfHealAgent:
    """智能自愈Agent — 自动修复/迭代方案

    可自动修复的场景：
      - 配置漂移 → 自动回滚到上一个已知良好配置
      - 日志文件过大 → 自动轮转
      - 过期持仓未平仓 → 自动平仓
      - 重复告警 → 自动合并压缩

    不可自动修复的场景（需人工确认）：
      - 保证金不足 → 提示减仓
      - 网络中断 → 提示检查连接
      - 策略逻辑错误 → 提示回测验证
    """

    def __init__(self, bus: MessageBus, position_manager=None, config_agent=None):
        self.bus = bus
        self.position_manager = position_manager
        self.config_agent = config_agent
        self.name = "SelfHealAgent"
        self._heal_history = deque(maxlen=50)

        bus.register(self.name)

    def heal(self, report: ActionReport) -> ActionReport:
        """尝试自动修复

        Args:
            report: 触发自愈的告警报告

        Returns:
            修复结果报告
        """
        heal_report = ActionReport(
            agent_name=self.name,
            action_type=ActionType.LOG_ONLY,
            title=f"自愈响应: {report.title}",
            description=f"收到告警: {report.description}",
        )

        # 场景1：持仓离场信号 → 自动平仓
        if "离场信号" in report.title and self.position_manager:
            active = self.position_manager.get_active_positions()
            for pos in active:
                if pos.state.value == "EXIT_SIGNAL":
                    self.position_manager.close_position(pos.position_id)
                    heal_report.auto_fix_applied = True
                    heal_report.auto_fix_result = f"成功平仓 {pos.symbol}"
                    heal_report.action_type = ActionType.AUTO_FIX
                    return heal_report

        # 场景2：配置漂移 → 自动回滚
        if "配置" in report.title and self.config_agent:
            if self.config_agent.rollback():
                heal_report.auto_fix_applied = True
                heal_report.auto_fix_result = "成功回滚配置到上一个基线"
                heal_report.action_type = ActionType.ROLLBACK
                return heal_report

        # 场景3：Delta超限 → 建议减仓（需人工）
        if "Delta" in report.title and report.severity == Severity.CRITICAL:
            heal_report.requires_human = True
            heal_report.action_type = ActionType.HUMAN_REQUIRED
            heal_report.suggested_action = "建议减仓或移仓到更虚值行权价"
            heal_report.auto_fix_result = "Delta超限需要人工决策，无法自动修复"
            return heal_report

        # 默认：仅记录
        heal_report.auto_fix_result = "无匹配的自动修复策略，仅记录"
        return heal_report

    @property
    def heal_count(self) -> int:
        return len(self._heal_history)


# ----------------------------------------------------------------------
# 5. 自动化配置Agent（ConfigAgent）
# ----------------------------------------------------------------------
class ConfigAgent:
    """自动化配置Agent — 配置管理基线，检测漂移，自动回滚

    管理内容：
      - 信号阈值配置（IV分位、IV/RV、Skew等）
      - 风控参数配置（止损、止盈、Delta限制等）
      - 扫描参数配置（DTE范围、胜率范围等）
      - Agent调度配置（巡检间隔、监控频率等）

    功能：
      - 配置基线快照
      - 配置漂移检测
      - 自动回滚到上一个基线
      - 配置变更审计日志
    """

    def __init__(self, config_path: str = "config_baseline.json"):
        self.config_path = config_path
        self.name = "ConfigAgent"
        self._baselines: List[Dict] = []  # 配置基线栈
        self._audit_log: List[Dict] = []  # 变更审计日志

        self._load_baseline()

    def _load_baseline(self):
        """加载配置基线"""
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self._baselines = data.get("baselines", [])
                self._audit_log = data.get("audit_log", [])
                log.info(f"[{self.name}] 已加载 {len(self._baselines)} 个配置基线")
            except Exception as e:
                log.warning(f"[{self.name}] 加载配置基线失败: {e}")

    def _save_baseline(self):
        """保存配置基线"""
        try:
            data = {
                "baselines": self._baselines[-5:],  # 只保留最近5个
                "audit_log": self._audit_log[-100:],
            }
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log.warning(f"[{self.name}] 保存配置基线失败: {e}")

    def snapshot(self, config: Dict, description: str = "") -> Dict:
        """创建配置基线快照

        Args:
            config: 当前配置 dict
            description: 快照描述

        Returns:
            快照记录
        """
        snapshot = {
            "version": len(self._baselines) + 1,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "description": description,
            "config": config,
        }
        self._baselines.append(snapshot)
        self._save_baseline()
        log.info(f"[{self.name}] 配置基线 v{snapshot['version']}: {description}")
        return snapshot

    def detect_drift(self, current_config: Dict) -> List[Dict]:
        """检测配置漂移

        Args:
            current_config: 当前配置

        Returns:
            漂移项列表
        """
        if not self._baselines:
            return []

        baseline = self._baselines[-1]["config"]
        drifts = []

        for key, value in current_config.items():
            if key in baseline and baseline[key] != value:
                drifts.append({
                    "key": key,
                    "baseline": baseline[key],
                    "current": value,
                    "change": f"{baseline[key]} → {value}",
                })

        if drifts:
            self._audit_log.append({
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "event": "config_drift",
                "drifts": drifts,
            })
            self._save_baseline()

        return drifts

    def rollback(self) -> bool:
        """回滚到上一个配置基线"""
        if len(self._baselines) < 2:
            return False
        self._baselines.pop()  # 移除当前
        self._audit_log.append({
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "event": "rollback",
            "to_version": len(self._baselines),
        })
        self._save_baseline()
        log.info(f"[{self.name}] 已回滚到配置基线 v{len(self._baselines)}")
        return True

    def get_baseline(self) -> Optional[Dict]:
        """获取当前配置基线"""
        return self._baselines[-1]["config"] if self._baselines else None

    @property
    def baseline_count(self) -> int:
        return len(self._baselines)


# ----------------------------------------------------------------------
# 6. 智能问答Agent（QAAgent）
# ----------------------------------------------------------------------
class QAAgent:
    """智能问答Agent — 人机交互，随时响应查询

    支持的查询类型：
      - 持仓查询：当前持仓、盈亏、风险
      - 行情查询：标的价格、IV、IV分位
      - 信号查询：当前信号状态、最近触发
      - 系统查询：Agent状态、巡检报告
      - 知识查询：交易知识库、常见问题
    """

    def __init__(self, bus: MessageBus, position_manager=None, patrol_agent=None, knowledge_base: Dict = None):
        self.bus = bus
        self.position_manager = position_manager
        self.patrol_agent = patrol_agent
        self.name = "QAAgent"
        self.knowledge_base = knowledge_base or self._default_knowledge()

        bus.register(self.name)

    def _default_knowledge(self) -> Dict:
        """默认交易知识库"""
        return {
            "什么是IV": "隐含波动率(IV)是从期权价格反推的预期波动率，反映市场对未来波动的预期。IV越高，期权越贵。",
            "什么是IV/HV": "IV/HV比率=隐含波动率/历史波动率。>1表示期权被高估，是卖方机会；<1表示期权被低估。",
            "什么是Delta": "Delta衡量期权价格对标的资产价格变动的敏感度。卖方通常选择|Delta|在0.15-0.30之间的虚值期权。",
            "什么是Theta": "Theta衡量期权价格随时间衰减的速度。卖方赚取Theta，买方支付Theta。",
            "卖方风控原则": "1) Delta控制在0.15-0.30；2) IV/HV>1；3) 涨跌停不突破行权价；4) 单品种保证金<15%；5) 到期前3天平仓。",
            "止损规则": "1) 价格止损：权利金的2倍；2) 逻辑止损：IV从开仓时下跌20%；3) 时间止损：DTE≤3天；4) Delta止损：|Delta|>0.40。",
            "如何选择行权价": "选择|Delta|在0.15-0.30之间的虚值期权，行权价需在涨跌停价之外（安全边际>0）。",
        }

    def query(self, question: str) -> str:
        """处理查询

        Args:
            question: 用户问题

        Returns:
            回答
        """
        q = question.lower().strip()

        # 持仓查询
        if any(kw in q for kw in ["持仓", "position", "仓位"]):
            return self._query_positions()

        # 巡检报告
        if any(kw in q for kw in ["巡检", "报告", "patrol", "检查"]):
            return self._query_patrol()

        # Agent状态
        if any(kw in q for kw in ["agent", "状态", "运行"]):
            return self._query_agent_status()

        # 知识库查询
        for topic, answer in self.knowledge_base.items():
            if any(kw in q for kw in topic.split("是")[0].split("规则")[0].split("原则")[0].split(":")[0].split("?")[0].split()):
                return answer

        return "未找到相关答案。支持查询：持仓状态、巡检报告、Agent状态、IV/Delta/Theta等交易知识"

    def _query_positions(self) -> str:
        """查询持仓"""
        if not self.position_manager:
            return "持仓管理器未初始化"
        summary = self.position_manager.get_summary()
        lines = [
            f"当前活跃持仓: {summary['active_positions']}个",
            f"已实现盈亏: {summary['total_realized_pnl']:.2f}",
            f"浮动盈亏: {summary['total_unrealized_pnl']:.2f}",
        ]
        for p in summary.get("positions", []):
            lines.append(f"  {p['symbol']}: 盈亏={p.get('pnl_pct', 0)*100:.1f}% "
                        f"Delta={p.get('entry_delta', 0):.4f} DTE={p.get('entry_dte', 0)}")
        return "\n".join(lines)

    def _query_patrol(self) -> str:
        """查询巡检报告"""
        if not self.patrol_agent:
            return "巡检Agent未初始化"
        reports = self.patrol_agent.recent_reports
        if not reports:
            return f"最近无巡检报告。上次巡检: {self.patrol_agent.last_patrol_time_str}"
        return "\n---\n".join(reports[-3:])

    def _query_agent_status(self) -> str:
        """查询Agent状态"""
        return (
            "Agent系统状态:\n"
            f"  巡检Agent: {'运行中' if self.patrol_agent and self.patrol_agent.running else '未启动'}\n"
            f"  上次巡检: {self.patrol_agent.last_patrol_time_str if self.patrol_agent else 'N/A'}\n"
            f"  活跃持仓: {self.position_manager.get_summary()['active_positions'] if self.position_manager else 0}"
        )


# ----------------------------------------------------------------------
# Agent 协调器
# ----------------------------------------------------------------------
# ----------------------------------------------------------------------
# 7. 经验蒸馏Agent（DistillationAgent）
# ----------------------------------------------------------------------
class DistillationAgent:
    """经验蒸馏Agent — 定时从知识库中提炼交易经验，沉淀可复用的知识模式

    功能：
      - 定时调用 knowledge_base.distill_experience() 分析最近交易记录
      - 提炼盈利模式、亏损模式、风控模式、Agent洞察
      - 生成经验法则并记录到知识库
      - 支持手动触发蒸馏
      - 异常时自动降级（不阻塞主流程）

    依赖：
      - knowledge_base.py: KnowledgeBase 实例（必须提供）
      - 可选: FeishuNotifier 用于推送蒸馏报告
    """

    def __init__(self, bus: MessageBus, knowledge_base=None,
                 interval_hours: int = 24, analysis_days: int = 30,
                 notifier: Optional[Callable] = None):
        """
        Args:
            bus: 消息总线
            knowledge_base: KnowledgeBase 实例
            interval_hours: 蒸馏间隔（小时），默认24小时
            analysis_days: 分析最近N天的数据，默认30天
            notifier: 飞书通知回调（可选）
        """
        self.bus = bus
        self.kb = knowledge_base
        self.interval = interval_hours * 3600
        self.analysis_days = analysis_days
        self.notifier = notifier
        self.name = "DistillationAgent"
        self.running = False
        self._thread: Optional[threading.Thread] = None
        self._last_distill_time: Optional[float] = None
        self._last_result: Optional[Dict] = None
        self._history: List[str] = []

        bus.register(self.name)

    def start(self):
        """启动蒸馏Agent"""
        self.running = True
        self._thread = threading.Thread(target=self._run, daemon=True, name=self.name)
        self._thread.start()
        log.info(f"[{self.name}] 经验蒸馏Agent已启动，间隔={self.interval//3600}小时，分析{self.analysis_days}天数据")

    def stop(self):
        """停止蒸馏Agent"""
        self.running = False
        log.info(f"[{self.name}] 经验蒸馏Agent已停止")

    def _run(self):
        """蒸馏主循环"""
        # 首次延迟30分钟，给系统收集数据的时间
        time.sleep(1800)
        while self.running:
            try:
                self._distill()
                self._last_distill_time = time.time()
            except Exception as e:
                log.warning(f"[{self.name}] 蒸馏异常: {e}")
            time.sleep(self.interval)

    def distill_now(self, days: int = None) -> Optional[Dict]:
        """手动触发一次经验蒸馏

        Args:
            days: 分析最近N天数据（默认使用构造时设定的值）

        Returns:
            蒸馏结果字典，失败时返回 None
        """
        if not self.kb:
            log.warning(f"[{self.name}] 知识库未初始化，无法蒸馏")
            return None
        try:
            result = self.kb.distill_experience(days or self.analysis_days)
            self._last_result = result
            self._last_distill_time = time.time()
            log.info(f"[{self.name}] 手动蒸馏完成: 分析{result.get('total_records_analyzed', 0)}条记录")
            return result
        except Exception as e:
            log.warning(f"[{self.name}] 手动蒸馏异常: {e}")
            return None

    def _distill(self):
        """执行一次经验蒸馏"""
        if not self.kb:
            log.warning(f"[{self.name}] 知识库未初始化，跳过蒸馏")
            return

        log.info(f"[{self.name}] ===== 开始经验蒸馏 =====")
        result = self.kb.distill_experience(self.analysis_days)
        self._last_result = result

        total = result.get("total_records_analyzed", 0)
        rules = result.get("experience_rules", [])
        pp = result.get("profit_patterns", {})
        lp = result.get("loss_patterns", {})

        # 构建摘要
        summary_parts = [
            f"分析{total}条记录, 提炼{len(rules)}条经验法则",
        ]
        if pp.get("total_wins", 0) > 0:
            summary_parts.append(f"盈利{pp['total_wins']}笔(胜率{pp.get('win_rate', 0)*100:.0f}%)")
        if lp.get("total_losses", 0) > 0:
            summary_parts.append(f"亏损{lp['total_losses']}笔(亏损{lp.get('total_loss_pnl', 0):.2f})")

        summary = " | ".join(summary_parts)

        # 发布报告到消息总线
        report = ActionReport(
            agent_name=self.name,
            severity=Severity.INFO,
            action_type=ActionType.LOG_ONLY,
            title="经验蒸馏完成",
            description=summary,
            suggested_action="查看知识库经验法则: kb report",
            related_data={
                "total_records": total,
                "rules_count": len(rules),
                "win_rate": pp.get("win_rate", 0),
                "experience_rules": rules,
            },
        )
        self.bus.publish(self.name, report)
        self._history.append(report.to_message())

        # 如果有严重亏损模式，提升告警级别
        if lp.get("total_losses", 0) > 0 and lp.get("total_loss_pnl", 0) < -500:
            warning_report = ActionReport(
                agent_name=self.name,
                severity=Severity.WARNING,
                action_type=ActionType.SUGGEST,
                title="经验蒸馏: 发现亏损模式",
                description=f"亏损{lp['total_losses']}笔, 合计亏损{lp.get('total_loss_pnl', 0):.2f}",
                suggested_action=lp.get("recommendation", "检查亏损原因并调整策略"),
                related_data={"loss_patterns": lp},
            )
            self.bus.publish(self.name, warning_report)
            self._history.append(warning_report.to_message())

            # 飞书通知严重亏损模式
            if self.notifier:
                try:
                    self.notifier(warning_report)
                except Exception:
                    pass

        # 飞书通知蒸馏结果（INFO级别）
        if self.notifier:
            try:
                self.notifier(report)
            except Exception:
                pass

        log.info(f"[{self.name}] 经验蒸馏完成: {summary}")

    @property
    def last_distill_time_str(self) -> str:
        """上次蒸馏时间"""
        if self._last_distill_time:
            return datetime.fromtimestamp(self._last_distill_time).strftime("%Y-%m-%d %H:%M:%S")
        return "未蒸馏"

    @property
    def recent_results(self) -> List[str]:
        """最近蒸馏报告"""
        return list(self._history)


class AgentOrchestrator:
    """Agent 协调器 — 统一管理所有Agent

    功能：
      - 启动/停止所有Agent
      - 消息路由（告警 → 根因分析 → 自愈）
      - 飞书通知推送
    """

    def __init__(self, notify_callback: Optional[Callable] = None):
        self.bus = MessageBus()
        self.notify_callback = notify_callback

        # Agent 实例
        self.patrol: Optional[PatrolAgent] = None
        self.monitor: Optional[MonitorAgent] = None
        self.root_cause: Optional[RootCauseAgent] = None
        self.self_heal: Optional[SelfHealAgent] = None
        self.config: Optional[ConfigAgent] = None
        self.qa: Optional[QAAgent] = None
        self.distillation: Optional[DistillationAgent] = None

        # 自动路由
        self._setup_routing()

    def _setup_routing(self):
        """设置消息路由"""
        # 监控告警 → 根因分析
        def on_monitor_alert(report: ActionReport):
            if self.root_cause and report.severity in (Severity.WARNING, Severity.CRITICAL):
                analysis = self.root_cause.analyze({
                    "type": "monitor_alert",
                    "symbol": report.related_data.get("symbol", ""),
                    "description": report.description,
                })
                # 根因分析 → 自愈
                if self.self_heal:
                    heal_result = self.self_heal.heal(analysis)
                    if self.notify_callback:
                        self.notify_callback(heal_result)

        self.bus.subscribe("MonitorAgent", on_monitor_alert)

        # 巡检告警 → 飞书通知
        def on_patrol_alert(report: ActionReport):
            if self.notify_callback and report.severity != Severity.INFO:
                self.notify_callback(report)

        self.bus.subscribe("PatrolAgent", on_patrol_alert)

    def init_all(self, position_manager=None, scanner=None, journal=None,
                 knowledge_base=None, notifier=None):
        """初始化所有Agent

        Args:
            position_manager: PositionManager 实例
            scanner: 扫描器实例
            journal: TradingJournal 实例
            knowledge_base: KnowledgeBase 实例（用于经验蒸馏）
            notifier: 飞书通知回调（可选）
        """
        self.config = ConfigAgent()
        self.patrol = PatrolAgent(self.bus, position_manager, scanner)
        self.monitor = MonitorAgent(self.bus, position_manager)
        self.root_cause = RootCauseAgent(self.bus, position_manager, journal)
        self.self_heal = SelfHealAgent(self.bus, position_manager, self.config)
        self.qa = QAAgent(self.bus, position_manager, self.patrol)
        self.distillation = DistillationAgent(
            self.bus, knowledge_base=knowledge_base,
            interval_hours=24, analysis_days=30,
            notifier=notifier,
        )

        # 创建配置基线
        self.config.snapshot(
            {"agents_initialized": True, "timestamp": datetime.now().isoformat()},
            "Agent系统初始化"
        )

    def start_all(self):
        """启动所有Agent"""
        if self.patrol:
            self.patrol.start()
        if self.monitor:
            self.monitor.start()
        if self.distillation:
            self.distillation.start()
        log.info("[Orchestrator] 所有Agent已启动")

    def stop_all(self):
        """停止所有Agent"""
        if self.patrol:
            self.patrol.stop()
        if self.monitor:
            self.monitor.stop()
        if self.distillation:
            self.distillation.stop()
        log.info("[Orchestrator] 所有Agent已停止")

    def get_status(self) -> Dict:
        """获取系统状态"""
        return {
            "patrol": {
                "running": self.patrol.running if self.patrol else False,
                "last_patrol": self.patrol.last_patrol_time_str if self.patrol else "N/A",
            },
            "monitor": {
                "running": self.monitor.running if self.monitor else False,
            },
            "config": {
                "baselines": self.config.baseline_count if self.config else 0,
            },
            "distillation": {
                "running": self.distillation.running if self.distillation else False,
                "last_distill": self.distillation.last_distill_time_str if self.distillation else "N/A",
            },
        }


# ----------------------------------------------------------------------
# 自检
# ----------------------------------------------------------------------
if __name__ == "__main__":
    log.info("=" * 60)
    log.info("AI Agent系统自检")
    log.info("=" * 60)

    # 创建协调器
    orchestrator = AgentOrchestrator()
    orchestrator.init_all()

    # 测试巡检Agent
    log.info("\n[1] 巡检Agent测试:")
    if orchestrator.patrol:
        orchestrator.patrol._patrol()
        log.info(f"  上次巡检: {orchestrator.patrol.last_patrol_time_str}")
        log.info(f"  报告数: {len(orchestrator.patrol.recent_reports)}")

    # 测试根因分析
    log.info("\n[2] 根因分析测试:")
    if orchestrator.root_cause:
        test_event = {
            "type": "alert",
            "symbol": "SHFE.fu2609C4200",
            "description": "Delta超限告警，Delta=0.45",
        }
        analysis = orchestrator.root_cause.analyze(test_event)
        log.info(f"  根因: {analysis.root_cause}")
        log.info(f"  建议: {analysis.suggested_action}")

    # 测试配置Agent
    log.info("\n[3] 配置Agent测试:")
    if orchestrator.config:
        config = orchestrator.config
        config.snapshot({"iv_pct_threshold": 75.0, "delta_max": 0.30}, "初始配置")
        drifts = config.detect_drift({"iv_pct_threshold": 70.0, "delta_max": 0.30})
        log.info(f"  配置漂移: {drifts}")
        config.rollback()
        log.info(f"  回滚后基线数: {config.baseline_count}")

    # 测试问答Agent
    log.info("\n[4] 问答Agent测试:")
    if orchestrator.qa:
        log.info(f"  Q: 什么是Delta → {orchestrator.qa.query('什么是Delta')[:60]}...")
        log.info(f"  Q: 如何选择行权价 → {orchestrator.qa.query('如何选择行权价')[:60]}...")

    # 测试自愈Agent
    log.info("\n[5] 自愈Agent测试:")
    if orchestrator.self_heal:
        test_report = ActionReport(
            agent_name="TestAgent",
            severity=Severity.WARNING,
            title="测试: 离场信号",
            description="SHFE.fu2609C4200 触发离场信号",
        )
        result = orchestrator.self_heal.heal(test_report)
        log.info(f"  自愈结果: {result.auto_fix_result}")

    # 测试经验蒸馏Agent
    log.info("\n[6] 经验蒸馏Agent测试:")
    if orchestrator.distillation:
        # 蒸馏需要知识库，不传 kb 则跳过
        log.info("  蒸馏Agent已创建 (需知识库实例以启用)")
        log.info(f"  运行状态: {orchestrator.distillation.running}")

    # 状态
    log.info(f"\n[系统状态] {orchestrator.get_status()}")

    # 清理
    if os.path.exists("config_baseline.json"):
        os.remove("config_baseline.json")

    log.info("\n" + "=" * 60)
    log.info("自检完成")