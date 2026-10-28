---
name: direction-ledger
description: 跨迭代的方向记录。每轮 export 后记录练了哪些方向、导出了多少；拿到新一轮外部测评后记录各 category 的分数；feedback 开始前输出不超过 1000 字的摘要（每个 category 练过几轮、导出多少、测评变化、硬化链条到第几轮），避免重复练无效方向。
---

# direction-ledger：方向记录

trajevo 每轮的 feedback 只看得到本轮测评；这个 skill 把"练过什么、有没有用"留下来。记录只追加，只由 `scripts/ledger.py` 写入 `<run_root>/ledger/events.jsonl`。下文 `scripts/…` 指本 skill 目录下的脚本。

## 什么时候调用

| 时机 | 谁 | 命令 |
|---|---|---|
| feedback 会话里，写完 `eval_summary.json` 之后 | feedback | `python scripts/ledger.py summary --events ledger_events.jsonl --with-eval eval_summary.json --iter N`（`ledger_events.jsonl` 是 operator 给的副本） |
| feedback 通过关卡之后 | operator | `python scripts/ledger.py eval --run-root <run_root> --iter N --file <iter>/feedback/eval_summary.json` |
| 每轮 export 完成后 | operator | `python scripts/ledger.py record --run-root <run_root> --iter N` |

- `record` 自己从磁盘读本轮的 `feedback/directions.json`、各任务的 `direction.json`、`curate/difficulty.json` 和 `export/sft.jsonl`，数字不由 agent 手填。`difficulty.json` 里每道题的通过率可以写成数字，也可以写成 `{"pass_rate": x}`（或放在 `tasks` 下）。
- `--with-eval` 让摘要包含本轮还没记录的测评，这样 feedback 能看到上一轮练过的方向这次测评有没有涨。
- `eval_summary.json` 由 feedback 会话从原始测评结果整理：`{"<category>": {"score": 0.62, "n": 40}}`，category 与 directions 的 category 同名。脚本会校验格式。

## 摘要怎么读

每个 category 一行：练过的轮次、导出的训练条数、最近两次测评分数及变化，标记 ✔（练过之后测评上升）、✘（练过之后没有上升）、?（练过之后还没有新测评）。派生链条（硬化 / 降难）按原题列出当前深度；到 `lineage.max_rounds` 的链条不再派生。

被标 ✘ 的方向不要原样再练：换角度（`continues` 写明延续了哪个方向、`rationale` 写清为什么换），或者放弃。

## 底线

- 摘要里只有 category、方向 id 和数字，不复述测评题目。
- `events.jsonl` 只追加；某轮记错了，就再 `record` 一次，摘要以每轮最后一条为准。
