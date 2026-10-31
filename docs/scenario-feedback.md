# 场景反馈的简化依据

当前流程：一个会话探索输入，直接输出按业务场景组织的 feedback.md；每个场景进入一个出题会话。
没有独立提取模型，也没有六维表格、证据标签 schema 或反馈脱敏门控。

## 参考方法

| 方法 | 原方法的做法 | 本项目借鉴的部分 |
|---|---|---|
| [Self-Instruct](https://arxiv.org/abs/2212.10560) / [生成代码](https://github.com/yizhongw/self-instruct/blob/main/self_instruct/bootstrap_instructions.py) | 生成指令，再用相似度和质量规则筛选产物 | 对生成的任务做过滤，不为反馈增加一个专职提取模型 |
| [ToolSandbox 场景定义](https://github.com/apple-aiml-research/ToolSandbox/blob/main/tool_sandbox/common/scenario.py) | 场景持有初始执行上下文和验收条件，支持工具与状态扩展 | 用具体情境、初始状态和目标组织训练问题 |
| [AReaL / EigenData](https://arxiv.org/abs/2601.22607) / [tau2 数据卡](https://huggingface.co/datasets/inclusionAI/AReaL-tau2-data) | 合成工具对话，逐实例检查；发布数据包含用户场景、数据库和执行检查 | 用场景、状态和可执行验收描述实例，不把整个测评名当作训练需求 |

这是本项目的工程取舍，不能据这些方法推导出“所有方法都只有一步反馈”。EigenData 本身也使用多智能体流程。
这些材料只作方法参考；目标仍然只有 tau2-bench 和 AutomationBench，没有导入这些参考方法的任务作为训练题。

## 最小约定

```markdown
### 场景 1：缺货订单的替换与退款

用户希望尽快补齐订单，但只接受一部分替代品。客服需要核实库存、确认选择，
再完成退款或替换，并保证账单与库存一致。

可以讨论失败细节、来源、待验证假设、工具、skills 或多轮沟通，不要求统一表格。
```

宿主只要求场景有编号、业务标题和正文，编号不重复；标题不以 benchmark/style 命名。
缺少 Markdown 标题标记的“场景 N：…”会报格式问题，避免把后一场景静默并入前一节。
正文可以引用测评名称、URL 和具体证据。可选交付表格中的精确值会约束任务类型；
未提供或写成“单轮或多轮”“视情况”等讨论文字时，出题会话自行选择。

## 检查放在哪里

- 反馈：保证能按场景调度，不检查原题相似度。没有真实 student 结果时，skill 要求将判断表述为假设。
- 出题：使用 create-task/rewardkit skills，另造实例、数据、工具和答案；来源与假设留在反馈/宿主日志中。
- 宿主：要求非空题面索引，检查最终任务的 benchmark 名称、整题相似度、长片段复制、文件复用和私有答案复制。
- 执行：测试、参考解和模拟用户目标不给做题模型；MCP 服务文件单独隔离；统一 verifier 检查 oracle、nop 和 solver。

词面查重无法识别所有结构同构或同义改写，也不能证明语义独立。模型在分析时见过来源，仍可能受到来源影响；
最终应依靠留出的独立场景评测泛化效果，而不能把“通过查重”等同于“绝无泄漏”。
