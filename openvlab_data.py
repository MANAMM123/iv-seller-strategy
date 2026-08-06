"""
OpenVlab 数据抓取模块（补充 TqSdk 免费版缺失的 IV 历史数据）
================================================
数据源：https://www.openvlab.cn （无需登录的公开行情接口）

已验证可用的 API 端点：
  - /api/dto/{品种}?exps={月份}      期权链 T 型报价（含 IV/Delta/Gamma/Theta/Vega/OI/bid/ask）
  - /api/history-atmvol              平值 IV 历史序列（分钟级 / 日级）
  - /api/history                     标的 K 线历史（OHLCV）
  - /api/last-bar/{合约}             最新一根 K 线
  - /api/symbol/{合约}               合约规格信息

设计原则：
  - 本模块仅用于"补充" TqSdk 免费版缺失的 IV 历史数据，不替代 TqSdk 任何原生 API
  - 仅使用 Python 标准库 urllib（不引入 requests 等第三方依赖，与扫描器风格一致）
  - 所有 nan/None 安全处理（与 short_option_scanner.py 的 safe_float 风格一致）
  - 使用 logging（遵循 user_profile 硬性规则 #6：禁止 print）
  - 网络请求带重试 + 超时，避免阻塞主扫描流程
"""

import json
import re
import math
import time
import os
import logging
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv

# 日志配置（独立 logger，避免与扫描器冲突）
log = logging.getLogger("OpenVlabData")
if not log.handlers:
    _h = logging.StreamHandler()
    _h.setLevel(logging.INFO)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False

# API 基址
API_BASE = "https://www.openvlab.cn"

# 加载 .env 并读取 OpenVlab 登录 Cookie（期权链 T 型报价接口 /api/dto 需要登录）
# 依据 user_profile 硬性规则 #7：凭据走 .env + os.getenv()，禁止写死在代码中
# Cookie 获取方式：浏览器登录 openvlab.cn → F12 → Application → Cookies → 复制完整 cookie 字符串
load_dotenv()
OPENVLAB_COOKIE = os.getenv("OPENVLAB_COOKIE", "")

# 请求超时（秒）
REQUEST_TIMEOUT = 8
# 最大重试次数
MAX_RETRIES = 2
# 重试间隔（秒）
RETRY_INTERVAL = 1.0

# 简易内存缓存（避免同一品种重复请求）
_CACHE: Dict[str, Tuple[float, Any]] = {}
# 缓存有效期（秒）
CACHE_TTL = 300  # 5 分钟


# ----------------------------------------------------------------------
# 安全转换函数（与扫描器风格保持一致）
# ----------------------------------------------------------------------
def _safe_float(value: Any, default: float = 0.0) -> float:
    """安全转 float，处理 nan/None"""
    if value is None:
        return default
    try:
        f = float(value)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    """安全转 int"""
    if value is None:
        return default
    try:
        f = float(value)
        if math.isnan(f) or math.isinf(f):
            return default
        return int(f)
    except (TypeError, ValueError):
        return default


# ----------------------------------------------------------------------
# 代码转换：天勤合约代码 → OpenVlab 合约代码
# ----------------------------------------------------------------------
def tqsdk_to_openvlab_symbol(tqsdk_symbol: str) -> Optional[Tuple[str, str]]:
    """天勤合约代码 → OpenVlab (品种, 合约)

    转换规则（去交易所前缀，品种转大写）：
        SHFE.fu2609 → ("FU", "FU2609")
        DCE.m2509   → ("M",   "M2509")
        CZCE.SR509  → ("SR",  "SR509")
        GFEX.lc2509 → ("LC",  "LC2509")

    期权合约也支持（用于直接查期权 K 线）：
        SHFE.fu2609C4000 → ("FU", "FU2609C4000")
        DCE.m2509-C-3000 → ("M", "M2509C3000")
        CZCE.SR509C5000  → ("SR", "SR509C5000")
    """
    if not tqsdk_symbol or "." not in tqsdk_symbol:
        return None
    exchange, rest = tqsdk_symbol.split(".", 1)

    # CZCE 3 位数字月份，其他交易所 4 位
    if exchange in ("SHFE", "INE", "GFEX"):
        # 大小写不敏感，统一转大写
        # 期货：au2609 → AU2609；期权：au2609C500 → AU2609C500
        ov_symbol = rest.upper()
        # 提取品种部分（字母前缀）
        m = re.match(r'^([A-Z]+)', ov_symbol)
        if not m:
            return None
        product = m.group(1)
        return (product, ov_symbol)

    if exchange == "DCE":
        # DCE 期货小写：m2509 → M2509；期权：m2509-C-3000 → M2509C3000
        # 去掉 - 分隔符
        parts = rest.split("-")
        if len(parts) == 1:
            # 期货
            ov_symbol = parts[0].upper()
            m = re.match(r'^([A-Z]+)', ov_symbol)
            product = m.group(1) if m else ov_symbol
            return (product, ov_symbol)
        elif len(parts) == 3:
            # 期权 m2509-C-3000 → 品种 m，合约 M2509C3000
            m = re.match(r'^([A-Za-z]+)', parts[0])
            if not m:
                return None
            product = m.group(1).upper()
            strike = parts[2]
            ov_symbol = f"{parts[0].upper()}{parts[1].upper()}{strike}"
            return (product, ov_symbol)
        return None

    if exchange == "CZCE":
        # CZCE 3 位月份：SR509 → SR509；期权 SR509C5000 → SR509C5000
        ov_symbol = rest.upper()
        m = re.match(r'^([A-Z]+)', ov_symbol)
        if not m:
            return None
        product = m.group(1)
        return (product, ov_symbol)

    if exchange == "CFFEX":
        # CFFEX 期权 HO2608-C-2500 → HO2608C2500
        parts = rest.split("-")
        if len(parts) == 1:
            ov_symbol = parts[0].upper()
        elif len(parts) == 3:
            ov_symbol = f"{parts[0].upper()}{parts[1].upper()}{parts[2]}"
        else:
            return None
        m = re.match(r'^([A-Z]+)', ov_symbol)
        product = m.group(1) if m else ov_symbol
        return (product, ov_symbol)

    return None


