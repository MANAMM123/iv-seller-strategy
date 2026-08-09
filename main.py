"""
期权卖方AI交易系统 — 集成入口
=============================
串联完整流程：扫描 → 信号融合 → 生命周期管理 → Agent监控 → 飞书通知

模块依赖：
  short_option_scanner.py  — 扫描引擎（天勤+OpenVlab）
  signals.py               — 进场信号融合（IV突破/背离/偏度/末日轮/异动）
  lifecycle.py             — 交易生命周期（开仓→持仓→平仓→空仓）
  agents.py                — AI Agent系统（巡检/监控/根因/自愈/配置/问答）
  feishu_notify.py         — 飞书通知（交易告警/巡检报告/日报）

运行模式：
  python main.py scan      仅扫描，输出排名
  python main.py trade     扫描 + 信号评估 + 开仓建议（不入场）
  python main.py live      完整闭环：扫描 + 信号 + 开仓 + Agent + 飞书通知
  python main.py download  下载历史数据（回测前置）
  python main.py backtest  历史回测 + 绩效报告 + 飞书推送

依据：天勤官方文档 | OpenVlab 数据增强 | 资深期权卖方交易框架
"""

import os
import sys
import time
import json
import signal
import logging
import argparse
import threading
from datetime import datetime
from dotenv import load_dotenv

load_dotenv()

# 账户模式 — 与 trade_executor._try_connect() 三级降级链一致
# 优先级: [1] SIMNOW CTP直连(需企业版) → [2] TqKq Quick模拟 → [3] TqSim本地模拟
try:
    from tqsdk import TqCtp
    _otg_ok = True
except ImportError:
    _otg_ok = False

if os.getenv("SIMNOW_ACCOUNT") and os.getenv("SIMNOW_PASSWORD") and _otg_ok:
    ACCOUNT_MODE = "SIMNOW CTP直连(259659)"
elif os.getenv("TQ_USER") and os.getenv("TQ_PASS"):
    ACCOUNT_MODE = "TqKq Quick模拟(快期3可见)"
else:
    ACCOUNT_MODE = "TqSim本地模拟"

# 自定义日志文件 Handler（强制每次写入后刷新）
class _FlushFileHandler(logging.FileHandler):
    def emit(self, record):
        super().emit(record)
        self.flush()

# 日志配置（同时输出到控制台和文件）
_log_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "option_seller.log")
_file_handler = _FlushFileHandler(_log_file, encoding="utf-8", mode="a")
_file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(sys.stdout),
        _file_handler,
    ],
    force=True,
)
log = logging.getLogger("OptionSellerAI")
log.info(f"日志文件: {_log_file}")

# TTY 检测：后台模式（无终端）跳过交互式 CLI
HAS_TTY = sys.stdin.isatty()
if not HAS_TTY:
    log.info("检测到无终端模式（后台运行），跳过交互式 CLI")

# SIGTERM 信号处理：systemd/docker stop 优雅退出
_shutdown_flag = False

def _signal_handler(sig, frame):
    global _shutdown_flag
    if _shutdown_flag:
        return
    _shutdown_flag = True
    log.info(f"收到信号 {sig}，准备优雅退出...")
    # 抛出 KeyboardInterrupt 让主循环的 except 处理
    raise KeyboardInterrupt

signal.signal(signal.SIGTERM, _signal_handler)

# 模块导入
from signals import (
    evaluate_entry_signals,
    SignalDirection,
    SignalType,
    FusionResult,
    fuse_signals,
)
from lifecycle import (
    PositionManager,
    PositionState,
    ExitReason,
    TradingJournal,
    RISK,
    Position,
)
from agents import (
    AgentOrchestrator,
    PatrolAgent,
    MonitorAgent,
    RootCauseAgent,
    SelfHealAgent,
    ConfigAgent,
    QAAgent,
    DistillationAgent,
    Severity,
    ActionType,
    ActionReport,
    MessageBus,
)
from feishu_notify import (
    FeishuNotifier,
    NotifyEvents,
    MessageBuilder,
    FEISHU_WEBHOOK,
    FEISHU_CHAT_ID,
    NOTIFY_MODE,
)
from trade_executor import TradeExecutor
from performance_analytics import PerformanceAnalytics
from risk_control import (
    RiskControlMatrix,
    RiskLevel,
    RiskAlert,
    DEFAULT_SCENARIOS,
    RISK_EX,
)
from knowledge_base import KnowledgeBase, RecordType


