import os, json, time, re
from datetime import datetime
from tqsdk import TqApi, TqKq, TqAuth
from dotenv import load_dotenv
load_dotenv()

api = TqApi(account=TqKq(), auth=TqAuth(os.getenv("TQ_USER"), os.getenv("TQ_PASS")))

holdings = [
    ("SHFE.fu2609C3900", 0, 3),
    ("SHFE.fu2609C3950", 0, 3),
    ("SHFE.fu2609C4000", 0, 3),
    ("SHFE.fu2609C4050", 0, 2),
    ("DCE.y2611-MS-C-8500", 0, 1),
    ("DCE.y2611-MS-C-8700", 1, 0),
    ("DCE.y2611-MS-P-8200", 1, 0),
    ("DCE.y2611-MS-P-8400", 0, 1),
    ("DCE.jm2610-C-1260", 0, 1),
    ("DCE.jm2610-C-1300", 1, 0),
    ("DCE.jm2610-P-1180", 1, 0),
    ("DCE.eg2610-P-4500", 0, 1),
    ("DCE.eg2610-C-4550", 0, 1),
    ("DCE.eg2610-P-4400", 1, 0),
    ("DCE.eg2610-C-4650", 1, 0),
]

positions = {}
now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
for sym, pos_long, pos_short in holdings:
    try:
        q = api.get_quote(sym)
        und = getattr(q, "underlying_symbol", "?")
        last = getattr(q, "last_price", 0)
        strike = getattr(q, "strike_price", 0)
        m = re.search(r'[CP]\d+$', sym.upper())
        opt_class = "CALL" if (m and "C" in m.group()) or ("C" in sym and "P" not in sym.split("-")[-1]) else "PUT"

        pid = f"{sym}_SYNC"
        positions[pid] = {
            "position_id": pid,
            "symbol": sym,
            "underlying": und,
            "option_class": opt_class,
            "direction": "SELL" if pos_short > pos_long else "BUY",
            "entry_time": now,
            "entry_price": float(last),
            "quantity": max(pos_long, pos_short),
            "entry_underlying_price": float(getattr(api.get_quote(und), "last_price", 0)) if und != "?" else 0,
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
        print(f"  ✓ {sym:28s} L={pos_long} S={pos_short} last={last:.1f} strike={strike:.0f} {opt_class}")
    except Exception as e:
        print(f"  ? {sym}: {e}")

if os.path.exists("positions.json"):
    os.rename("positions.json", "positions.json.bak")
with open("positions.json", "w", encoding="utf-8") as f:
    json.dump(positions, f, indent=2, ensure_ascii=False)

print(f"\n✓ 已写入 {len(positions)} 条持仓记录到 positions.json")

by_und = {}
for p in positions.values():
    by_und.setdefault(p["underlying"], []).append(p)
print(f"\n按 underlying 分组:")
for und, ps in sorted(by_und.items()):
    net = sum((p.get("_tq_short",0) if p.get("direction")=="SELL" else -p.get("_tq_long",0)) for p in ps)
    print(f"  {und:20s}: {len(ps)} 个合约")

api.close()
