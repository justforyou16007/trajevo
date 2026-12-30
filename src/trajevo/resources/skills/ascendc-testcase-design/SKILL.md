---
name: ascendc-testcase-design
description: "昇腾算子测试用例设计与自测验收技能（融合 tilelang-op-test-design 覆盖矩阵门禁与 CANN Bench 黑白盒及严格精度标准）。用于出题环境构造隐藏评测集，以及算子生成环境在 Phase 2（黑盒自测设计）与 Phase 6（白盒分支补充与严格精度验收）自行设计并验证测试用例。"
---

# 昇腾算子测试用例设计与严格验收（CANN Bench + Coverage Matrix）

本技能统一 **出题环境（隐藏评测集构造）** 与 **算子生成环境（Agent 自测设计与验收）** 的测试用例方法论，直接复用 `cannbot-skills/ops/tilelang-op-test-design` 的覆盖矩阵检查器、`cannbot` 的 CANN Bench 黑盒/白盒/精度规范、以及 `ascendc-st-design` 的关联输入与空张量规范。

---

## 一、核心原则（出题与生成环境完全同构）

1. **零外部用例依赖与严禁硬编码**：在算子生成环境中不提供任何预置 `.json` 测试集；Agent 必须从 `Model.__init__` / `Model.forward` 的通用数学语义与输入域契约出发自行设计测试集，**严禁修改 `Model` 类代码**。
2. **先黑盒覆盖、后白盒补盲**：
   - **黑盒阶段（生成环境 Phase 2 / 出题环境隐藏集构造）**：在未写任何 kernel 代码前，基于算子类别、输入域契约、512B 非对齐质数尾块规则和 CANN Bench 7 类数值分布构造基础与扩展测试集。
   - **白盒阶段（生成环境 Phase 6）**：在 `op_host`（Tiling）和 `op_kernel` 代码落盘后，对照真实源码中的 `tilingKey`、多核余数核（`formerNum` / `tailNum`）、UB 多次循环 vs 单次装入、32B 对齐/非对齐 `DataCopyPad` 分支补齐边界用例。
3. **两级精度门禁对齐**：
   - 开发迭代中 `evaluate_tilelang.sh` / `evaluate_ascendc.sh` 负责本地验证；`evaluate_ascendc.sh` 通过 `verify_cannbench_precision.py` 调用 verifier 同一份 `measure.py`、`cases.py`、`compare.py`，除公开集范围外行为与最终判分一致。
   - 最终自测验收（以及独立判分器）执行 **cann-bench 对齐精度标准**（`scripts/verify_cannbench_precision.py` 委托 `measure.py`）：参考模型在 native dtype 下运行，浮点整体满足 `MERE < τ` **且** `MARE < 10τ`，失败后按 normal/small/cancel 区域兜底；NaN 位置一致、单侧 Inf 饱和到 dtype 最大有限值、双边 Inf 符号一致；整型/布尔精确相等；同一套值域注入、trial-2 防缓存、设备/证据检查、编排/编译与加速比闸，且至少存在 1 个非空有效证据用例。

---

## 二、参考规范与脚本清单

按需读取当前技能目录下的参考资料，并使用内置脚本完成自动扩展、覆盖门禁检查和严格精度自检：

