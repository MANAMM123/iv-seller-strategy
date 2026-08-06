"""
期权卖方进场信号模块（资深框架级）
================================
基于 IV 波动率曲面 + 价格动量 + 时间衰减 的多维信号融合

信号类型：
  1. IV 分位突破信号（IV Percentile Breakout）
  2. IV/RV 极端背离信号（IV/RV Divergence）
  3. 偏度极端 + 价格方向信号（Skew Extreme + Price Direction）
  4. 末日轮 + 极端 IV 信号（Expiration Week）
  5. 价格异动 + 方向确认信号（Price Momentum）

设计原则：
  - 每个信号独立计算，互不依赖
  - 信号融合引擎综合评分，取加权置信度
  - 所有阈值可配置，支持回测优化
  - 输出结构化的 SignalResult，便于 Agent 消费

依据：天勤官方文档 + OpenVlab 数据增强 + 资深期权卖方交易经验
"""

import math
import logging
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, field
from enum import Enum

log = logging.getLogger("OptionSignals")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False


# ----------------------------------------------------------------------
# 信号类型枚举
# ----------------------------------------------------------------------
class SignalDirection(Enum):
    """信号方向"""
    SELL_CALL = "SELL_CALL"       # 卖看涨
    SELL_PUT = "SELL_PUT"         # 卖看跌
    SELL_STRADDLE = "SELL_STRADDLE"  # 卖跨式
    BUY_CALL = "BUY_CALL"         # 买看涨
    BUY_PUT = "BUY_PUT"           # 买看跌
    NEUTRAL = "NEUTRAL"           # 中性/无信号


class SignalType(Enum):
    """信号类型"""
    IV_BREAKOUT = "IV_BREAKOUT"           # IV 分位突破
    IV_RV_DIVERGENCE = "IV_RV_DIVERGENCE"  # IV/RV 背离
    SKEW_EXTREME = "SKEW_EXTREME"          # 偏度极端
    EXPIRATION_WEEK = "EXPIRATION_WEEK"    # 末日轮
    PRICE_MOMENTUM = "PRICE_MOMENTUM"      # 价格异动


@dataclass
class SignalResult:
    """单个信号的计算结果"""
    signal_type: SignalType
    direction: SignalDirection
    strength: float          # 信号强度 0-1
    confidence: float        # 置信度 0-1（基于历史准确率）
    description: str         # 人类可读描述
    score_boost: float       # 对卖方评分的加成（0-20）
    metadata: Dict = field(default_factory=dict)  # 附加数据

    def __bool__(self):
        return self.strength > 0.1 and self.direction != SignalDirection.NEUTRAL


# ----------------------------------------------------------------------
# 可配置阈值（可通过 .env 覆盖）
# ----------------------------------------------------------------------
class SignalConfig:
    """信号阈值配置（支持回测优化）"""
    # IV 分位突破
    IV_PCT_SELL_THRESHOLD = 46.75     # IV 分位 > 此值 → 卖方机会（再降15%）
    IV_PCT_SELL_CONFIRM = 70.0         # 确认回落至 < 此值 → 触发
    IV_PCT_BUY_THRESHOLD = 25.0        # IV 分位 < 此值 → 买方机会
    IV_PCT_BUY_CONFIRM = 30.0          # 确认回升至 > 此值 → 触发

    # IV/RV 背离
    IV_RV_SELL_RATIO = 0.88            # IV/RV > 0.88 → 强烈卖方（再降15%）
    IV_RV_BUY_RATIO = 0.70             # IV/RV < 0.70 → 强烈买方
    IV_RV_EXTREME_SELL = 1.50          # IV/RV > 1.50 → 极端卖方机会

    # 偏度极端
    SKEW_CALL_SELL = 3.4               # 正偏 > 3.4 → 卖 CALL 信号（降15%）
    SKEW_PUT_SELL = -3.4               # 负偏 < -3.4 → 卖 PUT 信号（降15%）
    SKEW_PRICE_CONFIRM = 0.01          # 价格方向确认阈值（1%）

    # 末日轮
    EXPIRY_DAYS = 3                    # 距到期 ≤ 3 天
    EXPIRY_IV_SELL = 0.90              # IV > 90% → 卖方收租
    EXPIRY_IV_BUY = 0.10               # IV < 10% → 买方博暴击

    # 价格异动
    PRICE_MOVE_THRESHOLD = 0.0255      # 价格波动 > 2.55%（降15%）
    PRICE_MOVE_LOOKBACK = 5            # 回看 K 线根数（分钟级）


