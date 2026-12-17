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
_LIB_PATTERN = str(_KERNEL_BUILD / "add_custom_ext*")

# Preferred: import installed whl (triggers TORCH_LIBRARY registration of torch.ops.npu.add_custom)
try:
    import add_custom_ext  # noqa: F401
except ImportError:
    # Fallback: load the .so directly from the kernel build directory
    import glob as _glob
    if _KERNEL_BUILD.is_dir() and str(_KERNEL_BUILD) not in sys.path:
        sys.path.insert(0, str(_KERNEL_BUILD))
    _libs = _glob.glob(_LIB_PATTERN)
    if _libs:
        torch.ops.load_library(_libs[0])


class ModelNew(nn.Module):
    """AddCustom: out = input1 + input2, dispatched to the AscendC kernel."""

    def __init__(self) -> None:
        super().__init__()

    def forward(self, input1: torch.Tensor, input2: torch.Tensor) -> torch.Tensor:
        if not input1.is_contiguous():
            input1 = input1.contiguous()
        if not input2.is_contiguous():
            input2 = input2.contiguous()
        return torch.ops.npu.add_custom(input1, input2)