| 模块 | 路径 | 用途 |
|------|------|------|
| 覆盖维度契约 | [references/coverage-matrix.md](references/coverage-matrix.md) | `D-DTYPE-*`、`D-SHAPE-ALIGNED/TAIL-1/TAIL-MID/PRIME/RANK/EDGE`、`D-VALRANGE-*`、`D-SPECIAL-*` 强制维度与豁免规则 |
| 算子类别判定 | [references/operator-category.md](references/operator-category.md) | 纯 Cube / 纯 Vector / CV 融合算子分类及测试重点 |
| CANN Bench 黑盒设计 | [references/cannbench-blackbox.md](references/cannbench-blackbox.md) | 接口、rank、广播、归约轴、M/N/K 尾块、空张量与 0 维标量区分 |
| CANN Bench 白盒设计 | [references/cannbench-whitebox.md](references/cannbench-whitebox.md) | 从 `op_host` tiling 与 `op_kernel` 尾核/尾块/对齐/buffer 分支反推用例 |
| CANN Bench 精度口径 | [references/cannbench-precision.md](references/cannbench-precision.md) | MERE (`mean < τ`) 与 MARE (`max < 10τ`) 双门限及非有限值规则 |
| 关联输入与归约稳定性 | [references/correlated-inputs.md](references/correlated-inputs.md) | 间接寻址索引边界、归一化/正定约束、大归约累加抵消场景 |
| 空张量派生指南 | [references/empty-tensor-guide.md](references/empty-tensor-guide.md) | 从合法正常用例派生空轴（`shape` 含 `0`），不与 dtype 笛卡尔积膨胀 |
| 覆盖矩阵 AST 检查器 | `scripts/coverage_check.py` | 校验测试清单的 `COVERAGE_CATEGORY`、`COVERAGE_MANIFEST` / `tags` 与 `COVERAGE_NA` 是否满足强制维度（退出码 0 为通过） |
| CANN Bench 用例扩展器 | `scripts/expand_cannbench_cases.py` | 将基础 JSONL 用例自动补充质数非对齐尾块（≥50% 512B 非对齐）与 7 类值域分布，并可输出标准 `get_input_groups()` 加载代码 |
| CANN Bench 精度自检 | `scripts/verify_cannbench_precision.py` | 委托 verifier 同一份 `measure.py`/`cases.py`/`compare.py`，在 NPU 上逐 case 隔离运行 `Model` 与 `ModelNew`，执行值域注入、cann-bench MERE/MARE + normal/small/cancel 兜底、trial-2 防缓存与加速比闸（或 `--non-compute` 逐位一致） |

---

## 三、标准执行流程

### 阶段 A：黑盒测试设计（算子生成 Phase 2 / 出题隐藏集准备）

1. **分析算子契约与分类**：
   - 阅读 `model.py` 中 `Model.__init__` 和 `Model.forward`，结合题面 `Input Domain` 明确：支持的全部 `dtype`（浮点 `FP16/BF16/FP32`、整数 `INT8/UINT8/INT32/INT64`、布尔、混合类型输入组合以及量化算子的逐张量/逐通道粒度）、支持的张量阶数（**1D～5D**）、跨张量形状约束（广播、矩阵 `K` 轴相等、索引张量值域 `[0, V)`、权重参数形状等）以及离散属性参数（`dim` 正负轴、`keepdim`、`eps`、`transpose` 等）。
   - 对照 [references/operator-category.md](references/operator-category.md) 确定类别（`Activation` / `Reduction` / `Softmax` / `Normalization` / `GEMM` / `Fusion` / `Quant` / `PureInteger` / `Vector`）。
2. **编写基础种子用例（`base_cases.jsonl`）**：
   - 每行一个 JSON 对象：`{"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [16, 256]}, ...], "init_inputs": [...]}`。
   - 覆盖所有支持的 `dtype`（含混合类型组合与量化粒度）、所有支持的 `rank`（**1D～5D**）、关键非默认属性取值、退化形状（如 `1×N`、`N×1`、单元素；若 `Model` 支持空张量则按 [references/empty-tensor-guide.md](references/empty-tensor-guide.md) 派生 1～3 条空轴用例，注意空张量不替代非空证据）。
   - **覆盖输入规模分档（小 / 中 / 大）**：按 CANN Bench 规则，总输入元素数应覆盖小规模（`< 10^7`，暴露切分与启动开销）及至少 1 条中规模（`10^7 ～ 10^8`）或大规模（`≥ 10^8`，在显存与耗时允许范围内优先覆盖），用于验证多轮 UB 循环与 `int64` 地址偏移不溢出。
   - 对于带跨张量耦合约束的算子（如 MatMul 的 `M/N/K`、Gather/Scatter 的合法索引 `range`、Norm 的 `normalized_shape`），直接在基础用例中显式写出以下非对齐形状，确保整套用例的 **512B 非对齐占比 ≥ 50%**：
     - 尾块余数 1（如 `bM*k + 1`）
     - 尾块中间余数（如 `bM*k + bM // 2`）
     - 质数维度（如 `1009`、`1021`、`1537`、`4097`；GEMM 类须在 `M`、`N`、`K` 三轴均覆盖非对齐）
