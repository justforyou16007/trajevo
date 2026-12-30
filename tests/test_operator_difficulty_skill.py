"""The operator-difficulty-grading skill: layout, calibration anchors and signal collector."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from conftest import REPO

SKILL = REPO / "src/trajevo/resources/skills/operator-difficulty-grading"
SCRIPT = SKILL / "scripts/collect_signals.py"

PROTO = """\
category: FusedComposite
difficulty: L4
description: synthetic operator
inputs:
- description: input
  dtype:
  - float16
  name: x
outputs:
- description: output
  dtype:
  - float16
  name: y
attrs:
- default: false
  name: flag
  type: bool
"""

DESC = """\
# Synthetic Op

**算子特征**：
- 难度等级：L4（FusedComposite）
- 融合矩阵乘；矩阵状态 rank-1 更新

**为何是 L5**（约为 L4 的 2 倍难度）：
- 持久化 megakernel
"""

GOLDEN = """\
import torch

def op(x: torch.Tensor, flag: bool = False):
    y = x.to(torch.float32)
    for _ in range(2):
        y = torch.matmul(y, y)
    return y.to(x.dtype)
"""

CASES = """\
cases:
- attrs:
    flag: false
  case_id: 1
  dtype:
  - float16
  input_shape:
  - - [8, 8]
"""


def _run(tmp_path: Path) -> dict:
    op = tmp_path / "level4" / "synthetic_op"
    op.mkdir(parents=True)
    (op / "proto.yaml").write_text(PROTO, encoding="utf-8")
    (op / "desc.md").write_text(DESC, encoding="utf-8")
    (op / "golden.py").write_text(GOLDEN, encoding="utf-8")
    (op / "cases.yaml").write_text(CASES, encoding="utf-8")
    result = subprocess.run([sys.executable, "-I", str(SCRIPT), str(op)],
                            capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(result.stdout)


def test_skill_layout_and_frontmatter():
    text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert re.match(r"^---\nname: operator-difficulty-grading\ndescription: .+\n---\n", text)
    assert (SKILL / "references/anchors.md").is_file()
    assert SCRIPT.is_file()


def test_anchors_cover_season2_levels():
    text = (SKILL / "references/anchors.md").read_text(encoding="utf-8")
    head = text.split("## 类别与等级分布")[0]
    parts = re.split(r"^## (L[1-5]) .+$", head, flags=re.M)
    counts = {parts[i]: len(re.findall(r"^\| `[a-z0-9_]+` \|", parts[i + 1], re.M))
              for i in range(1, len(parts), 2)}
    assert counts == {"L1": 2, "L2": 13, "L3": 27, "L4": 13, "L5": 5}


def test_collect_signals_reads_metadata_and_flags_conflict(tmp_path):
    data = _run(tmp_path)
    declared = data["declared"]
    assert declared["proto_difficulty"] == "L4"
    assert declared["directory_level"] == "L4"
    assert declared["category"] == "FusedComposite"
    assert declared["input_count"] == 1
    assert declared["output_count"] == 1
    assert declared["attrs"] == ["flag"]
    assert data["signals"]["reference"]["counts"]["loops"] == 1
    assert any(ex["name"] == "torch.matmul"
               for ex in data["signals"]["reference"]["features"]["contraction"]["examples"]
               if isinstance(ex, dict))
    assert data["label_conflict"]
    hints = "\n".join(data["heuristic_hints"])
    assert "matrix-valued state" in hints
    assert "attention over matmul" in hints or "contraction" in hints
