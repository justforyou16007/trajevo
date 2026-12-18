#!/usr/bin/env python3
# ----------------------------------------------------------------------------------------------------------
# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# This program is free software, you can redistribute it and/or modify it under the terms and conditions of
# CANN Open Software License Agreement Version 2.0 (the "License").
# Please refer to the License for details. You may not use this file except in compliance with the License.
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE.
# See LICENSE in the root of the software repository for the full text of the License.
# ----------------------------------------------------------------------------------------------------------

import sys
from pathlib import Path

import torch
import torch.nn as nn

_KERNEL_BUILD = Path(__file__).resolve().parent / "kernel" / "build"
_LIB_PATTERN = str(_KERNEL_BUILD / "rms_norm_ext*")

# Prefer whl import (triggers TORCH_LIBRARY registration in register.cpp)
try:
    import rms_norm_ext  # noqa: F401  # triggers torch.ops.npu.rms_norm registration
except ImportError:
    # Fallback: direct .so loading from kernel/build/
    if _LIB_PATTERN not in "".join(sys.path):
        import glob as _glob

        _libs = _glob.glob(_LIB_PATTERN)
        if _libs:
            torch.ops.load_library(_libs[0])


class ModelNew(nn.Module):
    """RMSNorm AscendC wrapper.

    Reference: ``out = x * rsqrt(mean(x^2, -1, keepdim) + eps) * gamma`` with a
    float32 output regardless of the input dtype. All core computation is fused
    into the single AscendC kernel ``torch.ops.npu.rms_norm``.
    """

    def __init__(self, gamma: torch.Tensor, epsilon: float) -> None:
        super().__init__()
        self.gamma = gamma
        self.epsilon = float(epsilon)

    def forward(self, x: torch.Tensor):
        gamma = self.gamma
        if gamma.dim() != 1:
            gamma = gamma.reshape(-1)

        original_shape = x.shape
        n = original_shape[-1]
        if gamma.shape[0] != n:
            raise ValueError(f"gamma length {gamma.shape[0]} != last dim {n}")
        if x.dtype not in (torch.float16, torch.float32, torch.bfloat16):
            raise ValueError(f"unsupported dtype {x.dtype}")

        x_2d = x.reshape(-1, n).contiguous()
        gamma_1d = gamma.contiguous()

        y_2d = torch.ops.npu.rms_norm(x_2d, gamma_1d, self.epsilon)
        return [y_2d.reshape(original_shape)]
