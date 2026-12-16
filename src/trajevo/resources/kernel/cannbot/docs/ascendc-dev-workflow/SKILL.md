---
name: ascendc-dev-workflow
description: Ascend C 算子单会话开发总流程入口（已初始化工程说明、阶段路由、简单/复杂分支选择、精度验证与性能调优文档导航）。
---

# Ascend C 算子开发一级工作流

本文件是算子开发的唯一总入口。请严格按阶段推进，进入对应分支或遇到具体问题时，再通过 `Read` 按需读取对应的二级文档与 `.cannbot/skills/` 中的参考手册。**只读取当前工作区目录内的文件，不要去翻阅 `/usr/local/Ascend` 等系统路径里的 CANN 源码。**

## 已初始化的 kernel 工程介绍（必读）

启动前，任务打包阶段已经为你初始化好了 `{output_dir}/` 目录与可直接编译打包的 `kernel/` 骨架，**请直接原位开发，不要重新初始化工程或照搬外部模板重建**。

### 目录清单与修改边界

```text
{output_dir}/
├── model.py                         # [只读] 参考模型，算子语义的唯一标准
├── *.json                           # [只读] 公开代表用例
├── model_new_ascendc.py             # [改业务逻辑，保留加载器] 顶部双路径 load_library 逻辑原样保留；按 model.py 补全 __init__/forward 与调用
└── kernel/
    ├── CMakeLists.txt               # [固定机制，默认不改] Release 构建，自动收集 op_kernel/*.cpp 与 op_host/*.cpp，自动识别 catlass/include 与常用 CANN 库
    ├── setup.py                     # [固定机制，默认不改] 扁平扩展名 <op_symbol>_ext 的自包含打包脚本
    ├── utils/torch_kernel_helper.h  # [固定机制，禁止修改] 提供 EXEC_KERNEL_CMD(kernel_fn, blockDim, 左值...) 宏
    ├── ops.h                        # [按需修改] namespace ascend_kernel 下的 host 函数声明
    ├── register.cpp                 # [按需修改] TORCH_LIBRARY_FRAGMENT(npu, m) 与 TORCH_LIBRARY_IMPL 注册（不加 PYBIND11_MODULE）
    ├── op_host/<op_symbol>.cpp      # [重点改写] 校验、输出分配、动态 Tiling/workspace 计算、核数选择与启动 kernel
    └── op_kernel/<op_symbol>_kernel.cpp  # [重点改写] 设备侧 AscendC 实现（可按 dtype/阶段在 op_kernel/ 下新增 .cpp/.h，CMake 会自动编译）
```

### 使用这套预置工程时的 4 条关键提醒

1. **命名合法化**：如果任务目录名以数字开头（例如 `10_Relu`），骨架会自动把符号名规范为 `op_10_Relu`（避免 C++ 标识符和 Python 模块名语法报错），调用时使用对应的 `torch.ops.npu.<op_symbol>` 即可。
2. **签名四处同步**：骨架已根据 `model.py` 自动镜像了一版初始参数与返回值签名；若实际实现需要新增标量参数、多返回值或按 dtype 拆分多个入口，请同步修改 `model_new_ascendc.py`、`register.cpp`、`ops.h` 和 `op_host/*.cpp` 四处。
3. **占位代码不是本题语义**：预置的 `op_host` / `op_kernel` 里默认是单路 `DataCopy` 恒等拷贝与最简 elementwise 切分，仅用于打通编译和注册链路。它**不限制**你写哪种算子：
   - **纯向量 / 逐元素 / 归约 / 散射索引**：改用实际所需的 `DataCopyPad`、原子加、动态 Tiling 与全 dtype 分支（注意 `dtypeSize==2` 不能混同 FP16 与 BF16）；
   - **Cube 矩阵乘 / CV 融合（如 MatMul、Conv、FlashAttention）**：直接在 `op_host` 里改为 `GetCoreNumAic()` / `GetCoreNum()`、按需分配 workspace 与 Tiling NPU 张量，在 `op_kernel` 中使用 `KERNEL_TASK_TYPE_DEFAULT(KERNEL_TYPE_MIX_AIC_1_2)` 或 `lib/matmul_intf.h`（CMake 已自动链接 `tiling_api` / `platform` 等库），也可以把不同 dtype 的入口拆成多个 `op_kernel/*.cpp`，`CMakeLists.txt` 会自动发现并编进静态库；
   - **使用 `EXEC_KERNEL_CMD` 时**：除 `kernel_name` 和 `blockDim` 外，所有参数必须是具名左值变量（`double` 先转 `float` 局部变量，`bool` 先转 `int64_t` 局部变量）。
