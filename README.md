# TrajEvo

简体中文 | [English](README.en.md)

TrajEvo 面向 **tau2-bench 与 AutomationBench** 生产 agent 训练任务和执行轨迹。模型通过 skills 分析业务场景、设计任务并根据校准结果修订；Python 负责污染检查、隔离执行、提交快照、重试和导出。

```text
场景反馈 → skills 出题 → 检查 → 校准 → 按报告修订 → 导出任务与轨迹
```

当前版本：**0.9.0**。支持单轮、模拟用户多轮、文件任务和纯工具任务；材料采集按需进行。SkillsBench 仅为格式参考，不属于目标测评。

## 快速开始

以下命令均从仓库根目录执行，Python 环境需已激活。

### 1. 准备环境与配置

- Python **3.11+**。
- Docker；已验证 Windows + Docker Desktop。本地镜像复用使用 `docker` driver 的 builder。
- 宿主可用的 Claude Code CLI 和模型凭证。反馈会话在宿主运行，容器中预装 CLI 不替代宿主配置。

```bash
python -m pip install -e ".[dev]"
```

复制两份配置模板：

| 模板 | 本地配置 | 用途 |
|---|---|---|
| `configs/default.yaml` | `configs/local.yaml` | 模型、角色 skills、输入路径、出题预算、校准和导出 |
| `configs/exec.example.yaml` | `configs/exec.yaml` | 模型端点、harness、模拟用户、镜像与容器资源 |

设置模型、端点和配置所引用的凭证环境变量。自定义模型端点时，宿主 CLI 与执行方需分别配置；只修改 exec.yaml 不会改变宿主反馈会话的端点。

主配置的相对路径以 **configs/ 所在位置**为基准；下面将工作数据放在仓库的同级目录 `../trajevo-work/`：

```yaml
# configs/local.yaml：修改模板中对应的字段，保留其他配置。
run_root: ../../trajevo-work/runs/demo
feedback: ../../trajevo-work/runs/demo/feedback.md
benchmark_texts_dir: ../../trajevo-work/benchmarks/task_texts
sandbox_root: ../../trajevo-work/cache/agents
results_dir: null
```

查重库必须位于 run_root 之外；sandbox_root 应位于代码仓库和 run_root 之外。更多设置见 [配置说明](configs/README.md)。原生 Linux Docker 还需把 `hub.bind_host`、执行配置中的 `docker.gateway_bind_host` 和 `env.gateway_bind_host` 设置为容器可达的宿主地址。

### 2. 预构建公共镜像

```bash
python skills/exec-docker/scripts/run_docker.py images --config configs/exec.yaml
```

该命令准备公共运行镜像及薄层作者镜像，预装 Claude Code **2.1.201**、Codex CLI **0.164.0**、Python、Node.js、Git、编译工具和 Reward Kit **0.2.0**。任务使用 `FROM trajevo-runtime:24.04`，只在构建任务镜像时添加任务专属依赖。

执行时要求公共镜像已准备好；不会现场安装缺失的公共工具。Codex CLI 已预装，**原生 Codex harness 适配尚未完成**；当前执行适配器使用 Claude Code。允许的基础镜像由宿主执行配置管理。

### 3. 生成场景反馈与查重文本

在仓库根目录准备 `benchmarks.md`，说明目标测评、来源或版本，以及希望分析的问题。也可以提供已有评测结果。

```bash
trajevo feedback --config configs/local.yaml --benchmarks benchmarks.md --texts-out ../trajevo-work/benchmarks/task_texts --out ../trajevo-work/runs/demo/feedback.md
```

`--texts-out` 用于首次准备 benchmark 逐题文本；已有可用查重库时可以省略。宿主递归索引 benchmark_texts_dir 下的 txt 文件。来源、版本和覆盖范围需要自行确认，文件数量不代表官方题量。

已有评测结果时，可用 `--results PATH`，或设置主配置的 results_dir。`--previous-stats`、`--previous-feedback` 可显式提供历史输入。单独生成反馈无需先有查重库，出题和独立采集则要求非空索引。

### 4. 出题、校准与导出

```bash
trajevo data --config configs/local.yaml --iter 1
```

此命令读取配置中的反馈，每个业务场景运行一个作者会话，完成出题、检查、校准及修订。可用 `--scenarios 1,3` 选择场景。反馈缺失时，可通过 `--benchmarks`、`--results` 或配置的 results_dir 等输入先生成反馈。

**`--iter` 是手动编号。** 相同 run_root 和编号会恢复已有状态；输入、模型或 benchmark 版本改变时应使用新的 run_root。程序不会自动进入下一轮、训练 student 或执行官方 benchmark。任务内的 r0/r1 是修订轮次，与顶层编号不同。

## 输出在哪里

使用上面的配置，主要持久产物位于：

