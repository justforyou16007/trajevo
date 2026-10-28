# 阶段：build

## 目标

根据 rubric **反向**搭建任务：先写蓝图，再一次性物化出用户的请求、初始工作区，以及（对话任务）模拟用户的剧本。

## 输入（目录约定）

- `rubric.json`：这道题怎么判分。
- `direction.json`：这道题为什么存在（含 `conversation`、`language`、派生方向的 `derived_from`）。
- 可选：`corpus/`（config 的 `corpus.dir`）——采集阶段冻结的本地语料，`index.jsonl` 记录每份材料的领域、类型和出处。
- 派生方向另有原题的 `blueprint.json`、`generators/`、`instruction.md`（由 operator 作为输入给出）。

## 第一步：蓝图 `blueprint.json`

物化之前先写蓝图，必须通过 `trajevo check blueprint <任务目录> --config <cfg>`（`trajevo check task` 也会检查它）：

```json
{"goal": "这道题要学生做成什么",
 "challenges": ["难点 1：……", "难点 2：……"],
 "information_boundary": {
   "instruction": ["instruction 里直接给出的信息"],
   "workspace": ["工作区里能找到、需要学生自己发现的信息"],
   "inferred": ["需要从以上推理得到的信息"],
   "conversation": ["对话任务：模拟用户被问到才说的信息"]},
 "acceptance": {"r1": "这条 rubric 怎样从 instruction + workspace 做到、怎样检查", "r2": "……"},
 "substrate": "任务的执行基底：文件 / 本地 API 模拟 / 数据库 / 代码仓库……",
 "generators": [{"script": "generators/make_sales.py", "outputs": ["data/sales.csv"], "seed": 7,
                 "description": "按蓝图生成 12 个月的销售明细，含 3 处需要发现的异常"}]}
```

- `acceptance` 的键必须恰好是 rubric 的全部条目 id，每条都要写内容；`information_boundary` 不能全空，对话任务的 `conversation` 也不能空。
- **大数据一律写生成器**：工作区里超过 `build.inline_limit_bytes`（默认 8 KB）的文件，必须由 `generators` 里列出的脚本生成（`outputs` 写工作区内的相对路径，目录以 `/` 结尾）。不要在回复里逐行写出大段数据——慢、贵、不可复现；写一个带固定 seed 的脚本，运行它。
- 生成器脚本必须放在任务目录的 `generators/` 下，不进工作区，不发往生成侧。
- **原样拷贝的真实材料**写进 `materials`：`{"path": "docs/条例.docx", "source": "corpus:法规/xxx.docx"}`。`source` 以 `corpus:` 开头时，文件必须与语料库里那份字节一致（检查会核对）；现场搜来的写 URL。git 仓库的 `.git/` 由 git 写出，不用声明。

## 第二步：物化

- `instruction.md`：用户发给 agent 的请求，用方向的 `language` 写（feedback 已按测评数据定好）。
- `workspace/`：agent 开始时拥有的全部文件（数据、文档、代码、配置），大文件由生成器写出。
- `user_sim.md`：**仅当** `conversation: true` 时必须写；单轮任务不写。内容自定（人设、意图、哪些信息被问到才说、中途变更、风格、何时满意收尾），与蓝图的 `information_boundary.conversation` 一致。

## 多个初始状态（可选的数据放大）

同一个 instruction 配不同的初始工作区，是新的训练样本。基础任务建好之后，由 operator 为每个初始状态建一个任务目录 `tasks/<方向 id>-<k>-s<j>/`：

- operator 把基础任务的 `rubric.json`、`direction.json`、`instruction.md`、`generators/`，对话任务还有 `user_sim.md`，**原样复制**过去（必须字节一致，不要让 agent 重写；user_sim.md 不能引用只属于基础工作区的事实）；
- 再派生一个 build 会话，输入是这些文件和基础任务的 `blueprint.json`，产出只有 `workspace/` 和 `blueprint.json`：用同一个生成器换 seed 生成新的工作区，蓝图写 `"initial_state_of": "<方向 id>-<k>"` 和 `"initial_state_seed": <j>`（每个变体一个不同的 seed）；
- 工作区必须与基础任务和其他变体都不同（检查会拒绝完全相同的工作区和重复的 seed）；
- 派生方向（加难 / 降难）要从基础任务派生，不能从变体派生；
- 每个变体都是完整的任务：各自过泄漏关卡、审查和强模型实测。export 会在记录里标出 `initial_state_of`，统计时按基础任务归并。

## 底线

- **取材**：先查语料库（`skills/corpus-ingest` 的 `find`），缺了才现场搜索。会话里拿到的 `corpus/` 是副本，往里写不会入库：现场搜到的材料在蓝图 `materials` 里写 URL 来源，同时放进可选产出 `collect_new/`（材料加 `manifest.jsonl`，格式同采集阶段），operator 事后用 `corpus-ingest` 入库，供以后的题使用。**抓取只在采集和 build 阶段发生**：素材落盘冻结进 `workspace/`，之后 validate、rollout、grade 全程无网，任务必须自包含。
- **无隐私**：不得包含真实个人隐私数据，需要时生成或脱敏。
- **可检查**：泄漏检查能读纯文本（UTF-8 / GB18030）和 Office 文档（docx/xlsx/pptx/od*）；PDF、压缩包等其他二进制文件读不了，默认会让任务通不过泄漏关卡——把它们换成文本或 Office 格式，图片不受影响。确实需要二进制时由人决定是否打开 `leakage.allow_unchecked_binaries`。
- **不带 harness 配置**：工作区里不能有 `CLAUDE.md`、`CLAUDE.local.md`、`.claude/`、`.mcp.json`、`AGENTS.md`、`.codex/`（抓取真实仓库时要删掉）——学生会话会把它们当成自己的指令加载。
- **对齐 rubric**：每条 rubric 都能从 instruction + workspace（对话任务再加上用户在对话中会透露的信息）推出并做到；确定性条目的期望值必须可推导，不能靠猜。蓝图的 `acceptance` 就是这件事的书面说明。
- **不泄露判分**：instruction 不抄 rubric 措辞、不列评分项；workspace 不含答案、不含 rubric；`user_sim.md` 不含答案、不含 rubric 措辞——用户不能比学生知道得更多。（泄漏关卡会拒绝：instruction.md、工作区或 user_sim.md 里出现 rubric 的大部分条目原文，以及 instruction.md 或工作区里出现 user_sim.md 的大部分内容。为了让确定性条目可推导而在 instruction 里写明的单个要求不算泄漏，由 validate 审查者判断。）
- **git 仓库**：工作区里的 `.git` 会被泄漏检查整个读出（包括已删除文件的历史），参考解答哪怕提交后又删掉也会被发现；不要把答案提交进去。
- **派生（加难 / 降难）**：在原题的蓝图和生成器上改，不要从零重写；新任务是一道独立的新题，要重新过全部关卡。
- 不修改 `rubric.json` 和 `direction.json`。

## skills

你的配置目录里装好了可用的 skills，先看有没有现成的（例如 `corpus-ingest`、格式转换）。新写的、值得复用的方法放进 `skills_new/<名字>/`（`SKILL.md` + `scripts/`），审核通过后才会被后续任务使用。
