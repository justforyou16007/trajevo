# 一轮全检、有限预算排障与性能调优闭环

## 1. 一轮合并验收命令（默认增量编译，单轮验完三闸）

每次改动代码后，**只运行这一条命令**，一次性完成 AST 防退化检查 → 增量编译（默认只重编改动文件）→ CANN Bench 严格精度验证：

```bash
# 调试迭代阶段（默认增量编译，最快反馈；可附加 --skip-wheel 跳过打包安装，直接走 kernel/build/*.so）
bash eval/verify_local.sh {output_dir}

# non_compute 搬运 / Cast 算子附加 --non-compute
bash eval/verify_local.sh {output_dir} --non-compute

# 最终交付前跑一次完整洁净重编译 + 扰动防缓存验证
bash eval/verify_local.sh {output_dir} --clean --two-trial
```

CANN Bench 严格精度标准（与外部独立验证器完全一致）：
- 输出必须为精确 `torch.Tensor`、落在 NPU 上，且 `shape` 与 `dtype` 严格一致；
- 浮点相对误差 $e_i = |\hat{y}_i - y_i| / (|y_i| + 10^{-7})$ 同时满足 **`mean(e) < τ` 且 `max(e) < 10τ`**（FP16 `2^-10`、BF16 `2^-7`、FP32 `2^-13`、FP8 E4M3 `2^-3`、FP8 E5M2 `2^-2`）；
- `NaN` 与 `±Inf` 位置和正负号 100% 一致；整型/布尔/打包 FP4 逐位精确一致；`--non-compute` 全类型逐位一致；
- 独立验证器还会对通过用例追加第二组扰动输入（`+0.01`）防缓存复验，严禁任何输出缓存或硬编码。

## 2. 失败分类与有限轮次修复（不要无限打转）

- **A 类（AST 退化 / 编译报错 / 运行崩溃 / ACL 异常）—— 上限 5 轮**：
  - 按需阅读 `.cannbot/skills/ascendc-crash-debug/SKILL.md`、`.cannbot/skills/ascendc-api-best-practices/SKILL.md`、`.cannbot/skills/ascendc-docs-search/SKILL.md`；
  - 每次定位一个根因、实际修改源码后再重跑 `bash eval/verify_local.sh {output_dir}`。
- **D 类（精度不匹配 / MERE 或 MARE 超标 / NaN 或 Inf 不一致）—— 上限 8 轮**：
  - 优先自查：是否把 FP16/BF16 用 `dtypeSize==2` 混在一起、是否缺 `DataCopyPad` 导致非对齐尾块脏写、是否缺少 FP32 中间累加、是否同步原语配对错误、是否忽略 `NaN`/`±Inf` 分支；
  - 按需阅读 `.cannbot/skills/ascendc-precision-debug/SKILL.md`（连续 4 轮未解再看 `.cannbot/skills/tilelang2ascend-precision-tuning/SKILL.md` 做局部取证）；
  - 每次修改后重跑 `bash eval/verify_local.sh {output_dir}` 验证。

## 3. 性能评测与限轮优化（上限 4 轮，连续 2 轮无提升即停损）

精度门禁 PASS 后：

1. 运行单次分组快速测速并产出 `{output_dir}/performance.json`：
   ```bash
   ASCEND_RT_VISIBLE_DEVICES=0 bash .cannbot/skills/ops-profiling/scripts/msprof_profile_run.sh \
     --quick --output-dir={output_dir} --warm-up=30 --device=0
   ```
   （按需查阅 `.cannbot/skills/ops-profiling/SKILL.md` 了解输出字段。）
2. **是否需要继续调优，严格看任务指令里的加速比门禁**：
   - 若任务未启用加速比门禁（`min_speedup = 0`）或当前加速比已达标 → **立即停止调优，直接进入第 4 步洁净复验与收尾交付**。
   - 若任务启用了加速比门禁且当前未达标 → 做 **最多 4 轮**有明确瓶颈假设的通用优化（按需阅读 `.cannbot/skills/ascendc-perf-optimize/SKILL.md`）：
     - 重点检查：多核负载均衡、Double Buffer（`BUFFER_NUM=2`）、扩满 UB 减少搬运轮数、避免不必要的 FP32 Cast 往返、消除标量循环与 `PIPE_ALL` 过度同步、合并访存；
     - 每轮改动后，先跑 `bash eval/verify_local.sh {output_dir}` 确认精度未退化，再跑 `msprof_profile_run.sh --quick` 测新加速比；
     - **停损规则**：若某轮变慢则回退；若达到目标、满 4 轮、或连续 2 轮无明显提升，**立刻停止调优**，保留历史最快且精度全过的版本收工。
3. **最终洁净交付（必做）**：
   - 执行一次 `bash eval/verify_local.sh {output_dir} --clean --two-trial`（`non_compute` 算子加 `--non-compute`），确认从零编译、打包 wheel 与严格精度全部 PASS；
   - 将 `{output_dir}/model_new_ascendc.py` 与 `{output_dir}/kernel/` 纯源码同步复制到工作区根目录。
