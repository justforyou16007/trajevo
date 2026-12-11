---
name: ascendc-dev-workflow
description: Ascend C 算子单会话开发总流程入口（阶段路由、简单/复杂分支选择、精度验证与性能调优文档导航）。
---

# Ascend C 算子开发一级工作流

本文件是算子开发的唯一总入口。请严格按阶段推进，进入对应分支或遇到具体问题时，再通过 `Read` 按需读取对应的二级文档与 `.cannbot/skills/` 中的参考手册。

## 总览（单主会话端到端，不使用子代理）

1. **Phase 0：环境与算子分析**
   - 探测目标芯片 `SOC_VERSION` 与 CANN/NPU 环境（按需阅读 `.cannbot/skills/ascendc-env-check/SKILL.md`、`.cannbot/skills/npu-arch/SKILL.md`）。
   - 通读 `model.py` 与同目录公开代表用例 JSON，明确输入/输出张量、dtype、属性契约与边界条件（严禁修改原文件）。
   - 判定分支路由：
     - **简单算子（索引/散射类）**：`Index`、`IndexPut`、`Gather`、`Scatter`、`Nonzero`、`RepeatInterleave`、`EmbeddingDenseBackward`，或 `forward()` 含 `index_put_` / `scatter_*` / `masked_scatter` / `gather_elements` / `accumulate=True` → 走 **分支 A（直写 AscendC）**，阅读 `references/simple-op-path.md`。
     - **其余计算算子（Elementwise / 激活 / Norm / MatMul / Conv / Attention / Sort / Pooling / 融合算子等）** → 走 **分支 B（TileLang 设计表达 → AscendC 泛化转译）**，阅读 `references/tilelang-path.md`。

2. **Phase 1：工程初始化**
   - 创建 `{output_dir}/`，复制工作区根目录的 `model.py` 与全部公开用例 `.json` 到 `{output_dir}/`（不删改用例，不重编测试集）。
   - 按 `.cannbot/skills/tilelang2ascend-operator-project-init/SKILL.md` 初始化 `{output_dir}/kernel/` 标准工程骨架与 `torch.ops.npu.<op_name>` 注册调用链。

3. **Phase 2：按所选分支完成设计与实现**
   - 走分支 A → 严格按 `references/simple-op-path.md` 执行。
   - 走分支 B → 严格按 `references/tilelang-path.md` 执行。
   - 涉及 Tiling 策略、AscendC API 签名或官方文档查询时，按需阅读：
     - `.cannbot/skills/ascendc-tiling-design/SKILL.md`
     - `.cannbot/skills/ascendc-api-best-practices/SKILL.md`
     - `.cannbot/skills/ascendc-docs-search/SKILL.md`

4. **Phase 3：三重验证与错误修复闭环**
   - 必须依次全部通过以下三项本地检查（详细排障步骤见 `references/debug-and-perf-loop.md`）：
     1. **AST 防退化静态检查**：
        ```bash
        python3 eval/validate_ascendc_impl.py {output_dir}/model_new_ascendc.py
        ```
     2. **编译安装与功能初验**：
        ```bash
        bash .cannbot/skills/tilelang2ascend-translator/scripts/evaluate_ascendc.sh {output_dir}
        ```
     3. **CANN Bench 严格精度终验（必过）**：
        ```bash
        python3 eval/verify_cannbench_precision.py {output_dir}
        ```
        （若任务为 `non_compute` 搬运/类型转换算子，附加 `--non-compute`。）
   - 出现编译/运行崩溃（A 类）或精度超标（D 类）时，阅读 `references/debug-and-perf-loop.md` 并按对应排障文档定位修复，直至三项全部 PASS。

5. **Phase 4：性能评测、调优与最终交付**
   - 按 `references/debug-and-perf-loop.md` 的性能章节执行 `msprof --quick` 测速并产出 `{output_dir}/performance.json`，对比 `torch.compile` 达标目标加速比（必要时按性能调优手册迭代优化并复验三重精度门禁）。
   - 确认 `{output_dir}/model_new_ascendc.py`、`{output_dir}/kernel/`、`{output_dir}/performance.json` 完整存在后，将源码同步复制到工作区根目录：
     - `{output_dir}/model_new_ascendc.py` → `./model_new_ascendc.py`
     - `{output_dir}/kernel/`（源码，独立验证器会丢弃 `build/`/`dist/`/`*.so`/`*.whl` 从零重编译） → `./kernel/`
