# 阶段：feedback

## 目标

找出 student 现在缺什么，整理成若干条"方向"指导出题。方向有三类：

- **new_capability**：读本轮外部测评的原始结果，找能力缺口。
- **hardening**：读上一轮的难度统计，把 student 已经稳定做对的题改得更难，而不是丢掉（环境构建很贵）。
- **easing**：student 连续几轮都做不对、强模型也很勉强的题，拆简单一些，让它先学会一部分。

同时给出每个方向需要的材料（`material_requirements`），供采集阶段批量准备。

## 输入（目录约定）

- `results/`：`external_eval.results_dir` 的内容——外部测评的原始结果，格式不固定，以实际文件为准。文件可能很大（几十 MB）。
- `difficulty.json`（第 0 轮没有）：上一轮 curate 写的每道题通过率。
- `ledger_events.jsonl`（第 0 轮没有）：方向记录（`<run_root>/ledger/events.jsonl` 的副本）。

## 先做：测评摘要与方向记录

1. 从原始结果整理 `eval_summary.json`：`{"<category>": {"score": 0.62, "n": 40}}`，每个 category 的通过率（或得分）和题数，category 跨轮保持一致。
2. 用 `direction-ledger` 生成包含本轮测评的摘要再读：
   `python <skills>/direction-ledger/scripts/ledger.py summary --events ledger_events.jsonl --with-eval eval_summary.json --iter <N>`
   摘要里每个 category 练过几轮、导出多少、测评前后变化（✔ / ✘ / ?），以及每条派生链条到了第几轮。

## 产物

`directions.json`，必须通过 `trajevo check directions directions.json --config <cfg>`（带 `--config` 时还会核对派生链条）：

```json
{"directions": [
  {"id": "verify-before-finish", "kind": "new_capability", "language": "zh",
   "category": "<结果文件里自然存在的域或失败类型>",
   "description": "缺什么能力、应该出什么样的练习题（题型、难度、约束）",
   "evidence_summary": "失败模式的抽象描述和出现频率，不含具体题目细节",
   "priority": 4, "target_tasks": 3, "conversation": false,
   "continues": [], "rationale": "为什么是这个方向；延续旧方向时说明换了什么角度"},
  {"id": "invoice-recon-h1", "kind": "hardening", "language": "zh", "category": "cat-finance",
   "description": "在原题基础上加大难度的方式（更多干扰数据、隐含约束、多步依赖……）",
   "derived_from": "iter_002/tasks/invoice-recon-1", "round": 1,
   "priority": 3, "target_tasks": 1}
 ],
 "material_requirements": [
  {"direction_id": "verify-before-finish", "domain": "财务", "material_type": "月度报表（xlsx）",
   "notes": "需要多张表之间有可核对的关系"}
 ]}
```

- `id` 只用字母、数字和连字符，互不重复（不区分大小写）；`priority` 1–5；`target_tasks` 是要出的题数。
- `conversation: true` 表示这个方向要出多轮对话型任务（用户由模拟用户扮演）；需要覆盖单轮工具型与多轮对话型两类形态。
- **`language` 必填**：这个方向的题目用什么语言写。从测评数据判断（测评题是英文就写 `en`）——design 和 build 看不到测评数据，只能照这个字段写。
- **hardening / easing**：`derived_from` 是原题相对 run_root 的路径；`round` 是它在派生链条里的深度（原题为 0，派生出的题再派生就是 2……），不超过 `lineage.max_rounds`。每道题只派生一次：链条要继续，就从链条上最新的那道题派生（`check directions --config` 会拒绝重复派生）。从 `difficulty.json` 的 `hardening_candidates` / `easing_candidates` 里挑；链条到上限的不再派生。

## 底线

- **格式自行识别**：先抽样看清结果文件的结构，再写脚本统计、过滤、抽样；不要整份读入。
- **category 跨轮可比**：对齐结果文件里自然存在的域或失败类型命名，同一类问题每轮用同一个 category。
- **读记录再出方向**：摘要里标 ✘ 的方向（练过之后测评没有上升）不要原样再练；要延续就写 `continues` 和 `rationale` 说明换了什么。
- **必须用上难度统计**：`difficulty.json` 存在时，逐个考虑硬化 / 降难候选，不派生的在某个方向的 `rationale` 里说明原因。
- **只给方向，不复述题目**：不得出现具体题目的文件名、标识符、数值、场景细节或评分措辞。只有一道题支撑的方向，priority 给 1。`material_requirements` 同样只写领域和材料类型，不写测评题的内容。
- 不修改输入。

## skills

你的配置目录里装好了可用的 skills（包括 `direction-ledger`），处理结构化内容前先看有没有现成的。新写的、值得复用的处理方法放进 `skills_new/<名字>/`（`SKILL.md` + `scripts/`），审核通过后才会被后续任务使用。
