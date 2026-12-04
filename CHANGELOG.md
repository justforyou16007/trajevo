# Changelog

## Versioning

TrajEvo is numbered from 1.0.0. The versions before it (0.6 – 2.10.1) were test versions; their notes
are in [docs/history/changelog-test.md](docs/history/changelog-test.md) and their numbers mean
nothing here.

- **Major**: the run format or the library format changes: data made before (a run's directory, the
  library's tasks and environments) can no longer be used as it is.
- **Minor**: new features, commands or export files, and settings added, removed or renamed. Every
  configuration edit a release needs is listed under its Notes & Caveats.
- **Patch**: fixes, skill and prompt changes, documentation, refactoring, small page changes.

The run format (`RUN_FORMAT`, `format` in `run.json`) and the library format (`LIBRARY_FORMAT`, in
each library item's `item.json`) are numbered on their own, and every release names both
([docs/internals.md](docs/internals.md), section 14). The library format covers everything a library
task needs to be evaluated and rolled out again as it is: the task package, its environment and how
the runner starts it, the `trajevo_verify` interface and the judge's environment. A change that
raises neither must keep the data usable: new fields and files may be missing, new settings have
defaults (filled in when a run's recorded configuration is compared), and a test shows an earlier
run continuing. A run whose configuration uses a setting a release removed is not promised to
continue; finish it on the version it started with. Before a release, a sample of library tasks
(one per source version and world) replays its reference under the new code.

Changes gather under `[Unreleased]`; a release is one `Release X.Y.Z` commit, tagged `vX.Y.Z`.

## [Unreleased]

### Changed
- **算子用例改为「少量公开集 + 隐藏私有集」拆分，精简采样阶段并修复 `chunk(k)` 奇数轴扩展缺陷**：
  - 出题准备阶段（`production/kernel_cases.py`，`SUITE_FORMAT = 2`）从种子中挑选 3～5 条覆盖不同 `(dtype, rank)` 的干净代表用例作为 `public_cases.json` 下发给 solver（与 `model.py` 配套），而包含全部种子 + 1D～5D 非对齐尾块 + 7 类 CANN Bench 极端值域的完整评测集（`prepared_cases.json`）仅保留在 `tests/task/` 供独立验证器全量判分。
  - 修复 `chunk(k, dim=...)` 等按整除切分算子（如 SwiGLU）在质数非对齐扩展时的奇数维度问题：自动识别 `Model.forward` 中的 `chunk(k)` 与种子偶数轴约束，将切分轴调整为非 512B 对齐的 `k` 的倍数（如 `1022` / `4` / `38`），避免生成奇数导致参考模型报错或借 `3 -> (2, 1)` 广播碰巧通过。
  - 精简算子生成工作流（`CLAUDE.md`、`tilelang2ascendc-kernel-generator.md`、`instruction.md`）：取消采样时的自构测试集阶段（Phase 2 / Phase 6），solver 在 Phase 1 复制 `model.py` 与公开用例后直接进入 Phase 3/4/5/7 设计实现与 `evaluate_ascendc.sh` + `verify_cannbench_precision.py` 严格精度验证，大幅提升蒸馏采样速度与轨迹信噪比。
- **同步 `AscendOpGenSFT/dataset_distillation` 的算子生成指令与 `cannbot-skills` 环境，并将出题同构的用例生成与严格精度验收整理为双环境共用技能**：
  - 任务包 `instruction.md` 与 `environment/` 同步了上游双层编排流程（`CLAUDE.md` 主控编排、`.claude/agents/tilelang2ascendc-kernel-generator.md` 子代理、`.claude/hooks/skill_script_hook.py` 与设计/泛化模板），彻底移除预置用例精简（`tilelang2ascend-case-simplifier`）与 `.json.bak` 恢复逻辑；同时在 `CLAUDE.md` 与子代理中明确算子四重测试门禁，并增设独立的 **Phase 2（黑盒自测用例设计与 CANN Bench 自动扩展）** 与 **Phase 6（白盒源码分支补盲与 CANN Bench 严格精度终验）**。
  - 复用 `cannbot-skills/ops/tilelang-op-test-design`（覆盖矩阵与 `coverage_check.py`）、`cannbot` 的 CANN Bench 黑白盒与精度规范、以及 `ascendc-st-design` 的关联输入/空张量指南，结合与 `production/kernel_cases.py`、`resources/kernel/compare.py` 同构的 `expand_cannbench_cases.py`（支持 1D～5D 轮询质数尾块、小/中/大规模分档、512B 非对齐占比 ≥ 50% 严格校核、优先选非对齐行做 7 类值域扩展）和 `verify_cannbench_precision.py`（严格 `torch.Tensor` 身份检查与 `--two-trial` `+0.01` 扰动防缓存复验），整理为 `ascendc-testcase-design` 技能，同时注册在**出题环境**（`BUILD_SKILLS` / `DERIVE_SKILLS` / `ADOPT_SKILLS`）与**算子生成环境**（内置 23 项 `cannbot-skills` + `ascendc-testcase-design` 技能包，支持 `kernel.skills_dir` 覆盖并自动叠加该技能）。
  - 修复 `LeasedEnvironment` 在预置镜像任务下启动后未触发 `environment/` 上传、`~/workspace` 波浪号在远端被单引号字面化、以及相对路径产物收集未相对工作区解析的问题。
- **算子题的隐藏测试集在出题准备阶段一次构造并绑定算子复用，且按 CANN Bench 规则验证**：
  - 准备任务（`trajevo import`）时，在 `production/kernel_cases.py` 中对已有算子按 CANN Bench（arXiv:2607.20518）构造隐藏测试集：保留算子原有前置约束的基础上，补充质数非对齐尾块尺寸与 7 种值域分布（含对称小值、类型最大有限边界、展平首尾 ±Inf/NaN 注入），去重后写入 `.trajevo/kernel_cases/<op>/` 与算子绑定，后续运行直接复用，不反馈给任何出题 agent。
  - 彻底隔离 solver 输入：solver 工作区只拿到剥离了 `.json` 读取逻辑的纯净 PyTorch `Model` 定义和静态退化检测脚本，没有任何测试用例数据；`instruction.md` 仅告知算子支持的维度与类型范围，并指引 solver 自行设计多样化测试做可靠性自检。
  - 验证器（`resources/kernel/measure.py`、`cases.py`、`compare.py`）先在 NPU 上用参考实现预跑剔除自身异常的坏用例，再逐个 case 独立 `try` 对比 NPU 同精度输出：浮点采用 `mean(e) < τ` 且 `max(e) < 10τ`，空张量与全非有限张量不计入有效通过证据，拒绝全空套件混过关。
- **一条作业队列管住所有 Harbor 作业**，不管它起的是本机 docker 容器还是 provider 起的环境：两者
  抢的是同一批机器，分成两个上限的话各自都满足、加起来却是机器数的两倍。上限还是
  `trajevo load --harbor N`（初值 `harbor.concurrency`）。队列不是一条队伍而是一组位置——作业按
  完成顺序离开，参考解几秒、solver 几小时，等待者抢的是任何一个空出来的位置。`trajevo status` 的
  `harbor_queue` 和运行概况现在列出队列里有什么、各是哪种环境。注意**一个作业峰值占两个容器**：
  Harbor 在验证阶段才停掉 agent 环境，独立验证器起来时它还活着。
- **删掉设备租借中间件**（`trajevo gpud` 和 `gpuctl`）。agent 现在就在有卡的机器上干活，不再需要
  从别处租一张卡来编译，那套调度连同它的配置（`gpud.*`）一起移除。
- **算子任务的环境由外部 provider 起，agent 在里面干活**。这是数据保真的要求，不是优化：agent 跑在
  有卡的机器上，它的 Bash 调用才是 `cmake`、`make`、`bash evaluate_ascendc.sh`——真正写算子的人敲的
  那些。此前 agent 在本地容器里、靠 `gpuctl` 把编译送到远端，轨迹里于是出现一个只存在于这套流水线
  里的工具，那份数据一文不值。
  - 实现是给 Harbor 补一个环境类（`resources/harbor/leased_env.py`），用 Harbor 自己的 `import_path`
    加载，**Harbor 一行不改**：它的 agent、产物、独立验证器、判分全部照旧，只有"容器从哪来"换了答案。
    环境按镜像起停（REST API，目前是 placeholder，只在 `Provider` 这一个类里），文件和命令走 ssh。
  - 该模块跑在 Harbor 的解释器里（和 trajevo 装在不同的虚拟环境），所以它**只依赖标准库和 Harbor
    自己**，配置经环境变量传入；有测试盯着这条约束。
  - 每个环境初始化时**清空工作区并装上这次运行记录的那个 Claude Code 版本**——准备而不是信任，
    才能让同一道题跑两次是同一回事。
  - 任务包两侧都不再有 Dockerfile（这边起不了那边的镜像），改为 `docker_image` + Harbor 上传目录。
    `--base` 改名 `--image`，默认取 `kernel.sandbox.image`。
  - 并发就是 provider 能同时给出的环境数：agent 必须待在有卡的机器上，这个绕不开。

### Fixed
- **判分脚本不在时会被记成"kernel 不对"**。`bash` 和 `python3` 会用自己的错误码失败，于是我们这边
  的故障被记成 agent 的。现在在任何判定之前单独检出。
- **退化检测拒绝但没打印东西时会被当成通过**。判定取的是输出而不是退出码，空字符串是 falsy，于是
  偷用 torch 的实现会拿到 1 分——正是最该拦住的那一种。现在退出码是判定，输出只用来解释。
- **ssh 租约归还时清不掉工作区会被静默忽略**。下一个使用者拿到的是新目录所以不会串，但上一个人的
  东西还留在机器上，而只有运维能处理这件事——现在会报错而不是咽下去。
- **算子用例文件在改名后找不到**。验证器要求参考叫 `model.py`，而 benchmark 里约 160 个参考从自己
  的文件名推导用例文件名，改名后它们去找 `model.json`。现在同一个用例文件按两个名字各放一份，参考
  代码原样不动。另有少数参考读的是另一个名字、内容也不同的用例文件（`6_AngleV2.py` 读 10 条的
  `AngleV2.json`，不是旁边 27 条的 `6_AngleV2.json`），这种按它要的那份原样复制——把我们的副本改名
  放过去等于让它在没要过的用例上被判分。在全部 1009 个算子上核对过：修复前打包会弄坏 2 个，修复后
  为 0。
- **benchmark 自带的坏题会被记成 solver 失败**。有些参考写死读一个目录里不存在的文件（`11_CircularPad.py`
  要 `CircularPad.json`，实际文件叫 `11_CircularPad.json`），上游也跑不起来。`import` 现在按参考源码
  里的文件名在打包前检出：整目录导入时跳过并列出，点名导入则报错说明缺哪个。静态规则在 1009 个算子
  上零误杀、零漏网。

### Changed
- **`gpuctl run` 自己借卡、自己还**：手上没有租约时，它为这条命令借一个、跑完立刻归还，所以设备只在
  有东西在上面跑的时候被占用。原先 instruction 让 agent 开工就 `acquire`、收工才 `release`，一道题
  的全程（最长 7200 秒）攥着一张卡，而真正用卡只有几分钟——并发度因此被卡数卡死。改后两张卡能同时
  服务多道题（实测 6 个使用者 2 张卡，3 轮跑完，卡全程满载）。几条命令要共用同一个工作区时仍可显式
  `acquire`，`run` 会用手上这个；验证器的编译+比对就是这种情况。`harbor.concurrency` 不再受设备数限制。
- **退化检测不借卡**：它只读文件（AST 静态分析），现在在验证器容器里本地跑。偷用 torch 兜底的实现
  连设备都不用借就被拒了。
- **比对方法由用例数据声明**：用例行里的顶层 `type` 字段（`compute` 按容差、`non_compute` 逐位），
  不写时按容差。不再从算子名推断（`AddRmsNormCast` 是计算融合算子，`broadcast_tensors` 里的 "cast"
  纯属巧合），也不再由命令行传——声明跟着数据走，而不是每次重敲一遍。一个算子的所有用例行要么都不写、
  要么写同一个值：比对方法对整组用例只选一次，从两个答案里挑一个就又变成猜了。写了不认识的值会在
  导入时报错，验证器拿到不认识的值则留作未评分，都不会悄悄按默认处理。

### Features
- **原题直采**（`trajevo import`）：方向写 `"source": "import"` 就不派出题会话（下个版本给它自己的
  build 和 derive 派单），题由种子目录里的算子问题机械打包而来。一道题是并排的 `<id>_<Name>.py`
  （PyTorch 参考）和 `<id>_<Name>.json`（shape 和 dtype），打成原生 Harbor 任务包逐个提交。任务包
  自带 `gpuctl` 和判分脚本，基础镜像不需要预先准备。参考实现放两份：agent 那份是题面，验证器那份
  在 `tests/` 下、agent 碰不到——一份它能改的参考等于让它自己定自己的分。这种题**不跑参考解**（没有
  人手里有一千个算子的正确 kernel，做出来正是运行的目的）、**不和同运行的题查重**（一个 benchmark
  的题天然相似，那条检查会在第一道之后拒掉整个 benchmark）；空操作必须仍然不过，solver 必须仍然
  通过且轨迹干净。查重新增 `public_paths`：任务可以声明 `tests/` 下哪部分是按设计公开的。
- **设备中间件**（`trajevo gpud`）：常驻服务，独占机器上的加速器并按租约发放。一个租约持有一个
  设备，持有者停止调用就被回收，回收即销毁环境，所以下一个持有者拿到的是干净的。一个设备种类
  用两种租约环境之一：`devices` 加 `image`（在中间件这台机器上起容器，把设备接上）或 `hosts`
  （over ssh，每一项是一台机器上的一个设备，各有自己的 user、地址和 PEM 私钥）。设备种类全是配置
  （`gpud.kinds`）：哪些设备、把进程钉在设备上的变量、要接的设备节点和只读驱动目录，代码里没有
  厂商名字。两种凭据：池令牌用来申请，每个租约另有自己的令牌。
- **工具链位置自动探测**：设备种类可声明一个探测脚本（`probe`），租约建好时在里面跑一遍，它打印的
  `NAME=value` 成为租约环境。自带 `ascend` 探测会找到 CANN、source 它的 `set_env.sh`、把工具链设置
  的变量报出来，所以任务编译前不用 source 任何东西，也不用在配置里写死每台机器的路径；探不到的机器
  在建租约时就被拒绝并把设备还回池子。中间件不认识 CANN，只是跑点名的脚本并转发它说的话。环境变量
  由弱到强：探测到的、种类配置的、单条命令带的。
- **算子判分**（`resources/kernel/verify.py`）：按上游 benchmark 的两个脚本判定一个生成的算子，
  脚本原样 vendor 在 `resources/kernel/eval/`（出处与许可见其中的 `upstream.json`，未修改）。
  判定读**退出码**不读输出：上游一次真实运行的输出里，一行会被另一条流从中间劈开（多进程共用
  输出流，他们自己的 verifier 为此加了 `--json-file`），而退出码劈不开。退化检测先跑且一票决定
  要不要往下测——偷用 torch 兜底的实现数值上会完美通过，测它等于教模型糊弄。判分借一个全新租约
  并从源码重新编译，所以 agent 干活时装的东西和留下的构建产物都不是被测的对象。答案错记 0 分；
  够不到中间件不写 reward，留作未评分——记错了会把基础设施问题写成 agent 写不出 kernel。
- **`gpuctl`**（`resources/devices/gpuctl.py`）：租借客户端，只用标准库，复制进镜像即可。
  `acquire` / `put` / `exec` / `get` / `reset` / `release`，`run` 把送入、执行、取回合成一步；
  `exec` 的退出码就是命令自己的退出码，标准输出只有命令自己的输出；125 是 gpuctl 自己失败
  （`timeout`/`env` 的惯例），永远不会是某条命令的判定结果。需要加速器的任务容器因此不必被透传
  设备，Harbor 任务的隔离规则一条都不用放宽。

## [1.1.1] - 2026-12-02
Run format 1, library format 1.

### Refactors & Cleanup
- **Unified lifecycle status constants.** Consolidated duplicated `RUN_ENDED`, `ASSIGNMENT_LIVE`,
  `ASSIGNMENT_ENDED`, and `SUBMISSION_FINAL` vocabularies in `core/state.py` and imported them from
  `assignments`, `archive`, `notify`, `submit`, and `reuse`.
- **Shared planning & frozen-workspace helpers.** Deduplicated `derive`/`salvage` workspace staging
  into `_prepare_frozen_workspace()`, shared `run_capacity()` and `derivable_parents()` between
  `plan_next()` and live-session reuse (`supervisor.can_continue_session()`), and extracted
  `_direction_state()` with per-call direction grouping.
- **Cleaner module boundaries.** Split assignment page rendering and direction text/coverage helpers
  into `production/briefing.py` (re-exported from `assignments.py` for compatibility) and split
  streaming model usage accounting into `data/usage.py` (re-exported from `export.py`).
- **Explicit cache sharing & lighter dashboard polling.** Added an explicit `texts_cache` parameter
  to `Store` so `interfaces/web.py` no longer reaches into `store._texts`, split revision/node
  serialization into helpers, and skipped building unused revision/node payloads on overview polls.
- **Smaller quick wins.** Consolidated Windows `GlobalMemoryStatusEx` probing into
  `core/process._win_memory_status()`, extracted `submit_command()` and `producer_command()` out of
  `cli.dispatch()`, updated `assignments.py`'s module docstring, and formatted `resources/web/style.css`
  into readable multi-line blocks with identical rules.

## [1.1.0] - 2026-12-01
Run format 1, library format 1.

### Features
- **One model, no teacher and no student.** The run's model is `roles.solver`: its tries are the
  data, and the share of them that passed is how hard a task is. It tries every task
  `harness.attempts` (or `harbor.attempts`) times, the tries at once, as many as the trial places
  allow, and every try that passes is exported as a record of its own (`meta.attempt`). New settings
  `difficulty.max_pass_rate` (SFT: a task the model passes more often does not count, stays a parent,
  is exported marked `counted: false`, and its producer is asked for a harder one; none by default)
  and `difficulty.rl_pass_rates` (RL: the band a task's pass rate must fall in). Every record carries
  `meta.pass_rate`; reports, the run report, `trajevo status` and the progress page give the model's
  passes of tries. The page lists each try of a revision (passed or its score, tool calls, replies,
  reasoning length, a link to its transcript) beside the reference's tool calls, and marks a reused
  library task, which has no producer session, as such.
- **What the exported data is made of.** `summary.json` has a `profile`: where the records come
  from (tasks and records by origin: reused, built, derived; environment versions made here or taken
  from the library; directions by the world they start from), and the spread of tool calls, replies,
  simulated user turns, reasoning per reply, context tokens and the model's tool calls over the
  reference's, each with its median, mean, p90 and bins. The progress page shows it in a panel of
  its own with a histogram for each; `trajevo status` gives the medians. Every record's
  `meta.tokens` is what the rollout model's service counted (`context`: the largest context a call
  reached; `output` and `reasoning`: what it wrote), read from the recording. `export.tokenizer` is
  gone: the rollout already keeps within the model's own context, counted by its service.
- **A record is made once, when its try is judged.** The evaluation that checks a passing try
  (credentials, source labels, the recording) keeps its training record beside the verdict
  (`solver-NNN.record.json`); the export trusts it and only assembles the files. A try judged before
  1.1.0 has its record made by the next export, once. Exporting a run no longer grows with the
  number of gateway tokens it has issued.
- **Checks are made once, where the thing is made.** Credentials are found in one pass over a text
  (the gateway's keys by their form, then looked up), so handing a task in, judging a try and
  redacting the progress page no longer take longer as a run issues keys (a hand-in had come to six
  minutes at 10,000 keys). Counting progress (status, the progress page, the periodic export, the
  sibling check) checks the ledger's chain; each use of a kept verdict checks that file, and the
  final export checks every file. The supervisor writes the export again only when the ledger, the
  plan or the export settings changed (and every 30 minutes all the same); the manifest hashes the
  data files as they are written and keeps the hashes of copied tasks and environments. A reused
  task is handed in by a process of its own, so the supervisor's round no longer waits for it.
  A process builds the originals' index and checks their corpus once (again only when a file
  changes), and choosing a parent reads the round's submissions instead of one file per hop:
  `trajevo status` went from over a minute to seconds. The progress page's overview no longer carries
  the task tree (the tasks tab loads it), so it answers in about a second. The final export also
  checks each training record against the digest its verdict holds, and leaves out the rollouts of
  tries whose verdict is not in the ledger.
- **A model service down is not the sessions' fault.** When most running sessions' model calls fail
  at once, those that fail again wait for the service with their places freed, no new assignment
  starts, one is tried again every 10 minutes and they go on, with the time they waited given back,
  once it answers; after 4 hours they are cancelled as before. The desk hears when it begins and ends.
- **A derive page to read again.** Sessions read `assignment.md` five or six times, once after
  every compaction. The page now shows the files that make the parent task and the shape of its data
  files (in the workspace's copy), the tools of its world by name (their arguments in
  `parent/tools.md`), the newest 30 accepted tasks and the start of each claim (`claims.md` holds
  them whole); what the reference is like is in `reference.md`. Pages were 65-110 KB, now 30-50 KB.
- **Library tasks tried again** (`reuse` in a direction): accepted tasks of earlier runs,
  `task:<name>`, or every task a library world lists, `world:<name>`, are handed in by the
  supervisor as they are, with no producer session, and evaluated like any task (copy checks against
  everything but their own library copy, the review, the reference, doing nothing, the model's
  tries), as many at once as there are trial places. Accepted, they count, are exported
  (`meta.reused`) and are parents to derive from; until judged they hold their places in the
  direction's share. One that cannot be handed in (its environment no longer loads) is refused; one
  left unscored is evaluated again ever less often, since a service, not the task, failed. The
  run report and `trajevo status` give each direction's reused tasks, and the desk hears when a
  direction's are all judged. A reused task is not added to the library again when the run ends.
- **Sizes of every trajectory.** Each record's `meta.sizes` divides its text into reasoning,
  replies, tool arguments (what the model writes) and tool results (what it reads), with its turns
  and tool calls; `summary.json` gives their averages, the run report the passing tries' reasoning
  a reply and tool calls a try, a submission's report each try's reasoning length. New setting
  `export.max_reasoning_chars` leaves out of the export a try with a reply reasoning longer than it
  (`filtered` counts them); it changes only the export and needs no fork.
- **Failed tool calls marked.** `meta.failed_call_turns` lists the assistant messages of a segment
  holding a tool call that failed, for a trainer that leaves them out of the loss; messages are not
  changed. The harness runner now records the ids of the agent's failed calls (`failed_calls` in a
  trial's `result.json`); Anthropic recordings give `is_error`. Where a recording cannot tell (Codex,
  harness trials run before 1.1.0 on the OpenAI protocol) the field is absent.
- **Reference steps the verifier does not require.** `trajevo check` runs `replay` and `nop` by
  default for fast iteration (plus `--replay-only` for a quick reference replay and changed-files
  diff), and runs bounded-concurrency ablation (`--ablate`, up to 40 agent steps) when asked, naming
  in `advice` any step whose removal changes the exported state while the verifier still passes. Old
  `logs/checks/` scratch directories are pruned automatically.
- **Seeded baseline helpers for verifiers.** The harness runner exports the seeded initial state
  (`.initial/`) automatically; `trajevo_verify` adds `initial(name)`, `unchanged(name)` and
  `unchanged_except(name, allowed_keys, section=...)` so verifiers assert untouched records directly
  instead of hand-coding SHA-256 digests.
- **Smaller producer context, balanced derivation trees, salvage handoffs, and session reuse.**
  Derive workspaces include `parent/solver-summary.md` (compact action trace),
  `parent/world-index.md` (base JSON tables and sample IDs), `parent/tool-examples.md` (verified
  working tool-call examples auto-extracted from accepted tasks on the same frozen environment),
  and a workspace file listing on `assignment.md`; `trajevo claim --check "<idea>"` searches
  existing claims without loading `claims.md` whole. `choose_parent` balances tree width and depth
  (`depth + effective_uses`) instead of forming linear 1→1→1 chains, caps each root parent family's
  total descendants across all depths via adjustable `assignments.max_family_descendants` (default
  5, `null` for unlimited), and softens selection of
  parents with unfinished derivations or bloated (>35 KB) verifiers. In the final 5% tail of a run
  target (and when a direction has only 1 slot of room left), nominal `parents_wanted` builds pause
  in favor of fast derives/salvages while preserving builds for saturated or parentless directions.
  New adjustable settings: `sessions.autocompact_tokens`, `assignments.salvage_enabled` /
  `salvage_max_revisions` / `salvage_backstop_minutes` (fresh-context rescue for unfinished tasks
  that already passed `oracle` and failed `nop`), and `assignments.tasks_per_session` /
  `session_reuse_max_tokens` (reusing a warm Claude Code harness derive session for consecutive
  tasks on the same frozen environment). The progress page adds `只看运行中的` and default-checked
  `隐藏已取消` filters (with a fixed header above the scrollable task tree), status-aware labels for
  0-submission ended assignments, `抢救` badges, peak (`max`) values in the profile table and
  histograms, and reordered profile summary cards (`方向 → 环境版本 → 题目 → 轨迹`).
  Run reports add an `Efficiency` line (2h new-task pace, yield per 100 slot-hours, unfinished
  waste share, median time to first submit).
- **The judge reads any text and asks again once.** `judge(question, criteria, text)` judges
  `text` (everything the agent said, a message it wrote into the state) instead of the final answer;
  a reply without a usable verdict is asked again once before the verifier raises.
- **A task chooses the model's reasoning effort.** `reasoning_effort` in a harness task's
  `task.json` (one of the run's levels; left out, the model's default) is sent with every try.
  The levels are the model's own: `harness.efforts` lists them with the request fields each sends
  (`{}` sends the level as it is, in `reasoning_effort` or, in Anthropic form, `output_config.effort`);
  without it they are `low`, `high` and `max`. The assignment page lists them. The skills have producers choose it from the reports
  (a level lower while the tries still pass, higher only where they fail for want of thought on a
  sound task), a deriver starting from its parent's. Reports give it beside the
  pass rate, and every exported record carries `meta.reasoning_effort` (null: the default).
- **A system prompt may state the agent's budget.** The harness-task skill lets a builder say, in
  `system.md`, how many tool calls the agent may make (the task's real limit), where the work being
  modelled tells its agents so; never by default, and never how much to think.
- **Environments of the reference's own type.** The harness-task skill lets a builder reproduce the
  reference's interface (how the tools are reached, their names, arguments and errors) and names the
  usual ways real systems are reached; records, documents and tasks stay the builder's own and every
  copy check stays. The task-texts skill leaves what all original tasks share (tool definitions, the
  system prompt) out of the reference texts.

### Fixes
- **The supervisor no longer dies counting usage while a trial is bought again**, which renames its
  recording under the scan.
- **An assignment the desk answered waited behind new work.** A blocked assignment resumes only at
  a free place, and every place that freed up went to a new assignment first; answered builds
  waited for hours. Places are now kept for the answered assignments before new ones start.
- **Ended assignments no longer wait for the desk's decision** in the run report: an assignment
  that ended while its decision was open kept it, and the report listed it.
- **A request that repeats an accepted task is reported as such**, not as "solver failed", in the run
  report and the wiki.
- **An RL task the model passes never or always does not count, whatever the band**: it gives the
  model nothing to learn from. A band that holds no pass rate strictly between none and all of
  `harbor.attempts` tries is refused.
- A trial of the evaluation container no longer stalls every other trial of its evaluation while it
  waits for the container's lock.
- **Silent normalization of inclusive Anthropic relay usage.** Some relays place total
  `prompt_tokens` into Anthropic `input_tokens` alongside `cache_read_input_tokens`, double-counting
  context and causing premature auto-compaction. The gateway now normalizes such SSE and JSON
  responses silently (keeping `raw_usage` in the recording and auto-disabling on standard exclusive
  schemas), and `Recent.compact` avoids redundant diffs.
- **Host stability on Windows.** `local.resolve` caches resolved CLI paths against transient PATH
  misses, atomic file replacement retries longer under transient `PermissionError` locks, and
  periodic supervisor exports defer on transient `PermissionError` rather than crashing the loop.

### Design Rationale
- A model's own pass rate is the only difficulty that means anything for the data it makes: in RL
  the environment must produce on-policy rollouts of the model being trained, and in SFT the model
  chosen to make the data is the one whose verified work is kept. A second model to grade a first
  one's tasks added a service to depend on (one target model's outage held a run's verdicts for
  days) and a split in the data with no use left.
- Every passing try is kept rather than the shortest: several correct paths through one task are
  worth more to train on than one path seen several epochs, and choosing by length would bias the
  data towards what is short rather than what is right. Length is measured on every record
  (`sizes`) so a trainer, or `export.max_reasoning_chars`, can choose.
- Length bands by tool calls are gone: an evaluation of the 516-record dataset showed the trained
  model hitting no step limit, while its context ran out on reasoning. Quotas of tool calls managed
  the wrong length and cost the planner, the desk and the producers a whole mechanism.
- Reasoning is not shortened by asking for it: a prompt that tells the model to think less changes
  the behaviour the data is meant to show. The endpoint's own effort knobs were measured and did not
  change the reasoning length beyond the spread of repeated tries.
- Reusing library tasks makes data at the cost of trials alone: a producer session takes hours and
  most of a run's tokens, while the library holds hundreds of verified tasks and their worlds.
  Evaluating them in full again, review included, keeps them to today's standard.
- A check belongs where the thing it checks is made: a try's credentials when it is judged, a
  verdict's file when it is used, the whole ledger when the data leaves the run. Checking everything
  again on every round guarded nothing more and grew with the run, until a hand-in, a status and an
  export each took minutes.
- Producers are made faster by giving them less to read again, never by having them think less:
  their effort stays the model's default, since the tasks they write are the data's quality.
- The versioning rule changed rather than the code keeping old settings alive: what must survive a
  release is the data (run directories, the library), which the two format numbers protect.

### Notes & Caveats
- **Configurations must be edited**: delete `roles.student` (and its endpoint, if it served only
  the student), the `student` and `length` sections, `export.student` and `export.tokenizer`. `harness.attempts` and
  `harbor.attempts` now set how many times the run's model tries each task; `mode: rl` needs
  `harbor.attempts` of at least 2, and its band is `difficulty.rl_pass_rates`.
- Runs whose recorded configuration has a student or length bands (1.0.0's `smoke-1-0`, and runs
  made on development builds of 1.1.0) do not continue under 1.1.0; their directories, exports and
  library items stay usable.
- Directions no longer take `limit`, `bounds` or `bands`; a plan that has them is refused.
- `student_sft.jsonl` is no longer written; `meta.source`, `meta.student_pass_rate`,
  `meta.length_band` and the length counts of `summary.json` are gone, and `summary.sizes` is one set
  of averages.
- The runner and `trajevo_verify` are bind-mounted into a run's evaluation container from the
  installed package, so no image rebuild is needed; a container started before upgrading may keep
  the earlier runner until it is made again. Trials it runs have no `failed_calls`, and their
  records leave `failed_call_turns` out.
- A library sample (38 tasks, one per source run and direction, made by versions 2.5.0 to 1.1.0)
  replays its reference and fails doing nothing under 1.1.0; for 3 of them the step-removal check
  names a reference step the verifier does not require.

## [1.0.0] - 2026-11-14
Run format 1, library format 1.

### Features
What TrajEvo does at 1.0.0, the baseline later versions are told against:
- **The desk** (a Claude Code conversation in Paseo's `trajevo-desk` project) turns a data request
  into a run: it analyses the material, declares the original tasks (`trajevo references`), plans
  a target and directions (`trajevo plan`), sets the load from the measured facts of the run report
  every `desk.review_minutes`, and guides directions or single assignments (`trajevo tell`, `end`).
- **Production**: the supervisor hands out build, derive and adopt assignments, each a fresh Claude
  Code or Codex session on the host that makes one task in at most `assignments.max_revisions`
  evaluated revisions; used-up revisions wait for the desk's decision. Places follow what produces;
  directions saturate or pause on failing streaks.
- **Two tracks**: the self-built harness (tool-calling and conversation tasks on MCP environments,
  in one evaluation container per run) and Harbor (tasks that need a terminal, files or real
  software, on base images a build assignment makes).
- **Evaluation** of every revision: checks against the original tasks and against accepted tasks of
  this and earlier runs, the judge's review, the reference, doing nothing, the solver and,
  optionally, the student (`roles.student`, the model the data is for). Every stage is kept and
  reused, nothing is bought twice, and every verdict is in a hash-chained ledger.
- **Modes**: `sft` (trajectories of both tracks, tasks the student finds easy left uncounted) and
  `rl` (Harbor tasks whose student pass rate falls within `student.rl_pass_rates`).
- **Export**: `sft.jsonl`, `trajectories.jsonl`, `rollouts.jsonl` (and `rl_tasks.jsonl`,
  `rl_rollouts.jsonl` in RL mode) with the tasks, environments and base contexts they use and a
  manifest; `trajevo merge` joins runs' exports, leaving repeats out.
- **Project memory**: the wiki (what runs learned) and the library (what they made: references,
  worlds, accepted tasks), which later runs start from.
- **A read-only progress page** (`trajevo web`).
- **A run directory grouped by what each part is for**: `plan/` (the desk's plan), `references/`,
  `shared/` and `work/` (what assignments read), `evidence/` (frozen tasks and environments,
  verdicts, evaluation evidence, the model calls of solvers, students, simulated users and judges,
  the ledger: everything counting and export rest on), `export/`, `logs/` (the supervisor's log,
  events for the desk, message threads, session events and producer sessions' model calls, job
  logs, usage) and `private/` (tokens, gateway configuration, session homes, process records,
  locks). `core/state.py`'s `Layout` names every path.
- The gateway writes each role's model calls to its folder: producer and desk calls to
  `logs/model-calls/`, the others to `evidence/model-calls/`.

### Design Rationale
- The test versions changed the run layout seven times without rules, and their numbers did not say
  whether a run could continue. Numbering again with written rules, and two format numbers apart
  from the version, says that at once.
- `run.json` names its format `format`, not `schema_version`: a run of the test versions has no
  `format` and can never pass for a current one, whatever its old number.
- The layout follows who reads what. Export reads `evidence/` only; hundreds of megabytes of
  producer sessions' traffic stay in `logs/`; `private/` holds only what must never be shared. The
  ledger records paths relative to `evidence/`.
- Code that read the test versions' runs is gone: reading runs of any format (wiki, library),
  library items marked outdated and brought up to date, the retired `export.pairs` setting, a run
  target summed from shares, plans given as a bare list, report states and recordings of earlier
  formats, session passwords of the container era.

### Notes & Caveats
- Runs of the test versions cannot be opened. Their exports stay usable as they are; the library
  keeps their accepted tasks (cross-run repeat checks, seeds) and the wiki keeps what they recorded,
  published even though their runs are no longer in the project.
- The first `trajevo plan` of a run must name its `target`; a plan is always
  `{"target": N, "directions": [...]}` (`target` may be left out later).
- A configuration that still has `export.pairs` no longer loads: delete the line.
- The gateway image changes: run `trajevo setup` after upgrading. A gateway whose mounts are of an
  earlier layout (the desk's, which keeps running) is removed and made again on its port.
