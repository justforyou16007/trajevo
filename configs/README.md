# 配置

复制 `local.example.yaml` 为 Git 忽略的 `local.yaml`，填写 endpoint 地址与直接 key。所有路径相对于命令执行目录；运行放在 `--project` 目录（默认当前目录）的 `runs/` 下。

| 字段 | 用途 |
| --- | --- |
| model | 各角色默认模型 |
| endpoints | 服务地址、直接 api_key、认证头方式；可配置多个独立服务 |
| roles | desk、producer、solver、user、judge 各自的 model、endpoint、harness 和原生 options。desk 是宿主 Paseo 会话（只支持 claude-code，不计入运行的配置身份）；producer 是派单会话，以 Claude Code 或 Codex 的 CLI 进程运行；Harbor 线的 solver 用自己的 harness；自建线的 solver 和模拟用户（user）只用 model 和 endpoint；judge 做每次提交的评审 |
| paseo.command/home | 总控所在的宿主 Paseo：已安装的 CLI argv（默认 `[paseo]`）和可选的 Paseo home；复用已有 daemon，不重启它。派单会话不经过 Paseo |
| paseo.mode | 派单会话的权限模式，默认 bypassPermissions |
| paseo.max_runs | 同时在生产的运行数，默认 1 |
| sessions.claude/codex | Claude Code、Codex 的 argv（默认 `[claude]`、`[codex]`），npm 的 `.cmd` 包装会解析成它实际运行的程序 |
| sessions.max_running | 同时运行的派单会话数的初始值，默认 8；之后由总控用 `trajevo load --producers` 调整 |
| sessions.poll_s | 监督进程检查各会话的间隔秒数，默认 3 |
| desk.home/title | 总控目录（默认 `~/.trajevo/desk`，`trajevo setup` 写入，必须在 git 仓库之外）及其在 Paseo 里的项目名（默认 trajevo-desk） |
| harbor.command/version | 宿主 Harbor 命令与严格固定版本 |
| harbor.environment | 原生 Harbor 环境设置，默认 Docker |
| harbor.gateway_host | Harbor 容器访问宿主网关的地址；Docker Desktop 默认 host.docker.internal |
| harbor.concurrency | 一个运行同时进行的 Harbor job 初始值，默认 2；之后用 `trajevo load --harbor` 调整 |
| harbor.attempts | Harbor 线每道题的 solver 采样次数，默认 1 |
| harbor.retries | 原生基础设施重试及独立 verifier 重评预算 |
| harbor.timeout_s | 单次宿主 Harbor 命令时限；默认 null，阶段时限由任务的 `task.toml` 决定 |
| harbor.approved_images | Harbor 任务允许使用的基础镜像与预构建镜像 |
| harbor.lint_ignore | 提交时 `harbor lint` 要忽略的规则名；有发现即拒。替代隔离检查的规则（共享验证器、privileged、宿主挂载等）不可忽略 |
| mode | 运行做什么数据：`sft`（默认，训练轨迹，两条线都可以）或 `rl`（强化学习用的题：只收 Harbor 线的题，必须配置 `roles.student`，student 的通过率落在 `student.rl_pass_rates` 里的才计入并导出）。属于运行的配置身份 |
| student.rl_pass_rates | `mode: rl` 时计入的通过率区间，两端都算，默认 [0.25, 0.75]（跑 4 次时就是通过 1 到 3 次）；区间里取不到任何 k/attempts 的配置会被拒绝。太简单的要求改难，太难的要求在 solver 仍能通过的前提下改容易 |
| roles.student、student.attempts/max_pass_rate/easy | 可选的目标模型（数据要训练的模型）。不配置 `roles.student` 时不测。配置后，solver 通过的题再让它跑 `attempts` 次（默认 4）；通过率高于 `max_pass_rate`（默认 0.5）的题对它用处不大：`easy: uncounted`（默认）时这道题仍可当父题，但不计入份额、不导出，出题会话会被要求改难；`easy: counted` 时照常计入和导出，只记下通过率。通过率写进导出的 `meta.student_pass_rate`。属于运行的配置身份，换要 fork |
| harness.protocol | 自建线调用模型的格式，`openai`（默认，带回 `reasoning_content`）或 `anthropic` |
| harness.max_tool_calls/max_user_turns/max_tool_result_chars/max_output_tokens | 每个试次的上限：工具调用（默认 50）、模拟用户轮数（默认 30）、单条工具结果字符（默认 20000，超出截断）、每次回复的输出 token（默认 8192）。题目的 `task.json` 只能调低 |
| harness.concurrency | 测评容器里同时运行的试次初始值，默认 8；之后用 `trajevo load --trials` 调整 |
| harness.attempts | 自建线每道题的 solver 采样次数，默认 1 |
| harness.timeout_s | 单个试次时限，默认 3600 秒 |
| harness.reasoning_on/reasoning_off | 题目开或关 reasoning 时附加到请求的字段，按服务商填写；模拟用户总用后者 |
| review.enabled/required/required_derived | 是否评审（默认开启）；父题会拒题的评审项，默认 `behavior_in_task_description`、`behavior_in_tests`、`not_a_variant`；派生题的拒题项默认去掉 `not_a_variant`（派生方看不到原题）。其余只作反馈，包括 `fits_the_track`（自建线的题难在工具调用、一段对话内能完成） |
| assignments | 派单不按时间结束，按次数：`max_revisions`（每个派单最多提交几个被评分的版本，默认 3，未评分的不算）；用完后派单挂起、让出名额，由总控决定：`trajevo tell` 让同一个会话再交一版，`trajevo end` 结束它（`--drop-parent` 同时不再从这道父题派生），一共最多追加 `extra_revisions` 版（默认 2）；`decide_minutes`（默认 20）内总控没决定时，差一点就过的（solver 只是没过，部分分不低于 0.8 或工具调用次数用完）自动再给一版，其余结束；`remind_minutes`（这么久还没提交就提醒它先交一版，默认 60）；`backstop_minutes`（只防会话卡死的硬上限，默认 180）和 `grace_minutes`（到上限提醒后的宽限，默认 10）；`max_depth`（从父题最多派生几代，默认 3）；`saturation`（最新父题之后连续几个 derive 派单没通过就算饱和，暂停派生、由 build 出新父题，默认 3）；`over_share`（其他方向不够时，一个方向最多做到份额的几倍，即默认的 `cap`，默认 2） |
| desk.review_minutes | 生产中给总控推运行概况的间隔，默认 30 分钟 |
| review.max_tokens/nearest_originals | 评审回复的输出上限（默认 32000）；给评审看的最相近原题数（默认 3） |
| budget.seconds | 可选的总生产时限，默认不限 |
| budget.evaluations | 一个运行最多评分的提交数，默认不限 |
| budget.author_nudges | 派单会话空闲、题还没通过、没有待处理事项时的连续提醒次数，新的提交清零；用完仍空闲则派单结束 |
| budget.unfinished_assignments | 同一方向连续多少个 build 派单没交出通过的题就暂停这个方向，默认 2；总控 `tell` 或 `plan` 后恢复 |
| budget.infrastructure_retries | 一次提交内模型服务或容器故障的退避重试次数，用完报告为未评分，再提交续上 |
| leakage | 来源别名、文本重合阈值、私有材料保护参数；`max_sibling_containment`（默认 0.6）是新题请求与本运行其他已通过题、以及项目库里早先运行已通过题的重合上限；`trajevo merge` 合并导出时用同一阈值剔除跨运行重复 |
| export | `max_tokens` 是 Harbor 线 Claude Code solver 的上下文窗口（在此处自动压缩，最小 100000），一次运行因此可能拆成多段；可选本地 tokenizer JSON 用于导出时核对长度 |

