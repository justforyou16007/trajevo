# Runbook：一轮迭代

你是 operator。trajevo 没有编排器：一轮迭代的阶段顺序写在这里，每个阶段的要求写在 `prompts/<阶段>.md`，确定性的事情交给 `trajevo` 工具。你可以自己执行阶段，也可以用 `trajevo spawn teacher` 派生隔离的 teacher 会话做重活；一个阶段可以分给多个 agent，审查也可以交给加载了审查类 skill 的 agent。

## 开始之前

- `trajevo check config --config <cfg>` 必须通过（生成侧用 `--side generation`：那里不需要、也不应该有测评题面和模拟用户契约）。报 environment 缺失就先按 `skills/env-adapt` 做环境适配；报 task_texts_dir 缺失就先按 `skills/task-texts` 整理题面。
- 本地启动 gateway：`trajevo gateway --config <cfg>`；生成侧也要有一个 gateway：`trajevo gateway --side generation --config <cfg>`，只服务 harness 用到的 endpoint，只需要它们的凭据（同一台机器时可以共用本地的）。管理口令 `TRAJEVO_GATEWAY_TOKEN` 只存在于操作者环境。
- `trajevo layout --config <cfg> --iter <N>` 打印本轮所有目录约定，后面所有路径都以它为准。
- 耗时长的命令（`spawn turn`、`spawn teacher`、`spawn rollout`，可能一两个小时）不要在前台等：在你的 shell 里放到后台运行，把输出重定向到文件再轮询，避免 shell 超时把命令杀掉。生成侧的这些输出文件含学生的回答，取回后删除。

## 物理隔离（最重要的纪律）

- **本地**：rubric、feedback、外部测评结果、判分、user_sim.md、directions、泄漏题面——全部只在本地。
- **生成侧**：只有经 `trajevo bundle pack-task` 打包的 instruction.md + workspace/。学生和强模型的会话都在生成侧运行。
- 回来的东西只经 `trajevo bundle pack-result` / `unpack`；pack-result 打包后会删除生成侧的这个 rollout 目录，bundle 移回本地后也从生成侧删除，后面的会话读不到之前的答案。
- 唯一的例外是多轮对话每一轮的两个文件：`spawn turn --result-out` 写出的学生回复带回本地，`sim next --message-out` 写出的模拟用户消息送到生成侧作为 `--prompt-file`。原样搬运文件，不加任何东西——export 会核对第一轮是 instruction.md、之后每一轮都是模拟用户的回复、模拟用户看到的都是学生的真实回答。
- rollout 循环只由 operator 驱动：spawn / sim 需要管理口令，派生的会话不持有它。
- 模拟用户（`trajevo sim`）在本地运行，user_sim.md 永远不出本地。
- 同一系统用户下，agent 能读到同侧它知道路径的文件和同用户进程的环境：生成侧会话最好用独立的低权限用户或容器（见 `skills/env-adapt` 第 7 项）；在做到之前，同一道题的多次尝试在生成侧**依次**进行，不要并发。

## 阶段顺序

| # | 阶段 | 指令 | 完成的标志（产物存在即完成） | 机器关卡 |
|---|---|---|---|---|
| 1 | feedback | `prompts/feedback.md`（输入另给 `<run_root>/ledger/events.jsonl` 的副本） | `feedback/directions.json`、`feedback/eval_summary.json` | `trajevo check directions --config`（含派生链条）；通过后 `ledger eval` 记下本轮测评 |
| 1b | collect | `prompts/collect.md` | 每个有材料需求的方向：材料已入库 `corpus.dir` | `trajevo leakage --corpus` + `corpus-ingest quarantine` |
| 2 | design | `prompts/design.md` | 每个任务目录有 `rubric.json`、`direction.json` | `trajevo check rubric` |
| 3 | build | `prompts/build.md` | `blueprint.json`、`generators/`、`instruction.md`、`workspace/`（对话任务另有 `user_sim.md`） | `trajevo check task --config`（含蓝图与变体）+ 下一阶段的泄漏关卡 |
| 4 | validate | `prompts/validate.md` | `leakage.json` 通过、`validation/validation.json`、强模型实测记录 | **`trajevo leakage`（硬关卡）**；审查结论与强模型通过由 export 复核 |
| 5 | rollout | `prompts/rollout.md` | 每个 rollout 目录有取回的日志与 `trace.json` | `trajevo bundle` + `trajevo trace` |
| 6 | grade | `prompts/grade.md` | `grades/<judge>/grade.json`（恰好 `grading.n_judges` 个）+ `outcome.json` | `trajevo check grade` / `outcome` |
| 6b | audit | 本文件"判分审计" | `audit/<锚>/<judge>/grade.json`（配置了锚集时） | `trajevo audit check`（export 按 `grading.audit.mode` 复核） |
| 7 | curate | `prompts/curate.md` | `curate/selection.json`、`difficulty.json`（含 `hardening_candidates`） | `trajevo check selection` |
| 8 | export | （纯工具） | `export/sft.jsonl`、`pairs.jsonl`、`summary.json` | `trajevo export` 自带证据关卡 |
| 9 | ledger | `skills/direction-ledger` | `ledger record` 记下本轮 | （脚本） |

