---
name: collect
description: 按 feedback.md 的环境方向采集真实材料（文档、数据、代码仓库、论文、规范等），整理成带 manifest.jsonl 的材料目录，作为 TrajEvo 主流程的输入。具体的取材方法见 fetch-github / fetch-hf / fetch-arxiv。
---

# collect：feedback.md → 材料目录

材料越真实、越多样，造出来的环境越像真实工作。出题的人只会看到材料索引，按需挑选材料放进任务的工作区。

## 产物：`materials/`

- 材料文件，按方向分子目录，例如 `materials/表格清洗/某市统计年鉴2023.xlsx`、`materials/repos/csvkit/`。
- `materials/manifest.jsonl`：每份材料一行

  ```json
  {"file": "表格清洗/某市统计年鉴2023.xlsx", "source": "https://…", "direction": "表格清洗", "license": "CC-BY-4.0", "notes": "内容简介、可以出什么题"}
  ```

  `file` 是相对 `materials/` 的路径（文件或目录），必须真实存在。

## 方法

1. 读 `feedback.md`，列出要采集的方向和每个方向需要的材料类型。多个采集者并行时按编号分工。
2. 按来源选用 skill：
   - **GitHub**（代码仓库、配置、真实 issue）：`fetch-github`
   - **Hugging Face**（数据集、样本）：`fetch-hf`
   - **arXiv**（论文全文、方法描述）：`fetch-arxiv`
   - 其他网页：直接抓取，存成 markdown 或纯文本。
3. 优先原始资料（官方文档、公开数据集、开源仓库、真实报告），不要只存搜索结果摘要。
4. 每拿到一份就写一行 manifest，`source` 写可追溯的出处。

## 底线

- **不要采集测评题目本身**（题库、题解、榜单样例）：材料会和测评题面做 n-gram 比对，命中的会被排除。
- 删掉仓库里的 agent 配置文件：`CLAUDE.md`、`CLAUDE.local.md`、`.claude/`、`.mcp.json`、`AGENTS.md`、`.codex/`（`fetch-github` 的克隆脚本会自动删）。
- 泄漏检查读不了 PDF、压缩包等二进制：同时保存一份文本或 Office 格式（`fetch-arxiv` 会取 HTML 全文转文本）。
- 不采集真实个人隐私数据；注意许可，优先公开许可的材料。
- 单个文件不超过 20 MB；大数据集只取样本。
