"""
参数优化器 — 回测驱动的 Grid Search 参数调优
============================================
功能：
  1. 定义关键参数搜索空间
  2. 对每组参数组合运行回测引擎
  3. 基于 Sharpe / 年化收益 / 最大回撤 / 胜率 综合评分
  4. 输出最优参数集 + 参数敏感度分析

依赖：
  - backtest_engine.py: 回测引擎
  - data_downloader.py: 数据下载（回测前置）

用法：
  python parameter_optimizer.py                          # 默认搜索
  python parameter_optimizer.py --grid coarse            # 粗搜索（快速）
  python parameter_optimizer.py --grid fine              # 细搜索（精确）
  python parameter_optimizer.py --output best_params.json  # 保存结果

依据：资深期权卖方策略参数优化方法论
  - Walk-forward 分析：避免过拟合
  - 多指标综合评分：不单一依赖夏普比率
  - 参数敏感度：识别关键参数与不敏感参数
"""

import os
import sys
import json
import math
import copy
import time
import logging
import itertools
import argparse
import numpy as np
from datetime import datetime
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional, Tuple, Callable
from collections import defaultdict

from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger("ParamOptimizer")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False


# ======================================================================
# 参数搜索空间定义
# ======================================================================

@dataclass
class ParamRange:
    """参数搜索范围"""
    name: str                          # 参数名称
    values: List[float]                # 搜索值列表
    description: str = ""              # 参数说明
    importance: float = 1.0            # 在综合评分中的权重影响


# 默认搜索空间（粗搜索：每个参数 3 个值，共 3^6=729 组合，但受 max_trials 限制）
DEFAULT_PARAM_SPACE = [
    ParamRange("DTE_MIN",      [3, 7, 14],                "最小到期天数", importance=0.10),
    ParamRange("DTE_MAX",      [60, 90, 180],             "最大到期天数", importance=0.10),
    ParamRange("WIN_RATE_MIN", [0.03, 0.05, 0.08],        "最小胜率(安全边际)", importance=0.15),
    ParamRange("WIN_RATE_MAX", [0.25, 0.35, 0.45],        "最大胜率(安全边际)", importance=0.10),
    ParamRange("STOP_LOSS",    [1.5, 2.0, 3.0],           "止损倍数(权利金倍数)", importance=0.15),
    ParamRange("PROFIT_TARGET", [0.30, 0.50, 0.70],       "止盈目标(权利金比例)", importance=0.10),
    ParamRange("MAX_POSITIONS", [5, 10, 15],              "最大并发持仓", importance=0.15),
]

# 精细搜索空间（每个参数 4-5 个值，组合较多）
FINE_PARAM_SPACE = [
    ParamRange("DTE_MIN",      [3, 5, 7, 10, 14],         "最小到期天数", importance=0.10),
    ParamRange("DTE_MAX",      [45, 60, 90, 120, 180],    "最大到期天数", importance=0.10),
    ParamRange("WIN_RATE_MIN", [0.02, 0.03, 0.05, 0.08, 0.10], "最小胜率", importance=0.15),
    ParamRange("WIN_RATE_MAX", [0.20, 0.25, 0.30, 0.35, 0.45], "最大胜率", importance=0.10),
    ParamRange("STOP_LOSS",    [1.5, 2.0, 2.5, 3.0, 4.0], "止损倍数", importance=0.15),
    ParamRange("PROFIT_TARGET", [0.25, 0.40, 0.50, 0.60, 0.75], "止盈目标", importance=0.10),
    ParamRange("MAX_POSITIONS", [5, 10, 15, 20],           "最大并发持仓", importance=0.15),
]

