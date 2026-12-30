# AscendC 910B2 (Ascend910B2 / dav-c220 / A2) 开发速查 — 知识库

> 来源：消融实验 15 op × 3 臂成功轨迹挖掘 + CANN 文档核对。目标读者：生成 AscendC 算子的 LLM。
> 硬件：Ascend 910B2（=__GLOBAL__ __aicore__ 目标、AI Core=AICore+Vector、AIV≈48、AI CPU 昇腾910B3同族）。
> 本文按"最容易踩坑"排序。写代码前请通读；写完自查 §9 错误对照表。

## 1. 工程结构（torch-extension 式，已验证可编译）

```
kernel/
  CMakeLists.txt        # ascendc_library(kernels STATIC op_kernel/<op>.cpp) + add_library(<op>_ext SHARED op_host/<op>.cpp register.cpp)，链接 torch_npu
  setup.py              # bdist_wheel 打包 <op>_ext
  ops.h                 # namespace ascend_kernel { at::Tensor <op>(...); }  ← 函数签名声明
  register.cpp          # TORCH_LIBRARY_FRAGMENT(npu) m.def("<op>(Tensor a, ...) -> Tensor") + TORCH_LIBRARY_IMPL(npu, PrivateUse1) m.impl("<op>", TORCH_FN(ascend_kernel::<op>))
  op_host/<op>.cpp      # tiling 计算 + EXEC_KERNEL_CMD(<op>) 启动 kernel（host 侧 C++）
  op_kernel/<op>.cpp    # extern "C" __global__ __aicore__ void <op>(GM_ADDR ...) 真正的 AscendC kernel
  utils/torch_kernel_helper.h  # 静态助手（Local<->torch tensor 转换、tensor check）
  model_new_ascendc.py  # ModelNew: import <op>_ext / load .so → forward 调 torch.ops.npu.<op>
```
- 编译产物 `<op>_ext*.so` 放 `kernel/build/`，`import <op>_ext` 触发 TORCH_LIBRARY 注册。
- **坑**：官方 msopgen 初始化模板（vendor 里的 init 工程）在 910B2 上缺 cmake/ 与 config.ini，**不要**照抄；用上面结构。
- 验证 = `model.py`(torch 参考) vs `model_new_ascendc.py`(custom) 逐 case 比 MERE/MARE；阈值见 §6。

## 2. Kernel 入口与启动约定

- 入口固定形制：`extern "C" __global__ __aicore__ void <op>(GM_ADDR x, GM_ADDR y, GM_ADDR z, GM_ADDR workspace, GM_ADDR tiling)`。
- 参数顺序与 `EXEC_KERNEL_CMD`/tiling 结构体**必须严格一致**（host `op_host/<op>.cpp` 里 `SetKernelCmd`/`EXEC_KERNEL_CMD(<op>, ...)` 传参顺序 = kernel 形参顺序）。
- kernel 内第一行：`if (GetBlockIdx() >= block_dim) return;`（多核越界保护）。
- `GET_TILING_DATA(tiling_data, tiling)` 宏取 tiling；`tiling_data.xxx` 与 host 侧 `BEGIN_TILING_DATA_DEF` 字段**同名同序**。
- workspace 可以不申请（小算子），但形参必须保留。

## 3. 内存与搬运（错误率最高区）

- **InitBuffer 必须在 Init() 里调用**，不能在 Compute() 里（运行时报 ACLUV0005 或悬挂）。TPipe 声明为成员。
- UB 每段 buffer 必须按 **32 字节对齐**（元素数 × sizeof 按 32B 向上取）；GM 侧按 1 字节。
- `DataCopyPad` 的 `blockLen` 单位是**字节**不是元素数（fp16 记得 ×2）；配套 `DataCopyPadExtParams helperParams(sourceStride, destStride, 0, 0)`，`DataCopyPad` 的最后一个参数传 `nullptr`（TO_CB/TEFrans）。
- 逐元素场景用 `DataCopy` + 计算 `blockNum*8`（每 32B=8 个 fp16）循环；**对齐边界**（非 8 整数倍尾部）必须单独处理（copys or 元素级循环），否则精度失败在最大 case 上。
- repeat 语义：一条 repeat = 256B（fp16=128 元素，fp32=64 元素）≈ 8 个 DataBlock；`Binary RepeatParams` 中 `src0Stride/dstStride` 单位为 DataBlock(32B)。
- 双缓冲（PIPE_MTE3→V 阶段重叠）：`InitBuffer(inQue, 2, bufSize)`；`pipe->AllocTensor`/`FreeTensor` 与 `EnQue/DeQue` 配对，**漏 FreeTensor 会卡死下一次 sync**。

