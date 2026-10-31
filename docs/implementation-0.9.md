# TrajEvo 0.9：公共镜像与场景反馈

## 当前流程

`单次 feedback 探索 → 按业务场景出题 → create-task / rewardkit → check → calibrate → 修改 → export`

feedback skill 在一个会话中直接输出 feedback.md。标题用 `### 场景 N：具体业务场景`，
正文允许测评名称、来源链接、案例细节和自由讨论。没有独立提取模型、反馈脱敏步骤或必填能力维度表。
可选的交付提示可以明确单轮/多轮、是否提供 skills/MCP；不填或表述含糊时由作者选择。
没有 student 实测结果时，skill 要求区分设计假设与真实失败。

参考方法与设计理由见 [场景反馈说明](scenario-feedback.md)。Python 负责场景拆分与调度、任务快照、
污染检查、隔离执行、校准和轨迹导出；任务设计和修订主要由 skills 驱动。

## 输出与配置

- 反馈输出：`--out` 指定的 feedback.md；逐次日志、耗时和 CLI 费用估算在 `<feedback-stem>.runs/<unique-run>/`。
- 出题角色：`agents.roles.author`；模型配置：`harness.author_model` / `harness.author_settings`。
- 场景预算：`hub.scenarios_in_parallel`、`scenario_timeout_s`、`tasks_per_scenario`、`max_tasks_per_scenario`。
- 子集选择：`trajevo data --scenarios 1,3`；环境参数：`--scenario`，环境变量：`TRAJEVO_ENV_SCENARIO`。
- 服务路由：`/s/<scenario>/…`；运行记录：`runs/iter-NNN/scenarios/sNN/`；导出：`runs/iter-NNN/export/`。

旧 direction 配置、标题、角色和路由没有兼容别名。历史运行目录保留原样，不用新版代码续跑。

## 公共运行镜像

`skills/exec-docker/images/runtime.Dockerfile` 从 Ubuntu 24.04 和 Node.js 22.16.0 构建，
通过固定版本 npm 包安装 Claude Code 2.1.201 与 Codex CLI 0.164.0，同时安装 Python、Git、
编译工具和 Reward Kit 0.2.0，并禁用 Claude 自动更新。不再依赖 SkillsBench 镜像。

```bash
python skills/exec-docker/scripts/run_docker.py images --config configs/exec.example.yaml
```

该命令显式准备公共镜像及薄层作者镜像。任务运行不会隐式安装公共工具。默认只接受
`FROM trajevo-runtime:24.04`，扩展基础镜像需由宿主在 docker.bases 中声明。普通 Ubuntu/Python
基础镜像和外部 COPY --from / RUN --mount from= 镜像会被拒绝；允许已声明的本地构建阶段。
使用默认 Dockerfile 语法，不支持自定义 frontend、ONBUILD 和 heredoc。

本次验证环境是 Windows + Docker Desktop，builder 使用 docker driver，复用本地缓存镜像。
公共 CLI 版本固定，但 apt/npm 传递依赖未完全锁定，不能声称跨机器逐字节可复现。
Codex CLI 已预装，原生 Codex harness 的输出解析、会话与轨迹适配仍未完成；当前适配器使用 Claude Code。

## 最终任务防泄漏

反馈本身无需原题索引，也不受原题相似度门控；进入出题流程前必须提供非空 benchmark_texts_dir。
宿主检查 instruction.md、task.toml、environment/、tests/、solution/ 和 user_sim.md 中的原题重合与标签。
除了整题 8-gram containment 阈值，还检查连续长片段复制，防止只摘录大题的一小部分逃过整题阈值。
环境文件哈希与私有内容复制检查继续保留。

测试、参考解和模拟用户目标不交给做题模型；MCP 服务文件单独隔离；不可变快照进入校准。
同一 verifier 用于 oracle、nop、solver 并原样导出。部分得分与严格 passed 分开，nop 仅作诊断。
参考解必须通过；solver 的严格通过率须落入配置区间。没有预设 student 准确率保证。

这些措施检查词面污染、答案复制与执行隔离，无法识别所有同义改写、结构同构或隐性过拟合。
反馈中的来源会影响作者，需要用留出的独立场景测评验证泛化效果。

## 验证记录

最新单步试跑输出及逐次记录位于 `.scratch/scenario-feedback/`；审核与回归结果汇总见
`.scratch/validation-scenarios.json`。费用字段为 CLI 估算，不等于服务商账单。

单步真实模型最终生成 5 个业务场景，用时 539.59 秒，CLI 费用估算 $0.831406。此前两次分别在
600.17 / 600.12 秒超时，未取得费用估算，不能按零成本处理。成功试跑使用临时模型传输代理显式
请求关闭 thinking、限制单次输出；这只用于本次诊断，不是产品新增阶段，也不能据此保证其他配置的耗时。

完整回归分次覆盖 144 项：首次 138 项通过，6 项 Docker 测试因新镜像未准备完成而失败，准备后
6 项全部通过。审核修正后又运行 41 项定向测试，全部通过；git diff --check 通过。
整理 Git 版本时再次完整运行回归：144 项全部通过，耗时 410.39 秒；暂存区差异检查通过。
当前完整出题/校准/导出由假模型集成与真实 Docker/verifier 回归覆盖；本次真实模型试跑覆盖 feedback。

Claude Code 首审返回 NOT ACCEPTED。已修复漏写标题标记会静默忽略场景和采集 skip 响应缺少 ok；
确认 run_agent 在 cwd 验证输出后才复制到宿主；task.toml 禁止 benchmark 标签是用户明确要求，
出处保留在任务目录之外的反馈/日志中，并在作者提示中补充说明。表格正文继续允许自由表达。
复审 300 秒超时；最后一次精简复审遇到接口 502 并在 180 秒超时，没有取得 Claude 的通过结论。
首审原文和逐项处理说明均保存在上述验收记录。

`.scratch/feedback-v2/` 为已经撤销的两步反馈原型；`.scratch/live/` 和 [0.8 报告](implementation-0.8.md)
为历史完整实跑，均保留原样。它们不代表当前版本重新生成的训练题。
