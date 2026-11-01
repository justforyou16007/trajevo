---
name: fetch-arxiv
description: 从 arXiv 取论文材料——检索论文、取元数据、把 HTML 全文转成纯文本保存（泄漏检查读得懂）、下载 PDF。需要方法描述、实验流程、领域知识类材料时使用。
---

# fetch-arxiv

`scripts/arxiv.py`（只用标准库），输出 JSON：

```bash
python scripts/arxiv.py search "conservative regridding climate" --limit 10 --sort submittedDate
python scripts/arxiv.py get 2610.02826
python scripts/arxiv.py text 2610.02826 materials/papers/2610.02826.txt   # 推荐：纯文本全文
python scripts/arxiv.py pdf 2610.02826 materials/papers/2610.02826.pdf    # 需要原始排版时
```

- `text` 取 `arxiv.org/html/<id>` 的全文，去掉脚本、公式标记和导航，保留标题与段落；老论文可能没有 HTML 版，此时用 `pdf` 并在 manifest 里注明。
- arXiv API 要求请求间隔约 3 秒，批量检索时放慢节奏；走 `HTTPS_PROXY`。

## 建议

- 论文适合作为"领域背景 + 方法步骤"的素材：任务可以要求按论文的方法处理工作区里的数据，但不要让任务变成复述论文。
- manifest 里写 `source`（abs 链接）和许可（多数为 arXiv 非独占许可，转载前确认）。
