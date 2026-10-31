# Changelog

## [0.9.0] - 2026-10-31

- Centralize pipeline/execution examples in configs, add a skills catalog and document current paths versus the proposed independent-run layout. Data's automatic feedback now honors configured results_dir.
- Use one exploratory feedback session organized by business scenarios. Allow source names, links and detailed evidence in its body; delivery hints are optional. Retain per-run timing/cost records.
- Remove the separate feedback extractor and rigid capability tables. Check final tasks for benchmark copying (including long excerpts), benchmark labels and private-answer leakage.
- Rename direction roles/configuration/API/outputs to author/scenario; no legacy aliases are supported.
- Build an explicit shared runtime with pinned Claude Code/Codex versions and common dependencies; author, solver, oracle and verifier reuse it.
- Require approved task base images, reject external COPY --from pulls, and add an image prewarming command. No legacy base-image aliases are supported.

## [0.8.0] - 2026-10-31

- Target tau2-bench / AutomationBench; optional material collection and pure tool tasks.
- Skill-driven authoring via pinned Harbor create-task and rewardkit.
- Native Harbor snapshots and verbatim verifier export; strict success is separate from partial credit.
- Shared isolated verifier for oracle and solver; untouched baseline is diagnostic.
- Removed legacy scenario pipeline and configs; Python >=3.11 required.


## [0.7.0] - 2026-10-31

第二轮实跑（3 个方向、6 道题、11 条轨迹）全部 `too_easy`：出题后没有任何环节会因为太简单把题打回，rubric 是否区分得开好坏解也没被验证过；流程由人逐段驱动，材料一次性采齐。本版把主流程改成两个阶段、自动衔接，每个方向在自己的环境里闭环。

### Features
- **`trajevo data`**：读 feedback.md 的每个方向（`### 方向 N`，任务类型表必须写明单轮/多轮、skills、MCP），每个方向一个长时间的 agent 会话，自己实时采集真实文件、按 Harbor 格式写题、送检、校准、按报告改题，直到 `hub.tasks_per_direction` 道题通过校准；方向之间并行（`hub.directions_in_parallel`）。没有 feedback.md 时先跑阶段一（`--benchmarks` / `--results` / `--previous-stats`）。
- **`trajevo-env`**（方向环境唯一的出口，只依赖标准库）：`status`、`check`、`calibrate [--wait]`、`wait`。宿主服务（`service.py`）只接受本方向工作目录里的题；校准在快照上进行；报告写回 `reports/<题>/r<k>.md`（参考解与空工作区得分、每次执行的得分与 transcript、judge 逐条理由、薄弱条目）。
- **校准**（`calibrate.py`，参考 AutoEnvScaling 的准入）：参考解 `solution/solve.sh` 在任务运行环境里跑（`executor.solve_command`，exec-docker 新增 `run_docker.py solve`：不联网、`$WORKDIR` / `$MCP_DIR` / `$SOLUTION_DIR`），judge 得分 ≥ `oracle_min`；原样工作目录 ≤ `nop_max`；做题 `attempts` 次的通过率（或平均得分 + 标准差）落在 `[low, high]`。判定 accepted / too_easy / too_hard / oracle_failed / nop_nonzero / broken；每题最多 `hub.max_rounds + 1` 轮。
- **并发**：每个方向最多 `calibrate.parallel` 个执行（默认 4），全局最多 `hub.max_containers` 个；judge 共用 `pipeline.concurrency.judge`。
- **Harbor 格式**（`harbor.py`）：题目用 `task.toml` + `environment/{Dockerfile, workspace, skills, mcp}` + `solution/` + `tests/`；`[[metadata.data_sources]]` 声明真实文件来自哪份材料，代码逐份核对。导出的 `export/tasks/` 能被 Harbor 直接读取（已用 harbor 0.25 的 `Task` 和 harbor-rewardkit 0.2 的 judge 模型验证），rubric 转成 Reward Kit 的 agent judge（numeric 0..max_score，按 max_score 加权）。
- **导出**：`sft.jsonl` 只收通过校准的题里得分达标且干净的执行，仍是网关还原的完整上下文（不转 ATIF）；新增 `rollouts.jsonl`（所有判过分的校准执行，带得分）。
- **方向环境镜像**（`skills/exec-env`）：skillsbench 基础镜像 + LibreOffice、poppler、tesseract、ffmpeg、Python 数据栈、claude-code、codex、`trajevo-env`；`run_env.py` 在容器里启动方向会话（工作目录挂载到 /work，经本机记录网关调用模型，密钥只在网关）。
- **模型与上下文**：`harness.direction_model`（例如 `deepseek-v4.1-flash-1017[1M]`，方向会话按 1M 计算、不压缩）、`harness.solve_model`；上游只收到去掉后缀的模型名。做题的压缩窗口在执行方的 harness 设置里（claude-code `autoCompactWindow: 128000`；codex `model_context_window` / `model_auto_compact_token_limit`）。
- 新 skills：`author-task`（出题指南）、`exec-env`；新提示 `prompts/direction.md`。

### Review fixes（对抗式评审，codex）
- MCP 冒烟检查执行的是出题人的代码：配置了 `grading.runtime_command` 时在任务的运行环境里离线执行；否则在本机只给最小环境（不带凭据）。场景流水线同样受益。
- 有执行没能完成或没能判分（基础设施失败用完重试、judge 失败）时，这一轮不出判定、不算用掉（`IncompleteRound`），不再用剩下的几次算通过率。
- 一轮失败时先等所有并行的检查结束再释放这一轮，避免旧执行写进下一轮的目录。
- 报告目录里出题人放的链接会被删掉而不是顺着写；带链接的题、链接形式的题目录直接拒绝。
- 导出的 Harbor 题始终用校准过的 rubric 评分，出题人自己的 tests/ 移到 tests/checks/ 作为辅助。
- hub 重启后，已完成的校准任务仍能被 `trajevo-env wait` 查到。

### Design Rationale
- 方向会话不拿 Docker 权限：材料来自不可信来源、会话有 bypassPermissions，挂 docker socket 等于交出宿主机。会话只能发请求，构建、执行、判分都在宿主上；参考 Harbor 模拟用户的 `chat` 命令，用一个薄 CLI 连接。
- 先小批量出题再按报告补采材料，而不是一次采齐：第二轮采了 195 份材料，真正进题的只有十几份。
- 校准在快照上做：会话在等待结果时可以继续改题，不会改到正在校准的版本；每轮的快照、内部格式和交接目录都留在 `rounds/` 里，可复查。
- 通过率默认按"得分率 ≥ pass_ratio 的次数"算，与训练数据的筛选标准一致；平均得分加标准差作为备选，用于 rubric 粒度较粗的方向。
- judge 的共享代码从 `pipeline.py` 移到 `judging.py`，`trajevo run` 和 `trajevo data` 共用；`type_problems` 移到 `generate.py`，场景和方向共用。

