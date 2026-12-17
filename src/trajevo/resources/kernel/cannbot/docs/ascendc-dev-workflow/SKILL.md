---
name: ascendc-dev-workflow
description: Ascend C 算子单会话直写开发总流程入口（已初始化工程说明、文档速查卡、一轮全检脚本、直写模板与排障调优闭环）。
---

# Ascend C 算子开发一级工作流（直写 AscendC 单主线）

本文件是算子开发的唯一总入口。**所有算子统一在预初始化的 `{output_dir}/kernel/` 骨架上直接设计与实现 Ascend C**（不经过 TileLang 中间层，不生成额外的中间设计目录或过程报告文档）。**只读取当前工作区目录内的文件，禁止翻阅 `/usr/local/Ascend` 等系统路径里的源码。**

## 1. 已初始化的 kernel 工程介绍（必读）

启动前，任务打包阶段已经为你初始化好了 `{output_dir}/` 目录与可直接编译打包的 `kernel/` 骨架，**请直接原位开发，不要重新初始化工程或重建构建脚本**。

```text
{output_dir}/
├── model.py                              # [只读] 参考模型，算子语义的唯一标准
├── *.json                                # [只读] 公开代表用例
├── model_new_ascendc.py                  # [改业务逻辑，保留顶部 loader] 按 model.py 补全 __init__/forward 并调用 torch.ops.npu.<op_symbol>
└── kernel/
    ├── CMakeLists.txt                    # [固定机制，默认不改] Release 构建，自动 GLOB 收集 op_kernel/*.cpp 与 op_host/*.cpp，自动链接 CANN 常用库
    ├── setup.py                          # [固定机制，默认不改] 扁平扩展名 <op_symbol>_ext 的自包含打包脚本
    ├── utils/torch_kernel_helper.h       # [固定机制，禁止修改] 提供 EXEC_KERNEL_CMD(kernel_fn, blockDim, 左值...) 宏
    ├── ops.h                             # [按需修改] namespace ascend_kernel 下的 host 函数声明
    ├── register.cpp                      # [按需修改] TORCH_LIBRARY_FRAGMENT(npu, m) 与 TORCH_LIBRARY_IMPL 注册（不加 PYBIND11_MODULE）
    ├── op_host/<op_symbol>.cpp           # [重点改写] 参数校验、输出分配、动态 Tiling/workspace、核数选择与启动 kernel
    └── op_kernel/<op_symbol>_kernel.cpp  # [重点改写] 设备侧 AscendC 实现（可按 dtype/阶段在 op_kernel/ 下新增 .cpp/.h，CMake 会自动编译）
```

4 条工程硬约束：
1. **符号合法化**：数字开头的算子名（如 `10_Relu`）骨架已规范为 `op_10_Relu`，调用 `torch.ops.npu.op_10_Relu(...)`。
2. **签名四处同步**：若需增减参数、改返回 tuple 或拆多入口，必须同步更新 `model_new_ascendc.py`、`register.cpp`、`ops.h` 和 `op_host/*.cpp`。
3. **占位代码不是本题语义**：骨架里默认是单路恒等拷贝，请按 `model.py` 完整改写：
   - **区分 dtype**：绝不能用 `dtypeSize == 2` 把 `float16` 与 `bfloat16` 混在一起，应显式传递 `dtypeCode`（如 `0=fp16, 1=bf16, 2=fp32, 3=int32, ...`）；
   - **非对齐尾块**：用 `DataCopyPad` 读写 GM↔UB，并区分“有效元素数”和“32B 对齐后的向量计算长度”，防止越界覆盖相邻核数据；
   - **Cube / CV 融合算子**：直接在 `op_host` 中用 `GetCoreNumAic()` / `GetCoreNum()`、按需分配 workspace 和 Tiling NPU 张量，在 `op_kernel` 中按需设 `KERNEL_TASK_TYPE_DEFAULT(KERNEL_TYPE_MIX_AIC_1_2)` 或调用 `lib/matmul_intf.h`；
   - **`EXEC_KERNEL_CMD` 左值要求**：除 `kernel_name`、`blockDim` 外，所有参数必须是具名左值变量（`double` 先转 `float` 局部变量，`bool` 先转 `int64_t` 局部变量）。
4. **不要在 `op_host` 退化**：严禁在 `op_host` 里调 `at::relu` / `aclnnXxx` 或在 `model_new_ascendc.py` 里调 `torch.*` / `F.*` / `torch_npu.*` 替代 AscendC kernel 计算。

## 2. 文档速查卡（按需 Read，不要盲读整目录）

遇到具体问题再打开对应文件，**下面列出的都是本工作区真实存在的路径**（不要去寻找工作区外不存在的 `asc-devkit/`、`archive_tasks/` 或 `.claude/skills/`）：