4. **不要重写构建与加载机制**：除非确需添加特殊的编译宏定义，否则不要改写 `CMakeLists.txt`、`setup.py`、`utils/torch_kernel_helper.h` 或 `model_new_ascendc.py` 顶部的 `_load_ascendc_library()`。

## 总览（单主会话端到端，不使用子代理）

1. **Phase 0：环境与算子分析**
   - 确认当前芯片 `SOC_VERSION` 与 NPU 环境（优先读取环境变量 `$SOC_VERSION`，按需阅读 `.cannbot/skills/npu-arch/SKILL.md`）。
   - 通读 `{output_dir}/model.py` 与同目录公开代表用例 JSON，明确输入/输出张量、dtype、属性契约与边界条件（严禁修改原文件）。
   - 判定分支路由：
     - **简单算子（单原语 / 索引 / 散射类）**：`Index`、`IndexPut`、`Gather`、`Scatter`、`Nonzero`、`RepeatInterleave`、`EmbeddingDenseBackward`，或 `forward()` 含 `index_put_` / `scatter_*` / `masked_scatter` / `gather_elements` / `accumulate=True`，或单一主导计算原语 → 走 **分支 A（直写 AscendC）**，阅读 `references/simple-op-path.md`。
     - **复杂算子（多阶段融合 / 复杂 Cube+Vector 流水等）** → 走 **分支 B（TileLang 设计表达 → AscendC 泛化转译）**，阅读 `references/tilelang-path.md`。

2. **Phase 1：核对预置工程骨架**
   - 检查 `{output_dir}/` 下预生成的 `model_new_ascendc.py`、`kernel/register.cpp`、`kernel/ops.h`、`kernel/op_host/` 与 `kernel/op_kernel/`，对照 `model.py` 核对输入参数、可选位、默认值与输出个数。
   - 不要运行外部工程初始化脚本，也不要重建 `CMakeLists.txt` / `setup.py`。

3. **Phase 2：按所选分支完成设计与实现**
   - 走分支 A → 严格按 `references/simple-op-path.md` 在预置 `kernel/` 骨架上补全设计与实现。
   - 走分支 B → 严格按 `references/tilelang-path.md` 完成设计表达并落回预置 `kernel/` 骨架。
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
     2. **编译安装与功能初验**（注意显式传 `ASCEND_RT_VISIBLE_DEVICES=0` 与本机 `ASCENDC_SOC_VERSION=$SOC_VERSION`）：
        ```bash
        ASCEND_RT_VISIBLE_DEVICES=0 ASCENDC_SOC_VERSION="${SOC_VERSION:-Ascend910B2}" \
          bash .cannbot/skills/tilelang2ascend-translator/scripts/evaluate_ascendc.sh {output_dir}
        ```
     3. **CANN Bench 严格精度终验（必过）**：
        ```bash
        ASCEND_RT_VISIBLE_DEVICES=0 python3 eval/verify_cannbench_precision.py {output_dir}
        ```
        （若任务为 `non_compute` 搬运/类型转换算子，附加 `--non-compute`。）
   - 出现编译/运行崩溃（A 类）或精度超标（D 类）时，阅读 `references/debug-and-perf-loop.md` 并按对应排障文档定位修复，直至三项全部 PASS。

5. **Phase 4：性能评测、调优与最终交付**
   - 按 `references/debug-and-perf-loop.md` 的性能章节执行 `msprof --quick` 测速并产出 `{output_dir}/performance.json`，对比 `torch.compile` 达标目标加速比（必要时按性能调优手册迭代优化并复验三重精度门禁）。
   - 确认 `{output_dir}/model_new_ascendc.py`、`{output_dir}/kernel/`、`{output_dir}/performance.json` 完整存在后，将纯源码同步复制到工作区根目录：
     - `{output_dir}/model_new_ascendc.py` → `./model_new_ascendc.py`
     - `{output_dir}/kernel/`（独立验证器会丢弃 `build/`/`dist/`/`*.so`/`*.whl` 从零重编译） → `./kernel/`
