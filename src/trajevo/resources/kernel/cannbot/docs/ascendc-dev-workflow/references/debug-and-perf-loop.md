# 三重验证、排障修复与性能调优闭环

## 1. 三重本地验收命令（顺序执行，缺一不可）

```bash
# 1) AST 防退化静态检查
python3 eval/validate_ascendc_impl.py {output_dir}/model_new_ascendc.py

# 2) 编译安装与功能初验（显式指定当前卡与本机 SOC_VERSION）
ASCEND_RT_VISIBLE_DEVICES=0 ASCENDC_SOC_VERSION="${SOC_VERSION:-Ascend910B2}" \
  bash .cannbot/skills/tilelang2ascend-translator/scripts/evaluate_ascendc.sh {output_dir}

# 3) CANN Bench 严格精度终验（non_compute 算子附加 --non-compute）
ASCEND_RT_VISIBLE_DEVICES=0 python3 eval/verify_cannbench_precision.py {output_dir}
```

CANN Bench 严格精度判定标准（与外部独立验证器对齐）：
- 输出必须为精确 `torch.Tensor`、落在 NPU 上，且 `shape` 与 `dtype` 严格一致；
- 浮点相对误差 $e_i = |\hat{y}_i - y_i| / (|y_i| + 10^{-7})$ 同时满足 **`mean(e) < τ` 且 `max(e) < 10τ`**（FP16 `2^-10`、BF16 `2^-7`、FP32 `2^-13`、FP8 E4M3 `2^-3`、FP8 E5M2 `2^-2`）；
- `NaN` 与 `±Inf` 位置和正负号 100% 一致；整型/布尔/打包 FP4 逐位精确一致；`--non-compute` 全类型逐位一致；
- 独立验证器还会对通过用例追加第二组扰动输入（`+0.01`）防缓存复验，严禁任何输出缓存或硬编码。

## 2. 失败分类与对应排障手册（按需阅读）

- **A 类（AST 退化 / 编译报错 / 运行崩溃 / ACL 异常）**：
  - 按需阅读 `.cannbot/skills/ascendc-crash-debug/SKILL.md`、`.cannbot/skills/ascendc-api-best-practices/SKILL.md`、`.cannbot/skills/ascendc-docs-search/SKILL.md`；
  - 修复后重新按顺序跑完三项验收（建议 A 类修复上限 5 轮）。
- **D 类（精度不匹配 / MERE 或 MARE 超标 / NaN 或 Inf 不一致）**：
  - **D1 快速排障**：阅读 `.cannbot/skills/ascendc-precision-debug/SKILL.md`（检查对齐偏移、尾块长度、FP16/BF16 升 FP32 累加、同步原语、归约边界）；
  - **D2 深度调优（连续多轮未解）**：阅读 `.cannbot/skills/tilelang2ascend-precision-tuning/SKILL.md` 做逐段 DumpTensor 取证；
  - 修复后必须重跑 `evaluate_ascendc.sh` 与 `verify_cannbench_precision.py` 确认全部通过（建议 D 类修复上限 12 轮）。

## 3. 性能评测与优化（达标 `torch.compile` 目标加速比）

精度三项全部 PASS 后：

1. 阅读 `.cannbot/skills/ops-profiling/SKILL.md`，运行单次分组快速测速并生成 `{output_dir}/performance.json`：
   ```bash
   bash .cannbot/skills/ops-profiling/scripts/msprof_profile_run.sh --quick --output-dir={output_dir} --warm-up=30 --device=0
   ```
2. 结合任务要求的 `torch.compile` 加速比目标，若性能未达标：
   - 阅读 `.cannbot/skills/ascendc-perf-optimize/SKILL.md` 分析瓶颈（多核负载均衡、Double Buffer / Ping-Pong 流水掩盖、UB 复用、向量化宽度、减少多余搬运与标量计算）；
   - 优化后**必须重跑三重精度验证与性能测试**，确保速度提升的同时不破坏任何精度与泛化性。
3. 最终确认 `{output_dir}/model_new_ascendc.py`、`{output_dir}/kernel/`、`{output_dir}/performance.json` 齐全，并将 `model_new_ascendc.py` 与 `kernel/` 纯源码同步复制到工作区根目录。
