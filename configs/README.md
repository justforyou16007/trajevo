# 配置参考

直接编辑并使用 `configs/default.yaml`。它是主流程配置，不要求先复制；需要保留多组实验设置时才另存副本。
将 `configs/exec.example.yaml` 复制为 `configs/exec.yaml`，配置执行方端点；后者默认被 Git 忽略。
执行侧在本地 exec.yaml 的 `endpoints.<name>.api_key` 直接填写 key，各端点彼此独立。
宿主反馈/采集使用主配置的 `agents.settings.env` 或终端环境变量，不与执行侧共享凭证配置。
默认模型为 `deepseek-v4.1-flash-1017`，可替换为适配器支持的其他模型。

设置当前终端的端点/凭证、准备镜像后，执行 `trajevo data --config configs/default.yaml --source datasets/`。
路径可指向原始文件或目录；agent 按 feedback skill 分析，无需预先整理来源说明文件或提供提示词。
该入口自动衔接反馈、原题提取、出题、校准和导出。

## 路径规则

所有**宿主文件路径**均相对启动命令时的工作目录解析，包括主配置路径、输入输出、prompts、skills、执行配置中的 scratch_root、docker.copy_in 的源路径和自定义基础镜像 Dockerfile 路径。
绝对路径保持不变，`~` 在配置的路径字段中展开。移动 YAML 文件不会改变相对路径的基准。

默认配置假定从仓库根目录启动：

| 配置值或命令参数 | 实际位置 |
|---|---|
| `run_root: runs` | `<启动目录>/runs/` |
| `prompts_dir: prompts` | `<启动目录>/prompts/` |
| `feedback: runs/feedback/feedback.md` | `<启动目录>/runs/feedback/feedback.md` |
| `benchmark_texts_dir: benchmark_texts` | `<启动目录>/benchmark_texts/` |
| `skills/feedback` | `<启动目录>/skills/feedback/` |
| CLI `--out runs/feedback/feedback.md` | `<启动目录>/runs/feedback/feedback.md` |

执行器会进入临时目录，但宿主工作进程仍沿用首次启动的路径基准。`executor.config` 也按该基准解析。
可选 command 仅用于替换 Claude Code 程序或兼容包装器；其中的文件路径应使用绝对路径或对应容器路径。
容器路径如 `/workspace`、`/home/agent` 按容器文件系统解释；裸命令名如 `claude` 通过 PATH 查找。

## 主配置：路径与模型

| 字段 | 作用 |
|---|---|
| `run_root` | 一次生成工作的持久目录，直接保存 feedback/、scenarios/、export/；新工作使用新目录，继续已有工作加 --resume |
| `prompts_dir` | 作者会话模板目录；当前读取 `author.md`，不包含 benchmark 原题 |
| `feedback` | data 使用的场景反馈；缺失时可以先根据评测或目标说明生成 |
| `results_dir` | 可选的外部评测结果，供反馈分析；不是本项目的导出位置；CLI `--results` 优先 |
| `benchmark_texts_dir` | 宿主原题查重库，递归读取每个 txt；必须在 run_root 之外；出题前须有可检查文本 |
| `sandbox_root` | 本地反馈/采集的临时父目录，默认 `<系统临时目录>/trajevo-sandbox`；须在仓库和 run_root 之外 |
| `model` | 全局默认模型，用于未覆盖的反馈、采集、作者、求解和模拟用户调用 |
| `runtime` | 可选的本次作者会话补充要求，不是运行镜像名或路径 |
| `harness.author_model` | 作者模型覆盖；null 时继承 author 角色或全局模型 |
| `harness.solve_model` | solver 模型覆盖；null 时继承全局模型 |
| `harness.author_settings` | 合并进作者会话的 CLI settings |

`agents.roles.<role>.model` 可覆盖反馈/采集等角色的模型。执行配置的 endpoint.model 可以进一步固定服务端模型。

## 主配置：角色与执行

| 字段 | 作用 |
|---|---|
| `agents.command` | 可选程序前缀，默认 [claude]；协议参数由代码拼接，通常无需配置 |
| `agents.settings` | 宿主会话的基础 CLI settings；容器模型端点另由执行配置提供 |
| `agents.env_passthrough` | 允许传给宿主 CLI 的环境变量名，如端点与凭证变量 |
| `agents.roles.<role>.skills` | 该角色安装的 skill 目录列表，均相对启动目录 |
| `agents.roles.<role>.timeout_s` | 单个宿主角色会话的秒数上限；容器作者受 hub 总时限控制 |
| `agents.roles.<role>.env_passthrough` | 该角色额外需要的环境变量，如采集代理和来源访问 token |
| `executor.backend` | 内置 docker 或可信 local 后端；自动生成 solver、参考解、verifier 和作者启动命令 |
| `executor.config` | 执行配置文件路径，默认 configs/exec.yaml，相对启动目录 |
| `executor.harness` | 选择执行配置中的 harnesses 条目，默认 default |
| `executor.timeout_s` | 一次执行命令的外层超时，单位秒 |
| `executor.env_passthrough` | 后端工作进程额外需要的宿主环境变量名；端点 key 直接从 exec.yaml 读取 |
| `execution.infra_retries` | 基础设施或 verifier 运行失败的重试预算，不把正常答错当故障重试 |
| `execution.verify_parallel` | 全局 verifier 并发上限 |

## 主配置：生产目标与预算