## 4. 计算原语类型支持（高频坑）

- 逐元素二元：`Add/AddS/Adds, Sub/SubS, Mul/MulS/Muls, Max, Min` 等 **支持 half/int16_t/int32_t/float**；**int64 不支持向量**（见 §5）。
- 一元：`Abs/Exp/Sqrt/Sqrt32/Rsqrt?`（Rsqrt 精度只有 ~2^-10，见 §6）、`Exp`（注意 `Exp` 有 `ExponentialMode` 参数：`DEDD/FDED...` 决定 e^x 或 2^x 或 10^x，默认 e^x 但带 lazy 处理时容易弄错 base）、`Gelu` 是 **tanh 近似**版本（与 torch 的 erf 版本在 fp16 阈值下可比但大数值有差）、`Compare` 输出是 **uint8**（要 Cast 回目标 dtype）。
- `Cast` 支持矩阵/向量/标量上下文：int64→float16（先 Cast int64→float32→float16 两跳在某些版本更稳）；float→int64 用 `Cast_RINT/CAST_ROUND`（half→int64 需要 RINT 模式）。
- Reduce（`WholeReduceSum` 等）：`SingleReduceSumV2`/`ReduceSum` 有 mask 语义，`repeat` 上限约束 tail 处理；**ReduceMax/Min 只支持 float/half**。
- TopK：`TopK` 算子 **inner 维 ≤ 4096**（910B2 限制），更大需要块状外排。
- 向量计算量估算：`GetCoreNumAiv()`≈48（block_dim 上限参考），AIC 数为另一套（GetCoreNumAic）。

## 5. 数据类型与常量

- `bfloat16_t` 是**全局命名空间类型**（不在 AscendC 命名空间外引用时直接用 `bfloat16_t`）。
- `half` 陷阱：C++ 常量 `0.5f` 是 float，直接与 half 混算在某些编译器版本报 ambiguous；统一先 Cast 到 half 向量用 `Duplicate` 初始化（`Duplicate(xLocal, half(0.5f), count)`）。
- int64 输入（如索引）：向量原语不支持 → 标量循环 / `Cast int64→float32` 计算后 cast 回 / 用 `Gather` 类专用算子。
- 布尔输出实际是 uint8 语义 0/1；`bool_t` **不存在**（论文统计 19.8% 的类型错误多源于此）。
- fp16 表示范围 ±65504：中间累加**必须**用 float（`Cast→float32 → Add/Mul → Cast 回`），否则大 case 溢出。

## 6. 精度验证阈值（hicann/cann-bench 对齐口径）

| dtype | MERE 阈值 τ | 说明 |
|---|---|---|
| float16 | 2^-10 (0.0009765625) | 整体还需 MARE < 10τ；失败后走 normal/small/cancel 区域兜底 |
| bfloat16 | 2^-7 | 同上 |
| float32 / float64 | 2^-13 | 同上 |
| hifloat32 / float8_e4m3fn / float8_e5m2 | 2^-11 / 2^-3 / 2^-2 | 同上 |
| int32/int64/bool | 严格一致 torch.equal | 任何舍入都不允许 |

- NaN 位置必须与参考一致；单侧 Inf 饱和到 dtype 带符号最大有限值，双边 Inf 符号必须一致。
- 小值域与相消域按 cann-bench `ErrorCount` 比例（`<=2`）兜底；normal 域无独立 native 时要求 `MARE <= 10τ`。
- `Rsqrt` 硬件精度 ~2^-10 → fp16 越界风险：用 `Sqrt + Reciprocal`（`Sqrt32` 走 fp32 通道更稳）组合替代。
- tanh 类：`Tanh` 原语存在；Gelu 梯度里的 tanh 手写展开时注意 `Exp(2x)` 溢出。
- MERE/MARE 计算在 `evaluate_ascendc.sh` / `verify_cannbench_precision.py` 内：**别自己写验证逻辑**，跑脚本即可。

## 7. Tiling 设计速查