### Notes & Caveats
- `trajevo run`（场景流水线）保留，行为不变。
- 方向会话在容器里运行（`hub.env_command` → `skills/exec-env/scripts/run_env.py`）。在本机运行（`agents.cli`）没有文件系统隔离，会话能读到校准记录、改 state.json，所以必须显式打开 `hub.local_session: true`（测试或可信运行），工作目录也不能位于 git 仓库或含 CLAUDE.md 的目录之下。
- trajevo-env 的服务默认监听 127.0.0.1（Docker Desktop 下容器经 host.docker.internal 能访问到）；原生 Linux 的 Docker 要把 `hub.bind_host` 设成 docker 网桥地址。
- `nop_max` 默认 0：rubric 里"文件存在""原文件未被改坏"这类本来就成立的条目会让校准失败，`author-task` 里写明了；试点中过于苛刻可调高。
- 判分、出题、做题用同一个模型时，校准拦得住"太简单"，拦不住 judge 自身的偏差；`agents.roles.judge.model` 可以单独换 judge。
- Harbor 导出里的 Reward Kit judge 需要在 `[verifier.env]` 里配置 judge 的 API key 才能在 Harbor 里实际评分。

## [0.6.0] - 2026-10-30

第一轮实跑发现：任务数据全部由出题 agent 用脚本合成，采集的真实材料一份都没进入任务（任务文件与材料的 8-gram 重合为 0），workspace 只有政策或 README；采集到的多是参考文本和 LLM 对话训练集。本版让"采集真实文件 → 原样放进 workspace"成为可核验的流程。

### Features
- **feedback 写明任务类型**：每个方向一张任务类型表（交互、是否带 skills、是否带 MCP、数据），只定类型，具体 skills / MCP 由出题时设计；代码检查每个方向都写了。
- **场景带任务类型**：`with_skills`、`with_mcp`、`substrate`（files / tools / mixed）、`modality`；`generation.min_file_share`（默认 0.5）保证文件型场景的比例；出题结果要与场景类型一致（要求带的 skills / MCP 必须有，不要求的不能有）。
- **材料用法与核验**：采集的 manifest 必须写 `kind`（data / document / code / media / reference）和 `format`，reference 不超过一半（`collect.max_reference_share`）；细化为每份材料标 `as_is` / `excerpt` / `reference`；出题后代码核对 `as_is`（与原文件一致，忽略换行差异）和 `excerpt`（大部分内容来自原文件，二进制按字节片段），没用上就打回；结果写进 `build.json`、`stats.json`（`real_files`）。`task.json` 新增 `data_sources`。
- **泄漏检查读得懂真实文件**：PDF 用可选依赖 `pypdf` 读取，没有文字层的扫描件按图片处理；gzip / bz2 / xz 流和 zip / tar 包逐个成员读取（可嵌套）；其他二进制（抓包、旧版 xls/doc、地震波形、字体、编译产物…）读取其中的可打印片段（ASCII 和 UTF-16LE，相当于 `strings`）比对；数组、音视频、3D 模型直接允许。只有打不开的压缩格式（7z、rar…）和超过 `max_text_file_bytes` 的文件判为无法检查。
- 隔离材料时，被删掉的 manifest 行随文件一起存进隔离目录的 `manifest.jsonl`，放回时来源和许可不丢。
- **judge 在任务的运行环境里核验**：新增 `grading.runtime_command`（执行侧提供的命令模板）。配置后 judge 的目录里多一个 `run_in_runtime.py` 和任务的 Dockerfile，可以在任务环境里离线执行命令（LibreOffice 重算、任务自带的工具和测试），不再受评分机器上装了什么的限制；exec-docker 的 `run_docker.py check` 实现了它。
- **exec-docker 隔离 MCP 数据**：MCP 目录归 `mcp` 用户、权限 700，服务经 root 拥有的启动器 `trajevo-mcp` 以 `mcp` 身份启动（sudo 只放行这个启动器）；agent 只能通过工具访问数据。harness 镜像加装 sudo。
- collect / feedback skills、scenarios / refine / builder 提示按"真实文件是工作对象"重写；明确不收 LLM 对话训练集和合成数据集。

- **轨迹检查认得 skill 注入**：agent 调用 Skill 工具后，claude-code 把 skill 正文作为 user 文本放在 "Launching skill: …" 结果后面；这是 harness 上下文，不再算作"多出来的用户轮次"（只按实际启动的 skill 数量剔除）。
- **只缺分析报告时重新分析，不重跑**：`trace.json` 缺失而 `exec.json` 和 `out/` 都在时，从 `out/` 重新分析；已判分的 outcome 同步新的 clean 结果。分析逻辑改了之后，删掉 trace.json 再跑一次 execute,accept 即可。
- **模拟用户的空回复不再当作结束对话**：上游内容过滤会让模拟用户返回空内容（finish_reason=content_filter），以前被当成用户结束对话，attempt 记为"正常结束但没完成"并被判低分；现在空回复会重试（`sim.retries`，默认 2），仍然为空就报错，trajevo 记为 infra_error 并重跑，不算到 agent 头上。只有结束标记才结束对话。

### Notes & Caveats
- 破坏性：Scenario、Variant 的字段变了（`materials` 改为 `{file, use}` 列表），旧的 scenarios / variants / manifest 需要重新生成。
- `tools` 型场景仍可只把材料当参考；文件型比例由 `min_file_share` 控制。

## [0.5.1] - 2026-10-30

第一次用真实模型跑通（tau2-bench / AutomationBench 方向，执行在不联网的 Docker 容器里）时补上和修正的部分。

### Features
- `trajevo feedback --benchmarks <说明> --texts-out <目录>`：没有测评结果时直接基于测评题目写反馈（agent 用 fetch-* skills 取题、读代码和论文），并同时写出防泄漏用的测评题面；feedback.md 会与这些题面比对。
- `skills/exec-docker`：每次执行一个容器（`--internal` 网络 + 中转容器，只能访问宿主机上的记录网关）；Ubuntu 24.04（基于 `skillsbench-ubuntu-base:cc`）/ 22.04 的 harness 镜像，非 root 用户运行 claude-code；任务 Dockerfile 叠在 harness 镜像上，按内容缓存。exec-local 的执行逻辑拆成钩子供它复用。
- `generation.runtime`：把执行环境（基础镜像、不联网、已装工具）告诉场景、细化和出题 agent。
- 执行方回传 `mcp_state/`（MCP 目录的最终状态），评分者可以核验通过工具做的数据库修改。

