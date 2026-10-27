# 阶段：rollout

## 目标

让 student 在生成侧做题，产出可训练的轨迹；对话任务由模拟用户在本地驱动多轮。

## 输入与产物（目录约定）

- 本地任务目录（已通过泄漏关卡）。
- 每次尝试一个 rollout 目录：本地 `tasks/<task>/rollouts/<rollout_id>/`，生成侧一个对应目录。重试用新的 id（`<rollout_id>-retry2`、`-retry3`…），不复用旧目录。强模型实测也放在这里（如 `strong-0`），export 只认这个位置。
- 取回后的本地 rollout 目录里有：`gateway.jsonl`、`session.json`、`workspace/`、`cli/`（来自生成侧），对话任务另有本地的 `dialogue.jsonl`、`sim.jsonl`，以及 `trajevo trace` 写出的 `trace.json`、`transcript.md`。

## 循环契约

```
0. trajevo bundle pack-task   → 在生成侧 trajevo bundle unpack --kind task（只有 instruction + workspace）
1. 生成侧：trajevo spawn open --harness student --task <解包目录> --out <生成侧 rollout 目录>
           trajevo spawn turn --handle <同上> --result-out <reply.txt>     # 第一轮：总是 instruction.md
2. 单轮任务：直接到第 3 步（只有一轮；再追加一轮的 rollout 不会被导出）。
   对话任务（本地有 user_sim.md）：
     本地：trajevo sim init --dialogue <本地 rollout>/dialogue.jsonl --instruction <本地 instruction.md>
     循环：
       a. 把 reply.txt 带回本地
       b. 本地：trajevo sim next --dialogue … --user-sim <本地 user_sim.md> --log <本地 rollout>/sim.jsonl
                                --assistant-file <reply.txt> --turn <上一轮 turn 输出里的 n>
                                --message-out <message.txt>
       c. 输出 done=true（模拟用户给出结束标记）或 limit_reached=true（达到 rollout.max_turns）→ 结束
       d. 把 message.txt 送到生成侧
       e. 生成侧：trajevo spawn turn --handle … --prompt-file <message.txt> --result-out <reply.txt>   # 内部 --resume
3. 生成侧：trajevo spawn close --handle …（drain 日志、拷回 workspace、清理临时目录）
4. 生成侧：trajevo bundle pack-result --rollout <生成侧 rollout 目录> --out <bundle>
   （打包后删除生成侧的 rollout 目录；bundle 本身移回本地后也从生成侧删除）
   → 本地 trajevo bundle unpack --kind result --dest <本地 rollout 目录>
5. 本地：trajevo trace --config <cfg> <本地 rollout 目录>
```

单轮任务可以用 `trajevo spawn rollout`（open + 第一轮 + close）。

## 底线

- **循环只由 operator 驱动**：spawn / sim 需要管理口令，派生的会话拿不到它，也不该拿到。
- **[DONE] 与 max_turns**：结束标记由模拟用户给出（契约文本在 `rollout.sim_system_file`）；`max_turns` 是学生轮数的上限：模拟用户对第 `max_turns` 轮的回答要么结束对话，要么得到 `limit_reached`，不会再送出新的一轮。打满仍未结束的对话会被 trace 标为 `dialogue_hit_turn_limit`，不会导出。
- **user_sim.md 永不离开本地**；生成侧只出现模拟用户说出口的那句话。每一轮跨两侧的只有两个文件：`--result-out` 写出的学生回复（带回本地）和 `--message-out` 写出的模拟用户消息（送去生成侧）。原样搬运文件，不要手抄、不要加提示——export 会核对：第一轮是 instruction.md，之后每一轮都是模拟用户的回复，模拟用户看到的每条回复都是学生真实的回答。
- `sim next` 可以安全重复：同一个 `--turn` 和同一份回复再调用一次，会返回已经得到的回答（`replayed`），不会再调用模拟用户。
- 学生的时间预算（harness 的 `timeout_s`）只计算学生自己的轮次；轮与轮之间等待模拟用户、搬运文件的时间不算。不要为了续命重开会话。
- 一轮可能很久（一两个小时）：在你的 shell 里把 `spawn turn` 放到后台运行并轮询它的输出文件，不要让前台超时把它杀掉。
- 学生在工作区里留下的符号链接 / junction、特殊文件、跨平台不可移植的文件名、以及 harness 指令/配置文件（`CLAUDE.md`、`.claude/` 等）不会被带回，会按原因列在 bundle 清单的 `skipped` 里（解包后在本地 rollout 目录的 `.bundle.json`）。除链接外，有东西没带回、或 close 时有文件读不出来，trace 会记 `workspace_incomplete`：judge 看到的不是完整的最终工作区，这次尝试不会导出。
- `spawn close` 失败（例如 Windows 上文件被占用）可以直接重跑；重跑不会被误判为 gateway 重启。
- 失败处置：看 `trace.json` 的 `status`。`infra_error` 用新的 rollout id 重试；`timeout` / `cli_failed` 是学生的失败，照常计入。
- 每道题做几次（k）由你决定；契约不变。