def tqsdk_to_openvlab_expiry(tqsdk_symbol: str) -> Optional[str]:
    """从天勤合约代码提取到期月份（YYYYMM 6位完整格式，OpenVlab API 要求）

    SHFE.fu2609 → "202609"
    DCE.m2509   → "202509"
    CZCE.SR509  → "202509"（CZCE 3 位补全为 6 位）
    GFEX.lc2509 → "202509"
    """
    result = tqsdk_to_openvlab_symbol(tqsdk_symbol)
    if not result:
        return None
    _, ov_symbol = result
    # 提取月份部分（数字）
    # 期货：AU2609 → 2609；SR509 → 509 (CZCE)
    m = re.search(r'([A-Z]+)(\d+)', ov_symbol)
    if not m:
        return None
    month_str = m.group(2)
    # 统一补全为 6 位 YYYYMM
    if len(month_str) == 3:
        # CZCE 509 → 202509
        month_str = "202" + month_str
    elif len(month_str) == 4:
        # 2609 → 202609
        month_str = "20" + month_str
    return month_str


# ----------------------------------------------------------------------
# HTTP 请求（标准库 urllib，无第三方依赖）
# ----------------------------------------------------------------------
def _http_get(url: str, use_cache: bool = True) -> Optional[Dict]:
    """发起 GET 请求，返回 JSON dict

    Args:
        url: 完整 URL
        use_cache: 是否使用缓存

    Returns:
        dict 或 None（失败时）
    """
    # 检查缓存
    if use_cache:
        cached = _CACHE.get(url)
        if cached and (time.time() - cached[0] < CACHE_TTL):
            return cached[1]

    last_err = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Accept": "application/json",
                    "Referer": "https://www.openvlab.cn/market",
                    "Cookie": OPENVLAB_COOKIE,  # 登录 Cookie（/api/dto 期权链需要登录）
                }
            )
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                raw = resp.read().decode("utf-8")
                data = json.loads(raw)
                # 写入缓存
                if use_cache and data:
                    _CACHE[url] = (time.time(), data)
                return data
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code}: {e.reason}"
            log.debug(f"  请求失败 [{attempt+1}/{MAX_RETRIES+1}] {url} - {last_err}")
        except urllib.error.URLError as e:
            last_err = f"URL Error: {e.reason}"
            log.debug(f"  请求失败 [{attempt+1}/{MAX_RETRIES+1}] {url} - {last_err}")
        except Exception as e:
            last_err = str(e)
            log.debug(f"  请求失败 [{attempt+1}/{MAX_RETRIES+1}] {url} - {last_err}")

        if attempt < MAX_RETRIES:
            time.sleep(RETRY_INTERVAL)

    log.warning(f"  OpenVlab 请求失败（重试 {MAX_RETRIES} 次后放弃）: {url} - {last_err}")
    return None


def clear_cache():
    """清空缓存"""
    _CACHE.clear()


# ----------------------------------------------------------------------
# 1. 期权链 T 型报价抓取
# ----------------------------------------------------------------------
def fetch_option_chain(product: str, expiry: str) -> Optional[Dict]:
    """抓取期权链 T 型报价

    API: /api/dto/{品种}?exps={月份}
    示例: /api/dto/FU?exps=202609

    返回结构（节选）：
        {
          "code": 0,
          "result": {
            "context": {
              "i": [{  # 标的信息
                "s": "FU2609", "l": 3638.0, "p": 3530.0,  # last_price, pre_settlement
                "b": 3638.0, "a": 3639.0, "v": 239665, "o": 166558  # bid/ask/volume/open_interest
              }],
              "c": {  # 期权链（按行权价）
                "FU2609": {
                  "exp": "260818", "exp_month": "2609",  # 到期日、到期月
                  "2800": {  # 行权价
                    "c": {  # CALL
                      "a": 913.5, "b": 838.0,  # ask/bid
                      "o": 0, "v": 0,  # OI/volume
                      "iv": 63.53, "de": 0.9747, "ga": 0.000113,
                      "th": -1.198574, "ve": 0.444896,
                      "t": 842.766, "f": 3639.0579  # 理论价、标的价
                    },
                    "p": {  # PUT
                      "a": 5.0, "b": 4.5, "o": 3210, "v": 454,
                      "iv": 63.53, "de": -0.024, ...
                    }
                  },
                  ...
                }
              },
              "r": {  # 无风险利率（按期限）
                "1d": 0.01586, "7d": 0.01786, "30d": 0.02398, "365d": 0.02532
              }
            }
          }
        }
    """
    url = f"{API_BASE}/api/dto/{urllib.parse.quote(product)}?exps={urllib.parse.quote(expiry)}"
    return _http_get(url)


