"""
飞书/Lark 通知模块（集成 Trae Lark Plugin）
==========================================
支持的通知类型：
  - 交易告警（开仓/平仓/止损/止盈）
  - 巡检报告（定时推送）
  - 风险预警（Delta超限/保证金不足/IV异动）
  - 日报摘要（每日交易统计）
  - 系统状态（Agent启动/停止/异常）

两种实现方式：
  1. MCP 方式（推荐）：通过 trae-remote-official:lark 插件的 lark-im skill 发送
  2. Webhook 方式（备用）：通过飞书机器人 Webhook 发送

依据：user_profile 凭据走 .env 硬性规则 + 飞书开放平台文档
"""

import os
import json
import logging
import urllib.request
from datetime import datetime
from typing import Dict, Optional

from dotenv import load_dotenv

log = logging.getLogger("FeishuNotify")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False

load_dotenv()

# ----------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------
# 飞书 Webhook 地址（从 .env 读取）
FEISHU_WEBHOOK = os.getenv("FEISHU_WEBHOOK", "")
# 飞书群聊 ID（用于 Lark IM 方式发送）
FEISHU_CHAT_ID = os.getenv("FEISHU_CHAT_ID", "")
# 通知模式: "webhook" | "lark_im" | "both" | "none"
NOTIFY_MODE = os.getenv("NOTIFY_MODE", "webhook")

# 通知级别过滤（低于此级别的消息不发送）
NOTIFY_MIN_LEVEL = os.getenv("NOTIFY_MIN_LEVEL", "WARNING")

# 通知冷却（秒，同一类型消息不重复发送）
NOTIFY_COOLDOWN = int(os.getenv("NOTIFY_COOLDOWN", "300"))


# ----------------------------------------------------------------------
# 消息模板
# ----------------------------------------------------------------------
class MessageBuilder:
    """飞书消息卡片构建器"""

    @staticmethod
    def trade_alert(title: str, content: str, level: str = "warning") -> Dict:
        """交易告警卡片"""
        colors = {"info": "blue", "warning": "yellow", "critical": "red", "emergency": "purple"}
        return {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"📊 {title}"},
                    "template": colors.get(level, "blue"),
                },
                "elements": [
                    {"tag": "div", "text": {"tag": "lark_md", "content": content}},
                    {"tag": "hr"},
                    {"tag": "note", "elements": [
                        {"tag": "plain_text", "content": f"⏰ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | 期权卖方AI交易系统"}
                    ]},
                ],
            },
        }

    @staticmethod
    def patrol_report(reports: list) -> Dict:
        """巡检报告卡片"""
        elements = [
            {"tag": "div", "text": {"tag": "lark_md", "content": f"**巡检时间**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"}},
            {"tag": "hr"},
        ]

        if not reports:
            elements.append({"tag": "div", "text": {"tag": "lark_md", "content": "✅ 本次巡检未发现问题"}})
        else:
            for i, r in enumerate(reports[:5], 1):
                elements.append({
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": f"**{i}.** {r[:200]}"}
                })

        return {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": "🔍 期权卖方巡检报告"},
                    "template": "blue",
                },
                "elements": elements + [
                    {"tag": "hr"},
                    {"tag": "note", "elements": [
                        {"tag": "plain_text", "content": f"下次巡检: {datetime.now().strftime('%H:%M')} + 30min | 期权卖方AI交易系统"}
                    ]},
                ],
            },
        }

    @staticmethod
    def daily_summary(summary: Dict) -> Dict:
        """日报摘要卡片"""
        elements = [
            {"tag": "div", "text": {"tag": "lark_md", "content": f"**日期**: {datetime.now().strftime('%Y-%m-%d')}"}},
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": (
                f"活跃持仓: **{summary.get('active_positions', 0)}** 个\n"
                f"已实现盈亏: **{summary.get('total_realized_pnl', 0):.2f}**\n"
                f"浮动盈亏: **{summary.get('total_unrealized_pnl', 0):.2f}**\n"
                f"告警数: **{len(summary.get('alerts', []))}** 个"
            )}},
        ]

        positions = summary.get("positions", [])
        if positions:
            pos_text = "\n".join(
                f"• {p['symbol']}: {p.get('pnl_pct', 0)*100:+.1f}% "
                f"| Delta={p.get('entry_delta', 0):.3f} | DTE={p.get('entry_dte', 0)}"
                for p in positions[:10]
            )
            elements.append({"tag": "div", "text": {"tag": "lark_md", "content": f"**持仓明细**:\n{pos_text}"}})

        return {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": "📋 期权卖方日报"},
                    "template": "turquoise",
                },
                "elements": elements + [
                    {"tag": "hr"},
                    {"tag": "note", "elements": [
                        {"tag": "plain_text", "content": "期权卖方AI交易系统 · 自动生成"}
                    ]},
                ],
            },
        }

    @staticmethod
    def simple_text(content: str) -> Dict:
        """简单文本消息"""
        return {
            "msg_type": "text",
            "content": {"text": content},
        }


