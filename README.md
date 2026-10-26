# TrajEvo

Rubric 驱动、由 CLI agent（claude-code / codex）编排的 agent 轨迹数据自进化流水线。每一轮：

```
eval（诊断集 + 留出集） → feedback（只看诊断集，给类别级方向） → design（写 rubric）
→ build（由 rubric 反向生成 instruction + workspace） → validate（程序检查 + 泄漏过滤 + 验证 agent + 强模型可解性）
→ rollout（Student 在 harness 里做 k 次） → grade（Judge 按 rubric 逐条判分）
→ curate（按通过率路由） → export（SFT JSONL + 偏好对） → [外部训练 + 部署] → 下一轮
```

## 安装

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -q --cov=trajevo                               # 全部使用假 CLI 和假模型，不需要 NPU
```

## 快速体验（dryrun）

```bash
python tests/fakes/fake_upstream.py --port 8199          # 终端 1：假模型服务
trajevo run --config configs/dryrun.yaml --iter 0        # 终端 2：跑完整一轮
trajevo status --config configs/dryrun.yaml --iter 0
```

产物在 `runs_dryrun/` 下：`runs/`（run_root）、`heldout_runs/`（留出集产物）、`sandbox/`（临时目录，跑完会清空）。再跑一次 `run`，已完成的阶段会被跳过。

## 在 A2 上使用

1. 用 vLLM-Ascend 部署 Student 和强模型：打开 tool-call parser，`--max-model-len` 设成和 `harnesses.*.context_window` 一样（默认 32768）。地址填进 `configs/default.yaml` 的 `endpoints`。
2. 先做 **Phase 0**（见下文），确认 harness 能经过 gateway 跑通、压缩阈值生效。
3. 准备测评集：每道题一个目录，包含 `rubric.json`、`instruction.md`、`workspace/`，可选 `setup.sh`。诊断集放在 `eval.diagnostic_dir`。**留出集和它的产物目录（`eval.heldout_out_dir`）都放在 Teacher CLI 读不到的路径**，最好不挂载进 Teacher 的容器。
4. 第 0 轮：`trajevo run --config configs/default.yaml --iter 0`。没有诊断结果时使用 `seed_directions`。
5. 流水线在 export 之后停下。用 `runs/iter_000/export/sft.jsonl`（或者累积池 `data/pool/sft.jsonl`）训练并部署新的 Student，然后运行 `--iter 1`。第 1 轮的 eval 测的就是新模型；`report.json` 里的 `heldout_delta` 是判断有没有提升的依据，`served_models` 显示实际答题的是哪个模型，`heldout_comparable` 表示两轮题目是否一致。也可以配置 `hooks.train_cmd`（占位符 `$sft_path $pool_path $iter $next_iter`），导出后自动调用训练。
6. 只跑部分阶段：`--stages eval,feedback`。前置阶段没完成会直接报错。
7. `--force`：重跑选中的阶段，并把它之后所有阶段标记为未完成。已经完成的单项结果（建好的题、判过分的 rollout 等）会被复用，要重算就删掉对应文件。

### 失败处理

- 一个阶段里失败的单项超过 `max_error_ratio`（默认 10%），这个阶段就不会被标记完成，本轮停下，命令退出码为 1。修好原因后重跑，只会重试失败的单项。
- 每个 rollout 都有一个状态：
  - `ok`：正常完成。
  - `timeout`：超时，算一次失败的尝试，不送 Judge，也不导出。
  - `cli_failed`：CLI 非零退出，但不是上游故障造成的，算一次失败的尝试。上游返回 4xx（比如 prompt 超过 `--max-model-len`）也算这一类：是请求本身的问题，不是服务挂了。
  - `setup_failed`：`setup.sh` 失败。
  - `infra_error`：没有任何一次模型调用成功、最后一次调用是上游故障（5xx、连接中断、流内错误），或者 CLI 退出后日志没有写完。
  - `abandoned`：`infra_error` 和 `setup_failed` 不缓存、不判分，下次运行时自动重跑，最多重跑 `rollout.max_retries` 次（默认 2）；还失败就标为 `abandoned`，不再重试，也不计入通过率和错误数。
- 还可以重试的失败超过 `max_error_ratio` 时，整个阶段中止。
- 强模型或 Judge 不可用时，validate 不会写入"不可解"的结论，下次重试。
- eval 失败过多时不写 `report.json`，避免一次不完整的测评成为下一轮的对比基线。
- `train_cmd` 对同一份导出数据（按 sha256 判断）只执行一次。

## 隔离（重要）

- **rollout**：Student 在 `sandbox_root` 下的临时目录里工作，目录里只有 workspace 的副本，跑完把最终状态拷回 `rollouts/<id>/workspace`。Student 看不到 rubric、强模型的解、其他 rollout 和测评产物。
  - CLI 只拿到最小的环境变量集合（不含云端 API key 和代理），`HOME` 指向一个空的临时目录，读不到操作者的 `~/.codex` 等凭据。需要的其他变量用 `harnesses.*.env_passthrough` 加。
  - `setup.sh` 额外拿到 `rollout.setup_env_passthrough` 里的变量（默认是代理和包镜像），这样可以安装依赖，而 agent 本身仍然没有网络配置。
  - 每个 rollout key 绑定一个 endpoint，Student 不能借 gateway 去调用强模型。
- **临时目录**：在 POSIX 上，各级父目录是 `0711` 权限（能进入，不能列出内容），临时目录名带 32 位十六进制随机串，猜不到别的 agent 的临时目录。运行开始时会清理超过 `sandbox_max_age_h`（默认 24 小时）的残留目录（比如进程崩溃后留下的）；收到 SIGTERM 时会先取消任务、清理现场再退出。
- **Teacher**：每个角色每次调用都在新的临时目录里运行，只放它的输入；结束后只拷回约定好的输出。所以 env_builder 改不了 rubric，也伪造不了 `status.json`。输出里包含符号链接会被拒绝，Teacher 没法借链接把别处的文件带进来。
- **留出集**：留出集的 rollout、判分、轨迹写在 `eval.heldout_out_dir`（必须在 `run_root` 和 `sandbox_root` 之外），`run_root` 里只有汇总数字。`status.json` 里的泄漏检查结果不会写出留出集的题名，只写 `heldout/<redacted>`。
- **局限**：上面这些只是把敏感文件移出 agent 顺手能读到的路径。claude 的 Bash、codex 的 `workspace-write` 沙箱都能读整个磁盘，**要真正防住读取，必须用容器或 bwrap 只挂载临时目录**。`configs/default.yaml` 里有一个注释掉的 bwrap 模板，用之前要在 A2 上核对挂载列表。

## 32K 训练窗口与压缩

切段方式：在压缩处切开，每段是"模型当时看到的完整上下文 + 它的回复"。段 0 = 开头到压缩（末尾是模型写的摘要），段 1 = 摘要 + 后续，依此类推。压缩发生在部署时的 200K、而训练只有 32K 时，这样切出来的段会放不进训练窗口，所以：

1. **生成阶段就按训练窗口压缩**：`harnesses.*.context_window`（32768）和 `compact_at_tokens`（24000）通过 `-c model_context_window=… -c model_auto_compact_token_limit=…` 传给 codex（键名要在 Phase 0 用 `--strict-config` 确认）。vLLM 的 `--max-model-len` 设成同样的值。
2. **导出时按长度过滤**：`export.max_tokens` 设为 32768。配了 `export.tokenizer`（Student 的 HF 路径，需要 `transformers`）时，用 chat template 精确计算 token 数；没配时按字符数估算。丢掉了多少段记在 export 摘要的 `dropped_segments` 里。
3. **部署时最好用相近的压缩阈值**，让训练和部署的行为一致。
4. claude-code 的 `--autocompact` 只能设 100K–1M，没法把阈值压到 32K 以内。

## Phase 0：harness 打通验证（必须先做）

| 检查项 | 怎么做 |
|---|---|
| vLLM-Ascend 的工具调用 | 直接请求 `/v1/chat/completions` 带 `tools`，确认返回 `tool_calls` |
| codex + 自定义 provider | `scripts/phase0/codex_student.sh`（带 `--strict-config`，配置键写错会直接报错）。如果当前版本不支持 `wire_api="chat"`，就要改用 responses 协议，gateway 也要加对应的转换器 |
| 压缩阈值 | `COMPACT_LIMIT=4000 scripts/phase0/codex_student.sh` 强制触发压缩；`inspect_log.py` 输出的 `max prompt_tokens` 应该在阈值附近 |
| 压缩识别 | 用 `inspect_log.py` 的 `new_user=` 列查看压缩请求的原文，把 `trajectory.compaction_markers` 改成你的 harness 实际使用的措辞（不要用单个常见词） |
| 历史中的 reasoning | `inspect_log.py` 会报告历史 assistant 轮里还保留 `reasoning_content` 的比例。如果 harness 把它去掉了，每段只有最后一轮带推理，要决定训练时带不带推理 |
| claude-code | `scripts/phase0/claude_student.sh`。它走 Anthropic 协议，v1 **还不能**从这类日志中提取轨迹，配置校验也会拒绝把它用作 harness。需要你决定：vLLM `/v1/messages` + 转换器，或者在 gateway 前面加一层协议转换 |
| 切分结果 | `trajevo segments --log <gateway.jsonl> --transcript t.md`，同时输出 `rollout_issues` |

## 关键设计

- **轨迹来源是 gateway 日志**，不是 CLI 自己的日志。URL 中的 `/r/{endpoint}/{rollout_key}` 标识是哪一次 rollout，key 每次尝试都带随机后缀。每条记录保存完整请求和拼合后的响应；上游错误、流内错误事件、客户端断开也会记录下来。CLI 退出后，会先等这次 rollout 的所有请求处理完、写进日志，再去读日志。
- **调用链切分**（`trajectory.py`）：新调用最近一条 assistant 消息和某条链上次的响应一致（tool call id 也一致时优先匹配），就并入那条链；重试按前缀匹配。链的类型分为 `main` / `continuation` / `compaction` / `subagent` / `aux`。只有在模型上一轮之后**新加入**的 user/system 消息里出现压缩标记，才判定为压缩。没有历史、也不带 tools 的单次调用（独立压缩调用），只有在后面某条链确实从它的摘要开始时，才算压缩；否则归为 `aux`（比如引用了任务原文的标题生成调用）。
- **训练数据只来自完整、通过的 rollout**：
  - 状态为 `ok`、Judge 判为通过；
  - 每段的最终回复，以及历史中的每一轮 assistant 回复，都没有截断（`finish_reason=length`）、缺失结束标记的流、空回复、流错误、非法的工具参数、没解析出来的工具调用；
  - 整个 rollout 和每个子 agent 都不是停在一个没有执行结果的工具调用上；
  - 长度不超过 `export.max_tokens`。
- **判分**：Judge 在临时目录里的最终 workspace 副本上，自己执行 `how_to_verify` 去验证，每条判决要写证据；workspace 和 transcript 里的内容一律当作不可信数据。`pass` = 所有 critical 条目通过（每个 rubric 至少有一个 critical 条目），并且加权分 ≥ `pass_threshold`。
- **泄漏过滤**：
  - 用 8 词 shingle 算**包含率**：测评题的 instruction 和 rubric 分别建索引，看它们有多大比例出现在新任务（instruction + rubric + `setup.sh` + workspace 里的文本）中。把测评题原文夹在大量无关文字里也会被发现。
  - 不足 8 个词的测评文本（比如 "Fix the failing tests"）太笼统，不参与判断。
  - 检查新任务的 workspace 里有没有和测评 workspace 相同的文件；文本文件先统一换行符、去掉行尾空白再比较。
  - 局限：测评 workspace 的文本内容没有做 shingle 比较，所以改写过的测评代码仓库查不出来。
- **路由**：p=0 用强模型的通过轨迹；0<p<1 用学生的通过轨迹，每题最多 `cap_per_task` 条；p=1 默认丢弃。失败但正常结束的 rollout 和通过的配对，写进 `pairs.jsonl`。

## 目录约定

```
runs/iter_N/                                   # run_root（Teacher 可能读到）
  eval/diagnostic/<task>/rollouts/…, eval/report.json   # 留出集只有汇总
  feedback/input/diagnostic/…, feedback/directions.json
  design/<direction>/rubric_k.json
  tasks/<task>/rubric.json, direction.json, instruction.md, workspace/, setup.sh?,
               build.json, validation.json, status.json,
               rollouts/{strong,student}-k/{workspace/, gateway.jsonl, trajectory.json,
                                            transcript.md, rollout.json, judge_v/grade.json,
                                            grade.json, outcome.json}
  curate/difficulty.json, selection.json
  export/sft.jsonl, pairs.jsonl
  .stages/<stage>.done
<heldout_out_dir>/iter_N/<task>/…              # 留出集产物，在 run_root 之外
<sandbox_root>/{rollout,judge,designer,…}/…    # 临时目录，用完删除
```

## 已知限制（v1）

- 只能从 OpenAI chat 协议的日志中提取轨迹（见 Phase 0）。
- 多轮对话还没实现：目录约定中预留了 `user_sim.md`，计划在 v2 用 User Simulator 配合 `--resume` / `exec resume` 实现。
- 还不支持"错误步骤不计 loss"，通过的轨迹中所有 assistant 回复都会被训练。
- 导出的是服务端解析后的 OpenAI 格式消息，不是原始 token；如果 tool-call parser 解析失败，这一段会被标记为 `unparsed_tool_call` 并丢弃。
- Teacher 重试时沿用上一次尝试的临时目录（这样它可以在上次的文件基础上修正）；每次重新运行阶段都会用全新的目录。
