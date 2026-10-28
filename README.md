# TrajEvo

一个自进化的 agent 轨迹数据生产循环：外部测评 → 找能力缺口（以及该加难 / 降难的题）→ 批量采集材料 → 先写 rubric 再按蓝图反向搭建任务 → student 在生成侧做题（含多轮对话）→ 按 rubric 判分（judge 用锚集审计）→ 筛选 → 导出 SFT / 偏好对 → 外部训练 → 下一轮。

v2 的核心分工：

- **阶段 = 指令**：每个阶段是 `prompts/` 里的一份指令（目标、目录约定、产物 schema、底线），由 agent 执行。没有编排器，`prompts/runbook.md` 写明阶段顺序和失败处置原则。
- **代码 = 工具箱**：`trajevo` 只在必须确定的地方出现，每件工具钉死一条不能交给 agent 自觉的不变量。工具里没有任何阶段语义，换基准、换语料、换任务形态都不用改代码。
- **skills = 能力层**：环境适配、场景能力、审查都做成 skill（`SKILL.md` + `scripts/`）。agent 运行中沉淀的新 skill 先审核、再收录。

## 工具箱

| 命令 | 钉死的不变量 |
|---|---|
| `trajevo gateway` | 调用记录完整精确（OpenAI chat 与 Anthropic messages 都记录并拼合流式响应）；key 绑定 endpoint 和模型（请求的模型名一律改成会话的模型，原名记为 `requested_model`）；只转发 `allowed_paths` 里的模型协议路径，其余拒绝并记为 `blocked`；真实密钥由 gateway 注入，agent 只拿到占位 token；管理接口需要只存在于操作者环境的口令 |
| `trajevo spawn` | 隔离与凭据纪律：每个会话一个私有 claude 配置目录（只有 settings 和该角色的 skills）、私有 HOME、最小环境变量；teacher 产物校验后只拷回声明的输出；新 skill 只进暂存区；每次 spawn 写一份带输入/产物摘要的来源记录；多轮会话用会话句柄（同一 cwd / HOME / 配置目录 / key，带锁；第一轮固定发送 open 时复制的 instruction.md；学生的时间预算只计算它自己的轮次；每轮记录 prompt 摘要）；open 时核对解包后的任务与清单一致；Windows 上用 Job Object 保证超时能杀掉整棵进程树，清理能删掉只读文件 |
| `trajevo sim` | 模拟用户在本地运行：user_sim.md 不出本地，调用经本地 gateway 落日志；按学生轮次号记录回复，可安全重复调用；学生轮数上限由代码执行 |
| `trajevo bundle` | 跨机器边界只过白名单：发往生成侧只有 instruction.md + workspace/；取回只有日志、会话记录、最终工作区、CLI 输出，链接 / junction、特殊文件、不可移植的文件名和 harness 配置文件按原因跳过并列入清单，打包后删除生成侧的 rollout 目录；打包任务时强制泄漏关卡（记录必须与当前任务和题面索引一致）；解包流式校验、拒绝路径穿越、Windows 设备名/盘符和只差大小写的重名，保留可执行位，不覆盖已有文件 |
| `trajevo trace` | 训练数据质量判定确定：多份日志合并、切段（主链 / 压缩后续 / 子 agent / 辅助 / 模拟用户）、逐轮查问题、区分基础设施故障与 agent 失败 |
| `trajevo audit` | judge 审计：人工判过分的锚集锁定后不可改；每轮重算 judge 与人工答案的逐条一致率，judge 只能拿到锚的四个输入 |
| `trajevo leakage` | 防泄题（也可用 `--corpus` 逐文件筛查采集来的材料）：对 `task_texts_dir` 的包含率与相同文件检查（拉丁词 + CJK 单字，能读 Office 文档和 GB18030 文本，读不了的二进制默认判不通过）；instruction.md、工作区、user_sim.md 不得带 rubric 的大部分条目原文，发往生成侧的内容不得带 user_sim.md；Office 文档读全部 XML，git 仓库经 git 读出全部历史对象；记录绑定任务内容哈希和题面索引哈希 |
| `trajevo check` | schema 关卡（directions 含硬化链条 / rubric / task 含蓝图与变体 / blueprint / validation / grade / selection / skill / config，config 分 `--side local|generation`），以及唯一的通过与否计算（`check outcome`） |
| `trajevo export` | 证据关卡：按落盘证据重新核对每个候选再导出 SFT 与偏好对，并按训练窗口过滤 |
| `trajevo layout` | 打印一轮迭代的目录约定 |

