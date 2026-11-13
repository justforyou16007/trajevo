# 实现细节

这篇讲各部分在代码里是怎么做的：有哪些进程、它们之间怎么通信、数据怎么落盘、几个算法的具体规则。流程和每一步的输出见 [workflow.md](workflow.md)，模块分工见 [architecture.md](architecture.md)。文中的文件路径都相对于 `src/trajevo/`。

## 1. 进程

一次运行在宿主上有这些进程，彼此都不是父子关系，任何一个退出不会带走其他的：

| 进程 | 由谁启动 | 做什么 |
| --- | --- | --- |
| 监督进程 `trajevo supervise` | `trajevo start`（`interfaces/runs.py` 的 `launch`），脱离启动它的终端 | 每 `sessions.poll_s`（3 秒）一轮：处理各派单、起新派单、每 120 秒导出一次（每一轮只读一次全部提交，各派单的检查共用；提交文件按大小和修改时间缓存，只重读变了的）；同一进程里的事件循环每 5 秒检查一次要推给总控的事件 |
| 出题会话 | 监督进程 | Claude Code：一个转发进程 `agents/relay.py` 加一个常驻的 `claude -p --input-format stream-json`；Codex：每一轮一个 `codex exec --json` |
| 测评进程 `trajevo evaluate <key>` | 出题会话里的 `trajevo submit` | 测评一个修订，结束后退出 |
| 网关容器 `trajevo-<run-id>-gateway` | 第一次需要时（`agents/deployment.py` 的 `gateway`） | 转发并记录模型调用 |
| 测评容器 `trajevo-<run-id>-eval` | 第一次跑自建线试次时 | 常驻，所有自建线试次和验证都在里面 |
| Harbor 作业 | 测评进程调用 `harbor run` | 每道题的容器、参考解、solver、验证 |
| 进度页 `trajevo web` | 操作者 | 只读 |

进程之间不靠内存通信，只靠运行目录里的文件和文件锁。每个长期进程把自己的 pid 和创建时间记下来（`private/launch.json`、`private/sessions/<assignment>/process.json`、`private/jobs/*.pid.json`），判断"还在不在"时同时比对 pid 和创建时间，避免 pid 被系统复用后误判。

Windows 上，测评进程通过一个立即退出的中间进程启动（`production/submit.py` 的 `BREAKAWAY`），这样它不在出题会话的进程树里；出题会话被结束时，已经开始的测评不会被一起杀掉。

## 2. 运行目录和锁

`core/state.py` 的 `Store` 是运行目录的唯一入口，`run.json` 带格式版本（`SCHEMA`，当前为 7），格式不同的运行只能只读打开。

用到的锁（都是 `filelock` 的文件锁）：

| 锁 | 保护什么 |
| --- | --- |
| `run.json` 所在目录的运行锁 | 同一时刻只有一个监督进程处理这个运行 |
| `.launch.lock`（运行目录和 `runs/` 各一个） | `trajevo start` 不会同时起两个监督进程，也不会超过 `paseo.max_runs` |
| `submissions/.<key>.lock` | 同一个修订只有一个测评进程在写它的结论 |
| `submissions/.revisions/<assignment>.json.lock` | 一个派单同时交的几个修订不会一起越过版本上限 |
| `submissions/.names/<direction>/<name>.json.lock` | 一个题目名只属于第一个交它的派单 |
| `ledger.jsonl.lock` | 账本只追加、不交错 |
| `private/slots/<kind>-<n>.lock` | 并发槽位（下一节） |

**并发槽位**（`core/slots.py`）：自建线试次和 Harbor 作业各有 N 个槽位，N 取自 `load.json`。占槽就是非阻塞地去拿 `trial-0.lock`、`trial-1.lock`……中的任意一个，都被占着就等 2 秒再试，每次重试都重新读 N，所以 `trajevo load` 改了立即生效。槽位跨进程共享：不论哪个出题会话发起的测评，加起来都不超过 N。

## 3. 冻结和修订号

`trajevo submit` 先把题目目录复制到 `tasks/` 下的临时目录，对**复制后的内容**算目录哈希（`tree_digest`：按相对路径顺序，把每个目录名、每个文件的相对路径和内容依次送进一个 SHA-256；符号链接和特殊文件直接拒绝），再改名成正式目录。这样即使出题会话在复制过程中还在改文件，存下来的内容和它的名字也一定一致。`__pycache__`、`.pytest_cache` 不算在内。

- 修订号：`<direction>-<task 目录名>-<sha256(目录哈希 + 环境 digest) 的前 16 位>`。内容和环境都相同，修订号就相同，再提交就是同一个修订。
- 环境：同样冻结到 `environments/<目录哈希前 16 位>/`。
- 目标目录已经存在时，重新算一遍哈希核对，不一致就报错，不复用被改动过的证据。