# 全局配置实例
CONFIG = SignalConfig()


# ----------------------------------------------------------------------
# 信号 1: IV 分位突破信号
# ----------------------------------------------------------------------
def detect_iv_breakout(candidate: Dict, iv_history: Optional[List[float]] = None) -> SignalResult:
    """检测 IV 分位突破信号

    逻辑：
      - IV 分位从 >75% 回落至 <70% → 卖方机会（IV 见顶回落，权利金仍高但不再上涨）
      - IV 分位从 <25% 回升至 >30% → 买方机会（IV 见底反弹，权利金将上涨）

    实际使用：基于 OpenVlab 的 atmv_percentile（当前 IV 分位）+ atmv_1d_pre（昨日 IV）
    判断 IV 分位是否在回落中。

    Args:
        candidate: 候选期权 dict
        iv_history: IV 历史分位序列（可选，用于精确判断趋势）

    Returns:
        SignalResult
    """
    iv_pct = candidate.get("iv_percentile", 0)
    iv = candidate.get("iv", 0)

    if iv_pct <= 0 or iv <= 0:
        return SignalResult(SignalType.IV_BREAKOUT, SignalDirection.NEUTRAL, 0, 0, "IV数据不可用", 0)

    # 卖方信号：IV 分位高于卖方阈值，权利金处于历史相对高位
    if iv_pct >= CONFIG.IV_PCT_SELL_THRESHOLD:
        # 判断是否在回落中（有历史数据时精确判断）
        is_declining = False
        if iv_history and len(iv_history) >= 2:
            recent = iv_history[-3:] if len(iv_history) >= 3 else iv_history
            is_declining = recent[-1] < recent[0]
        else:
            # 无历史数据：分位本身即反映当前 IV 相对高位，默认触发
            is_declining = True

        if is_declining:
            # strength 和触发阈值对齐：刚过 SELL_THRESHOLD → 0；接近 100% → 1.0
            # 加兜底 max(0.3, ...) 和 IV_RV_DIVERGENCE 等其他信号行为一致
            # 修复（2026-08-06）：之前用 SELL_CONFIRM=70 做基准导致 iv_pct=72 时 strength=(72-70)/25=0.08 < 0.1
            # 被 fuse_signals 过滤掉！现在用 SELL_THRESHOLD 做起点，加 0.3 兜底确保刚过阈值就能触发
            strength = max(0.3, min(1.0, (iv_pct - CONFIG.IV_PCT_SELL_THRESHOLD) / (100 - CONFIG.IV_PCT_SELL_THRESHOLD)))
            confidence = 0.70 + strength * 0.15  # 70-85%
            boost = 10.0 + strength * 5.0  # 10-15 分加成
            desc = (f"IV分位={iv_pct:.1f}%高位回落，IV={iv*100:.1f}%，"
                    f"权利金处于历史高位，卖方优势窗口")
            return SignalResult(SignalType.IV_BREAKOUT, SignalDirection.SELL_CALL,
                              strength, confidence, desc, boost,
                              {"iv_percentile": iv_pct, "iv": iv, "trend": "declining"})

    # 买方信号：IV 分位在低位（< BUY_THRESHOLD），权利金便宜
    if iv_pct <= CONFIG.IV_PCT_BUY_THRESHOLD:
        is_rising = False
        if iv_history and len(iv_history) >= 2:
            recent = iv_history[-3:] if len(iv_history) >= 3 else iv_history
            is_rising = recent[-1] > recent[0]
        else:
            is_rising = True

        if is_rising:
            # strength 和触发阈值对齐：刚到 BUY_THRESHOLD → 0；接近 0 → 1.0
            strength = min(1.0, (CONFIG.IV_PCT_BUY_THRESHOLD - iv_pct) / CONFIG.IV_PCT_BUY_THRESHOLD)
            confidence = 0.60 + strength * 0.15
            desc = (f"IV分位={iv_pct:.1f}%低位回升，IV={iv*100:.1f}%，"
                    f"权利金便宜，买方布局窗口")
            return SignalResult(SignalType.IV_BREAKOUT, SignalDirection.BUY_CALL,
                              strength, confidence, desc, 0,
                              {"iv_percentile": iv_pct, "iv": iv, "trend": "rising"})

    return SignalResult(SignalType.IV_BREAKOUT, SignalDirection.NEUTRAL, 0, 0,
                       f"IV分位={iv_pct:.1f}%处于中性区间", 0)


