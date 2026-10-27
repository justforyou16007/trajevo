# 阶段：curate

## 目标

根据判分结果，决定哪些尝试成为训练候选，并给下一轮 feedback 留下难度统计。

## 输入（目录约定）

- 各任务的 `direction.json`、各 rollout 的 `outcome.json` 与 `trace.json`（`trajevo trace --stats` 可汇总）。

## 产物

- `curate/selection.json`，必须通过 `trajevo check selection --config <cfg> --iter <N>`：

  ```json
  {"items": [
    {"task_dir": "tasks/<task>", "rollout_dir": "tasks/<task>/rollouts/<rollout>",
     "role": "chosen", "source": "student"},
    {"task_dir": "tasks/<task>", "rollout_dir": "tasks/<task>/rollouts/<rollout>",
     "role": "rejected", "source": "student"}
  ]}
  ```
  路径相对于迭代目录。`chosen` = 进 SFT；`rejected` = 只作偏好对里输的一方。`source` 是 harness 名（student / strong）。
- `curate/difficulty.json`：每道题、每个 category 的通过率等统计，格式自定，下一轮 feedback 会读。

## 底线

- 通过率按"真正的尝试"计算：`trace.json` 状态为 `ok` / `timeout` / `cli_failed` 的都算；`infra_error` 不算（它不是学生的表现）。
- 路由决策自主（例如：学生全错时用强模型的通过轨迹兜底，学生全对的题视为太简单），但**你只决定"选谁"**：`trajevo export` 会按落盘证据重新核对每个候选（rubric、泄漏记录、trace、对话是否结束、重新计算的通过与否），不符合的一律拒绝。不要为了让 export 通过而改动判分或日志。
- 统计脚本值得复用时，按 skill 约定放进 `skills_new/`。
