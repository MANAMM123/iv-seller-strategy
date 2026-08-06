# TqSdk 官方规范交叉验证 - 期权卖方扫描器 Spec

## Why
`short_option_scanner.py` 虽已能扫描出结果，但与 `tqsdk-official-standard` 技能规范的交叉验证发现多处偏差：冗余导入、变量命名不规范、未处理 `nan or 1` 陷阱、缺少部署指引。需要按规范统一修正，确保代码 100% 对齐天勤官方标准，便于教学讲解与后续实盘演进。

## What Changes
- 删除冗余导入 `TqSim`（未使用，违反"不引入无关依赖"原则）
- 修复 `volume_multiple = float(getattr(opt_q, "volume_multiple", 1) or 1)` 在 nan 时返回 nan 的陷阱（与 `S=nan` 同类问题）
- 新增 `safe_str` 函数处理 `option_class` 等字符串字段为 nan 的情况
- 按官方规范变量命名建议：行情对象用 `q_` 前缀（教学代码可读性优先，仅在新增变量采用）
- 补充部署指引：`.env` 配置说明、依赖列表
- 在主流程注释中明确声明"扫描器为工具脚本，使用线性流程而非 `while True: wait_update()` 事件循环"的豁免理由
- 在 `compute_iv_greeks` 中对 `impv["impv"]` 做 `safe_float` 处理，避免 nan 传入 `OPTION_GREEKS`

## Impact
- Affected specs: 无（首次创建规范）
- Affected code: `g:\0725\short_option_scanner.py`

## ADDED Requirements

### Requirement: TqSdk 官方规范合规性
扫描器代码 SHALL 100% 对齐 `tqsdk-official-standard` 技能规范与天勤官方文档。

#### Scenario: 导入规范合规
- **WHEN** 检查文件顶部导入
- **THEN** 仅导入实际使用的天勤官方包，无冗余 `TqSim`/`TargetPosTask`（除非实际使用）

#### Scenario: nan 值安全处理
- **WHEN** TqSdk 在非交易时间返回 nan（`volume_multiple`、`option_class`、`impv["impv"]`）
- **THEN** 代码通过 `safe_float`/`safe_int`/`safe_str` 正确转换为默认值，不出现 `nan or 1` 返回 nan 的陷阱

#### Scenario: 部署指引完整
- **WHEN** 用户首次部署扫描器
- **THEN** 文件头部注释包含：依赖列表（tqsdk, python-dotenv）、`.env` 字段说明（TQ_USER/TQ_PASS）、运行命令

#### Scenario: 事件循环结构豁免声明
- **WHEN** 审查主流程 `main()`
- **THEN** 注释中明确声明"扫描器为一次性工具脚本，使用线性流程 + 短 `wait_update(deadline=...)`，非策略事件循环"的豁免理由

## MODIFIED Requirements

### Requirement: 期权数据获取与字段处理
扫描器在获取期权字段时 SHALL 统一使用 `safe_*` 系列函数处理 nan/None，覆盖所有数值与字符串字段：
- `volume_multiple`：用 `safe_float(..., 1.0)` 处理（默认 1.0）
- `option_class`：用 `safe_str(..., "")` 处理（默认空字符串）
- `impv["impv"]`：在传入 `OPTION_GREEKS` 前用 `safe_float` 过滤 nan

### Requirement: 注释与文档
代码头部 SHALL 包含部署指引注释块，包含：
- 依赖列表
- `.env` 配置字段
- 运行命令
- 事件循环结构豁免说明
