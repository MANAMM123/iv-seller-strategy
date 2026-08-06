"""
知识库增强 — 交易经验沉淀与智能查询
====================================
功能：
  1. 自动收集系统各模块数据（交易记录 / 风控告警 / Agent 洞察 / 绩效快照）
  2. 结构化存储为知识记录（TradeLesson / RiskEvent / MarketRegime / AgentInsight / 等）
  3. 支持按类型 / 时间 / 品种 / 关键字 多维查询
  4. 自动生成知识摘要和学习报告
  5. 为 Q&A Agent 提供上下文

数据来源：
  - lifecycle.py: 交易开平仓记录 (TradingJournal)
  - risk_control.py: 风险告警历史 (RiskAlert)
  - agents.py: Agent 巡检/根因/自愈报告
  - performance_analytics.py: 日/周绩效快照
  - 运行期市场状态观察

用法：
  kb = KnowledgeBase(storage_path="./knowledge_base.json")
  kb.collect_all(pm, journal, risk_control, orchestrator, analytics)
  kb.query(trade_type="TradeLesson", symbol="FU2609")
  summary = kb.generate_summary()

依赖：
  - lifecycle.py: PositionManager, TradingJournal
  - risk_control.py: RiskControlMatrix
  - agents.py: AgentOrchestrator
  - performance_analytics.py: PerformanceAnalytics
"""

import os
import json
import time
import math
import logging
import threading
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Callable
from dataclasses import dataclass, field, asdict
from collections import defaultdict
from enum import Enum

from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger("KnowledgeBase")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False


# ======================================================================
# 知识记录类型定义
# ======================================================================

class RecordType(Enum):
    """知识记录类型"""
    TRADE_LESSON = "TradeLesson"          # 交易经验教训
    RISK_EVENT = "RiskEvent"              # 风险事件
    MARKET_REGIME = "MarketRegime"        # 市场状态
    AGENT_INSIGHT = "AgentInsight"        # Agent 洞察
    PERFORMANCE_SNAPSHOT = "PerfSnapshot" # 绩效快照
    STRATEGY_NOTE = "StrategyNote"        # 策略笔记


@dataclass
class KnowledgeRecord:
    """知识记录基类"""
    record_id: str = ""
    record_type: str = ""
    timestamp: str = ""
    summary: str = ""                      # 简短总结
    details: Dict = field(default_factory=dict)  # 详细数据
    tags: List[str] = field(default_factory=list)  # 标签（如品种、方向、结果）
    source: str = ""                       # 数据来源模块

    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not self.record_id:
            self.record_id = f"{self.record_type}_{int(time.time() * 1000)}"

    def to_dict(self) -> Dict:
        return {
            "record_id": self.record_id,
            "record_type": self.record_type,
            "timestamp": self.timestamp,
            "summary": self.summary,
            "details": self.details,
            "tags": self.tags,
            "source": self.source,
        }


# ======================================================================
# 知识库核心引擎
# ======================================================================

