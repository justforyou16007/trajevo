# 目录与恢复

总控在 Paseo 的 `trajevo-desk` 项目里，`trajevo` 打开它。总控自身（角色、技能、网关状态）在 `desk.home`，不在项目里，也不在任何 git 仓库里。运行在项目的 `runs/<run>/`，结构见根 README。`trajevo web` 只读展示它们。

## 代码目录

`src/trajevo/` 按职责分包，依赖方向为 core ← agents / evaluation / data / harness ← production ← interfaces ← cli。

| 目录 | 职责 |
| --- | --- |
| `core/` | 配置、运行目录（`state.py`）、跨进程槽位（`slots.py`）、凭据与脱敏、文件与进程工具 |
| `agents/` | 出题会话的 CLI 进程（`local.py`）、会话的 home 与令牌（`host.py`）、网关服务（`deployment.py`）、消息线程 |
| `harness/` | 自建线：环境与任务格式（`package.py`）、测评容器（`container.py`）、试次与验证（`trial.py`） |
| `evaluation/` | Harbor lint 与试次（`harbor.py`）、原题查重（`leakage.py`） |
| `production/` | 提交测评（`submit.py`）、合并多个运行的导出（`merge.py`）、评审（`review.py`）、原题库（`references.py`）、方向（`directions.py`）、派单调度（`assignments.py`）、派单页渲染（`briefing.py`）、派生环境摘要（`parent.py`）、项目库重用（`reuse.py`）、账本（`ledger.py`）、监督进程（`supervisor.py`）、知识库（`wiki.py`）、项目库（`library.py`）、归档（`archive.py`） |
| `data/` | 网关、协议归一化、轨迹重建与质检、增量记录（`compact.py`）、模型用量统计（`usage.py`）、导出分布画像（`profile.py`）、训练导出 |
| `interfaces/` | 运行操作（`runs.py`）、总控的准备与 Paseo 注册（`desk.py`）、事件推送（`notify.py`）、运行概况（`digest.py`）、只读网页 |
| `resources/` | `roles/`（desk、builder、deriver、salvager、adopter）、`skills/`、`harness/`（runner、launch、`trajevo_verify`、评审提示）、`harbor/`（`leased_env.py`，provider 起的 Harbor 环境）、`kernel/`（算子判分与 CANNBot 资源）、`images/`、`web/` |

项目根目录的 `.trajevo/` 是跨运行的记忆：`wiki/`（学到的东西）和 `library/`（做出来的东西，见根 README）。它们不随运行删除；要完全重来，让总控建运行时不读它们即可。

`examples/` 是两条线的完整示例：`harness/` 一个自建线环境（银行卡服务后台）和两道题（tool_calling 与 conversation），`harbor/` 三道 Harbor 题；都能用 `trajevo check` 验证，见其中的 README。

## 继续、重开与分叉

- `trajevo start <run>` 启动或继续。会话进程（Claude Code 和它的转发进程，或 Codex 的一轮）不随监督进程退出；继续时监督进程按进程号接管，把停下的时间补回硬上限，再按负载补位。
- `trajevo fork <run> <new>`：复用请求、原题库和方向，换配置重新生产。
- 配置身份检查允许改并发、时长、预算这类限额；模型、endpoint、导出设置变化需要 fork。
- `run.json` 带运行格式（`format`）；格式不同的运行不能继续，也不再被读取。要保留它做出来的东西，在它还能打开时用 `trajevo library add` 加进项目库，或保留它的导出。
- `trajevo archive <run>`：生产中只处理已结束的派单，运行结束后处理整个运行。出题会话的模型记录逐行改写成增量形式、会话事件流 gzip 压缩，删掉会话 home 和会话的环境文件（含网关令牌）（整份归档时还有自测临时文件和已结束的作业记录）；导出要用的输入、测评证据、账本和 solver 记录原样保留。归档后继续运行，会话会重新开始。
- 运行完成时，还在跑的派单结束为已取消（不再等待继续）；停止或中断时它们记下停止时间，继续时补回。

## 消息往来

- `logs/threads/<assignment>.jsonl` 只追加地记录宿主和总控发给出题会话的消息（brief、user、nudge、reminder、deadline、done、resume）及送达状态。待发消息合并、脱敏后写成一个文件：首次用它启动会话；之后，Claude Code 会话随时收到（转发进程写进它的标准输入，它在下一步读到），Codex 会话在一轮结束后作为下一轮（`exec resume`）发出。会话进程崩溃后，下一条消息用 `--resume` 重新起同一会话。结果不确定的投递按已送达处理，不重发。
- 测评报告不走线程：`trajevo submit` 同步打印报告，完整 JSON 和 solver 转写在 `evidence/evaluations/<revision>/`。
- 会话空闲、没有待发消息、没有在测评的提交、也没声明 done/blocked 时才提醒，连续次数受 `budget.author_nudges` 限制，新的提交会清零；提醒用完仍空闲，派单就结束为未完成。`trajevo done|blocked` 写 `work/<direction>/<assignment>/.trajevo/status.json`；受阻的派单让出名额，总控收到事件，它的回复让同一会话继续，期限顺延。
- 派单不按时间结束：被评分的版本用满 `assignments.max_revisions` 仍未通过时，会话进程停下、派单让出名额等总控决定（运行概况里列出它的最后结论和默认处理）：`trajevo tell <run> <assignment>` 让同一个会话（`--resume`）再交一版，`trajevo end <run> <assignment> --reason ... [--drop-parent]` 结束它（加 `--drop-parent` 时，以后也不再从它的父题派生；已在跑的、从这道父题派生的其他派单不受影响）；一共最多追加 `extra_revisions` 版；`decide_minutes` 内没有决定时，差一点就过的（只是 solver 没过，部分分不低于 0.8 或工具调用用完）再给一版，其余结束；`remind_minutes` 后还没提交过会收到一次"先交一版"的提醒；到 `backstop_minutes` 硬上限先提醒，宽限 `grace_minutes` 后结束。已交出去的测评在独立进程里继续，结果仍算这个派单的。
- 一轮因模型服务错误或进程中断而结束时，监督进程请会话继续；连续 3 次后停止续接，派单结束为已取消（cancelled，不计入方向的饱和与暂停），名额由新的派单接替。多数会话同时失败时判为模型服务故障：再失败的会话等服务恢复（名额让出、不派新单、每 10 分钟试一个），恢复后接着做并补回等待的时间；4 小时仍不恢复才取消。

## 停止

`trajevo stop` 请求停止：监督进程停掉各出题会话后结束，正在进行的提交不再开始新的阶段；没有监督进程时直接结束会话进程、删除网关、测评容器和 Harbor 留下的容器、网络与镜像，也会结束后台残留的 Harbor 进程。本运行的基础镜像保留（缺失时提交会从 `bases/` 重新构建）。总控所在的宿主 Paseo daemon 保留，文件和证据都保留。
