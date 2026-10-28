# 阶段：validate

## 目标

决定一道任务能不能进入 rollout：没有泄漏、对得上、可完成、强模型实测做得出来。

## 输入（目录约定）

- 任务目录：`rubric.json`、`instruction.md`、`workspace/`、可选 `user_sim.md`、`direction.json`。

## 产物

- 先过 `trajevo check task <任务目录> --config <cfg>`（含蓝图、生成器、初始状态变体的检查；对话任务必须有 user_sim.md，单轮任务不能有；工作区里不能有 `CLAUDE.md`、`.claude/`、`.mcp.json` 等 harness 指令/配置文件）。
- `leakage.json`：由 `trajevo leakage --config <cfg> <任务目录...>` 写入。**硬关卡**：不通过的任务不得进入 rollout（`trajevo bundle pack-task` 也会拒绝它）；任务内容、测评题面或泄漏设置之后再变，记录自动失效，需要重跑。
- 审查结论：`validation/validation.json`（`{"ok": true/false, "reasons": [...]}`，可用 `trajevo check validation` 校验），由 `trajevo spawn teacher --role validator --dest <任务>/validation --output validation.json …` 产出。输入名字固定：`workspace`、`rubric.json`、`instruction.md`，对话任务再加 `user_sim.md`。可以另外给出 `blueprint.json`（核对信息边界和 acceptance 是否站得住），它不影响证据核对。export 只认这个目录里恰好一次成功的 validator 会话、且它看到的就是任务现在的这些文件——**审查之后改了任务，就要删掉整个 `validation/` 目录重审**（只删 `validation.json` 会留下两次成功的会话，export 会拒绝）。多个审查 agent 分工时，由其中一个 validator 会话汇总写出唯一的结论。审查点由审查者决定，至少覆盖：每条 rubric 能否从 instruction + workspace 推出；instruction 是否抄了 rubric；初始工作区里 critical 的确定性检查当前确实不通过（还没被解决）；无网无人帮助下是否可完成；对话任务的 `user_sim.md` 是否守住信息边界、能否被合理执行。
- 强模型实测记录（export 默认要求，`validation.require_strong_pass`）：由 operator 在生成侧用强模型做这道题（与 rollout 阶段同样的循环，见 `prompts/rollout.md`，harness 用 `strong`，rollout 目录放在 `tasks/<task>/rollouts/strong-<k>/`），取回后判分（`prompts/grade.md`）。一次都没通过的任务不进入 rollout；export 也会按判分重新核对，没有任何一次强模型尝试通过的任务，它的所有 rollout 都不导出。被认可的强模型尝试要和学生 rollout 一样干净：跑在任务的当前版本上（任务改了就要重新实测）、第一轮是 instruction.md、单轮任务只有一轮（不得追加提示）、transcript 与日志一致、trace 不是 `infra_error`、判分来源可核对。

## 底线

- 审查可以由多个审查 agent 分工；审查者在副本上工作，可以执行命令、建临时文件，但不修题。
- 强模型实测只能经 `trajevo bundle` 收发；它的通过轨迹之后可能作为"学生完全做不出"时的兜底训练数据。
- 强模型实测失败若是基础设施原因（`trajevo trace --stats` 判为 `infra_error`），不能据此判定"不可解"。

## skills

你的配置目录里装好了可用的 skills（包括审查类 skill），先看有没有现成的。新写的、值得复用的方法放进 `skills_new/<名字>/`（`SKILL.md` + `scripts/`），审核通过后才会被后续任务使用。
