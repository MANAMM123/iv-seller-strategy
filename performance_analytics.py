"""
绩效分析模块 — 交易绩效追踪与报告生成
====================================
功能：
  1. 综合绩效指标计算（胜率、夏普、最大回撤、盈亏比）
  2. Greeks 敞口聚合（总 Delta/Gamma/Theta/Vega）
  3. 资金利用率分析
  4. 日常/周度/月度报告生成
  5. 飞书报告推送

依赖：
  - lifecycle.py: PositionManager + TradingJournal
  - realtime_data.py: 实时 Greeks 数据源
  - feishu_notify.py: 报告推送
"""

import os
import json
import math
import time
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
from collections import defaultdict

from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger("PerformanceAnalytics")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False


class PerformanceAnalytics:
    """绩效分析器

    从 PositionManager 的持久化存储和 TradingJournal 读取交易数据，
    计算各类绩效指标，生成报告。

    Usage:
        analytics = PerformanceAnalytics(pm, journal, engine, notifier)
        report = analytics.daily_report()
        analytics.push_report(report)
    """

    def __init__(self, pm, journal, engine=None, notifier=None):
        """
        Args:
            pm: PositionManager 实例
            journal: TradingJournal 实例
            engine: RealTimeDataEngine 实例（可选，用于实时 Greeks 敞口）
            notifier: FeishuNotifier 实例（可选，用于推送报告）
        """
        self.pm = pm
        self.journal = journal
        self.engine = engine
        self.notifier = notifier

    # ------------------------------------------------------------------
    # 交易历史分析
    # ------------------------------------------------------------------
    def _load_trade_history(self) -> List[Dict]:
        """从 positions.json 加载所有已平仓交易

        Returns:
            [{"symbol": ..., "entry_price": ..., "exit_price": ...,
              "realized_pnl": ..., "pnl_pct": ..., "exit_reason": ...,
              "holding_days": ..., "entry_dte": ...}, ...]
        """
        trades = []
        storage_path = getattr(self.pm, "storage_path", "positions.json")
        if not os.path.exists(storage_path):
            return trades

        try:
            with open(storage_path, "r", encoding="utf-8") as f:
                data = json.load(f)

            for pid, pdata in data.items():
                state = pdata.get("state", "")
                # 只统计已平仓的交易
                if state in ("EXIT_FILLED", "STOPPED_OUT", "ERROR"):
                    trades.append({
                        "position_id": pid,
                        "symbol": pdata.get("symbol", ""),
                        "direction": pdata.get("direction", ""),
                        "entry_price": pdata.get("entry_price", 0),
                        "exit_price": pdata.get("exit_price", 0),
                        "realized_pnl": pdata.get("realized_pnl", 0),
                        "pnl_pct": pdata.get("pnl_pct", 0),
                        "exit_reason": pdata.get("exit_reason", ""),
                        "holding_days": pdata.get("holding_days", 0),
                        "entry_dte": pdata.get("entry_dte", 0),
                        "entry_iv": pdata.get("entry_iv", 0),
                        "entry_margin": pdata.get("entry_margin", 0),
                        "entry_time": pdata.get("entry_time", ""),
                        "exit_time": pdata.get("exit_time", ""),
                    })
        except Exception as e:
            log.warning(f"加载交易历史失败: {e}")

        return trades

    # ------------------------------------------------------------------
    # 核心绩效指标
    # ------------------------------------------------------------------
    def compute_metrics(self, trades: List[Dict] = None) -> Dict:
        """计算综合绩效指标

        Args:
            trades: 交易列表（None 则自动从存储加载）

        Returns:
            dict 包含所有绩效指标
        """
        if trades is None:
            trades = self._load_trade_history()

        n_trades = len(trades)
        if n_trades == 0:
            return {
                "total_trades": 0,
                "win_rate": 0,
                "total_pnl": 0,
                "avg_pnl": 0,
                "max_pnl": 0,
                "min_pnl": 0,
                "profit_factor": 0,
                "avg_holding_days": 0,
                "avg_entry_dte": 0,
                "sharpe_ratio": 0,
                "max_drawdown": 0,
            }

        # 盈亏统计
        wins = [t for t in trades if t.get("realized_pnl", 0) > 0]
        losses = [t for t in trades if t.get("realized_pnl", 0) <= 0]
        n_wins = len(wins)
        n_losses = len(losses)
        win_rate = n_wins / n_trades if n_trades > 0 else 0

        total_pnl = sum(t.get("realized_pnl", 0) for t in trades)
        avg_pnl = total_pnl / n_trades if n_trades > 0 else 0
        max_pnl = max(t.get("realized_pnl", 0) for t in trades) if trades else 0
        min_pnl = min(t.get("realized_pnl", 0) for t in trades) if trades else 0

        # 盈亏比
        total_win = sum(t.get("realized_pnl", 0) for t in wins)
        total_loss = abs(sum(t.get("realized_pnl", 0) for t in losses))
        profit_factor = total_win / max(total_loss, 0.001)

        # 平均盈亏
        avg_win = total_win / max(n_wins, 1)
        avg_loss = total_loss / max(n_losses, 1)

        # 持仓天数
        holding_days = [t.get("holding_days", 0) for t in trades]
        avg_holding_days = sum(holding_days) / n_trades if n_trades > 0 else 0

        # 平均 DTE
        entry_dtes = [t.get("entry_dte", 0) for t in trades]
        avg_entry_dte = sum(entry_dtes) / n_trades if n_trades > 0 else 0

        # 夏普比率（基于每笔交易收益率）
        returns = [t.get("pnl_pct", 0) for t in trades]
        avg_return = sum(returns) / n_trades if n_trades > 0 else 0
        if n_trades > 1:
            variance = sum((r - avg_return) ** 2 for r in returns) / (n_trades - 1)
            std_dev = math.sqrt(variance) if variance > 0 else 0.001
        else:
            std_dev = 0.001
        # 年化夏普（假设平均持仓 ~ 20天，年化因子 = sqrt(252/20) ≈ 3.55）
        annual_factor = math.sqrt(252 / max(avg_holding_days, 1))
        sharpe_ratio = (avg_return / std_dev) * annual_factor if std_dev > 0 else 0

        # 最大回撤（基于累计 PnL 曲线）
        cumulative = 0
        peak = 0
        max_drawdown = 0
        for t in trades:
            cumulative += t.get("realized_pnl", 0)
            if cumulative > peak:
                peak = cumulative
            drawdown = (peak - cumulative) / max(abs(peak), 0.001)
            if drawdown > max_drawdown:
                max_drawdown = drawdown

        # 按离场原因分类
        exit_reasons = defaultdict(int)
        for t in trades:
            reason = t.get("exit_reason", "UNKNOWN")
            exit_reasons[reason] += 1

        # 按合约统计
        by_symbol = defaultdict(lambda: {"count": 0, "total_pnl": 0, "wins": 0})
        for t in trades:
            sym = t.get("symbol", "UNKNOWN")
            by_symbol[sym]["count"] += 1
            by_symbol[sym]["total_pnl"] += t.get("realized_pnl", 0)
            if t.get("realized_pnl", 0) > 0:
                by_symbol[sym]["wins"] += 1

        return {
            "total_trades": n_trades,
            "win_rate": round(win_rate, 4),
            "total_pnl": round(total_pnl, 2),
            "avg_pnl": round(avg_pnl, 2),
            "max_pnl": round(max_pnl, 2),
            "min_pnl": round(min_pnl, 2),
            "profit_factor": round(profit_factor, 2),
            "avg_win": round(avg_win, 2),
            "avg_loss": round(avg_loss, 2),
            "avg_holding_days": round(avg_holding_days, 1),
            "avg_entry_dte": round(avg_entry_dte, 1),
            "sharpe_ratio": round(sharpe_ratio, 2),
            "max_drawdown": round(max_drawdown, 4),
            "exit_reasons": dict(exit_reasons),
            "by_symbol": {k: v for k, v in sorted(by_symbol.items(), key=lambda x: x[1]["total_pnl"], reverse=True)},
            "n_wins": n_wins,
            "n_losses": n_losses,
        }

    # ------------------------------------------------------------------
    # Greeks 敞口聚合
    # ------------------------------------------------------------------
    def compute_greeks_exposure(self) -> Dict:
        """计算当前持仓的 Greeks 敞口聚合

        Returns:
            dict: {total_delta, total_gamma, total_theta, total_vega, ...}
        """
        active = self.pm.get_active_positions()
        if not active:
            return {"active_positions": 0}

        total = {
            "active_positions": len(active),
            "total_delta": 0,
            "total_gamma": 0,
            "total_theta": 0,
            "total_vega": 0,
            "total_margin": 0,
            "total_unrealized_pnl": 0,
            "details": [],
        }

        for pos in active:
            # 从实时引擎获取最新 Greeks
            greeks = None
            if self.engine:
                greeks = self.engine.get_greeks(pos.symbol)

            delta = greeks.get("delta", pos.current_delta) if greeks else pos.current_delta
            gamma = greeks.get("gamma", 0) if greeks else 0
            theta = greeks.get("theta", pos.current_theta) if greeks else pos.current_theta
            vega = greeks.get("vega", 0) if greeks else 0

            total["total_delta"] += delta * pos.quantity
            total["total_gamma"] += gamma * pos.quantity
            total["total_theta"] += theta * pos.quantity
            total["total_vega"] += vega * pos.quantity
            total["total_margin"] += pos.entry_margin * pos.quantity
            total["total_unrealized_pnl"] += pos.unrealized_pnl

            total["details"].append({
                "symbol": pos.symbol,
                "quantity": pos.quantity,
                "delta": round(delta, 4),
                "gamma": round(gamma, 6),
                "theta": round(theta, 4),
                "vega": round(vega, 4),
                "margin": round(pos.entry_margin * pos.quantity, 2),
                "unrealized_pnl": round(pos.unrealized_pnl, 2),
                "state": pos.state.value,
            })

        # 四舍五入
        for key in ("total_delta", "total_gamma", "total_theta", "total_vega",
                     "total_margin", "total_unrealized_pnl"):
            total[key] = round(total[key], 4)

        return total

    # ------------------------------------------------------------------
    # 报告生成
    # ------------------------------------------------------------------
    def daily_report(self) -> Dict:
        """生成每日绩效报告

        Returns:
            dict 包含报告标题、正文 Markdown 等
        """
        trades = self._load_trade_history()
        metrics = self.compute_metrics(trades)
        greeks_exp = self.compute_greeks_exposure()
        summary = self.pm.get_summary()

        # 今日交易
        today = datetime.now().strftime("%Y-%m-%d")
        today_trades = [t for t in trades if t.get("exit_time", "").startswith(today)]
        today_pnl = sum(t.get("realized_pnl", 0) for t in today_trades)

        # 报告正文
        lines = []
        lines.append(f"**绩效日报 — {today}**\n")

        # 概览
        lines.append("**概览**")
        lines.append(f"累计交易: **{metrics['total_trades']}** 笔")
        lines.append(f"今日交易: **{len(today_trades)}** 笔 | 今日盈亏: **{today_pnl:+.2f}**")
        lines.append(f"活跃持仓: **{greeks_exp['active_positions']}** 个")
        lines.append(f"浮动盈亏: **{summary['total_unrealized_pnl']:+.2f}**")
        lines.append("")

        if metrics["total_trades"] > 0:
            # 绩效指标
            lines.append("**绩效指标**") if metrics["total_trades"] > 0 else None
            lines.append(f"胜率: **{metrics['win_rate']*100:.1f}%** ({metrics['n_wins']}胜/{metrics['n_losses']}负)")
            lines.append(f"累计盈亏: **{metrics['total_pnl']:+.2f}**")
            lines.append(f"盈亏比: **{metrics['profit_factor']:.2f}**")
            lines.append(f"夏普比率: **{metrics['sharpe_ratio']:.2f}**")
            lines.append(f"最大回撤: **{metrics['max_drawdown']*100:.2f}%**")
            lines.append(f"平均持仓: **{metrics['avg_holding_days']:.1f}** 天")
            lines.append(f"平均 DTE: **{metrics['avg_entry_dte']:.1f}** 天")
            lines.append("")

            # 离场原因
            lines.append("**离场原因分布**")
            for reason, count in sorted(metrics['exit_reasons'].items(), key=lambda x: x[1], reverse=True):
                pct = count / metrics['total_trades'] * 100
                lines.append(f"- {reason}: {count} 笔 ({pct:.0f}%)")
            lines.append("")

            # 最佳/最差交易
            if trades:
                best = max(trades, key=lambda t: t.get("realized_pnl", 0))
                worst = min(trades, key=lambda t: t.get("realized_pnl", 0))
                lines.append(f"最佳交易: {best.get('symbol', '')} **{best.get('realized_pnl', 0):+.2f}**")
                lines.append(f"最差交易: {worst.get('symbol', '')} **{worst.get('realized_pnl', 0):+.2f}**")
                lines.append("")

        if greeks_exp["active_positions"] > 0:
            # Greeks 敞口
            lines.append("**Greeks 敞口**")
            lines.append(f"总 Delta: **{greeks_exp['total_delta']:+.4f}**")
            lines.append(f"总 Gamma: **{greeks_exp['total_gamma']:+.6f}**")
            lines.append(f"总 Theta: **{greeks_exp['total_theta']:+.4f}**/天")
            lines.append(f"总 Vega: **{greeks_exp['total_vega']:+.4f}**")
            lines.append(f"总保证金: **{greeks_exp['total_margin']:.2f}**")
            lines.append("")

            # 持仓明细
            lines.append("**持仓明细**")
            for d in greeks_exp["details"]:
                lines.append(f"- {d['symbol']}: Δ={d['delta']:+.4f} Θ={d['theta']:+.4f}/天 "
                             f"浮动={d['unrealized_pnl']:+.2f} 状态={d['state']}")

        report_text = "\n".join(lines)
        return {
            "date": today,
            "title": f"绩效日报 {today}",
            "text": report_text,
            "metrics": metrics,
            "greeks_exposure": greeks_exp,
            "today_trades": len(today_trades),
            "today_pnl": today_pnl,
        }

    def weekly_report(self) -> Dict:
        """生成周度绩效报告"""
        trades = self._load_trade_history()
        metrics = self.compute_metrics(trades)
        greeks_exp = self.compute_greeks_exposure()

        # 本周交易
        week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
        week_trades = [t for t in trades if t.get("exit_time", "") >= week_ago]
        week_pnl = sum(t.get("realized_pnl", 0) for t in week_trades)

        week_metrics = self.compute_metrics(week_trades)

        lines = []
        lines.append(f"**绩效周报**\n")
        lines.append(f"统计周期: {week_ago} ~ {datetime.now().strftime('%Y-%m-%d')}\n")

        lines.append("**本周概况**")
        lines.append(f"交易笔数: **{week_metrics['total_trades']}** 笔")
        lines.append(f"本周盈亏: **{week_pnl:+.2f}**")
        lines.append(f"胜率: **{week_metrics['win_rate']*100:.1f}%**")
        lines.append(f"夏普比率: **{week_metrics['sharpe_ratio']:.2f}**")
        lines.append("")

        lines.append("**累计概况**")
        lines.append(f"累计交易: **{metrics['total_trades']}** 笔")
        lines.append(f"累计盈亏: **{metrics['total_pnl']:+.2f}**")
        lines.append(f"累计胜率: **{metrics['win_rate']*100:.1f}%**")
        lines.append(f"最大回撤: **{metrics['max_drawdown']*100:.2f}%**")
        lines.append("")

        if greeks_exp["active_positions"] > 0:
            lines.append("**当前持仓**")
            lines.append(f"活跃持仓: **{greeks_exp['active_positions']}** 个")
            lines.append(f"总 Delta: **{greeks_exp['total_delta']:+.4f}**")
            lines.append(f"总 Theta: **{greeks_exp['total_theta']:+.4f}**/天")
            lines.append(f"总保证金: **{greeks_exp['total_margin']:.2f}**")

        report_text = "\n".join(lines)
        return {
            "title": f"绩效周报 {datetime.now().strftime('%Y-%m-%d')}",
            "text": report_text,
            "metrics": metrics,
            "week_metrics": week_metrics,
            "greeks_exposure": greeks_exp,
            "week_pnl": week_pnl,
        }

    # ------------------------------------------------------------------
    # 报告推送
    # ------------------------------------------------------------------
    def push_report(self, report: Dict, report_type: str = "daily") -> bool:
        """推送报告到飞书

        Args:
            report: 报告 dict（由 daily_report / weekly_report 返回）
            report_type: 报告类型（daily/weekly）

        Returns:
            bool 是否推送成功
        """
        if not self.notifier or not getattr(self.notifier, 'webhook_url', None):
            log.info("飞书未配置，跳过报告推送")
            return False

        try:
            self.notifier.send_trade_alert(report.get("title", "绩效报告"), report["text"], "info")
            log.info(f"绩效报告已推送至飞书: {report.get('title', '')}")
            return True
        except Exception as e:
            log.warning(f"推送报告失败: {e}")
            return False

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------
    def get_status(self) -> dict:
        """获取绩效分析器状态"""
        trades = self._load_trade_history()
        metrics = self.compute_metrics(trades)
        greeks_exp = self.compute_greeks_exposure()

        return {
            "total_trades": len(trades),
            "metrics": {k: metrics[k] for k in ("win_rate", "total_pnl", "sharpe_ratio",
                                                 "max_drawdown", "profit_factor", "avg_holding_days")},
            "greeks_exposure": {k: greeks_exp[k] for k in ("active_positions", "total_delta",
                                                            "total_theta", "total_margin")
                                if k in greeks_exp},
        }


# ======================================================================
# 自检
# ======================================================================
if __name__ == "__main__":
    log.info("=" * 60)
    log.info("绩效分析模块自检")
    log.info("=" * 60)

    # 测试报告生成
    from lifecycle import PositionManager, TradingJournal

    pm = PositionManager(storage_path="positions.json")
    journal = TradingJournal()
    analytics = PerformanceAnalytics(pm, journal)

    # 生成日报
    report = analytics.daily_report()
    log.info(f"\n{report['text']}")

    log.info(f"\n绩效指标: {analytics.get_status()}")
    log.info("=" * 60)
    log.info("自检完成")