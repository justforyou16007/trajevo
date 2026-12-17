# 简单与常规算子快速直写指南与模板

适用于绝大多数单原语及常规算子：**Elementwise / 激活函数 / 双输入算术与广播 / 规约（Reduce/Norm）/ 索引散射（Index/Gather/Scatter）/ 类型转换（Cast）**。直接复用下面给出的速查表与完整模板，在预初始化的 `{output_dir}/kernel/` 骨架上改写即可，无需经过 TileLang。

---

## 1. 常用数学运算 → AscendC Vector API 速查

| PyTorch / 数学运算 | AscendC API（`AscendC::`） | 关键注意点 |
|---|---|---|
| `x + y` / `x - y` / `x * y` / `x / y` | `Add` / `Sub` / `Mul` / `Div(dst, src0, src1, count)` | 支持 fp16/fp32（bf16 需升 fp32 算完再降回） |
| `x + c` / `x * c` | `Adds(dst, src, scalar, count)` / `Muls(...)` | 标量运算优先于先 Duplicate 再 Add/Mul |
| `max(x, y)` / `min(x, y)` | `Max` / `Min(dst, src0, src1, count)` | 标量比较用 `Maxs` / `Mins` |
| `relu(x)` | `Relu(dst, src, count)` 或 `Maxs(dst, src, (T)0, count)` | 注意 NaN 语义：若要与 PyTorch 保留 NaN 一致，检查 `Relu` 行为或用 `Compare + Select` |
| `abs(x)` / `exp(x)` / `ln(x)` / `sqrt(x)` / `rsqrt(x)` | `Abs` / `Exp` / `Ln` / `Sqrt` / `Rsqrt(dst, src, count)` | FP16/BF16 建议升 FP32 计算防精度超标或溢出 |
| `1 / x` | `Reciprocal(dst, src, count)` | 注意 0 与 `±Inf` 边界 |
| `sigmoid(x)` / `tanh(x)` | `Sigmoid` / `Tanh`（或 `Exp` 组合，按 API 兼容表选） | 组合写法需用 FP32 临时 `TBuf` |
| 类型转换 `fp16/bf16 → fp32` | `Cast(dstF32, srcT, AscendC::RoundMode::CAST_NONE, count)` | 升精度用 `CAST_NONE` |
| 类型转换 `fp32 → fp16/bf16` | `Cast(dstT, srcF32, AscendC::RoundMode::CAST_RINT, count)`（或 `CAST_ROUND`） | 确认目标芯片与 dtype 支持的 `RoundMode` |
| 归约求和/最大/最小 | `ReduceSum` / `ReduceMax` / `ReduceMin` | 需配合 `TBuf` 工作空间，大规约维建议分块累加到 FP32 |
| 非 32B 对齐搬运 | `DataCopyPad(dstLocal, srcGm, copyParams, padParams)` / `DataCopyPad(dstGm, srcLocal, copyParams)` | **处理任意质数/奇数尾块的首选，绝不会越界写坏相邻核数据** |

---

## 2. UB `bufferCoefficient` 与核数速查

- **核数获取（严禁硬编码）**：
  - 纯向量算子：`platform->GetCoreNumAiv()`
  - 纯矩阵乘（Cube）：`platform->GetCoreNumAic()`
  - CV 融合算子：`platform->GetCoreNum()`
- **UB 容量估算**（`BUFFER_NUM = 2` 双缓冲）：
  - `maxTileBytes = ubSize * 85 / 100`（留 15% 余量给指令/临时对齐）
  - **单输入单输出**（原生 dtype 直接算）：`in(2) + out(2)` → `bytesPerElem = 4 * sizeof(T)`
  - **单输入单输出 + FP16/BF16 升 FP32 计算**：`in(2*2B) + out(2*2B) + tmpInF32(4B) + tmpOutF32(4B)` → `bytesPerElem = 16`（额外中间 `TBuf` 每个再加 `4B`）
  - **双输入单输出 + 升 FP32**：`in0(4B) + in1(4B) + out(4B) + tmp0(4B) + tmp1(4B) + tmpOut(4B)` → `bytesPerElem = 24`
  - **对齐要求**：`tileLength` 向下对齐到 `256 / sizeof(T)`（同时满足 32B 搬运对齐和 256B 向量指令 repeat 对齐）。

---

## 3. 快速直写参考模板（多 dtype + 任意非对齐尾块安全）

> 直接对照下面模板改写 `{output_dir}/kernel/op_host/<sym>.cpp` 和 `op_kernel/<sym>_kernel.cpp` 即可，不用碰 `CMakeLists.txt`、`setup.py` 和 `utils/torch_kernel_helper.h`。

### 3.1 `op_host/<sym>.cpp` 模板（显式 dtypeCode + 512B 核间切分 + 零元素保护）

