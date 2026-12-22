/*
 * Copyright (c) 2026 Huawei Technologies Co., Ltd.
 * This program is free software, you can redistribute it and/or modify it under the terms and conditions of
 * CANN Open Software License Agreement Version 2.0 (the "License").
 * Please refer to the License for details. You may not use this file except in compliance with the License.
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
 * INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
 * See LICENSE in the root of the software repository for the full text of the License.
 */

// RMSNorm (benchmark 139) host side: tiling + kernel launch.
// Output is float32 regardless of input dtype.

#include <cstdint>

#include <torch/extension.h>
#include <torch/library.h>

#include "torch_kernel_helper.h"
#include "tiling/platform/platform_ascendc.h"

#include "aclrtlaunch_rms_norm.h"

namespace ascend_kernel {

at::Tensor rms_norm(const at::Tensor &x, const at::Tensor &gamma, double eps)
{
    TORCH_CHECK(x.dim() == 2, "rms_norm: x must be [M, N]");
    TORCH_CHECK(gamma.dim() == 1, "rms_norm: gamma must be [N]");
    TORCH_CHECK(
        x.scalar_type() == at::kFloat || x.scalar_type() == at::kHalf ||
            x.scalar_type() == at::kBFloat16,
        "rms_norm: x must be float16, float32, or bfloat16");
    TORCH_CHECK(gamma.scalar_type() == x.scalar_type(),
        "rms_norm: gamma dtype must match x dtype");
    TORCH_CHECK(x.is_contiguous(), "rms_norm: x must be contiguous");
    TORCH_CHECK(gamma.is_contiguous(), "rms_norm: gamma must be contiguous");

    int64_t M = static_cast<int64_t>(x.size(0));
    int64_t N = static_cast<int64_t>(x.size(1));
    TORCH_CHECK(N == static_cast<int64_t>(gamma.size(0)), "rms_norm: gamma length mismatch");

    // Output is always float32 (reference promotes through fp32).
    at::Tensor output = at::empty({M, N}, x.options().dtype(at::kFloat));
    if (M == 0 || N == 0) {
        return output;
    }

    auto ascendc_platform = platform_ascendc::PlatformAscendCManager::GetInstance();
    int64_t coreNumAiv = static_cast<int64_t>(ascendc_platform->GetCoreNumAiv());

    int64_t usedCoreNum = coreNumAiv < M ? coreNumAiv : M;
    if (usedCoreNum < 1) {
        usedCoreNum = 1;
    }
    int64_t rowsPerCore = (M + usedCoreNum - 1) / usedCoreNum;

    // dtype flag: 0=fp32, 1=fp16, 2=bf16
    int64_t dtypeFlag = 0;
    if (x.scalar_type() == at::kHalf) {
        dtypeFlag = 1;
    } else if (x.scalar_type() == at::kBFloat16) {
        dtypeFlag = 2;
    }

    float epsVal = static_cast<float>(eps);
    float invN = 1.0f / static_cast<float>(N);
    uint32_t blockDim = static_cast<uint32_t>(usedCoreNum);

    EXEC_KERNEL_CMD(rms_norm, blockDim,
                    x, gamma, output,
                    M, N, rowsPerCore, epsVal, invN, dtypeFlag);

    return output;
}

}  // namespace ascend_kernel
