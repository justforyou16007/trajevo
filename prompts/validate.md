# 阶段：validate

## 目标

决定一道任务能不能进入 rollout：没有泄漏、对得上、可完成、强模型实测做得出来。

## 输入（目录约定）

- 任务目录：`rubric.json`、`instruction.md`、`workspace/`、可选 `user_sim.md`、`direction.json`。

## 产物

- 先过 `trajevo check task <任务目录>`（对话任务必须有 user_sim.md，单轮任务不能有；工作区里不能有 `CLAUDE.md`、`.claude/`、`.mcp.json` 等 harness 指令/配置文件）。
- `leakage.json`：由 `trajevo leakage --config <cfg> <任务目录...>` 写入。**硬关卡**：不通过的任务不得进入 rollout（`trajevo bundle pack-task` 也会拒绝它）；任务内容、测评题面或泄漏设置之后再变，记录自动失效，需要重跑。
- 审查结论：例如 `validation/validation.json`（`{"ok": true/false, "reasons": [...]}`，可用 `trajevo check validation` 校验）。审查点由审查者决定，至少覆盖：每条 rubric 能否从 instruction + workspace 推出；instruction 是否抄了 rubric；初始工作区里 critical 的确定性检查当前确实不通过（还没被解决）；无网无人帮助下是否可完成；对话任务的 `user_sim.md` 是否守住信息边界、能否被合理执行。
- 强模型实测记录：由 operator 在生成侧用强模型做这道题（与 rollout 阶段同样的循环，见 `prompts/rollout.md`，harness 用 `strong`，rollout 目录放在 `tasks/<task>/rollouts/strong-<k>/`），取回后判分（`prompts/grade.md`）。一次都没通过的任务不进入 rollout。

## 底线

- 审查可以由多个审查 agent 分工；审查者在副本上工作，可以执行命令、建临时文件，但不修题。
- 强模型实测只能经 `trajevo bundle` 收发；它的通过轨迹之后可能作为"学生完全做不出"时的兜底训练数据。
- 强模型实测失败若是基础设施原因（`trajevo trace --stats` 判为 `infra_error`），不能据此判定"不可解"。

## skills

你的配置目录里装好了可用的 skills（包括审查类 skill），先看有没有现成的。新写的、值得复用的方法放进 `skills_new/<名字>/`（`SKILL.md` + `scripts/`），审核通过后才会被后续任务使用。