# ======================================================================
# 扫描器集成（调用 short_option_scanner 的扫描结果）
# ======================================================================
def run_scan() -> list:
    """运行完整扫描，返回验证后的候选列表

    直接调用 short_option_scanner.py 的 main() 逻辑，
    但将其打印输出转为返回候选列表，供后续模块消费。
    """
    from short_option_scanner import (
        main as scanner_main,
        TQ_USER, TQ_PASS,
        TOP_N, DTE_MIN, DTE_MAX, WIN_RATE_MIN, WIN_RATE_MAX,
        MIN_BID_VOLUME, MIN_OPEN_INTEREST, SCAN_TIMEOUT,
        DELTA_MIN, DELTA_MAX,
        discover_main_futures,
        scan_underlying_options,
        compute_iv_greeks,
        compute_price_limit_stress,
        rank_and_display,
    )
    from tqsdk import TqApi, TqAuth, TqKq
    from openvlab_data import enrich_candidate, clear_cache as ov_clear_cache

    log.info("=" * 60)
    log.info("期权卖方扫描器 — 集成模式 (TqKq 账户)")
    log.info(f"筛选条件: 胜率 {WIN_RATE_MIN*100:.0f}%-{WIN_RATE_MAX*100:.0f}%, DTE {DTE_MIN}-{DTE_MAX}天")
    log.info("=" * 60)

    log_dir = r"C:\Users\Administrator\.tqsdk\logs"
    os.makedirs(log_dir, exist_ok=True)

    api = TqApi(account=TqKq(), auth=TqAuth(TQ_USER, TQ_PASS))

    try:
        # Step 1: 全市场发现
        futures, underlying_to_options = discover_main_futures(api)

        # Step 2: 扫描期权链
        log.info("第2步：期权链虚值扫描...")
        all_candidates = []
        scan_start = time.time()

        for i, underlying in enumerate(futures, 1):
            if time.time() - scan_start > SCAN_TIMEOUT * 10:
                log.warning(f"扫描超时，已处理 {i-1}/{len(futures)}")
                break
            opts = underlying_to_options.get(underlying, [])
            if not opts:
                continue
            try:
                candidates = scan_underlying_options(api, underlying, opts)
                if candidates:
                    all_candidates.extend(candidates)
            except Exception:
                continue

        log.info(f"全市场扫描完成，共 {len(all_candidates)} 个候选")

        if not all_candidates:
            log.warning("未找到符合条件的卖方机会")
            return []

        # Step 3: 深度验证 + Delta过滤 + 压力测试
        log.info("第3步：深度验证 IV/Greeks + Delta过滤 + 压力测试...")
        all_candidates.sort(key=lambda x: x["annualized_return"] * x["win_rate"], reverse=True)
        verify_pool = all_candidates[:TOP_N * 3]

        for idx, c in enumerate(verify_pool, 1):
            greeks = compute_iv_greeks(api, c["symbol"], c["underlying"])
            c.update(greeks)

        filtered_pool = []
        for c in verify_pool:
            delta = abs(c.get("delta", 0))
            if delta <= 0 or delta < DELTA_MIN or delta > DELTA_MAX:
                continue
            stress = compute_price_limit_stress(c)
            c.update(stress)
            if c["option_class"] == "CALL" and stress["call_safe_pct"] <= 0:
                continue
            if c["option_class"] == "PUT" and stress["put_safe_pct"] <= 0:
                continue
            filtered_pool.append(c)

        log.info(f"Delta+压力过滤后: {len(filtered_pool)}/{len(verify_pool)} 候选")
        verify_pool = filtered_pool

        # Step 4: OpenVlab 数据增强
        log.info("第4步：OpenVlab 数据增强...")
        for idx, c in enumerate(verify_pool, 1):
            try:
                enrich_candidate(c, iv_history_days=7)
            except Exception:
                pass
        ov_clear_cache()

        verified = [c for c in verify_pool if c.get("iv", 0) > 0]
        if not verified:
            verified = verify_pool

        # 输出排名展示
        rank_and_display(verified)

        return verified

    finally:
        api.close()


# ======================================================================
# 信号评估与开仓建议
# ======================================================================
def evaluate_and_suggest(candidates: list, pm: PositionManager = None,
                         notifier: FeishuNotifier = None) -> list:
    """对扫描结果运行信号融合，输出开仓建议

    Returns:
        通过信号筛选的候选列表（strong_sell / extreme_sell）
    """
    log.info("")
    log.info("=" * 60)
    log.info("进场信号融合评估")
    log.info("=" * 60)

    actionable = []
    signal_stats = {st.value: 0 for st in SignalType}

    for i, c in enumerate(candidates, 1):
        fusion = evaluate_entry_signals(c)

        # 统计信号类型
        for sig_name in fusion.active_signals:
            signal_stats[sig_name] = signal_stats.get(sig_name, 0) + 1

        symbol = c["symbol"]
        opt_class = c.get("option_class", "")
        score = c.get("annualized_return", 0) * c.get("win_rate", 0)

        if fusion.is_extreme_sell:
            log.info(f"  [{i}/{len(candidates)}] {symbol} ★★★ 极端卖方")
            log.info(f"      信号: {fusion.active_signals}")
            log.info(f"      方向: {fusion.dominant_direction.value}")
            log.info(f"      置信度: {fusion.fusion_confidence:.0%}")
            log.info(f"      评分加成: +{fusion.total_score_boost:.1f}")
            log.info(f"      总结: {fusion.summary}")
            c["_fusion"] = fusion
            c["_action"] = "EXTREME_SELL"
            actionable.append(c)

        elif fusion.is_strong_sell:
            log.info(f"  [{i}/{len(candidates)}] {symbol} ★★ 强烈卖方")
            log.info(f"      信号: {fusion.active_signals}")
            log.info(f"      方向: {fusion.dominant_direction.value}")
            log.info(f"      置信度: {fusion.fusion_confidence:.0%}")
            log.info(f"      评分加成: +{fusion.total_score_boost:.1f}")
            log.info(f"      总结: {fusion.summary}")
            c["_fusion"] = fusion
            c["_action"] = "STRONG_SELL"
            actionable.append(c)

        elif fusion.signal_count >= 1:
            log.info(f"  [{i}/{len(candidates)}] {symbol} ★ 单信号: {fusion.active_signals}")

    # 汇总
    log.info("")
    log.info(f"信号统计: {signal_stats}")
    log.info(f"可操作候选: {len(actionable)} 个")
    if actionable:
        log.info(f"  极端卖方: {sum(1 for c in actionable if c['_action']=='EXTREME_SELL')} 个")
        log.info(f"  强烈卖方: {sum(1 for c in actionable if c['_action']=='STRONG_SELL')} 个")

    return actionable


# ======================================================================
# 交易建议生成（不实际入场）
# ======================================================================
def generate_trade_suggestions(actionable: list, pm: PositionManager) -> list:
    """生成交易建议（风控检查 + 仓位计算），不实际开仓"""
    suggestions = []
    active_count = len(pm.get_active_positions())

    for c in actionable:
        suggestion = {
            "symbol": c["symbol"],
            "option_class": c.get("option_class", ""),
            "strike": c.get("strike", 0),
            "underlying_price": c.get("underlying_price", 0),
            "entry_price": c.get("effective_price", c.get("bid_price", 0)),
            "iv": c.get("iv", 0),
            "iv_percentile": c.get("iv_percentile", 0),
            "delta": c.get("delta", 0),
            "dte": c.get("expire_days", 0),
            "margin_used": c.get("margin_used", 0),
            "win_rate": c.get("win_rate", 0),
            "annualized_return": c.get("annualized_return", 0),
            "risk_adjusted_return": c.get("annualized_return", 0) * c.get("win_rate", 0),
            "fusion": c.get("_fusion"),
            "action": c.get("_action", ""),
            "can_open": active_count < RISK.MAX_POSITIONS,
            "reason": "",
        }

        if active_count >= RISK.MAX_POSITIONS:
            suggestion["reason"] = f"已达最大持仓数 {RISK.MAX_POSITIONS}"
        else:
            suggestion["reason"] = "风控通过，可以开仓"

        suggestions.append(suggestion)

    return suggestions