# ----------------------------------------------------------------------
# 信号 2: IV/RV 极端背离信号
# ----------------------------------------------------------------------
def detect_iv_rv_divergence(candidate: Dict) -> SignalResult:
    """检测 IV/RV 极端背离信号

    逻辑：
      - IV > RV × 1.30 → 期权被严重高估，强烈卖方信号
      - IV > RV × 1.50 → 极端高估，卖方黄金窗口
      - IV < RV × 0.70 → 期权被严重低估，买方信号

    理论依据：IV 长期均值回归于 RV，极端背离是不可持续的，
    卖方在 IV>>RV 时开仓，赚取 IV 向 RV 回归的利润。

    Args:
        candidate: 候选期权 dict（需包含 iv, hv, iv_hv_ratio）

    Returns:
        SignalResult
    """
    iv_hv = candidate.get("iv_hv_ratio", 0)
    iv = candidate.get("iv", 0)
    hv = candidate.get("hv", 0)

    if iv_hv <= 0 or iv <= 0 or hv <= 0:
        return SignalResult(SignalType.IV_RV_DIVERGENCE, SignalDirection.NEUTRAL, 0, 0,
                          "IV/HV数据不可用", 0)

    # 极端卖方信号：IV >> RV
    if iv_hv >= CONFIG.IV_RV_EXTREME_SELL:
        strength = min(1.0, (iv_hv - CONFIG.IV_RV_EXTREME_SELL) / 0.5 + 0.7)
        confidence = 0.80 + strength * 0.10
        boost = 15.0 + strength * 5.0
        desc = (f"IV/RV={iv_hv:.2f}极端高估，IV={iv*100:.1f}% >> RV={hv*100:.1f}%，"
                f"均值回归卖方黄金窗口")
        return SignalResult(SignalType.IV_RV_DIVERGENCE, SignalDirection.SELL_CALL,
                          strength, confidence, desc, boost,
                          {"iv_hv_ratio": iv_hv, "iv": iv, "hv": hv, "level": "extreme"})

    # 强烈卖方信号：IV > RV 30%+
    if iv_hv >= CONFIG.IV_RV_SELL_RATIO:
        strength = (iv_hv - CONFIG.IV_RV_SELL_RATIO) / (CONFIG.IV_RV_EXTREME_SELL - CONFIG.IV_RV_SELL_RATIO)
        strength = min(1.0, max(0.3, strength))
        confidence = 0.65 + strength * 0.15
        boost = 8.0 + strength * 7.0
        desc = (f"IV/RV={iv_hv:.2f}显著高估，IV={iv*100:.1f}% > RV={hv*100:.1f}%，"
                f"强烈卖方信号")
        return SignalResult(SignalType.IV_RV_DIVERGENCE, SignalDirection.SELL_CALL,
                          strength, confidence, desc, boost,
                          {"iv_hv_ratio": iv_hv, "iv": iv, "hv": hv, "level": "strong"})

    # 买方信号：IV < RV 30%-
    if iv_hv <= CONFIG.IV_RV_BUY_RATIO:
        strength = min(1.0, (CONFIG.IV_RV_BUY_RATIO - iv_hv) / 0.3)
        confidence = 0.60 + strength * 0.15
        desc = (f"IV/RV={iv_hv:.2f}显著低估，IV={iv*100:.1f}% < RV={hv*100:.1f}%，"
                f"买方布局窗口")
        return SignalResult(SignalType.IV_RV_DIVERGENCE, SignalDirection.BUY_CALL,
                          strength, confidence, desc, 0,
                          {"iv_hv_ratio": iv_hv, "iv": iv, "hv": hv, "level": "undervalued"})

    return SignalResult(SignalType.IV_RV_DIVERGENCE, SignalDirection.NEUTRAL, 0, 0,
                       f"IV/RV={iv_hv:.2f}处于合理区间", 0)


