"""
市场调度器 — 根据交易时段自动启停系统
====================================
功能：
  1. 盘前扫描（8:25-8:55 / 20:25-20:55）：执行全市场扫描，输出候选排名
  2. 开盘自启动（9:00 / 21:00）：启动 live 模式完整交易系统
  3. 收盘自关闭（15:15 / 02:30）：关闭 live 模式交易系统
     - 日盘 15:15 关闭（覆盖所有日盘品种）
     - 夜盘 02:30 关闭（覆盖 SHFE au/ag、INE sc 等交易到凌晨的品种）

用法：
  python market_scheduler.py start   启动 live 系统
  python market_scheduler.py stop    停止 live 系统
  python market_scheduler.py scan    执行盘前扫描（不启动交易）
  python market_scheduler.py status  查看系统运行状态

通过 Schedule 定时任务触发：
  - 8:25 → scan（盘前扫描）
  - 8:55 → start（开盘前启动交易系统）
  - 15:15 → stop（日盘收盘后关闭）
  - 20:25 → scan（夜盘前扫描）
  - 20:55 → start（夜盘前启动交易系统）
  - 02:30 → stop（夜盘收盘后关闭，覆盖 au/ag/sc 等凌晨品种）
"""

import os
import sys
import time
import json
import signal
import logging
import subprocess
import argparse
from datetime import datetime
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    force=True,
)
log = logging.getLogger("MarketScheduler")

# 工作目录
WORK_DIR = os.path.dirname(os.path.abspath(__file__))
LIVE_SCRIPT = os.path.join(WORK_DIR, "main.py")
SCAN_SCRIPT = os.path.join(WORK_DIR, "main.py")


def _find_live_process() -> list:
    """查找正在运行的 live 进程"""
    import subprocess as sp
    try:
        result = sp.run(
            ["tasklist", "/FI", "IMAGENAME eq python.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10,
        )
        lines = [l.strip() for l in result.stdout.split("\n") if l.strip()]
        live_pids = []
        for line in lines:
            if "main.py" in line or "main" in line:
                parts = [p.strip('" ') for p in line.split(",")]
                if len(parts) >= 2 and parts[1].isdigit():
                    live_pids.append(int(parts[1]))
        return live_pids
    except Exception:
        return []


def _find_live_pid_by_wmic() -> int:
    """通过 wmic 查找 main.py 进程 PID"""
    # wmic 语法: wmic process where "name='python.exe'" get processid
    # 在 subprocess 中需转义为: where name='python.exe'
    try:
        # 方式1: 用 tasklist 快速查找 python 进程
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq python.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10,
        )
        pids = []
        for line in result.stdout.strip().split("\n"):
            line = line.strip()
            if not line:
                continue
            parts = [p.strip('" ') for p in line.split(",")]
            if len(parts) >= 2 and parts[1].isdigit():
                pids.append(int(parts[1]))

        # 用 wmic 查每个 python 进程的命令行
        for pid in pids:
            try:
                r = subprocess.run(
                    ["wmic", "process", "where", f"processid={pid}", "get", "commandline", "/FORMAT:CSV"],
                    capture_output=True, text=True, timeout=5,
                )
                if "main.py" in r.stdout and "live" in r.stdout:
                    return pid
            except Exception:
                continue
        return 0
    except Exception:
        return 0


def cmd_status() -> str:
    """查看系统运行状态"""
    pid = _find_live_pid_by_wmic()
    if pid:
        return f"✅ 交易系统运行中 (PID={pid})"
    return "❌ 交易系统未运行"


def cmd_start():
    """启动 live 交易系统"""
    pid = _find_live_pid_by_wmic()
    if pid:
        log.info(f"交易系统已在运行中 (PID={pid})，跳过启动")
        return

    log.info("启动交易系统 (main.py live)...")
    # 启动日志文件（用于调试后台启动问题）
    stdout_log = os.path.join(WORK_DIR, "live_stdout.log")
    stderr_log = os.path.join(WORK_DIR, "live_stderr.log")
    with open(stdout_log, "a") as fout, open(stderr_log, "a") as ferr:
        fout.write(f"\n--- {datetime.now()} START ---\n")
        ferr.write(f"\n--- {datetime.now()} START ---\n")
        process = subprocess.Popen(
            [sys.executable, LIVE_SCRIPT, "live"],
            cwd=WORK_DIR,
            stdout=fout,
            stderr=ferr,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    log.info(f"交易系统已启动 (PID={process.pid})")
    log.info(f"   stdout日志: {stdout_log}")
    log.info(f"   stderr日志: {stderr_log}")


def cmd_stop():
    """停止 live 交易系统"""
    pid = _find_live_pid_by_wmic()
    if not pid:
        log.info("交易系统未运行，无需停止")
        return

    log.info(f"正在停止交易系统 (PID={pid})...")
    try:
        # 先尝试优雅关闭（Ctrl+C）
        os.kill(pid, signal.CTRL_BREAK_EVENT)
        time.sleep(3)
        # 检查是否还在运行
        still_running = _find_live_pid_by_wmic()
        if still_running:
            log.warning(f"优雅关闭失败，强制终止 (PID={pid})")
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], timeout=5)
        log.info("交易系统已停止")
    except Exception as e:
        log.warning(f"停止异常: {e}")
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], timeout=5)
            log.info("交易系统已强制停止")
        except Exception as e2:
            log.error(f"强制停止失败: {e2}")


def cmd_scan():
    """执行盘前扫描（不启动交易）"""
    log.info("===== 盘前扫描 =====")
    log.info(f"时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")

    try:
        result = subprocess.run(
            [sys.executable, SCAN_SCRIPT, "scan"],
            cwd=WORK_DIR,
            capture_output=True, text=True, timeout=180,
        )
        # 输出扫描结果摘要
        lines = result.stdout.split("\n")
        summary_lines = [l for l in lines if "候选" in l or "扫描" in l or "排名" in l or "通过" in l]
        for l in summary_lines:
            log.info(f"  {l.strip()}")

        if result.returncode == 0:
            log.info("盘前扫描完成")
        else:
            log.warning(f"盘前扫描异常退出 (code={result.returncode})")
            for l in result.stderr.split("\n")[-5:]:
                if l.strip():
                    log.warning(f"  {l.strip()}")
    except subprocess.TimeoutExpired:
        log.warning("盘前扫描超时（180秒）")
    except Exception as e:
        log.warning(f"盘前扫描异常: {e}")

    log.info("===== 盘前扫描结束 =====")


def main():
    parser = argparse.ArgumentParser(description="市场调度器 — 交易系统自动启停")
    parser.add_argument("command", choices=["start", "stop", "scan", "status"],
                        help="操作命令")
    args = parser.parse_args()

    log.info(f"市场调度器: {args.command}")

    if args.command == "status":
        print(cmd_status())
    elif args.command == "start":
        cmd_start()
    elif args.command == "stop":
        cmd_stop()
    elif args.command == "scan":
        cmd_scan()


if __name__ == "__main__":
    main()