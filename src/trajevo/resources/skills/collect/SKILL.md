---
name: collect
description: 为具体业务场景按需采集政策、业务参考和真实数据，记录来源与许可；需要外部材料时使用。含 GitHub、Hugging Face、arXiv 的取材脚本。
---

# collect：按任务需要准备外部材料

先理解业务场景需要什么：政策、流程、领域数据、应用文档、记录结构或附件。材料可以供出题参考，也可以成为任务输入；纯工具任务常常只需要自己写的、像真实业务的数据。

## 找什么

按 assignment.md 的目标选择材料，格式不限：

- **数据**：公开数据集的原始文件（csv、xlsx、json、parquet…）、政府和机构的统计报表、真实的 API 返回样例；
- **文档**：真实的报告、手册、合同范本、表单（docx、pdf、pptx、md）、公开的会议纪要；
- **代码**：真实的代码仓库（带提交历史更好）、配置文件、构建脚本；
- **媒体、日志、科学数据**：按任务需要；
- **参考**：规范、论文、条款原文等背景知识。

## 不要收

- LLM / 对话训练数据集、合成数据集、只有摘要没有原件的网页；
- 测评题目本身（题库、题解、榜单样例）：提交时会和原题比对，命中的会被拒；
- 含真实个人隐私的数据。

## 取材脚本（`scripts/`，只用标准库，输出 JSON，走 `HTTPS_PROXY`）

```bash
python scripts/github.py search-repos "csv parser language:python stars:>200" --limit 10 --sort stars
python scripts/github.py tree owner/repo --ref main
python scripts/github.py issues owner/repo --state closed --limit 20
python scripts/github.py file owner/repo path/in/repo.py materials/repos/x.py --ref main
python scripts/github.py clone owner/repo materials/repos/repo --ref v1.2.0     # 浅克隆，删除 agent 配置文件
python scripts/hf.py search "invoice ocr" --limit 10
python scripts/hf.py info owner/dataset                                        # 许可、gated、文件列表
python scripts/hf.py rows owner/dataset --config default --split train --length 50
python scripts/hf.py download owner/dataset data/train.csv materials/ds/train.csv --max-bytes 20000000
python scripts/arxiv.py search "conservative regridding climate" --limit 10
python scripts/arxiv.py text 2610.02826 materials/papers/2610.02826.txt
```

`GITHUB_TOKEN`、`HF_TOKEN` 可提高速率或访问 gated 数据集；arXiv 请求间隔约 3 秒。

## 产物：`materials/`

- 文件按用途分子目录；保持原样（不要把 xlsx 转成 csv 后丢掉原件）；单个文件不超过 20 MB。
- `materials/manifest.jsonl`：每份材料一行，`file`、`kind`（data / document / code / media / reference）、`format`、`source`（URL + 版本或日期）、`license`、`notes`（内容简介、可以出什么题）。

## 需要模拟数据时

确实需要造数据（例如模拟系统里的记录），内容和文件名都要像真实业务：合理的机构名与人名（不得使用真实个人信息）、前后一致的记录、合理的金额与日期、业务化的文件名和字段名。禁止乱码、占位符、lorem ipsum 和 `test1.csv` 这类测试式命名。在 manifest 里标为 `"source": "simulated"` 并说明生成依据。