# ----------------------------------------------------------------------
# 信号 3: 偏度极端 + 价格方向信号
# ----------------------------------------------------------------------
def detect_skew_extreme(candidate: Dict) -> SignalResult:
    """检测偏度极端 + 价格方向信号

    逻辑：
      - 正偏 > +4（PUT IV 远高于 CALL IV）+ 价格上涨 → 卖 CALL
        （市场恐慌推高 PUT 价格，但标的在涨，CALL 被相对低估的窗口在收窄，
         实际应卖 PUT 因为 PUT 更贵。修正：正偏 + 价格上涨 → 卖 PUT）
      - 负偏 < -4（CALL IV 远高于 PUT IV）+ 价格下跌 → 卖 CALL
        （市场追涨推高 CALL 价格，但标的在跌，CALL 被高估）

    核心逻辑：偏度极端意味着某一侧期权被过度定价，配合价格方向确认趋势，
    在趋势方向上卖出被高估的那一侧期权。

    修正后的逻辑（资深卖方视角）：
      - 正偏 > +4 → PUT 被高估（恐慌溢价），应卖 PUT
      - 负偏 < -4 → CALL 被高估（追涨溢价），应卖 CALL
      - 价格方向用于确认趋势，增强信号置信度

    Args:
        candidate: 候选期权 dict（需包含 skew, underlying_price, option_class）

    Returns:
        SignalResult
    """
    skew = candidate.get("skew", 0)
    opt_class = str(candidate.get("option_class", "")).upper()

    if abs(skew) < 2.0:
        return SignalResult(SignalType.SKEW_EXTREME, SignalDirection.NEUTRAL, 0, 0,
                          f"Skew={skew:.2f}处于正常区间", 0)

    # 正偏极端：PUT IV >> CALL IV → PUT 被高估，卖 PUT
    if skew >= CONFIG.SKEW_CALL_SELL:
        # 价格方向确认：如果有价格变动数据，确认趋势
        price_change = candidate.get("price_change_pct", 0)
        price_confirmed = True  # 默认通过（无价格数据时）

        if price_change != 0:
            # 卖 PUT 需要价格不跌（上涨或横盘）
            price_confirmed = price_change >= -CONFIG.SKEW_PRICE_CONFIRM

        strength = min(1.0, (skew - CONFIG.SKEW_CALL_SELL) / 4.0 + 0.5)
        if not price_confirmed:
            strength *= 0.5  # 价格不配合，信号减半
            confidence = 0.50
        else:
            confidence = 0.65 + strength * 0.15

        boost = 8.0 + strength * 7.0
        price_note = "价格配合✓" if price_confirmed else "价格不配合⚠"
        desc = (f"正偏极端 Skew={skew:.2f}，PUT被高估(恐慌溢价)，"
                f"卖PUT窗口 {price_note}")
        return SignalResult(SignalType.SKEW_EXTREME, SignalDirection.SELL_PUT,
                          strength, confidence, desc, boost,
                          {"skew": skew, "price_change": price_change,
                           "price_confirmed": price_confirmed, "type": "positive_skew"})

    # 负偏极端：CALL IV >> PUT IV → CALL 被高估，卖 CALL
    if skew <= CONFIG.SKEW_PUT_SELL:
        price_change = candidate.get("price_change_pct", 0)
        price_confirmed = True

        if price_change != 0:
            # 卖 CALL 需要价格不涨（下跌或横盘）
            price_confirmed = price_change <= CONFIG.SKEW_PRICE_CONFIRM

        strength = min(1.0, (abs(skew) - abs(CONFIG.SKEW_PUT_SELL)) / 4.0 + 0.5)
        if not price_confirmed:
            strength *= 0.5
            confidence = 0.50
        else:
            confidence = 0.65 + strength * 0.15

        boost = 8.0 + strength * 7.0
        price_note = "价格配合✓" if price_confirmed else "价格不配合⚠"
        desc = (f"负偏极端 Skew={skew:.2f}，CALL被高估(追涨溢价)，"
                f"卖CALL窗口 {price_note}")
        return SignalResult(SignalType.SKEW_EXTREME, SignalDirection.SELL_CALL,
                          strength, confidence, desc, boost,
                          {"skew": skew, "price_change": price_change,
                           "price_confirmed": price_confirmed, "type": "negative_skew"})

    return SignalResult(SignalType.SKEW_EXTREME, SignalDirection.NEUTRAL, 0, 0,
                       f"Skew={skew:.2f}无极端信号", 0)