3. **执行 CANN Bench 自动扩展（1D～5D 质数尾块 + 中等规模 + 7 种值域分布 + 非对齐占比检查）**：
   ```bash
   SKILL_DIR=".claude/skills/ascendc-testcase-design"
   python3 "$SKILL_DIR/scripts/expand_cannbench_cases.py" \
       {output_dir}/base_cases.jsonl \
       -o {output_dir}/self_test_cases.jsonl \
       --strict-ratio \
       --print-loader
   ```
   - 脚本会自动统计并校核最终 **512B 非对齐占比 ≥ 50%** 以及 **小/中/大规模分布**；若耦合算子未达 50%，按告警在 `base_cases.jsonl` 补充非对齐形状后重跑。
   - 若算子数学定义要求全有限或正数输入（如 `sqrt` 仅定义在非负域，或索引寻址不支持 `NaN`），对受限输入声明 `"range": [low, high]`，或在扩展时加 `--no-special-values`。
   - 将生成的 `get_input_groups()` / `get_init_inputs()` 加载器追加到 `{output_dir}/model.py` 文件末尾（**严禁改动 `class Model` 本体**），同时写入 `COVERAGE_CATEGORY`、`COVERAGE_MANIFEST`（及必要的 `COVERAGE_NA`）。
4. **覆盖矩阵门禁与 NPU 参考预检（必过）**：
   ```bash
   # 1) 静态覆盖维度自检（退出码必须为 0）
   python3 "$SKILL_DIR/scripts/coverage_check.py" {output_dir}/model.py

   # 2) 在 NPU 上用参考 Model 预跑全部自构用例，确保零非法输入报错
   #    梯度类算子的参考 Model.forward 内部可能调用 backward()/autograd.grad()，
   #    参考模型需在 torch.enable_grad() 下运行（ModelNew 自测仍在 torch.no_grad() 下）。
   python3 -c "
   import sys, torch, torch_npu
   sys.path.insert(0, '{output_dir}')
   import model as m
   inits = m.get_init_inputs() if hasattr(m, 'get_init_inputs') else []
   groups = m.get_input_groups()
   assert len(groups) > 0, 'empty input groups'
   for i, g in enumerate(groups):
       args = [x.npu() if isinstance(x, torch.Tensor) else x for x in g]
       ini = [x.npu() if isinstance(x, torch.Tensor) else x for x in inits]
       with torch.enable_grad():
           _ = m.Model(*ini).npu().eval()(*args)
   torch.npu.synchronize()
   print(f'Reference NPU sanity check passed on {len(groups)} cases')
   "
   ```

---

### 阶段 B：白盒分支补充与严格精度验收（算子生成 Phase 6）

在 Phase 4 完成 AscendC 编译与初步验证后，**不得直接结束任务**，必须基于已实现的源码做白盒补盲与 CANN Bench 严格精度终验：

