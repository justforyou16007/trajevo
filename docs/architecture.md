# Paseo / Harbor 架构

操作者只和总控 agent（desk）对话，每个 `trajevo-desk` workspace 是一个独立的总控对话；生产本身是宿主和 agent 之间的消息往来。宿主代码负责调度和可核验的契约；每个 agent 在一个持续的 Paseo 会话里工作，宿主在它空闲时把消息投递进去。

0. 总控：在用户的宿主 Paseo 里运行（目录的项目设置指向总控专用的常驻网关，无论这个对话选哪个 provider，都按 `roles.desk.model` 调用模型），只能调用 `trajevo mcp` 提供的工具（查运行、看方案、请求分析、开始生产、继续、停止、重开场景、复用分析、评估现成任务、给作者带话、取事件），没有 shell，不能改文件。确定性操作（状态校验、启动、停止、预算、不重复购买、脱敏）在工具里；需求澄清、方案讲解和结果解读写在它的 skill 里。工具都不弹确认；开始生产只认操作者看过的方案（`plan_sha256`），花费由预算限制。宿主分析和作者以免确认模式运行，只有 Claude Code 自己仍要求确认的操作才等操作者。每个运行记下发起或继续它的对话；该运行的 `trajevo start` 进程观察自身状态的变化，写入事件，并在那个对话空闲时提醒它取事件。不需要前台进程。

1. 宿主分析：只读需求点名的输入，只产出发现（固定章节的 feedback.md、inputs 清单、references/texts、知识库 source/problem/lesson），之后总控审核并与操作者定场景（`plan_scenes`）。在总控项目下一个名为 `<运行名> · 分析` 的 workspace 里运行，读取 prompt 与本地/远程资料，保存场景指导、feedback、选定业务素材和适用时的私有原题文本。Paseo 原生会话在宿主运行，不启动分析容器。产出不合格时，错误作为消息发回同一会话，次数有限。
2. 持久作者：每个场景一个作者容器和一个持续会话，接收指导、feedback 和业务素材，生成、修订可独立重建的 Harbor 任务包。工作区和 home 挂载到宿主保存。角色说明在工作区 CLAUDE.md/AGENTS.md，每轮重新加载；作者笔记（notes/）保存问题、想法与经验，宿主每条消息都附带笔记摘要，上下文被压缩后靠它延续。
3. 提交验收：作者提交后立即返回。宿主冻结任务，依次运行 `harbor lint`、TrajEvo 镜像与宿主隔离策略、来源与私有材料检查、`harbor check` rubric 评审；之后 Harbor 在独立环境运行 oracle、nop、真实 solver 和 verifier。程序检查或 RewardKit rubric 通过原生验证器执行。评估摘要、脱敏的 solver 轨迹路径和笔记摘要作为下一条消息回到作者会话。
4. 真实轨迹导出：参考解通过、nop 严格失败、solver 严格通过后，检查模型记录完整性、泄漏和重复情况，再导出完整求解轨迹及 SFT 切片。作者会话和参考解不作为 solver 轨迹导出。

续写由事件驱动：评估报告、操作者消息、达到目标或预算用完；只有作者空闲且无待处理事项时才发有限次数的提醒。操作者的所有操作都经总控的工具完成：工具在后台执行 `trajevo start`（新建、继续、重开场景、复用分析）或 `trajevo stop`；网页只读。

Paseo 公开 CLI、Harbor CLI/JobConfig 与 Gateway 是适配边界。宿主复用外部 Paseo daemon，容器使用原生 Paseo。Harbor 已提供的静态检查与评审直接使用原生命令，TrajEvo 只保留自身策略规则。
作者输入统一为 request.json、feedback.md、选定材料和宿主消息。代码负责可核验的提交契约与结果事实，Agent 决定内部工作方式并只记录自己的判断。
运行结束时作者容器只停止、不删除，继续时直接启动；运行网关和 Harbor 试次留下的容器、网络、镜像删除（作者等待回答时一律保留）。状态都在宿主挂载目录。
提交报告区分 invalid、rejected、accepted 和 infrastructure_error。格式和 lint 错误不占额度；评审或试次的基础设施错误暂停生产，继续时重试同一不可变修订并复用已完成的 Harbor 证据，不当作模型失败或另买一次评审或求解。结果不确定的消息投递按已送达处理，不会重发。agent 的一轮若因模型调用失败而结束（网关记录里最后一次调用是错误），宿主请它继续，不把未完成的产出当结果判定；连续 3 次后不再续接。中转服务因所选通道不同而拒绝的请求（`must be passed back` 这类 400）由网关在返回前自动重发，最多 3 次；被拒的请求没有生成内容，不会重复计费。
生产策略只包含显式预算、来源隔离、严格通过和训练上下文质量，不预设数据集或强制采样难度窗。

每个事实只有一个写入方：

| 文件 | 唯一写入方 |
| --- | --- |
| `runs/<run>/run.json`、`threads/`、`outbox/`、`evaluations/`、`export/` | 该运行的 `trajevo start` 进程（`trajevo stop` 在拿到运行锁时改状态） |
| `runs/<run>/events.jsonl`（每条事件注明所属对话）、`private/desk-snapshot.json`、`private/desk-notified.json` | 该运行的 `trajevo start` 进程（`interfaces/notify.py`），记录只在持有运行锁时进行 |
| `runs/<run>/private/launch.json`、`private/console.log` | 启动该运行的工具（`runs.launch`）；进程结束工作时只把 `running` 置为 false |
| `runs/<run>/private/events-ack.json`（按对话记录已读位置） | `trajevo mcp`（`events` 工具） |
| 作者工作区 `work/<scene>/` 的任务、笔记、提交请求 | 该场景作者；角色文件由宿主写入 |
| 总控目录 `desk.home` 的 `CLAUDE.md`、`.mcp.json`、`.claude/`、`.trajevo/claude/`，Paseo `config.json` 里的 `trajevo` provider | `trajevo setup` |
| 总控网关状态 `desk.home/.trajevo/state/` | `trajevo setup` 和 `trajevo mcp`（启动时按当前配置检查网关） |
| `.trajevo/wiki/events.jsonl`（分析的判断：source/idea/problem/lesson 和边） | 宿主分析（`trajevo wiki`，写入前对照原题检查）；来源准备完成前只保留草稿，完成后按当前原题库复查再公开；页面、`index.md`、`query_pack.md` 由事件和各运行的 `run.json` 在项目锁内重新生成，已有页面原子替换；主控只读，作者读不到 |

复杂任务能力由 Harbor 原生格式提供；各模型服务对 Responses、ACP、MCP、judge 的兼容性仍需实际验证，不能由架构图保证。
