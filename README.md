# TrajEvo

[English](README.en.md)

用 Agent 根据自由文本、路径或链接分析需求，生成新任务，在真实容器中求解与验证，再导出训练轨迹。
不限定输入数据集，也不要求预先编写 benchmark 描述文件。

你在宿主 Paseo 的 `trajevo-desk` 项目里和总控 agent 对话；Paseo 同时管理宿主分析与持久作者容器的会话；Harbor 负责参考解、空操作、真实求解、MCP、模拟用户和独立验证环境。
TrajEvo 只协调生产目标、来源检查、证据保存和训练导出。旧执行器和配置格式已移除。

## 安装与配置

需要 Python 3.11+、uv 和可用的 Linux Docker 引擎。Windows 可使用 Docker Desktop；Harbor 在宿主运行。

```bash
uv tool install harbor==0.25.0
uv tool install .
cp configs/local.example.yaml configs/local.yaml
```

在 `configs/local.yaml` 填写模型服务地址和直接使用的 key，然后在项目目录执行一次：

```bash
trajevo setup
```

它构建基础镜像，并在宿主 Paseo 里准备总控：
- 总控目录 `desk.home`（默认 `~/.trajevo/desk`，必须在 git 仓库之外）；
- 总控专用、开机自启的模型网关；
- 名为 "TrajEvo" 的 provider（写入 Paseo 的 `config.json`，原文件备份为 `config.json.bak`，其他配置不变，然后执行 `paseo reload`，不重启 daemon）；
- `trajevo-desk` 项目和第一个 workspace；
- 在 `~/.claude.json` 里把总控目录标为已信任（只加这一条），否则 Claude Code 不认目录里的免确认规则。

可重复执行。一个总控只服务一个项目，一个 Paseo 只有一个总控。

| 改了什么 | 怎么生效 |
| --- | --- |
| `roles.desk`、`endpoints`（总控的模型、地址、key） | 不用 setup，下一个新开的总控对话启动时自动重启网关 |
| 运行相关配置（`budget`、`harbor`、其他角色的模型等） | 不用 setup，新运行直接用新配置；已有运行拒绝改配置，用 `fork_run` 开新运行 |
| `desk.home`、`desk.title`、`paseo.command/home`，或升级了 TrajEvo | 需要重跑 setup |

默认模型为 `deepseek-v4.1-flash-1017`。desk（总控）、analysis、author、solver、user、judge 可以分别选模型、endpoint 和 key。
分析、作者与求解支持 `claude-code` 或 `codex`；模拟用户默认使用 Harbor 的宿主侧 `terminus-2`，通过 ACP 与目标交互。
judge 默认是 RewardKit 的直接模型调用，`roles.judge.options.judge` 可覆盖其 judge 类型。
完整配置说明见 [configs](configs/README.md)。

宿主需安装 Paseo CLI、Claude Code（总控使用），以及 `roles.analysis.harness` 选择的 CLI；npm 安装可用 `npm install -g @getpaseo/cli`。
`setup` 还会检查已有 CLI，并预先拉取 `harbor check` 评审所用的 `python:3.13-slim`。可用 `paseo.command` 指定命令 argv，`paseo.home` 选择宿主服务。
分析复用现有 Paseo daemon；尚未启动时调用原生启动命令，每次会话单独传入网关连接配置。不会重启或关闭已有服务。
镜像预装 Claude Code、Codex、acpx、RewardKit 及基础工具，作者镜像还包含 Paseo、Harbor 和配套技能。
任务只能基于 `harbor.approved_images` 中的镜像构建，可按需要扩大列表；普通运行会复用镜像和 Docker 缓存。
版本固定在镜像定义中，首次安装和构建需要联网。

## 开始使用：和总控对话

打开 Paseo，进入 `trajevo-desk` 项目新建对话（`trajevo` 会打印并打开第一个 workspace 的页面）。provider 选 "TrajEvo" 或 Claude 都一样，模型和权限都跟随配置；选 Claude 时界面可能显示 Claude 的模型名，实际由网关按 `roles.desk.model` 转发。终端里不需要开着任何进程。之后只需要在这里说话：