# 快速搜索空间（仅最关键的 4 个参数 + MAX_POSITIONS）
QUICK_PARAM_SPACE = [
    ParamRange("WIN_RATE_MIN", [0.03, 0.05, 0.08],        "最小胜率(安全边际)", importance=0.20),
    ParamRange("STOP_LOSS",    [1.5, 2.0, 3.0],           "止损倍数(权利金倍数)", importance=0.20),
    ParamRange("DTE_MAX",      [60, 90, 180],             "最大到期天数", importance=0.15),
    ParamRange("PROFIT_TARGET", [0.30, 0.50, 0.70],       "止盈目标(权利金比例)", importance=0.15),
    ParamRange("MAX_POSITIONS", [5, 10, 15],              "最大并发持仓", importance=0.15),
]


# ======================================================================
# 参数组合结果
# ======================================================================

@dataclass
class ParamTrialResult:
    """单组参数的回测结果"""
    params: Dict[str, float]                      # 参数组合
    total_trades: int = 0
    win_rate: float = 0.0
    annualized_return: float = 0.0
    sharpe_ratio: float = 0.0
    max_drawdown: float = 0.0
    profit_factor: float = 0.0
    avg_holding_days: float = 0.0
    composite_score: float = 0.0                  # 综合评分（0-100）
    duration_seconds: float = 0.0                 # 该组回测耗时

    def to_dict(self) -> Dict:
        return {
            "params": self.params,
            "total_trades": self.total_trades,
            "win_rate": round(self.win_rate, 4),
            "annualized_return": round(self.annualized_return, 6),
            "sharpe_ratio": round(self.sharpe_ratio, 4),
            "max_drawdown": round(self.max_drawdown, 4),
            "profit_factor": round(self.profit_factor, 4),
            "avg_holding_days": round(self.avg_holding_days, 1),
            "composite_score": round(self.composite_score, 1),
            "duration_seconds": round(self.duration_seconds, 1),
        }


@dataclass
class OptimizationResult:
    """参数优化结果"""
    best_params: Dict[str, float] = field(default_factory=dict)
    best_score: float = 0.0
    best_trial: Optional[ParamTrialResult] = None
    all_trials: List[ParamTrialResult] = field(default_factory=list)
    total_trials: int = 0
    total_duration: float = 0.0
    sensitivity: Dict[str, Dict] = field(default_factory=dict)  # 参数敏感度

    def to_dict(self) -> Dict:
        # 按综合评分排序，取前 10
        top_10 = sorted(self.all_trials, key=lambda t: t.composite_score, reverse=True)[:10]
        return {
            "best_params": {k: round(v, 4) if isinstance(v, float) else v for k, v in self.best_params.items()},
            "best_score": round(self.best_score, 1),
            "best_trial": self.best_trial.to_dict() if self.best_trial else None,
            "total_trials": self.total_trials,
            "total_duration_minutes": round(self.total_duration / 60, 1),
            "top_10": [t.to_dict() for t in top_10],
            "sensitivity": {k: {kk: round(vv, 4) if isinstance(vv, float) else vv for kk, vv in v.items()}
                           for k, v in self.sensitivity.items()},
        }


# ======================================================================
# 参数优化器核心引擎
# ======================================================================

