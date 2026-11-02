# 目录、目标与恢复

`trajevo web` 提供本地网页入口，使用相同的 CLI 工作进程和输出格式。网页启动参数和日志保存在该次输出的 private/web.json 与 private/web-console.log。
网页可关闭后重开，生产继续运行；默认扫描启动目录的 runs/，其他目录可手动打开。网页预览只提供生产目录内的普通文件，私有凭据目录不作为文件浏览入口。

参见根 README 的输出树。所有输入输出路径相对于执行目录。

`feedback --prompt ... --out ...` 写入同一生产根目录的 feedback.md、references/、分析工作区和 run.json。
`data --target N --out ...` 可直接从 prompt 开始，也可消费已准备的反馈目录。已经开始生产的目录使用独立的 `resume` 命令。
配置身份检查允许轮换 endpoint key 和调整运行时限；其他执行设置变化需要新的生产目录。
未完成的 feedback 可以直接 resume，无需先指定生产目标。run.json 带格式版本；其他版本 TrajEvo 创建的目录不能恢复，改用新的输出目录，已有产物仍保留。

作者通过 `trajevo-task` 写入工作区的 `.trajevo/requests/`，宿主写 `.trajevo/reports/`，并把脱敏的 solver 轨迹写入 `.trajevo/rollouts/<revision>/`。
作者的统一入口为 work/<scene>/request.json，包含场景指导、材料路径、软目标和运行约定；feedback.md 与业务素材同目录保存。
提交等待默认不限时。命令立即打印 request_id，可用 `trajevo-task tasks/<name> --request-id <id>` 读取已有报告，不创建新请求。
每个提交按内容、场景和交互模式生成身份；相同内容复用证据，修改内容形成新的不可变快照。
invalid 为格式/路径/`harbor lint` 等输入错误，修正后重交；rejected 为有效修订未通过来源检查、rubric 评审或试次验收；accepted 为合格结果；infrastructure_error 为未评分的执行问题，保留证据并等待显式 resume。前后两类不占修订额度，同一修订的并发请求合并处理。
Harbor 在 evaluations/ 中保存原生 job/trial。

export/summary.json 分开统计目标轨迹、可用轨迹、最终完整轨迹、SFT 条目、过滤原因及场景分配。
目标达成后不重新启动作者；并发额外结果保存在证据中，导出按总量和场景软预期选择。
reports/usage.json 累加各角色模型调用的原始 usage 字段，保留 provider 命名，缓存字段可能与总量重叠。
无定价配置时费用为 null，不能据此认为免费。

恢复会复用已完成的原生评审和 job。Verifier/judge 错误可使用原生 regrade，只重评已有 artifact；未出结论的评审只在显式 resume 时重做，旧证据移入 private/failed-trials/。
无法确认完成状态的试次不会自动重复求解；检查 private/jobs/ 日志和原生 Harbor job 后处理。
`stop` 请求停止新提交、收尾正在运行的评估，再通过原生 Paseo 取消本次宿主分析 Agent、停止作者与网关；共享宿主 Paseo daemon 保留，已开始的模型调用仍可能计费。
进程异常退出后服务可能仍在运行，可用 `status` 检查、`stop` 关闭。stop 会移除本次服务容器和空网络，持久工作区与 home 保留；恢复时重建服务。不会删除其他项目的容器。