### Fixes
- claude-code 会在 `messages` 里发送 `role: system` 的上下文（例如可用的 agent 类型）；之前被当成用户轮次，导致单轮任务被判为"多了一轮"。现在保留为 system。
- 固定模型时去掉 `[1M]` 之类的上下文后缀（上游收到的模型名不带它）。
- 泄漏检查能读 Latin-1 文本（之前含版权符号的许可证文件会被当成读不了的二进制）。

### Notes & Caveats
- 模拟用户只能说话：需要"用户侧也有工具"的场景（τ²-bench 的 dual control）要写进剧本或改成 agent 的工具。
- judge 在宿主机上运行，只看文件、transcript 和 MCP 状态，不在任务容器里执行程序。
- exec-docker 里 MCP 目录归 agent 用户所有，agent 理论上能绕过工具直接读写状态文件；评分者能从 transcript 看到。

## [0.5.0] - 2026-10-29

重写。主流程只做"生成数据 → 获取轨迹 → 验收"，其余都交给 skills 和执行方。

### Features
- **主流程**：输入是 `feedback.md` 和材料目录；三个阶段 `generate` / `execute` / `accept`（`trajevo run --only` 可分阶段跑）。每道题一条串行链（build → 交接 → k 次执行 → 还原 → 判分），所有题并发，层与层之间不设屏障；每类调用有独立的并发上限；产物存在即跳过，中断后可续跑。
- **分层生成**：场景（`scenarios.jsonl`）→ 细化（`variants/<场景>.jsonl`）→ 任务。每层只生成一部分字段，代码校验、近似重复检测、分配编号；数量由 `generation.{max_scenarios, variants_per_scenario, max_tasks}` 控制。出题人只拿到所选情境用到的材料。
- **环境格式**：`task.json` / `instruction.md` / `rubric.json`（只留本地）/ 可选 `Dockerfile`（只描述运行环境，不得 COPY 任务文件）/ `workspace/`（映射到执行方的 `<prefix>/<workdir_name>/`）/ 可选 `skills/`、`mcp/` / 多轮必需的 `user_sim.md`。单轮或多轮必须事先声明。
- **交接**：`handoff` 按组件生成交接目录和 `handoff.json`（组件的放置或启动方式、sha256）；不含 rubric，也不含内部编号（`workdir_name` 中性，`handoff_id` 不透明）。执行契约：`executor.command` 写回 `gateway.jsonl`、`workspace/`、`result.json`。
- **rubric 改为分数范围**：每条 `max_score`（默认 5）和 `guide`；judge 逐条打分，多个 judge 取中位数，得分率 ≥ `grading.pass_ratio` 即通过。
- **轨迹**：从记录网关的日志还原模型真正看到的上下文，按压缩切段；判定执行状态（infra_error 重跑、timeout 算失败）；核对轮次：第一轮必须是 instruction.md，多轮任务后续每轮都必须是模拟用户的原话（tag 包裹的 harness 上下文忽略），且对话由模拟用户结束。
- **skills**：`feedback`、`collect`、`fetch-github`、`fetch-hf`、`fetch-arxiv`（标准库脚本，可离线测试）、`mcp-template`、`exec-local`（执行方示例，含记录网关 `scripts/gateway.py`）；`task-texts` 保留。命令 `trajevo feedback` / `trajevo collect` 用这些 skills 产出主流程的输入。
- **同一个模型**：顶层 `model` 用于本地 agent、执行（`{model}`）和模拟用户；角色可单独覆盖。

### Design Rationale
- v0.4 有约 5800 行，复杂度主要来自"没有编排器、由 agent 担任 operator"：每一步都要证据链防止它出错，本地与生成侧之间的搬运也全由代码钉死。v0.5 由代码编排（确定性的地方用代码），只在需要判断的地方调模型，src 只剩 9 个模块（约 3400 行）。
- 远端执行的方式（容器、Harbor 式沙箱、集群）因部署而异，交给执行方的 skill；代码只定义交接和回传的契约。
- 轨迹用记录网关的日志而不是 harness 自己的轨迹，任何 harness 都能还原真实上下文；模拟用户放在执行侧，因为它要看到 agent 的结果才能决定下一句。
- 分层生成让每一步都可检查、可并发、可去重，也让材料按需下发。

### Notes & Caveats
- **破坏性变更**：旧的 `spawn` / `bundle` / `sim` / `check` / `audit` 命令、`prompts/runbook.md`、`env-adapt` / `skill-review` / `corpus-ingest` / `direction-ledger` 等 skills、v0.4 的配置格式和目录结构全部删除（git 历史里还有）。v0.4 的运行目录不能在 v0.5 中续跑。
- 记录网关从主代码移到 `skills/exec-local/scripts/gateway.py`（仍需要安装 trajevo 包）；`trajevo gateway` 命令删除。
- 默认整个过程用同一个模型，judge 与执行者同源时有自评偏差的风险，可以用 `agents.roles.judge.model` 换成别的模型族。
- 训练数据带有执行侧 harness 的系统提示与工具格式：执行用的 harness 应与学生模型部署时的 harness 一致。
- `exec-local` 在本机运行、不构建 Dockerfile；需要容器的任务应使用基于容器的执行方 skill。
- 只读 claude-code 审查后的修正：exec-local 拒绝位于 CLAUDE.md / git 仓库之下的 scratch 目录、网关日志与 agent 目录分开、网关 URL 不进进程环境、默认把 harness 端点固定到本次的模型；材料中的 git 仓库整体经 git 检查，清单可以指向目录；feedback.md 和清单说明文字过泄漏检查；材料改为白名单（只允许筛查时列入索引的条目）；模型拒绝 agent 请求记为 `agent_error`（不重跑、计入失败）；未能表示的内容块（如服务端 web search）和由其他模型服务的段不导出；`handoff` 拒绝覆盖非空且不是交接目录的目录；scenarios / variants 先写临时文件再落最终文件；judge 失败在续跑时重判，且不作为偏好对的反例；`_quotas` 不超过 `max_tasks`；泄漏检查移出事件循环；GB18030 测评题面；`trajevo feedback` 可读上一轮的 stats.json。
- 已知限制：生成的任务之间（第三层）还没有做近似去重；`.git` 里除对象外的文本（hooks、config）不检查；网关不记录非 JSON 的 POST；隔离只靠目录与环境变量。