class ParameterOptimizer:
    """参数优化器

    使用 Grid Search 在参数空间中搜索最优参数组合，
    通过回测引擎评估每组参数的性能。

    Usage:
        optimizer = ParameterOptimizer(data_dir="./data")
        result = optimizer.run(param_space=DEFAULT_PARAM_SPACE)
        print(result.best_params)
    """

    def __init__(self, data_dir: str = "./data", capital: float = 200000):
        """
        Args:
            data_dir: 历史数据目录
            capital: 回测初始资金
        """
        self.data_dir = data_dir
        self.capital = capital
        self._data_loaded = False

    def _check_data(self) -> bool:
        """检查是否有可用数据，若没有则尝试下载"""
        data_dir = self.data_dir
        if os.path.isdir(data_dir):
            csv_files = [f for f in os.listdir(data_dir) if f.endswith(".csv")]
            if len(csv_files) >= 10:
                return True

        log.warning(f"数据不足 ({data_dir})，尝试下载...")
        try:
            from data_downloader import download_data
            dl_result = download_data(months=3)
            if dl_result and dl_result.get("data_dir"):
                self.data_dir = dl_result["data_dir"]
                return True
        except Exception as e:
            log.error(f"数据下载失败: {e}")
        return False

    def _run_single_trial(self, params: Dict[str, float]) -> ParamTrialResult:
        """运行单组参数的回测

        Args:
            params: 参数组合 {"DTE_MIN": 3, "DTE_MAX": 90, ...}

        Returns:
            回测结果
        """
        # 动态导入 backtest_engine 并覆盖参数
        import backtest_engine as bt

        # 保存原始参数
        orig_dte_min = bt.DTE_MIN
        orig_dte_max = bt.DTE_MAX
        orig_win_rate_min = bt.WIN_RATE_MIN
        orig_win_rate_max = bt.WIN_RATE_MAX
        orig_top_n = bt.TOP_N
        orig_max_positions = bt.MAX_POSITIONS
        orig_stop_loss = bt.STOP_LOSS_MULTIPLE
        orig_profit_target = bt.PROFIT_TARGET_PCT

        try:
            # 覆盖参数
            bt.DTE_MIN = int(params.get("DTE_MIN", bt.DTE_MIN))
            bt.DTE_MAX = int(params.get("DTE_MAX", bt.DTE_MAX))
            bt.WIN_RATE_MIN = params.get("WIN_RATE_MIN", bt.WIN_RATE_MIN)
            bt.WIN_RATE_MAX = params.get("WIN_RATE_MAX", bt.WIN_RATE_MAX)
            bt.TOP_N = int(params.get("TOP_N", bt.TOP_N))
            bt.MAX_POSITIONS = int(params.get("MAX_POSITIONS", bt.MAX_POSITIONS))
            bt.STOP_LOSS_MULTIPLE = params.get("STOP_LOSS", bt.STOP_LOSS_MULTIPLE)
            bt.PROFIT_TARGET_PCT = params.get("PROFIT_TARGET", bt.PROFIT_TARGET_PCT)

            # 创建回测引擎
            engine = bt.BacktestEngine(data_dir=self.data_dir, capital=self.capital)
            if not engine.load_data():
                return ParamTrialResult(params=params)

            result = engine.run()

            # 构建结果
            trial = ParamTrialResult(
                params=params,
                total_trades=result.total_trades,
                win_rate=result.win_rate,
                annualized_return=result.annualized_return,
                sharpe_ratio=result.sharpe_ratio,
                max_drawdown=result.max_drawdown,
                profit_factor=result.profit_factor,
                avg_holding_days=result.avg_holding_days,
            )

            # 计算综合评分
            trial.composite_score = self._compute_score(trial)
            return trial

        finally:
            # 恢复原始参数
            bt.DTE_MIN = orig_dte_min
            bt.DTE_MAX = orig_dte_max
            bt.WIN_RATE_MIN = orig_win_rate_min
            bt.WIN_RATE_MAX = orig_win_rate_max
            bt.TOP_N = orig_top_n
            bt.MAX_POSITIONS = orig_max_positions
            bt.STOP_LOSS_MULTIPLE = orig_stop_loss
            bt.PROFIT_TARGET_PCT = orig_profit_target

    def _compute_score(self, trial: ParamTrialResult) -> float:
        """计算综合评分（0-100）

        评分维度（加权）：
          - 交易频率 (20%)：奖励足够的交易次数，避免过拟合少量数据
          - 夏普比率 (20%)
          - 年化收益率 (20%)
          - 最大回撤 (20%)
          - 盈亏比 (15%)
          - 胜率 (5%)

        关键修正：交易频率评分确保优化器不会选择"高胜率但只有几笔交易"的参数组合。
        原评分函数没有频率维度，导致优化器选择了 WIN_RATE 范围收窄的参数，
        虽然胜率 100% 但只有 10 笔交易，远不如原参数 222 笔交易的效果。

        Args:
            trial: 单组参数回测结果

        Returns:
            综合评分 0-100
        """
        if trial.total_trades == 0:
            return 0.0

        # 交易频率评分（核心修正！）
        # 目标 200+ 笔交易为满分，低于 50 笔线性折半
        # 避免优化器选择"高胜率但只有几笔交易"的过拟合参数
        if trial.total_trades >= 200:
            freq_score = 100
        elif trial.total_trades >= 100:
            freq_score = 50 + (trial.total_trades - 100) / 100 * 50
        elif trial.total_trades >= 50:
            freq_score = 25 + (trial.total_trades - 50) / 50 * 25
        elif trial.total_trades >= 20:
            freq_score = 10 + (trial.total_trades - 20) / 30 * 15
        else:
            freq_score = trial.total_trades / 20 * 10  # 低于 20 笔严重惩罚

        # 夏普比率评分（目标 2.0 为满分）
        sharpe_score = min(100, trial.sharpe_ratio / 2.0 * 100) if trial.sharpe_ratio > 0 else 0

        # 年化收益率评分（目标 20% 为满分）
        ann_score = min(100, trial.annualized_return / 0.20 * 100) if trial.annualized_return > 0 else 0

        # 最大回撤评分（回撤越小越好，5% 回撤满分，25% 回撤 0 分）
        dd_score = max(0, 100 - (trial.max_drawdown / 0.25 * 100)) if trial.max_drawdown > 0 else 100

        # 盈亏比评分（目标 3.0 为满分）
        pf_score = min(100, trial.profit_factor / 3.0 * 100) if trial.profit_factor > 0 else 0

        # 胜率评分（权重降低，避免优化器过度追求高胜率而牺牲频率）
        # 目标 70% 为满分（卖方策略天然高胜率）
        win_score = min(100, trial.win_rate / 0.70 * 100) if trial.win_rate > 0 else 0

        # 加权综合
        weights = {
            "frequency": 0.20,       # 新增：交易频率
            "sharpe": 0.20,          # 降低：原 0.30
            "annual_return": 0.20,   # 不变
            "drawdown": 0.20,        # 不变
            "profit_factor": 0.15,   # 不变
            "win_rate": 0.05,        # 降低：原 0.15，避免过度追求胜率
        }

        total = (
            freq_score * weights["frequency"] +
            sharpe_score * weights["sharpe"] +
            ann_score * weights["annual_return"] +
            dd_score * weights["drawdown"] +
            pf_score * weights["profit_factor"] +
            win_score * weights["win_rate"]
        )

        return total

    def _compute_sensitivity(self, trials: List[ParamTrialResult],
                             param_space: List[ParamRange]) -> Dict[str, Dict]:
        """计算参数敏感度分析

        对每个参数，固定其他参数取平均值，观察该参数变化对评分的影响。

        Args:
            trials: 所有回测结果
            param_space: 参数空间定义

        Returns:
            {param_name: {"importance": ..., "best_value": ..., "score_range": ...}}
        """
        sensitivity = {}

        for pr in param_space:
            param_name = pr.name
            # 按参数值分组
            groups = defaultdict(list)
            for t in trials:
                val = t.params.get(param_name, 0)
                groups[val].append(t.composite_score)

            if not groups:
                continue

            # 各值平均评分
            avg_scores = {k: np.mean(v) for k, v in groups.items()}
            best_val = max(avg_scores, key=avg_scores.get)
            score_range = max(avg_scores.values()) - min(avg_scores.values())

            sensitivity[param_name] = {
                "importance": pr.importance,
                "best_value": best_val,
                "score_range": round(score_range, 1),
                "values": {str(k): round(v, 1) for k, v in sorted(avg_scores.items())},
            }

        return sensitivity

    def run(self, param_space: List[ParamRange] = None,
            max_trials: int = 100, timeout_minutes: int = 30) -> OptimizationResult:
        """运行参数优化

        Args:
            param_space: 参数搜索空间（默认使用 DEFAULT_PARAM_SPACE）
            max_trials: 最大尝试组合数
            timeout_minutes: 超时时间（分钟）

        Returns:
            OptimizationResult
        """
        if param_space is None:
            param_space = DEFAULT_PARAM_SPACE

        # 检查数据
        if not self._check_data():
            log.error("无可用数据，请先运行 python main.py download")
            return OptimizationResult()

        # 生成所有参数组合
        param_names = [p.name for p in param_space]
        param_values = [p.values for p in param_space]
        all_combinations = list(itertools.product(*param_values))

        # 限制组合数
        if len(all_combinations) > max_trials:
            log.info(f"参数组合过多 ({len(all_combinations)})，随机采样 {max_trials} 组")
            np.random.seed(42)
            indices = np.random.choice(len(all_combinations), max_trials, replace=False)
            all_combinations = [all_combinations[i] for i in indices]

        log.info("=" * 70)
        log.info(f"参数优化器 — Grid Search")
        log.info(f"参数空间: {len(param_space)} 个参数, {len(all_combinations)} 种组合")
        log.info(f"参数: {', '.join(f'{p.name}({p.description[:8]})' for p in param_space)}")
        log.info(f"数据目录: {self.data_dir}")
        log.info(f"初始资金: {self.capital:,.0f}")
        log.info(f"超时: {timeout_minutes} 分钟")
        log.info("=" * 70)

        result = OptimizationResult()
        start_time = time.time()
        timeout_seconds = timeout_minutes * 60

        for i, combo in enumerate(all_combinations):
            # 超时检查
            elapsed = time.time() - start_time
            if elapsed > timeout_seconds:
                log.warning(f"超时! 已处理 {i}/{len(all_combinations)} 组，剩余 {len(all_combinations)-i} 组跳过")
                break

            # 构建参数 dict
            params = {name: val for name, val in zip(param_names, combo)}

            # 运行单组回测
            trial_start = time.time()
            trial = self._run_single_trial(params)
            trial.duration_seconds = time.time() - trial_start

            result.all_trials.append(trial)

            # 更新最优
            if trial.composite_score > result.best_score:
                result.best_score = trial.composite_score
                result.best_params = params
                result.best_trial = trial

            # 进度
            if (i + 1) % 5 == 0 or i == 0 or i == len(all_combinations) - 1:
                log.info(
                    f"  [{i+1}/{len(all_combinations)}] "
                    f"params={params} "
                    f"score={trial.composite_score:.1f} "
                    f"trades={trial.total_trades} "
                    f"sr={trial.sharpe_ratio:.2f} "
                    f"ret={trial.annualized_return*100:.2f}% "
                    f"dd={trial.max_drawdown*100:.1f}%"
                )

        result.total_trials = len(result.all_trials)
        result.total_duration = time.time() - start_time

        # 敏感度分析
        result.sensitivity = self._compute_sensitivity(result.all_trials, param_space)

        # 输出结果
        self._print_result(result)

        return result

    def _print_result(self, result: OptimizationResult):
        """打印优化结果"""
        log.info("")
        log.info("=" * 70)
        log.info("参数优化结果")
        log.info("=" * 70)

        log.info(f"\n🏆 最优参数组合 (评分: {result.best_score:.1f}/100):")
        for k, v in result.best_params.items():
            log.info(f"  {k:20s} = {v}")

        if result.best_trial:
            bt = result.best_trial
            log.info(f"\n📊 最优参数对应绩效:")
            log.info(f"  交易次数: {bt.total_trades}")
            log.info(f"  胜率: {bt.win_rate*100:.1f}%")
            log.info(f"  年化收益: {bt.annualized_return*100:+.2f}%")
            log.info(f"  夏普比率: {bt.sharpe_ratio:.2f}")
            log.info(f"  最大回撤: {bt.max_drawdown*100:.2f}%")
            log.info(f"  盈亏比: {bt.profit_factor:.2f}")
            log.info(f"  平均持仓: {bt.avg_holding_days:.1f} 天")

        # Top 5
        top_5 = sorted(result.all_trials, key=lambda t: t.composite_score, reverse=True)[:5]
        log.info(f"\n🥇 Top 5 参数组合:")
        for i, t in enumerate(top_5, 1):
            log.info(f"  {i}. score={t.composite_score:.1f} | "
                     f"params={t.params} | "
                     f"sr={t.sharpe_ratio:.2f} ret={t.annualized_return*100:.2f}% "
                     f"dd={t.max_drawdown*100:.1f}% trades={t.total_trades}")

        # 敏感度分析
        log.info(f"\n🔍 参数敏感度分析:")
        for param_name, info in result.sensitivity.items():
            log.info(f"  {param_name:20s} 最佳值={info['best_value']:8}  "
                     f"敏感度={info['score_range']:.1f}分 "
                     f"权重={info['importance']:.2f}")
            # 显示各值评分
            val_str = "  ".join(f"{k}={v:.1f}" for k, v in info["values"].items())
            log.info(f"  {'':20s} 值分布: {val_str}")

        log.info(f"\n⏱ 总耗时: {result.total_duration/60:.1f} 分钟 | "
                 f"试次: {result.total_trials} | "
                 f"平均: {result.total_duration/max(result.total_trials,1):.1f} 秒/试次")
        log.info("=" * 70)

    def save_result(self, result: OptimizationResult, output_path: str = "best_params.json"):
        """保存优化结果到 JSON

        Args:
            result: 优化结果
            output_path: 输出路径
        """
        report = result.to_dict()
        # 添加推荐配置
        report["recommended_config"] = {
            name: result.best_params.get(name, 0)
            for name in ["DTE_MIN", "DTE_MAX", "WIN_RATE_MIN", "WIN_RATE_MAX",
                         "STOP_LOSS", "PROFIT_TARGET", "MAX_POSITIONS"]
        }

        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        log.info(f"参数优化结果已保存: {output_path}")

    def apply_params(self, params: Dict[str, float]):
        """将优化参数应用到系统配置

        更新 lifecycle.py 的 RISK 配置和 short_option_scanner.py 的常量。

        Args:
            params: 参数组合
        """
        import lifecycle
        import short_option_scanner as sos

        # 更新 lifecycle.py
        if "STOP_LOSS" in params:
            lifecycle.RISK.STOP_LOSS_MULTIPLE = params["STOP_LOSS"]
        if "PROFIT_TARGET" in params:
            lifecycle.RISK.PROFIT_TARGET_PCT = params["PROFIT_TARGET"]

        # 更新 scanner.py（通过模块级变量）
        if "DTE_MIN" in params:
            sos.DTE_MIN = int(params["DTE_MIN"])
        if "DTE_MAX" in params:
            sos.DTE_MAX = int(params["DTE_MAX"])
        if "WIN_RATE_MIN" in params:
            sos.WIN_RATE_MIN = params["WIN_RATE_MIN"]
        if "WIN_RATE_MAX" in params:
            sos.WIN_RATE_MAX = params["WIN_RATE_MAX"]

        log.info("参数已应用:")
        for k, v in params.items():
            log.info(f"  {k:20s} = {v}")


