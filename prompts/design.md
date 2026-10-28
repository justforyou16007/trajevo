# 阶段：design

## 目标

为一个方向设计若干道练习任务，**先写 rubric**：之后会有人根据 rubric 反向搭建环境和任务请求。

## 输入（目录约定）

- `direction.json`：要练习的方向（见 feedback 阶段的 schema）。
- 可选：语料库索引（`corpus.dir` 下的 `index.jsonl`）——设计题目时优先围绕已经采集到的真实材料。
- 派生方向（`kind: hardening` / `easing`）另有原题的 `rubric.json`、`blueprint.json`，以及学生 rollout 的 `transcript.md`（加难给通过的，降难给失败的；由 operator 作为输入给出），用来看清学生是怎么轻松做对、或者卡在哪里的。

## 产物

`rubric_1.json` … `rubric_N.json`（N = 方向的 `target_tasks`，或 operator 在请求里指定的数量），每份必须通过 `trajevo check rubric`：

```json
{"title": "简短且唯一的标题",
 "summary": "2–4 句：场景、要做什么、初始工作区里应该有什么",
 "items": [
   {"id": "r1", "text": "result.csv 存在且列为 date,total", "kind": "deterministic",
    "critical": true, "weight": 2, "how_to_verify": "head -1 result.csv  # 期望 date,total"},
   {"id": "r2", "text": "交付前回读并核对了输出", "kind": "judgment", "critical": false, "weight": 1}
 ]}
```

- 3–10 条，每条只考察一件事，在最终工作区、最终回答或过程记录里可以观察到。
- 有确定答案的写成 `deterministic`，`how_to_verify` 必须具体可执行；质量类写成 `judgment`，标准要具体。
- 决定任务成败的条目标 `critical: true`（至少一条），用 `weight` 表示重要程度。
- 方向 `conversation: true` 时，按你的设计在 rubric 里附加给环境搭建者的对话设计信息（字段名、形式自定），rubric 可以包含对话行为条目（该问的问了没有、该确认的确认了没有）。

产出通过校验后，由执行本阶段的 agent（或 operator）为每份 rubric 建任务目录 `tasks/<方向 id>-<k>/`，放入 `rubric.json`（即 `rubric_k.json`）和该方向的 `direction.json`——这就是 runbook 里 design 阶段"完成"的标志。

## 派生方向

在原题的 rubric 上改，而不是另起一题：

- **hardening**：保留原来的考察点，加上让学生之前那条轻松路径走不通的条目（更多干扰、隐含约束、需要核对的中间结果、多步依赖……）。
- **easing**：保留核心考察点，去掉学生反复卡住的那部分，或者拆成更小的一步；不要简单到失去训练价值。

新 rubric 是一道独立的新题，标题与原题不同；`summary` 里写明相对原题改了什么。

## 底线

- **信息边界**：模拟用户不知道答案、不知道 rubric；rubric 不能依赖任务请求和工作区都给不出的隐藏信息。
- 任务在无网、无人可问的沙箱里，一个称职的 agent 用约 10–60 次工具调用能完成。
- 同一方向的多道题在场景、领域和难度上要有差异；不要提到测评、评分或 rubric。

## skills

你的配置目录里装好了可用的 skills，先看有没有现成的。新写的、值得复用的方法放进 `skills_new/<名字>/`（`SKILL.md` + `scripts/`），审核通过后才会被后续任务使用。