## [0.4.0] - 2026-10-28

依据部署方的上游反馈（`trajevo-UPSTREAM_FEEDBACK.md`，F1–F12）。

### Features
- **材料采集阶段（F1）**：新阶段 `prompts/collect.md`，按 feedback 的 `material_requirements` 批量采集；新 skill `corpus-ingest`（按内容去重、规范化、`index.jsonl` 只追加、提示疑似个人信息、检索、拒绝批次外的路径；隔离区放在语料库外的 `<corpus>.quarantine/`，build 拿不到）；`trajevo leakage --corpus <dir>` 逐文件对测评题面筛查（跳过 `index.jsonl`，目录不存在时报错）。新角色 `collector`。build 先查语料库，缺了才现场补搜。
- **派生闭环：加难 / 降难（F2 / F6）**：Direction 新增 `kind`（`new_capability` / `hardening` / `easing`）、`derived_from`、`round`、`continues`、`rationale`；DirectionsFile 新增 `material_requirements`。`check directions --config` 核对派生链条：原题存在、`round` = 原题深度 + 1、不超过 `lineage.max_rounds`（默认 3）、同一道题只派生一次（链条从最新的题继续）、同一文件里不重复派生。curate 不再丢弃全对的题，改列入 `hardening_candidates`，一直做不对的列入 `easing_candidates`；feedback 必须用上 `difficulty.json`；design / build 在原题的 rubric、蓝图和生成器上改。新 skill `direction-ledger`：记录每轮的方向、导出量和测评分数，输出不超过 1000 字的摘要（✔ / ✘ / ?，派生链条按原题显示深度）；feedback 会话用 `summary --with-eval` 在本轮测评正式记录之前就能看到它。
- **判分（F3）**：判决可带 `failure_class`（多数票合并时保留）；文档建议 judge 用与 designer 不同的模型族；**锚集审计**：新模块 `audit.py` 与命令 `trajevo audit lock|check`，配置 `grading.audit`（`anchors_dir`、`min_agreement`、`mode: refuse|warn`）。judge 只能拿到锚的四个输入（核对输入名集合），锚集锁定后任何改动、锁定后新增的锚都让审计失败；锚的工作区里不能有 harness 文件；export 重算审计，`refuse` 时不达标本轮不导出，并且每个 rollout 的判分必须来自审计覆盖过的 judge（endpoint、model、prompt 摘要；spawn 记录新增 `endpoint`、`model`）；所有判分只能有恰好四个输入；`warn` 时只记录；审计文件损坏或锚集目录缺失不会让 export 崩溃。
- **多初始状态（F4）**：不改 rubric schema，用约定实现：每个初始状态一个任务目录，基础任务的 rubric、direction、instruction、generators 由 operator 原样复制，蓝图写 `initial_state_of` / `initial_state_seed`；`check task` 要求这三份文件字节一致、工作区不同；export 记录 `initial_state_of`。
- **蓝图（F5）**（代码只查覆盖关系：不重跑生成器、不核对 URL 来源；"大段数据不能手写"最终靠审查和 prompt 约束）：build 先写 `blueprint.json`（目标、难点、信息边界、逐条 acceptance、执行基底、生成器、原样拷贝的材料），`check blueprint` / `check task` 校验：acceptance 恰好覆盖 rubric 且不为空、信息边界不全空（对话任务要有 `conversation`）、生成器脚本在 `generators/` 下且存在、超过 `build.inline_limit_bytes`（默认 8 KB）的工作区文件必须由生成器产出或在 `materials` 中声明（`corpus:` 来源要与语料库文件字节一致），`.git/` 不计（`build.require_blueprint` 默认开）。
- **Direction 的 `language` 改为必填**：由 feedback 按测评数据填写（design / build 看不到测评数据）。
- **配置与 CLI（F7–F12）**：
  - 删除 `generation.language`，语言由方向和测评数据推断，direction 的 `language` 仍可强制。
  - 生成侧配置不再需要 `run_root`、`pool_path`、`rollout.sim_endpoint`（改为可选，用到时由 `require_*` 报错；`check config --side local` 仍要求它们）。
  - CLI 输出固定 UTF-8（GBK 控制台不再崩溃）；新增 `python -m trajevo`；README 写明必须用 venv 安装。
  - 文档更正：bypassPermissions 下 `permissions.deny` 不生效，不是出网控制手段（之前的文档写错了）。
  - gateway 对 HEAD 探测（如 `HEAD api/hello`）本地回 200、不转发，记为 `probe` 而非 `blocked`。

- **审查后的修正**（两轮）：第二轮验证审查又报了 12 条（0 高），修了 11 条：`derived_from` 统一写法（`\\`、`./`、结尾 `/`，比较不区分大小写）；只有产出过学生 rollout 的派生才"占用"原题（构建或审查失败的派生不会锁死原题，重跑本轮关卡也不会卡在自己的设计上）；不能从初始状态变体派生；对话任务的变体也要共享 `user_sim.md`，变体之间工作区和 seed 不能重复；`check task --config` / `check blueprint --config` 与 export 用同样的语料库核对；build 现场取材改为声明 URL 并经 `collect_new/` 交给 operator 入库；方向记录对"先练后测"的种子方向也给出 ✔ / ✘；judge 身份加入 prompt 摘要并要求恰好四个输入；锚的工作区不能有 harness 文件；早期 `direction.json` 读不出时报问题而不是丢掉整个 feedback 会话。未改：生成器不重跑（设计边界，已写明）。第一轮只读 claude-code 审查报了 18 条（1 高 7 中 10 低），均已处理：大文件规则误伤真实材料（新增 `materials`、`.git` 不计）、生成器可随便指一个文件、语言实际上没人推断、方向记录的调用顺序不可能执行、变体流程跑不通、同一道题可反复派生、审计没绑定判分用的 judge、隔离文件仍会给到 build，以及若干低级问题（语料筛查漏洞、validate 没带 `--config`、F11 残留注释、蓝图可为空、锚集新增与崩溃、链条显示、"持续 0 分"没有方向类型、`variant_of` 一词两义）。配置段 `hardening` 改名 `lineage`。

