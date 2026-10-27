# 阶段：feedback

## 目标

读本轮外部测评的原始结果，找出 student 的能力缺口，整理成若干条"方向"，指导后续出题。

## 输入（目录约定）

- `results/`：`external_eval.results_dir` 的内容——外部测评的原始结果，格式不固定，以实际文件为准。文件可能很大（几十 MB）。
- `difficulty.json`（可能没有）：上一轮生成任务的通过率统计，格式由上一轮 curate 决定。

## 产物

`directions.json`，必须通过 `trajevo check directions`：

```json
{"directions": [
  {"id": "verify-before-finish", "category": "<结果文件里自然存在的域或失败类型>",
   "description": "缺什么能力、应该出什么样的练习题（题型、难度、约束）",
   "evidence_summary": "失败模式的抽象描述和出现频率，不含具体题目细节",
   "priority": 4, "target_tasks": 3, "conversation": false}
]}
```

- `id` 只用字母、数字和连字符，互不重复；`priority` 1–5；`target_tasks` 是要出的题数。
- `conversation: true` 表示这个方向要出多轮对话型任务（用户由模拟用户扮演）；需要覆盖单轮工具型与多轮对话型两类形态。
- 可选 `language` 覆盖默认的产出语言（config 的 `generation.language`）。

## 底线

- **格式自行识别**：先抽样看清结果文件的结构，再写脚本统计、过滤、抽样；不要整份读入。
- **category 跨轮可比**：对齐结果文件里自然存在的域或失败类型命名，同一类问题每轮用同一个 category。
- **只给方向，不复述题目**：不得出现具体题目的文件名、标识符、数值、场景细节或评分措辞。只有一道题支撑的方向，priority 给 1。
- 不修改输入。

## skills

你的配置目录里装好了可用的 skills，处理结构化内容前先看有没有现成的。新写的、值得复用的处理方法放进 `skills_new/<名字>/`（`SKILL.md` + `scripts/`），审核通过后才会被后续任务使用。