- elementwise：`blockDim = GetCoreNumAiv()≈48`（或按 totalElements/每核处理量 向下取且 ≥1）；每核 tile = `AlignUp(total/blockDim, 8)`（fp16 32B 对齐）。
- 输出/输入同 shape 时直接线性 1D 展开（**先 `.contiguous()`**，model_new 里已保证）。
- 跨行类（Norm/Softmax/TopK 按行处理）：外层 = 行（block 间并行），内层 = 行内 reduce；inner > 4096 时 TopK 分块。
- tiling 结构体字段全部 `int32_t`（BEGIN_TILING_DATA_DEF / END_TILING_DATA_DEF），host 侧从 shape/dtype 算好后写入。

## 8. Host 侧（op_host/<op>.cpp）

- 结构：`DoOpTiling()`（或 TilingFunc）里从 `GetInputShape` 拿 shape → 算 `blockDim`/`tileLength` → `context->SetTilingKey/...`（若走 EXEC_KERNEL_CMD 则写 kernel cmd 参数）→ `EXEC_KERNEL_CMD(<op>, ctx, input1, input2, output, tiling)`。
- `tensor->GetViewShape()/GetShapeSize()` 单位是元素数；`GetDataType()` → `DT_FLOAT/DT_BF16...`，分支处理 dtype（测试用例可能含多种 dtype，**别假设只有 fp16**——加 case 覆盖检查）。
- torch tensor → GM_ADDR 转换走 `utils/torch_kernel_helper.h` 的现成助手（`GetTensorAddr` 等）。

## 9. 失败→修复对照表（论文 51.9% API 错误分布的对应解）

| 症状 | 原因 | 修复 |
|---|---|---|
| 编译报 no matching function for DataCopyPad | blockLen 传了元素数 | ×sizeof(dtype) |
| ACL UV0005 / init 报错 | InitBuffer 在 Compute 里 | 移入 Init() |
| 精度在最大 case 溢出/NaN | fp16 中间累加 | Cast float32 累加再回 |
| 尾部 N%8≠0 精度差 | 尾块未处理 | copys / 标量尾循环 |
| Compare 后类型不匹配 | 输出 uint8 | Cast 回目标 dtype |
| Rsqrt fp16 超阈 | 硬件精度 2^-10 | Sqrt32+Reciprocal |
| 链接错误 undefined reference add_custom | CMakeLists 目标名/文件名不一致 | 全工程统一 <op>_ext / <op>.cpp |
| 重复 pip install 报 already satisfied 但旧代码生效 | build 目录残留 | `ASCENDC_CLEAN_BUILD=1` 干净重建 |
| kernel 卡死无输出 | Alloc/Free 不配对 或 sync 顺序错 | 双缓冲配对检查 |
| `int64` vector op 报不存在 | 不支持 int64 向量 | 标量/Cast 方案 |

## 10. 环境与命令（远端沙箱已备好）

- SOC：`Ascend910B2`（脚本环境变量 `ASCENDC_SOC_VERSION`）。
- CANN 包：`$ASCEND_HOME_PATH`（沙箱默认 /usr/local/Ascend/ascend-toolkit/latest）。
- 验证：`bash <root>/.claude/skills/ascendc-translator/scripts/evaluate_ascendc.sh <op_dir>`（`ASCENDC_CLEAN_BUILD=1`、`ASCEND_RT_VISIBLE_DEVICES=<npu>`）。自测脚本会在 `torch.enable_grad()` 下运行参考模型（梯度类算子的 `Model.forward` 可能内部调用 `backward()/autograd.grad()`），候选 `ModelNew` 仍在 `torch.no_grad()` 下运行；自行写参考对比脚本时同样照此处理。
- 性能：performance 脚本（`ascendc-performance-analyzer`）：device=npu, warmup=5, repeats=50, seed=0；加速比 = torch 参考延迟 / ascendc 延迟。
- model_new_ascendc.py 双路径加载：优先 `import <op>_ext`，失败则 load `kernel/build/<op>_ext*.so`。

## 11. worked example 里学到的模式

- 2_AddCustom：双输入 elementwise 标准三段式（CopyIn→Compute→CopyOut，双缓冲，tail 用 copys）。
- 139_RmsNorm：按行归一——行内 `WholeReduceSum`（fp32 累加）→ `Sqrt32`/`Reciprocal` → 乘回，跨行 block 并行，inner 不齐用尾块。
- 二者共同点：tiling 简单（blockDim=48、线性切分）、dtype 分支集中在 host、kernel 内统一升 fp32 计算。