def parse_option_chain(data: Dict) -> Dict:
    """解析期权链数据，返回结构化字典

    OpenVlab API 返回结构（登录后，通过 /api/dto/{品种}?exps={月份}）：
        result.context = {
          "r": {  # 无风险利率（按期限）
            "1d": 0.01586, ..., "365d": 0.02532
          },
          "i": {  # 行情上下文（含期权链）
            "s": [交易时段],
            "i": [标的信息数组，第一个是标的行情],
            "c": {  # 期权链（登录后才有，未登录为空）
              "FU2609": {
                "exp": "260818", "exp_month": "2609",  # 到期日、到期月
                "n": "FU:260818", "ss": 2, "es": 0, "ae": 0, "sh": 0,  # 元数据
                "pf": {...}, "ua": "...", "spc": ..., "x": ..., "fwd": ...,  # 合约规格
                "s": {  # 关键：行权价数据在 "s" 字段下（不是直接在合约代码下）
                  "2800": {  # 行权价
                    "c": {CALL数据},  # a=ask, b=bid, l=last, p=pre_close, o=oi, v=volume,
                                      # iv=隐波, de=delta, ga=gamma, th=theta, ve=vega, t=理论价, f=标的价
                    "p": {PUT数据}
                  },
                  "3000": {...},
                  ...
                }
              }
            }
          }
        }

    Returns:
        {
          "underlying": {"symbol": "FU2609", "last_price": 3630.0, ...},
          "risk_free_rate": 0.02532,  # 按 365 天
          "expiries": [{"expiry": "260818", "month": "2609"}],
          "strikes": [
            {
              "strike": 2800.0,
              "call": {"bid": 828.5, "ask": 913.5, "oi": 0, "iv": 0.6339, "delta": 0.9745, ...},
              "put":  {"bid": 4.5,   "ask": 5.0,   "oi": 3261, "iv": 0.6339, "delta": -0.0243, ...}
            },
            ...
          ]
        }
    """
    result = {"underlying": {}, "risk_free_rate": 0.025, "expiries": [], "strikes": []}

    if not data or data.get("code") != 0:
        return result

    payload = data.get("result") or {}
    ctx = payload.get("context") or {}

    # 无风险利率（取 365 天）
    r_dict = ctx.get("r") or {}
    result["risk_free_rate"] = _safe_float(r_dict.get("365d"), 0.025)

    # 行情上下文（i 是一个 object，包含 s/i/c 三个子字段）
    i_ctx = ctx.get("i") or {}
    if not i_ctx:
        return result

    # 标的信息（i.i 是数组，第一个元素是标的行情）
    instr_list = i_ctx.get("i") or []
    if instr_list:
        und = instr_list[0]
        result["underlying"] = {
            "symbol": und.get("s", ""),
            "last_price": _safe_float(und.get("l")),
            "pre_settlement": _safe_float(und.get("p")),
            "bid": _safe_float(und.get("b")),
            "ask": _safe_float(und.get("a")),
            "volume": _safe_int(und.get("v")),
            "open_interest": _safe_int(und.get("o")),
        }

    # 期权链（i.c 是 dict，key=合约代码，value=该合约的期权链元数据+行权价数据）
    # 关键修复：行权价数据在 chain_data["s"] 字段下，而不是直接在 chain_data 下
    #   chain_data 顶层字段：exp, exp_month, n, ss, es, ae, sh, ua, pf, s, spc, x, fwd
    #   其中 "s" 是行权价字典（key=行权价字符串，value={c:CALL, p:PUT}）
    chains = i_ctx.get("c") or {}
    for contract_sym, chain_data in chains.items():
        exp_date = chain_data.get("exp", "")
        exp_month = chain_data.get("exp_month", "")
        result["expiries"].append({"expiry": exp_date, "month": exp_month})

        # 行权价数据在 "s" 字段下（关键修复！）
        strikes_dict = chain_data.get("s") or {}
        for strike_str, strike_data in strikes_dict.items():
            try:
                strike = float(strike_str)
            except (TypeError, ValueError):
                continue

            call_data = strike_data.get("c") or {}
            put_data = strike_data.get("p") or {}

            result["strikes"].append({
                "strike": strike,
                "call": _parse_option_quote(call_data, "CALL"),
                "put": _parse_option_quote(put_data, "PUT"),
            })

    return result


