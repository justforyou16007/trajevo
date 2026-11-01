# 配置

复制 `local.example.yaml` 为 Git 忽略的 `local.yaml`，填写 endpoint 地址与直接 key。旧配置不兼容。
配置中没有输出目录；所有路径相对于命令执行目录，`--out` 决定生产根目录。

| 字段 | 用途 |
| --- | --- |
| model | 各角色默认模型 |
| endpoints | 服务地址、直接 api_key、认证头方式；可配置多个独立服务 |
| roles | analysis/author/solver/user/judge 各自的 model、endpoint、harness、原生 options |
| paseo | 作者镜像、网页监听地址/端口、会话超时和轮询间隔 |
| harbor.command/version | 宿主 Harbor 命令与严格固定版本 |
| harbor.environment | 原生 Harbor 环境设置，默认 Docker |
| harbor.gateway_host | 求解容器访问宿主网关的地址；Docker Desktop 默认 host.docker.internal |
| harbor.concurrency | 同时处理的任务提交数，每项原生试次顺序执行 |
| harbor.attempts | 每项任务真实 solver 的采样次数，默认 1 |
| harbor.retries | 原生基础设施重试及独立 verifier 重评预算 |
| harbor.timeout_s | 单次宿主 Harbor 命令超时 |
| harbor.approved_images | 任务允许使用的基础镜像与预构建镜像 |
| budget | 总生产时限、提交数、每场景作者会话次数上限 |
| leakage | 来源别名、文本重合阈值、私有材料保护参数 |
| export | 上下文长度上限、可选本地 tokenizer JSON、偏好对开关 |

`--target` 必须由生产命令给出，统计完整合格轨迹。不会默认要求 teacher 多轮通过率处于某个难度区间。
不提供 tokenizer 时，长度检查使用保守 UTF-8 字节上界，不宣称是准确 token 数。

作者与求解 CLI 由原生适配器按 harness 和任务内容拼接参数；MCP 与用户交互来自任务声明，没有通用 args 模板。
`options` 留给原生实现的高级参数；不要通过 options 注入真实 key，使用 endpoints。
`roles.<role>.options.env` 可设置该角色的非连接环境变量，例如 `CLAUDE_CODE_EFFORT_LEVEL: low` 控制 Claude Code 的思考投入。连接与 key 始终由 endpoints/网关管理。
judge 的 harness 字段不决定直接模型 judge 的类型；用 `roles.judge.options.judge` 设置 RewardKit 模型字符串或 agent judge。

真实 key 只进入专用网关配置，作者/求解/验证端获得按角色和记录 ID 限定的代理凭据。
`run.json` 仅保存脱敏配置，`private/` 仍包含敏感原始数据。不要发布整个输出目录。