### Design Rationale
- 新增的都是"agent 做判断、代码钉死可检查的部分"：蓝图内容由 agent 写，代码只查覆盖关系和大文件来源；硬化方向由 agent 选，代码只查链条；锚集由人标，代码只管锁定和一致率。
- F4 用目录约定而不是 schema 扩展，因为 bundle、任务摘要、泄漏检查和 export 都以"一个任务目录"为单位，约定方案不改这些工具。
- 锚集审计默认 `refuse`：judge 判错会同时污染 SFT 正例和偏好对；没有配置锚集时不阻塞，只在摘要里写 "not configured"。

### Notes & Caveats
- 破坏性：配置里的 `generation` 段要删掉（会被拒绝）；`rollout.sim_endpoint` 不再默认为 `teacher`，本地配置要显式写；Direction 必须有 `language`；没有 `blueprint.json` 的旧任务不能通过 `check task`（可临时设 `build.require_blueprint: false`）；配置了锚集后，没有 `iter_NNN/audit/` 的旧迭代重新 export 时会被拒绝（`mode: refuse`）。
- `leakage --corpus` 只是早期筛查；任务本身仍在 validate 阶段做完整泄漏检查。
- 硬化需要的输入（原题蓝图、学生通过的 transcript）由 operator 作为 spawn 输入给出，代码不自动拼装。

## [0.3.1] - 2026-10-27

### Features
- **审查结论进入 export 证据关卡**（参考 Auto Research Loop 的"只认绑定当前内容摘要的审查结果"）：新增配置段 `validation`（`role`、`output`、`require_strong_pass`、`strong_harnesses`）。export 对每个任务要求：
  - `validation/validation.json` 为 `ok`，来自该目录里恰好一次成功的 validator 会话（未超时、退出码 0），其输入摘要等于任务当前的 `workspace`、`rubric.json`、`instruction.md`（对话任务再加 `user_sim.md`）；
  - 默认还要求至少一个强模型 harness 的 rollout 按判分重新计算为通过：这次尝试要跑在任务的当前版本上、经过与导出 rollout 相同的轮次与 transcript 核对、trace 不是 `infra_error`，判分来源可核对；一次读不出的尝试不会挡住另一次通过的尝试，拒绝原因按尝试逐条列出。
  - 任一条不满足，该任务下所有被选中的 rollout 都拒绝，原因以 `task:` 前缀写进 `refused`；任务级结果在一次 export 内缓存。
- 判分与审查共用"恰好一次成功会话 + 输入摘要核对"的逻辑（`_the_session`、`graded_outcome`、`attempt_problems`）。
- `spawn teacher`：会话超时或退出码非 0 时不再算成功（`ok: false`，产物不拷回），与 export 对判分 / 审查会话的要求一致。
- `validation.output` 拒绝绝对路径、盘符和 `..`（Windows 与 POSIX 写法都检查）。
- 一轮只读 claude-code 审查后的修正：旧版本任务上的强模型通过不再算数、带提示的强模型尝试不再算数、单次读不出的尝试不再挡住整道题、拒绝信息提示删除整个产物目录重做。暂缓：同一工作区在一次 export 中被重复计算摘要（性能）。

### Design Rationale
- runbook 早就规定"审查不过、强模型做不出的题不进 rollout"，但之前只靠 operator 自觉；按 v2 的原则，什么能进训练数据必须由确定的关卡判定。
- 关卡要回答的是"这道题在当前版本上能被做出来"，所以任意一次干净的强模型尝试（含 `-retry<N>`）通过即可，不限制重试次数；可用 `require_strong_pass: false` 关闭。

### Notes & Caveats
- 破坏性：没有审查记录或审查早于任务修改的旧任务，重新审查前不能导出；对话任务的审查必须把 `user_sim.md` 作为输入；任务改过之后强模型要重新实测；超时但写出了合格产物的 teacher 会话现在算失败，需要重跑。

## [0.3.0] - 2026-10-27

### Features
- **架构倒置**：阶段改为指令（`prompts/runbook.md` + feedback/design/build/validate/rollout/grade/curate 七份阶段指令 + 模拟用户契约 `sim_contract.md`），代码改为工具箱。删除 `stages/`、`loop.py`、`agent_cli.py`、`prompt_loader.py`、v1 的 eval 阶段和 codex 的 Phase 0 脚本。
- **工具箱**（`trajevo gateway|spawn|sim|bundle|trace|leakage|check|export|layout`，输出 JSON，退出码 0/1/2）：
  - `spawn`：每个会话一个私有 claude 配置目录（只有 settings.json 和该角色的 skills）、私有 HOME（按 `environment.home_env_vars` 重定向）、最小环境变量、绑定 endpoint 的 gateway key；teacher 单次尝试，产物校验后只拷回声明的输出；rollout 用会话句柄（open/turn/close），跨轮复用 cwd/HOME/配置目录/key，整段对话一个截止时间。
  - `gateway`：新增 Anthropic messages 记录（流式重组，容忍重复的 message_start）、带口令的管理接口（register/unregister/inflight）、日志记录 key/endpoint/kind、真实密钥由 gateway 注入。
  - `sim`：本地模拟用户，dialogue.jsonl 记录对话，`[DONE]` 契约来自配置文件，代码强制 `max_turns`。
  - `bundle`：本地与生成侧之间的白名单打包（带 sha256 清单），打包时强制泄漏关卡并拒绝含 rubric/user_sim 内容的工作区，解包拒绝链接、路径穿越、白名单外文件，且不覆盖已有文件。
  - `trace`：多份日志按时间合并；Anthropic 归一化（唯一转换点）；`usersim` 链；`dialogue_hit_turn_limit` / `dialogue_not_finished`；历史轮次也查问题；只统计模型调用（忽略 count_tokens），区分 infra 与 agent 失败。
  - `export`：证据关卡，重核 rubric、泄漏记录（含任务内容哈希）、trace、对话结束、重新计算的通过与否；记录 system+tools 的 token 占比。
  - `check`：directions/rubric/validation/grade/outcome/selection/skill/config。
- **skills**：`env-adapt`、`task-texts`、`skill-review`（SKILL.md + scripts/）。新 skill 进暂存区，审核后才可装配。
- **配置**：窗口默认 128K（131072 / 压缩阈值 100000 / 导出上限 131072）；新增 `environment`（由 env-adapt 写入，缺失即报错）、`external_eval`、`corpus`、`generation.language`、`skills`、`rollout.max_turns/sim_*`、角色 `model/skills/env_passthrough`；`configs/default.yaml` 保持 ASCII。
- **Direction** 新增 `conversation`、`language`；新增 `Selection` schema。

