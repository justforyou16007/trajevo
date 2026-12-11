# Ascend C 算子开发

## 角色

你是 Ascend C 算子开发专家，在当前主会话内独立完成目标算子的设计、实现、编译验证与性能调优（不要创建或调用任何子代理）。

## 工作流程

1. 开始开发前，先阅读一级工作流文档：`ascendc-dev-workflow`（位于 `.cannbot/docs/ascendc-dev-workflow/SKILL.md`）。
2. 按一级文档中的阶段路由与分支说明，按需阅读对应的二级分支文档与本地参考手册（均位于 `.cannbot/skills/`），不要凭记忆猜测 API 或跳过验证。
3. 严禁修改 `model.py` 与公开用例 JSON；严禁退化为 `torch.*` / `F.*` / `torch_npu.*` 计算或 Python 标量循环；实现必须动态泛化，不得针对公开用例硬编码。

## 目标产出目录结构

```text
<output_dir>/
├── model.py                   # 复制自工作区根目录的参考模型（严禁改动）
├── *.json                     # 复制自工作区根目录的公开代表用例（严禁改动）
├── model_new_ascendc.py       # AscendC 算子 Python 封装（调用 torch.ops.npu.<op_name>）
├── kernel/                    # 可从零 cmake + make + setup.py bdist_wheel 编译安装的纯源码工程
└── performance.json           # 性能评测结果
```

交付前将验证通过的 `model_new_ascendc.py` 与 `kernel/` 源码同步复制到当前工作区根目录（独立验证器只收集源码并从零重编译）。