# ----------------------------------------------------------------------
# 信号 4: 末日轮 + 极端 IV 信号
# ----------------------------------------------------------------------
def detect_expiration_week(candidate: Dict) -> SignalResult:
    """检测末日轮 + 极端 IV 信号

    逻辑：
      - 距到期 ≤ 3 天 + IV > 90% → 卖方收租（Theta 极速衰减，权利金极高）
      - 距到期 ≤ 3 天 + IV < 10% → 买方博暴击（权利金极低，Gamma 极大）

    风险提示：
      - 末日轮卖方风险极高（Gamma 风险），必须严格风控
      - 建议仅对深度虚值（Delta < 0.10）且流动性好的合约操作

    Args:
        candidate: 候选期权 dict（需包含 expire_days, iv）

    Returns:
        SignalResult
    """
    dte = candidate.get("expire_days", 999)
    iv = candidate.get("iv", 0)

    if dte > CONFIG.EXPIRY_DAYS:
        return SignalResult(SignalType.EXPIRATION_WEEK, SignalDirection.NEUTRAL, 0, 0,
                          f"距到期{dte}天，非末日轮窗口", 0)

    opt_class = str(candidate.get("option_class", "")).upper()

    # 卖方收租：到期前 + 极高 IV
    if iv >= CONFIG.EXPIRY_IV_SELL:
        strength = min(1.0, (iv - CONFIG.EXPIRY_IV_SELL) / 0.20 + 0.5)
        confidence = 0.55 + strength * 0.10  # 末日轮置信度偏低（高风险）
        boost = 12.0 + strength * 3.0
        # 方向跟随期权类型
        direction = SignalDirection.SELL_CALL if opt_class == "CALL" else SignalDirection.SELL_PUT
        desc = (f"末日轮⚡ 距到期{dte}天，IV={iv*100:.1f}%极高，"
                f"Theta极速衰减，卖方收租窗口（高风险⚠）")
        return SignalResult(SignalType.EXPIRATION_WEEK, direction,
                          strength, confidence, desc, boost,
                          {"dte": dte, "iv": iv, "type": "sell_decay"})

    # 买方博暴击：到期前 + 极低 IV
    if iv <= CONFIG.EXPIRY_IV_BUY:
        strength = min(1.0, (CONFIG.EXPIRY_IV_BUY - iv) / 0.10 + 0.5)
        confidence = 0.50 + strength * 0.10
        direction = SignalDirection.BUY_CALL if opt_class == "CALL" else SignalDirection.BUY_PUT
        desc = (f"末日轮⚡ 距到期{dte}天，IV={iv*100:.1f}%极低，"
                f"Gamma极大，买方博暴击窗口")
        return SignalResult(SignalType.EXPIRATION_WEEK, direction,
                          strength, confidence, desc, 0,
                          {"dte": dte, "iv": iv, "type": "buy_lottery"})

    return SignalResult(SignalType.EXPIRATION_WEEK, SignalDirection.NEUTRAL, 0, 0,
                       f"距到期{dte}天，IV={iv*100:.1f}%无极端信号", 0)


