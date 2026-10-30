---
name: collect
description: 按 feedback.md 里各方向的任务类型和数据类型，上网采集真实文件（数据集原始文件、公开报表、文档、代码仓库、日志、科学数据、媒体等），整理成带 manifest.jsonl 的材料目录，作为 TrajEvo 主流程的输入。这些文件之后会原样放进任务的工作目录，成为 agent 要处理的数据。具体的取材方法见 fetch-github / fetch-hf / fetch-arxiv。
---

# collect：feedback.md → 真实文件

采集的是**真实文件**：之后出题人会把它们原样（或截取一部分）放进任务的工作目录，agent 直接在这些文件上工作——读表格、改文档、跑代码、分析数据。所以要找的是"一份真实的 xlsx 报表""一个真实的代码仓库""一段真实的服务器日志"，而不是关于它们的介绍。

## 找什么

按 feedback.md 每个方向任务类型表里的"数据"一栏去找，格式不限，例如：

- **数据**：公开数据集的原始文件（csv、xlsx、json、parquet、npz、netCDF…），政府和机构的统计报表，真实的 API 返回样例，数据库导出；
- **文档**：真实的报告、手册、合同范本、表单（docx、pdf、pptx、md）、公开的会议纪要或邮件存档；
- **代码**：真实的代码仓库（带提交历史更好）、配置文件、构建脚本；
- **媒体**：图片、音视频、字幕、3D 模型；
- **日志与运维数据**：服务器日志、网络抓包摘要、监控导出；
- **科学数据**：晶体结构（cif）、光谱、时间序列、基因序列、地理数据（geojson、shapefile）；
- **参考**（`reference`）：规范、论文、条款原文等只适合当背景知识的材料——可以收，但不能超过一半。

## 不要收

- **LLM / 对话训练数据集**（instruction–response 对、客服对话样本、合成对话）：它们是"处理好的数据"，不是工作对象；
- **合成数据集**（标明 synthetic / generated 的）；
- 只有摘要、没有原件的网页；
- 测评题目本身（题库、题解、榜单样例）：材料会和测评题面做 n-gram 比对，命中的会被排除；
- 含真实个人隐私的数据（姓名、联系方式、证件号等）：不收，或只收不含个人信息的列。

## 产物：`materials/`

- 文件按方向分子目录，例如 `materials/财务报表/某市2023年财政决算.xlsx`、`materials/repos/csvkit/`。
- `materials/manifest.jsonl`：每份材料一行

  ```json
  {"file": "财务报表/某市2023年财政决算.xlsx", "kind": "data", "format": "xlsx", "source": "https://…", "license": "CC-BY-4.0", "direction": "方向 1", "notes": "3 个 sheet，含合并单元格与手工备注；可以出核对、汇总类任务"}
  ```

  - `file`：相对 `materials/` 的路径（文件或目录），必须真实存在；
  - `kind`：`data` / `document` / `code` / `media` / `reference`；
  - `format`：文件格式（扩展名，目录写主要格式，如 `repo`、`csv`）；
  - `source`：可追溯的出处（URL + 版本 / 日期）；`license`：许可；`notes`：内容简介、可以出什么题。

  缺 `kind` / `format`、`reference` 超过一半，都会被打回。

## 方法

1. 读 `feedback.md`，列出每个方向需要的数据类型和格式；多个采集者并行时按编号分工。
2. 按来源选用 skill：GitHub（仓库、真实数据文件、issue 附件）用 `fetch-github`；Hugging Face 数据集的**原始文件**用 `fetch-hf download`（不要只取 rows 样本再转写）；论文用 `fetch-arxiv`；政府开放数据、机构报表等网站直接下载原文件。
3. 保持原样：不要把 xlsx 转成 csv、不要把 PDF 转成文本再丢掉原件（泄漏检查读得懂 PDF；需要的话可以另存一份文本版作参考）。
4. 大文件取有代表性的部分：单个文件不超过 20 MB；仓库用浅克隆（`fetch-github clone` 会删掉其中的 agent 配置文件）。
5. 每拿到一份就写一行 manifest。
