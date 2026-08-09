import json, os
if os.path.exists("positions.json"):
    data = json.load(open("positions.json", "r", encoding="utf-8"))
    print(f"本地 positions.json: {len(data)} 条记录")
    for i, p in enumerate(data):
        sym = p.get("symbol", "?")
        st = p.get("state", "?")
        pos = p.get("net_pos", p.get("pos", "?"))
        und = p.get("underlying", "?")
        print(f"  {i+1:2d}. {sym:28s} state={st:15s} pos={pos:+4d}  underlying={und}")
else:
    print("positions.json 不存在")
