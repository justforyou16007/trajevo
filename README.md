# TrajEvo

简体中文 | [English](README.en.md)

TrajEvo 根据业务需求、参考材料、评测结果或历史统计，生产 agent 训练任务与执行轨迹。Agent 自行理解输入和设计任务，不绑定固定数据集。
模型通过 skills 探索业务场景、设计环境与任务，并根据校准报告修订；宿主负责污染检查、隔离执行、快照、重试与导出。

```text
场景反馈 → skills 出题与环境生成 → 检查 → 校准与修订 → 任务和轨迹导出
```

支持单轮、模拟用户多轮、文件任务与纯工具任务；材料采集按需进行。

## 快速开始

需要 Python 3.11+、Docker 和宿主可用的 Claude Code CLI。以下命令从仓库根目录执行，Python 环境需已激活。

```bash
python -m pip install -e ".[dev]"
```

### 配置

直接编辑 [configs/default.yaml](configs/default.yaml)，不必复制。需要保存多组实验设置时可以另存副本。
将 [configs/exec.example.yaml](configs/exec.example.yaml) 复制为 `configs/exec.yaml`，配置自己的模型端点；该本地文件默认被 Git 忽略。
主配置用 `executor.backend: docker` 和 `executor.config: configs/exec.yaml` 选择执行方式；CLI、MCP 和续轮参数由代码按需生成。

默认模型是 **deepseek-v4.1-flash-1017**，角色和 solver 可分别覆盖。实际模型由端点提供，Claude Code 是调用它的 harness。
宿主反馈 CLI 通过环境变量取得端点和凭证；执行侧由 exec.yaml 配置网关：

| 设置 | 用途 |
|---|---|
| `ANTHROPIC_BASE_URL` | 宿主 CLI 使用的兼容 API 基地址 |
| `ANTHROPIC_AUTH_TOKEN` | 宿主反馈/采集 CLI 的凭证 |
| `endpoints.main.upstream` | exec.yaml 中的模型端点，替换保留的示例域名 |
| `endpoints.main.api_key` | 执行网关直接读取的 key，与宿主 CLI 凭证独立 |
| `model` / `harness.solve_model` | 全局模型与可选 solver 覆盖 |
| `hub.target_trajectories` | 全局合格 SFT 条目目标，默认 16 |
| `leakage.benchmark_labels` | 本次数据集名称/别名，用于名称检查，默认空列表 |

在本地 exec.yaml 中直接填写各 endpoint 的 api_key；作者、solver、模拟用户可以分别选择不同端点与 key。
真实 key 只由宿主网关读取，容器内的 settings 使用占位凭证；exec.yaml 默认被 Git 忽略。

宿主反馈/采集另由主配置的 agents.settings.env 或当前终端环境变量提供端点与凭证，可与执行侧完全不同。
使用终端变量时，替换下面的地址并输入宿主 CLI 的 key：

PowerShell：

```powershell
$env:ANTHROPIC_BASE_URL = "https://model-endpoint.example"
$env:ANTHROPIC_AUTH_TOKEN = [System.Net.NetworkCredential]::new("", (Read-Host "API token" -AsSecureString)).Password
```

Bash：

```bash
export ANTHROPIC_BASE_URL="https://model-endpoint.example"
read -rsp "API token: " ANTHROPIC_AUTH_TOKEN
export ANTHROPIC_AUTH_TOKEN
```

**所有宿主路径相对启动命令的工作目录解析。** 命令的 `--out runs/demo` 写到启动目录的 runs/demo/；
`prompts_dir: prompts` 从启动目录的 prompts/ 读取作者模板。YAML 放在哪个目录不改变这个基准。
默认配置假定在仓库根目录启动；完整字段解释见 [配置参考](configs/README.md)。

### 准备公共镜像

```bash
python skills/exec-docker/scripts/run_docker.py images --config configs/exec.yaml
```

公共运行镜像和作者镜像复用预装的 Claude Code、Codex CLI、Python、Node.js、Git、编译工具及 Reward Kit。
任务从 `trajevo-runtime:24.04` 派生，在构建时增加专属依赖。执行前须准备镜像，不在每次任务内重新安装公共工具。
Codex CLI 已预装，但原生 Codex harness 适配尚未完成；当前使用 Claude Code 执行适配器。
本地镜像复用使用 Docker 的 `docker` driver；Linux 上还需配置容器可达的宿主网关地址。

### 从零运行完整链路

完成配置和镜像准备后，用 --prompt 描述目标。它可以只包含一个路径，也可以混合业务需求、多个路径和链接：

```bash
trajevo data --config configs/default.yaml --prompt "datasets/" --out runs/demo
```

该命令在一个反馈会话中探索输入、划分场景，再运行作者、检查任务、验证与修订，最后导出任务和合格轨迹。
例如也可以写 `--prompt "设计采购审批和订单售后任务，重点覆盖权限和政策边界，参考 materials/"`。无需预先整理来源模板或按输入类型选择参数。
相对路径以命令执行目录为基准；单独提供一个已有路径时，宿主还会复制到反馈会话中。混合文本中的路径和链接由反馈 agent 自行读取。
原始输入和原题库不传给作者或做题模型；作者接收反馈中的场景分析。来源名称检查由 `leakage.benchmark_labels` 配置。

默认目标为 16 条合格 SFT，反馈、查重库、日志和数据产物统一保存在 `--out` 指定的 runs/demo/ 中。
有评测原题时提取查重库；纯业务需求允许没有原题库，并记录外部原题检查不适用的原因。配置标签和私有答案检查仍运行，原题获取或提取失败不会自动降级为“不适用”。
已准备的输入由 inputs.json 记录请求、执行目录、查重范围及原题库摘要。data 可以直接复用；改变请求时使用新的 --out，避免静默忽略新要求。

