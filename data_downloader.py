"""
历史数据下载器（天勤 TqSdk 原生实现）
===================================
依据：天勤官方文档 tqsdk.tools.DataDownloader
  - https://doc.shinnytech.com/tqsdk/latest/reference/tqsdk.tools.download.html

功能：
  1. 使用 DataDownloader 下载主力期货 + 期权合约的历史日线数据
  2. 若 DataDownloader 不可用（非专业版），退而使用 get_kline_serial 逐合约下载
  3. 数据保存到 data/ 目录，按合约/周期分类

用法：
  python data_downloader.py                     # 下载默认品种 3 个月数据
  python data_downloader.py --months 6           # 下载 6 个月数据
  python data_downloader.py --symbols SHFE.fu2609 DCE.m2509  # 指定品种
"""

import os
import sys
import logging
import argparse
from datetime import datetime, date, timedelta
from contextlib import closing
from collections import defaultdict

from dotenv import load_dotenv
from tqsdk import TqApi, TqAuth

load_dotenv()

log = logging.getLogger("DataDownloader")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False

# 数据存储目录
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)

# 天勤凭据
TQ_USER = os.getenv("TQ_USER", "")
TQ_PASS = os.getenv("TQ_PASS", "")

# 默认下载的品种列表（主力期货 + 活跃期权标的）
# 来源：short_option_scanner.py 的 PRODUCT_MARGIN_RATES + 流动性筛选
DEFAULT_PRODUCTS = [
    "SHFE.fu", "SHFE.ag", "SHFE.au", "SHFE.rb", "SHFE.ru",
    "DCE.m",   "DCE.i",  "DCE.eg", "DCE.pp", "DCE.l",
    "CZCE.TA", "CZCE.MA", "CZCE.SA", "CZCE.FG",
    "GFEX.si", "GFEX.lc",
]


def discover_active_contracts(api, products: list) -> dict:
    """发现各品种的活跃合约（主力月）

    依据：天勤官方文档 t55 https://doc.shinnytech.com/tqsdk/latest/demo/base.html#t55
    使用 query_quotes 查询所有未过期期货合约，按品种分组取最近月

    Args:
        api: TqApi 实例
        products: 品种列表 ["SHFE.fu", "DCE.m", ...]

    Returns:
        {product_code: [contract_symbol, ...]}  如 {"SHFE.fu": ["SHFE.fu2609", "SHFE.fu2610"]}
    """
    all_futures = api.query_quotes(ins_class="FUTURE", expired=False)
    log.info(f"全市场期货合约数: {len(all_futures)}")

    product_to_contracts = defaultdict(list)
    for sym in all_futures:
        for prod in products:
            exchange, prod_code = prod.split(".")
            if sym.startswith(f"{exchange}.{prod_code}"):
                product_to_contracts[prod].append(sym)

    # 每组取最近 2 个月合约
    result = {}
    for prod, contracts in product_to_contracts.items():
        contracts.sort()
        result[prod] = contracts[:2]  # 主力 + 次主力

    log.info(f"发现 {len(result)} 个品种，共 {sum(len(v) for v in result.values())} 个合约")
    return result


def discover_options_for_futures(api, futures: list) -> list:
    """发现期货对应的期权合约

    依据：天勤官方文档 t55

    Args:
        api: TqApi 实例
        futures: 期货合约列表 ["SHFE.fu2609", "DCE.m2609", ...]

    Returns:
        期权合约列表
    """
    all_options = api.query_quotes(ins_class="OPTION", expired=False)
    log.info(f"全市场期权合约数: {len(all_options)}")

    from short_option_scanner import parse_underlying

    option_list = []
    future_set = set(futures)
    for opt in all_options:
        und = parse_underlying(opt)
        if und in future_set:
            option_list.append(opt)

    log.info(f"匹配到 {len(option_list)} 个期权合约")
    return option_list