| 字段 | 作用 |
|---|---|
| `hub.target_trajectories` | 全局合格 SFT 条目目标；默认 16，按最终 sft.jsonl 的行数计；null 时改用任务数目标 |
| `hub.tasks_per_scenario` | 仅当轨迹目标为 null 时生效：每个场景接受的任务数目标 |
| `hub.scenarios_in_parallel` | 同时运行的作者场景数 |
| `hub.max_containers` | 场景间共享的任务执行/检查并发上限 |
| `hub.bootstrap_tasks` | 作者在扩展采集前应先校准的小批题目数 |
| `hub.max_tasks_per_scenario` | 每个场景可提交校准的不同题目数量上限 |
| `hub.max_rounds` | 每道题首次校准后的修订次数，例如 2 对应 r0/r1/r2 |
| `hub.scenario_timeout_s` | 一个场景作者的总时限，包含重启会话 |
| `hub.session_restarts` | 总时限内允许的额外作者会话数 |
| `hub.env_passthrough` | 作者环境网关所需的宿主环境变量 |
| `hub.bind_host` | 宿主检查/校准服务监听地址；须能由作者容器访问 |
| `hub.local_session` | 可信测试开关；true 时可在本机执行作者，缺少文件系统隔离 |

目标按通过验证、轨迹干净、长度合格且属于已接受任务的训练条目计，不统计失败尝试或 oracle/nop。
压缩与子会话可能使一次求解产生多个 SFT 条目。达到全局目标后停止新增校准；并发中已启动的执行会完成，
原始证据均保留，最终 SFT 截取到目标数量。题目、修订或时间预算先耗尽时，导出已有结果并报告缺口，data 返回退出码 1。

总目标按选中的业务场景均分为软预期，余数按反馈顺序分配，例如 10 条、3 个场景对应 4/3/3。
作者提示词和 status 提供本场景 expected_trajectories、n_trajectories 与 remaining_expected_trajectories。
预期达成后不再重启该场景会话，但不限制已启动会话的校准提交，也不降低质量要求。
导出按场景交替选取，某场景产出不足时允许其他场景补足总数；场景内部保留原有顺序。
summary.json 的 scenarios 单列预期、可用数量、实际 n_sft、缺口与超出量；scenario_expectations_reached 表示各场景是否达到预期。
全局条数和质量是硬检查，场景预期是软目标，分布偏差单独报告，不改变全局成功判定。

## 主配置：质量与导出

| 字段 | 作用 |
|---|---|
| `calibrate.attempts` | 每道题每轮 solver 采样数，不含参考解和 nop |
| `calibrate.low` / `high` | 接受题目的严格通过率区间，含端点；只描述配置的 solver 模型 |
| `calibrate.parallel` | 单场景校准工作的并发上限 |
| `leakage.benchmark_labels` | 当前数据集名称/别名列表；检查场景标题和任务文件，大小写、空格、连字符、下划线不敏感 |
| `leakage.ngram` | 文本分片长度；拉丁文字按词、中日韩文字按字符 |
| `leakage.max_containment` | 可接受的原题包含率上限；另有长片段复制与私有答案检查 |
| `export.max_tokens` | 单条训练样本最大 token 数；null 关闭长度限制 |
| `export.tokenizer` | 可选 tokenizer 本地路径或模型名，需安装 transformers；null 使用字符估算 |
| `export.compaction_markers` | CLI 上下文压缩提示词特征，用于还原训练片段 |
| `export.pairs` | 是否同时导出偏好对 |

目标范围由 `--source` 输入和评测材料决定；名称检查只读取配置，不内置数据集名单。
例如可设置 `benchmark_labels: ["ReferenceSuite", "Reference Suite"]`。空列表只关闭名称检查，原题文本和私有内容检查仍运行。

## 执行配置：exec.yaml

| 字段 | 作用 |
|---|---|
| `endpoints.<name>.upstream` | 模型 API 基地址，替换模板中的保留示例域名，不附加 /v1；使用适配器支持的协议 |
| `endpoints.<name>.api_key` | 该端点的 key，直接填写在本地 exec.yaml；null 表示无需认证，不继承客户端或宿主 settings 的 key |
| `endpoints.<name>.auth_header` | bearer、x-api-key 或 both，按服务端要求选择 |
| `harnesses.<name>.endpoint` | 做题模型使用的 endpoint 名称 |
| `harnesses.<name>.command` | 可选 Claude Code 程序前缀，默认 [claude]；settings、MCP、resume 参数由适配器生成 |
| `harnesses.<name>.timeout_s` | 整个求解对话的时限 |
| `sim.endpoint` | 模拟用户使用的模型 endpoint |
| `sim.done_marker` | 模拟用户表示对话完成的标记 |
| `docker.default_base` | 默认的已批准运行镜像 |
| `docker.bases` | 允许的基础镜像名到宿主 Dockerfile 路径的映射；缺省使用随项目提供的公共镜像定义 |
| `docker.workdir_prefix` | 容器内任务工作区父目录，不是宿主输出目录 |
| `docker.cpus` / `memory` | 单个做题容器的 CPU/内存限制 |
| `docker.copy_in` | 可选宿主文件到容器路径的映射，源路径相对启动目录 |
| `scratch_root` | 执行方的临时文件父目录，默认 `<系统临时目录>/trajevo-exec` |
| `env.*` | 作者容器设置，如资源限制、模型 endpoint、网关监听地址和 CLI settings |

`harnesses.<name>.endpoint` 选择 solver 的端点，`env.endpoint` 选择作者端点（默认 main），`sim.endpoint` 选择模拟用户端点。
各 endpoint 可以有不同的 upstream、api_key 和 model；网关按选定端点注入凭证，容器只看到占位 key。
首轮不传 resume；后续轮次使用已有 session_id。任务没有 MCP 时不写入或传递 MCP 配置，始终禁止隐式加载其他 MCP。
旧的 argv、resume_argv 和主配置中的完整命令模板不再作为配置字段。

Docker 镜像、作者容器和求解容器的详细契约见 [环境保存与复用](../docs/environments.md)。