def _parse_option_quote(q: Dict, option_class: str) -> Dict:
    """解析单只期权报价（注意 OpenVlab 的 IV 是百分数，需 /100）"""
    return {
        "option_class": option_class,
        "bid": _safe_float(q.get("b")),
        "ask": _safe_float(q.get("a")),
        "last_price": _safe_float(q.get("l")),
        "pre_close": _safe_float(q.get("p")),
        "change": _safe_float(q.get("c")),
        "open_interest": _safe_int(q.get("o")),
        "volume": _safe_int(q.get("v")),
        "theoretical": _safe_float(q.get("t")),
        "underlying_price": _safe_float(q.get("f")),
        # IV 字段：OpenVlab 返回 63.53 表示 63.53%，需 /100 转为小数
        "iv": _safe_float(q.get("iv")) / 100.0 if _safe_float(q.get("iv")) > 1 else _safe_float(q.get("iv")),
        "iv_bid": _safe_float(q.get("iv_bid")) / 100.0 if _safe_float(q.get("iv_bid")) > 1 else _safe_float(q.get("iv_bid")),
        "iv_ask": _safe_float(q.get("iv_ask")) / 100.0 if _safe_float(q.get("iv_ask")) > 1 else _safe_float(q.get("iv_ask")),
        # 希腊字母（OpenVlab 已计算好，直接用）
        "delta": _safe_float(q.get("de")),
        "vega": _safe_float(q.get("ve")),
        "gamma": _safe_float(q.get("ga")),
        "theta": _safe_float(q.get("th")),
        "cc": q.get("cc", ""),  # 合约代码（小写）：fu2609C2800
    }


# ----------------------------------------------------------------------
# 2. IV 历史序列抓取
# ----------------------------------------------------------------------
def fetch_iv_history(symbol: str, days: int = 7, resolution: int = 1) -> List[Tuple[str, float]]:
    """抓取平值 IV 历史序列

    API: /api/history-atmvol?from={ts}&resolution={1|4}&symbol={合约}&to={ts}
      - resolution=1: 分钟级（OpenVlab 唯一支持的历史粒度）
      - resolution=4: 日线（OpenVlab 实测返回空数据，不支持）

    注意：OpenVlab 仅支持具体合约代码（如 FU2609），不支持主连（FU9999）或品种（FU）

    Args:
        symbol: 合约代码（如 FU2609）
        days: 历史天数（建议 7-14 天，分钟级数据量大）
        resolution: 固定 1（分钟级）

    Returns:
        [(datetime_str, iv_percent), ...]
        iv_percent 已 /100 转为小数（0.6353 表示 63.53%）
    """
    to_ts = int(time.time())
    from_ts = to_ts - days * 86400
    url = (f"{API_BASE}/api/history-atmvol?"
           f"from={from_ts}&resolution={resolution}&symbol={urllib.parse.quote(symbol)}&to={to_ts}")

    data = _http_get(url)
    if not data or data.get("code") != 0:
        return []

    series = ((data.get("result") or {}).get("data")) or []
    # 数据格式: [["2026-07-31 21:01:00", 63.42], ...]
    result = []
    for item in series:
        if len(item) >= 2:
            dt_str = item[0]
            iv_pct = _safe_float(item[1])
            # 转小数
            if iv_pct > 1:
                iv_pct = iv_pct / 100.0
            result.append((dt_str, iv_pct))
    return result


# ----------------------------------------------------------------------
# 3. 标的 K 线抓取（用于计算 HV 历史波动率）
# ----------------------------------------------------------------------
def fetch_underlying_kline(symbol: str, days: int = 7, resolution: int = 1) -> List[Dict]:
    """抓取标的 K 线（用于计算 HV 历史波动率）

    API: /api/history?from={ts}&resolution={1|4}&symbol={合约}&to={ts}
      - resolution=1: 分钟级（OpenVlab 实测唯一支持的粒度）
      - resolution=4: 日线（实测返回空数据）

    注意：与 IV 历史一样，仅支持具体合约代码（FU2609）

    Returns:
        [{"date": "2026-07-31", "open": ..., "high": ..., "low": ..., "close": ..., "volume": ...}, ...]
    """
    to_ts = int(time.time())
    from_ts = to_ts - days * 86400
    url = (f"{API_BASE}/api/history?"
           f"from={from_ts}&resolution={resolution}&symbol={urllib.parse.quote(symbol)}&to={to_ts}")

    data = _http_get(url)
    if not data or data.get("code") != 0:
        return []

    series = ((data.get("result") or {}).get("data")) or []
    result = []
    for item in series:
        # 格式：["2026-07-31", open, high, low, close, volume]
        if len(item) >= 6:
            result.append({
                "date": item[0],
                "open": _safe_float(item[1]),
                "high": _safe_float(item[2]),
                "low": _safe_float(item[3]),
                "close": _safe_float(item[4]),
                "volume": _safe_float(item[5]),
            })
    return result