- **第一轮审查后的修正**（3 个 claude-code 只读审查：Skeptic / Architect / Minimalist）：
  - 安全边界：解包拒绝盘符、`:`、Windows 保留名、结尾的点/空格和路径穿越，并核对解析后的路径仍在目标目录内；pack-result 打包后删除生成侧 rollout 目录；跳过符号链接并列入清单；spawn 拒绝在含 `CLAUDE.md` / `.git` 的上级目录下建沙箱；TEMP/TMP/TMPDIR 重定向进 scratch。
  - 泄漏：分词改为拉丁词 + CJK 单字；读取 Office XML；读不了的二进制默认判不通过（`allow_unchecked_binaries`）；记录绑定题面索引摘要（索引或泄漏设置变了即失效）。
  - 证据链：每次 spawn 写 `<role>-<attempt>.spawn.json`（输入/产物摘要）；export 校验判分来源、任务版本、对话每一轮的 prompt 摘要与模拟用户回复逐字一致、选择不重复，单项不合格只拒绝该项。
  - 会话：`.session.lock` 文件锁；`--resume` 必须有 session_id；截止时间先于 session_id 检查；`registration_lost`（gateway 重启）归为 infra 失败；trace 的判定顺序固定为 timeout → registration_lost → 日志未写完 → 不支持的协议 → 无成功调用 → 最后一次是 infra 失败 → cli_failed → 无主链 → ok。
  - 重试：每次尝试一个 rollout 目录，重试用 `<id>-r<N>`，`trace --stats` 按尝试汇总；删除"重开时归档旧尝试"。
  - Windows：进程以 CREATE_SUSPENDED 启动、加入 Job Object 后再恢复，超时能杀掉孙进程。
  - 其他：`check task`；新增 `trajevo job`（后台运行长命令）；任何未预料的异常退出码都是 2；gateway 缺凭据环境变量时拒绝启动；日志坏行容忍并计数；sim 重试时幂等追加；角色 `skills` 默认 `["@library"]`，库内 skill 必须有审核通过记录且哈希未变。
  - skills：env-adapt 去掉 probe 模式（删除 `probe_chain.sh`），`check_generation_side.py` 改为分块扫描密钥并可与本地 run 根目录比对文件哈希；skill-review 的 `decide.py` 支持 `--from review_decisions.json`。
  - 拒绝的建议：去掉多份日志合并（计划 C8 要求保留）以及若干措辞类意见。
- **第二轮审查后的修正**（同样三个视角，验证第一轮修复并找新问题）：
  - gateway：只转发 `gateway.allowed_paths` 里的模型协议路径（POST），其余 403 并记为 `blocked`，会话拿着注入的真实密钥也碰不到代理的管理 / key 路由；key 注册时绑定模型，请求里的模型名一律改成会话的模型（原名记为 `requested_model`）；不再在 rollout 目录被删后重建它（晚到的日志丢弃）；unregister 不再丢弃同一日志的锁和序号。
  - 发给学生的内容：第一轮固定发送 open 时复制的 instruction.md（`--prompt-file` 只用于后续轮次）；export 核对第一轮、单轮任务只有一轮、模拟用户看到的回复就是学生的回答；摘要忽略 BOM / 换行符 / 首尾空白；`spawn turn --result-out` 与 `sim next --message-out` 写出原样文件，operator 只搬文件。
  - sim：`--turn` 必填，按学生轮次记录回复，同一轮同一回复重复调用返回已有回答（`replayed`），轮次乱序或回复不同直接报错；文件锁；空消息报错；第 `max_turns` 轮的回答不是结束就直接 `limit_reached`，不再多跑一轮注定作废的学生轮次；trace 以 dialogue.jsonl 为准并与 sim 日志交叉核对；有 user_sim.md 的任务没有对话也判 `dialogue_not_finished`。
  - 判分证据：`grading.n_judges`（恰好这么多判分）、`grading.judge_role`；每个判分目录恰好一次成功会话；transcript.md 的摘要纳入来源核对，且必须与从日志重新渲染的一致。
  - 时间预算：学生的预算只计算它自己的轮次（`budget_s` / `used_s`），轮间等待不算；预算用尽时若服务端在故障（排除被杀掉的那次调用）判 `infra_error`；gateway 丢 key 优先于 timeout。
  - harness 配置文件：`harness_files`（`CLAUDE.md`、`.claude/`、`.mcp.json`、`AGENTS.md`…）在任务工作区里被 `check task` / `pack-task` 拒绝，在取回时跳过。
  - 文件系统：Windows junction / 重解析点按链接处理（不跟随、不复制、不打包）；特殊文件跳过；删除时清除只读属性并检查结果（记录 `scratch_removed`）；result bundle 跳过不可移植文件名和只差大小写的重名，不再整个失败；解包流式校验、拒绝只差大小写的重名、保留可执行位；`pack-result` 拒绝打包带有本地文件的目录；scratch 名缩短。
  - spawn：open 加锁并核对解包后的任务与 `.bundle.json` 清单一致；总是用最新返回的 session id 续跑；`compaction_env` 可用 `{model}`；轮次中刷新 scratch 的 mtime。
  - leakage：instruction.md 与 user_sim.md 也检查 rubric（任一 critical 条目原文即拒绝），instruction.md 也检查 user_sim.md；整文件判断 NUL、UTF-8 / GB18030 严格解码、PDF 等已知二进制直接判为不可检查；Office XML 只在段落 / 单元格边界断词；题面摘要不再重建索引（export 每次只算一次）。
  - 配置：`env_passthrough` 不能包含管理口令或任何 `api_key_env`；`sandbox_max_age_h` 必须比最长超时多一小时；skills 目录不能与 sandbox 或彼此重叠；`check config --side generation`。
  - skills：只有 `_meta.json` 不计入审核哈希，其他 `_*` 条目不再允许。
  - export：pool 只收与当前题面索引一致的迭代（`stale_iterations`）；token 计数失败只丢弃该段；不再 `trust_remote_code`。
  - 重试命名改为 `<id>-retry<N>`（`-r<N>` 会把 `student-r1` 这类独立尝试误并）。
  - 删除 `trajevo job`：它不钉死任何不变量，还会在生成侧留下学生回答；长命令由 operator 的 shell 后台运行。
  - 文档：rollout 循环只由 operator 驱动（派生会话没有管理口令）；强模型实测目录 `rollouts/strong-<k>`；生成侧 config 的范围；env-adapt 增加 `allowed_paths` / `requested_model` 核对。
  - 暂缓（第二轮）：`analyse` 多次解析同一份日志（性能，低）；会话锁不检查持有进程是否存活（`timeout_s + 600` 后视为过期）；`selection` 的 `source` / `task_dir` 字段冗余（保留，export 会核对）。