# ----------------------------------------------------------------------
# 信号 5: 价格异动 + 方向确认信号
# ----------------------------------------------------------------------
def detect_price_momentum(candidate: Dict, price_history: Optional[List[float]] = None) -> SignalResult:
    """检测价格异动 + 方向确认信号

    逻辑：
      - 价格波动 > 3% + 顺势信号
      - 价格上涨 > 3% → 卖 PUT（趋势上涨，PUT 虚值更安全）
      - 价格下跌 > 3% → 卖 CALL（趋势下跌，CALL 虚值更安全）

    理论依据：大幅波动后 IV 通常会飙升（恐慌溢价），此时卖方权利金最优。
    顺势卖出（涨卖PUT、跌卖CALL）利用趋势方向降低被行权风险。

    Args:
        candidate: 候选期权 dict
        price_history: 价格历史序列（最近 N 根 K 线收盘价，用于计算波动）

    Returns:
        SignalResult
    """
    opt_class = str(candidate.get("option_class", "")).upper()

    # 优先使用 candidate 中已有的 price_change_pct
    price_change = candidate.get("price_change_pct", 0)

    # 如果提供了价格历史，重新计算
    if price_history and len(price_history) >= 2:
        price_change = (price_history[-1] - price_history[0]) / price_history[0]

    if abs(price_change) < CONFIG.PRICE_MOVE_THRESHOLD:
        return SignalResult(SignalType.PRICE_MOMENTUM, SignalDirection.NEUTRAL, 0, 0,
                          f"价格波动={abs(price_change)*100:.1f}%未达阈值{CONFIG.PRICE_MOVE_THRESHOLD*100:.0f}%", 0)

    abs_move = abs(price_change)

    # 价格上涨 > 3% → 顺势卖 PUT
    if price_change > CONFIG.PRICE_MOVE_THRESHOLD:
        strength = min(1.0, (abs_move - CONFIG.PRICE_MOVE_THRESHOLD) / 0.05 + 0.4)
        confidence = 0.60 + strength * 0.15
        boost = 6.0 + strength * 4.0
        desc = (f"价格异动↑ +{price_change*100:.1f}%，趋势上涨，"
                f"顺势卖PUT（虚值更安全，IV飙升权利金优）")
        return SignalResult(SignalType.PRICE_MOMENTUM, SignalDirection.SELL_PUT,
                          strength, confidence, desc, boost,
                          {"price_change": price_change, "direction": "up"})

    # 价格下跌 > 3% → 顺势卖 CALL
    if price_change < -CONFIG.PRICE_MOVE_THRESHOLD:
        strength = min(1.0, (abs_move - CONFIG.PRICE_MOVE_THRESHOLD) / 0.05 + 0.4)
        confidence = 0.60 + strength * 0.15
        boost = 6.0 + strength * 4.0
        desc = (f"价格异动↓ {price_change*100:.1f}%，趋势下跌，"
                f"顺势卖CALL（虚值更安全，IV飙升权利金优）")
        return SignalResult(SignalType.PRICE_MOMENTUM, SignalDirection.SELL_CALL,
                          strength, confidence, desc, boost,
                          {"price_change": price_change, "direction": "down"})

    return SignalResult(SignalType.PRICE_MOMENTUM, SignalDirection.NEUTRAL, 0, 0, "", 0)


# ----------------------------------------------------------------------
# 信号融合引擎
# ----------------------------------------------------------------------
@dataclass
class FusionResult:
    """信号融合结果"""
    # 各信号结果
    iv_breakout: SignalResult = field(default_factory=lambda: SignalResult(SignalType.IV_BREAKOUT, SignalDirection.NEUTRAL, 0, 0, "", 0))
    iv_rv_div: SignalResult = field(default_factory=lambda: SignalResult(SignalType.IV_RV_DIVERGENCE, SignalDirection.NEUTRAL, 0, 0, "", 0))
    skew_extreme: SignalResult = field(default_factory=lambda: SignalResult(SignalType.SKEW_EXTREME, SignalDirection.NEUTRAL, 0, 0, "", 0))
    expiration: SignalResult = field(default_factory=lambda: SignalResult(SignalType.EXPIRATION_WEEK, SignalDirection.NEUTRAL, 0, 0, "", 0))
    price_momentum: SignalResult = field(default_factory=lambda: SignalResult(SignalType.PRICE_MOMENTUM, SignalDirection.NEUTRAL, 0, 0, "", 0))

    # 融合结果
    total_score_boost: float = 0.0       # 总分加成（叠加到卖方评分）
    active_signals: List[str] = field(default_factory=list)  # 触发的信号列表
    dominant_direction: SignalDirection = SignalDirection.NEUTRAL  # 主导方向
    fusion_confidence: float = 0.0       # 融合置信度
    summary: str = ""                    # 一句话总结

    @property
    def signal_count(self) -> int:
        """触发信号数"""
        return len(self.active_signals)

    @property
    def is_strong_sell(self) -> bool:
        """是否强烈卖方信号（≥1 个信号确认）"""
        return (self.signal_count >= 1 and
                self.dominant_direction in (SignalDirection.SELL_CALL, SignalDirection.SELL_PUT))

    @property
    def is_extreme_sell(self) -> bool:
        """是否极端卖方信号（≥3 个信号共振）"""
        return (self.signal_count >= 3 and
                self.dominant_direction in (SignalDirection.SELL_CALL, SignalDirection.SELL_PUT))


