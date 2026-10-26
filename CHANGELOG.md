# Changelog

## [0.2.0] - 2026-10-23

### Features
- **隔离**：rollout 和每次 Teacher 调用都在 `sandbox_root` 下的临时目录里运行，只放各自的输入，结束后只拷回约定的输出。Student 读不到 rubric、强模型的解和其他 rollout；env_builder 改不了 rubric，也伪造不了 `status.json`。rollout 和 `setup.sh` 只拿到最小的环境变量集合。
- **留出集产物移出 run_root**：写到 `eval.heldout_out_dir`，`report.json` 只保留汇总，另外记录题目列表、错误数、实际服务的模型 id，以及两轮是否可比。
- **区分基础设施故障和模型失败**：rollout 状态分为 `ok` / `timeout` / `cli_failed` / `setup_failed` / `infra_error`。`infra_error` 不缓存、不判分；Judge 或强模型不可用时不会写入"不可解"；故障比例过高时阶段中止。
- **gateway**：记录上游错误（502）、流内 error 事件和客户端断开；客户端断开后停止向上游读取；上游读超时；按 rollout 跟踪处理中的请求，CLI 退出后等它们写完日志；文件 IO 移出事件循环；重复的 rollout key 直接报错。
- **压缩识别**：只看模型上一轮之后新加入的 user 消息；去掉 "compact" 这个单词标记；摘要至少 20 个字符才用来判断后续链。
- **导出过滤**：每段记录 `issues`（截断、空回复、非法工具参数、没解析出来的工具调用），整个 rollout 还会检查是否停在没有执行结果的工具调用上。只有 `exportable` 的通过 rollout 才会被选中。
- **32K 窗口**：harness 新增 `context_window` / `compact_at_tokens`；export 新增 `max_tokens`（HF tokenizer 精确计算，或按字符估算），丢弃超长的段并计数。
- **泄漏过滤**：Jaccard 改为 8 词 shingle 的包含率，测评题的 instruction 和 rubric 分别建索引；新任务的 rubric 和 workspace 文本也纳入比较；检测与测评 workspace 完全相同的文件。
- **阶段管理**：单项失败超过 `max_error_ratio` 时不标记完成，CLI 退出码为 1；检查前置阶段；`--force` 使后续阶段失效。
- **其他**：
  - 写 stdin 纳入超时；进程退出后也清理整个进程组；Teacher 输出合格后，即使超时也不再重试。
  - 每个 rubric 至少一个 critical 条目；Grade 不允许重复判决同一条目；Judge prompt 把 workspace 和 transcript 内容视为不可信。
  - id 被清洗或截断时加 hash 后缀，避免冲突。
  - `copy_tree` 不跟随符号链接。
  - `train_cmd` 改用 `string.Template`，路径做 shell 转义，记录返回码。
  - 配置校验会拒绝 v1 还解析不了的 harness 协议。

- **第二轮审查后的修正**（对第一轮修复结果做的验证审查，Skeptic 视角）：
  - `infra_error` / `setup_failed` 最多重试 `rollout.max_retries` 次，之后标为 `abandoned`；4xx 归为 agent 失败，不再无限重试；CLI 退出后日志没写完也算 `infra_error`。
  - `setup.sh` 可以拿到代理和包镜像变量（`rollout.setup_env_passthrough`），agent 本身拿不到；rollout 的 `HOME` 指向空的临时目录。
  - 临时目录的父目录设为 `0711` 权限，目录名带 32 位十六进制随机串；运行开始时清理残留目录；SIGTERM 会先取消任务再退出，保证清理；`sandbox_root` 不能和留出集目录重叠。
  - rollout key 绑定 endpoint；Teacher 输出不能包含符号链接。
  - 历史中的每一轮 assistant 回复都要检查；流没有结束标记、子 agent 停在未执行的工具调用上，都算问题；独立压缩调用要等后面的链引用了它的摘要才确认；system/developer 消息里的压缩提示也能识别；放宽"没解析出来的工具调用"的匹配，减少误报。
  - 泄漏过滤：`setup.sh` 纳入检查，单个文件扫描上限提到 2MB，文本文件统一格式后再比较哈希，跳过不足一个 shingle 的测评文本；`status.json` 中隐去留出集题名。
  - eval 失败过多时不写 `report.json`，并按 k 计算错误数；forced eval 会丢弃已有的 rollout，重新测；`train_cmd` 对同一份导出只执行一次。
  - validator 的结论会缓存；强模型的多次尝试中有一次抛异常时，会等其他尝试结束后再报错，不会丢下它们不管；curate 统计没有判分的尝试数（`n_ungraded`）；估算 token 时把 CJK 字符按约每字 1 token 计。