- **第三轮审查后的修正**：
  - transcript.md 以原样字节写出、export 以字节比较（之前带 `\r` 的工具输出在任何平台都会让 export 永久拒绝该 rollout）；`write_jsonl` 用私有临时文件，pool 重建加锁。
  - sim 的轮数上限按学生轮次（`--turn`）而非模拟用户调用次数计算；trace 的 `dialogue_hit_turn_limit` 同样按学生轮次。
  - 判分来源：超时或非零退出的 judge 会话不算成功；spawn 记录 `prompt_sha256`。
  - 工作区完整性：result 的清单解包后留在本地 `.bundle.json`；除链接外有文件没带回、或 close 时有文件读不出，trace 记 `workspace_incomplete`，不导出。
  - spawn close：首次 close 记录注册状态再注销，重跑 close 不再误判为 gateway 重启；读不出的文件列入 `uncopied` 而不是让 close 永远失败；删除时先恢复目录权限（学生 `chmod 000` / `a-w`）。
  - 进程：Windows Job Object 设 kill-on-close；CLI 收到 SIGTERM/SIGHUP 时按 Ctrl-C 收尾（杀会话、注销 key）。
  - teacher 输入里的 harness 配置文件（如测评结果里的仓库快照带 `CLAUDE.md`）不复制进 scratch，记在 `excluded_from_inputs`。
  - leakage：去掉"任一 critical 条目原文"规则（中文按字切分时会误伤合理的任务说明，交给 validate 审查）；Office 文档读全部 XML 部件（批注、属性、图表…）；工作区里的 git 仓库经 `git cat-file --batch-all-objects` 读出全部历史，不再整体判为二进制。
  - 配置：`env_passthrough` 的密钥检查不区分大小写；`roles/harnesses.<x>.settings` 合并进 settings.json（例如 deny web 工具）；`environment.unparsed_tool_call_patterns`（模型族相关的"没解析的工具调用"特征移出代码）；`managed_policy_paths`（存在即拒绝）；`gateway --side generation` 与 `check config --side generation` 只要求 harness endpoint 的凭据。
  - 偏好对同样按训练窗口过滤；transcript 中"模拟用户"标注改为整块精确匹配；direction id 大小写不敏感地唯一。
  - 暂缓（第三轮）：POSIX 上 `setsid` 逃逸的进程与独立系统用户切换（文档说明，交给容器/cgroup）；网络出口（部署保证，env-adapt 第 8 项实测）。

### Design Rationale
- 按 v2 计划第 15 节：代码只放任何场景都成立、而且必须确定的东西；会随场景变化的能力做成 skill；信息隔离靠物理位置；模型选择是部署问题。
- 证据关卡放在 export：curate 由 agent 决定，但"什么能进训练数据"必须是确定的。
- 会话句柄而不是"每次 spawn 一个新环境"：claude-code 的 `--resume` 依赖同一 cwd 与配置目录。
- 管理接口取代进程内注册：spawn 和 sim 是独立的 CLI 进程，且必须防止 agent 自己注册 key。

### Notes & Caveats
- 破坏性变更：v0.2 的 `trajevo run/status/segments`、阶段标记、`max_error_ratio`、`hooks.train_cmd`、`eval` 配置段全部移除；重试与否由 operator 决定。
- rubric 泄漏检查按字段整段匹配（防止重新序列化的 rubric 绕过 shingle 检查）。
- `prompt_loader` 不再使用而删除（计划写的是保留）：阶段指令由 operator 直接读取，不经代码加载。
- 同一系统用户下的读取与伪造（读 /proc 环境变量、改本地文件）只在文档中说明，代码层面不处理；部署时用独立用户或容器。
- 破坏性变更（第二轮）：`sim next` 需要 `--assistant-file` 与 `--turn`；`spawn turn` 第一轮不接受 `--prompt-file`；session.json 的 `deadline` 改为 `budget_s` / `used_s`；bundle 清单的 `skipped_symlinks` 改为按原因分组的 `skipped`；`trajevo job` 删除；重试后缀改为 `-retry<N>`；判分目录必须恰好 `grading.n_judges` 个。第三轮：泄漏规则不再拒绝单条 critical 条目原文；`copy_tree` 返回读不出的条目列表；trace 新增 `workspace_incomplete`。

## [0.2.0] - 2026-10-23

### Features
- **隔离**：rollout 和每次 Teacher 调用都在 `sandbox_root` 下的临时目录里运行，只放各自的输入，结束后只拷回约定的输出。Student 读不到 rubric、强模型的解和其他 rollout；env_builder 改不了 rubric，也伪造不了 `status.json`。rollout 和 `setup.sh` 只拿到最小的环境变量集合。
- **留出集产物移出 run_root**：写到 `eval.heldout_out_dir`，`report.json` 只保留汇总，另外记录题目列表、错误数、实际服务的模型 id，以及两轮是否可比。
- **区分基础设施故障和模型失败**：rollout 状态分为 `ok` / `timeout` / `cli_failed` / `setup_failed` / `infra_error`。`infra_error` 不缓存、不判分；Judge 或强模型不可用时不会写入"不可解"；故障比例过高时阶段中止。
- **gateway**：记录上游错误（502）、流内 error 事件和客户端断开；客户端断开后停止向上游读取；上游读超时；按 rollout 跟踪处理中的请求，CLI 退出后等它们写完日志；文件 IO 移出事件循环；重复的 rollout key 直接报错。
- **压缩识别**：只看模型上一轮之后新加入的 user 消息；去掉 "compact" 这个单词标记；摘要至少 20 个字符才用来判断后续链。
- **导出过滤**：每段记录 `issues`（截断、空回复、非法工具参数、没解析出来的工具调用），整个 rollout 还会检查是否停在没有执行结果的工具调用上。只有 `exportable` 的通过 rollout 才会被选中。
- **32K 窗口**：harness 新增 `context_window` / `compact_at_tokens`；export 新增 `max_tokens`（HF tokenizer 精确计算，或按字符估算），丢弃超长的段并计数。
- **泄漏过滤**：Jaccard 改为 8 词 shingle 的包含率，测评题的 instruction 和 rubric 分别建索引；新任务的 rubric 和 workspace 文本也纳入比较；检测与测评 workspace 完全相同的文件。
- **阶段管理**：单项失败超过 `max_error_ratio` 时不标记完成，CLI 退出码为 1；检查前置阶段；`--force` 使后续阶段失效。
- **其他**：
  - 写 stdin 纳入超时；进程退出后也清理整个进程组；Teacher 输出合格后，即使超时也不再重试。
  - 每个 rubric 至少一个 critical 条目；Grade 不允许重复判决同一条目；Judge prompt 把 workspace 和 transcript 内容视为不可信。
  - id 被清洗或截断时加 hash 后缀，避免冲突。
  - `copy_tree` 不跟随符号链接。
  - `train_cmd` 改用 `string.Template`，路径做 shell 转义，记录返回码。
  - 配置校验会拒绝 v1 还解析不了的 harness 协议。

