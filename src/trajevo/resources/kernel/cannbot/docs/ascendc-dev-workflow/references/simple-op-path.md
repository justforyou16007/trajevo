# 分支 A：简单算子（索引 / 散射类）直写 AscendC 路径

适用于：`Index`、`IndexPut`、`Gather`、`Scatter`、`Nonzero`、`RepeatInterleave`、`EmbeddingDenseBackward`，以及 `forward()` 含 `index_put_` / `scatter_*` / `masked_scatter` / `gather_elements` / `accumulate=True` 语义的算子。

## 1. 设计阶段

- 按需阅读本地参考文档：
  - `.cannbot/skills/npu-arch/SKILL.md`（目标芯片 UB/核数与硬件参数）
  - `.cannbot/skills/ascendc-tiling-design/SKILL.md`（重点查阅多核切分、UB Tiling 与 Scatter 累加散射章节）
  - `.cannbot/skills/ascendc-api-best-practices/SKILL.md`（确认 API 数据布局、32B 对齐与限制条件）
  - `.cannbot/skills/ascendc-docs-search/SKILL.md`（不确定的 API 必须先查文档再写）
- 可按 `.cannbot/docs/ascendc-dev-workflow/references/design-template.md` 梳理数学定义、API 映射、多核/UB 切分与 Buffer 规划，记录至 `{output_dir}/docs/DESIGN.md`。

## 2. 编码与泛化要求

- 使用动态 Tiling 结构体传递所有运行期 shape、stride、轴信息、核数与尾块长度；**严禁针对公开用例硬编码固定 shape**。
- 必须原生处理：
  - 任意合法维度（1D–5D）与非 32B / 非 512B 对齐尾块（如 `DataCopyPad` + 有效长度 vs 对齐长度严格区分）；
  - 多核切分余数负载均衡；
  - 累加/散射冲突保护（按需使用原子加或分段归约）与 FP16/BF16 中间升 FP32 防溢出；
  - `model_new_ascendc.py` 严禁调用 `torch.*` / `F.*` / `torch_npu.*` 计算算子兜底，必须调用自己注册的 `torch.ops.npu.<op_name>`。

## 3. 自审与验证

- 编码完成后对照设计自查一遍边界条件、同步原语与输出 dtype 契约（必须严格与 `Model` 输出 dtype 一致，禁止偷偷升 FP32 输出）。
- 回到一级文档 Phase 3 执行三重验证（`validate_ascendc_impl.py` → `evaluate_ascendc.sh` → `verify_cannbench_precision.py`），失败时按 `references/debug-and-perf-loop.md` 迭代修复。
