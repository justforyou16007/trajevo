---
name: task-texts
description: 换基准或基准版本更新后，从外部测评结果中提取每道题的题面，写成 external_eval.task_texts_dir 下的 .txt 文件，供 trajevo leakage 做泄漏查重。题面只进索引，永远不进任何 teacher 的输入目录。
---

# task-texts：整理泄漏索引的题面

`trajevo leakage` 用 `external_eval.task_texts_dir` 下的每个 `*.txt` 文件作为一道"测评题"，计算新生成任务对它的包含率。这个目录缺失或为空时，leakage 会直接报错，bundle 和 export 都会拒绝任务。

## 做什么

1. 读 `external_eval.results_dir` 里的原始结果，或者测评方提供的题目文件。格式不预设，先抽样看结构，再写解析脚本；解析脚本值得复用时，按 skill 约定沉淀（放进 `skills_new/`，审核后收录）。
2. 对每道题，提取**题面本身**：用户请求、关键素材描述、对交付物的要求。不要放评测答案、评分细则或模型输出。
3. 把提取结果整理成 JSONL（每行 `{"id": "...", "text": "..."}`），再用脚本写成文件：

   ```bash
   python scripts/write_texts.py tasks.jsonl <task_texts_dir>     # scripts/ 指本 skill 目录下的脚本
   ```
   脚本会把 id 清洗成安全的文件名，并拒绝覆盖已有的不同内容（换版本时先清空目录）。

## 底线

- `task_texts_dir` 必须在 run_root、sandbox_root 之外，并且**不放进任何 teacher 的输入**（spawn 只拷贝显式声明的输入，不要把这个目录作为输入传给任何角色）。
- 分词：拉丁字母/数字按词，中日韩文字按单字。不足一个 shingle（默认 8 个 token）的题面太短，不参与判断；多段素材可以合并成一个 txt。
- 换基准或改了泄漏设置后，所有任务的旧泄漏记录自动失效（记录绑定了题面索引与设置的摘要），需要重跑 `trajevo leakage`。

## 完成标准

`trajevo check config --config <cfg>` 不再报 task_texts_dir 的问题；抽查几道题，确认 `trajevo leakage` 对原题面的拷贝判为不通过。