# ======================================================================
# 实时数据回调（行情更新 / Greeks 更新）
# ======================================================================
def _on_quote_realtime(symbol: str, quote: dict, pm: PositionManager,
                       notifier: FeishuNotifier, engine: "RealTimeDataEngine"):
    """实时行情更新回调

    当实时引擎收到新的报价时触发。
    用于：持仓监控、异常波动告警、价格异动检测等。
    """
    # 检查是否有持仓对应此标的
    active = pm.get_active_positions()
    for pos in active:
        if pos.symbol == symbol:
            # 更新持仓的实时价格
            pnl_pct = (quote["last_price"] - pos.entry_price) / max(pos.entry_price, 0.001)
            if abs(pnl_pct) > 0.05:  # 波动 > 5%
                notifier.send_trade_alert(
                    "持仓波动预警",
                    f"{symbol}: 浮动 {pnl_pct*100:+.1f}% 当前价={quote['last_price']:.2f}",
                    "warning",
                )


def _on_greeks_realtime(symbol: str, greeks: dict, pm: PositionManager,
                        notifier: FeishuNotifier):
    """实时 Greeks 更新回调

    当实时引擎计算出新的 Greeks 时触发。
    用于：风控阈值检查、Gamma 风险预警、Theta 衰减监控等。
    """
    # 检查持仓 Greeks 风险
    active = pm.get_active_positions()
    for pos in active:
        if pos.symbol == symbol:
            delta = greeks.get("delta", 0)
            gamma = greeks.get("gamma", 0)
            theta = greeks.get("theta", 0)
            # Gamma 风险：gamma 突增 > 0.05
            if abs(gamma) > 0.05:
                notifier.send_trade_alert(
                    "Gamma 风险预警",
                    f"{symbol}: Gamma={gamma:.4f} 偏大，注意方向性风险",
                    "warning",
                )


