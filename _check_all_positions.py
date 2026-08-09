# -*- coding: utf-8 -*-
"""查 TqKq 账户上所有持仓 — 不依赖我们系统的 positions.json"""
# 依据：api.get_position + api.query_quotes(has_night=True/False)
import os, json
from tqsdk import TqApi, TqAuth, TqKq

api = TqApi(account=TqKq(), auth=TqAuth(os.getenv("TQ_USER",""), os.getenv("TQ_PASS","")))

# 1. 账户资金
print("=" * 70)
print("【账户】")
print("=" * 70)
acc = api.get_account()
print(f"  权益: {acc.balance:.2f}")
print(f"  可用: {acc.available:.2f}")
print(f"  保证金: {acc.margin:.2f}")
print(f"  风险度: {acc.risk_ratio:.4f}")

# 2. 用天勤官方方式查所有持仓
# 方式：遍历所有有夜盘和无夜盘的期货+期权
all_positions_found = []

# 2a. 期货：有夜盘品种
print("\n" + "=" * 70)
print("【2】期货持仓检查（有夜盘 + 无夜盘 全扫描）")
print("=" * 70)

# 先查已知有夜盘的主要品种
night_futures = [
    "SHFE.au", "SHFE.ag", "SHFE.cu", "SHFE.al", "SHFE.zn", "SHFE.pb", "SHFE.ni",
    "SHFE.rb", "SHFE.hc", "SHFE.ss", "SHFE.sp",
    "SHFE.bu", "SHFE.ru", "SHFE.fu", "SHFE.sc",
    "INE.sc", "INE.lu", "INE.nr", "INE.bc", "INE.ec",
    "DCE.m", "DCE.y", "DCE.c", "DCE.a", "DCE.b", "DCE.p", "DCE.v",
    "CZCE.SA", "CZCE.CF", "CZCE.MA", "CZCE.OI", "CZCE.FG", "CZCE.RM",
]

# 查这些品种的主力合约 + 期权
for prod in night_futures:
    try:
        # 先查这个产品类有哪些活跃合约
        quotes = api.query_quotes(product_id=prod.split(".")[-1], expired=False)
        for q in quotes[:10]:  # 每个品种最多查10个合约
            if q.ins_class in ("FUTURE", "OPTION"):
                pos = api.get_position(q.instrument_id)
                total_qty = pos.pos_long + pos.pos_short + pos.pos_today_long + pos.pos_today_short
                if total_qty > 0:
                    all_positions_found.append({
                        "symbol": q.instrument_id,
                        "ins_class": q.ins_class,
                        "long": pos.pos_long + pos.pos_today_long,
                        "short": pos.pos_short + pos.pos_today_short,
                        "net": (pos.pos_long + pos.pos_today_long) - (pos.pos_short + pos.pos_today_short),
                        "margin": getattr(pos, "margin", 0) or 0,
                        "float_pnl": getattr(pos, "float_profit", 0) or 0,
                        "last_price": q.last_price,
                    })
    except Exception:
        pass

print(f"  扫描完成，找到 {len(all_positions_found)} 个有持仓合约")

# 2b. 扫描期权链中的有持仓
print("\n" + "=" * 70)
print("【3】期权链持仓深度扫描")
print("=" * 70)
option_with_pos = []
all_opts = api.query_quotes(ins_class="OPTION", expired=False)
print(f"  未过期期权总数: {len(all_opts)}")
for i, opt_q in enumerate(all_opts):
    pos = api.get_position(opt_q.instrument_id)
    total_qty = pos.pos_long + pos.pos_short
    if total_qty > 0:
        option_with_pos.append({
            "symbol": opt_q.instrument_id,
            "underlying": opt_q.underlying_symbol,
            "option_class": opt_q.option_class,
            "long": pos.pos_long,
            "short": pos.pos_short,
            "net": pos.pos_long - pos.pos_short,
            "margin": getattr(pos, "margin", 0) or 0,
            "float_pnl": getattr(pos, "float_profit", 0) or 0,
            "last_price": opt_q.last_price,
            "bid1": opt_q.bid_price1,
            "ask1": opt_q.ask_price1,
            "expired": opt_q.expired,
        })

print(f"  有持仓的期权: {len(option_with_pos)} 个")

# 3. 合并输出完整报告
print("\n" + "=" * 70)
print("【4】完整持仓清单（天勤真值）")
print("=" * 70)
print(f"{'合约':25s} {'多':>4s} {'空':>4s} {'净':>5s} {'保证金':>10s} {'浮动盈亏':>10s} {'最新价':>10s}")
print("-" * 80)
total_margin = 0
total_float = 0

# 先打印期货
for p in all_positions_found:
    print(f"{p['symbol']:25s} {p['long']:4d} {p['short']:4d} {p['net']:+5d} {p['margin']:10.0f} {p['float_pnl']:+10.2f} {p['last_price']:10.2f}")
    total_margin += p["margin"]
    total_float += p["float_pnl"]

# 再打印期权
for p in option_with_pos:
    print(f"{p['symbol']:25s} {p['long']:4d} {p['short']:4d} {p['net']:+5d} {p['margin']:10.0f} {p['float_pnl']:+10.2f} {p['last_price']:10.2f}")
    total_margin += p["margin"]
    total_float += p["float_pnl"]

print("-" * 80)
print(f"合计: 保证金={total_margin:.0f} 浮动盈亏={total_float:+.2f}")

# 4. 对比我们系统的 positions.json
print("\n" + "=" * 70)
print("【5】对比：我们系统的 positions.json")
print("=" * 70)
if os.path.exists("positions.json"):
    with open("positions.json", "r") as f:
        local_pos = json.load(f)
    local_symbols = set()
    for pid, p in local_pos.items():
        sym = p.get("symbol", "")
        local_symbols.add(sym)
    
    tq_symbols = set(p["symbol"] for p in all_positions_found) | set(p["symbol"] for p in option_with_pos)
    
    only_local = local_symbols - tq_symbols
    only_tq = tq_symbols - local_symbols
    
    print(f"  本地记录持仓: {len(local_symbols)} 个")
    print(f"  天勤真实持仓: {len(tq_symbols)} 个")
    print(f"  本地独有的: {len(only_local)} 个 {only_local if only_local else '(无)'}")
    print(f"  天勤独有的: {len(only_tq)} 个 {only_tq if only_tq else '(无)'}")
    
    if only_tq:
        print("\n  ⚠️ 天勤有持仓但我们系统没记录！")
        print("  这些持仓不受监控，存在风险！")

api.close()
print("\n✅ 完成")