### 先准备反馈与原题查重库

也可以逐步执行，以便在出题前查看反馈；评测结果和历史统计的路径也写在 --prompt 中：

```bash
trajevo feedback --config configs/default.yaml --prompt "datasets/" --out runs/demo
```

同一会话准备 feedback.md、查重适用范围说明，以及适用时的原题文本。检查通过后统一发布到 --out；逐次日志保留在 feedback.runs/。
CLI 输出会列出路径、提取数量和查重范围。不要求事先已有查重库；输出目录须与原始输入分开。

### 出题、校准与导出

```bash
trajevo data --config configs/default.yaml --out runs/demo
```

每个场景运行一个作者会话，按需使用 create-task/rewardkit 等 skills 生成任务、环境、参考解和 verifier，再按报告修订。作者自行选择交互、skills/MCP、素材采集和任务变化，遵循用户明确要求。
目标按最终合格 sft.jsonl 的条目数计：必须来自接受任务、严格通过、轨迹干净且长度合格。
修订次数、时间预算和可选的任务数上限仍由宿主控制。默认不设每场景题数上限，避免限制单场景的轨迹目标；预算先耗尽时保留结果并报告缺口。

一个 `--out` 目录对应一次生成工作；启动新工作时指定新目录。继续已有工作需显式执行 `trajevo data --config configs/default.yaml --out runs/demo --resume`，复用任务、快照和校准缓存。
恢复要求反馈、场景选择及输入记录保持一致，原题库缺失或变化会报错。改变模型或数据版本时也应使用新的输出目录。`--scenarios 1,3` 可以选择场景，恢复时沿用相同选择。

## 输出与复用

上面命令的持久产物都位于 --out 指定的目录，配置文件不指定输出位置：

```text
runs/demo/
  feedback.md                      当前反馈
  inputs.json                      请求与查重范围记录
  benchmark_texts/                 适用时的宿主原题查重库
  feedback.runs/<attempt>/          分次反馈与日志
  data.json                        本批工作记录
  scenarios/sNN/                   作者工作区、每轮快照、状态和校准证据
  export/
    tasks/                         接受的完整任务与环境源文件
    sft.jsonl                      合格训练条目
    rollouts.jsonl                 已评分的校准尝试，含失败尝试
    stats.json                     任务和 solver 校准统计
    summary.json                   目标、实际数量、缺口与过滤统计
    pairs.jsonl                    可选偏好对
```

环境内容会保存：Dockerfile、初始输入、skills、MCP 服务源码与数据都在工作区、快照和接受任务导出中。
每次执行后的工作区与 MCP 状态另存于尝试结果。可复制导出的任务到新批次继续拓展；Docker 镜像本身只是缓存，不会自动打包。
见 [目录与恢复运行](docs/repository-layout.md) 和 [环境保存与复用](docs/environments.md)。

summary.json 的 target_reached / remaining_trajectories 表示目标完成情况。并发执行可能产生余量，原始证据保留，SFT 最多导出目标条数。
反馈 agent 可以根据用户偏好给出每个场景的软预期；没有指定时均分，近似数量按总目标归一化。作者可查看本场景进度，导出优先满足分布，产出不足时允许其他场景补足。
scenario_expectations_reached 单独报告场景覆盖；总量达标时仍可能存在场景缺口，场景预期不会放宽质量要求。
一次求解可能因压缩或子会话形成多个 SFT 条目。stats.json 不是正式数据集评测成绩，solver 校准通过率也不等同于 student 准确率。
CLI 费用为估算，超时调用也可能计费。

## 反馈与任务契约

反馈直接由一个探索会话产出，没有独立提取阶段或必填能力表。用 `## 业务情境` 分场景，语言不限，单个场景可直接写正文。
正文允许来源名称和链接；作者要另造实例、数据、工具和答案。交互与 skills/MCP 等设计要求用自然语言表达，不依赖固定表格。
详见 [反馈说明](docs/feedback.md)。

任务采用 Harbor 布局：task.toml、instruction.md、environment/、solution/solve.sh、tests/test.sh 和多轮任务可选的私有 user_sim.md。
同一 verifier 用于参考解、nop 和 solver，并原样导出。部分分与严格 passed 分开，nop 只作诊断；参考解必须通过，至少一次 solver 严格通过才能接受任务。
默认 solver 采样 1 次、不筛难度；需要估计难度时增加 calibrate.attempts，并可设置 low/high 通过率边界。这描述配置的 solver，不代表 student 精度。
支持程序化验证与 Reward Kit 模型评判，依赖须在构建时安装。MCP/对话需要 TrajEvo 运行适配，不能仅凭目录布局假定独立 Harbor 可直接运行。

最终任务检查原题重合、长片段复制、配置标签和私有答案。做题模型不接收 tests、参考解或私有用户目标；MCP 文件单独隔离。
这些措施不能证明语义新颖性或排除结构性过拟合，需要独立场景评测。可信本地测试开关不提供容器文件系统隔离。

## 文档与验证

| 文档 | 内容 |
|---|---|
| [配置参考](configs/README.md) | 路径、模型、目标、预算、执行和质量字段 |
| [Skills 索引](skills/README.md) | 模型技能与执行组件职责 |
| [作者指南](skills/author-task/SKILL.md) | Harbor 文件、verifier 和运行契约 |
| [上游来源](skills/harbor-upstream.json) | 固定技能版本与许可证 |

```bash
python -m pytest -q
```

测试包含假模型完整流程及真实 Docker/verifier 集成，Docker 测试需要已准备的镜像。
其他命令见 `trajevo --help`。命令结果为 JSON：0 表示完成，1 表示检查失败或配置的轨迹目标未达成，2 表示配置/工具错误。
