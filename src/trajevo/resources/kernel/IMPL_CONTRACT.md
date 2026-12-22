## 实现约束（硬性要求，违反即判失败）
1. **`kernel/op_kernel/<op>.cpp` 必须包含算子的主体计算**：用 AscendC 在 device 侧完成
   数据的搬入、计算、搬出。至少包含下列之一：`TPipe`/`TQue`/`TBuf` 流水线、
   `LocalTensor` 上的 Vector 指令（`Add`/`Mul`/`Cast`/`ReduceSum`/`Exp` 等）、
   `Matmul`/`CubeMatmul` 等矩阵指令、`DataCopy`/`DataCopyPad` 的显式搬运。
2. **`kernel/op_host/<op>.cpp` 只做 host 侧职责**：shape/dtype 校验、tiling 参数计算、
   分配输出 tensor、启动 kernel（`EXEC_KERNEL_CMD`）。
   **禁止**在 op_host 里用 `at::matmul`/`at::softmax`/`torch::` 等 ATen 算子实现算法主体，
   把 op_kernel 退化成空的入口符号。
3. **空 kernel 入口不算实现**：只声明入口、把参数 `(void)` 掉、
   或加一句永不成立的守卫（`if (GetBlockIdx() > 0xFFFF) return;`）让文件看起来非空，
   都视为未实现，判定为 `stub_kernel`。
4. 若某算子的语义**确实无法**用 device 侧算子表达（例如依赖 host 侧控制流的动态图），
   必须在 `model_new_ascendc.py` 顶部用注释写明原因并说明已实现的 device 子集，
   该情况单独评审，不得默认退化为 host 实现。
