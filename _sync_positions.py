"""将天勤端所有持仓同步到本地 positions.json"""
import sys, os, json, time
sys.path.insert(0, os.path.dirname(__file__))

from tqsdk import TqApi, TqKq, TqAuth
from dotenv import load_dotenv
load_dotenv()

api = TqApi(account=TqKq(), auth=TqAuth(os.getenv("TQ_USER"), os.getenv("TQ_PASS")))
acc = api.get_account()
print(f"账户权益: {acc.balance:.2f}")

from short_option_scanner import discover_main_futures, MAX_OPTIONS_PER_UNDERLYING

futures, und_opts = discover_main_futures(api)
all_opt_symbols = []
for und, opts in und_opts.items():
    all_opt_symbols.extend(opts[:MAX_OPTIONS_PER_UNDERLYING])

print(f"扫描 {len(all_opt_symbols)} 个期权合约...")

# 发现所有有持仓的合约
real_positions = {}
for i, sym in enumerate(all_opt_symbols):
    if i % 1000 == 0 and i > 0:
        print(f"  进度: {i}/{len(all_opt_symbols)}")
    try:
        tq_pos = api.get_position(sym)
        pos_long = getattr(tq_pos, "pos_long", 0) or 0
        pos_short = getattr(tq_pos, "pos_short", 0) or 0
        if pos_long == 0 and pos_short == 0:
            continue

        q = api.get_quote(sym)
        und = getattr(q, "underlying_symbol", "?")
        last = getattr(q, "last_price", 0)
        strike = getattr(q, "strike_price", 0)
        is_call = "C" in sym.upper().split("-")[-1] if "-" in sym else ("C" in sym.split(sym.split(".")[1].split("-")[0])[-1] if "." in sym else "?")
        # 简化判断
        opt_class = "CALL" if "C" in sym and "P" not in sym else "PUT"
        # 更准确的：看合约代码最后是C还是P
        _tail = sym.split("-")[-1] if "-" in sym else sym
        opt_class = "CALL" if "C" in _tail.upper() and "P" not in _tail.upper() else "PUT"
        opt_class = "PUT" if _tail.upper().endswith("P" + _tail[-1:] if _tail[-1].isdigit() else "P") else "CALL"
        # 实际：看 strike 前的字母
        import re
        m = re.search(r'[CP]\d+$', sym.upper())
        if m:
            opt_class = "CALL" if "C" in m.group() else "PUT"

        direction_short = pos_short > pos_long
        net_qty = max(pos_long, pos_short)

        pid = f"{sym}_{int(time.time())}"
        real_positions[pid] = {
            "position_id": pid,
            "symbol": sym,
            "underlying": und,
            "option_class": opt_class,
            "direction": "SELL" if direction_short else "BUY",
            "entry_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "entry_price": float(last),
            "quantity": int(net_qty),
            "entry_underlying_price": float(getattr(api.get_quote(und), "last_price", 0) if und != "?" else 0),
            "entry_strike": float(strike),
            "entry_iv": 0.0,
            "entry_iv_pct": 0.0,
            "entry_delta": 0.0,
            "entry_theta": 0.0,
            "entry_dte": 0,
            "state": "HOLDING",
            "unrealized_pnl": 0.0,
            "pnl_pct": 0.0,
            "realized_pnl": 0.0,
            "exit_reason": None,
            "holding_days": 0,
            "alerts": [],
            "_synced_from_tqsdk": True,
            "_tq_long": int(pos_long),
            "_tq_short": int(pos_short),
        }
        print(f"  [FOUND] {sym:28s} L={pos_long:+d} S={pos_short:+d} last={last:.1f} strike={strike:.0f} {opt_class}")
    except Exception as e:
        pass

from datetime import datetime
if not real_positions:
    print("天勤端无持仓")
else:
    print(f"\n=== 发现 {len(real_positions)} 个持仓 ===")
    print(f"正在写入 positions.json ...")

    # 先备份旧 json
    if os.path.exists("positions.json"):
        os.rename("positions.json", "positions.json.bak")

    with open("positions.json", "w", encoding="utf-8") as f:
        json.dump(real_positions, f, indent=2, ensure_ascii=False)
    print(f"✓ 已写入 {len(real_positions)} 条持仓记录")

api.close()