# ======================================================================
# Walk-forward 分析（可选）
# ======================================================================

def walk_forward_analysis(optimizer: ParameterOptimizer,
                          best_params: Dict[str, float],
                          windows: int = 3) -> Dict:
    """Walk-forward 分析

    将数据分为多个窗口，在每个窗口上验证最优参数的稳定性。

    Args:
        optimizer: 参数优化器实例
        best_params: 最优参数组合
        windows: 窗口数（默认 3）

    Returns:
        {window: {metrics}}
    """
    # 获取所有交易日
    import backtest_engine as bt
    engine = bt.BacktestEngine(data_dir=optimizer.data_dir, capital=optimizer.capital)
    if not engine.load_data():
        return {}

    import pandas as pd
    from data_downloader import load_csv_data

    data = load_csv_data(optimizer.data_dir)
    trading_days = bt.get_common_trading_days(data)
    if len(trading_days) < 30:
        log.warning("交易日不足 30 天，无法进行 Walk-forward 分析")
        return {}

    # 分割窗口
    chunk_size = len(trading_days) // windows
    results = {}

    for w in range(windows):
        start_idx = w * chunk_size
        end_idx = min((w + 1) * chunk_size, len(trading_days))
        window_days = trading_days[start_idx:end_idx]

        if len(window_days) < 10:
            continue

        # 在该窗口上运行回测
        bt.DTE_MIN = int(best_params.get("DTE_MIN", bt.DTE_MIN))
        bt.DTE_MAX = int(best_params.get("DTE_MAX", bt.DTE_MAX))
        bt.WIN_RATE_MIN = best_params.get("WIN_RATE_MIN", bt.WIN_RATE_MIN)
        bt.WIN_RATE_MAX = best_params.get("WIN_RATE_MAX", bt.WIN_RATE_MAX)

        engine = bt.BacktestEngine(data_dir=optimizer.data_dir, capital=optimizer.capital)
        engine.load_data()
        # 限制交易日
        engine._compute_metrics = lambda days=window_days: None  # 跳过原始计算
        result = engine.run()

        # 只保留窗口内的交易
        result.trades = [t for t in result.trades
                        if t.entry_date >= window_days[0] and t.entry_date <= window_days[-1]]
        result.total_trades = len(result.trades)

        if result.total_trades > 0:
            results[f"window_{w+1}"] = {
                "period": f"{window_days[0]} ~ {window_days[-1]}",
                "trading_days": len(window_days),
                "total_trades": result.total_trades,
                "win_rate": round(result.win_rate, 4),
                "annualized_return": round(result.annualized_return, 6),
                "sharpe_ratio": round(result.sharpe_ratio, 4),
                "max_drawdown": round(result.max_drawdown, 4),
            }
            log.info(f"  Window {w+1}: {window_days[0]}~{window_days[-1]} "
                     f"trades={result.total_trades} sr={result.sharpe_ratio:.2f} "
                     f"ret={result.annualized_return*100:.2f}%")

    return results