1. **源码分支枚举（参照 [references/cannbench-whitebox.md](references/cannbench-whitebox.md)）**：
   审视 `{output_dir}/kernel/op_host/*.cpp` 与 `{output_dir}/kernel/op_kernel/*.cpp` 中的真实条件分支，检查当前 `self_test_cases.jsonl` 是否已实际命中：
   - **多核切分边界**：总块数 `< usedCoreNum`（部分核空闲）、总块数整除核数、总块数 `% usedCoreNum != 0`（`formerCore` 与 `tailCore` 同时存在）。
   - **UB 单核分块边界**：单核负载一次 UB 装完（单次迭代） vs 超出单次 UB 容量触发多轮流水循环（Double Buffer 切换）且最后一轮存在 `tailTileLength` 余数。
   - **32B / 512B 对齐与尾块拷贝分支**：行字节数整除 32B 走快速路径 vs 非 32B 整除走 `DataCopyPad` / 掩码截断路径。
   - **`tilingKey` / `dtype` / 广播或轴向快慢路径**：源码中每一个 `if/else` 或 `tilingKey` 分支都至少有 1 条自测用例实际触发。
2. **追加白盒用例并复核覆盖矩阵**：
   将未命中的分支反推出具体 shape/dtype/attr 追加进 `{output_dir}/self_test_cases.jsonl`，更新 `COVERAGE_MANIFEST` 并重跑 `coverage_check.py`。
3. **执行三重终验门禁（全部退出码为 0 方可进入收尾）**：
   ```bash
   SKILL_DIR=".claude/skills/ascendc-testcase-design"

   # Gate 1: AST 退化检测（严禁任何 torch 计算兜底）
   python3 eval/validate_ascendc_impl.py {output_dir}/model_new_ascendc.py

   # Gate 2: 全量自测集重编译与运行验证（非计算类算子追加 --non-compute）
   ASCENDC_SOC_VERSION=$SOC_VERSION ASCEND_RT_VISIBLE_DEVICES=${npu} \
       bash .claude/skills/ascendc-translator/scripts/evaluate_ascendc.sh {output_dir}

   # Gate 3: CANN Bench 精度门禁（MERE/MARE + 区域兜底，真实 torch.Tensor 类型/严格 dtype/连续布局校验，两轮扰动防缓存，proved >= 1）
   python3 "$SKILL_DIR/scripts/verify_cannbench_precision.py" {output_dir} --two-trial
   ```
   - 若为纯搬运/类型重解释算子（`non_compute`），Gate 2 与 Gate 3 均追加 `--non-compute`（若算子对输入值域有严格边界约束导致 `+0.01` 越界，可去掉 `--two-trial`）。
   - 一旦白盒新增用例在 Gate 2 或 Gate 3 暴露编译崩溃（A 类）或精度超标（D 类），保留该失败用例（**严禁删改用例掩盖缺陷**），回退至 Phase 4 修复 `kernel/` 代码后重新执行本阶段验收。

---

## 四、精度判定速查表（CANN Bench 标准）

相对误差定义（仅对两侧均为有限值的元素计算）：
$$e_i = \frac{|\hat{y}_i - y_i|}{|y_i| + 10^{-7}}$$

| 输出类型 | 通过条件 |
|---------|---------|
| `float16` | 整体 $\text{MERE} < 2^{-10}$ 且 $\text{MARE} < 10\times 2^{-10}$；失败后 normal/small/cancel 兜底 |
| `bfloat16` | 整体 $\text{MERE} < 2^{-7}$ 且 $\text{MARE} < 10\times 2^{-7}$；失败后 normal/small/cancel 兜底 |
| `float32` / `float64` | 整体 $\text{MERE} < 2^{-13}$ 且 $\text{MARE} < 10\times 2^{-13}$；失败后 normal/small/cancel 兜底 |
| `hifloat32` / `float8_e4m3fn` / `float8_e5m2` | 阈值分别为 $2^{-11}$ / $2^{-3}$ / $2^{-2}$；同样走区域兜底 |
| 整数 / `bool` | 逐元素精确一致 |
| `non_compute` 算子 | 全类型二进制逐位一致（含浮点位模式/NaN payload） |
| `NaN` / `±Inf` | NaN 位置必须一致；单侧 Inf 饱和到 dtype 带符号最大有限值；双边 Inf 符号必须一致 |
| 空张量 / 全非有限张量 | 校验设备、dtype 与 shape 一致，但**不计入 `proved` 有效证据数**（必须 `proved >= 1`） |