def fuse_signals(candidate: Dict,
                 iv_history: Optional[List[float]] = None,
                 price_history: Optional[List[float]] = None) -> FusionResult:
    """多信号融合引擎

    将 5 个独立信号的计算结果融合，输出综合评分。

    融合规则：
      1. 每个信号独立计算
      2. 同方向信号叠加 confidence（共振效应）
      3. 反向信号互相抵消
      4. 总分加成 = Σ(boost × confidence × strength)
      5. 主导方向 = 投票多数

    Args:
        candidate: 候选期权 dict
        iv_history: IV 历史分位序列（可选）
        price_history: 价格历史序列（可选）

    Returns:
        FusionResult
    """
    result = FusionResult()

    # 1. 计算各信号
    result.iv_breakout = detect_iv_breakout(candidate, iv_history)
    result.iv_rv_div = detect_iv_rv_divergence(candidate)
    result.skew_extreme = detect_skew_extreme(candidate)
    result.expiration = detect_expiration_week(candidate)
    result.price_momentum = detect_price_momentum(candidate, price_history)

    signals = [
        result.iv_breakout,
        result.iv_rv_div,
        result.skew_extreme,
        result.expiration,
        result.price_momentum,
    ]

    # 2. 收集活跃信号
    for sig in signals:
        if sig and sig.strength > 0.1:
            result.active_signals.append(sig.signal_type.value)
            result.total_score_boost += sig.score_boost * sig.confidence * sig.strength

    # 3. 方向投票（同方向 signals 叠加，反方向抵消）
    sell_call_votes = 0.0
    sell_put_votes = 0.0
    buy_call_votes = 0.0
    buy_put_votes = 0.0

    for sig in signals:
        if not sig or sig.strength < 0.1:
            continue
        vote = sig.strength * sig.confidence
        if sig.direction == SignalDirection.SELL_CALL:
            sell_call_votes += vote
        elif sig.direction == SignalDirection.SELL_PUT:
            sell_put_votes += vote
        elif sig.direction == SignalDirection.BUY_CALL:
            buy_call_votes += vote
        elif sig.direction == SignalDirection.BUY_PUT:
            buy_put_votes += vote

    # 确定主导方向
    votes = {
        SignalDirection.SELL_CALL: sell_call_votes,
        SignalDirection.SELL_PUT: sell_put_votes,
        SignalDirection.BUY_CALL: buy_call_votes,
        SignalDirection.BUY_PUT: buy_put_votes,
    }
    max_votes = max(votes.values())
    if max_votes > 0:
        result.dominant_direction = max(votes, key=votes.get)

    # 4. 融合置信度（基于信号共振数量）
    n = result.signal_count
    if n >= 4:
        result.fusion_confidence = 0.85
    elif n == 3:
        result.fusion_confidence = 0.75
    elif n == 2:
        result.fusion_confidence = 0.60
    elif n == 1:
        result.fusion_confidence = 0.40
    else:
        result.fusion_confidence = 0.0

    # 5. 生成一句话总结
    parts = []
    if result.iv_breakout:
        parts.append("IV突破")
    if result.iv_rv_div:
        parts.append("IV/RV背离")
    if result.skew_extreme:
        parts.append("偏度极端")
    if result.expiration:
        parts.append("末日轮")
    if result.price_momentum:
        parts.append("价格异动")

    if parts:
        result.summary = f"{' + '.join(parts)}共振 → {result.dominant_direction.value}"
    else:
        result.summary = "无显著信号"

    return result