1. 描述需求（业务目标、本地路径、链接、约束都可以），总控按需追问，然后在后台**只做分析**。
2. 分析会话出现在同一个项目里，名为 `<运行名> · 分析`，想看过程可以点开。分析只读需求里点名的资料，只产出发现：固定章节的 `feedback.md`（资料范围、结构、分布、交互与判分方式、能力、失败证据、注意点）、读过的输入清单和原题查重文本，不定场景、不造素材、不给条数。
   分析完成后总控先审核（范围、章节、证据，不合格用 `revise_analysis` 发回重做），再和你一起定场景：每个场景的内容、交付形态（最终回答 / 终端输出 / 文件 / 服务状态 / 模拟用户）、条数和作者可用的资料来源（`plan_scenes`），然后给你看计划，问要不要开始。
3. 你在对话里同意后它直接开始生产，不弹权限确认。之后修订和重试在预算内自动进行。
4. 任务通过或被拒、作者的问题、运行结束，由该运行的后台进程推回发起它的那个对话。作者的问题由总控转述，你的回答由它转回去。
5. 停止、继续、重开某个场景、换配置复用分析、评估一个现成任务，都直接说。

总控只能使用 `trajevo mcp` 提供的工具，没有 shell，也不能改文件，读不到配置里的 key。确定性操作（状态校验、启动、停止、预算、不重复购买、脱敏）都在工具里由代码保证；需求澄清、方案讲解、结果解读写在它的 skill 里。
总控的工具都不弹确认，它能做的也只有这些工具（内置的命令、读写文件、联网工具都被禁用），所以总控固定使用 Claude Code。开始生产只认你看过的那份方案（`plan_sha256`），花费由 `budget` 限制。
宿主分析和作者也都以免确认模式运行；只有 Claude Code 自己仍要求确认的操作才会停下来等你（运行状态变为 `waiting_permission`，在进度页或 Paseo 里处理）。
总控经自己的网关调用模型：改 `roles.desk.model` 后，下一个新开的对话自动生效（它启动工具时会按新配置重启网关），重跑 `trajevo setup` 则立即生效。

有新需求就在 `trajevo-desk` 下新开一个 workspace：每个 workspace 是独立的对话，事件只推给发起该运行的对话。所有主控对话和分析共用项目的分析知识库（`.trajevo/wiki/`）：分析把读过的资料、出题方向、发现的问题和经验记进去，各运行的结果由宿主自动并入；主控规划新需求前先读它（`wiki` 工具），所以能借用别的对话的分析经验。知识库只记分析，不记条数、预算这类你的决定；作者读不到它，只用自己的笔记。要操作别的对话发起的运行，主控会先问你。同一时间只有 `paseo.max_runs` 个运行在生产（默认 1），作者和 Harbor 的上限是按运行算的，机器是共用的。
对话关闭期间漏掉的提醒不会丢：事件记在各运行的 `events.jsonl`，回到对话时总控会先取一次。

`trajevo web` 打开只读的进度页：运行列表、验证结果、文件预览、消息往来和作者容器的实时会话（自动登录）。所有操作都在总控对话里完成。

## 命令行（高级）

总控的工具最终都在后台执行 `trajevo start`；也可以直接使用：

```bash
trajevo start --prompt "围绕库存对账生成任务，参考 datasets/" --out runs/demo   # 不给 --target：只做分析
trajevo start --target 16 --out runs/demo     # 已分析的目录补目标后开始出题
trajevo start --out runs/demo                 # 继续已有运行（进程退出、基础设施错误后）
trajevo start --out runs/demo --rewind-scene s1 [--reset-workspace]
trajevo start --config configs/other.yaml --fork-from runs/demo --target 8 --out runs/demo-b
trajevo stop --out runs/demo
```

`--config` 默认为 `configs/local.yaml`。`--prompt` 可直接写业务需求、链接、本地路径，或混合描述。分析会话在宿主直接读取本地资料，无需映射容器路径。
相对路径以运行创建时的工作目录为基准（总控创建的运行即项目目录）。作者需要的业务文件会与反馈一起交给对应工作区；参考原题、答案和查重库留在宿主。
`--target 16` 表示 16 条完整、通过严格验证、可训练且去重后的求解轨迹。一次轨迹可能拆成多个 SFT 条目，二者单列统计。
场景预期数量是软分配；达到总目标才完成，预算用尽会保留结果。
分析、作者、宿主 Harbor 命令和整轮生产默认不限运行时长；需要时可配置正数秒或主动停止。
任务自身的原生验证与环境构建时限仍有效，详见[配置说明](configs/README.md)。