def download_with_datadownloader(api, symbol_list: list, dur_sec: int,
                                  start_dt: date, end_dt: date,
                                  output_dir: str) -> dict:
    """使用天勤 DataDownloader 下载历史数据（专业版功能）

    依据：https://doc.shinnytech.com/tqsdk/latest/reference/tqsdk.tools.download.html

    Args:
        api: TqApi 实例
        symbol_list: 合约代码列表
        dur_sec: K线周期（秒），86400=日线，3600=小时线，60=分钟线
        start_dt: 起始日期
        end_dt: 结束日期
        output_dir: 输出目录

    Returns:
        {symbol: csv_file_path}
    """
    from tqsdk.tools import DataDownloader

    dur_label = {86400: "daily", 3600: "1h", 60: "1min", 0: "tick"}.get(dur_sec, str(dur_sec))
    log.info(f"使用 DataDownloader 下载 {len(symbol_list)} 个合约 {dur_label} 数据...")

    download_tasks = {}
    output_files = {}

    for sym in symbol_list:
        safe_name = sym.replace(".", "_").replace(" ", "_")
        csv_path = os.path.join(output_dir, f"{safe_name}_{dur_label}.csv")
        download_tasks[sym] = DataDownloader(
            api, symbol_list=sym, dur_sec=dur_sec,
            start_dt=start_dt, end_dt=end_dt,
            csv_file_name=csv_path,
        )
        output_files[sym] = csv_path

    with closing(api):
        while not all(v.is_finished() for v in download_tasks.values()):
            api.wait_update()
            progress = {k: f"{v.get_progress():.1f}%" for k, v in download_tasks.items()}
            # 每 10 秒打印一次进度
            if int(datetime.now().timestamp()) % 10 == 0:
                log.info(f"下载进度: {progress}")

    # 验证文件
    valid = {}
    for sym, path in output_files.items():
        if os.path.exists(path) and os.path.getsize(path) > 100:
            valid[sym] = path
        else:
            log.warning(f"下载失败或文件为空: {sym} → {path}")

    log.info(f"DataDownloader 完成: {len(valid)}/{len(symbol_list)} 个合约下载成功")
    return valid


def download_with_get_kline(api, symbol_list: list, dur_sec: int,
                             start_dt: date, end_dt: date,
                             output_dir: str) -> dict:
    """使用 get_kline_serial 逐合约下载（免费版兼容方案）

    依据：天勤官方文档 t30 https://doc.shinnytech.com/tqsdk/latest/demo/base.html#t30
    data_length 最大 8964（user_profile 硬性规则）

    退而求其次：下载最近 data_length 根 K 线到 CSV，不依赖 DataDownloader。

    Args:
        api: TqApi 实例
        symbol_list: 合约代码列表
        dur_sec: K线周期（秒）
        start_dt: 起始日期（仅用于计算 data_length）
        end_dt: 结束日期（仅用于计算 data_length）
        output_dir: 输出目录

    Returns:
        {symbol: csv_file_path}
    """
    dur_label = {86400: "daily", 3600: "1h", 60: "1min"}.get(dur_sec, str(dur_sec))
    log.info(f"使用 get_kline_serial 下载 {len(symbol_list)} 个合约 {dur_label} 数据...")

    # 估算需要的 K 线数量（日线：天数 × 1.2 缓冲）
    days = (end_dt - start_dt).days
    if dur_sec == 86400:
        data_length = min(days + 30, 8964)  # 日线
    elif dur_sec == 3600:
        data_length = min(days * 6, 8964)   # 小时线（每天约6根）
    elif dur_sec == 60:
        data_length = min(days * 300, 8964)  # 分钟线（每天约300根）
    else:
        data_length = 8964

    output_files = {}

    for i, sym in enumerate(symbol_list, 1):
        try:
            kline = api.get_kline_serial(sym, duration_seconds=dur_sec, data_length=data_length)
            # 等待数据就绪
            deadline = datetime.now().timestamp() + 5.0
            while datetime.now().timestamp() < deadline:
                api.wait_update(deadline=deadline)
                if len(kline) > 0:
                    break

            if len(kline) == 0:
                log.warning(f"[{i}/{len(symbol_list)}] {sym}: 无数据")
                continue

            safe_name = sym.replace(".", "_").replace(" ", "_")
            csv_path = os.path.join(output_dir, f"{safe_name}_{dur_label}.csv")
            kline.to_csv(csv_path, encoding="utf-8")
            output_files[sym] = csv_path
            log.info(f"[{i}/{len(symbol_list)}] {sym}: {len(kline)} 根K线 → {csv_path}")

        except Exception as e:
            log.warning(f"[{i}/{len(symbol_list)}] {sym}: 下载异常 {e}")

    log.info(f"get_kline_serial 完成: {len(output_files)}/{len(symbol_list)} 个合约下载成功")
    return output_files


