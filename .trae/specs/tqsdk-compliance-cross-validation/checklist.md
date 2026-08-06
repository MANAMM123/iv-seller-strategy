# Checklist

- [x] 导入语句无冗余：`from tqsdk import TqApi, TqAuth`（无 `TqSim`）
- [x] `safe_str` 函数已定义且处理 nan/None
- [x] `option_class` 使用 `safe_str` 获取
- [x] `volume_multiple` 使用 `safe_float(..., 1.0)` 获取，nan 时返回 1.0
- [x] `compute_iv_greeks` 中 IV 序列 nan 已过滤
- [x] `compute_iv_greeks` 返回值用 `safe_float` 包装
- [x] 代码头部 docstring 包含「依赖」「.env 配置」「运行命令」「事件循环豁免」四章节
- [x] `main()` 中有事件循环结构豁免注释
- [x] 扫描器运行无报错
- [x] 扫描结果 TOP 10 与修复前一致（原油 sc 系列仍居前 8）
- [x] 红线校验通过：无自定义封装 TqSdk 核心 API、合约代码格式合规、`data_length=30` < 8964
