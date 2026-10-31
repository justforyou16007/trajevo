# TrajEvo

简体中文 | [English](README.en.md)

TrajEvo 根据评测结果、数据集说明和历史统计，生产 agent 训练任务与执行轨迹。目标范围由输入材料指定，不绑定固定数据集。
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

**所有宿主路径相对启动命令的工作目录解析。** 默认 `run_root: runs` 写到启动目录的 runs/；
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

完成配置和镜像准备后，直接提供数据集文件或目录路径。Agent 按 feedback skill 自行识别格式和分析范围：

```bash
trajevo data --config configs/default.yaml --source datasets/
```

该命令依次生成反馈与原题查重库，运行各场景作者，检查任务、校准与修订，最后导出任务和合格轨迹。
`--source` 可指向 JSON、JSONL、CSV 等原始文件或含多个数据集的目录；来源目录已有的说明也会一并读取，无需另写说明文件。
来源名称检查由 default.yaml 的 `leakage.benchmark_labels` 配置。原始输入只提供给反馈会话，不传给作者或做题模型。

默认目标为 16 条合格 SFT，输出在 runs/，新提取的查重文本在 benchmark_texts/。
如果 feedback 已存在，data 会直接使用它；要重新体验完整链路，使用全新检出，或给 run_root、feedback、benchmark_texts_dir 分别设置新的路径。

### 先准备反馈与原题查重库

也可以逐步执行，以便在出题前查看反馈；已有评测结果可以通过 --results 提供：

```bash
trajevo feedback --config configs/default.yaml --source datasets/
```

同一会话同时准备反馈和原题查重库，分别保存到配置的 feedback 与 benchmark_texts_dir；无需再传输出参数。
CLI 输出会列出实际路径和提取的题面数量。两项都通过检查后才发布；已有评测可传 --results 或设置 results_dir。
不要求事先已有查重库。benchmark_texts_dir 必须位于 run_root 之外，与原始输入目录分开。
目标名称不内置在代码中；空 benchmark_labels 只关闭名称检查，原题相似度与私有内容检查仍运行。

### 出题、校准与导出

```bash
trajevo data --config configs/default.yaml
```

每个场景运行一个作者会话，调用 create-task/rewardkit 等 skills 生成任务、环境、参考解和 verifier，再按报告修订。
目标按最终合格 sft.jsonl 的条目数计：必须来自接受任务、严格通过、轨迹干净且长度合格。
任务数、修订次数和时间预算仍是上限；预算先耗尽时保留结果并报告缺口，不把数量不足视为目标完成。

一个 `run_root` 对应一次生成工作；启动新工作时设置新的目录。继续已有工作需显式执行 `trajevo data --config configs/default.yaml --resume`，复用任务、快照和校准缓存。
恢复要求反馈内容与场景选择保持一致；改变模型或数据版本时也应使用新的 run_root。`--scenarios 1,3` 可以选择场景，恢复时沿用相同选择。
更换 run_root 时同步调整 feedback 的路径；两个字段独立解析。

## 输出与复用

默认配置的持久产物都相对启动目录：

```text
benchmark_texts/                      宿主原题索引
runs/
  feedback/
    feedback.md                      当前反馈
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
总目标自动均分为每个业务场景的软预期，作者可查看本场景已产出与缺口。导出按场景交替选取，scenarios 统计最终保留的数量和偏差。
scenario_expectations_reached 单独报告场景覆盖；总量达标时仍可能存在场景缺口，场景预期不会放宽质量要求。
一次求解可能因压缩或子会话形成多个 SFT 条目。stats.json 不是正式数据集评测成绩，solver 校准通过率也不等同于 student 准确率。
CLI 费用为估算，超时调用也可能计费。

## 反馈与任务契约

反馈直接由一个探索会话产出，没有独立提取阶段或必填能力表。使用 `### 场景 N：业务情境` 标题，正文自由分析证据、约束和变化条件。
正文允许来源名称和链接；作者要另造实例、数据、工具和答案。精确的可选提示可以约束交互与 skills/MCP，未指定时由作者选择。
详见 [反馈说明](docs/feedback.md)。

任务采用 Harbor 布局：task.toml、instruction.md、environment/、solution/solve.sh、tests/test.sh 和多轮任务可选的私有 user_sim.md。
同一 verifier 用于参考解、nop 和 solver，并原样导出。部分分与严格 passed 分开，nop 只作诊断；参考解必须通过，solver 通过率须在配置区间。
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
