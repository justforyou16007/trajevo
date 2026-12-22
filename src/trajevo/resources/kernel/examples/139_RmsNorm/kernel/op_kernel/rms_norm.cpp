/*
 * Copyright (c) 2026 Huawei Technologies Co., Ltd.
 * This program is free software, you can redistribute it and/or modify it under the terms and conditions of
 * CANN Open Software License Agreement Version 2.0 (the "License").
 * Please refer to the License for details. You may not use this file except in compliance with the License.
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
 * INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
 * See LICENSE in the root of the software repository for the full text of the License.
 */

// RMSNorm (benchmark 139) device side.
//
// out = x * rsqrt(mean(x^2, -1, keepdim) + eps) * gamma   (all computed in fp32)
// Output tensor is ALWAYS float32, even for fp16/bf16 input.
//
// Block model: blockDim = usedCoreNum (<= coreNumAiv). Each block owns a
// contiguous set of rows [blockIdx*rowsPerCore, ...). Rows are processed one by
// one with a CopyIn -> Compute -> CopyOut pipeline (single full row in UB).

#include "kernel_operator.h"

constexpr int32_t BUFFER_NUM = 1;
constexpr int32_t SUM_LANES = 64;  // reduce dst / rstd buffer: 64 floats (>= 32B)

template <typename T>
class KernelRmsNorm {
public:
    __aicore__ inline KernelRmsNorm() {}

    __aicore__ inline void Init(GM_ADDR x, GM_ADDR gamma, GM_ADDR y,
                                int64_t mRows, int64_t nCols, int64_t rowsPerCore,
                                float epsVal, float invNVal)
    {
        this->M = mRows;
        this->N = nCols;
        this->rowsPerCore = rowsPerCore;
        this->eps = epsVal;
        this->invN = invNVal;

        xGm.SetGlobalBuffer((__gm__ T *)x, static_cast<uint64_t>(M) * N);
        gammaGm.SetGlobalBuffer((__gm__ T *)gamma, static_cast<uint64_t>(N));
        yGm.SetGlobalBuffer((__gm__ float *)y, static_cast<uint64_t>(M) * N);

        // gamma is loaded once per block, cast to fp32, then reused for all rows.
        pipe.InitBuffer(gammaTBuf, static_cast<int64_t>(N) * sizeof(T));
        pipe.InitBuffer(xInQueue, BUFFER_NUM, static_cast<int64_t>(N) * sizeof(T));
        pipe.InitBuffer(yOutQueue, BUFFER_NUM, static_cast<int64_t>(N) * sizeof(float));
        pipe.InitBuffer(sqBuf, static_cast<int64_t>(N) * sizeof(float));
        pipe.InitBuffer(workBuf, static_cast<int64_t>(N) * sizeof(float));
        pipe.InitBuffer(sumBuf, SUM_LANES * sizeof(float));
        pipe.InitBuffer(rstdBuf, SUM_LANES * sizeof(float));
        pipe.InitBuffer(newtonBuf, SUM_LANES * sizeof(float));
        if constexpr (!std::is_same_v<T, float>) {
            pipe.InitBuffer(xCastBuf, static_cast<int64_t>(N) * sizeof(float));
            pipe.InitBuffer(gammaCastBuf, static_cast<int64_t>(N) * sizeof(float));
        }

        // ---- load + cast gamma once ----
        AscendC::LocalTensor<T> gammaIn = gammaTBuf.Get<T>();
        AscendC::DataCopyExtParams cp;
        cp.blockCount = 1;
        cp.blockLen = static_cast<uint32_t>(N * sizeof(T));
        cp.srcStride = 0;
        cp.dstStride = 0;
        AscendC::DataCopyPadExtParams<T> pp;
        pp.isPad = false;
        AscendC::DataCopyPad(gammaIn, gammaGm, cp, pp);
        AscendC::PipeBarrier<PIPE_MTE2>();
        AscendC::PipeBarrier<PIPE_ALL>();

        if constexpr (std::is_same_v<T, float>) {
            gammaF = gammaIn.template ReinterpretCast<float>();
        } else {
            gammaF = gammaCastBuf.Get<float>();
            AscendC::Cast(gammaF, gammaIn, AscendC::RoundMode::CAST_NONE, static_cast<int32_t>(N));
            AscendC::PipeBarrier<PIPE_V>();
        }
    }

    __aicore__ inline void Process()
    {
        int64_t blockIdx = static_cast<int64_t>(AscendC::GetBlockIdx());
        int64_t rowStart = blockIdx * rowsPerCore;
        int64_t rowEnd = rowStart + rowsPerCore;
        if (rowEnd > M) {
            rowEnd = M;
        }
        for (int64_t row = rowStart; row < rowEnd; ++row) {
            CopyInX(row);
            ComputeRow();
            CopyOutY(row);
        }
    }

private:
    __aicore__ inline void CopyInX(int64_t row)
    {
        AscendC::LocalTensor<T> xIn = xInQueue.AllocTensor<T>();
        AscendC::DataCopyExtParams cp;
        cp.blockCount = 1;
        cp.blockLen = static_cast<uint32_t>(N * sizeof(T));
        cp.srcStride = 0;
        cp.dstStride = 0;
        AscendC::DataCopyPadExtParams<T> pp;
        pp.isPad = false;
        AscendC::DataCopyPad(xIn, xGm[row * N], cp, pp);
        xInQueue.EnQue(xIn);
    }