```cpp
#include <algorithm>
#include <cstdint>
#include <torch/extension.h>
#include <torch/library.h>

#include "torch_kernel_helper.h"
#include "tiling/platform/platform_ascendc.h"
#include "aclrtlaunch_<sym>_kernel.h"

namespace ascend_kernel {

// 显式编码 dtype，绝不靠 element_size()==2 混同 FP16 与 BF16
static inline int64_t EncodeDtype(at::ScalarType st) {
    if (st == at::kHalf)     return 0;
    if (st == at::kBFloat16) return 1;
    if (st == at::kFloat)    return 2;
    if (st == at::kInt)      return 3;
    if (st == at::kLong)     return 4;
    if (st == at::kBool)     return 5;
    return -1;
}

at::Tensor <sym>(const at::Tensor &self) {
    at::Tensor x = self.is_contiguous() ? self : self.contiguous();
    int64_t dtypeCode = EncodeDtype(x.scalar_type());
    TORCH_CHECK(dtypeCode >= 0, "<sym>: unsupported dtype ", x.scalar_type());

    at::Tensor output = at::empty_like(x);
    int64_t totalLength = x.numel();
    if (totalLength == 0) {
        return output;
    }

    auto *platform = platform_ascendc::PlatformAscendCManager::GetInstance();
    int64_t maxCores = std::max<int64_t>(1, static_cast<int64_t>(platform->GetCoreNumAiv()));
    uint64_t ubSize = 0;
    platform->GetCoreMemSize(platform_ascendc::CoreMemType::UB, ubSize);

    // 核间按 512B 对齐切分，保证相邻核绝不共享同一 32B/512B 写回段
    int64_t elemSize = x.element_size();
    int64_t coreAlignElems = std::max<int64_t>(1, 512 / elemSize);
    int64_t perCore = (totalLength + maxCores - 1) / maxCores;
    int64_t formerLength = ((perCore + coreAlignElems - 1) / coreAlignElems) * coreAlignElems;
    int64_t usedCores = std::min<int64_t>(maxCores, (totalLength + formerLength - 1) / formerLength);
    int64_t formerNum = usedCores - 1;
    int64_t tailLength = totalLength - formerNum * formerLength;

    // UB 单 tile 元素数：按实际 buffer 字节系数估算并对齐到 256B
    int64_t bytesPerElem = (dtypeCode == 2) ? 16 : 16;  // 按算子临时 TBuf 个数调整
    int64_t usableUb = static_cast<int64_t>(ubSize * 85 / 100);
    int64_t alignElems = std::max<int64_t>(1, 256 / elemSize);
    int64_t tileLength = (usableUb / bytesPerElem / alignElems) * alignElems;
    if (tileLength <= 0) tileLength = alignElems;
    tileLength = std::min<int64_t>(tileLength, std::max<int64_t>(formerLength, alignElems));

    uint32_t blockDim = static_cast<uint32_t>(usedCores);
    EXEC_KERNEL_CMD(<sym>_kernel, blockDim,
                    x, output,
                    formerNum, formerLength, tailLength, tileLength, dtypeCode);
    return output;
}

}  // namespace ascend_kernel
```

### 3.2 `op_kernel/<sym>_kernel.cpp` 模板（`DataCopyPad` 非对齐安全 + FP16/BF16 升 FP32）

