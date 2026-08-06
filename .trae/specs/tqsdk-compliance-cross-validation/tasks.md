# Tasks

- [x] Task 1: 修复导入规范，删除冗余 `TqSim`
  - [x] SubTask 1.1: 修改 `from tqsdk import TqApi, TqAuth, TqSim` 为 `from tqsdk import TqApi, TqAuth`
  - [x] SubTask 1.2: 验证全文无 `TqSim` 引用

- [x] Task 2: 新增 `safe_str` 函数处理字符串 nan
  - [x] SubTask 2.1: 在 `safe_int` 后添加 `safe_str(value, default="")` 函数
  - [x] SubTask 2.2: 处理 `option_class = getattr(opt_q, "option_class", "")` 为 `safe_str(getattr(opt_q, "option_class", ""))`

- [x] Task 3: 修复 `volume_multiple` 的 nan 陷阱
  - [x] SubTask 3.1: 修改 `volume_multiple = float(getattr(opt_q, "volume_multiple", 1) or 1)` 为 `volume_multiple = safe_float(getattr(opt_q, "volume_multiple", None), 1.0)`
  - [x] SubTask 3.2: 验证 nan 时返回默认 1.0

- [x] Task 4: 修复 `compute_iv_greeks` 中 IV 序列的 nan 处理
  - [x] SubTask 4.1: 在 `OPTION_GREEKS(klines, opt_quote, RISK_FREE_RATE, impv["impv"])` 调用前，用 `safe_float` 过滤 `impv["impv"]` 序列的 nan
  - [x] SubTask 4.2: 在 `float(impv["impv"].iloc[-1])` 返回前用 `safe_float` 包装

- [x] Task 5: 补充代码头部部署指引注释
  - [x] SubTask 5.1: 在 docstring 中添加「依赖」「.env 配置」「运行命令」「事件循环豁免」四个章节
  - [x] SubTask 5.2: 在 `main()` 中添加事件循环结构豁免说明注释

- [x] Task 6: 运行扫描器验证修复无回归
  - [x] SubTask 6.1: 执行 `python short_option_scanner.py`
  - [x] SubTask 6.2: 确认扫描结果与之前一致（TOP 10 候选仍能输出）

# Task Dependencies
- Task 2 须先于 Task 3（`safe_str` 函数定义后才能用于其他字段）
- Task 4 独立，可并行
- Task 5 独立，可并行
- Task 6 依赖 Task 1-5 全部完成