继续已有运行时允许调整 `paseo.max_runs`、`sessions.max_running/poll_s`、`harbor.timeout_s/concurrency`、`harness.timeout_s/concurrency`、`assignments` 和 `budget`；模型、endpoint、导出这类决定产出的设置变了要 `trajevo fork`。运行中的并发以 `load.json` 为准，配置只给初始值。

`options` 留给原生实现的高级参数；不要通过 options 注入真实 key，使用 endpoints。`roles.<role>.options.env` 可设置该角色的非连接环境变量，例如 `CLAUDE_CODE_EFFORT_LEVEL: low`；`options.thinking` 对应 Paseo 的 `--thinking`。judge 的 harness 字段不决定 RewardKit judge 的类型；用 `roles.judge.options.judge` 设置 RewardKit 模型字符串或 agent judge。

Windows 的非标准安装可直接配置 `paseo.command: ['C:/Program Files/nodejs/node.exe', 'C:/tools/paseo/bin/paseo']`，参数按 argv 传递。该路径是示例，替换为实际安装位置。

推理内容：自建线走 OpenAI 格式时，上游返回的 `reasoning_content` 会写进导出的 assistant 消息。Harbor 线的 Claude Code solver 走 Anthropic 格式，有的上游在这个格式下不返回推理。

真实 key 只进入网关；总控、出题会话、solver 和验证端拿到的是按角色和记录 ID 限定的网关令牌。`run.json` 只保存脱敏配置；`private/` 有令牌和网关配置，`references/` 有原题，`evidence/model-calls/` 和 `logs/model-calls/` 有完整的模型上下文。不要发布整个运行目录，分享数据用 `export/`。