### Design Rationale
- 对抗审查（3 个 claude-code 实例，Skeptic / Architect / Minimalist）一致指出：留出集泄漏、Student 能读到答案、基础设施故障被当成模型失败并永久缓存，这三点会让数据和测评结果都不可信，所以列为 P0。
- 隔离只做到"敏感文件不在 agent 顺手能读到的路径上"。真正防住读取要靠容器或 bwrap，代码里提供了模板，没有强制使用。
- 包含率不受填充文字稀释，比 Jaccard 更适合判断"测评题是否被抄进了新任务"。
- 阶段标记保留，改成按错误比例控制，而不是删掉；`--force` 不清理单项缓存，避免误删昂贵的结果。

### Notes & Caveats
- 仍需容器或 bwrap 才能真正防住读取：同一用户的 agent 只要知道确切路径，仍能读到别的临时目录和 run_root。
- 配置变更：`leakage.max_jaccard` 改为 `max_containment`（默认 0.3），`ngram` 改为按词计（默认 8）；`HarnessConfig.autocompact` 删除，改为 `context_window` / `compact_at_tokens`；新增 `sandbox_root`、`eval.heldout_out_dir`、`export.*`、`gateway.read_timeout_s`、`max_error_ratio`、`CliTemplate.protocol`。
- `train_cmd` 的占位符从 `{sft_path}` 改为 `$sft_path`。
- dryrun 的输出目录结构改为 `runs_dryrun/{runs,heldout_runs,sandbox,pool}`。
- codex 的 `model_context_window` / `model_auto_compact_token_limit` 键名要在 Phase 0 确认。

## [0.1.0] - 2026-10-22

### Features
- Rubric-first 任务构建：Designer 写 rubric，EnvBuilder 由 rubric 反向生成 instruction 和 workspace，Validator 检查一致性，强模型实际做一遍验证可解性。
- 所有 Teacher 角色（feedback / designer / env_builder / validator / judge）都直接调用 claude / codex CLI，彼此通过文件约定交互，编排器只做文件存在性检查和 schema 校验，失败时会带上问题描述重试。
- 日志 gateway（aiohttp 反向代理）：按 rollout 记录完整请求和拼合后的流式响应。
- 调用链切分：支持 harness 原生压缩（原地压缩、独立压缩调用、压缩后续链）、并行子 agent、辅助调用过滤，也能容忍 harness 改写历史。
- 按通过率路由（p=0 用强模型兜底；p=1 视为太简单），导出 SFT 数据、偏好对，并维护跨轮累积池。
- 测评拆成诊断集和留出集；用 n-gram 相似度过滤和测评题太像的新任务；heldout 的内容不会进入任何 Teacher 能访问的目录。
- 阶段幂等、支持断点续跑；`trajevo run|status|gateway|segments` 命令。
- Phase 0 验证脚本（codex / claude 经过 gateway 驱动本地模型、日志检查）。

### Design Rationale
- 轨迹从 gateway 获取，而不是解析 CLI 日志：gateway 记录的是模型实际看到的输入（system prompt + tools + 历史），不依赖具体 harness，也不需要为每个 CLI 写解析代码。
- 保留 harness 原生压缩：部署时同样会压缩，Student 应该学会压缩之后怎么继续；关掉压缩还会让长任务失败。
- 用强模型的通过轨迹作为 pass@k=0 时的兜底：强模型跑在同一个 harness 里，轨迹格式和 Student 一致。
- Judge 在副本上工作，并要求每条判决写证据，以防 agent 只是声称完成了任务。

### Notes & Caveats
- 当前只支持 OpenAI chat 协议；claude-code（Anthropic 协议）和 codex 的 responses 协议，要在 Phase 0 确认之后再加转换器。
- `configs/default.yaml` 中 codex 自定义 provider 的配置键和 claude 的参数，要在 Phase 0 用实际安装的版本验证。
- 多轮对话（User Simulator）放到 v2。