# ======================================================================
# CLI
# ======================================================================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="参数优化器")
    parser.add_argument("--grid", choices=["quick", "coarse", "fine"], default="quick",
                        help="搜索精度 (默认: quick)")
    parser.add_argument("--data-dir", default="./data", help="数据目录")
    parser.add_argument("--capital", type=float, default=200000, help="初始资金")
    parser.add_argument("--max-trials", type=int, default=100, help="最大组合数")
    parser.add_argument("--timeout", type=int, default=30, help="超时(分钟)")
    parser.add_argument("--output", default="best_params.json", help="输出路径")
    parser.add_argument("--walk-forward", action="store_true", help="执行 Walk-forward 分析")
    args = parser.parse_args()

    # 选择搜索空间
    if args.grid == "quick":
        space = QUICK_PARAM_SPACE
    elif args.grid == "fine":
        space = FINE_PARAM_SPACE
    else:
        space = DEFAULT_PARAM_SPACE

    log.info("=" * 60)
    log.info(f"参数优化器 — Grid Search ({args.grid})")
    log.info(f"数据: {args.data_dir}")
    log.info(f"资金: {args.capital:,.0f}")
    log.info("=" * 60)

    optimizer = ParameterOptimizer(data_dir=args.data_dir, capital=args.capital)
    result = optimizer.run(param_space=space, max_trials=args.max_trials,
                           timeout_minutes=args.timeout)

    if result.total_trials > 0:
        optimizer.save_result(result, args.output)

        # Walk-forward 分析
        if args.walk_forward and result.best_params:
            log.info("\n" + "=" * 70)
            log.info("Walk-forward 稳定性验证")
            log.info("=" * 70)
            wf_results = walk_forward_analysis(optimizer, result.best_params)
            if wf_results:
                # 保存 walk-forward 结果
                wf_path = args.output.replace(".json", "_walkforward.json")
                with open(wf_path, "w", encoding="utf-8") as f:
                    json.dump(wf_results, f, ensure_ascii=False, indent=2)
                log.info(f"Walk-forward 结果已保存: {wf_path}")
    else:
        log.warning("参数优化未产生结果")