```cpp
#include "kernel_operator.h"

constexpr int32_t BUFFER_NUM = 2;

template <typename T, bool NEED_CAST_F32>
class Kernel<OpName> {
public:
    __aicore__ inline Kernel<OpName>() {}

    __aicore__ inline void Init(GM_ADDR x, GM_ADDR y,
                                int64_t formerNum, int64_t formerLength,
                                int64_t tailLength, int64_t tileLength) {
        int64_t blockIdx = AscendC::GetBlockIdx();
        int64_t offset = 0;
        if (blockIdx < formerNum) {
            this->blockLength = formerLength;
            offset = formerLength * blockIdx;
        } else {
            this->blockLength = tailLength;
            offset = formerLength * formerNum;
        }
        this->tileLength = tileLength;
        xGm.SetGlobalBuffer((__gm__ T *)x + offset, this->blockLength);
        yGm.SetGlobalBuffer((__gm__ T *)y + offset, this->blockLength);

        pipe.InitBuffer(inQueueX, BUFFER_NUM, tileLength * sizeof(T));
        pipe.InitBuffer(outQueueY, BUFFER_NUM, tileLength * sizeof(T));
        if constexpr (NEED_CAST_F32) {
            pipe.InitBuffer(tmpBufX, tileLength * sizeof(float));
            pipe.InitBuffer(tmpBufY, tileLength * sizeof(float));
        }
    }

    __aicore__ inline void Process() {
        int64_t tileNum = (this->blockLength + this->tileLength - 1) / this->tileLength;
        for (int64_t i = 0; i < tileNum; ++i) {
            int64_t offset = i * this->tileLength;
            int64_t validLen = this->blockLength - offset;
            if (validLen > this->tileLength) validLen = this->tileLength;
            CopyIn(offset, validLen);
            Compute(validLen);
            CopyOut(offset, validLen);
        }
    }

private:
    __aicore__ inline int64_t AlignUp32(int64_t len) const {
        int64_t alignElems = 32 / static_cast<int64_t>(sizeof(T));
        return ((len + alignElems - 1) / alignElems) * alignElems;
    }

    __aicore__ inline void CopyIn(int64_t offset, int64_t validLen) {
        AscendC::LocalTensor<T> xLocal = inQueueX.AllocTensor<T>();
        if ((validLen * static_cast<int64_t>(sizeof(T))) % 32 == 0) {
            AscendC::DataCopy(xLocal, xGm[offset], validLen);
        } else {
            AscendC::DataCopyExtParams copyParams{
                1, static_cast<uint32_t>(validLen * sizeof(T)), 0, 0, 0};
            AscendC::DataCopyPadExtParams<T> padParams{true, 0, 0, static_cast<T>(0)};
            AscendC::DataCopyPad(xLocal, xGm[offset], copyParams, padParams);
        }
        inQueueX.EnQue(xLocal);
    }

    __aicore__ inline void Compute(int64_t validLen) {
        AscendC::LocalTensor<T> xLocal = inQueueX.DeQue<T>();
        AscendC::LocalTensor<T> yLocal = outQueueY.AllocTensor<T>();
        int64_t calcLen = AlignUp32(validLen);

        if constexpr (NEED_CAST_F32) {
            AscendC::LocalTensor<float> xF32 = tmpBufX.Get<float>();
            AscendC::LocalTensor<float> yF32 = tmpBufY.Get<float>();
            AscendC::Cast(xF32, xLocal, AscendC::RoundMode::CAST_NONE, calcLen);
            // TODO: 在 FP32 上执行实际算子计算，例如：
            AscendC::Relu(yF32, xF32, calcLen);
            AscendC::Cast(yLocal, yF32, AscendC::RoundMode::CAST_RINT, calcLen);
        } else {
            // TODO: 原生 dtype 计算（如 float32 或无精度损失的 fp16 运算）
            AscendC::Relu(yLocal, xLocal, calcLen);
        }

        outQueueY.EnQue(yLocal);
        inQueueX.FreeTensor(xLocal);
    }

    __aicore__ inline void CopyOut(int64_t offset, int64_t validLen) {
        AscendC::LocalTensor<T> yLocal = outQueueY.DeQue<T>();
        if ((validLen * static_cast<int64_t>(sizeof(T))) % 32 == 0) {
            AscendC::DataCopy(yGm[offset], yLocal, validLen);
        } else {
            AscendC::DataCopyExtParams copyParams{
                1, static_cast<uint32_t>(validLen * sizeof(T)), 0, 0, 0};
            AscendC::DataCopyPad(yGm[offset], yLocal, copyParams);
        }
        outQueueY.FreeTensor(yLocal);
    }

private:
    AscendC::TPipe pipe;
    AscendC::TQue<AscendC::TPosition::VECIN, BUFFER_NUM> inQueueX;
    AscendC::TQue<AscendC::TPosition::VECOUT, BUFFER_NUM> outQueueY;
    AscendC::TBuf<AscendC::TPosition::VECCALC> tmpBufX;
    AscendC::TBuf<AscendC::TPosition::VECCALC> tmpBufY;
    AscendC::GlobalTensor<T> xGm;
    AscendC::GlobalTensor<T> yGm;
    int64_t blockLength = 0;
    int64_t tileLength = 0;
};

extern "C" __global__ __aicore__ void <sym>_kernel(
    GM_ADDR x, GM_ADDR y,
    int64_t formerNum, int64_t formerLength,
    int64_t tailLength, int64_t tileLength, int64_t dtypeCode) {
    if (dtypeCode == 0) {
        Kernel<OpName><half, false> op;       // 若算子需要 FP32 中间精度改为 <half, true>
        op.Init(x, y, formerNum, formerLength, tailLength, tileLength);
        op.Process();
    } else if (dtypeCode == 1) {
        Kernel<OpName><bfloat16_t, true> op;  // BF16 默认升 FP32 计算
        op.Init(x, y, formerNum, formerLength, tailLength, tileLength);
        op.Process();
    } else {
        Kernel<OpName><float, false> op;
        op.Init(x, y, formerNum, formerLength, tailLength, tileLength);
        op.Process();
    }
}
```

---

## 4. 索引 / 散射 / 归约类算子补充要点

- **多维广播 / 轴归约**：在 `op_host` 把运行期 shape/stride 收进对齐的 `Tiling` 结构体，通过 `at::empty({sizeof(Tiling)}, at::kCPU).to(at::kPrivateUse1)` 传给 kernel（作为 `GM_ADDR tiling`），避免在 kernel 内部重复做除法。
- **Scatter / IndexPut 写冲突**：当 `accumulate=True` 或多索引可能落到同一目标地址时，优先使用 `SetAtomicAdd` 原子加（FP16/BF16 若硬件不支持原生原子加，可在 workspace 用 FP32 原子加后再转回输出 dtype），绝不直接非原子读改写。
- **验证**：写完直接跑 `bash eval/verify_local.sh {output_dir}` 一轮检完 AST、增量编译和严格精度。
