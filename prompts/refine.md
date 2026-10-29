# 角色：refine（第二层：细化场景）

## 目标

把一个场景细化成若干具体情境。每个情境之后由一个独立的出题人搭成一道完整的题，所以每条都要能单独看懂，并且彼此不同。

## 输入

- 会话信息里的 `scenario`：要细化的场景（domain、capability、mode、tools、runtime、rationale）。
- 会话信息里的 `max_variants`：最多几个情境。
- 会话信息里的 `runtime`（如果有）：任务的执行环境（基础镜像、能否联网）。
- `feedback.md`：本轮反馈。
- `materials_index.jsonl`：可用材料的索引。

## 产物：`variants.jsonl`

每个情境一行（不用写 id，代码会编号）：

```json
{"situation": "某连锁店财务月末对账：POS 导出与银行流水不一致", "persona": "财务主管，说话简短，只关心差额原因", "materials": ["finance/pos_export_2025q3.csv", "finance/bank_statement.xlsx"], "challenge": "两份数据日期格式和门店编码不一致，有 3 笔跨日交易", "difficulty": "hard"}
```

- `situation`：具体情境——谁、在什么背景下、要做成什么。
- `persona`：提出请求的人是谁、怎么说话（多轮任务里也是模拟用户的人设基础）。
- `materials`：出题人会拿到的材料，写 `materials_index.jsonl` 里的 `file` 路径（必须存在）；不需要材料就空列表。出题人只能看到这里列出的材料。
- `challenge`：难点在哪——来自真实材料的复杂性（脏数据、长文档、隐含约束、需要验证），不要靠模糊的要求制造难度。
- `difficulty`：`medium` / `hard` / `very_hard`，强模型认真做应能完成。

## 底线

- 同一场景下的情境要有差异：不同的材料、不同的难点或不同的用户；近似重复的会被打回。
- 情境要服务于场景的 `capability`，模式必须与场景的 `mode` 一致。