## 4. 网关

网关是一个 aiohttp 反向代理（`data/gateway.py`），跑在运行自己的容器里，只绑定在 `127.0.0.1` 的一个端口上，端口记在 `run.json` 的 `services.gateway.port`。

**地址和令牌**：调用方用 `{网关}/r/<record-id>/<agent|sim>/<endpoint>/<path>`。`record-id` 是这条记录的名字（一个出题会话、一个试次、一次评审），`agent` 是被记录的模型调用，`sim` 是模拟用户的调用。每个角色有一个随机密钥，令牌是 `HMAC-SHA256(角色密钥, record-id)`。网关对每个请求重新算一遍，令牌不对就返回 403，所以一个令牌只能往自己那条记录里写。上游 key 只写在网关的配置里，由网关加到转发的请求上。

**转发规则**：
- 只转发 POST 到允许的路径（`v1/messages`、`v1/chat/completions`、`v1/responses` 等）；其他请求记为 `blocked`，返回 403。Claude Code 启动时的 HEAD 探测直接回 200，记为 `probe`。
- 端点配置了 `model` 时，请求里的模型名被改成它，原名记在 `requested_model`。
- 流式请求在 600 秒内（`FIRST_BYTE_TIMEOUT_S`）收不到第一个字节就返回 502。
- 两种情况自动重发（都确定上游没有处理过这个请求）：复用的连接已被上游关闭，最多 2 次；上游返回特定的"换一条路由就能服务"的 400，最多 3 次，每次被拒都单独记一条 `retried: true`。

**记录格式**：每条记录一个 `private/records/<record-id>.jsonl`，每次调用一行：`seq`、`ts`、`kind`、`endpoint`、`path`、`protocol`（`openai_chat`、`anthropic`、`openai_responses` 等）、`status`、`stream`、`error`、`latency_s`、`client_disconnected`、`request`、`response`（流式响应会被重新拼成完整消息）。流式响应在发出最后一个字节之前就落盘，所以调用方一旦拿到完整回复，记录里一定已经有它。`GET /_inflight/<record-id>` 返回这条记录还有几个请求在途，测评读记录前会等它归零。

**增量存储**（`data/compact.py`）：agent 每次调用都会重发整个对话，整份保存会让记录随对话长度平方增长。网关在内存里保留每条记录最近 4 个请求（最多 64 条记录），新请求和其中最相近的一个比较，只存差异：
```json
{"request": {...不同的字段...}, "delta": {"base": 17, "same": ["model", "tools"], "prefix": {"messages": 40}}}
```
表示：`model`、`tools` 和第 17 号请求相同，`messages` 是第 17 号的前 40 条加上这里存的新消息。读记录的代码都经过 `expand`，还原出和原来逐字节相同的请求。

## 5. 出题会话

`agents/local.py` 管理会话进程，`agents/threads.py` 管理消息。

**会话的 home**：每个会话有自己的 home 目录（`private/homes/<assignment>/`），里面是 CLI 的设置和它自己保存的对话历史；环境变量里只有网关地址和这个会话的令牌（`agents/host.py`）。derive 和 adopt 会话禁用联网工具（Claude Code 的 `WebFetch`、`WebSearch`）。

**消息线程**：宿主发给会话的每条消息（brief、总控的话、提醒、到期、结束、续接）先追加到 `threads/<assignment>.jsonl`。投递时，所有待发消息合并、脱敏成一个文件放进 `outbox/<assignment>/inbox/`，再让会话去读：
- Claude Code：转发进程一直握着它的标准输入，看到 inbox 里有新文件就写进去，Claude Code 在下一步读到，不必等它这一轮结束。文件写进标准输入之后才从 inbox 删除，所以转发进程中途重启也不会丢消息。
- Codex：等这一轮的进程结束，再用 `codex exec resume <thread-id>` 发出下一轮。

**判断会话状态**：Claude Code 的转发进程维护 `state.json`（`busy`、`results`、`last_result`）；Codex 看这一轮进程是否还在、事件流里有没有 `turn.completed`。一轮因模型服务错误结束时，网关记录能看出最后几次调用失败了，监督进程据此判断是故障而不是会话做完了，请它继续；连续 3 次（`MODEL_ERROR_RESUMES`）后派单记为 cancelled。

**接管**：监督进程重启时，按记录的 pid 找回仍在运行的会话进程继续管理，把停下的时间补回期限。

## 6. 测评进程

