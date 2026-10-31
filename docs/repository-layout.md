# 配置、输入与输出目录

## 当前实现

`iter-001` 不是自动迭代机制。`trajevo data` 要求显式传 `--iter N`，目录在 Hub 中固定为
`run_root/iter-NNN/`。代码不会自动递增编号、训练 student、运行官方 benchmark，或自动读取上一轮结果。
历史统计只有在显式传入 feedback 的输入时才会参与分析；已经存在的反馈会被直接使用。

相同 run_root 与编号会恢复已有任务、校准轮次和执行缓存。因此它表示同一批工作的续跑，
不能用来区分更换了模型、反馈或 benchmark 版本的新实验。当前没有完整的运行输入指纹校验，
这些输入发生变化时应使用新的 run_root；仅重用 s01 等场景编号不能保证恢复的是同一需求。

任务目录里的 `r0`、`r1` 是**同一道题的校准/修订轮次**，与顶层实验编号是两件事。

| 内容 | 当前路径规则 | 含义 |
|---|---|---|
| 主配置 | `configs/default.yaml` 或自行复制的配置 | 输入、角色、预算和执行命令 |
| 执行配置 | 主配置执行命令中的 `--config`；默认 `{config_dir}/exec.yaml` | API 端点、harness、镜像和容器资源 |
| benchmark 说明 | `feedback --benchmarks <file>` | 测评目标与来源描述；没有自动装配的 benchmark 注册表 |
| 外部评测结果 | `--results` / `results_dir` | 其他评测流程生成的结果，供 feedback 分析 |
| 原题查重库 | `benchmark_texts_dir/**/*.txt` | 每个 txt 视为一个原题文本；宿主检查污染 |
| 当前反馈 | `feedback --out <file>` | 每次成功会更新指定文件；失败不替换已发布文件 |
| 反馈逐次记录 | `<out.parent>/<out.stem>.runs/<timestamp-random>/` | 当次反馈副本、日志、结果、耗时和 CLI 费用估算 |
| 场景工作区 | `run_root/iter-NNN/scenarios/sNN/work/` | 作者材料、待修改任务与只读报告 |
| 校准快照与轨迹 | `…/scenarios/sNN/rounds/<task>/rN/` | 固定提交、oracle、nop、solver、verifier 和执行记录 |
| 最终产物 | `run_root/iter-NNN/export/` | accepted tasks、SFT、rollouts 和统计 |

`export/tasks/` 是接受的任务快照，含私有 tests/solution；做题 handoff 会另外裁出可见输入。
`sft.jsonl` 只收接受任务中严格通过且干净的训练片段；`rollouts.jsonl` 保存已评分校准尝试，
并不表示每条都是成功轨迹。可选 `pairs.jsonl` 用于偏好对。
`stats.json` / `summary.json` 是训练题生产与校准统计，**不是 tau2-bench 或 AutomationBench 的正式评测分数**。
查重库按目录递归扫描；把 benchmark_texts_dir 指向包含多个版本的父目录，会一并索引所有版本。
当前没有按 benchmark 清单筛选版本的接口，也不自动把多个文本文件归并成一个原始任务。

## 当前工作区中的实际文件

截至 2026-10-31，默认的 `D:/lessons/trajevo/runs/` 尚不存在；此前试跑明确指定了 `.scratch` 路径：

- 最新场景反馈：`D:/lessons/trajevo/.scratch/scenario-feedback/feedback.md`，5 个业务场景。
- 该反馈的逐次记录：同目录 `feedback.runs/`。
- 历史完整实跑导出：`D:/lessons/trajevo/.scratch/live/runs/iter-001/export/`，1 个接受任务、2 条 SFT、2 条 rollout。
- 当前宿主查重文本：`D:/lessons/trajevo/.scratch/live/texts/`，3584 个 txt，按文件名前缀为 tau2 2784、automationbench 800。

文件数量不证明原始任务去重后的数量、官方测评覆盖范围或版本完整性。当前目录缺少统一的来源/版本清单，
不能仅从文件名确认 benchmark commit、split 和提取选项。`.scratch/live/` 是旧版归档，保持原样。

## 建议的目录与运行契约（待实现）

把代码仓库与工作数据分开，工作根目录例如 `D:/trajevo-work/`：

```text
benchmarks/
  sources/<benchmark>/<revision>/   来源清单与可选原始文件
  task_texts/<benchmark>/<revision>/ 仅供宿主查重的逐题文本
evaluations/<evaluation-id>/        外部 student/teacher 的实际 benchmark 评测结果
runs/<run-id>/
  run.json                         身份、状态、可选 parent_run_id、来源版本/哈希、产物路径
  config.resolved.yaml              去掉凭证值后的实际配置
  inputs/                          来源引用与指纹，原题/答案保留在外部 benchmark 存储
  feedback/
    feedback.md                    本次固定使用的反馈
    attempts/<attempt-id>/          分次反馈日志与结果
  scenarios/sNN/                   场景出题、修订、校准
  export/                          最终任务、SFT、rollout 与统计
cache/                             反馈/采集、执行器等临时工作区
```

这里的 run-id、run.json、config.resolved.yaml 和统一 cache 是建议的新契约，当前命令尚未自动生成。
现有配置可先按 [配置说明](../configs/README.md) 放到外部工作目录；顶层 `iter-NNN` 仍由现有代码生成。

建议后续代码调整为：

1. 默认执行一次独立 run，自动生成 ID，也允许指定名称；顶层取消必填 iteration。
2. 恢复已有 run 必须显式 resume，并核对固定反馈、模型、配置和 benchmark 指纹；新输入创建新 run。
3. feedback 与 data 共用 run 身份及固定输入记录；不再由任意反馈文件名派生另一套顶层目录。
4. 迭代按需用 parent_run_id 和显式评测输入关联，默认不自动循环。
5. benchmark 清单记录来源、commit/tag、split、提取选项、文件哈希和数量；原题与答案不进入作者/做题工作区。
6. 统一登记持久产物和临时目录；归档继续保留，迁移不能靠重命名假装成为一次新格式实跑。

配置建议继续只有主流程与执行方两份。主流程公开模型、目标来源、预算、质量阈值和工作目录；
默认执行命令与 skills 组合可由代码提供，减少复制命令模板造成的不一致。无需为每个场景另建配置或 skill。
