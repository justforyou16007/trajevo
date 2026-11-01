---
name: fetch-hf
description: 从 Hugging Face Hub 取数据集材料——搜索数据集、查看信息和许可、列文件、按需下载单个文件（有大小上限）、通过 datasets server 取样本行。需要真实数据（表格、文本、标注样本）时使用。
---

# fetch-hf

`scripts/hf.py`（只用标准库），输出 JSON：

```bash
python scripts/hf.py search "invoice ocr" --limit 10
python scripts/hf.py info owner/dataset                 # 许可、是否 gated、文件列表
python scripts/hf.py splits owner/dataset               # 可用的 config / split
python scripts/hf.py rows owner/dataset --config default --split train --length 50
python scripts/hf.py download owner/dataset data/train.csv materials/ds/train.csv --max-bytes 20000000
```

- 大数据集不要整份下载：用 `rows` 取样本，存成 JSONL 或 CSV，manifest 里写清来源和抽样方式。
- 文件超过 `--max-bytes`（默认 20 MB）时会中止下载。
- gated 数据集需要设置 `HF_TOKEN`；走 `HTTPS_PROXY`。

## 建议

- 先看 `info` 里的许可（`license`）再用，写进 manifest。
- 数据集若是某个测评的题库（benchmark、eval、test set），不要采集。