`trajevo submit` 在出题会话的进程里做冻结、格式检查和版本额度，然后启动一个独立的 `trajevo evaluate <key>`（记录在 `private/jobs/evaluate-<key>.pid.json`），自己每 3 秒查一次它是否结束，结束后读 `evaluations/<key>/report.json` 打印出来。同一个修订已经有测评进程在跑时，不再起第二个，只是等它。

测评进程持有这个修订的锁，按阶段执行（顺序和合成规则见 workflow 第 8 节）。每个阶段的结果写成 `evaluations/<key>/<stage>.json`；读到一个已经评出结论的阶段文件时，先用账本核对它没被改过（`ledger.ensure`），再直接用。一个阶段没评出来（模型服务、Docker 故障）时退避重试，间隔 30、60、120 秒……，共 `budget.infrastructure_retries` 次。

## 7. 自建线的测评容器

测评容器只挂载 `resources/harness/`（只读），运行目录不挂进去。每次试次或验证都是一次 `docker exec ... launch.py`，输入输出都是 gzip 的 tar，经标准输入输出传递（`harness/container.py`）。

`launch.py` 在容器里以 root 运行：
1. 为这次调用挑一个 uid：在 20000–60000 里随机取一个，用"创建 `/trials/.uids/<uid>` 目录"来占用，创建成功的才算拿到，所以并发的调用不会拿到同一个 uid。
2. 把输入解包到 `/trials/<id>/`，整个目录改成这个 uid 所有，其他 uid 读不到。
3. 以这个 uid 运行 runner（`setgid`、`setuid` 后执行）。模型令牌只在 root 进程的内存里，经标准输入交给 runner，不写盘。runner 起环境的工具服务时，从环境变量里去掉 `*_KEY`、`*_TOKEN`、`*_BASE_URL`。
4. runner 结束或超时（宿主调 `launch.py kill <id>`）时，杀掉这个 uid 的所有进程，包括工具服务留下的后台进程，然后把 `out/` 打包传回。
5. 验证是另一次调用、另一个 uid：输入只有 `out/`、`tests/` 和环境的 `provided/`，看不到环境本身和 solver 的工作目录。

runner（`resources/harness/runner.py`）只用标准库：通过 stdio 和环境的 MCP 服务通信（`mcpclient.py`），通过 `model.py` 调网关（OpenAI 或 Anthropic 格式，对 408、409、429、5xx 重试 4 次）。

## 8. 账本

`ledger.jsonl` 每行一条：
```json
{"seq": 12, "ts": 1794400000.0, "key": "<修订>", "stage": "solver-001", "file": "evaluations/<修订>/solver-001.json",
 "sha256": "<文件的 SHA-256>", "prev": "<上一条的 hash>", "hash": "<本条除 hash 外字段的 SHA-256>"}
```
第一条的 `prev` 是 64 个 0。记录的对象是评审、参考解、空操作、每次 solver 的结论文件和提交的结论文件。

校验（`ledger.trusted`）：从头检查 `prev` 和 `hash` 是否连得上，链断的地方之后的都不信；再对每个被记录的文件重新算哈希，和记录的不一致或文件不见了，就不信这个文件。链的校验结果按账本的（大小、修改时间）缓存，文件哈希按各文件的（大小、修改时间）缓存，长期运行的进程不必每轮重读账本、重算上千个文件。导出、`status`、计数都只用通过校验的结论。

这只能发现改动，挡不住有人把整条链重写一遍。

## 9. 查重算法

`evaluation/leakage.py`。

**分词**：转小写后，每个中日韩汉字单独算一个词，其他连续的字母数字算一个词，标点和空白丢掉。

**n-gram**：连续 n 个词为一组（`leakage.ngram`，默认 8）。文本不足 n 个词时，整段算一组。

**包含度**：`A 在 B 中的包含度 = |A 的 n-gram ∩ B 的 n-gram| / |A 的 n-gram|`。

**原题查重**（对每次提交）：
- `closest`：每道原题在题目文字里的包含度，取最大值；超过 `leakage.max_containment`（0.3）就拒。
- 长段复制：题目和某道原题有连续 13 个以上相同的 8-gram（即连续 20 个词逐字相同），就拒，哪怕它只占原题很小一部分。
- 文件复用：题目环境里有大于 256 字节、哈希和原题文件相同的文件，就拒。
- 来源标签、无法读取的二进制、隐私内容（人设、参考解、验证器的文字在 agent 可见的文件里出现得过多，`secret_containment` 0.5，按 6-gram）也会拒。

