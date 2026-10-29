---
name: fetch-github
description: 从 GitHub 取材料——搜索仓库、查看目录树、读 issue、下载单个文件、浅克隆仓库（自动删除 CLAUDE.md/.claude 等 agent 配置文件）。需要真实代码库、配置、真实问题描述时使用。
---

# fetch-github

`scripts/github.py`（只用标准库，克隆需要 git），输出 JSON：

```bash
python scripts/github.py search-repos "csv parser language:python stars:>200" --limit 10 --sort stars
python scripts/github.py tree owner/repo --ref main          # 先看目录树，再决定拿什么
python scripts/github.py issues owner/repo --state closed --limit 20   # 真实问题 → 出题素材
python scripts/github.py file owner/repo path/in/repo.py materials/repos/x.py --ref main
python scripts/github.py clone owner/repo materials/repos/repo --ref v1.2.0
```

- 搜索语法同 GitHub：`language:`、`stars:>N`、`topic:`、`license:mit` 等。
- `clone` 是 `--depth 1` 浅克隆，之后删除 agent 配置文件，输出里的 `removed_harness_files` 列出删了什么。
- 设置 `GITHUB_TOKEN` 可提高速率限制（不设也能用）；走 `HTTPS_PROXY`。

## 建议

- 先 `search-repos` / `tree` 看清楚，再下载；大仓库只取需要的子目录或文件。
- 在 manifest 里记 `source`（仓库 URL + ref）和 `license`；优先宽松许可（MIT/Apache/BSD）。
- issue 和 PR 讨论是很好的"真实请求"素材，但不要原样当题面。