第 0 轮没有测评结果时，用 config 的 `seed_directions` 作为 directions。export 完成后停下：训练和部署新 student 由外部完成，然后对新 student 做外部测评，把结果放进 `external_eval.results_dir`，开始下一轮。

## 派生闭环（加难 / 降难）

学生通过率为 1 的题不丢弃：curate 把它列入 `hardening_candidates`（一直做不对的列入 `easing_candidates`）→ 下一轮 feedback 产出 `kind: hardening` / `easing` 的方向（`derived_from` 指向原题，`round` = 原题深度 + 1，不超过 `lineage.max_rounds`；每道题只派生一次）→ design 在原 rubric 上改，输入给原题的 `rubric.json`、`blueprint.json` 和学生的 `transcript.md` → build 在原蓝图和生成器上改 → 新题重新经过 validate（泄漏、审查、强模型实测）、rollout、grade。链条到上限的题，就不再投入。

## 判分审计（配置了 `grading.audit.anchors_dir` 时）

- 锚集：人工判过分的 rollout，每个锚一个目录，放 judge 的四个输入（`workspace/`、`rubric.json`、`instruction.md`、`transcript.md`）和人工答案 `expected.json`。整理好后 `trajevo audit lock --config <cfg>` 锁定；之后锚集任何改动都会让审计失败，直到有意重新锁定。
- 每轮在判分之后，对每个锚运行 judge，**用与判 rollout 完全相同的 judge 角色配置和 prompt 文件**：`trajevo spawn teacher --role judge --prompt-file <同一份判分 prompt> --dest <iter>/audit/<锚 id>/judge_<k> --input workspace=<锚>/workspace --input rubric.json=… --input instruction.md=… --input transcript.md=… --output grade.json --check grade:grade.json@rubric.json`。**只给这四个输入**，永远不给 `expected.json`。
- `mode: refuse` 时，export 还要求每个 rollout 的判分来自审计覆盖过的 judge（spawn 记录里的 endpoint 与 model）：审计用一个模型、判分换成另一个模型，判分会被拒绝。
- `trajevo audit check --config <cfg> --iter <N>` 计算逐条一致率；export 会重新计算，`mode: refuse` 时低于 `min_agreement` 本轮不导出任何数据，`mode: warn` 时只记在摘要里。锚集放在 run_root 之外，永远不会成为训练数据。

## 幂等与重入

- 产物存在就视为该步已完成，重入时跳过；要重做就先删除对应产物。由 `spawn teacher` 产出的判分和审查，要删除整个产物目录（`grades/<judge>/`、`validation/`）：目录里的会话记录也是证据，export 要求恰好一次成功的会话。
- `spawn teacher` 只有在产物通过校验、且会话没有超时、退出码为 0 时才算成功（`ok`）。
- 某个产物如果是在上游产物改动之前生成的（例如任务改了之后的旧泄漏记录），视为无效——工具会拒绝它（`leakage.json` 记录了任务内容哈希）。

## 失败处置

- 每次 `trajevo` 调用都输出 JSON；退出码 0 = 成功，1 = 关卡不通过（原因在 `problems` 里），2 = 用法/配置/工具错误。
- teacher 产物不过关：是否带着 `problems` 重试、重试几次，由你决定。
- rollout 失败：用 `trajevo trace --stats <rollout 目录...>` 看机器判定（它按 `<id>` 与 `<id>-retry2`、`<id>-retry3`… 汇总每个 rollout 的运行次数）。`infra_error`（服务端故障、gateway 重启、日志不完整）通常值得重试——**重试用新的 rollout id**（`<id>-retry2`），不要复用旧目录；`timeout`、`cli_failed` 是学生自己的失败，计入通过率，不要为了"刷高"通过率去重试。
- 任何一步结果可疑时，宁可停下来让人看，也不要绕过关卡。

## 人在哪些地方把关

- env-adapt 的适配结论；新 skill 的收录（由审查 agent 审、人抽查）；skills 清理提案；锚集的标注与锁定；入库材料的隐私提示；每轮 export 的摘要（`judge_audit`、`refused` 列表、`dropped_segments`、system+tools 的 token 占比、`stale_iterations`——测评题面更新后，旧迭代要重新 export 才会回到 pool）。