# ======================================================================
# 完整闭环模式（实时数据引擎）
# ======================================================================
def run_live_mode():
    """完整闭环：实时数据流 → 动态扫描 → 信号评估 → 开仓 → Agent → 飞书通知

    依据：天勤官方文档
      - t30: get_kline_serial 实时行情订阅
      - OPTION_GREEKS / OPTION_IMPV: 实时 Greeks 计算
      - wait_update: 事件循环驱动
    """
    log.info("")
    log.info("█" * 60)
    log.info(f"█  期权卖方AI交易系统 — 完整闭环模式（实时数据引擎）")
    log.info(f"█  账户模式: {ACCOUNT_MODE}")
    log.info("█" * 60)

    # 1. 初始化各模块
    pm = PositionManager()
    journal = TradingJournal()
    notifier = FeishuNotifier()
    candidates_cache = []  # 最新扫描结果缓存
    actionable_cache = []  # 最新信号评估缓存

    # 飞书通知：系统启动
    if FEISHU_WEBHOOK:
        notifier.send_text(f"🟢 期权卖方AI交易系统已启动（{ACCOUNT_MODE}）")

    # 2. 初始化实时数据引擎
    from realtime_data import RealTimeDataEngine, DEFAULT_PRODUCTS
    from short_option_scanner import (
        TQ_USER, TQ_PASS, TOP_N, DTE_MIN, DTE_MAX, WIN_RATE_MIN, WIN_RATE_MAX,
        DELTA_MIN, DELTA_MAX, SCAN_TIMEOUT,
        discover_main_futures, scan_underlying_options,
        compute_iv_greeks, compute_price_limit_stress, rank_and_display,
    )
    from openvlab_data import enrich_candidate, clear_cache as ov_clear_cache
    from tqsdk import TqApi, TqAuth

    # 创建引擎并注册回调
    engine = RealTimeDataEngine()
    engine.on_quote(lambda sym, q: _on_quote_realtime(sym, q, pm, notifier, engine))
    engine.on_greeks(lambda sym, g: _on_greeks_realtime(sym, g, pm, notifier))
    engine.on_error(lambda e: log.warning(f"数据引擎异常: {e}"))
    engine.on_reconnect(lambda: log.info("数据引擎重连成功"))

    engine.start()
    engine.subscribe(DEFAULT_PRODUCTS)

    # 3. 初始化交易执行引擎 + 绩效分析
    log.info("初始化交易执行引擎...")
    executor = TradeExecutor(
        engine=engine,
        pm=pm,
        notifier=notifier,
        journal=journal,
        entry_min_signals=1,  # 降为1，单信号即可触发进场
        quantity=1,
    )
    analytics = PerformanceAnalytics(pm, journal, engine=engine, notifier=notifier)

    # 初始化多维风控矩阵
    log.info("初始化多维风控矩阵...")
    risk_control = RiskControlMatrix(
        pm=pm,
        engine=engine,
        notifier=notifier,
        journal=journal,
    )

    # 初始化知识库
    log.info("初始化知识库...")
    knowledge_base = KnowledgeBase(storage_path="knowledge_base.json")
    knowledge_base.collect_all(pm, journal, risk_control, orchestrator=None, analytics=None)

    # 4. 初始全面扫描 & 订阅期权链
    log.info("执行初始全面扫描并订阅期权链...")
    _run_live_scan(engine, pm, notifier, candidates_cache, actionable_cache, executor=executor)

    # 5. 启动交易执行引擎 + Agent 系统
    log.info("启动交易执行引擎...")
    executor.start()

    # 5.1 等待 executor.api 连接就绪，注入 PositionManager 并从天勤同步持仓真值
    # 依据：天勤官方 accounts-and-trading.md + 经验库 641997/1045225
    log.info("等待天勤下单连接就绪...")
    _wait_start = time.time()
    while time.time() - _wait_start < 15:  # 最多等 15 秒
        if executor.api is not None:
            break
        time.sleep(0.5)
    if executor.api is not None:
        pm.set_api(executor.api)
        log.info("从天勤端同步持仓真值...")
        sync_result = pm.sync_from_tqsdk()
        log.info(f"持仓同步结果: 有效={len(sync_result['synced'])}, "
                 f"本地多余(已修复)={len(sync_result['local_only'])}")
    else:
        log.warning("交易引擎 api 未就绪，跳过天勤持仓同步（将在下一次 wait_update 后重试）")

    log.info("启动 AI Agent 系统...")
    orchestrator = AgentOrchestrator(notify_callback=notifier.send_agent_report)
    orchestrator.init_all(
        pm, journal=journal,
        knowledge_base=knowledge_base,
        notifier=notifier.send_agent_report,
    )
    orchestrator.start_all()

    # 6. 定时重扫 + 日报推送线程
    scan_interval = 1800
    _scan_lock = threading.Lock()

    def _daily_report():
        """每日定时推送绩效报告（收盘后运行）"""
        # 等待引擎运行至少 1 小时后首次推送
        time.sleep(3600)
        while engine.is_running:
            now = datetime.now()
            # 每天 16:00 推送（收盘后）
            if now.hour == 16 and now.minute < 5:
                log.info("生成日绩效报告...")
                try:
                    report = analytics.daily_report()
                    analytics.push_report(report, "daily")
                    log.info("日绩效报告已推送")
                    # 等待 1 小时后再次检查（避免重复推送）
                    time.sleep(3600)
                except Exception as e:
                    log.warning(f"日报生成异常: {e}")
            time.sleep(300)  # 每5分钟检查一次

    def _periodic_scan():
        """定时全市场重扫（后台线程）— 启动立即扫一次，之后每 scan_interval 重扫"""
        # 首次立即扫描（之前漏了！导致系统启动后空转 30 分钟）
        log.info("首次全市场扫描: 开始...")
        try:
            _run_live_scan(engine, pm, notifier, candidates_cache, actionable_cache,
                           use_realtime_prices=True, executor=executor)
            with _scan_lock:
                n_actionable = len(actionable_cache)
            log.info(f"首次扫描完成: {n_actionable} 个可操作信号")
        except Exception as e:
            log.warning(f"首次扫描异常: {e}")

        while engine.is_running:
            time.sleep(scan_interval)
            if not engine.is_running:
                break
            log.info("定时重扫: 开始全市场扫描...")
            try:
                _run_live_scan(engine, pm, notifier, candidates_cache, actionable_cache,
                               use_realtime_prices=True, executor=executor)
                with _scan_lock:
                    n_actionable = len(actionable_cache)
                log.info(f"定时重扫完成: {n_actionable} 个可操作信号")
                if FEISHU_WEBHOOK and n_actionable > 0:
                    notifier.send_text(f"🔄 定时重扫: {n_actionable} 个卖方机会")
            except Exception as e:
                log.warning(f"定时重扫异常: {e}")

    scan_thread = threading.Thread(target=_periodic_scan, daemon=True, name="PeriodicScan")
    scan_thread.start()

    report_thread = threading.Thread(target=_daily_report, daemon=True, name="DailyReport")
    report_thread.start()

    # 风控定时检查线程（每10分钟全维度检查 + 飞书告警）
    risk_check_interval = 600  # 10分钟

    def _periodic_risk_check():
        """定时全维度风控检查（后台线程）"""
        time.sleep(60)  # 等系统启动后再开始
        while engine.is_running:
            try:
                log.info("定时风控检查: 全维度扫描...")
                alerts = risk_control.check_all()
                risk_control.alert_risk(alerts, push_all=False)
                if alerts:
                    n_critical = sum(1 for a in alerts if a.level in (RiskLevel.EMERGENCY, RiskLevel.CRITICAL))
                    n_warning = sum(1 for a in alerts if a.level == RiskLevel.WARNING)
                    log.info(f"定时风控检查: {len(alerts)} 条告警 (紧急={n_critical} 预警={n_warning})")
                else:
                    log.info("定时风控检查: 无告警")
            except Exception as e:
                log.warning(f"定时风控检查异常: {e}")
            time.sleep(risk_check_interval)

    risk_thread = threading.Thread(target=_periodic_risk_check, daemon=True, name="RiskCheck")
    risk_thread.start()

    # 知识库定时收集线程（每30分钟收集一次）
    kb_collect_interval = 1800  # 30分钟

    def _periodic_kb_collect():
        """定时收集知识库数据（后台线程）"""
        time.sleep(120)  # 等系统启动后再开始
        while engine.is_running:
            try:
                log.info("知识库收集: 从各模块收集数据...")
                count = knowledge_base.collect_all(
                    pm=pm, journal=journal, risk_control=risk_control,
                    orchestrator=orchestrator, analytics=analytics,
                )
                log.info(f"知识库收集完成: {count} 条新记录")
            except Exception as e:
                log.warning(f"知识库收集异常: {e}")
            time.sleep(kb_collect_interval)

    kb_thread = threading.Thread(target=_periodic_kb_collect, daemon=True, name="KBCollect")
    kb_thread.start()

    # 6. 交互式 CLI
    log.info("")
    log.info("=" * 60)
    log.info("系统运行中... (Ctrl+C 停止)")
    log.info("=" * 60)
    log.info("  实时数据引擎: 流式推送行情 + Greeks")
    log.info("  巡检Agent: 每30分钟自动巡检持仓风险")
    log.info("  监控Agent: 实时感知异常波动")
    log.info("  定时重扫: 每30分钟全市场重扫")
    log.info("  日报推送: 每日16:00自动推送绩效报告")
    log.info("  命令: status/realtime/patrol/positions/scan/risk/kb/report/ask/help/quit")
    log.info("=" * 60)

    try:
        if not HAS_TTY:
            # 后台模式：主线程长休眠，让后台线程工作
            log.info("主线程进入后台保持模式（每60秒检查一次运行状态）")
            while engine.is_running and not _shutdown_flag:
                time.sleep(60)
            log.info("后台保持模式退出")
            return

        # 有终端：交互式 CLI
        while True:
            try:
                user_input = input("\n[OptionSellerAI] > ").strip()
            except (EOFError, OSError):
                # 终端意外断开时进入后台模式
                log.warning("终端断开，进入后台保持模式")
                while engine.is_running and not _shutdown_flag:
                    time.sleep(60)
                break
            if not user_input:
                continue

            if user_input.lower() in ("quit", "exit", "q", "stop"):
                break

            elif user_input.lower() in ("status", "s"):
                status = orchestrator.get_status()
                summary = pm.get_summary()
                engine_summary = engine.get_summary()
                exec_status = executor.get_status()
                log.info(f"实时数据引擎: {'运行中' if engine.is_running else '已停止'}")
                log.info(f"  合约在线: {engine_summary['cached_quotes']} 个")
                log.info(f"  累计更新: {engine_summary['update_count']} 次")
                log.info(f"  运行时长: {engine_summary['uptime']}")
                log.info(f"交易执行引擎: {'运行中' if executor.is_running else '已停止'}")
                log.info(f"  开仓尝试: {exec_status['stats']['entries_attempted']} 次")
                log.info(f"  开仓成交: {exec_status['stats']['entries_filled']} 次")
                log.info(f"  平仓执行: {exec_status['stats']['exits_executed']} 次")
                log.info(f"  候选等待: {exec_status['candidates_pending']} 个")
                log.info(f"巡检Agent: {'运行中' if status['patrol']['running'] else '未启动'}")
                log.info(f"上次巡检: {status['patrol']['last_patrol']}")
                log.info(f"活跃持仓: {summary['active_positions']} 个")
                log.info(f"已实现盈亏: {summary['total_realized_pnl']:.2f}")
                log.info(f"浮动盈亏: {summary['total_unrealized_pnl']:.2f}")
                log.info(f"候选缓存: {len(candidates_cache)} 个 | 可操作: {len(actionable_cache)} 个")

            elif user_input.lower() in ("realtime", "rt"):
                engine_summary = engine.get_summary()
                log.info("实时数据引擎状态:")
                log.info(f"  运行: {engine_summary['running']}")
                log.info(f"  运行时长: {engine_summary['uptime']}")
                log.info(f"  累计更新: {engine_summary['update_count']}")
                log.info(f"  期货订阅: {engine_summary['subscribed_futures']} 个")
                log.info(f"  期权订阅: {engine_summary['subscribed_options']} 个")
                log.info(f"  缓存行情: {engine_summary['cached_quotes']} 个")
                log.info(f"  期权链: {engine_summary['chains']}")

            elif user_input.lower() in ("patrol", "p"):
                if orchestrator.patrol:
                    orchestrator.patrol._patrol()
                    reports = orchestrator.patrol.recent_reports
                    if reports:
                        log.info("最近巡检报告:")
                        for r in reports[-3:]:
                            log.info(f"  {r}")
                    else:
                        log.info("巡检未发现问题")

            elif user_input.lower() in ("positions", "pos"):
                summary = pm.get_summary()
                for p in summary.get("positions", []):
                    sym = p["symbol"]
                    greeks = engine.get_greeks(sym)
                    greeks_str = f"IV={greeks['iv']*100:.1f}% Delta={greeks['delta']:.4f}" if greeks else ""
                    log.info(f"  {sym}: 盈亏={p.get('pnl_pct', 0)*100:.1f}% "
                             f"{greeks_str} DTE={p.get('entry_dte', 0)}")

            elif user_input.lower() == "scan":
                log.info("手动触发全市场扫描...")
                try:
                    _run_live_scan(engine, pm, notifier, candidates_cache, actionable_cache,
                                   use_realtime_prices=True, executor=executor)
                    log.info(f"手动扫描完成: {len(actionable_cache)} 个可操作信号")
                except Exception as e:
                    log.warning(f"手动扫描异常: {e}")

            elif user_input.lower() in ("risk", "rc"):
                log.info("多维风控矩阵状态:")
                try:
                    status = risk_control.get_status()
                    score = risk_control.comprehensive_score()
                    log.info(f"  综合评分: {status['total_score']}/100 (等级: {status['risk_level']})")
                    log.info(f"  活跃持仓: {status['active_positions']} 个")
                    log.info(f"  保证金占用: {status['margin_usage']}%")
                    log.info(f"  账户权益: {status['total_equity']:.2f}")
                    log.info(f"  Greeks评分: {status['greeks_score']} | 回撤评分: {status['drawdown_score']} | 保证金评分: {status['margin_score']}")
                    log.info(f"  告警总数: {status['alerts_count']} | 规则冲突: {status['conflicts_count']}")

                    # 情景分析摘要
                    scenarios = risk_control.scenario_analysis()
                    if scenarios:
                        worst = min(scenarios, key=lambda s: s["total_pnl"])
                        log.info(f"  最坏情景: [{worst['scenario_name']}] 亏损 {worst['total_pnl']:+.2f} ({worst['pnl_pct']*100:.1f}%)")

                    # 紧急告警
                    recent_alerts = [a for a in risk_control.alert_history[-20:]
                                     if a.level in (RiskLevel.EMERGENCY, RiskLevel.CRITICAL)]
                    if recent_alerts:
                        log.info(f"  最近紧急告警 ({len(recent_alerts)}):")
                        for a in recent_alerts[-5:]:
                            log.info(f"    [{a.level.value}] {a.category}: {a.message[:60]}")
                except Exception as e:
                    log.warning(f"风控状态查询异常: {e}")

            elif user_input.lower() in ("kb", "knowledge"):
                """知识库查询命令"""
                parts = user_input.split(maxsplit=1)
                cmd = parts[0].lower()
                sub = parts[1].strip() if len(parts) > 1 else ""

                if sub == "status":
                    status = knowledge_base.get_status()
                    log.info(f"知识库状态:")
                    log.info(f"  记录总数: {status['total_records']}")
                    log.info(f"  近7天: {status['recent_7d']} | 近30天: {status['recent_30d']}")
                    log.info(f"  按类型: {status['by_type']}")
                    log.info(f"  存储: {status['storage_size']} KB")

                elif sub == "report":
                    report = knowledge_base.generate_learning_report()
                    log.info(f"\n{report}")

                elif sub.startswith("query "):
                    query_type = sub[6:].strip()
                    results = knowledge_base.query(record_type=query_type, limit=10)
                    log.info(f"知识库查询 [{query_type}]: {len(results)} 条结果")
                    for r in results[:5]:
                        log.info(f"  [{r.record_type}] {r.summary[:80]}")

                elif sub.startswith("symbol "):
                    symbol = sub[7:].strip()
                    results = knowledge_base.query(symbol=symbol, limit=10)
                    log.info(f"品种查询 [{symbol}]: {len(results)} 条记录")
                    for r in results[:5]:
                        log.info(f"  [{r.record_type}] {r.summary[:80]}")

                elif sub == "summary":
                    stats = knowledge_base.get_summary_stats()
                    log.info(f"知识库统计:")
                    log.info(f"  总计: {stats['total_records']} 条")
                    for t, c in sorted(stats['by_type'].items(), key=lambda x: x[1], reverse=True):
                        log.info(f"  {t:20s}: {c} 条")

                elif sub == "collect":
                    log.info("手动触发知识库收集...")
                    count = knowledge_base.collect_all(
                        pm=pm, journal=journal, risk_control=risk_control,
                        orchestrator=orchestrator, analytics=analytics,
                    )
                    log.info(f"收集完成: {count} 条新记录")

                elif sub == "distill":
                    log.info("手动触发经验蒸馏...")
                    if orchestrator.distillation:
                        result = orchestrator.distillation.distill_now()
                        if result:
                            pp = result.get("profit_patterns", {})
                            lp = result.get("loss_patterns", {})
                            rules = result.get("experience_rules", [])
                            log.info(f"蒸馏完成: 分析{result['total_records_analyzed']}条记录")
                            log.info(f"  盈利: {pp.get('total_wins', 0)}笔 | 亏损: {lp.get('total_losses', 0)}笔")
                            log.info(f"  经验法则: {len(rules)}条")
                            for r in rules:
                                log.info(f"    - [{r['confidence']}] {r['rule']}")
                        else:
                            log.warning("蒸馏返回空结果，可能知识库数据不足")
                    else:
                        log.warning("蒸馏Agent未初始化")
                else:
                    log.info("知识库命令:")
                    log.info("  kb status         - 知识库状态")
                    log.info("  kb summary        - 统计摘要")
                    log.info("  kb report         - 学习报告")
                    log.info("  kb query <类型>   - 按类型查询 (TradeLesson/RiskEvent/AgentInsight)")
                    log.info("  kb symbol <品种>  - 按品种查询")
                    log.info("  kb collect        - 手动触发收集")
                    log.info("  kb distill        - 手动触发经验蒸馏")

            elif user_input.lower() in ("report", "r"):
                log.info("生成绩效报告...")
                try:
                    report = analytics.daily_report()
                    log.info(f"\n{report['text']}")
                    analytics.push_report(report, "daily")
                    log.info("报告已推送至飞书")
                except Exception as e:
                    log.warning(f"报告生成异常: {e}")

            elif user_input.lower() == "weekly":
                log.info("生成周度绩效报告...")
                try:
                    report = analytics.weekly_report()
                    log.info(f"\n{report['text']}")
                    analytics.push_report(report, "weekly")
                    log.info("周报已推送至飞书")
                except Exception as e:
                    log.warning(f"周报生成异常: {e}")

            elif user_input.lower().startswith("ask "):
                question = user_input[4:]
                if orchestrator.qa:
                    answer = orchestrator.qa.query(question)
                    log.info(f"QA: {answer}")

            elif user_input.lower() in ("help", "h", "?"):
                log.info("命令列表:")
                log.info("  status/s         - 系统状态")
                log.info("  realtime/rt      - 实时数据引擎状态")
                log.info("  patrol/p         - 手动触发巡检")
                log.info("  positions/pos    - 查看持仓及实时Greeks")
                log.info("  scan             - 手动全市场扫描")
                log.info("  risk/rc          - 多维风控矩阵状态（评分/情景/告警）")
                log.info("  kb/knowledge     - 知识库查询（status/report/query/collect）")
                log.info("  ask <问题>       - 问答Agent")
                log.info("  quit/q           - 退出系统")

            else:
                log.info(f"未知命令: '{user_input}'，输入 'help' 查看帮助")

    except KeyboardInterrupt:
        log.info("收到中断信号")

    finally:
        # 7. 清理
        log.info("正在停止系统...")
        engine.stop()
        executor.stop()
        orchestrator.stop_all()
        log.info(f"系统已退出（{ACCOUNT_MODE}）")

        if FEISHU_WEBHOOK:
            notifier.send_text(f"🔴 期权卖方AI交易系统已停止（{ACCOUNT_MODE}）")