| 需求场景 | 先读这份文件 | 说明 |
|---|---|---|
| **简单/常规算子快速直写**（Elementwise / 激活 / 广播 / Reduce / Norm / 索引散射） | `.cannbot/docs/ascendc-dev-workflow/references/simple-op-path.md` | **含可直接套用的 op_host + op_kernel 完整代码模板**、API 速查表、UB `bufferCoefficient` 与 DataCopyPad 尾块写法 |
| **硬件参数（核数 / UB 大小 / SoC 能力）** | `.cannbot/skills/npu-arch/SKILL.md` | 核对目标架构（A2 / A3 / A5）的 AIV/AIC 核数与 UB 上限 |
| **Tiling 切分策略**（广播 / 归约 / MatMul / FlashAttention / 转换） | `.cannbot/skills/ascendc-tiling-design/SKILL.md` | 按算子类别查对应 `references/`（逐元素、归约、矩阵乘、Attention 等） |
| **AscendC API 签名与限制**（算术 / 搬运 / 归约 / 矩阵 / 排序 / 同步） | `.cannbot/skills/ascendc-api-best-practices/SKILL.md` | 查具体 API 的 `references/api-*.md`（不要凭记忆猜参数） |
| **不确定某个 API 是否存在或签名** | `.cannbot/skills/ascendc-docs-search/SKILL.md` | 查本地 `references/api-index.md` 与 `compatibility.md` |
| **编译报错 / 运行崩溃 / ACL 错误码 / 死锁** | `.cannbot/skills/ascendc-crash-debug/SKILL.md` | 结合 `references/debug-and-perf-loop.md` 排障 |
| **精度不匹配 / MERE 或 MARE 超标 / NaN 或 Inf** | `.cannbot/skills/ascendc-precision-debug/SKILL.md` | 深度取证再看 `.cannbot/skills/tilelang2ascend-precision-tuning/SKILL.md` |
| **性能测速与瓶颈优化** | `.cannbot/docs/ascendc-dev-workflow/references/debug-and-perf-loop.md` | 测速脚本在 `.cannbot/skills/ops-profiling/scripts/msprof_profile_run.sh`；深度优化按需看 `.cannbot/skills/ascendc-perf-optimize/SKILL.md` |

## 3. 端到端四步主流程（严控轮数，不要空转）

1. **Step 1：读题 + 核对骨架（1–3 轮）**
   - 读 `{output_dir}/model.py` 与同目录公开 `.json`（严禁修改），确认所有输入输出张量、dtype 组合、属性参数、特殊值语义。
   - 检查 `$SOC_VERSION` 与预置的 `{output_dir}/model_new_ascendc.py`、`kernel/register.cpp`、`kernel/ops.h`、`kernel/op_host/`、`kernel/op_kernel/`。

2. **Step 2：设计并直写 AscendC 实现（2–5 轮）**
   - 常规/单原语/索引/归约/Norm 算子：直接读 `references/simple-op-path.md`（内含完整可改写模板与 API 速查表），一次性把 `op_host`、`op_kernel`、`ops.h`、`register.cpp`、`model_new_ascendc.py` 写齐。
   - 复杂融合 / Cube / Attention / Sort 算子：按上方速查卡只读对应类别的 `ascendc-tiling-design` / `ascendc-api-best-practices` 章节后直接编码。
   - 不要求写额外设计文档；若结构复杂需要在脑中理清 UB 字节预算，直接列清楚即可动手写代码。

3. **Step 3：一轮全检 + 有限预算修复（编译/崩溃 ≤ 5 轮，精度 ≤ 8 轮）**
   - 每次修改源码后，**只跑这一条合并脚本**，单轮内一次性完成 **AST 防退化检查 → 增量编译（仅重编改动文件）→ CANN Bench 严格精度验证**：
     ```bash
     bash eval/verify_local.sh {output_dir}
     ```
     - 若是 `non_compute`（Cast/Memcpy/搬运）算子，加 `--non-compute`；
     - 调试阶段默认增量编译且自动打包安装；想再快一步可加 `--skip-wheel`（`model_new_ascendc.py` 优先直载 `kernel/build/*.so`）；
     - 任一步失败即立刻报错退出，按 `references/debug-and-perf-loop.md` 查对应排障文档做针对性修复，**每次改动源码后再重跑，禁止未改代码重复运行**。

4. **Step 4：测速、限轮优化与最终洁净交付（优化 ≤ 4 轮）**
   - 精度通过后，按 `references/debug-and-perf-loop.md` 跑一次快速测速生成 `{output_dir}/performance.json`。
   - 若任务配置了加速比门禁（具体阈值以任务指令为准；若阈值为 0 则无需调优）且当前未达标，针对真实瓶颈做 **最多 4 轮**有依据的通用优化（连续 2 轮无明显提升立即停止，保留历史最快且精度通过的版本）。
   - **收尾洁净复验（1 轮）**：提交前用 `--clean --two-trial` 跑一次完整从零重编译 + 扰动防缓存验证：
     ```bash
     bash eval/verify_local.sh {output_dir} --clean --two-trial
     ```
     （`non_compute` 算子附加 `--non-compute`）。
   - 将已验证通过的纯源码同步复制到工作区根目录：
     - `{output_dir}/model_new_ascendc.py` → `./model_new_ascendc.py`
     - `{output_dir}/kernel/` → `./kernel/`