# ----------------------------------------------------------------------
# 飞书通知发送器
# ----------------------------------------------------------------------
class FeishuNotifier:
    """飞书通知发送器

    支持两种方式：
      1. Webhook 方式（直接 HTTP POST）
      2. Lark IM 方式（通过 MCP 插件，需在 Agent 环境中调用）

    Usage:
        notifier = FeishuNotifier()
        notifier.send_trade_alert("开仓", "SHFE.fu2609C4200 开仓成功 @ 27.50")
        notifier.send_patrol_report(reports)
        notifier.send_daily_summary(summary)
    """

    def __init__(self, webhook_url: str = "", chat_id: str = "", mode: str = ""):
        self.webhook_url = webhook_url or FEISHU_WEBHOOK
        self.chat_id = chat_id or FEISHU_CHAT_ID
        self.mode = mode or NOTIFY_MODE
        self._cooldowns: Dict[str, float] = {}  # 冷却追踪

    def _check_cooldown(self, key: str) -> bool:
        """检查冷却（返回 True 表示可以发送）"""
        now = datetime.now().timestamp()
        if key in self._cooldowns:
            if now - self._cooldowns[key] < NOTIFY_COOLDOWN:
                return False
        self._cooldowns[key] = now
        return True

    def _send_webhook(self, message: Dict) -> bool:
        """通过 Webhook 发送消息"""
        if not self.webhook_url:
            log.warning("飞书 Webhook URL 未配置，跳过发送")
            return False

        try:
            data = json.dumps(message, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                self.webhook_url,
                data=data,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                if result.get("code") == 0:
                    log.info(f"飞书消息发送成功: {message.get('msg_type', 'unknown')}")
                    return True
                else:
                    log.warning(f"飞书消息发送失败: {result}")
                    return False
        except Exception as e:
            log.warning(f"飞书消息发送异常: {e}")
            return False

    def send(self, message: Dict, cooldown_key: str = "") -> bool:
        """发送消息（带冷却控制）

        Args:
            message: 飞书消息 dict
            cooldown_key: 冷却键（同一 key 在冷却期内不重复发送）

        Returns:
            是否发送成功
        """
        if self.mode == "none":
            return False

        if cooldown_key and not self._check_cooldown(cooldown_key):
            log.debug(f"消息冷却中: {cooldown_key}")
            return False

        if self.mode in ("webhook", "both"):
            return self._send_webhook(message)

        # Lark IM 方式（通过 MCP 插件，在 Agent 环境中调用）
        if self.mode == "lark_im":
            log.info("Lark IM 方式需在 Agent 环境中通过 MCP 插件发送，当前仅记录")
            # 实际发送由 agents.py 中的 notify_callback 回调处理
            return False

        return False

    # ------------------------------------------------------------------
    # 便捷发送方法
    # ------------------------------------------------------------------
    def send_trade_alert(self, title: str, content: str, level: str = "warning", cooldown_key: str = "") -> bool:
        """发送交易告警

        Args:
            title: 告警标题
            content: 告警内容
            level: 告警级别 (info/warning/critical)
            cooldown_key: 自定义冷却键（为空则按标题冷却）
        """
        msg = MessageBuilder.trade_alert(title, content, level)
        return self.send(msg, cooldown_key=cooldown_key or f"trade_{title}")

    def send_patrol_report(self, reports: list) -> bool:
        """发送巡检报告"""
        msg = MessageBuilder.patrol_report(reports)
        return self.send(msg, cooldown_key="patrol_report")

    def send_daily_summary(self, summary: Dict) -> bool:
        """发送日报摘要"""
        msg = MessageBuilder.daily_summary(summary)
        return self.send(msg, cooldown_key="daily_summary")

    def send_text(self, content: str) -> bool:
        """发送简单文本"""
        msg = MessageBuilder.simple_text(content)
        return self.send(msg)

    def send_agent_report(self, report) -> bool:
        """发送Agent报告（从 ActionReport 转换）"""
        # 导入 agents 模块的 ActionReport（避免循环导入）
        level_map = {"INFO": "info", "WARNING": "warning", "CRITICAL": "critical", "EMERGENCY": "emergency"}
        level = level_map.get(str(report.severity.value) if hasattr(report.severity, 'value') else str(report.severity), "warning")
        return self.send_trade_alert(
            title=report.title if hasattr(report, 'title') else str(report),
            content=report.to_message() if hasattr(report, 'to_message') else str(report),
            level=level,
        )


# ----------------------------------------------------------------------
# 通知事件定义
# ----------------------------------------------------------------------
class NotifyEvents:
    """预定义的通知事件"""

    @staticmethod
    def on_entry(position: Dict) -> str:
        """开仓通知"""
        return (
            f"**开仓** {position.get('symbol', '')}\n"
            f"方向: {position.get('option_class', '')} {position.get('direction', 'SELL')}\n"
            f"价格: {position.get('entry_price', 0):.2f}\n"
            f"标的: {position.get('entry_underlying_price', 0):.2f}\n"
            f"IV: {position.get('entry_iv', 0)*100:.1f}% | IV分位: {position.get('entry_iv_pct', 0):.1f}%\n"
            f"Delta: {position.get('entry_delta', 0):.4f} | DTE: {position.get('entry_dte', 0)}天\n"
            f"保证金: {position.get('entry_margin', 0):.0f}"
        )

    @staticmethod
    def on_exit(position: Dict) -> str:
        """平仓通知"""
        return (
            f"**平仓** {position.get('symbol', '')}\n"
            f"平仓价: {position.get('exit_price', 0):.2f}\n"
            f"实盈: **{position.get('realized_pnl', 0):.2f}**\n"
            f"原因: {position.get('exit_reason', 'N/A')}"
        )

    @staticmethod
    def on_stop_loss(position: Dict) -> str:
        """止损通知"""
        return (
            f"🚨 **止损触发** {position.get('symbol', '')}\n"
            f"当前价: {position.get('current_price', 0):.2f} >= 止损线: {position.get('stop_loss_price', 0):.2f}\n"
            f"浮亏: {position.get('pnl_pct', 0)*100:.1f}%"
        )

    @staticmethod
    def on_delta_breach(position: Dict) -> str:
        """Delta超限通知"""
        return (
            f"⚠️ **Delta超限** {position.get('symbol', '')}\n"
            f"当前Delta: {position.get('current_delta', 0):.4f} > 阈值: 0.40\n"
            f"建议: 移仓或减仓"
        )

    @staticmethod
    def on_iv_collapse(position: Dict) -> str:
        """IV暴跌通知"""
        iv_change = 0
        if position.get('entry_iv', 0) > 0:
            iv_change = (position.get('current_iv', 0) - position['entry_iv']) / position['entry_iv']
        return (
            f"📉 **IV暴跌** {position.get('symbol', '')}\n"
            f"IV: {position.get('entry_iv', 0)*100:.1f}% → {position.get('current_iv', 0)*100:.1f}% ({iv_change*100:+.1f}%)\n"
            f"建议: IV回落超20%触发逻辑止损"
        )


# ----------------------------------------------------------------------
# 自检
# ----------------------------------------------------------------------
if __name__ == "__main__":
    log.info("=" * 60)
    log.info("飞书通知模块自检")
    log.info("=" * 60)

    notifier = FeishuNotifier()

    # 测试消息构建
    log.info("\n[1] 交易告警卡片:")
    alert_msg = MessageBuilder.trade_alert("开仓通知", "SHFE.fu2609C4200 开仓成功 @ 27.50", "warning")
    log.info(f"  消息类型: {alert_msg['msg_type']}")
    log.info(f"  卡片标题: {alert_msg['card']['header']['title']['content']}")

    log.info("\n[2] 巡检报告卡片:")
    patrol_msg = MessageBuilder.patrol_report(["持仓Delta正常", "IV无异常波动", "保证金充足"])
    log.info(f"  消息类型: {patrol_msg['msg_type']}")

    log.info("\n[3] 日报摘要卡片:")
    summary_msg = MessageBuilder.daily_summary({
        "active_positions": 2,
        "total_realized_pnl": 1250.0,
        "total_unrealized_pnl": 380.0,
        "alerts": [],
        "positions": [
            {"symbol": "SHFE.fu2609C4200", "pnl_pct": 0.12, "entry_delta": 0.1658, "entry_dte": 15},
            {"symbol": "DCE.eg2609-C-5600", "pnl_pct": 0.08, "entry_delta": 0.1663, "entry_dte": 18},
        ],
    })
    log.info(f"  消息类型: {summary_msg['msg_type']}")

    # 测试通知事件
    log.info("\n[4] 通知事件:")
    test_position = {
        "symbol": "SHFE.fu2609C4200",
        "option_class": "CALL",
        "direction": "SELL",
        "entry_price": 27.50,
        "entry_underlying_price": 3625.0,
        "entry_iv": 0.6581,
        "entry_iv_pct": 79.7,
        "entry_delta": 0.1658,
        "entry_dte": 18,
        "entry_margin": 6300.0,
        "exit_price": 13.0,
        "realized_pnl": 14.50,
        "exit_reason": "PROFIT_TARGET",
        "current_price": 55.0,
        "stop_loss_price": 55.0,
        "pnl_pct": -1.0,
        "current_delta": 0.42,
        "current_iv": 0.50,
    }
    log.info(f"  开仓: {NotifyEvents.on_entry(test_position)[:80]}...")
    log.info(f"  平仓: {NotifyEvents.on_exit(test_position)[:80]}...")
    log.info(f"  止损: {NotifyEvents.on_stop_loss(test_position)[:80]}...")
    log.info(f"  Delta超限: {NotifyEvents.on_delta_breach(test_position)[:80]}...")
    log.info(f"  IV暴跌: {NotifyEvents.on_iv_collapse(test_position)[:80]}...")

    # 测试发送
    log.info(f"\n[5] 发送测试:")
    if FEISHU_WEBHOOK:
        log.info(f"  Webhook已配置，尝试发送...")
        success = notifier.send_text("🧪 期权卖方AI交易系统 · 通知模块自检")
        log.info(f"  发送结果: {'成功' if success else '失败'}")
    else:
        log.info(f"  Webhook未配置（FEISHU_WEBHOOK为空），跳过发送")
        log.info(f"  提示: 在 .env 中设置 FEISHU_WEBHOOK=你的飞书机器人Webhook地址")
        log.info(f"  获取方式: 飞书群 → 设置 → 群机器人 → 添加机器人 → 复制Webhook地址")

    log.info("\n" + "=" * 60)
    log.info("自检完成")