# ======================================================================
# 实时扫描辅助函数
# ======================================================================
def _run_live_scan(engine, pm, notifier, candidates_cache, actionable_cache,
                   use_realtime_prices=False, executor=None):
    """在后台线程中执行全市场扫描，并缓存结果

    使用独立线程 + 独立 TqApi 连接进行扫描，主线程不阻塞。
    扫描完成后自动注入交易执行引擎。

    Args:
        engine: RealTimeDataEngine 实例
        pm: PositionManager 实例
        notifier: FeishuNotifier 实例
        candidates_cache: list, 用于存储扫描结果（外部可变）
        actionable_cache: list, 用于存储信号评估结果（外部可变）
        use_realtime_prices: 是否用实时引擎的最新行情更新候选价格
        executor: TradeExecutor 实例（可选，用于注入候选）
    """
    import threading

    def _scan_worker():
        """后台扫描线程（独立 TqApi 连接，带超时保护）"""
        from short_option_scanner import (
            TQ_USER, TQ_PASS, TOP_N, DTE_MIN, DTE_MAX, WIN_RATE_MIN, WIN_RATE_MAX,
            DELTA_MIN, DELTA_MAX, SCAN_TIMEOUT,
            discover_main_futures, scan_underlying_options,
            compute_iv_greeks, compute_price_limit_stress, rank_and_display,
        )
        from openvlab_data import enrich_candidate, clear_cache as ov_clear_cache
        from tqsdk import TqApi, TqAuth

        scan_log = logging.getLogger("ScanWorker")
        scan_log.info("后台扫描线程启动...")

        try:
            scan_api = TqApi(auth=TqAuth(TQ_USER, TQ_PASS))
            # 等待连接建立（最多5秒）
            scan_api.wait_update(deadline=time.time() + 5.0)
        except Exception as e:
            scan_log.warning(f"扫描 API 连接失败: {e}")
            return

        try:
            futures, underlying_to_options = discover_main_futures(scan_api)
            scan_log.info(f"发现 {len(futures)} 个主力合约")

            # 订阅期权链到实时引擎（使用扫描 API 已发现的期权映射，避免引擎 API 重新查询）
            if not engine._chain_cache:
                for underlying in futures[:15]:
                    opts = underlying_to_options.get(underlying, [])
                    if opts:
                        # 取前 max_options 个
                        engine._chain_cache[underlying] = opts[:15]
                        engine.subscribe(opts[:15])
                        scan_log.info(f"订阅期权链: {underlying} → {len(opts[:15])} 个期权")
                    else:
                        scan_log.warning(f"未找到 {underlying} 的期权合约（扫描结果中无匹配）")

            # 全市场扫描
            all_candidates = []
            scan_start = time.time()
            for i, underlying in enumerate(futures, 1):
                if time.time() - scan_start > SCAN_TIMEOUT * 10:
                    scan_log.warning(f"扫描超时，已处理 {i-1}/{len(futures)}")
                    break
                opts = underlying_to_options.get(underlying, [])
                if not opts:
                    continue
                try:
                    candidates = scan_underlying_options(scan_api, underlying, opts)
                    if candidates:
                        all_candidates.extend(candidates)
                except Exception:
                    continue

            scan_log.info(f"全市场扫描完成，共 {len(all_candidates)} 个候选")

            if not all_candidates:
                scan_log.warning("扫描无结果")
                return

            # 深度验证
            all_candidates.sort(key=lambda x: x["annualized_return"] * x["win_rate"], reverse=True)
            verify_pool = all_candidates[:TOP_N * 3]

            for c in verify_pool:
                try:
                    greeks = compute_iv_greeks(scan_api, c["symbol"], c["underlying"])
                    c.update(greeks)
                except Exception:
                    pass

            # 用实时引擎的最新行情更新价格
            if use_realtime_prices:
                rt_quotes = engine.get_all_quotes()
                for c in verify_pool:
                    sym = c["symbol"]
                    if sym in rt_quotes:
                        q = rt_quotes[sym]
                        c["underlying_price"] = q.get("last_price", c.get("underlying_price", 0))
                        c["bid_price"] = q.get("bid_price", c.get("bid_price", 0))
                        c["ask_price"] = q.get("ask_price", c.get("ask_price", 0))

            # Delta + 压力测试过滤
            filtered = []
            for c in verify_pool:
                delta = abs(c.get("delta", 0))
                if delta <= 0 or delta < DELTA_MIN or delta > DELTA_MAX:
                    continue
                stress = compute_price_limit_stress(c)
                c.update(stress)
                if c["option_class"] == "CALL" and stress.get("call_safe_pct", 0) <= 0:
                    continue
                if c["option_class"] == "PUT" and stress.get("put_safe_pct", 0) <= 0:
                    continue
                filtered.append(c)

            # OpenVlab 增强
            ov_ok = 0
            ov_fail = 0
            for c in filtered:
                try:
                    enrich_candidate(c, iv_history_days=7)
                    ov_ok += 1
                except Exception as _e:
                    ov_fail += 1
                    if ov_fail <= 3:
                        scan_log.warning(f"OpenVlab enrich fail {c.get('symbol','?')}: {type(_e).__name__}: {_e}")
            ov_clear_cache()
            scan_log.info(f"OpenVlab enrich: {ov_ok} 成功 / {ov_fail} 失败")

            # 更新缓存
            candidates_cache.clear()
            candidates_cache.extend([c for c in filtered if c.get("iv", 0) > 0] or filtered)
            rank_and_display(candidates_cache)

            # 信号评估
            actionable_cache.clear()
            actionables = evaluate_and_suggest(candidates_cache, pm, notifier)
            actionable_cache.extend(actionables)

            # 输出交易建议
            suggestions = generate_trade_suggestions(actionables, pm)
            scan_log.info("")
            scan_log.info("=" * 60)
            scan_log.info("交易建议（实时更新）")
            scan_log.info("=" * 60)
            for s in suggestions[:5]:
                scan_log.info(f"  {s['symbol']:<24} {s['option_class']:<6} "
                              f"行权={s['strike']:.0f} 权利金={s['entry_price']:.2f} "
                              f"IV={s['iv']*100:.1f}% DTE={s['dte']}天 "
                              f"Delta={s['delta']:.4f} → {s['reason']}")

            # 注入交易执行引擎
            if executor is not None:
                executor.update_candidates(candidates_cache, actionables)

        except Exception as e:
            scan_log.warning(f"扫描异常: {e}")
        finally:
            try:
                scan_api.close()
            except Exception:
                pass
            scan_log.info("后台扫描线程结束")

    # 启动后台扫描线程
    t = threading.Thread(target=_scan_worker, daemon=True, name="ScanWorker")
    t.start()
    log.info("后台扫描线程已启动（独立 TqApi 连接，不影响主线程）")