所有命令输出 JSON。退出码：0 = 成功，1 = 关卡不通过（原因在 `problems`），2 = 用法、配置或工具错误（包括任何未预料的异常）。

## 安装与测试

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -q --cov=trajevo                               # 全部使用假 claude-code 与假模型服务
```

必须装在 venv 里：spawn 会把会话的 HOME / APPDATA 重定向到临时目录，`pip install --user` 装的包在会话里会找不到。入口是 `trajevo` 命令，也可以用 `python -m trajevo`。所有命令的输出固定为 UTF-8（GBK 控制台不会再报编码错误）。

## Dry run（假 claude-code 跑完整一轮）

```bash
export TRAJEVO_GATEWAY_TOKEN=dry
python tests/fakes/fake_upstream.py --port 8199 &                    # 假模型服务（两种协议）
trajevo gateway --config configs/dryrun.yaml &                       # 记录网关
python tests/dryrun_operator.py --config configs/dryrun.yaml --iter 0 \
  --generation-root runs_dryrun/generation --results-dir tests/fixtures/results
```

`tests/dryrun_operator.py` 是一个按 runbook 调用 `trajevo` CLI 的脚本化 operator，覆盖 feedback、design、build、validate、单轮和多轮 rollout、grade、curate、export。真实运行时，operator 是读 `prompts/runbook.md` 的 agent。

## 部署

1. **配置**：复制 `configs/default.yaml` 为本地配置，填写 endpoints（代理地址、模型名，`api_key_env` 指向存放代理密钥的环境变量）。配置文件保持 ASCII。
2. **环境适配**：按 `skills/env-adapt` 逐项实测，写入配置的 `environment` 段。缺这一段时，spawn、trace、export 都会直接报错。
3. **泄漏题面**：按 `skills/task-texts` 把测评题面整理进 `external_eval.task_texts_dir`。
4. **启动 gateway**：本地一个，生成侧一个（同机时可以共用）。设置管理口令 `TRAJEVO_GATEWAY_TOKEN`（只在操作者环境里），`trajevo gateway --config <cfg>`。各 endpoint 的 `api_key_env` 指向的环境变量缺失时 gateway 拒绝启动。
5. **沙箱位置**：`sandbox_root` 的任何上级目录里都不能有 `CLAUDE.md`、`CLAUDE.local.md`、`.claude/CLAUDE.md` 或 `.git`（claude-code 会向上查找并加载它们），spawn 会检查并拒绝。测试里用 `sandbox_check: false` 关掉。
6. **生成侧**：同样的 config 结构，只需 `environment`、`endpoints`、`harnesses`、`gateway`、`sandbox_root`、`cli_templates`；`run_root`、`pool_path`、`rollout.sim_endpoint` 等本地字段直接不写，不需要占位值。不要把测评题面、skills 库、模拟用户契约带过去。
7. **机器级策略文件**：claude-code 的 managed settings / CLAUDE.md（`managed_policy_paths`）对所有会话生效，存在时 `check config` 和 spawn 都会拒绝。
8. **自检**：本地 `trajevo check config --config <cfg>`，生成侧 `trajevo check config --side generation --config <cfg>`（生成侧 gateway 用 `trajevo gateway --side generation`，只需要 harness endpoint 的凭据），然后由 operator 按 `prompts/runbook.md` 跑一轮。
9. **secrets**：`env_passthrough` 不能包含管理口令或任何 `api_key_env`（配置校验会拒绝）。

## 物理隔离

- **本地**：rubric、feedback、外部测评结果、判分、user_sim.md、directions、泄漏题面。teacher 会话、模拟用户、判分、导出都在本地运行。
- **生成侧**：只有经 `bundle` 送来的 instruction.md 和 workspace/。student 和 strong 的会话在这里运行，生成侧 gateway 的日志里只有 student 自己的流量。
- 跨边界只用 `trajevo bundle`；多轮对话每轮额外只传 `--result-out` / `--message-out` 写出的两个文件（export 会核对两个方向）。rollout 循环只由 operator 驱动。`skills/env-adapt/scripts/check_generation_side.py` 可以检查生成侧有没有本地专属文件、真实密钥或与本地文件内容相同的文件。
- 同一系统用户下，agent 知道路径就能读同侧文件、看同用户进程的环境变量。生成侧会话最好用独立的低权限系统用户或容器；做到之前，同一道题的多次尝试依次运行。

## 128K 训练窗口

- harness 的 `context_window`（131072）和 `compact_at_tokens`（100000），通过 `environment.compaction_env` 渲染后同时写进进程环境变量和 settings.json。哪种方式真正生效，由 env-adapt 判定。
- 导出时按 `export.max_tokens`（131072）过滤：配了 `export.tokenizer` 就用 chat template 精确计数，否则按字符估算，CJK 字符按约一字一 token。summary 里会记录 system prompt 加工具定义占的 token 比例。

## 训练数据的证据关卡

curate 只决定"选谁"（`curate/selection.json`），`trajevo export` 会对每个候选重新核对：

1. 任务通过 `check task`，泄漏记录通过，且任务内容、题面索引和泄漏设置自检查以来没有变过；审查结论 `validation/validation.json` 为 `ok`，来自唯一一次成功的 validator 会话，且它审查的就是任务现在的文件；（`validation.require_strong_pass`）至少一次强模型尝试按判分重新计算是通过的；
2. 从原始日志重新算出的 trace 状态为 `ok`，并且没有任何问题。会检查的问题包括：截断、流没有结束标记、空回复、非法的工具参数、没解析出来的工具调用、停在没有执行结果的工具调用上、对话任务没有结束、dialogue.jsonl 与 sim 日志对不上；
3. rollout 运行时的任务版本（`task_sha256`）与当前任务一致；
4. 第一轮发送的就是 instruction.md；单轮任务只有一轮；对话任务之后每一轮都与模拟用户的回复一致、顺序一致，模拟用户看到的每条回复都是学生的真实回答（比较时忽略 BOM、换行符和首尾空白）；
5. 恰好 `grading.n_judges` 个判分，每个判分目录里恰好一次成功的 `grading.judge_role` 会话，其输入就是这个 rollout 的工作区、transcript 和任务的 rubric、instruction；transcript.md 与从日志重新渲染的一致；
6. 用 judge 的判分重新计算通过与否，结果要和角色对得上：`chosen` 必须通过，`rejected` 必须不通过；同一个 rollout 不能被选两次；
7. 配置了锚集时，本轮 judge 的审计一致率不低于 `grading.audit.min_agreement`，并且每个判分都来自审计覆盖过的 judge（endpoint、model）（`mode: refuse`；`warn` 时只记录在摘要的 `judge_audit` 里）。

pool 只收与当前题面索引一致的迭代；测评题面更新后，旧迭代列在 `stale_iterations` 里，重新 export 后才回到 pool。

不满足的会被拒绝，原因写在 `export/summary.json` 的 `refused` 里。

## skills

- 仓库 `skills/`：`env-adapt`（环境适配）、`task-texts`（泄漏题面）、`skill-review`（审核新 skill、检视已收录的 skill）、`corpus-ingest`（材料入库、泄漏筛查、检索）、`direction-ledger`（跨迭代的方向记录与摘要）。
- 运行期沉淀：teacher 把新 skill 写进 scratch 的 `skills_new/<名字>/`。会话成功后，spawn 把它搬进 `skills.library_root/staging/`；审查 agent 用 `skill-review` 审核，通过后移入 `approved/`。**暂存区里的 skill 永远不会被装配。**
- skill 目录里只能有 `SKILL.md`、`scripts/` 和库的记账文件 `_meta.json`；审核哈希覆盖除 `_meta.json` 外的全部内容。
- 每个角色装配哪些 skill，由 `roles.<role>.skills` 决定：默认 `["@library"]`（所有已审核通过的库内 skill），仓库 `skills/` 里的需要按名字列出。只有 `_meta.json` 里 `review.decision == "approve"` 且内容哈希没变的库内 skill 才会被装配。student 和 strong 会话不装任何 skill。

## 目录约定（`trajevo layout`）

```
runs/iter_NNN/                                       # 本地
  feedback/directions.json eval_summary.json
  collect/<direction>/batch/{manifest.jsonl,…}                # 采集的材料，入库到 corpus.dir
  design/<direction>/rubric_k.json
  tasks/<task>/direction.json rubric.json blueprint.json generators/ instruction.md workspace/
              user_sim.md? leakage.json validation/          # 多初始状态：tasks/<task>-s<j>/（initial_state_of）
  tasks/<task>/rollouts/<rollout>/
      gateway.jsonl session.json workspace/ cli/               # 从生成侧取回（重试用 <rollout>-retry2 …）
      dialogue.jsonl sim.jsonl                                 # 本地（对话任务）
      trace.json transcript.md grades/<judge>/{grade.json,.trajevo/judge-*.spawn.json} outcome.json
  audit/<anchor>/<judge>/grade.json                          # 配置了锚集时
  curate/selection.json difficulty.json
  export/sft.jsonl pairs.jsonl summary.json
