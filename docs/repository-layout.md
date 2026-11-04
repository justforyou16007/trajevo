# 目录、目标与恢复

总控在 Paseo 的 `trajevo-desk` 项目里，`trajevo` 打开它；总控的工具在后台启动 `trajevo start`，启动信息和进程输出保存在该次输出的 private/launch.json 与 private/console.log。运行的事件在 `runs/<run>/events.jsonl`。总控自身（角色、工具配置、网关状态）在 `desk.home`，不在项目里，也不在任何 git 仓库里。
`trajevo web` 只读展示 runs/ 下的运行；网页可随时关闭，生产继续运行。网页预览只提供生产目录内的普通文件，私有凭据目录不作为文件浏览入口。

参见根 README 的输出树。所有输入输出路径相对于执行目录。

## 代码目录

`src/trajevo/` 按职责分包，依赖方向为 core ← agents / evaluation / data ← production ← interfaces ← cli。

| 目录 | 职责 |
| --- | --- |
| `core/` | 配置、运行状态（run.json）、凭据收集与脱敏、文件与进程工具 |
| `agents/` | Paseo 会话、宿主会话准备、作者容器与网关服务、消息线程、作者笔记工具（`notes.py` 同时装进作者镜像） |
| `production/` | 宿主分析与交接、出题与评估循环、场景目标分配 |
| `evaluation/` | Harbor lint / check / 试次与重评、来源污染检查 |
| `data/` | 网关记录（`gateway.py`）、协议归一化（`records.py`）、轨迹重建与质检（`trajectory.py`）、训练导出 |
| `interfaces/` | 运行操作（`runs.py`）、总控的 MCP 工具、总控的准备与 Paseo 注册（`desk.py`）、事件推送（`notify.py`）、只读网页 |
| `resources/` | `roles/` 角色说明、`tools/` 装进镜像的命令、`skills/`、`images/`、`web/` |

## start：新建、继续、重开与复用

- 空目录：`start --prompt ...` 新建；不给 `--target` 只做分析，写入 feedback.md、references/、分析工作区和 run.json 后停在 prepared。
- 已有目录：`start` 继续。prepared 目录可补 `--target` 开始出题；已有目标的运行不能改目标。继续即授权重试明确的基础设施错误。
- `--rewind-scene <id>`：停止并归档该场景当前会话，会话段号（epoch）加 1，新会话的首条消息附带笔记摘要；工作区默认保留，`--reset-workspace` 会把工作区移入 private/archive/ 后重新交接材料，旧工作区里排队或待重试的请求随之放弃（相同内容重新提交仍复用已有证据）。提交与评估证据不受影响。
- `--fork-from <run>`：新目录复用另一运行已完成的分析（反馈、场景、原题文本、素材及摘要），跳过分析，可用不同配置出题；run.json 记录 forked_from。
- 配置身份检查允许轮换 endpoint key 和调整运行时限；其他执行设置变化需要新的生产目录或 `--fork-from`。
- run.json 带格式版本；其他版本 TrajEvo 创建的目录不能恢复，改用新的输出目录，已有产物仍保留。

继续时先接管所有仍在运行的作者容器，再按 `paseo.max_authors` 补位。降低上限后，已有作者在当前轮结束且没有运行中的评估时让出位置，待发消息保留；正在工作、等待权限或暂时无法确认状态的作者继续受宿主管理，期间不新增超额作者。最后一条提醒送达后也要等这一轮结束，才能把位置交给其他场景。

## 与 agent 的消息往来