# ======================================================================
# 回测模式
# ======================================================================
def run_backtest_mode():
    """回测模式：下载数据 → 运行回测 → 输出报告 → 飞书推送"""
    from data_downloader import download_data
    from backtest_engine import BacktestEngine, print_backtest_report, save_backtest_report

    log.info("")
    log.info("█" * 60)
    log.info("█  期权卖方AI交易系统 — 回测模式")
    log.info("█" * 60)

    notifier = FeishuNotifier()

    # Step 1: 下载历史数据
    log.info("\n[Step 1/3] 下载历史数据...")
    dl_result = download_data(months=3)
    futures_count = len(dl_result.get("futures", {}))
    options_count = len(dl_result.get("options", {}))
    if futures_count == 0 and options_count == 0:
        log.error("数据下载失败，无法继续回测")
        return

    # Step 2: 运行回测
    log.info(f"\n[Step 2/3] 运行回测引擎...")
    engine = BacktestEngine(data_dir=dl_result.get("data_dir", "./data"))
    result = engine.run()

    if result.total_trades == 0:
        log.warning("回测未产生交易，请检查数据质量和回测参数")
        return

    # Step 3: 输出报告
    log.info(f"\n[Step 3/3] 输出绩效报告...")
    print_backtest_report(result)
    save_backtest_report(result)

    # 飞书推送回测报告
    if FEISHU_WEBHOOK:
        report_msg = (
            f"**回测报告**\n"
            f"期间: {result.start_date} ~ {result.end_date} ({result.trading_days}天)\n"
            f"---\n"
            f"总交易: **{result.total_trades}** 笔\n"
            f"胜率: **{result.win_rate*100:.1f}%**\n"
            f"总收益: **{result.total_return*100:+.2f}%**\n"
            f"年化收益: **{result.annualized_return*100:+.2f}%**\n"
            f"夏普比率: **{result.sharpe_ratio:.2f}**\n"
            f"最大回撤: **{result.max_drawdown*100:.2f}%**\n"
            f"盈亏比: **{result.profit_factor:.2f}**\n"
            f"平均盈利: {result.avg_win:+.2f} | 平均亏损: {result.avg_loss:+.2f}\n"
            f"平均持仓: {result.avg_holding_days:.1f} 天\n"
            f"---\n"
            f"数据: {futures_count} 期货 + {options_count} 期权"
        )
        notifier.send_trade_alert("回测绩效报告", report_msg, "info")

    log.info("\n回测完成")


