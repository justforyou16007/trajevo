# 输入与场景反馈

feedback 和 data 都使用 `--prompt` 接收用户意图：业务需求、本地路径、链接、评测结果和历史统计可以自由组合。只写一个路径也可以。

```bash
trajevo feedback --config configs/default.yaml --prompt "结合 datasets/ 和 evaluations/，分析售后政策执行问题" --out runs/demo
trajevo data --config configs/default.yaml --out runs/demo
```

相对路径始终以命令执行目录为基准。裸的已有文件或目录会另复制为反馈会话中的 source；混合文字中的路径与链接由 agent 根据提示中的执行目录自行访问。不对自然语言做路径猜测或输入类型分类。输出目录应与所有原始输入分开：宿主检查裸路径是否重叠，混合文字中的路径仍由 agent 识别，不会逐个执行这项路径检查。

一个反馈会话直接产出场景分析和原题查重适用说明，没有独立提取阶段。正文允许来源名称、链接、证据和不确定性；有实际模型结果才称实测。

每个场景用 `## 业务情境` 标题，语言不限；这些最外层标题均表示场景，通用说明写在首个场景前，内部细节使用更深层标题。单个场景可以直接写正文。标题描述业务情境，避免用数据集名称或笼统能力代替场景。若使用“场景 N：”或“Scenario N:”编号标题，则只按编号标题划分场景，概述和附录不会占用场景会话。

```markdown
## 核对报销凭证并处理差异
expected_trajectories: 12

费用记录与发票、卡流水不一致，需要逐项核实并说明处理结果。

## 处理订单缺货后的替换与退款
expected_trajectories: 4

在客户偏好、库存和退款政策之间选择合规的处理方式。
```

expected_trajectories 是可选的轨迹软预期，不是任务数。没有要求时均分；部分指定时，未指定场景分享剩余量（已分完时可为零）；全部指定的近似数量按全局目标归一化。场景缺口可由其他场景补足，不为凑数量放宽质量。交互、skills/MCP、材料和验证方式用自然语言表达，作者遵循明确要求并自行决定其余设计；表格不会隐式变成硬类型检查。

反馈会话另写 references.json：`{"status":"ready","reason":"已提取输入中的原题"}` 或 `{"status":"not_applicable","reason":"只有业务需求，没有评测原题"}`。
ready 必须有可检查的 task_texts/；不适用时不得残留原题文本。已知有原题但获取或提取失败应失败退出，不能用不适用掩盖失败。宿主无法证明 agent 对来源范围的判断完备，因此保留原因供复核。

检查通过后，宿主保存 feedback.md、适用时的 benchmark_texts/ 和 inputs.json；逐次请求、references.json、提取文本及日志保存在 feedback.runs/。inputs.json 记录原始 prompt、执行目录、查重适用原因和原题库摘要。
data 复用已有输入；若再次提供不同 prompt 或原题库变化则报错。生成开始后不能在同一目录重新发布反馈；新意图使用新的 --out，续跑使用 --resume。已有手写反馈可作为 --prompt 的路径输入，使用新目录准备，data 不会直接覆盖没有 inputs.json 的笔记。

没有原题库时仅省略外部原题相似度比对，配置标签和私有答案检查仍执行，summary.json 明确报告 references。运行中原题库被改变时，导出保留按初始索引验证的结果，并标记 reference_corpus_changed，下一次恢复会拒绝变化的索引。原始输入和原题库不挂载给作者或 solver，作者读取场景分析；solver 隔离 tests、参考解和模拟用户目标。这些检查不证明语义独立，应另做泛化评测。inputs.json 不会对所有外部路径或链接的原始内容做快照；更换输入数据版本时应使用新输出目录。
