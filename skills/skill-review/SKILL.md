---
name: skill-review
description: 审核 agent 运行中沉淀出来、放在 skills.library_root/staging/ 的新 skill，决定收录（移入 approved/）或退回；也用于定期检视已收录 skills，提出清理提案。新 skill 必须先经审核才会被装配给任何会话。
---

# skill-review：先审核，再收录

一个 skill 目录里只能有 `SKILL.md`、`scripts/`，以及库里的记账文件 `_meta.json`；其他任何东西都会让它通不过检查，审核哈希覆盖除 `_meta.json` 之外的全部内容。agent 新写的 skill 由 spawn 放进 `<skills.library_root>/staging/<name>-<hash>/`，附 `_meta.json`（来源角色、任务、迭代、内容 sha256）。**暂存区里的 skill 永远不会被装配**；只有经 `scripts/decide.py` 收录到 `approved/`、并且内容自审核后未被改动的 skill，才会被装配（spawn 会核对 `_meta.json` 里的审核结论和 sha256）。下文 `scripts/…` 指本 skill 目录下的脚本。

## 两种运行方式

- **直接审核**：审查 agent 能访问 `library_root` 时，直接对 staging 目录逐个审核并调用 `decide.py`。
- **在副本上审核**（例如由 `trajevo spawn teacher --role reviewer --input staging=<library_root>/staging` 派生）：只能看到副本，就把结论写成 `review_decisions.json`（声明为输出），由 operator 执行
  `python scripts/decide.py <library_root> --from review_decisions.json`。

## 审核一个暂存条目

`python scripts/list_staging.py <library_root>` 列出待审条目。逐个检查：

1. **结构**：`trajevo check skill <dir>` 通过（SKILL.md 带 name/description，只有 SKILL.md 与 scripts/）。
2. **可用性**：SKILL.md 说清用途、适用的输入格式、用法和示例命令；脚本能在一份样例输入上跑通（在临时目录里试，不在 library 目录里执行）。
3. **重复**：与 `approved/` 及仓库 `skills/` 里已有的 skill 是否功能重叠；重叠就退回或建议合并。
4. **安全**：脚本没有联网下载并执行、删除工作目录之外的文件、读取凭据或环境变量里的密钥等行为。
5. **不含泄题内容**：不包含 rubric 片段、测评题面或测评结果；必要时把内容放进一个临时任务目录，用 `trajevo leakage` 查重。

结论：

```bash
python scripts/decide.py <library_root> <entry> approve --note "<一句理由>"
python scripts/decide.py <library_root> <entry> reject --note "<具体原因>"
```

`review_decisions.json` 的格式：`[{"entry": "<staging 条目名>", "decision": "approve", "note": "..."}]`。收录时同名的已收录 skill 已存在会被拒绝，需人工决定替换；退回的条目移入 `rejected/` 留档。

## 定期检视已收录 skills

当 `approved/` 膨胀或久未检视时，逐个检查是否过时、重复或失效，整理成清理提案（要删除或合并的条目与理由），**交人确认后**再执行。
