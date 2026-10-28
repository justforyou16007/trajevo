# 阶段：curate

## 目标

根据判分结果，决定哪些尝试成为训练候选，并给下一轮 feedback 留下难度统计和硬化候选。

## 输入（目录约定）

- 各任务的 `direction.json`、`blueprint.json`、各 rollout 的 `outcome.json` 与 `trace.json`（`trajevo trace --stats` 可汇总）。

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
- `curate/difficulty.json`：每道题的通过率，下一轮 feedback 和 `direction-ledger` 都会读：

  ```json
  {"tasks": {"<task>": {"pass_rate": 1.0, "n": 4, "category": "...", "round": 0}},
   "hardening_candidates": ["iter_003/tasks/<task>"], "easing_candidates": ["iter_003/tasks/<task>"]}
  ```
  `round` 取自任务 `direction.json`（原题为 0）；候选写成相对 run_root 的路径，下一轮 feedback 直接用作 `derived_from`。

## 三种分流

| 学生通过率 | 处置 |
|---|---|
| 0 | 用强模型的通过轨迹兜底（`source: strong`）；连续几轮都是 0、强模型也勉强的题列入 `easing_candidates` |
| 0 < p < 1 | 通过的进 SFT，失败的可作偏好对的反例 |
| 1 | **不丢弃**：列入 `hardening_candidates`（派生链未到 `lineage.max_rounds` 的），由下一轮 feedback 产出 hardening 方向；本轮可以不选它的轨迹，也可以少量选入 |

## 底线

- 通过率按"真正的尝试"计算：`trace.json` 状态为 `ok` / `timeout` / `cli_failed` 的都算；`infra_error` 不算（它不是学生的表现）。
- 多个初始状态的变体（蓝图 `initial_state_of`）按基础任务合并统计，不要把它们当成多道独立的题。
- 路由决策自主，但**你只决定"选谁"**：`trajevo export` 会按落盘证据重新核对每个候选（任务关卡、泄漏记录、审查结论、强模型通过、trace、轮次、判分来源、重新计算的通过与否、判分审计），不符合的一律拒绝。不要为了让 export 通过而改动判分或日志。
- 统计脚本值得复用时，按 skill 约定放进 `skills_new/`。
