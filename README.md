# TrajEvo

[English](README.en.md)

用 Agent 根据自由文本、路径或链接分析需求，生成新任务，在真实容器中求解与验证，再导出训练轨迹。
不限定输入数据集，也不要求预先编写 benchmark 描述文件。

Paseo 管理宿主分析与持久作者容器的会话，提供本地网页；Harbor 负责参考解、空操作、真实求解、MCP、模拟用户和独立验证环境。
TrajEvo 只协调生产目标、来源检查、证据保存和训练导出。旧执行器和配置格式已移除。

## 安装与配置

需要 Python 3.11+、uv 和可用的 Linux Docker 引擎。Windows 可使用 Docker Desktop；Harbor 在宿主运行。

```bash
uv tool install harbor==0.25.0
uv tool install .
cp configs/local.example.yaml configs/local.yaml
```

在 `configs/local.yaml` 填写模型服务地址和直接使用的 key，然后构建一次基础镜像：

```bash
trajevo setup --config configs/local.yaml
```

默认模型为 `deepseek-v4.1-flash-1017`。analysis、author、solver、user、judge 可以分别选模型、endpoint 和 key。
分析、作者与求解支持 `claude-code` 或 `codex`；模拟用户默认使用 Harbor 的宿主侧 `terminus-2`，通过 ACP 与目标交互。
judge 默认是 RewardKit 的直接模型调用，`roles.judge.options.judge` 可覆盖其 judge 类型。
完整配置说明见 [configs](configs/README.md)。

宿主需安装 Paseo CLI，以及 `roles.analysis.harness` 选择的 Claude Code 或 Codex CLI；npm 安装可用 `npm install -g @getpaseo/cli`。
`setup` 检查已有 CLI、构建镜像，并预先拉取 `harbor check` 评审所用的 `python:3.13-slim`。可用 `paseo.command` 指定命令 argv，`paseo.home` 选择宿主服务。
分析复用现有 Paseo daemon；尚未启动时调用原生启动命令，每次会话单独传入网关连接配置。不会重启或关闭已有服务。
镜像预装 Claude Code、Codex、acpx、RewardKit 及基础工具，作者镜像还包含 Paseo、Harbor 和配套技能。
任务只能基于 `harbor.approved_images` 中的镜像构建，可按需要扩大列表；普通运行会复用镜像和 Docker 缓存。
版本固定在镜像定义中，首次安装和构建需要联网。

## 网页入口

```bash
trajevo web
```

浏览器自动打开 `http://127.0.0.1:8787`。点击“新建生产”，填写 prompt、目标完整轨迹数、输出目录和配置文件，即可开始。
在同一网页查看进度、验证结果、反馈、文件预览和实时日志。“作者会话”直接显示宿主分析记录；容器作者自动连接原生 Paseo 页面，也可在新窗口打开，无需手工填写地址或密码。
模型、key 和高级运行设置使用所选 YAML 配置；界面显示启动目录，所有相对路径均以该目录为基准。

默认发现启动目录下 `runs/` 中的生产记录；其他输出目录可用侧栏“打开已有输出目录”加入。
已有反馈可在“开始生产”中指定目标；已有生产点“继续运行”接着做，点“停止”结束。关闭网页或网页服务后，已启动的生产进程继续运行。
“作者会话”里每个 agent 都有一条消息往来：宿主发给它的 brief、评估报告、提醒，以及你发的消息。可以直接在这里给某个作者发消息，它空闲时收到。
“重开场景”结束某个场景的当前会话，开一个新会话从作者笔记接着做（可选同时归档工作区）；“复用分析”沿用本次的反馈、场景和素材，用新的配置开一个新运行。已有提交和评估证据都会保留、复用。
网页服务只监听本机。可用 `trajevo web --port 8788 --no-open` 指定端口并关闭自动打开浏览器。

## 从命令行生产

```bash
trajevo start --config configs/local.yaml --prompt "datasets/" --target 16 --out runs/demo
```

`--prompt` 可直接写业务需求、链接、本地路径，或混合描述。分析会话在宿主直接读取本地资料，无需映射容器路径。
相对输入路径以命令执行目录为基准。作者需要的业务文件会与反馈一起交给对应工作区；参考原题、答案和查重库留在宿主。
所有相对路径均以**执行命令时的工作目录**为基准；输出位置完全由 `--out` 决定。
`--target 16` 表示 16 条完整、通过严格验证、可训练且去重后的求解轨迹。一次轨迹可能拆成多个 SFT 条目，二者单列统计。
场景预期数量是软分配；达到总目标才完成，预算用尽会保留结果并返回退出码 1。
分析、作者、宿主 Harbor 命令和整轮生产默认不限运行时长；需要时可配置正数秒或主动停止。
任务自身的原生验证与环境构建时限仍有效，详见[配置说明](configs/README.md)。

启动后就是和 agent 的消息往来：分析 agent 写完反馈后宿主校验，有问题把错误发回同一个会话；每个场景的作者在同一个会话里持续工作，`trajevo-task` 提交后立即返回，评估报告（含评审结论、solver 轨迹路径和作者笔记摘要）作为下一条消息送达。作者空闲且没有待处理事项时宿主才发提醒，次数由 `budget.author_nudges` 限制；作者可用 `trajevo-task --status done|blocked` 声明完成或受阻。作者用 `trajevo-notes` 记录问题、想法和经验，上下文被压缩后靠笔记延续。

生命周期只有 `start` 和 `stop`：

