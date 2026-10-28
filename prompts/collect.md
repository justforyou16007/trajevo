# 阶段：collect

## 目标

按 feedback 的 `material_requirements` 批量采集真实材料，入库到本地语料库（`corpus.dir`），让 design / build 从语料库取材，而不是每道题现场上网。网络是脆弱环节：集中在这一步，失败可以重试，结果冻结后可复现。

## 输入（目录约定）

- `directions.json`（含 `material_requirements`）。
- 语料库索引（`<corpus.dir>/index.jsonl`，可能为空）：已经有的材料不必重复采集，先用 `skills/corpus-ingest` 的 `find` 查。

## 产物

每个方向一批材料，放在 `collect/<方向 id>/batch/`：

- 材料文件本身（文本、Markdown、CSV、JSON、Office 文档优先；PDF 等读不了的格式同时给出文本版本）。
- `manifest.jsonl`：每个文件一行 `{"file", "source", "domain", "material_type", "license", "direction_id"}`。**没有出处的文件不会入库。**

之后由 operator（或本会话，如果装了 `corpus-ingest`）入库：

```bash
python skills/corpus-ingest/scripts/ingest.py add collect/<方向>/batch <corpus.dir>
trajevo leakage --config <cfg> --corpus <corpus.dir>
python skills/corpus-ingest/scripts/ingest.py quarantine <corpus.dir>
```

## 底线

- **只采材料，不出题**：不写 rubric、instruction，不按测评题的样子去找"相似题"。
- **不采测评题**：测评题面、答案、讨论帖都不要；泄漏筛查会把它们隔离，但不要指望它兜底。
- **无隐私**：真实个人信息不入库；入库脚本会提示疑似邮箱、手机号、身份证号，出现就脱敏或放弃这份材料。
- **记出处与许可**：`source` 写到能找回原文的程度；许可不允许使用的材料不采。
- 采集会话需要联网（给 collector 角色配置代理变量）；其余阶段都不联网。

## skills

`corpus-ingest`（入库、筛查、检索）；格式转换类的 skill 先看有没有现成的。新写的、值得复用的方法放进 `skills_new/<名字>/`（`SKILL.md` + `scripts/`），审核通过后才会被后续任务使用。