# ----------------------------------------------------------------------
# 4. 衍生指标计算
# ----------------------------------------------------------------------
def compute_iv_percentile(iv_series: List[Tuple[str, float]]) -> Dict:
    """计算 IV 历史分位数

    Returns:
        {
          "current_iv": 0.6353,
          "iv_percentile": 85.5,  # 当前 IV 在历史序列中的分位数（0-100）
          "iv_mean": 0.5821,
          "iv_max": 0.7234,
          "iv_min": 0.4123,
          "iv_std": 0.0567,
          "sample_count": 720
        }
    """
    if not iv_series:
        return {"current_iv": 0, "iv_percentile": 0, "iv_mean": 0, "iv_max": 0, "iv_min": 0, "iv_std": 0, "sample_count": 0}

    ivs = [x[1] for x in iv_series if x[1] > 0]
    if not ivs:
        return {"current_iv": 0, "iv_percentile": 0, "iv_mean": 0, "iv_max": 0, "iv_min": 0, "iv_std": 0, "sample_count": 0}

    current_iv = ivs[-1]
    iv_mean = sum(ivs) / len(ivs)
    iv_max = max(ivs)
    iv_min = min(ivs)
    iv_std = math.sqrt(sum((x - iv_mean) ** 2 for x in ivs) / len(ivs)) if len(ivs) > 1 else 0

    # 分位数：当前 IV 在历史序列中比多少比例的样本高
    below_count = sum(1 for x in ivs if x < current_iv)
    iv_percentile = (below_count / len(ivs)) * 100

    return {
        "current_iv": current_iv,
        "iv_percentile": iv_percentile,
        "iv_mean": iv_mean,
        "iv_max": iv_max,
        "iv_min": iv_min,
        "iv_std": iv_std,
        "sample_count": len(ivs),
    }


def compute_hv(klines: List[Dict], window: int = 60) -> float:
    """计算历史波动率 HV（年化）

    使用对数收益率标准差 × sqrt(年化因子)

    OpenVlab K 线为分钟级，因此：
      - 默认 window=60（约 1 小时的收益率序列）
      - 年化因子 = 244 交易日 × 4 小时 × 60 分钟 = 58560
      - 简化为 240 * 240 = 57600（接近）

    Args:
        klines: K 线数据（按时间升序）
        window: 滚动窗口大小（分钟数，默认 60）
    """
    if len(klines) < window + 1:
        return 0.0

    # 取最近 window+1 根 K 线的收盘价
    closes = [k["close"] for k in klines[-(window + 1):] if k["close"] > 0]
    if len(closes) < window + 1:
        return 0.0

    # 对数收益率（分钟级）
    log_returns = []
    for i in range(1, len(closes)):
        if closes[i - 1] > 0:
            log_returns.append(math.log(closes[i] / closes[i - 1]))

    if len(log_returns) < 2:
        return 0.0

    mean_lr = sum(log_returns) / len(log_returns)
    variance = sum((x - mean_lr) ** 2 for x in log_returns) / (len(log_returns) - 1)
    minute_vol = math.sqrt(variance)
    # 年化：分钟波动率 × sqrt(一年总分钟数)
    # 中国期货 1 年约 244 交易日 × 240 分钟（4小时×60分钟）= 58560 分钟
    return minute_vol * math.sqrt(58560)


def compute_iv_hv_ratio(iv: float, hv: float) -> float:
    """计算 IV/HV 比率（>1 表示期权被高估，卖方机会）"""
    if hv <= 0:
        return 0.0
    return iv / hv


def compute_theta_gamma_ratio(theta: float, gamma: float) -> float:
    """Theta/Gamma 比率（卖方效率指标）

    - Theta 为负（卖方收入时间价值），Gamma 为正
    - Theta/Gamma = 时间价值衰减 / Gamma 风险
    - 比率绝对值越大，卖方效率越高（每承担 1 单位 Gamma 风险获得更多时间价值）
    """
    if gamma == 0:
        return 0.0
    return abs(theta) / gamma


def compute_vega_theta_ratio(vega: float, theta: float) -> float:
    """Vega/Theta 比率（波动率风险 / 时间价值收益）

    - Vega 为正，Theta 为负（卖方）
    - 比率越小越好（时间价值收益 > 波动率风险）
    - 比率 > 1 表示波动率风险超过时间价值收益，不适合卖方
    """
    if theta == 0:
        return 0.0
    return vega / abs(theta)


# ----------------------------------------------------------------------
# 5. Gamma 墙识别（基于 OI 分布）
# ----------------------------------------------------------------------
def identify_gamma_walls(strikes: List[Dict], underlying_price: float) -> Dict:
    """识别 Gamma 墙（基于 OI 分布的最大持仓量行权价）

    逻辑：
      - CALL Gamma 墙：上方 OI 最大的行权价（阻力位）
      - PUT  Gamma 墙：下方 OI 最大的行权价（支撑位）

    Returns:
        {
          "call_wall": 4000.0,  # 上方阻力
          "put_wall": 3200.0,   # 下方支撑
          "call_wall_oi": 5273,
          "put_wall_oi": 15644,
          "max_oi_strike": 3500.0,  # 整体最大 OI 行权价（强 Gamma 墙）
        }
    """
    if not strikes or underlying_price <= 0:
        return {"call_wall": 0, "put_wall": 0, "call_wall_oi": 0, "put_wall_oi": 0, "max_oi_strike": 0}

    call_walls = []  # (strike, oi) for strike > underlying_price
    put_walls = []   # (strike, oi) for strike < underlying_price
    all_oi = []

    for s in strikes:
        strike = s["strike"]
        call_oi = s.get("call", {}).get("open_interest", 0)
        put_oi = s.get("put", {}).get("open_interest", 0)
        total_oi = call_oi + put_oi
        all_oi.append((strike, total_oi, call_oi, put_oi))

        if strike > underlying_price and call_oi > 0:
            call_walls.append((strike, call_oi))
        if strike < underlying_price and put_oi > 0:
            put_walls.append((strike, put_oi))

    # 上方 CALL 墙（最大 OI 行权价）
    call_wall = max(call_walls, key=lambda x: x[1]) if call_walls else (0, 0)
    # 下方 PUT 墙
    put_wall = max(put_walls, key=lambda x: x[1]) if put_walls else (0, 0)
    # 整体最大 OI（强 Gamma 墙）
    max_oi = max(all_oi, key=lambda x: x[1]) if all_oi else (0, 0, 0, 0)

    return {
        "call_wall": call_wall[0],
        "call_wall_oi": call_wall[1],
        "put_wall": put_wall[0],
        "put_wall_oi": put_wall[1],
        "max_oi_strike": max_oi[0],
        "max_oi_total": max_oi[1],
    }