运行内部是和 agent 的消息往来：分析写完后宿主校验固定产出，有问题把错误发回同一个会话；作者自己收集材料（场景允许的你提供的文件原样放在作者的 `sources/`），需要模拟数据时内容和文件名必须贴近真实；问询式任务按 agent 的最终回答判分（`final_answer()`），其余按交付内容判分；每个场景的作者在同一个会话里持续工作，`trajevo-task` 提交后立即返回，评估报告作为消息送达，作者用 `trajevo-notes` 记录问题、想法和经验。
模型服务出错（例如上游拒绝请求）时，agent 的这一轮会被 Claude Code 或 Codex 直接结束，看起来像做完了。宿主从网关记录里认出这种情况，发一条"上一轮因模型服务错误中断，请继续"，不计入分析的修正次数，也不算作者的空闲提醒。中转服务因所选通道不同而拒绝的请求（`must be passed back` 这类 400），网关会先自动重发最多 3 次，agent 感觉不到；同一 agent 连续中断 3 次后停止续接（分析会报错，继续运行可再试）。

一个目录对应一次生产。继续运行不会静默重跑已完成任务，未送达的消息会在 agent 空闲时补发。
新提示、新执行配置或新生产批次使用新的输出目录（或复用分析）。更换 endpoint 的 key、调整运行时限可以在原目录继续。
基础设施错误不会被当作能力得分；不确定是否完成的付费试次会停止并保留证据，避免隐式重复购买。不确定是否送达的消息按已送达处理，不会重发。
格式错误不占提交额度；来源检查失败或有明确评分的任务占一次额度。基础设施错误不占额度，并暂停生产，继续运行时重试原修订并复用已有 Harbor 证据。

宿主 Paseo 由用户管理；容器作者的登录密码位于对应的 `private/*-connection.json`。可直接打开宿主的 `work/<scene>/` 查看作者内容。
运行结束后（包括出错和中断）：作者容器只停止、不删除，下次继续直接启动原容器、接着原会话；运行自己的网关、Harbor 试次留下的容器、网络和它构建的镜像都会删除；作者在等待回答（`waiting_permission`）时一律保留。基础镜像和常驻的总控网关保留。文件和共享 Paseo daemon 不受影响，消息记录、笔记和报告仍可查看。`stop` 还会取消本次宿主分析会话。不再需要的运行，其停止的作者容器可用 `docker rm` 按 `trajevo.run` 标签清掉。
按一次 Ctrl+C 不再接新评估，等正在跑的评估完成；再按一次则 TrajEvo 退出，但已付费的 Harbor 评估继续在后台跑完，模型网关为它们保留。之后 `start` 收取结果而不重复购买；`stop` 立即结束这些评估并清掉 Harbor 留下的试次容器，被中断的修订不占提交额度，继续运行时重试。

## 输出与验收

```text
runs/demo/                 --out 指定
  run.json                 状态、配置摘要、场景、提交与镜像身份
  threads/                 每个 agent 的消息往来（brief、报告、提醒、你的消息）及送达状态
  events.jsonl             推给总控对话的事件（分析完成、任务结果、作者提问、运行结束）
  outbox/<agent>/          宿主写给 agent 的收件箱、报告、solver 轨迹与 facts.json（只读挂载到作者的 .trajevo/host/）
  feedback.md              按业务场景组织的探索反馈
  references/              来源范围与适用时的原题查重文本
  work/<运行名>-analysis/  宿主分析工作区，含 prepared.json 和待交接的 materials/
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

评估一个现成的 Harbor 任务：告诉总控任务目录和目标条数（例如"评估 examples/tasks/order-audit，1 条"），它调用 `evaluate_task`。导出在每次评估后自动更新。

Harbor 的 MCP、模拟用户、rubrics 依赖具体模型服务与任务配置；参见 [环境](docs/environments.md)、[输入反馈](docs/feedback.md)、[目录与恢复](docs/repository-layout.md)。

## 开发

```bash
uv sync --extra dev
uv run python -m pytest -q
```

Harbor 任务技能按固定上游版本打包，出处与许可证位于 `src/trajevo/resources/skills/`。
没有仓库外 `.scratch` 或下载数据集的运行依赖。