**已通过题的查重**：用同样的 n-gram 和包含度，比较新题的请求文本和每道已通过题的请求文本，两个方向都算：`closest`（已通过题被新题覆盖了多少）和 `nearest`（新题有多少出现在某一道已通过题里），取较大的，超过 0.6 就拒。参考解相同的判法：自建线把 `solution.json` 的 `steps` 按键排序后序列化再哈希；Harbor 线是 `solution/` 的目录哈希。

## 10. 轨迹还原

`data/trajectory.py`，输入是一次 solver 尝试的网关记录，输出是若干段。

**连成对话**：按记录顺序逐个处理调用，决定它接在哪条已有的"链"后面（模拟用户的调用只和模拟用户的链比）。给每条候选链打分，取分数最高的；都是 0 就开一条新链：

| 分数 | 条件 |
| --- | --- |
| 4 | 新请求的最后一条 assistant 消息就是这条链上一次调用的回复，而且 tool call 的 id 也相同 |
| 3 | 同上，但 id 不同（有的 harness 会改写 id） |
| 2 | 新请求较早的某条 assistant 消息是这条链上一次调用的回复 |
| 1 | 新请求的开头和链上一次调用的请求完全相同（重试，或在后面又加了消息） |

比较 assistant 消息用"签名"：有 tool call 时只看工具名和规范化后的参数，没有时看归一化的文字。不带工具的旁路调用（生成标题之类）不会接进带工具的链。每条链的最后一次成功调用（请求加回复）就是这条链的完整上下文。

**分段**：
- `compaction`：一次不带历史、不带工具、提示里含压缩标记（`export.compaction_markers`）的调用，并且它产出的摘要（至少 20 个字）出现在后面某条链的开头。
- `continuation`：开头含有之前某次压缩的摘要的链。
- `main`：第一条带工具的链；之后带工具的链是 `subagent`；不带工具的是 `aux`（不训练）。
- 模拟用户的链是 `usersim`，不训练。
- 被放弃的对话记为 `aux`：以失败调用结束、后面又开始了新对话的链；自建线一次试次只有一段对话，所以最后一段之前的都算被放弃。

**检查**：每段检查回复是否被截断、有没有没解析成 tool call 的工具调用文字、tool call 参数是不是合法 JSON、有没有不认识的内容块；整次尝试检查有没有 `main`、各段是不是同一个模型回答的、有没有停在一半（最后一条回复是还没有结果的 tool call）。有问题的尝试不导出。

## 11. 导出和合并

`data/export.py` 的 `export_run`：
1. 校验账本，取每道题计入的那个修订，跳过种子。
2. 对每次通过的尝试：核对记录文件的哈希和测评时记下的一致，读一遍记录，还原分段，检查凭据、来源标签和长度（配置了 tokenizer 时）。
3. 去重：把每段消息去掉 tool call id 后序列化、哈希，得到轨迹指纹（也就是 `trajectory_id`），重复的只留一条。
4. 先删掉旧的 `manifest.json`，再写各文件，最后写 manifest（每个文件的大小和 SHA-256）。manifest 不在或对不上，说明导出没写完。
5. 用量统计（`reports/usage.json`）逐行读记录，不把整份记录读进内存；每个记录文件的统计按（大小、修改时间）缓存在 `reports/.usage-files.json`。

`production/merge.py` 的 `merge`：先逐个核对来源导出和它的 manifest，再按命令行顺序找出后面运行里与前面重复的题，然后逐行流式合并三个 jsonl（给 `meta` 加 `run`），按内容名复制任务、环境和基础镜像上下文；从来源 manifest 直接带过来已复制文件的哈希，只为合并后新写的文件重新算。

## 12. 推给总控

`interfaces/notify.py`：监督进程每 5 秒给运行拍一张快照（各方向进度、父题、受阻、饱和、暂停、种子、未评分数等），和上一张比较，变化写成事件追加到 `events.jsonl`（带递增的 `seq`）；运行概况到点时也作为一条事件写进去。然后用 `paseo inspect` 看总控对话的状态，空闲时把还没发过的事件合并成一条消息，用 `paseo send --no-wait` 发过去，并记下发到第几条（`private/desk-notified.json`）。总控对话正在忙时先不发，下一轮再试；对话关闭期间的事件留在 `events.jsonl`，用 `trajevo events` 取。运行结束后，监督进程还会继续尝试发送剩下的事件，间隔逐渐拉长到 5 分钟，最多一天。

## 13. 归档

`production/archive.py`：只处理已经结束的派单（运行结束后是全部）。出题会话的记录逐行重写成增量形式：边读边写，内存里只保留最近 32 个完整请求用来还原后面引用它们的差异，所以几百 MB 的记录也不会占很多内存。会话事件流改成 gzip，读取时自动解压。会话 home 很深，超过 Windows 的路径长度限制，删除时用 `\\?\` 长路径。
