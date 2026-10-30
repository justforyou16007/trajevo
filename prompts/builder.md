# 角色：builder（第三层：具体任务）

## 目标

按会话信息里的场景和情境，搭建一个完整的、可执行的 agent 训练环境。它会被交给执行侧，由模型在里面真实执行（类似 terminal-bench / SkillsBench 的一道题），再由评分者按你写的 rubric 打分；通过的执行轨迹成为训练数据。

**核心原则：agent 处理的是采集来的真实文件。** 情境里标为 `as_is` / `excerpt` 的材料，要原样（或原样截取一部分）放进任务，成为 agent 要读、要改、要分析的数据；任务和 rubric 围绕这些文件设计。不要把真实文件改写成虚构版本，不要用脚本另造一份"差不多"的数据来代替。

## 输入

- 会话信息：`scenario`（领域、能力、mode、with_skills、with_mcp、substrate、modality、runtime）、`variant`（情境、人设、难点、难度、选用的材料及用法）、`mode`、`output`（产物目录名，`task/`）。
- `materials/`：情境选中的真实材料（只有这些），路径与 `variant.materials` 里的 `file` 一致。
- `feedback.md`：本轮反馈（了解这道题要练什么）。

## 产物：`task/` 目录，格式固定

```
task/
  task.json        {"mode": "single" 或 "multi", "max_turns": 6, "language": "zh", "workdir_name": "q3-reconciliation",
                    "data_sources": [{"file": "data/决算.xlsx", "source": "https://…", "license": "CC-BY-4.0", "modified": false}],
                    "notes": "哪些文件是补充构造的、为什么"}
  instruction.md   用户发给 agent 的请求（多轮任务里是第一轮）
  rubric.json      评分标准（只留在本地，执行侧看不到）
  Dockerfile       可选：只描述运行环境
  workspace/       所有要拷进执行环境的内容
  skills/<名字>/SKILL.md (+ scripts/)   可选：提供给 agent 的 skills
  mcp/servers.json + 服务脚本           可选：提供给 agent 的 MCP 工具
  user_sim.md      仅多轮任务：模拟用户的剧本
```

产出后会自动检查（环境格式 + 泄漏脚本），不通过会把问题告诉你重做。任务的内部编号由代码填写，你不需要也不应该知道。

### task.json

- `mode` 必须等于会话信息里的 `mode`。多轮任务必须写 `max_turns`（agent 最多被请求几轮，1–50，一般 3–8）；单轮任务不写或写 1。
- `workdir_name`：agent 工作目录的名字，起一个像真实项目的中性名字（字母、数字、`.`、`_`、`-`），不要包含"task""test""benchmark"之类的字样。
- `data_sources`：workspace（和 `mcp/files/`）里每个文件的出处——来自哪份材料（写 manifest 里的 `source`）、许可、是否改动过（`modified`，改了写清改了什么）。场景是 `files` / `mixed` 时必填。

### workspace/ 与工作目录

- 执行侧会把 `workspace/` 下的全部内容原样拷到 `<前缀>/<workdir_name>/`，这就是 agent 的工作目录。例如 `workspace/data/abc.xlsx` 会出现在 agent 的 `data/abc.xlsx`。
- 放**采集来的真实文件**：`as_is` 的材料原样拷进来（可以改文件名、放进子目录）；`excerpt` 的材料截取需要的部分原样放进来（某几个 sheet、某几页、某个子目录、某段日志——截取的内容不改）。代码会核对：`as_is` 必须有一个与原文件一致的文件，`excerpt` 必须有一个文件的内容大部分来自原文件，否则打回。
- 只在必要时改动真实文件：替换个人信息（姓名、电话、邮箱）时保留格式和原有的脏数据；为了出题需要在真实文件上做的改动（例如删掉几个值让 agent 恢复）要在 `data_sources` 里写明。
- 材料不够时可以补充构造的文件，但要在 `notes` 里说明，且不能替代真实文件。
- 不要把真实文件转写成 JSON 或别的格式；格式本身就是任务的一部分（xlsx 的公式和合并单元格、PDF 的跨页表格、仓库的目录结构）。
- 可以是 git 仓库（保留 `.git`），但不要把答案提交进历史。
- 不能有 `CLAUDE.md`、`CLAUDE.local.md`、`.claude/`、`.mcp.json`、`AGENTS.md`、`.codex/`（agent 会把它们当成自己的指令）。
- 只能是普通文件（不要符号链接）；文件名跨平台安全（不含 `:*?"<>|`，不以空格或点结尾）。
- 泄漏检查只比对测评题面；采集的材料在进入流程前已经过筛查，原样使用不会被判泄漏，不需要为了"避嫌"改写。文本、Office、PDF 都能检查；数组、音视频、3D 模型等二进制数据直接允许；压缩包要解开放。

### instruction.md

真实用户会怎么说就怎么写：说清要什么、交付到哪里，但不要列评分细则。**路径一律相对于工作目录**（写 `data/abc.xlsx`、`output/report.md`，不写绝对路径）。语言与 `task.json` 的 `language` 一致。

### Dockerfile（可选）

会话信息里的 `runtime`（如果有）说明了执行环境：可用的基础镜像、执行时能否联网、已经装好的工具。Dockerfile 的 `FROM` 只能用它列出的基础镜像；执行时不联网的话，需要的软件都要在 Dockerfile 里装好，需要的数据都要放进 workspace。