# ----------------------------------------------------------------------
# 6. 关键指标抓取（IV分位数、HV、Skew等，OpenVlab官方直接计算）
# ----------------------------------------------------------------------
def fetch_indicators(product: str, expiry: str) -> Dict:
    """抓取品种的关键波动率指标（OpenVlab 官方已计算好，无需自己算分位数）

    API: /api/get-indicators/{品种}/{月份}
    示例: /api/get-indicators/FU/202609

    返回字段说明：
      - atmv: 当前平值IV（百分数，如 60.81 表示 60.81%）
      - atmv_1d_pre: 昨日平值IV（百分数）
      - atmv_percentile: IV历史分位数（0-100，当前IV在历史中比多少比例的样本高）
      - skew: 波动率偏斜（虚值PUT IV - 虚值CALL IV，正值表示PUT更贵）
      - skew_percentile: 偏斜历史分位数（0-100）
      - rv22: 22日已实现波动率HV（百分数）
      - ready_fit: 是否完成波动率曲面拟合

    Returns:
        {
          "atmv": 0.6081,                # 当前平值IV（已转小数）
          "atmv_1d_pre": 0.5944,         # 昨日IV
          "atmv_percentile": 78.3,        # IV分位数（0-100）
          "skew": 1.57,                   # 波动率偏斜
          "skew_percentile": 57.42,       # 偏斜分位数
          "rv22": 0.5794,                 # 22日HV（已转小数）
          "ready_fit": True,
        }
    """
    url = f"{API_BASE}/api/get-indicators/{urllib.parse.quote(product)}/{urllib.parse.quote(expiry)}"
    data = _http_get(url)
    if not data or data.get("code") != 0:
        return {}

    payload = data.get("result") or {}
    # IV/HV 字段是百分数，转小数
    atmv = _safe_float(payload.get("atmv"))
    atmv_pre = _safe_float(payload.get("atmv_1d_pre"))
    rv22 = _safe_float(payload.get("rv22"))

    return {
        "atmv": atmv / 100.0 if atmv > 1 else atmv,
        "atmv_1d_pre": atmv_pre / 100.0 if atmv_pre > 1 else atmv_pre,
        "atmv_percentile": _safe_float(payload.get("atmv_percentile")),
        "skew": _safe_float(payload.get("skew")),
        "skew_percentile": _safe_float(payload.get("skew_percentile")),
        "rv22": rv22 / 100.0 if rv22 > 1 else rv22,
        "ready_fit": bool(payload.get("ready_fit")),
    }