- threads/<actor>.jsonl 只追加地记录宿主发给每个 agent 的消息（brief、report、user、nudge、validation、done）及送达状态。消息只在 agent 空闲时投递：多条待发消息合并、脱敏后写成一个文件，首次用它启动会话，之后用 `paseo send --prompt-file` 发到同一会话。
- 宿主写给作者的文件（收件箱、报告、solver 轨迹、facts.json）都在宿主自有的 outbox/<scene>/，只读挂载到作者容器的 `/workspace/.trajevo/host/`；作者无法通过在工作区放置链接改变宿主的写入位置。
- 投递失败（CLI 明确报错）会重新排队；结果不确定的投递按已送达处理，不会重发。刚投递的消息有 30 秒让 agent 开始运行，期间不算空闲。
- 作者角色说明写入工作区 CLAUDE.md 和 AGENTS.md，由 harness 每轮重新加载；分析工作区同理。
- 作者通过 `trajevo-task` 写入 `.trajevo/requests/` 后立即返回；宿主把完整报告写入 outbox 的 `reports/`，把评估摘要作为 report 消息投递，并把脱敏的 solver 轨迹写入 `rollouts/<revision>/`（作者看到的是 `.trajevo/host/...`）。`trajevo-task --request-id <id>` 读取已有报告，不创建新请求。
- 作者空闲、没有在评估的提交、没有待发消息、也没声明 done/blocked 时，宿主才发 nudge，连续次数受 `budget.author_nudges` 限制；新的提交会清零。`trajevo-task --status done|blocked|working --note` 写 `.trajevo/status.json`。
- 作者因模型服务错误连续续接 3 次仍失败时，只暂停该作者并保留待发消息，不再用提醒或评估报告开启新轮次；其他场景和已开始的评估继续。无事可推进且目标未达成时，运行以 `infrastructure_error` 结束；`run_status.agents[].model_error_exhausted` 标出受影响的作者。显式继续才重新允许续接，场景间轮换位置不会重置次数。
- 达到目标或预算用完时，宿主在每条作者线程记一条 done 并照常停止作者，不再额外开启付费的收尾轮次；如果之后继续运行，done 会随下一条消息送达。
- 操作者经总控（`message_author`）给 agent 带的话作为 user 类型进入同一线程；生产未运行时排队，下次 start 时投递。

## 作者笔记

- `trajevo-notes problem|idea|lesson <slug> ... [--update]` 只追加地写 work/<scene>/notes/events.jsonl，并重新生成 notes.md 与 pack.md；不要手改。
- 宿主生成笔记摘要（pack）时，修订状态和进度只取自 run.json，同时写一份 outbox 的 `facts.json` 供作者本地 `trajevo-notes show` 使用；作者文字作为数据处理，单行截断，整条消息投递前脱敏。笔记损坏时退回只含宿主事实的摘要，不影响报告送达。摘要不超过 2000 字符，超长按优先级整行丢弃。

## 提交、评估与导出

作者的统一入口为 work/<scene>/request.json，包含场景指导、材料路径、软目标和运行约定；feedback.md 与业务素材同目录保存。
每个提交按内容、场景和交互模式生成身份；相同内容复用证据，修改内容形成新的不可变快照。
invalid 为格式/路径/`harbor lint` 等输入错误，修正后重交；rejected 为有效修订未通过来源检查、rubric 评审或试次验收；accepted 为合格结果；infrastructure_error 为未评分的执行问题，保留证据，下次 start 时重试。前后两类不占修订额度，同一修订的并发请求合并处理。
Harbor 在 evaluations/ 中保存原生 job/trial。

export/summary.json 分开统计目标轨迹、可用轨迹、最终完整轨迹、SFT 条目、过滤原因及场景分配。
并发额外结果保存在证据中，导出按总量和场景软预期选择。
reports/usage.json 累加各角色模型调用的原始 usage 字段，保留 provider 命名，缓存字段可能与总量重叠。
无定价配置时费用为 null，不能据此认为免费。

## 恢复与停止

继续运行会复用已完成的原生评审和 job。Verifier/judge 错误可使用原生 regrade，只重评已有 artifact；未出结论的评审只在显式继续时重做，旧证据移入 private/failed-trials/。
无法确认完成状态的试次不会自动重复求解；检查 private/jobs/ 日志和原生 Harbor job 后处理。
`stop` 请求停止新提交、收尾正在运行的评估，再通过原生 Paseo 取消本次宿主分析 Agent、停止作者与网关；共享宿主 Paseo daemon 保留，已开始的模型调用仍可能计费。
进程异常退出后服务可能仍在运行，可用 `stop` 关闭（或在总控里说停止）。stop 会停止本次的作者容器（保留，继续时直接启动），删除运行网关、Harbor 试次留下的容器、网络和镜像；持久工作区与 home 保留。不会删除其他项目的容器。