```text
../trajevo-work/
├── benchmarks/task_texts/             宿主原题查重库
└── runs/demo/
    ├── feedback.md                   本次使用的反馈
    ├── feedback.runs/<attempt-id>/    逐次反馈、日志和结果记录
    └── iter-001/
        ├── data.json                 本次出题运行记录
        ├── scenarios/sNN/            工作区、快照、校准报告与会话记录
        └── export/
            ├── tasks/                接受的任务快照
            ├── sft.jsonl             严格通过且干净的训练片段
            ├── rollouts.jsonl        已评分的校准尝试，含失败尝试
            ├── stats.json            任务校准与生产统计
            └── summary.json          导出数量与筛选统计
```

启用 `export.pairs` 后还会生成 `pairs.jsonl`。SFT 只来自接受任务中的合格尝试，排除模拟用户调用。轨迹上下文从记录网关还原，包含压缩和子会话片段。

`stats.json` 不代表正式 benchmark 成绩；校准通过率属于配置的 solver 模型，不能直接当作目标 student 的准确率。反馈记录中的费用为 **CLI 估算**，不等同于服务商账单，超时调用也可能产生费用。

当前仍使用 iter-NNN 目录；run-id、显式 resume 和输入指纹核对属于待实现方案。现有临时目录也尚未统一到一个 cache 配置入口。见 [目录与运行语义](docs/repository-layout.md)。

## 场景反馈与任务约定

反馈由一个探索会话直接产出。每个场景用以下标题，正文自由分析证据、困难、规则和可变化条件：

```markdown
### 场景 1：月度报销的三单核对与差异处置

核对报销单、发票与公司卡流水，处理重复、缺票和跨月费用，并通知员工。
```

正文可包含测评名称、来源链接和失败案例。没有独立提取阶段或必填能力表；交互形式及是否提供 skills/MCP 仅在给出精确的可选交付提示时约束任务类型，未指定时由作者选择。没有 student 实测结果时，分析应区分假设与实测。

作者使用 [author-task](skills/author-task/SKILL.md)、[create-task](skills/create-task/SKILL.md) 和 [rewardkit](skills/rewardkit/SKILL.md)，直接生成 Harbor 布局：

```text
task/
├── task.toml
├── instruction.md
├── environment/
│   ├── Dockerfile
│   ├── workspace/           可选文件输入
│   ├── skills/              可选任务技能
│   └── mcp/                 可选工具服务与数据
├── solution/solve.sh
├── tests/test.sh
└── user_sim.md              多轮任务的私有用户说明
```

同一份 verifier 用于参考解、空做基线（nop）和 solver，并原样导出。部分分 score 与严格 passed 分开；参考解必须通过，solver 严格通过率须落在配置区间，nop 仅作诊断。支持程序化检查和经 Reward Kit 执行的模型评判，依赖需在构建时装好。

这是 Harbor 布局加 TrajEvo 的 MCP/对话运行适配。独立使用 `harbor run` 还需要对接相应输入，不能仅凭目录格式假定直接兼容。上游 skills 的固定版本和许可证见 [来源记录](skills/harbor-upstream.json)。

## 污染检查与隔离

- 对最终任务的指令、元数据、环境、tests、solution 和用户说明检查 benchmark 重合、长片段复制与标签；环境文件还检查复用和私有答案复制。
- benchmark 出处留在宿主反馈和日志中；生成任务的 task.toml 等文件不携带测评标签、原题标识或原题答案。
- 做题模型不接收 tests、参考解或私有模拟用户目标。MCP 服务文件单独隔离，作者通过宿主服务申请检查和校准。
- 任务执行没有普通互联网路由；模型调用通过记录网关。作者环境可以联网采集材料。

词面查重和权限隔离无法证明语义新颖性或消除结构性过拟合，需要独立场景评测验证泛化。`hub.local_session` 和 `execution.local_verifier` 是无文件系统隔离的可信测试选项。

## 验证与文档

```bash
python -m pytest -q
```

最新完整回归为 **144 项通过**，包含假模型完整流程与真实 Docker/verifier 集成。Docker 测试需要已准备的镜像；这不等同于全部路径都经过真实模型验收。Claude Code 复审因超时和接口错误尚未取得通过结论，详细记录见 [0.9 实现与验证](docs/implementation-0.9.md)。

| 文档 | 内容 |
|---|---|
| [配置说明](configs/README.md) | 两份配置、输入和相对路径规则 |
| [Skills 索引](skills/README.md) | 模型技能与执行组件的职责 |
| [目录与运行语义](docs/repository-layout.md) | 当前路径、历史产物和待实现方案 |
| [场景反馈设计](docs/scenario-feedback.md) | 简化依据与参考方法 |
| [更新记录](CHANGELOG.md) | 版本变更与破坏性调整 |

辅助命令包括 `collect`、`check-env`、`leakage`、`handoff` 和 `trace`，参数见 `trajevo --help`。命令结果以 JSON 输出：0 表示处理完成，1 表示检查未通过，2 表示配置或工具错误；确认生产目标是否达到时，还需检查导出数量。