# ----------------------------------------------------------------------
# 7. 综合增强函数：从 OpenVlab 补充候选期权的所有衍生指标
# ----------------------------------------------------------------------
def enrich_candidate(candidate: Dict, iv_history_days: int = 7) -> Dict:
    """为单个候选期权补充 OpenVlab 衍生指标

    在扫描器输出候选后调用，补充：
      - IV 历史分位数
      - IV/HV 比率
      - Theta/Gamma、Vega/Theta 比率
      - Gamma 墙位置
      - 精准希腊字母（OpenVlab 已计算）

    Args:
        candidate: 扫描器输出的候选 dict（必须包含 symbol, underlying, strike, option_class）
        iv_history_days: IV 历史天数（分钟级数据，建议 7-14 天）

    Returns:
        更新后的 candidate dict（新增字段：iv_percentile, iv_hv_ratio, theta_gamma_ratio, ...）
    """
    opt_symbol = candidate.get("symbol", "")
    underlying = candidate.get("underlying", "")

    # 1. 转换合约代码
    und_info = tqsdk_to_openvlab_symbol(underlying)
    if not und_info:
        log.debug(f"  代码转换失败: {underlying}")
        return candidate
    product, und_ov_symbol = und_info

    # 2. 提取到期月份
    expiry = tqsdk_to_openvlab_expiry(underlying)
    if not expiry:
        log.debug(f"  月份提取失败: {underlying}")
        return candidate

    try:
        # 3. 抓取关键指标（IV分位数、HV、Skew，OpenVlab官方直接计算）
        indicators = fetch_indicators(product, expiry)
        if indicators:
            # IV 分位数（官方计算，更准确）
            candidate["iv_percentile"] = indicators.get("atmv_percentile", 0)
            candidate["iv_mean"] = 0  # 官方不直接返回均值，用1d_pre估算
            candidate["iv_max"] = 0
            candidate["iv_min"] = 0
            candidate["iv_history_count"] = 1  # 标记为官方数据

            # 平值IV（如候选无IV，用平值IV估算）
            if candidate.get("iv", 0) == 0 and indicators.get("atmv", 0) > 0:
                candidate["iv"] = indicators["atmv"]

            # 22日 HV（官方计算，比分钟级K线自算更准确）
            hv = indicators.get("rv22", 0)
            candidate["hv"] = hv
            candidate["iv_hv_ratio"] = compute_iv_hv_ratio(candidate.get("iv", 0), hv)

            # Skew（虚值PUT IV - 虚值CALL IV）
            candidate["skew"] = indicators.get("skew", 0)
            candidate["skew_percentile"] = indicators.get("skew_percentile", 0)

            log.debug(f"  {opt_symbol} 官方指标: IV分位={candidate['iv_percentile']:.1f}%, "
                      f"HV={hv*100:.2f}%, IV/HV={candidate['iv_hv_ratio']:.2f}")
        else:
            # fallback：抓 IV 历史序列自己算分位数
            iv_series = fetch_iv_history(und_ov_symbol, days=iv_history_days, resolution=1)
            iv_stats = compute_iv_percentile(iv_series)
            candidate["iv_percentile"] = iv_stats["iv_percentile"]
            candidate["iv_mean"] = iv_stats["iv_mean"]
            candidate["iv_max"] = iv_stats["iv_max"]
            candidate["iv_min"] = iv_stats["iv_min"]
            candidate["iv_history_count"] = iv_stats["sample_count"]

            # fallback：抓 K 线自算 HV
            klines = fetch_underlying_kline(und_ov_symbol, days=iv_history_days, resolution=1)
            hv = compute_hv(klines, window=min(60, len(klines)))
            candidate["hv"] = hv
            candidate["iv_hv_ratio"] = compute_iv_hv_ratio(candidate.get("iv", 0), hv)

        # 4. 尝试抓取期权链 T 型报价（带缓存，失败不影响主流程）
        chain_data = fetch_option_chain(product, expiry)
        if chain_data:
            chain = parse_option_chain(chain_data)
            if chain["strikes"]:
                # 标的价（OpenVlab 数据为准，更实时）
                ov_und_price = chain["underlying"].get("last_price", 0) or chain["underlying"].get("pre_settlement", 0)
                if ov_und_price > 0:
                    candidate["underlying_price"] = ov_und_price

                # 匹配行权价，更新希腊字母
                target_strike = candidate.get("strike", 0)
                opt_class = candidate.get("option_class", "").upper()
                for s in chain["strikes"]:
                    if abs(s["strike"] - target_strike) < 1e-6:
                        side = "call" if opt_class == "CALL" else "put"
                        ov_quote = s.get(side, {})
                        if ov_quote:
                            # 用 OpenVlab 精准 IV / 希腊字母覆盖
                            if ov_quote["iv"] > 0:
                                candidate["iv"] = ov_quote["iv"]
                            candidate["delta"] = ov_quote["delta"]
                            candidate["gamma"] = ov_quote["gamma"]
                            candidate["theta"] = ov_quote["theta"]
                            candidate["vega"] = ov_quote["vega"]
                            if ov_quote["bid"] > 0:
                                candidate["bid_price"] = ov_quote["bid"]
                            if ov_quote["ask"] > 0:
                                candidate["ask_price"] = ov_quote["ask"]
                            if ov_quote["open_interest"] > 0:
                                candidate["open_interest"] = ov_quote["open_interest"]
                        break

                # Gamma 墙识别
                walls = identify_gamma_walls(chain["strikes"], ov_und_price)
                candidate["call_wall"] = walls["call_wall"]
                candidate["put_wall"] = walls["put_wall"]
                candidate["max_oi_strike"] = walls["max_oi_strike"]

        # 5. Theta/Gamma、Vega/Theta 比率
        candidate["theta_gamma_ratio"] = compute_theta_gamma_ratio(
            candidate.get("theta", 0), candidate.get("gamma", 0)
        )
        candidate["vega_theta_ratio"] = compute_vega_theta_ratio(
            candidate.get("vega", 0), candidate.get("theta", 0)
        )

        # 6. 卖方综合评分（0-100，越高越适合卖方）
        candidate["seller_score"] = compute_seller_score(candidate)

    except Exception as e:
        log.debug(f"  OpenVlab 增强失败 {opt_symbol}: {e}")

    return candidate