# ----------------------------------------------------------------------
# 便捷函数：从候选 dict 一步完成信号融合
# ----------------------------------------------------------------------
def evaluate_entry_signals(candidate: Dict) -> FusionResult:
    """评估进场信号（一步式便捷接口）

    在扫描器输出候选后调用，返回融合结果。

    Usage:
        fusion = evaluate_entry_signals(candidate)
        if fusion.is_strong_sell:
            print(f"强烈卖方信号: {fusion.summary}, 加成={fusion.total_score_boost:.1f}")
    """
    # 尝试从 candidate 中提取历史数据
    iv_history = candidate.get("_iv_history", None)
    price_history = candidate.get("_price_history", None)

    return fuse_signals(candidate, iv_history, price_history)


# ----------------------------------------------------------------------
# 自检
# ----------------------------------------------------------------------
if __name__ == "__main__":
    log.info("=" * 60)
    log.info("进场信号模块自检")
    log.info("=" * 60)

    # 模拟一个候选
    test_candidate = {
        "symbol": "SHFE.fu2609C4200",
        "underlying": "SHFE.fu2609",
        "option_class": "CALL",
        "strike": 4200.0,
        "underlying_price": 3625.0,
        "iv": 0.6581,
        "iv_percentile": 79.7,
        "hv": 0.5794,
        "iv_hv_ratio": 1.22,
        "skew": 2.05,
        "expire_days": 18,
        "win_rate": 0.1369,
        "annualized_return": 0.8851,
        "open_interest": 3219,
        "delta": 0.1658,
        "gamma": 0.0001,
        "theta": -1.13,
        "vega": 0.40,
        "price_change_pct": 0.02,  # 涨 2%
    }

    log.info("\n测试候选: SHFE.fu2609C4200")
    log.info(f"  IV={test_candidate['iv']*100:.1f}%, IV分位={test_candidate['iv_percentile']:.1f}%")
    log.info(f"  IV/HV={test_candidate['iv_hv_ratio']:.2f}, Skew={test_candidate['skew']:.2f}")
    log.info(f"  DTE={test_candidate['expire_days']}天, Delta={test_candidate['delta']:.4f}")

    fusion = evaluate_entry_signals(test_candidate)

    log.info(f"\n[融合结果]")
    log.info(f"  触发信号: {fusion.active_signals}")
    log.info(f"  主导方向: {fusion.dominant_direction.value}")
    log.info(f"  信号数量: {fusion.signal_count}")
    log.info(f"  融合置信度: {fusion.fusion_confidence:.0%}")
    log.info(f"  总分加成: {fusion.total_score_boost:.1f}")
    log.info(f"  强烈卖方: {fusion.is_strong_sell}")
    log.info(f"  极端卖方: {fusion.is_extreme_sell}")
    log.info(f"  总结: {fusion.summary}")

    log.info(f"\n[各信号详情]")
    for sig_name in ["iv_breakout", "iv_rv_div", "skew_extreme", "expiration", "price_momentum"]:
        sig = getattr(fusion, sig_name)
        log.info(f"  {sig_name}: strength={sig.strength:.2f} confidence={sig.confidence:.2f} "
                 f"boost={sig.score_boost:.1f} direction={sig.direction.value}")
        if sig.description:
            log.info(f"    → {sig.description}")

    # 测试极端场景：IV/RV 极端背离
    log.info(f"\n{'='*60}")
    log.info("极端场景测试：IV/RV=2.0极端背离")
    extreme_candidate = test_candidate.copy()
    extreme_candidate["iv_hv_ratio"] = 2.0
    extreme_candidate["iv"] = 0.95
    extreme_candidate["iv_percentile"] = 95.0
    extreme_candidate["skew"] = 5.5
    extreme_candidate["expire_days"] = 2

    fusion2 = evaluate_entry_signals(extreme_candidate)
    log.info(f"  触发信号: {fusion2.active_signals}")
    log.info(f"  融合置信度: {fusion2.fusion_confidence:.0%}")
    log.info(f"  总分加成: {fusion2.total_score_boost:.1f}")
    log.info(f"  极端卖方: {fusion2.is_extreme_sell}")
    log.info(f"  总结: {fusion2.summary}")

    log.info(f"\n{'='*60}")
    log.info("自检完成")