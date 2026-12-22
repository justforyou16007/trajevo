/*
 * Copyright (c) 2026 Huawei Technologies Co., Ltd.
 * This program is free software, you can redistribute it and/or modify it under the terms and conditions of
 * CANN Open Software License Agreement Version 2.0 (the "License").
 * Please refer to the License for details. You may not use this file except in compliance with the License.
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
 * INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
 * See LICENSE in the root of the software repository for the full text of the License.
 */

// AddCustom: elementwise add (host side: tiling + kernel launch)

#include "torch_kernel_helper.h"
#include "tiling/platform/platform_ascendc.h"
#include "aclrtlaunch_add_custom.h"

namespace ascend_kernel {

constexpr int64_t CACHE_LINE_BYTE_LENGTH = 512;

at::Tensor add_custom(const at::Tensor &input1, const at::Tensor &input2)
{
    TORCH_CHECK(input1.scalar_type() == at::kHalf || input1.scalar_type() == at::kFloat,
                "add_custom: only float16 and float32 are supported, got ", input1.scalar_type());
    TORCH_CHECK(input2.scalar_type() == input1.scalar_type(),
                "add_custom: input1 and input2 must have the same dtype");
    TORCH_CHECK(input1.sizes() == input2.sizes(),
                "add_custom: input1 and input2 must have the same shape");

    at::Tensor output = at::empty_like(input1);

    int64_t totalLength = input1.numel();
    if (totalLength == 0) {
        return output;
    }

    int64_t dtypeSize = input1.element_size();

    // ---- hardware parameters (no hard coding) ----
    auto ascendc_platform = platform_ascendc::PlatformAscendCManager::GetInstance();
    int64_t coreNum = static_cast<int64_t>(ascendc_platform->GetCoreNumAiv());
    uint64_t ubSize = 0;
    ascendc_platform->GetCoreMemSize(platform_ascendc::CoreMemType::UB, ubSize);
    int64_t ubSizeLimit = static_cast<int64_t>(ubSize);

    // ---- block level tiling: Cache Line (512B) aligned split ----
    int64_t alignPerCore = CACHE_LINE_BYTE_LENGTH / dtypeSize;
    if (alignPerCore <= 0) {
        alignPerCore = 1;
    }
    int64_t totalLengthCore = (totalLength + coreNum - 1) / coreNum;
    totalLengthCore = (totalLengthCore + alignPerCore - 1) / alignPerCore * alignPerCore;

    int64_t usedCoreNum = (totalLength + totalLengthCore - 1) / totalLengthCore;
    int64_t formerNum = usedCoreNum - 1;
    int64_t formerLength = totalLengthCore;
    int64_t tailLength = totalLength - formerNum * formerLength;

    // ---- UB level tiling: 32B aligned tile, bufferCoefficient from UB table ----
    int64_t bufferCoefficient = (dtypeSize == 4) ? 32 : 24;
    int64_t maxTileElements = ubSizeLimit / bufferCoefficient;
    int64_t alignElements = 32 / dtypeSize;
    if (alignElements <= 0) {
        alignElements = 1;
    }
    int64_t tileLength = (maxTileElements / alignElements) * alignElements;
    if (tileLength <= 0) {
        tileLength = alignElements;
    }

    uint32_t blockDim = static_cast<uint32_t>(usedCoreNum);

    EXEC_KERNEL_CMD(add_custom, blockDim,
                    input1, input2, output,
                    formerNum, formerLength, tailLength, tileLength, dtypeSize);

    return output;
}

}  // namespace ascend_kernel