def compute_seller_score(candidate: Dict) -> float:
    """计算卖方综合评分（0-100）

    评分维度（各占权重）：
      - IV 分位数（30%）：分位数越高，权利金越贵，卖方越有利
      - IV/HV 比率（25%）：>1 表示期权被高估
      - Theta/Gamma 比率（20%）：时间价值效率
      - 胜率（15%）：虚值距离越远，胜率越高
      - 流动性（10%）：OI 越大越好

    Returns:
        0-100 分数，越高越适合卖方
    """
    score = 0.0

    # IV 分位数（30%）
    iv_pct = candidate.get("iv_percentile", 0)
    score += min(iv_pct, 100) * 0.30

    # IV/HV 比率（25%）：>1.5 满分，<1 不加分
    iv_hv = candidate.get("iv_hv_ratio", 0)
    if iv_hv > 0:
        iv_hv_score = min((iv_hv - 1.0) / 0.5, 1.0) * 100 if iv_hv > 1.0 else 0
        score += max(0, iv_hv_score) * 0.25

    # Theta/Gamma 比率（20%）：比率越大越好
    tg = candidate.get("theta_gamma_ratio", 0)
    if tg > 0:
        tg_score = min(tg / 10000, 100)  # 经验值，10000 为优秀阈值
        score += tg_score * 0.20

    # 胜率（15%）：虚值距离越远越好，但不超过 35%
    win_rate = candidate.get("win_rate", 0)
    if 0.05 <= win_rate <= 0.35:
        score += (win_rate / 0.35) * 100 * 0.15

    # 流动性（10%）：OI > 5000 满分
    oi = candidate.get("open_interest", 0)
    if oi > 0:
        oi_score = min(oi / 5000, 1.0) * 100
        score += oi_score * 0.10

    return round(score, 1)


# ----------------------------------------------------------------------
# 自检（开发调试用，不参与扫描器主流程）
# ----------------------------------------------------------------------
if __name__ == "__main__":
    log.info("=" * 60)
    log.info("OpenVlab 数据抓取模块自检")
    log.info("=" * 60)

    # 测试1：代码转换
    test_cases = [
        "SHFE.fu2609",
        "DCE.m2509",
        "CZCE.SR509",
        "GFEX.lc2509",
        "SHFE.fu2609C4000",
        "DCE.m2509-C-3000",
    ]
    log.info("\n[1] 代码转换测试：")
    for tc in test_cases:
        result = tqsdk_to_openvlab_symbol(tc)
        exp = tqsdk_to_openvlab_expiry(tc)
        log.info(f"  {tc:30s} → {result}, expiry={exp}")

    # 测试2：期权链抓取
    log.info("\n[2] 期权链抓取测试（FU 202609）：")
    chain_data = fetch_option_chain("FU", "202609")
    if chain_data:
        chain = parse_option_chain(chain_data)
        log.info(f"  标的: {chain['underlying']}")
        log.info(f"  行权价数: {len(chain['strikes'])}")
        log.info(f"  到期月: {chain['expiries']}")
        if chain["strikes"]:
            s = chain["strikes"][0]
            log.info(f"  示例 strike={s['strike']}: CALL={s['call']}")
            log.info(f"                          PUT ={s['put']}")

    # 测试2.5：关键指标（IV分位数、HV、Skew）— OpenVlab官方计算
    log.info("\n[2.5] 关键指标测试（FU 202609）：")
    indicators = fetch_indicators("FU", "202609")
    log.info(f"  指标: {indicators}")

    # 测试3：IV 历史序列（分钟级，OpenVlab 不支持日线）
    log.info("\n[3] IV 历史序列测试（FU2609，7 天分钟级）：")
    iv_series = fetch_iv_history("FU2609", days=7, resolution=1)
    log.info(f"  样本数: {len(iv_series)}")
    if iv_series:
        log.info(f"  最新: {iv_series[-1]}")
        iv_stats = compute_iv_percentile(iv_series)
        log.info(f"  分位数统计: {iv_stats}")

    # 测试4：标的 K 线 + HV（分钟级）
    log.info("\n[4] 标的 K 线 + HV 测试（FU2609，7 天分钟级）：")
    klines = fetch_underlying_kline("FU2609", days=7, resolution=1)
    log.info(f"  K 线数: {len(klines)}")
    if klines:
        log.info(f"  最新: {klines[-1]}")
        hv = compute_hv(klines, window=min(60, len(klines)))
        log.info(f"  HV(60分钟年化): {hv:.4f} ({hv*100:.2f}%)")

    # 测试5：完整 enrich_candidate 流程
    log.info("\n[5] enrich_candidate 完整流程测试：")
    test_candidate = {
        "symbol": "SHFE.fu2609P4000",
        "underlying": "SHFE.fu2609",
        "option_class": "PUT",
        "strike": 4000.0,
        "underlying_price": 3626.0,
        "bid_price": 380.0,
        "ask_price": 395.0,
        "open_interest": 5000,
        "expire_days": 18,
        "win_rate": 0.10,
        "annualized_return": 1.5,
        "iv": 0.62,
    }
    enriched = enrich_candidate(test_candidate.copy())
    log.info(f"  原始: {test_candidate}")
    log.info(f"  增强后新增字段:")
    for k in ("iv_percentile", "hv", "iv_hv_ratio", "skew", "skew_percentile",
              "theta_gamma_ratio", "vega_theta_ratio", "seller_score",
              "call_wall", "put_wall", "max_oi_strike"):
        log.info(f"    {k}: {enriched.get(k, '<missing>')}")

    log.info("\n" + "=" * 60)
    log.info("自检完成")
    log.info("=" * 60)