# ======================================================================
# 入口
# ======================================================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="期权卖方AI交易系统",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python main.py scan      仅扫描，输出排名
  python main.py trade     扫描 + 信号评估 + 开仓建议
  python main.py live      完整闭环（扫描+信号+Agent+飞书通知）
  python main.py download  下载历史数据（回测前置）
  python main.py backtest  历史回测 + 绩效报告 + 飞书推送
  python main.py optimize  参数优化器（Grid Search 回测驱动）
        """,
    )
    parser.add_argument(
        "mode", nargs="?", default="scan",
        choices=["scan", "trade", "live", "download", "backtest", "optimize"],
        help="运行模式 (默认: scan)"
    )
    parser.add_argument("--grid", choices=["quick", "coarse", "fine"], default="quick",
                        help="参数搜索精度 (optimize 模式, 默认: quick)")
    parser.add_argument("--max-trials", type=int, default=100, help="最大组合数 (optimize 模式)")
    parser.add_argument("--timeout", type=int, default=30, help="超时分钟数 (optimize 模式)")
    parser.add_argument("--output", default="best_params.json", help="结果输出路径")
    args = parser.parse_args()

    if args.mode == "scan":
        run_scan()

    elif args.mode == "trade":
        candidates = run_scan()
        if candidates:
            pm = PositionManager()
            notifier = FeishuNotifier()
            actionable = evaluate_and_suggest(candidates, pm, notifier)
            suggestions = generate_trade_suggestions(actionable, pm)
            log.info("")
            log.info("=" * 60)
            log.info("开仓建议 (不入场，仅供参考)")
            log.info("=" * 60)
            for s in suggestions[:5]:
                log.info(f"  {s['symbol']:<24} {s['option_class']:<6} "
                         f"权利金={s['entry_price']:.2f} "
                         f"IV={s['iv']*100:.1f}% DTE={s['dte']}天 "
                         f"→ {s['reason']}")

    elif args.mode == "live":
        run_live_mode()

    elif args.mode == "download":
        from data_downloader import download_data
        download_data(months=3)

    elif args.mode == "backtest":
        run_backtest_mode()

    elif args.mode == "optimize":
        from parameter_optimizer import ParameterOptimizer, QUICK_PARAM_SPACE, DEFAULT_PARAM_SPACE, FINE_PARAM_SPACE

        if args.grid == "quick":
            space = QUICK_PARAM_SPACE
        elif args.grid == "fine":
            space = FINE_PARAM_SPACE
        else:
            space = DEFAULT_PARAM_SPACE

        log.info("=" * 60)
        log.info(f"参数优化器 — Grid Search ({args.grid})")
        log.info(f"数据: ./data")
        log.info(f"搜索空间: {len(space)} 个参数")
        log.info(f"最大组合: {args.max_trials}")
        log.info(f"超时: {args.timeout} 分钟")
        log.info("=" * 60)

        optimizer = ParameterOptimizer(data_dir="./data", capital=200000)
        result = optimizer.run(param_space=space, max_trials=args.max_trials,
                               timeout_minutes=args.timeout)

        if result.total_trials > 0:
            optimizer.save_result(result, args.output)

            # 生成可读报告
            log.info("")
            log.info("=" * 60)
            log.info("推荐配置更新")
            log.info("=" * 60)
            log.info("将以下参数应用到 .env 或直接修改配置文件:")
            for k, v in result.best_params.items():
                log.info(f"  {k:20s} = {v}")
            log.info("")
            log.info(f"或运行: python main.py optimize --apply {args.output}")
        else:
            log.warning("参数优化未产生结果，请检查数据")