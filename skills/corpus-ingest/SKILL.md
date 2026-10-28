---
name: corpus-ingest
description: 材料采集阶段的入库工具。把 collector 会话采回的一批材料（文件 + manifest.jsonl）去重、规范化、建索引后并入 corpus.dir，再按测评题面做泄漏筛查并隔离可疑文件；build 阶段按索引从语料库取材。
---

# corpus-ingest：材料入库

采集与出题分开：feedback 给出 `material_requirements`（方向 × 题材领域 × 材料类型），collector 会话按需求联网采集，本 skill 负责入库。之后 build 优先从语料库取材，缺了才现场补搜（补搜的材料同样经本 skill 入库）。下文 `scripts/…` 指本 skill 目录下的脚本。

## 一批材料长什么样

collector 的产出目录（例如 `<run_root>/iter_NNN/collect/<方向>/batch/`）：

- 材料文件本身，任意子目录。优先文本、Markdown、CSV、JSON、Office 文档；PDF 等读不了的格式要同时给出文本版本。
- `manifest.jsonl`：每个文件一行，`{"file": "相对路径", "source": "URL 或出处", "domain": "...", "material_type": "...", "license": "...", "direction_id": "..."}`。没有 `source` 的文件不入库。

## 入库

```bash
python scripts/ingest.py add <batch 目录> <corpus.dir>        # 去重、规范化、写 index.jsonl
trajevo leakage --config <cfg> --corpus <corpus.dir>          # 逐文件对测评题面做泄漏筛查
python scripts/ingest.py quarantine <corpus.dir>              # 把筛查不通过的文件移出语料库
python scripts/ingest.py find <corpus.dir> --domain 财务 --type 报表   # build 取材时检索
```

- `add`：按内容 sha256 去重（同一份材料不会入库两次）；文本文件统一为 UTF-8、LF；写入 `<corpus>/<domain>/<sha 前 12 位>-<文件名>`，并在 `index.jsonl` 追加一行（只追加，不改写）。同时报告疑似个人信息（邮箱、手机号、身份证号）的位置——**脱敏由人或 collector 完成**，脚本只提示。
- `quarantine`：读 `trajevo leakage --corpus` 写的 `.leakage.json`，把被标记的文件移到语料库**外面**的 `<corpus.dir>.quarantine/`，在索引里追加一条隔离记录。build 拿到的是整个 `corpus.dir`，所以隔离区必须在它外面；隔离的文件不会被 `find` 返回，也不再参与筛查。

## 底线

- 不放真实个人隐私数据；拿不准就不入库。
- 语料库只在本地，不作为任何文件发往生成侧；build 从中取材后，任务本身还会经过完整的泄漏关卡。
- 入库后的文件就是冻结的素材：要改，就作为新文件重新入库。

## 完成标准

隔离之后再跑一次 `trajevo leakage --corpus`，返回 `ok: true`；`index.jsonl` 里每个文件都有出处。
