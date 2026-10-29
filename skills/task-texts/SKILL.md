---
name: task-texts
description: 换基准或基准版本更新后，从外部测评结果中提取每道题的题面，写成 benchmark_texts_dir 下的 .txt 文件，供 TrajEvo 的泄漏脚本做 n-gram 查重。题面只进索引，永远不进任何 agent 的输入目录。
---

# task-texts：整理泄漏索引的题面

TrajEvo 的泄漏脚本把 `benchmark_texts_dir` 下的每个 `*.txt` 文件当作一道"测评题"，计算采集的材料和生成的任务对它的包含率。这个目录缺失时，`trajevo run`（generate 阶段）和 `trajevo collect` 会直接报错。

## 做什么

1. 读测评结果，或者测评方提供的题目文件（例如用 `fetch-github` 克隆测评仓库、用 `fetch-hf` 取数据集），找到全部题目。格式不预设，先抽样看结构，再写解析脚本。在 `trajevo feedback --texts-out` 里，产物写到会话目录的 `task_texts/`。
2. 对每道题，提取**题面本身**：用户请求、关键素材描述、对交付物的要求。不要放评测答案、评分细则或模型输出。
3. 把提取结果整理成 JSONL（每行 `{"id": "...", "text": "..."}`），再用脚本写成文件：

   ```bash
   python scripts/write_texts.py tasks.jsonl <benchmark_texts_dir>     # scripts/ 指本 skill 目录下的脚本
   ```
   脚本会把 id 清洗成安全的文件名，并拒绝覆盖已有的不同内容（换版本时先清空目录）。

## 底线

- `benchmark_texts_dir` 必须在 `run_root` 之外（配置校验会拒绝重叠），也不要放在 `sandbox_root` 下，并且**不作为任何 agent 的输入**。
- 分词：拉丁字母/数字按词，中日韩文字按单字。不足一个 shingle（默认 8 个 token）的题面太短，不参与判断；多段素材可以合并成一个 txt。

## 完成标准

抽查几道题：把原题面放进一个任务的 instruction.md，`trajevo leakage <任务目录> --config <cfg>` 判为不通过。