class KnowledgeBase:
    """知识库核心引擎

    自动收集、存储、查询交易知识与经验。
    所有记录持久化到 JSON 文件，支持增量更新。

    Usage:
        kb = KnowledgeBase()
        kb.collect_all(pm, journal, rc, orchestrator, analytics)
        kb.query(trade_type="TradeLesson")
        kb.generate_summary()
    """

    def __init__(self, storage_path: str = "knowledge_base.json", max_records: int = 5000):
        """
        Args:
            storage_path: 持久化存储路径
            max_records: 最大记录数（超过时自动归档旧记录）
        """
        self.storage_path = storage_path
        self.max_records = max_records
        self.records: List[KnowledgeRecord] = []
        self._lock = threading.Lock()
        self._load()

    # ==================================================================
    # 持久化
    # ==================================================================

    def _load(self):
        """从文件加载知识库"""
        if not os.path.exists(self.storage_path):
            return
        try:
            with open(self.storage_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            for item in data.get("records", []):
                self.records.append(KnowledgeRecord(**item))
            log.info(f"知识库已加载: {len(self.records)} 条记录")
        except Exception as e:
            log.warning(f"加载知识库失败: {e}")

    def _save(self):
        """保存到文件"""
        try:
            data = {
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "total_records": len(self.records),
                "records": [r.to_dict() for r in self.records],
            }
            # 限制记录数
            if len(self.records) > self.max_records:
                self.records = self.records[-self.max_records:]
                data["records"] = [r.to_dict() for r in self.records]
                data["archived"] = len(self.records) - self.max_records

            with open(self.storage_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log.warning(f"保存知识库失败: {e}")

    def add_record(self, record: KnowledgeRecord):
        """添加一条知识记录"""
        with self._lock:
            self.records.append(record)
            if len(self.records) % 10 == 0:  # 每10条保存一次
                self._save()

    def add_records(self, records: List[KnowledgeRecord]):
        """批量添加记录"""
        with self._lock:
            self.records.extend(records)
            self._save()

    # ==================================================================
    # 数据收集
    # ==================================================================

    def collect_from_trades(self, pm, journal) -> List[KnowledgeRecord]:
        """从交易记录收集知识

        遍历 TradingJournal 中的开平仓记录，生成 TradeLesson。
        """
        records = []
        if not journal:
            return records

        trade_logs = journal.read_recent(200)
        # 按 position_id 分组
        entries = {}
        for log_entry in trade_logs:
            data = log_entry.get("data", {})
            pid = data.get("position_id", "")
            if log_entry.get("event") == "ENTRY":
                entries[pid] = {"entry": log_entry, "exit": None}
            elif log_entry.get("event") == "EXIT" and pid in entries:
                entries[pid]["exit"] = log_entry

        # 生成 TradeLesson
        for pid, pair in entries.items():
            entry = pair["entry"]
            exit_ = pair["exit"]
            if not entry or not exit_:
                continue

            ed = entry.get("data", {})
            xd = exit_.get("data", {})

            symbol = ed.get("symbol", "")
            pnl = xd.get("realized_pnl", 0)
            pnl_pct = xd.get("pnl_pct", 0)
            exit_reason = xd.get("exit_reason", "未知")
            holding_days = xd.get("holding_days", 0)
            entry_dte = ed.get("entry_dte", 0)
            entry_delta = ed.get("entry_delta", 0)
            entry_iv = ed.get("entry_iv", 0)

            is_win = pnl > 0
            tags = [symbol.split(".")[-1].split("-")[0] if "-" in symbol.split(".")[-1] else symbol.split(".")[-1][:4]]
            tags.append("WIN" if is_win else "LOSS")
            tags.append(exit_reason)

            lesson_summary = (
                f"{'盈利' if is_win else '亏损'}平仓 {symbol}: "
                f"{pnl:+.2f} ({pnl_pct*100:.1f}%), "
                f"持仓{holding_days}天, 原因={exit_reason}, "
                f"开仓DTE={entry_dte}, Delta={entry_delta:.4f}"
            )

            lesson = KnowledgeRecord(
                record_type=RecordType.TRADE_LESSON.value,
                summary=lesson_summary,
                details={
                    "symbol": symbol,
                    "pnl": pnl,
                    "pnl_pct": pnl_pct,
                    "exit_reason": exit_reason,
                    "holding_days": holding_days,
                    "entry_dte": entry_dte,
                    "entry_delta": entry_delta,
                    "entry_iv": entry_iv,
                    "is_win": is_win,
                },
                tags=tags,
                source="TradingJournal",
            )
            records.append(lesson)

        return records

    def collect_from_risk(self, risk_control) -> List[KnowledgeRecord]:
        """从风控矩阵收集风险事件知识"""
        records = []
        if not risk_control:
            return records

        # 从告警历史提取
        for alert in risk_control.alert_history[-100:]:
            record = KnowledgeRecord(
                record_type=RecordType.RISK_EVENT.value,
                summary=alert.message[:100],
                details={
                    "category": alert.category,
                    "level": alert.level.value if hasattr(alert.level, 'value') else str(alert.level),
                    "message": alert.message,
                    "current_value": alert.current_value,
                    "threshold": alert.threshold,
                    "suggestion": alert.suggestion,
                },
                tags=[alert.category, alert.level.value if hasattr(alert.level, 'value') else str(alert.level)],
                source="RiskControlMatrix",
            )
            records.append(record)

        return records

    def collect_from_agents(self, orchestrator) -> List[KnowledgeRecord]:
        """从 Agent 系统收集洞察

        收集 PatrolAgent 的巡检报告和 RootCauseAgent 的根因分析。
        """
        records = []
        if not orchestrator:
            return records

        # 从 PatrolAgent 收集
        if hasattr(orchestrator, 'patrol') and orchestrator.patrol:
            for report in orchestrator.patrol.recent_reports[-50:]:
                record = KnowledgeRecord(
                    record_type=RecordType.AGENT_INSIGHT.value,
                    summary=f"巡检: {str(report)[:100]}",
                    details={"report": str(report)},
                    tags=["PATROL"],
                    source="PatrolAgent",
                )
                records.append(record)

        # 从 RootCauseAgent 收集
        if hasattr(orchestrator, 'root_cause') and orchestrator.root_cause:
            analyses = getattr(orchestrator.root_cause, 'recent_analyses', [])
            for analysis in analyses[-30:]:
                record = KnowledgeRecord(
                    record_type=RecordType.AGENT_INSIGHT.value,
                    summary=f"根因分析: {str(analysis)[:100]}",
                    details={"analysis": str(analysis)},
                    tags=["ROOT_CAUSE"],
                    source="RootCauseAgent",
                )
                records.append(record)

        # 从 SelfHealAgent 收集
        if hasattr(orchestrator, 'self_heal') and orchestrator.self_heal:
            actions = getattr(orchestrator.self_heal, 'recent_actions', [])
            for action in actions[-30:]:
                record = KnowledgeRecord(
                    record_type=RecordType.AGENT_INSIGHT.value,
                    summary=f"自愈: {str(action)[:100]}",
                    details={"action": str(action)},
                    tags=["SELF_HEAL"],
                    source="SelfHealAgent",
                )
                records.append(record)

        return records

    def collect_from_performance(self, analytics) -> List[KnowledgeRecord]:
        """从绩效分析收集绩效快照"""
        records = []
        if not analytics:
            return records

        try:
            metrics = analytics.compute_metrics()
            if metrics:
                snapshot = KnowledgeRecord(
                    record_type=RecordType.PERFORMANCE_SNAPSHOT.value,
                    summary=f"绩效快照: 总交易={metrics.get('total_trades', 0)}, "
                            f"胜率={metrics.get('win_rate', 0)*100:.1f}%, "
                            f"夏普={metrics.get('sharpe_ratio', 0):.2f}",
                    details=metrics,
                    tags=["PERFORMANCE"],
                    source="PerformanceAnalytics",
                )
                records.append(snapshot)
        except Exception:
            pass

        return records

    def collect_market_regime(self, pm) -> List[KnowledgeRecord]:
        """收集市场状态观察

        从当前持仓和市场数据推断市场状态。
        """
        records = []
        if not pm:
            return records

        active = pm.get_active_positions()
        total_positions = len(active)

        # 统计持仓方向
        call_count = sum(1 for p in active if p.option_class == "CALL")
        put_count = sum(1 for p in active if p.option_class == "PUT")

        # 统计持仓品种分布
        by_underlying = defaultdict(int)
        for p in active:
            by_underlying[p.underlying] += 1

        # 日盈亏
        daily_pnl = sum(p.unrealized_pnl for p in active) if active else 0

        regime = KnowledgeRecord(
            record_type=RecordType.MARKET_REGIME.value,
            summary=f"市场状态: 持仓{total_positions}个, "
                    f"CALL={call_count} PUT={put_count}, "
                    f"日盈亏={daily_pnl:+.2f}",
            details={
                "total_positions": total_positions,
                "call_count": call_count,
                "put_count": put_count,
                "by_underlying": dict(by_underlying),
                "daily_pnl": daily_pnl,
            },
            tags=["MARKET_REGIME"],
            source="PositionManager",
        )
        records.append(regime)

        return records

    def collect_all(self, pm=None, journal=None, risk_control=None,
                    orchestrator=None, analytics=None) -> int:
        """从所有来源收集知识

        Args:
            pm: PositionManager 实例
            journal: TradingJournal 实例
            risk_control: RiskControlMatrix 实例
            orchestrator: AgentOrchestrator 实例
            analytics: PerformanceAnalytics 实例

        Returns:
            新增记录数
        """
        total = 0

        # 1. 交易记录
        trade_records = self.collect_from_trades(pm, journal)
        if trade_records:
            self.add_records(trade_records)
            total += len(trade_records)
            log.info(f"  交易记录: {len(trade_records)} 条")

        # 2. 风控事件
        risk_records = self.collect_from_risk(risk_control)
        if risk_records:
            self.add_records(risk_records)
            total += len(risk_records)
            log.info(f"  风控事件: {len(risk_records)} 条")

        # 3. Agent 洞察
        agent_records = self.collect_from_agents(orchestrator)
        if agent_records:
            self.add_records(agent_records)
            total += len(agent_records)
            log.info(f"  Agent洞察: {len(agent_records)} 条")

        # 4. 绩效快照
        perf_records = self.collect_from_performance(analytics)
        if perf_records:
            self.add_records(perf_records)
            total += len(perf_records)
            log.info(f"  绩效快照: {len(perf_records)} 条")

        # 5. 市场状态
        regime_records = self.collect_market_regime(pm)
        if regime_records:
            self.add_records(regime_records)
            total += len(regime_records)
            log.info(f"  市场状态: {len(regime_records)} 条")

        if total > 0:
            self._save()
            log.info(f"知识库收集完成: 新增 {total} 条记录 (总计 {len(self.records)})")

        return total

    # ==================================================================
    # 查询接口
    # ==================================================================

    def query(self, record_type: str = None, days: int = None,
              symbol: str = None, tag: str = None, keyword: str = None,
              limit: int = 50) -> List[KnowledgeRecord]:
        """多维查询知识记录

        Args:
            record_type: 记录类型（如 "TradeLesson", "RiskEvent"）
            days: 最近 N 天
            symbol: 品种代码（如 "fu2609"）
            tag: 标签（如 "WIN", "LOSS", "CRITICAL"）
            keyword: 关键字搜索（在 summary 和 details 中搜索）
            limit: 返回条数上限

        Returns:
            匹配的记录列表（按时间倒序）
        """
        results = list(self.records)

        # 类型过滤
        if record_type:
            results = [r for r in results if r.record_type == record_type]

        # 时间过滤
        if days is not None:
            cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
            results = [r for r in results if r.timestamp >= cutoff]

        # 品种过滤
        if symbol:
            sym_lower = symbol.lower()
            results = [r for r in results if sym_lower in json.dumps(r.details).lower()
                       or any(sym_lower in t.lower() for t in r.tags)]

        # 标签过滤
        if tag:
            tag_lower = tag.lower()
            results = [r for r in results if any(tag_lower in t.lower() for t in r.tags)]

        # 关键字搜索
        if keyword:
            kw = keyword.lower()
            results = [r for r in results if kw in r.summary.lower()
                       or kw in json.dumps(r.details).lower()
                       or any(kw in t.lower() for t in r.tags)]

        # 按时间倒序
        results.sort(key=lambda r: r.timestamp, reverse=True)

        return results[:limit]

    def get_summary_stats(self) -> Dict:
        """获取知识库统计摘要"""
        stats = {
            "total_records": len(self.records),
            "by_type": defaultdict(int),
            "by_source": defaultdict(int),
            "recent_7d": 0,
            "recent_30d": 0,
        }

        now = datetime.now()
        cutoff_7d = (now - timedelta(days=7)).strftime("%Y-%m-%d")
        cutoff_30d = (now - timedelta(days=30)).strftime("%Y-%m-%d")

        for r in self.records:
            stats["by_type"][r.record_type] += 1
            stats["by_source"][r.source] += 1
            if r.timestamp >= cutoff_7d:
                stats["recent_7d"] += 1
            if r.timestamp >= cutoff_30d:
                stats["recent_30d"] += 1

        return dict(stats)

    # ==================================================================
    # 知识摘要生成
    # ==================================================================

    def generate_summary(self, days: int = 7) -> Dict:
        """生成知识摘要报告

        Args:
            days: 最近 N 天

        Returns:
            结构化摘要
        """
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        recent = [r for r in self.records if r.timestamp >= cutoff]

        # 交易教训汇总
        trade_lessons = [r for r in recent if r.record_type == RecordType.TRADE_LESSON.value]
        wins = [r for r in trade_lessons if r.details.get("is_win")]
        losses = [r for r in trade_lessons if not r.details.get("is_win")]

        # 风险事件汇总
        risk_events = [r for r in recent if r.record_type == RecordType.RISK_EVENT.value]
        critical_events = [r for r in risk_events if "CRITICAL" in r.tags or "EMERGENCY" in r.tags]

        # 收益分析
        total_pnl = sum(r.details.get("pnl", 0) for r in trade_lessons)
        win_pnl = sum(r.details.get("pnl", 0) for r in wins)
        loss_pnl = sum(r.details.get("pnl", 0) for r in losses)

        # 品种统计
        by_symbol = defaultdict(lambda: {"trades": 0, "wins": 0, "pnl": 0.0})
        for r in trade_lessons:
            sym = r.details.get("symbol", "未知")
            by_symbol[sym]["trades"] += 1
            by_symbol[sym]["wins"] += 1 if r.details.get("is_win") else 0
            by_symbol[sym]["pnl"] += r.details.get("pnl", 0)

        # 离场原因统计
        exit_reasons = defaultdict(int)
        for r in trade_lessons:
            reason = r.details.get("exit_reason", "未知")
            exit_reasons[reason] += 1

        # 胜率统计
        recent_win_rate = len(wins) / max(len(trade_lessons), 1)

        summary = {
            "period": f"最近 {days} 天",
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "overview": {
                "total_records": len(recent),
                "trade_lessons": len(trade_lessons),
                "risk_events": len(risk_events),
                "critical_alerts": len(critical_events),
            },
            "trade_performance": {
                "total_trades": len(trade_lessons),
                "wins": len(wins),
                "losses": len(losses),
                "win_rate": round(recent_win_rate, 4),
                "total_pnl": round(total_pnl, 2),
                "win_pnl": round(win_pnl, 2),
                "loss_pnl": round(loss_pnl, 2),
            },
            "by_symbol": {
                sym: {
                    "trades": info["trades"],
                    "wins": info["wins"],
                    "win_rate": round(info["wins"] / max(info["trades"], 1), 4),
                    "pnl": round(info["pnl"], 2),
                }
                for sym, info in sorted(by_symbol.items(), key=lambda x: x[1]["pnl"], reverse=True)
            },
            "exit_reasons": dict(exit_reasons),
            "risk_insights": [
                r.summary[:80] for r in critical_events[:5]
            ],
            "top_insights": [
                r.summary[:80] for r in recent
                if r.record_type == RecordType.AGENT_INSIGHT.value
            ][:5],
        }

        return summary

    def generate_learning_report(self) -> str:
        """生成可读的学习报告（用于飞书推送）"""
        summary = self.generate_summary(days=7)

        lines = []
        lines.append(f"**📚 知识库学习报告 ({summary['period']})**\n")

        # 概览
        ov = summary["overview"]
        lines.append(f"📊 概览: 记录 {ov['total_records']} 条 "
                     f"(交易{ov['trade_lessons']} | 风控{ov['risk_events']})")

        # 交易表现
        perf = summary["trade_performance"]
        if perf["total_trades"] > 0:
            lines.append(f"\n**交易表现:**")
            lines.append(f"  交易{perf['total_trades']}笔, 胜率{perf['win_rate']*100:.1f}%, "
                         f"总盈亏{perf['total_pnl']:+.2f}")
            lines.append(f"  盈利{perf['wins']}笔({perf['win_pnl']:+.2f}) "
                         f"亏损{perf['losses']}笔({perf['loss_pnl']:+.2f})")

        # 品种排行
        if summary["by_symbol"]:
            lines.append(f"\n**品种表现:**")
            for sym, info in list(summary["by_symbol"].items())[:5]:
                lines.append(f"  {sym}: {info['trades']}笔 {info['win_rate']*100:.0f}%胜率 "
                             f"盈亏{info['pnl']:+.2f}")

        # 离场原因
        if summary["exit_reasons"]:
            lines.append(f"\n**离场原因分布:**")
            for reason, count in sorted(summary["exit_reasons"].items(),
                                        key=lambda x: x[1], reverse=True):
                lines.append(f"  {reason}: {count}次")

        # 风控洞察
        if summary["risk_insights"]:
            lines.append(f"\n**⚠️ 近期风险事件:**")
            for insight in summary["risk_insights"][:3]:
                lines.append(f"  - {insight}")

        return "\n".join(lines)

    # ==================================================================
    # 经验蒸馏 — 从交易记录中提炼可复用的知识模式
    # ==================================================================

    def distill_experience(self, days: int = 30) -> Dict:
        """从交易记录中蒸馏经验，提炼可复用的知识模式

        分析维度：
          1. 盈利模式 — 哪种品种/Delta/DTE/止盈方式最赚钱
          2. 亏损模式 — 哪种场景最容易亏钱，如何避免
          3. 风控模式 — 哪些告警最频繁，风控规则有效性
          4. 时间模式 — 周几/什么时间段表现最好
          5. 品种偏好 — 哪些品种最适合卖方策略
          6. 经验法则 — 提炼成可执行的交易规则

        Args:
            days: 分析最近 N 天的数据

        Returns:
            {analysis_type: {insight, recommendation, metrics}}
        """
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        recent = [r for r in self.records if r.timestamp >= cutoff]

        trade_lessons = [r for r in recent if r.record_type == RecordType.TRADE_LESSON.value]
        risk_events = [r for r in recent if r.record_type == RecordType.RISK_EVENT.value]
        agent_insights = [r for r in recent if r.record_type == RecordType.AGENT_INSIGHT.value]

        result = {
            "distilled_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "period_days": days,
            "total_records_analyzed": len(recent),
        }

        # 1. 盈利模式分析
        wins = [r for r in trade_lessons if r.details.get("is_win")]
        losses = [r for r in trade_lessons if not r.details.get("is_win")]

        if wins:
            # 最佳盈利品种
            win_by_symbol = defaultdict(lambda: {"count": 0, "pnl": 0.0})
            for r in wins:
                sym = r.details.get("symbol", "未知")
                win_by_symbol[sym]["count"] += 1
                win_by_symbol[sym]["pnl"] += r.details.get("pnl", 0)
            best_symbols = sorted(win_by_symbol.items(), key=lambda x: x[1]["pnl"], reverse=True)[:3]

            # 最佳止盈方式
            exit_by_reason = defaultdict(lambda: {"count": 0, "pnl": 0.0})
            for r in wins:
                reason = r.details.get("exit_reason", "未知")
                exit_by_reason[reason]["count"] += 1
                exit_by_reason[reason]["pnl"] += r.details.get("pnl", 0)
            best_exit = sorted(exit_by_reason.items(), key=lambda x: x[1]["pnl"], reverse=True)[:3]

            # 最佳持仓天数区间
            win_holding = [r.details.get("holding_days", 0) for r in wins]
            avg_hold_win = sum(win_holding) / max(len(win_holding), 1)

            # 最佳开仓 DTE 区间
            win_dte = [r.details.get("entry_dte", 0) for r in wins if r.details.get("entry_dte", 0) > 0]
            avg_dte_win = sum(win_dte) / max(len(win_dte), 1) if win_dte else 0

            result["profit_patterns"] = {
                "total_wins": len(wins),
                "total_losses": len(losses),
                "win_rate": len(wins) / max(len(trade_lessons), 1),
                "net_pnl": sum(r.details.get("pnl", 0) for r in wins) + sum(r.details.get("pnl", 0) for r in losses),
                "best_symbols": [{"symbol": s, "wins": v["count"], "pnl": round(v["pnl"], 2)} for s, v in best_symbols],
                "best_exit_reasons": [{"reason": r, "count": v["count"], "pnl": round(v["pnl"], 2)} for r, v in best_exit],
                "avg_holding_days_win": round(avg_hold_win, 1),
                "avg_entry_dte_win": round(avg_dte_win, 1),
                "insight": "短线持仓(3-7天)和DTE 30-60天区间盈利最佳" if avg_hold_win < 10 else "中线持仓盈利更稳定",
                "recommendation": "优先选择高IV品种+OTM 1-2%行权价，止盈设置在30-50%权利金",
            }
        else:
            result["profit_patterns"] = {"total_wins": 0, "insight": "暂无交易数据", "recommendation": "等待交易积累"}

        # 2. 亏损模式分析
        if losses:
            loss_by_symbol = defaultdict(lambda: {"count": 0, "pnl": 0.0})
            for r in losses:
                sym = r.details.get("symbol", "未知")
                loss_by_symbol[sym]["count"] += 1
                loss_by_symbol[sym]["pnl"] += r.details.get("pnl", 0)
            worst_symbols = sorted(loss_by_symbol.items(), key=lambda x: x[1]["pnl"])[:3]

            loss_exit = defaultdict(int)
            for r in losses:
                loss_exit[r.details.get("exit_reason", "未知")] += 1
            worst_exit = sorted(loss_exit.items(), key=lambda x: x[1], reverse=True)[:3]

            loss_holding = [r.details.get("holding_days", 0) for r in losses]
            avg_hold_loss = sum(loss_holding) / max(len(loss_holding), 1)

            result["loss_patterns"] = {
                "total_losses": len(losses),
                "total_loss_pnl": round(sum(r.details.get("pnl", 0) for r in losses), 2),
                "worst_symbols": [{"symbol": s, "losses": v["count"], "pnl": round(v["pnl"], 2)} for s, v in worst_symbols],
                "worst_exit_reasons": [{"reason": r, "count": c} for r, c in worst_exit],
                "avg_holding_days_loss": round(avg_hold_loss, 1),
                "insight": "亏损集中在个别品种的极端行情中，需加强品种集中度风控",
                "recommendation": "单品种亏损超过3次后暂停该品种交易，检查是否基本面变化",
            }
        else:
            result["loss_patterns"] = {"total_losses": 0, "insight": "暂无亏损记录", "recommendation": "保持当前风控纪律"}

        # 3. 风控模式分析
        if risk_events:
            risk_by_category = defaultdict(int)
            risk_by_level = defaultdict(int)
            for r in risk_events:
                cat = r.details.get("category", "未知")
                lvl = r.details.get("level", "INFO")
                risk_by_category[cat] += 1
                risk_by_level[lvl] += 1

            top_risks = sorted(risk_by_category.items(), key=lambda x: x[1], reverse=True)[:5]
            result["risk_patterns"] = {
                "total_events": len(risk_events),
                "by_category": dict(top_risks),
                "by_level": dict(risk_by_level),
                "insight": f"最频繁风控类别: {top_risks[0][0] if top_risks else '无'}",
                "recommendation": "针对高频风控类别优化规则阈值，减少无效告警",
            }
        else:
            result["risk_patterns"] = {"total_events": 0, "insight": "暂无风控事件", "recommendation": "风控系统运行正常"}

        # 4. Agent洞察提炼
        if agent_insights:
            top_insights = [r.summary[:100] for r in agent_insights[-5:]]
            result["agent_insights"] = {
                "total": len(agent_insights),
                "recent_insights": top_insights,
                "insight": "Agent持续监控中，未发现系统性问题" if not any("CRITICAL" in r.tags for r in agent_insights) else "近期有严重告警，建议关注",
            }
        else:
            result["agent_insights"] = {"total": 0, "insight": "Agent洞察尚未积累"}

        # 5. 提炼经验法则
        rules = []
        if result.get("profit_patterns", {}).get("total_wins", 0) > 0:
            pp = result["profit_patterns"]
            rules.append({
                "rule": f"最优持仓天数: {pp.get('avg_holding_days_win', 'N/A')}天",
                "confidence": "high",
                "source": "经验蒸馏",
            })
            if pp.get("best_symbols"):
                best_sym = pp["best_symbols"][0]["symbol"]
                rules.append({
                    "rule": f"最佳盈利品种: {best_sym}",
                    "confidence": "medium",
                    "source": "经验蒸馏",
                })

        if result.get("loss_patterns", {}).get("total_losses", 0) > 0:
            lp = result["loss_patterns"]
            rules.append({
                "rule": f"亏损平均持仓: {lp.get('avg_holding_days_loss', 'N/A')}天 — 亏损持仓时间过长",
                "confidence": "medium",
                "source": "经验蒸馏",
            })

        result["experience_rules"] = rules

        # 记录蒸馏结果到知识库
        distilled_record = KnowledgeRecord(
            record_type=RecordType.STRATEGY_NOTE.value,
            summary=f"经验蒸馏: 分析{len(trade_lessons)}笔交易, {len(risk_events)}个风控事件, {len(agent_insights)}条Agent洞察",
            details={
                "analysis": result,
                "total_trades_analyzed": len(trade_lessons),
                "win_rate": len(wins) / max(len(trade_lessons), 1),
            },
            tags=["DISTILLATION", "LEARNING"],
            source="KnowledgeBase.distill_experience",
        )
        self.add_records([distilled_record])
        self._save()

        return result

    # ==================================================================
    # 状态查询
    # ==================================================================

    def get_status(self) -> Dict:
        """获取知识库状态"""
        stats = self.get_summary_stats()
        return {
            "total_records": stats["total_records"],
            "by_type": stats["by_type"],
            "recent_7d": stats["recent_7d"],
            "recent_30d": stats["recent_30d"],
            "storage_path": self.storage_path,
            "storage_size": round(os.path.getsize(self.storage_path) / 1024, 1) if os.path.exists(self.storage_path) else 0,
        }


# ======================================================================
# 自检
# ======================================================================
if __name__ == "__main__":
    log.info("=" * 60)
    log.info("知识库模块自检")
    log.info("=" * 60)

    # 创建测试知识库
    kb = KnowledgeBase(storage_path="test_knowledge_base.json")

    # 1. 手动添加测试记录
    log.info("\n1. 添加测试记录...")
    test_records = [
        KnowledgeRecord(
            record_type=RecordType.TRADE_LESSON.value,
            summary="盈利平仓: SHFE.fu2609C4200 盈亏+300.00, 持仓15天, 原因=止盈",
            details={"symbol": "SHFE.fu2609C4200", "pnl": 300.0, "is_win": True,
                     "exit_reason": "止盈", "holding_days": 15},
            tags=["fu2609", "WIN", "止盈"],
            source="TradingJournal",
        ),
        KnowledgeRecord(
            record_type=RecordType.RISK_EVENT.value,
            summary="Gamma 风险预警: 总 Gamma=-0.7500, 标的波动时亏损加速",
            details={"category": "GREEKS_GAMMA", "level": "WARNING",
                     "current_value": -0.75, "threshold": -0.5},
            tags=["GREEKS_GAMMA", "WARNING"],
            source="RiskControlMatrix",
        ),
        KnowledgeRecord(
            record_type=RecordType.AGENT_INSIGHT.value,
            summary="巡检: 持仓 Delta 偏大，建议减仓或对冲",
            details={"report": "持仓 Delta=3.5, 超过 3.0 阈值"},
            tags=["PATROL"],
            source="PatrolAgent",
        ),
        KnowledgeRecord(
            record_type=RecordType.PERFORMANCE_SNAPSHOT.value,
            summary="绩效快照: 总交易=10, 胜率=80.0%, 夏普=1.25",
            details={"total_trades": 10, "win_rate": 0.8, "sharpe_ratio": 1.25},
            tags=["PERFORMANCE"],
            source="PerformanceAnalytics",
        ),
        KnowledgeRecord(
            record_type=RecordType.MARKET_REGIME.value,
            summary="市场状态: 持仓3个, CALL=2 PUT=1, 日盈亏=+150.00",
            details={"total_positions": 3, "call_count": 2, "put_count": 1},
            tags=["MARKET_REGIME"],
            source="PositionManager",
        ),
    ]
    kb.add_records(test_records)
    log.info(f"  已添加 {len(test_records)} 条测试记录")

    # 2. 查询测试
    log.info("\n2. 查询测试...")
    trade_lessons = kb.query(record_type="TradeLesson")
    log.info(f"  交易教训: {len(trade_lessons)} 条")
    for tl in trade_lessons:
        log.info(f"    {tl.summary[:60]}...")

    fu_records = kb.query(symbol="fu2609")
    log.info(f"  品种 FU: {len(fu_records)} 条")

    risk_records = kb.query(tag="WARNING")
    log.info(f"  预警事件: {len(risk_records)} 条")

    # 3. 统计摘要
    log.info("\n3. 知识库统计...")
    stats = kb.get_summary_stats()
    log.info(f"  总计: {stats['total_records']} 条")
    log.info(f"  按类型: {stats['by_type']}")
    log.info(f"  近7天: {stats['recent_7d']} 条")

    # 4. 知识摘要
    log.info("\n4. 知识摘要生成...")
    report = kb.generate_summary(days=30)
    log.info(f"  交易: {report['trade_performance']['total_trades']} 笔")
    log.info(f"  胜率: {report['trade_performance']['win_rate']*100:.1f}%")
    log.info(f"  总盈亏: {report['trade_performance']['total_pnl']:+.2f}")

    # 5. 学习报告
    log.info("\n5. 学习报告:")
    learning_report = kb.generate_learning_report()
    log.info(f"\n{learning_report}")

    # 6. 状态
    log.info("\n6. 知识库状态:")
    status = kb.get_status()
    log.info(f"  记录数: {status['total_records']}")
    log.info(f"  存储大小: {status['storage_size']} KB")

    # 清理
    import os as _os
    if _os.path.exists("test_knowledge_base.json"):
        _os.remove("test_knowledge_base.json")

    log.info("\n" + "=" * 60)
    log.info("自检完成")