    __aicore__ inline void ComputeRow()
    {
        AscendC::LocalTensor<float> yLocal = yOutQueue.AllocTensor<float>();
        AscendC::LocalTensor<T> xIn = xInQueue.DeQue<T>();

        AscendC::LocalTensor<float> xF;
        if constexpr (std::is_same_v<T, float>) {
            xF = xIn.template ReinterpretCast<float>();
        } else {
            xF = xCastBuf.Get<float>();
            AscendC::Cast(xF, xIn, AscendC::RoundMode::CAST_NONE, static_cast<int32_t>(N));
            AscendC::PipeBarrier<PIPE_V>();
        }

        AscendC::LocalTensor<float> sqLocal = sqBuf.Get<float>();
        AscendC::LocalTensor<float> sumLocal = sumBuf.Get<float>();
        AscendC::LocalTensor<float> workLocal = workBuf.Get<float>();
        AscendC::LocalTensor<float> rstdLocal = rstdBuf.Get<float>();
        AscendC::LocalTensor<float> newtonLocal = newtonBuf.Get<float>();

        // sq = x^2 ; sum_sq = reduce over N
        AscendC::Mul(sqLocal, xF, xF, static_cast<int32_t>(N));
        AscendC::ReduceSum<float>(sumLocal, sqLocal, workLocal, static_cast<int32_t>(N));
        // mean = sum_sq / N + eps
        AscendC::Muls(sumLocal, sumLocal, this->invN, 1);
        AscendC::Adds(sumLocal, sumLocal, this->eps, 1);
        // rstd = 1 / sqrt(mean). The 910B Rsqrt intrinsic is only ~2^-10
        // accurate, so refine once with Newton-Raphson to reach fp32 accuracy:
        //   r1 = r0 * (1.5 - 0.5 * mean * r0^2)
        AscendC::Rsqrt(rstdLocal, sumLocal, 1);
        AscendC::Mul(newtonLocal, rstdLocal, rstdLocal, 1);       // r0^2
        AscendC::Mul(newtonLocal, newtonLocal, sumLocal, 1);      // mean * r0^2
        AscendC::Muls(newtonLocal, newtonLocal, -0.5f, 1);        // -0.5 * mean * r0^2
        AscendC::Adds(newtonLocal, newtonLocal, 1.5f, 1);         // 1.5 - 0.5 * mean * r0^2
        AscendC::Mul(rstdLocal, rstdLocal, newtonLocal, 1);       // refined rstd
        // scalar extraction requires all vector work to complete
        AscendC::PipeBarrier<PIPE_ALL>();
        float rstdVal = rstdLocal.GetValue(0);

        // out = x * rstd * gamma
        AscendC::Muls(yLocal, xF, rstdVal, static_cast<int32_t>(N));
        AscendC::Mul(yLocal, yLocal, gammaF, static_cast<int32_t>(N));

        xInQueue.FreeTensor(xIn);
        yOutQueue.EnQue(yLocal);
    }

    __aicore__ inline void CopyOutY(int64_t row)
    {
        AscendC::LocalTensor<float> yLocal = yOutQueue.DeQue<float>();
        AscendC::DataCopyExtParams cp;
        cp.blockCount = 1;
        cp.blockLen = static_cast<uint32_t>(N * sizeof(float));
        cp.srcStride = 0;
        cp.dstStride = 0;
        AscendC::DataCopyPad(yGm[row * N], yLocal, cp);
        yOutQueue.FreeTensor(yLocal);
    }

private:
    AscendC::TPipe pipe;
    AscendC::TQue<AscendC::TPosition::VECIN, BUFFER_NUM> xInQueue;
    AscendC::TQue<AscendC::TPosition::VECOUT, BUFFER_NUM> yOutQueue;
    AscendC::TBuf<AscendC::TPosition::VECCALC> gammaTBuf;
    AscendC::TBuf<AscendC::TPosition::VECCALC> xCastBuf;
    AscendC::TBuf<AscendC::TPosition::VECCALC> gammaCastBuf;
    AscendC::TBuf<AscendC::TPosition::VECCALC> sqBuf;
    AscendC::TBuf<AscendC::TPosition::VECCALC> workBuf;
    AscendC::TBuf<AscendC::TPosition::VECCALC> sumBuf;
    AscendC::TBuf<AscendC::TPosition::VECCALC> rstdBuf;
    AscendC::TBuf<AscendC::TPosition::VECCALC> newtonBuf;

    AscendC::GlobalTensor<T> xGm;
    AscendC::GlobalTensor<T> gammaGm;
    AscendC::GlobalTensor<float> yGm;
    AscendC::LocalTensor<float> gammaF;

    int64_t M = 0;
    int64_t N = 0;
    int64_t rowsPerCore = 0;
    float eps = 0.0f;
    float invN = 0.0f;
};

extern "C" __global__ __aicore__ void rms_norm(
    GM_ADDR x, GM_ADDR gamma, GM_ADDR y,
    int64_t M, int64_t N, int64_t rowsPerCore,
    float eps, float invN, int64_t dtypeFlag)
{
    if (dtypeFlag == 0) {
        KernelRmsNorm<float> op;
        op.Init(x, gamma, y, M, N, rowsPerCore, eps, invN);
        op.Process();
    } else if (dtypeFlag == 1) {
        KernelRmsNorm<half> op;
        op.Init(x, gamma, y, M, N, rowsPerCore, eps, invN);
        op.Process();
    } else {
        KernelRmsNorm<bfloat16_t> op;
        op.Init(x, gamma, y, M, N, rowsPerCore, eps, invN);
        op.Process();
    }
}