def download_data(products: list = None, months: int = 3,
                   use_datadownloader: bool = True) -> dict:
    """主下载入口

    Args:
        products: 品种列表，默认 DEFAULT_PRODUCTS
        months: 下载月数
        use_datadownloader: 是否优先使用 DataDownloader（专业版）

    Returns:
        {
            "futures": {symbol: csv_path},
            "options": {symbol: csv_path},
        }
    """
    if products is None:
        products = DEFAULT_PRODUCTS

    end_dt = date.today()
    start_dt = end_dt - timedelta(days=months * 31)

    log.info("=" * 60)
    log.info(f"历史数据下载器")
    log.info(f"品种数: {len(products)}")
    log.info(f"时间范围: {start_dt} ~ {end_dt} ({months}个月)")
    log.info(f"数据目录: {DATA_DIR}")
    log.info("=" * 60)

    api = TqApi(auth=TqAuth(TQ_USER, TQ_PASS))

    try:
        # Step 1: 发现活跃合约
        log.info("Step 1: 发现活跃合约...")
        product_contracts = discover_active_contracts(api, products)
        all_futures = []
        for contracts in product_contracts.values():
            all_futures.extend(contracts)

        if not all_futures:
            log.warning("未发现任何活跃合约")
            return {"futures": {}, "options": {}}

        # Step 2: 发现对应期权
        log.info("Step 2: 发现期权合约...")
        all_options = discover_options_for_futures(api, all_futures)
        # 限制期权数量，但均匀分布在多个合约上，且确保 CALL 和 PUT 均衡
        if len(all_options) > 150:
            from short_option_scanner import parse_underlying
            # 按标的合约 + 期权类型分组
            grouped = {"CALL": defaultdict(list), "PUT": defaultdict(list)}
            for opt in all_options:
                und = parse_underlying(opt)
                if und is None:
                    continue
                # 判断 CALL/PUT：DCE 用 -C-/-P-，其他用 C/P 标记
                rest = opt.split(".", 1)[1] if "." in opt else opt
                if "-C-" in rest:
                    grouped["CALL"][und].append(opt)
                elif "-P-" in rest:
                    grouped["PUT"][und].append(opt)
                elif "C" in rest and "P" not in rest:
                    # CZCE/SHFE/INE/GFEX: 只有C标记 → CALL
                    grouped["CALL"][und].append(opt)
                elif "P" in rest and "C" not in rest:
                    # 只有P标记 → PUT
                    grouped["PUT"][und].append(opt)
                elif "C" in rest and "P" in rest:
                    # 两种标记都有，按位置判断
                    c_pos = rest.find("C") if "C" in rest else 999
                    p_pos = rest.find("P") if "P" in rest else 999
                    if c_pos < p_pos:
                        grouped["CALL"][und].append(opt)
                    else:
                        grouped["PUT"][und].append(opt)

            # 每个标的取均衡数量的 CALL 和 PUT
            balanced = []
            all_unds = set(list(grouped["CALL"].keys()) + list(grouped["PUT"].keys()))
            for und in sorted(all_unds):
                calls = grouped["CALL"].get(und, [])
                puts = grouped["PUT"].get(und, [])
                # 每个标的取 8 个 CALL + 7 个 PUT（共15个）
                take_calls = min(len(calls), 8)
                take_puts = min(len(puts), 7)
                balanced.extend(calls[:take_calls])
                balanced.extend(puts[:take_puts])

            all_options = balanced[:200]
            call_cnt = sum(1 for o in all_options if "-C-" in o.split(".", 1)[1] or
                          ("C" in o.split(".", 1)[1] and "P" not in o.split(".", 1)[1]))
            log.info(f"期权合约均衡采样: {len(all_options)} 个 (CALL≈{call_cnt} / PUT≈{len(all_options)-call_cnt})")

        # Step 3: 下载期货数据
        log.info(f"Step 3: 下载 {len(all_futures)} 个期货日线数据...")
        api.close()
        api = TqApi(auth=TqAuth(TQ_USER, TQ_PASS))

        # 关闭旧的 api，重新创建用于下载
        try:
            import tqsdk.tools
            has_datadownloader = True
        except ImportError:
            has_datadownloader = False

        if use_datadownloader and has_datadownloader:
            try:
                futures_data = download_with_datadownloader(
                    api, all_futures, dur_sec=86400,
                    start_dt=start_dt, end_dt=end_dt, output_dir=DATA_DIR,
                )
            except Exception as e:
                log.warning(f"DataDownloader 失败: {e}")
                log.warning("退而使用 get_kline_serial")
                api.close()
                api = TqApi(auth=TqAuth(TQ_USER, TQ_PASS))
                futures_data = download_with_get_kline(
                    api, all_futures, dur_sec=86400,
                    start_dt=start_dt, end_dt=end_dt, output_dir=DATA_DIR,
                )
        else:
            if use_datadownloader and not has_datadownloader:
                log.warning("DataDownloader 不可用（需专业版），退而使用 get_kline_serial")
            futures_data = download_with_get_kline(
                api, all_futures, dur_sec=86400,
                start_dt=start_dt, end_dt=end_dt, output_dir=DATA_DIR,
            )

        # Step 4: 下载期权数据（限制数量，只下载与已下载期货对应的期权）
        log.info(f"Step 4: 下载 {len(all_options)} 个期权日线数据...")
        api.close()
        api = TqApi(auth=TqAuth(TQ_USER, TQ_PASS))

        if use_datadownloader and has_datadownloader:
            try:
                options_data = download_with_datadownloader(
                    api, all_options, dur_sec=86400,
                    start_dt=start_dt, end_dt=end_dt, output_dir=DATA_DIR,
                )
            except Exception as e:
                log.warning(f"DataDownloader 失败: {e}")
                log.warning("退而使用 get_kline_serial")
                api.close()
                api = TqApi(auth=TqAuth(TQ_USER, TQ_PASS))
                options_data = download_with_get_kline(
                    api, all_options, dur_sec=86400,
                    start_dt=start_dt, end_dt=end_dt, output_dir=DATA_DIR,
                )
        else:
            options_data = download_with_get_kline(
                api, all_options, dur_sec=86400,
                start_dt=start_dt, end_dt=end_dt, output_dir=DATA_DIR,
            )

        # 汇总
        result = {
            "futures": futures_data,
            "options": options_data,
            "start_dt": start_dt.isoformat(),
            "end_dt": end_dt.isoformat(),
            "data_dir": DATA_DIR,
        }

        # 保存元数据
        import json
        meta_path = os.path.join(DATA_DIR, "metadata.json")
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2, default=str)

        log.info("")
        log.info("=" * 60)
        log.info(f"下载完成!")
        log.info(f"  期货: {len(futures_data)} 个合约")
        log.info(f"  期权: {len(options_data)} 个合约")
        log.info(f"  数据目录: {DATA_DIR}")
        log.info(f"  元数据: {meta_path}")
        log.info("=" * 60)

        return result

    finally:
        api.close()


# ======================================================================
# 自检 & CLI
# ======================================================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="天勤历史数据下载器")
    parser.add_argument("--months", type=int, default=3, help="下载月数 (默认: 3)")
    parser.add_argument("--symbols", nargs="+", help="指定品种 (如: SHFE.fu DCE.m)")
    parser.add_argument("--no-datadownloader", action="store_true", help="禁用 DataDownloader，使用 get_kline_serial")
    args = parser.parse_args()

    products = args.symbols if args.symbols else None
    use_dd = not args.no_datadownloader

    result = download_data(products=products, months=args.months, use_datadownloader=use_dd)

    # 验证
    futures_count = len(result.get("futures", {}))
    options_count = len(result.get("options", {}))
    if futures_count == 0 and options_count == 0:
        log.warning("未下载任何数据，请检查网络连接和天勤账户")
        sys.exit(1)
    else:
        log.info("自检通过")