runs/ledger/events.jsonl                             # 方向记录（只追加）
<corpus.dir>/index.jsonl <domain>/…                 # 本地语料库；隔离区在外面：<corpus.dir>.quarantine/
<grading.audit.anchors_dir>/<anchor>/… anchors.lock.json   # 锚集，在 run_root 之外
<sandbox_root>/{teacher,rollout}/<name>-<随机串>/            # 临时目录，用完即删
<skills.library_root>/{staging,approved,rejected}/
```

## 已知限制

- 只接 claude-code 这一种 harness（spawn 的模板机制留了扩展位）。
- 错误步骤不做 loss masking，通过的轨迹里所有 assistant 回复都参与训练。
- 代理丢弃 reasoning 时，训练数据里只有最终回复（属于部署侧问题）。
- 在同一个系统用户下，agent 如果知道确切路径，仍然能读到同侧的其他文件和同用户进程的环境变量。物理隔离只保证本地专属内容不出现在生成侧；更强的隔离靠部署（独立用户或容器）。
- judge 会执行学生写的代码（`how_to_verify`）。本地 judge 的隔离同样只到私有 HOME / 配置目录 / 最小环境这一层。
- 无网只靠部署保证：bypassPermissions 下 settings 里的 `permissions.deny` 不生效（claude-code 2.1.258 实测 WebFetch 照常执行），学生也能直接用 Bash 联网。生成侧必须在网络层限制出口。
- POSIX 上学生用 `setsid` / 守护进程方式启动的进程不会随超时被杀掉；SIGTERM/SIGHUP 会让 trajevo 先收尾，Windows 上 Job Object 设为 kill-on-close。彻底收干净靠容器或 cgroup。
- 学生会话里 harness 的小模型 / 子 agent 调用被 gateway 改成会话的模型，这些调用产出的段会作为学生数据导出。
- 来源记录和日志由同一用户的进程写成，能防住 agent 的无意越界和常见伪造，防不住有意篡改本地文件的同用户进程。
