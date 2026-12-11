# 分支 B：复杂算子（TileLang 设计表达 → AscendC 泛化转译）路径

适用于：Elementwise / 激活函数 / 双输入逐元素（ReLU、Sigmoid、SiLU、GELU、SwiGLU、Add 等）、Norm（RMSNorm/LayerNorm）、MatMul 变体、Convolution、Attention、Sort/TopK、Pooling 与多输入融合算子。

## 1. TileLang 设计与验证（按需查阅文档）

- 阅读主流程文档：`.cannbot/skills/tilelang2ascend-tilelang-designer/SKILL.md`
- 按步骤需要再分别查阅对应的三级参考文档（避免一次性盲读全部）：
  - Block 级设计：`.cannbot/skills/tilelang-op-design/SKILL.md`
  - Tile 级编码：`.cannbot/skills/tilelang-op-develop/SKILL.md`
  - API 与编程模型（不确定语法时查阅）：
    - `.cannbot/skills/tilelang-api-best-practices/SKILL.md`
    - `.cannbot/skills/tilelang-programming-model-guide/SKILL.md`
  - TileLang 性能优化与反模式：
    - `.cannbot/skills/tilelang-perf-optimization/SKILL.md`
    - `.cannbot/skills/tilelang-performance-best-practices/SKILL.md`
- 产出 `{output_dir}/design/block_level/<op>.py`、`{output_dir}/design/tile_level/<op>.py` 与 `{output_dir}/model_new_tilelang.py`，并运行：
  1. 退化检测：`python3 .cannbot/skills/tilelang2ascend-tilelang-designer/scripts/validate_tilelang_impl.py {output_dir}/model_new_tilelang.py`
  2. 功能验证：`bash .cannbot/skills/tilelang2ascend-tilelang-designer/scripts/evaluate_tilelang.sh {output_dir}`
- 仅当对照实验证明属 TileLang 编译器底层不支持或当前镜像未安装 TileLang 时，才可跳过 TileLang 验证，直接进入第 2 步转译/实现 AscendC。

## 2. 转译与动态泛化为标准 AscendC 工程

根据第 1 步的结果选择对应二级文档：

- **若本轮 TileLang 验证 PASS 且可拿到生成的 AscendC 源码**：
  - 阅读 `.cannbot/docs/ascendc-dev-workflow/references/kernel-generalization.md`，将单 shape 生成源码做运行期参数化并落成 `{output_dir}/kernel/` 标准工程。
- **其余情况（TileLang 不可用、未产出可用生成源码或需从设计直写 AscendC）**：
  - 阅读 `.cannbot/skills/tilelang2ascend-translator/SKILL.md`，结合 `.cannbot/skills/ascendc-tiling-design/SKILL.md` 与 `.cannbot/skills/ascendc-api-best-practices/SKILL.md` 完成转译与工程落地。

## 3. 泛化与交付约束

- 核心计算必须融合成单个 AscendC 自定义算子；严禁使用标量逐元素循环，必须向量化/块级处理。
- Tiling 必须动态推导多核切分、UB 切块与 32B/512B 非对齐尾块，原生兼容隐藏私有集（质数/奇数形状、极端值域与 `±Inf`/`NaN`）。
- 完成后回到一级文档 Phase 3 执行三重验证（`validate_ascendc_impl.py` → `evaluate_ascendc.sh` → `verify_cannbench_precision.py`）。