- **第二轮审查后的修正**（对第一轮修复结果做的验证审查，Skeptic 视角）：
  - `infra_error` / `setup_failed` 最多重试 `rollout.max_retries` 次，之后标为 `abandoned`；4xx 归为 agent 失败，不再无限重试；CLI 退出后日志没写完也算 `infra_error`。
  - `setup.sh` 可以拿到代理和包镜像变量（`rollout.setup_env_passthrough`），agent 本身拿不到；rollout 的 `HOME` 指向空的临时目录。
  - 临时目录的父目录设为 `0711` 权限，目录名带 32 位十六进制随机串；运行开始时清理残留目录；SIGTERM 会先取消任务再退出，保证清理；`sandbox_root` 不能和留出集目录重叠。
  - rollout key 绑定 endpoint；Teacher 输出不能包含符号链接。
  - 历史中的每一轮 assistant 回复都要检查；流没有结束标记、子 agent 停在未执行的工具调用上，都算问题；独立压缩调用要等后面的链引用了它的摘要才确认；system/developer 消息里的压缩提示也能识别；放宽"没解析出来的工具调用"的匹配，减少误报。
  - 泄漏过滤：`setup.sh` 纳入检查，单个文件扫描上限提到 2MB，文本文件统一格式后再比较哈希，跳过不足一个 shingle 的测评文本；`status.json` 中隐去留出集题名。
  - eval 失败过多时不写 `report.json`，并按 k 计算错误数；forced eval 会丢弃已有的 rollout，重新测；`train_cmd` 对同一份导出只执行一次。
  - validator 的结论会缓存；强模型的多次尝试中有一次抛异常时，会等其他尝试结束后再报错，不会丢下它们不管；curate 统计没有判分的尝试数（`n_ungraded`）；估算 token 时把 CJK 字符按约每字 1 token 计。

### Design Rationale
- 对抗审查（3 个 claude-code 实例，Skeptic / Architect / Minimalist）一致指出：留出集泄漏、Student 能读到答案、基础设施故障被当成模型失败并永久缓存，这三点会让数据和测评结果都不可信，所以列为 P0。
- 隔离只做到"敏感文件不在 agent 顺手能读到的路径上"。真正防住读取要靠容器或 bwrap，代码里提供了模板，没有强制使用。
- 包含率不受填充文字稀释，比 Jaccard 更适合判断"测评题是否被抄进了新任务"。
- 阶段标记保留，改成按错误比例控制，而不是删掉；`--force` 不清理单项缓存，避免误删昂贵的结果。

### Notes & Caveats
- 仍需容器或 bwrap 才能真正防住读取：同一用户的 agent 只要知道确切路径，仍能读到别的临时目录和 run_root。
- 配置变更：`leakage.max_jaccard` 改为 `max_containment`（默认 0.3），`ngram` 改为按词计（默认 8）；`HarnessConfig.autocompact` 删除，改为 `context_window` / `compact_at_tokens`；新增 `sandbox_root`、`eval.heldout_out_dir`、`export.*`、`gateway.read_timeout_s`、`max_error_ratio`、`CliTemplate.protocol`。
- `train_cmd` 的占位符从 `{sft_path}` 改为 `$sft_path`。
- dryrun 的输出目录结构改为 `runs_dryrun/{runs,heldout_runs,sandbox,pool}`。
- codex 的 `model_context_window` / `model_auto_compact_token_limit` 键名要在 Phase 0 确认。

## [0.1.0] - 2026-10-22

### Features
- Rubric-first 任务构建：Designer 写 rubric，EnvBuilder 由 rubric 反向生成 instruction 和 workspace，Validator 检查一致性，强模型实际做一遍验证可解性。
- 所有 Teacher 角色（feedback / designer / env_builder / validator / judge）都直接调用 claude / codex CLI，彼此通过文件约定交互，编排器只做文件存在性检查和 schema 校验，失败时会带上问题描述重试。
- 日志 gateway（aiohttp 反向代理）：按 rollout 记录完整请求和拼合后的流式响应。
- 调用链切分：支持 harness 原生压缩（原地压缩、独立压缩调用、压缩后续链）、并行子 agent、辅助调用过滤，也能容忍 harness 改写历史。
- 按通过率路由（p=0 用强模型兜底；p=1 视为太简单），导出 SFT 数据、偏好对，并维护跨轮累积池。
- 测评拆成诊断集和留出集；用 n-gram 相似度过滤和测评题太像的新任务；heldout 的内容不会进入任何 Teacher 能访问的目录。
- 阶段幂等、支持断点续跑；`trajevo run|status|gateway|segments` 命令。
- Phase 0 验证脚本（codex / claude 经过 gateway 驱动本地模型、日志检查）。

### Design Rationale
- 轨迹从 gateway 获取，而不是解析 CLI 日志：gateway 记录的是模型实际看到的输入（system prompt + tools + 历史），不依赖具体 harness，也不需要为每个 CLI 写解析代码。
- 保留 harness 原生压缩：部署时同样会压缩，Student 应该学会压缩之后怎么继续；关掉压缩还会让长任务失败。
- 用强模型的通过轨迹作为 pass@k=0 时的兜底：强模型跑在同一个 harness 里，轨迹格式和 Student 一致。
- Judge 在副本上工作，并要求每条判决写证据，以防 agent 只是声称完成了任务。

### Notes & Caveats
- 当前只支持 OpenAI chat 协议；claude-code（Anthropic 协议）和 codex 的 responses 协议，要在 Phase 0 确认之后再加转换器。
- `configs/default.yaml` 中 codex 自定义 provider 的配置键和 claude 的参数，要在 Phase 0 用实际安装的版本验证。
- 多轮对话（User Simulator）放到 v2。
