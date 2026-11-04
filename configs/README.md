# 配置

复制 `local.example.yaml` 为 Git 忽略的 `local.yaml`，填写 endpoint 地址与直接 key。
配置中没有输出目录；所有路径相对于命令执行目录，`--out` 决定生产根目录。

| 字段 | 用途 |
| --- | --- |
| model | 各角色默认模型 |
| endpoints | 服务地址、直接 api_key、认证头方式；可配置多个独立服务 |
| roles | desk/analysis/author/solver/user/judge 各自的 model、endpoint、harness、原生 options；desk（总控）和 analysis 使用宿主 CLI，desk 只支持 claude-code，不计入运行的配置身份 |
| paseo.max_runs | 同时在生产的运行数，默认 1；分析不受限。超出时总控继续或开始生产会被拒绝并说明原因 |
| paseo.command/home | 宿主已安装的 Paseo CLI argv（默认 [paseo]），以及可选的 Paseo home；复用其服务，不拥有或重启已有 daemon |
| desk.home/title | 总控目录（默认 `~/.trajevo/desk`，`trajevo setup` 写入，必须在 git 仓库之外）及其在 Paseo 里的项目名（默认 trajevo-desk）；不计入运行的配置身份 |
| paseo | 作者镜像（含 `trajevo-task`、`trajevo-notes`，默认 trajevo-author:0.15.0）、作者网页监听地址/端口、分析/作者的可选单轮超时和轮询间隔 |
| paseo.max_authors | 同时运行的作者容器数，默认 4。场景多于这个数时，其余场景排队；某个作者声明完成（或提醒次数用完）、没有待评估的提交也没有待收的消息后，它的容器停止，按方案顺序轮到下一个场景；之后有消息给它时再启动 |
| harbor.command/version | 宿主 Harbor 命令与严格固定版本 |
| harbor.environment | 原生 Harbor 环境设置，默认 Docker |
| harbor.gateway_host | 求解容器访问宿主网关的地址；Docker Desktop 默认 host.docker.internal |
| harbor.concurrency | 每个作者同时评估的提交数，默认 2，因而每个作者同时最多这么多套 Harbor 环境；每项提交内的试次顺序执行。总数最多为 `max_authors × concurrency` |
| harbor.attempts | 每项任务真实 solver 的采样次数，默认 1 |
| harbor.retries | 原生基础设施重试及独立 verifier 重评预算 |
| harbor.timeout_s | 单次宿主 Harbor 命令时限；默认 null，不限时 |
| harbor.approved_images | 任务允许使用的基础镜像与预构建镜像 |
| harbor.lint_ignore | 提交时 `harbor lint` 默认规则中要忽略的规则名；有发现即 invalid，不占提交数。替代隔离检查的规则（共享验证器、privileged、宿主挂载等）不可忽略 |
| harbor.review/review_rubric/review_ignore | 是否在付费试次前运行 `harbor check` 评审（默认开启）、可选 rubric 文件、忽略的评审项；未通过为 rejected |
| budget | 可选总生产时限；`revisions_per_task`（默认 5）是同一个任务首次检查后还能修订几次，用完后作者要另起新任务；`submissions` 是整轮检查过的修订数的可选总上限（默认不限）；`author_nudges` 是作者空闲且无待处理事项时的连续提醒次数（新提交清零），`analysis_retries` 是分析产出不合格时发回同一会话修正的次数（被模型服务错误打断的一轮不算产出，也不占这个次数）；格式错误与基础设施错误不占提交数 |
| leakage | 来源别名、文本重合阈值、私有材料保护参数 |
| export | `max_tokens` 是 solver 的上下文窗口：Claude Code 在此处自动压缩（最小 100000），一次运行因此拆成多段，每段一条 SFT 记录，计数仍按一次完整运行；可选本地 tokenizer JSON 用于导出时核对长度；偏好对开关 |

`--target` 由 `trajevo start` 给出，统计完整合格轨迹。不会默认要求 teacher 多轮通过率处于某个难度区间。
`paseo.timeout_s`、`harbor.timeout_s`、`budget.seconds` 均默认为 `null`，不因运行时长中断。
需要限时可填写正数秒；继续已有生产时允许调整这三个时间设置以及 `paseo.max_authors`、`paseo.max_runs`、`harbor.concurrency`、`budget.submissions`、`budget.revisions_per_task`，其余执行配置仍需一致（否则用 `--fork-from` 复用分析开新目录）。
修订次数和提醒次数预算仍有效，总控的停止或 CLI 的 `stop` 也始终可用。
Harbor 任务自身的 `task.toml` 仍决定原生阶段时限：生成任务默认不设置 solver 时限；
verifier 默认 600 秒，耗时检查可在任务中增大；环境构建、服务健康检查等基础设施超时仍有效。
不提供 tokenizer 时，导出不再按长度丢弃轨迹，长度由 solver 的压缩控制。
每个场景按方案分到目标条数；作者从 `request.json` 得知本场景要几条、需要几个通过的任务（目标 ÷ `harbor.attempts`，向上取整）。场景到量后不再评估它的提交，作者被释放。

作者与求解 CLI 由原生适配器按 harness 和任务内容拼接参数；MCP 与用户交互来自任务声明，没有通用 args 模板。
`options` 留给原生实现的高级参数；不要通过 options 注入真实 key，使用 endpoints。
`roles.<role>.options.env` 可设置该角色的非连接环境变量，例如 `CLAUDE_CODE_EFFORT_LEVEL: low` 控制 Claude Code 的思考投入。连接与 key 始终由 endpoints/网关管理。
分析/作者的 `options.thinking` 对应原生 Paseo `--thinking`；其余求解参数由 Harbor 原生适配器处理。
Windows 的非标准安装可直接配置 `paseo.command: ['C:/Program Files/nodejs/node.exe', 'C:/tools/paseo/bin/paseo']`，参数按 argv 传递，无需拼 shell 命令。该路径是示例，替换为实际安装位置。
judge 的 harness 字段不决定直接模型 judge 的类型；用 `roles.judge.options.judge` 设置 RewardKit 模型字符串或 agent judge。
`harbor check` 评审使用 judge 角色的 harness（claude-code 或 codex）、模型与 endpoint，经网关记录用量；rubric 默认是 Harbor 内置版本，相对路径以命令执行目录为基准。

真实 key 只进入专用网关配置，作者/求解/验证端获得按角色和记录 ID 限定的代理凭据。
`run.json` 仅保存脱敏配置，`private/` 仍包含敏感原始数据。不要发布整个输出目录。
