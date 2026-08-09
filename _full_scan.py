"""全账户持仓扫描 - 遍历所有期权链查真实持仓"""
import sys, os, json
sys.path.insert(0, os.path.dirname(__file__))

from tqsdk import TqApi, TqKq, TqAuth
from dotenv import load_dotenv
load_dotenv()

api = TqApi(account=TqKq(), auth=TqAuth(os.getenv("TQ_USER"), os.getenv("TQ_PASS")))

acc = api.get_account()
print(f"=== 账户 ===")
print(f"权益: {acc.balance:.2f}  可用: {acc.available:.2f}  保证金: {acc.margin:.2f}  风险度: {acc.risk_ratio:.4f}")

from short_option_scanner import discover_main_futures
futures, und_opts = discover_main_futures(api)
print(f"\n=== 品种扫描 ===")
print(f"发现期货: {len(futures)} 个")
print(f"有期权的品种: {len(und_opts)} 个")

all_opt_symbols = []
for und, opts in und_opts.items():
    all_opt_symbols.extend(opts)
print(f"总期权合约数: {len(all_opt_symbols)}")

print(f"\n=== 持仓扫描 ===")
holdings = []
total = len(all_opt_symbols)
for i, sym in enumerate(all_opt_symbols):
    if i % 2000 == 0 and i > 0:
        print(f"  进度: {i}/{total} ({i*100//total}%)")
    try:
        pos = api.get_position(sym)
        if pos.pos != 0:
            q = api.get_quote(sym)
            moneyness = "ITM" if q.last_price > q.strike_price * 1.001 else ("OTM" if q.last_price < q.strike_price * 0.999 else "ATM")
            holdings.append({
                "symbol": sym,
                "pos": pos.pos,
                "long": pos.pos_long,
                "short": pos.pos_short,
                "margin": pos.margin,
                "underlying": q.underlying_symbol,
                "strike": q.strike_price,
                "last": q.last_price,
                "moneyness": moneyness,
                "open_interest": q.open_interest,
                "volume": q.volume,
            })
    except Exception as e:
        pass

print(f"\n=== 发现持仓 {len(holdings)} 个 ===")
total_margin = 0
by_underlying = {}
for h in holdings:
    ul = h["underlying"]
    by_underlying.setdefault(ul, []).append(h)
    total_margin += h["margin"]
    direction = "SHORT" if h["pos"] < 0 else "LONG "
    print(f"  {direction} {h['symbol']:22s} pos={h['pos']:+4d} strike={h['strike']:7.1f} last={h['last']:6.1f} "
          f"OI={h['open_interest']:6d} moneyness={h['moneyness']}  margin={h['margin']:.0f}")

print(f"\n持仓总保证金: {total_margin:.2f}")
print(f"\n按 underlying 分组:")
for ul, hs in sorted(by_underlying.items()):
    net = sum(h["pos"] for h in hs)
    mg = sum(h["margin"] for h in hs)
    print(f"  {ul:18s}: {len(hs)} 个合约, 净头寸={net:+d}, 保证金={mg:.0f}")

api.close()
