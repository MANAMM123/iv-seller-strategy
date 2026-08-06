"""TqSdk 官方规范合规审计脚本 — 10 条硬规则 + 10 项验证清单"""
import os, re, sys

ROOT = r"g:\0725"
EXCLUDE_PREFIX = ("_", "debug_", "test_")

def get_core_files():
    files = []
    for f in os.listdir(ROOT):
        if f.endswith(".py") and not f.startswith(EXCLUDE_PREFIX):
            files.append(f)
    return sorted(files)

def read_file(fname):
    try:
        with open(os.path.join(ROOT, fname), encoding="utf-8", errors="ignore") as f:
            return f.read(), f.readlines()
    except Exception:
        return "", []

def audit():
    files = get_core_files()
    print(f"审计 {len(files)} 个核心文件: {files}\n")
    results = {}

    # ================ R1: 第三方 TA 库 ================
    print("【R1】第三方 TA 库 (talib / ta / pandas_ta)")
    results["R1"] = {"pass": True, "violations": []}
    for f in files:
        content, _ = read_file(f)
        for lib in ["talib", "pandas_ta"]:
            if f"import {lib}" in content or f"from {lib}" in content:
                results["R1"]["pass"] = False
                results["R1"]["violations"].append(f"{f}: {lib}")
                print(f"  ❌ {f}: import {lib}")
    if results["R1"]["pass"]:
        print("  ✅ 全部通过")

    # ================ R2: 自定义 BS ================
    print("\n【R2】自定义 Black-Scholes")
    results["R2"] = {"pass": True, "violations": []}
    bs_patterns = [r"black[-_]?scholes", r"blksch", r"\bbs_call\b", r"\bbs_put\b"]
    for f in files:
        content, _ = read_file(f)
        for pat in bs_patterns:
            if re.search(pat, content, re.I):
                results["R2"]["pass"] = False
                results["R2"]["violations"].append(f"{f}: {pat}")
                print(f"  ⚠️  {f}: 疑似自定义 BS")
                break
    if results["R2"]["pass"]:
        print("  ✅ 全部通过")

    # ================ R3: 外部 IV 服务 ================
    print("\n【R3】外部 IV 服务 (OpenVlab) — 是否在运行时 import 并调用")
    results["R3"] = {"pass": True, "violations": []}
    for f in files:
        content, lines = read_file(f)
        if f == "openvlab_data.py":
            continue  # 这个模块本身是遗留文件
        # 检查是否 import 并实际使用（注释不算）
        has_import = False
        has_usage = False
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "openvlab_data" in stripped and "import" in stripped:
                has_import = True
            if any(x in stripped for x in ["enrich_candidate", "ov_", "ov.", "openvlab_data."]):
                if not stripped.startswith("#"):
                    has_usage = True
        if has_import or has_usage:
            results["R3"]["pass"] = False
            results["R3"]["violations"].append(f"{f}: import并调用OpenVlab")
            print(f"  ❌ {f}: import 并调用 OpenVlab — 应删除或注释掉")
    if results["R3"]["pass"]:
        print("  ✅ 全部通过（注释里的历史说明不算违规）")

    # ================ R4: data_length ================
    print("\n【R4】data_length <= 8964")
    results["R4"] = {"pass": True, "violations": []}
    for f in files:
        content, lines = read_file(f)
        for i, line in enumerate(lines, 1):
            m = re.search(r"data_length\s*=\s*(\d+)", line)
            if m:
                val = int(m.group(1))
                if val > 8964:
                    results["R4"]["pass"] = False
                    results["R4"]["violations"].append(f"{f}:{i} data_length={val}")
                    print(f"  ❌ {f}:{i}: data_length={val}")
                else:
                    print(f"  ✅ {f}:{i}: data_length={val}")
    if results["R4"]["pass"]:
        print("  ✅ 全部通过")

    # ================ R5: 合约代码 ================
    print("\n【R5】合约代码小写标的")
    results["R5"] = {"pass": True, "violations": []}
    for f in files:
        content, lines = read_file(f)
        for i, line in enumerate(lines, 1):
            if line.strip().startswith("#"):
                continue
            # 检查 EXCHANGE.标的 中的标的是否大写
            for m in re.finditer(r"(SHFE|DCE|CZCE|INE|GFEX)\.([A-Z][A-Za-z]*)(\d)", line):
                underlying = m.group(2)
                if underlying and underlying[0].isupper() and len(underlying) > 1:
                    code = f"{m.group(1)}.{m.group(2)}{m.group(3)}"
                    results["R5"]["pass"] = False
                    results["R5"]["violations"].append(f"{f}:{i} {code}")
                    print(f"  ❌ {f}:{i}: {code} (标的应小写)")
    if results["R5"]["pass"]:
        print("  ✅ 全部通过")

    # ================ R6: TargetPosTask ================
    print("\n【R6】TargetPosTask 优先 (官方 370次 vs insert_order 99次)")
    results["R6"] = {"pass": True, "violations": []}
    total_tp = 0
    total_io = 0
    for f in files:
        content, _ = read_file(f)
        tp = content.count("TargetPosTask")
        io = content.count("insert_order")
        total_tp += tp
        total_io += io
        if tp == 0 and io > 0:
            results["R6"]["pass"] = False
            results["R6"]["violations"].append(f"{f}: 0 TargetPosTask, {io} insert_order")
        if tp or io:
            tag = "✅" if tp > 0 else "⚠️ "
            print(f"  {tag} {f}: TargetPosTask={tp} insert_order={io}")
    print(f"  >>> 总计: TargetPosTask={total_tp} insert_order={total_io}")
    if total_tp == 0 and total_io > 0:
        results["R6"]["pass"] = False
        print("  ❌❌❌ 严重违规！官方 TargetPosTask 是主流（370次/93个策略）")

    # ================ R7: wait_update ================
    print("\n【R7】主循环使用 wait_update (而非裸 time.sleep)")
    results["R7"] = {"pass": True, "violations": []}
    for f in files:
        content, lines = read_file(f)
        has_wait_update = "wait_update" in content
        has_main_loop = "while True" in content
        has_time_sleep = "time.sleep(" in content

        # 在有 TqApi 的文件中检查
        if "TqApi" in content:
            if not has_wait_update and has_main_loop:
                results["R7"]["pass"] = False
                results["R7"]["violations"].append(f"{f}: 有while True但无wait_update")
                print(f"  ❌ {f}: 有 while True 主循环但无 wait_update")
            elif has_time_sleep and has_wait_update:
                # 检查 time.sleep 是否在 TqApi 上下文（通常 main loop 线程外的后台线程是 OK 的）
                print(f"  ⚠️  {f}: 有 wait_update 但也有 time.sleep（需确认是否在非 API 线程）")
    if results["R7"]["pass"]:
        print("  ✅ 全部通过")

    # ================ R8: K线就绪 ================
    print("\n【R8】get_kline_serial 后等待数据就绪")
    results["R8"] = {"pass": True, "violations": []}
    for f in files:
        content, lines = read_file(f)
        for i, line in enumerate(lines):
            if "get_kline_serial" in line and not line.strip().startswith("#"):
                # 检查后续 15 行内是否有 wait_update + len 检查
                window = lines[i+1:i+15]
                has_wait = any("wait_update" in l for l in window)
                has_len_check = any("len(" in l and "kline" in l.lower() for l in window)
                if not has_wait:
                    results["R8"]["pass"] = False
                    results["R8"]["violations"].append(f"{f}:{i+1} 无wait_update等待")
                    print(f"  ❌ {f}:{i+1}: get_kline_serial 后无 wait_update 等待")
                elif not has_len_check:
                    print(f"  ⚠️  {f}:{i+1}: 有 wait_update 但未见 len 就绪检查")
    if results["R8"]["pass"]:
        print("  ✅ 全部通过")

    # ================ R9: trading_status ================
    print("\n【R9】下单前检查 quote.trading_status")
    results["R9"] = {"pass": True, "violations": []}
    for f in files:
        content, _ = read_file(f)
        has_insert = "insert_order" in content
        has_status = "trading_status" in content
        if has_insert:
            if has_status:
                print(f"  ✅ {f}: 有 insert_order 且检查 trading_status")
            else:
                results["R9"]["pass"] = False
                results["R9"]["violations"].append(f"{f}: 有insert_order但无trading_status检查")
                print(f"  ❌ {f}: 有 insert_order 但未检查 trading_status")
        else:
            print(f"  —  {f}: 无 insert_order")

    # ================ R10: 敏感信息 ================
    print("\n【R10】敏感信息走 .env (不硬编码)")
    results["R10"] = {"pass": True, "violations": []}
    skip_patterns = ["getenv", "os.environ", ".env", "dotenv", "FEISHU_WEBHOOK", "webhook_url", "password",
                     "auth=", "authorize", "MONITOR_PASSWORD", "TQ_PASS", "TQ_USER", "SIMNOW",
                     "YOUR_ACCOUNT", "YOUR_PASSWORD", "LOGIN_REQUIRED", "登录"]
    for f in files:
        content, lines = read_file(f)
        for i, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            # password=xxx 硬编码检测
            m = re.search(r'(password|passwd|secret|api_key|token|pwd)\s*=\s*["\x27]([^"\x27]+)["\x27]', stripped, re.I)
            if m:
                if not any(skip.lower() in stripped.lower() for skip in skip_patterns):
                    results["R10"]["pass"] = False
                    results["R10"]["violations"].append(f"{f}:{i} {stripped[:80]}")
                    print(f"  ❌ {f}:{i}: 疑似硬编码: {stripped[:80]}")
    if results["R10"]["pass"]:
        print("  ✅ 全部通过")

    # ================ 汇总 ================
    print("\n" + "=" * 60)
    print("合规审计汇总")
    print("=" * 60)
    passed = sum(1 for r in results.values() if r["pass"])
    failed = sum(1 for r in results.values() if not r["pass"])
    print(f"\n通过: {passed}/10  违规: {failed}/10")
    print("\n违规清单（按严重程度排序）:")

    severity_order = ["R6", "R3", "R2", "R5", "R8", "R9", "R7", "R10", "R1", "R4"]
    for rule in severity_order:
        if rule in results and not results[rule]["pass"]:
            violations = results[rule]["violations"]
            print(f"\n  [{rule}] {len(violations)} 处违规:")
            for v in violations:
                print(f"    - {v}")

    return results

if __name__ == "__main__":
    audit()