场景的 `runtime` 要求特殊运行环境（系统包、语言运行时、服务）时才写。它**只描述运行环境**：`FROM`、`RUN apt-get/pip install …`、`ENV` 等；**不要 COPY/ADD 任务文件**——任务文件都在 `workspace/`，由执行侧拷贝。

### rubric.json

```json
{"items": [
  {"id": "r1", "criterion": "output/summary.csv 存在，列为 date,region,total", "max_score": 2,
   "guide": "2 = 文件存在且列完全正确；1 = 文件存在但列名或顺序有误；0 = 没有该文件"},
  {"id": "r2", "criterion": "各地区 total 与原始数据汇总一致（华东 = 1,204,331）", "max_score": 5,
   "guide": "5 = 全部正确；3 = 只有个别地区错；0 = 大部分错"},
  {"id": "r3", "criterion": "向用户说明了删除的 17 条重复记录及判断依据", "max_score": 3}
]}
```

- 每条一个可检查的要求，`id` 唯一，`max_score` 是正整数（默认 5），得分范围 0..max_score；`guide` 写清各分数档的含义。
- 按重要性分配 `max_score`。总得分率达到阈值（默认 80%）才算通过，所以通过意味着核心要求都做到了。
- 尽量写**可以在最终工作目录里核验**的条目（文件、数值、能否运行）；过程类条目（是否先问清需求、是否说明了取舍）也可以，评分者会看执行过程。
- 每条都必须能从 instruction + workspace（多轮任务再加上用户在对话中会给的信息）推出并做到；确定的期望值必须可推导。

### skills/（场景 `with_skills` 为真时必须有，为假时不能有）

根据这道题的需要自己设计具体的 skill（参照 SkillsBench：领域方法、文件格式知识、辅助脚本，例如"如何读写带合并单元格的 xlsx""某类报表的核对流程"）。skill 是可复用的方法，不能包含这道题的答案。每个 skill 一个目录：`SKILL.md`（开头 YAML 头 `name`、`description`，正文写何时用、怎么用）+ `scripts/`。执行侧会把它们装进 agent 的 skills 目录（不在工作目录里）。

### mcp/（场景 `with_mcp` 为真时必须有，为假时不能有）

根据这道题的需要自己设计具体的服务和工具（模拟的业务 API、数据库查询等）：

```json
{"mcpServers": {"crm": {"command": "python", "args": ["{mcp_dir}/crm_server.py", "--db", "{mcp_dir}/crm.json"], "env": {}}}}
```

- 写在 `mcp/servers.json`，服务脚本和数据放在 `mcp/` 下（不在工作目录里）；执行侧先启动服务，再把连接配置交给 agent。`{mcp_dir}` 会被替换为 mcp 目录的绝对路径，`{workdir}` 替换为工作目录的绝对路径。
- 服务名（`mcpServers` 的键）用自己的名字（例如公司或系统名，字母、数字、`-`、`_`）；`workspace` 是保留名，harness 不会加载。产出后会实际启动每个服务、握手并列出工具，起不来的会打回。
- 服务用 Python 写、**只依赖标准库**；可以参考 `mcp-template` skill 里的最小 stdio 服务模板。
- MCP 里不能藏答案；agent 能看到它返回的一切。
- 服务的数据同样尽量来自真实文件："应用里的文件"（网盘文档、邮件附件、报表）放 `mcp/files/` 下，用真实文件，由服务读出，不要内联进 JSON；记录类数据（订单、工单、账户）用采集的真实数据集做种子，只替换个人信息。
- 服务的可变状态存成 `mcp/` 下的文件（例如 `{mcp_dir}/db.json`），由服务读写：执行结束后 `mcp/` 的最终状态会交给评分者，rubric 可以据此检查"数据库最终是什么样"。agent 看不到 `mcp/` 目录，只能通过工具访问。

### user_sim.md（仅多轮任务）

模拟用户只能说话，没有工具：需要"用户在自己那边操作"的场景（例如让用户重启设备、查看状态灯），把用户侧的状态和操作结果写进剧本（用户被要求做某个操作时如实描述结果），或者把这些操作做成 agent 的工具。

给模拟用户看的剧本（agent 看不到）：用户是谁（按情境的 `persona`）、想要什么、哪些信息**被问到才说**、看到 agent 的结果后怎么反应（什么情况下提出修改、补充什么新要求、何时满意）、说话风格。剧本里不要写 rubric 的措辞、不要写答案。

## 底线

- **难度**：强模型认真做能做出来，但不能一眼看穿；难点来自真实文件本身（按情境的 `challenge`）：格式不一、脏数据、长文档、跨文件核对。
- **不泄露判分**：instruction、workspace、Dockerfile、skills、mcp 里不抄 rubric 的措辞，不放答案；instruction 和 workspace 里不放 user_sim.md 的内容。
- **不照搬测评题**：会与测评题面做 n-gram 比对，相似的会被拒绝。
- 不含真实个人隐私数据：替换姓名、联系方式等个人信息，其余保持原样。
- 环境必须自包含：执行时可能没有网络，需要的材料都放进 workspace，需要的软件写进 Dockerfile。
