# 阶段：build

## 目标

根据 rubric **反向**搭建任务：给出用户的请求、初始工作区，以及（对话任务）模拟用户的剧本。

## 输入（目录约定）

- `rubric.json`：这道题怎么判分。
- `direction.json`：这道题为什么存在（含 `conversation`、可选的 `language`）。
- 可选：`corpus/`（config 的 `corpus.dir`），本地语料参考。

## 产物

- `instruction.md`：用户发给 agent 的请求。默认用 `generation.language`（中文），方向可覆盖。
- `workspace/`：agent 开始时拥有的全部文件（数据、文档、代码、配置）。
- `user_sim.md`：**仅当** `conversation: true` 时必须写；单轮任务不写。内容自定（人设、意图、哪些信息被问到才说、中途变更、风格、何时满意收尾）。

## 底线

- **取材**：优先上网搜索真实材料（表格、条文、流程、文档）；配置了 `corpus/` 时可一并参考（用脚本检索或抽样，不要整读）。**抓取只在这个阶段发生**：素材落盘冻结进 `workspace/`，之后 validate、rollout、grade 全程无网，任务必须自包含。
- **无隐私**：不得包含真实个人隐私数据，需要时生成或脱敏。
- **可检查**：泄漏检查能读纯文本（UTF-8 / GB18030）和 Office 文档（docx/xlsx/pptx/od*）；PDF、压缩包等其他二进制文件读不了，默认会让任务通不过泄漏关卡——把它们换成文本或 Office 格式，图片不受影响。确实需要二进制时由人决定是否打开 `leakage.allow_unchecked_binaries`。
- **不带 harness 配置**：工作区里不能有 `CLAUDE.md`、`CLAUDE.local.md`、`.claude/`、`.mcp.json`、`AGENTS.md`、`.codex/`（抓取真实仓库时要删掉）——学生会话会把它们当成自己的指令加载。
- **对齐 rubric**：每条 rubric 都能从 instruction + workspace（对话任务再加上用户在对话中会透露的信息）推出并做到；确定性条目的期望值必须可推导，不能靠猜。
- **不泄露判分**：instruction 不抄 rubric 措辞、不列评分项；workspace 不含答案、不含 rubric；`user_sim.md` 不含答案、不含 rubric 措辞——用户不能比学生知道得更多。（泄漏关卡会拒绝：instruction.md、工作区或 user_sim.md 里出现 rubric 的大部分条目原文，以及 instruction.md 或工作区里出现 user_sim.md 的大部分内容。为了让确定性条目可推导而在 instruction 里写明的单个要求不算泄漏，由 validate 审查者判断。）
- **git 仓库**：工作区里的 `.git` 会被泄漏检查整个读出（包括已删除文件的历史），参考解答哪怕提交后又删掉也会被发现；不要把答案提交进去。
- 不修改 `rubric.json` 和 `direction.json`。

## skills

你的配置目录里装好了可用的 skills，先看有没有现成的（例如素材抓取、格式转换）。新写的、值得复用的方法放进 `skills_new/<名字>/`（`SKILL.md` + `scripts/`），审核通过后才会被后续任务使用。