```bash
trajevo start --config configs/local.yaml --prompt "围绕库存对账生成任务，参考 datasets/" --out runs/demo   # 不给 --target：只做分析
trajevo start --config configs/local.yaml --target 16 --out runs/demo     # 已分析的目录补目标后开始出题
trajevo start --config configs/local.yaml --out runs/demo                 # 继续已有运行（进程退出、基础设施错误后）
trajevo start --config configs/local.yaml --out runs/demo --rewind-scene s1 [--reset-workspace]
trajevo start --config configs/other.yaml --fork-from runs/demo --target 8 --out runs/demo-b
trajevo status --out runs/demo
trajevo stop --out runs/demo
```

一个目录对应一次生产。继续运行不会静默重跑已完成任务，未送达的消息会在 agent 空闲时补发。
新提示、新执行配置或新生产批次使用新的输出目录（或 `--fork-from` 复用分析）。更换 endpoint 的 key、调整运行时限可以在原目录继续。
基础设施错误不会被当作能力得分；不确定是否完成的付费试次会停止并保留证据，避免隐式重复购买。不确定是否送达的消息按已送达处理，不会重发。
格式错误不占提交额度；来源检查失败或有明确评分的任务占一次额度。基础设施错误不占额度，并暂停生产，再次 `start` 时重试原修订并复用已有 Harbor 证据。相同修订的并发提交合并，达到额度后仍可返回缓存结果。

启动后 `status` 显示 Paseo 地址、会话 ID 及工作区。宿主 Paseo 由用户管理；容器作者的登录密码位于对应的 `private/*-connection.json`。
网页直接读取宿主分析会话记录；容器作者页面自动登录，单独打开其原始 Paseo 地址时仍可手工直接连接。
可在网页中查看会话，也可直接打开宿主的 `work/<scene>/` 查看、编辑作者内容。
运行结束后（包括出错和中断）自动移除本次拥有的容器和网络，只有作者在等待回答（`waiting_permission`）时保留；基础镜像保留。文件和共享 Paseo daemon 不受影响，消息记录、笔记和报告仍可查看，再次 `start` 会按原目录重建容器并继续原会话。`stop` 还会取消本次宿主分析会话。
按一次 Ctrl+C 不再接新评估，等正在跑的评估完成；再按一次则 TrajEvo 退出，但已付费的 Harbor 评估继续在后台跑完，模型网关为它们保留。之后 `start` 收取结果而不重复购买；`stop` 立即结束这些评估并清掉 Harbor 留下的试次容器，被中断的修订不占提交额度，继续运行时重试。

## 输出与验收

```text
runs/demo/                 --out 指定
  run.json                 状态、配置摘要、场景、提交与镜像身份
  threads/                 每个 agent 的消息往来（brief、报告、提醒、你的消息）及送达状态
  outbox/<agent>/          宿主写给 agent 的收件箱、报告、solver 轨迹与 facts.json（只读挂载到作者的 .trajevo/host/）
  feedback.md              按业务场景组织的探索反馈
  references/              来源范围与适用时的原题查重文本
  work/analysis/           宿主分析工作区，含 prepared.json 和待交接的 materials/
  work/<scene>/            CLAUDE.md/AGENTS.md 角色说明、request.json、作者文件、notes/ 笔记、任务与提交请求
  tasks/<revision>/        不可变任务快照，含环境源码和初始材料
  evaluations/<revision>/  Harbor 原生评审、jobs/trials、验证、artifact 与 ATIF
  reports/usage.json       各角色原始用量、调用数、耗时；未配置价格时费用为 null
  private/                 key、会话 home、模型原始记录；禁止公开分享
  export/                  tasks、trajectories.jsonl、sft.jsonl、rollouts.jsonl、summary.json
```

提交先过 `harbor lint`（有发现即 invalid，不占额度）和 `harbor check` rubric 评审（未通过为 rejected，不再购买后续试次）。
oracle 必须完成任务，nop 必须没有完成任务，真实 solver 至少一次严格通过。
每次评分的 solver 轨迹会脱敏后写入作者只读的 `.trajevo/host/rollouts/`（宿主侧为 outbox/），报告给出路径，作者据此修订任务。
部分分用于诊断，不等于通过；judge/服务/采集错误不记作能力零分。
训练导出还要求真实模型 system、工具定义和调用上下文完整，排除来源泄露、凭据、异常记录、超长和重复轨迹。
ATIF 保留作执行证据；训练上下文来自记录网关，不凭空补写 system/tools。

程序测试、RewardKit rubrics 或混合验证均可使用。环境与材料保留在任务源文件中；运行后状态须在原生任务中显式声明 artifacts/collect，容器本身不是持久存档。
不同任务耗时与用量差异很大；`summary.json` 和 `reports/usage.json` 报告本次实际结果，不假设固定单价或单条耗时。

评估现有任务和重新导出：

```bash
trajevo evaluate --config configs/local.yaml --task examples/tasks/order-audit --target 1 --out runs/check
trajevo export --config configs/local.yaml --out runs/check
```

Harbor 的 MCP、模拟用户、rubrics 依赖具体模型服务与任务配置；参见 [环境](docs/environments.md)、[输入反馈](docs/feedback.md)、[目录与恢复](docs/repository-layout.md)。

## 开发

```bash
uv sync --extra dev
uv run python -m pytest -q
```

Harbor 任务技能按固定上游版本打包，出处与许可证位于 `src/trajevo/resources/skills/`。
没有仓库外 `.scratch` 或下载数据集的运行依赖。
