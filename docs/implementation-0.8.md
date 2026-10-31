# TrajEvo 0.8 实现与验收

范围仅包含 tau2-bench 和 AutomationBench。SkillsBench 只作输入文件和格式参考；现有同名 Docker 基础镜像仍是运行依赖。

## 实现

每个方向由一个持续的 author 会话驱动，使用 Harbor create-task、rewardkit 和薄层 author-task 扩展完成出题、检查、校准和修改。上游 skills 的固定版本和许可证见 `skills/harbor-upstream.json` 及对应目录。素材收集可选，纯工具任务无需满足文件数量要求。

题目直接使用 Harbor 目录布局：`task.toml`、`instruction.md`、`environment/`、`solution/solve.sh`、`tests/test.sh`，多轮任务另有私有 `user_sim.md`。删除了旧的 generate/pipeline/judging 模块、scenario/variant/builder 流程、内部 task.json 和 rubric-only judge。旧配置、旧格式不再兼容。

Python 负责隔离执行、不可变快照、提交预算、重试和导出。参考解、空做基线与模型求解使用同一份 authored verifier，导出时保持原样。严格成功依据显式 passed 或原生 Reward Kit 成功维度，部分分数不代表通过；空做基线仅用于诊断。

未完成的提交保留已付费成功执行，只重试缺失部分；耗尽基础设施重试后可以在剩余提交预算内重新执行。参考解通过结构化进程结果区分脚本失败与运行器故障，重跑前清除旧输出。MCP 检查在状态锁外使用容器配额；运行失败保留 stderr，避免作者只能看到退出码。

方向容器只读挂载 reports，执行器、方向环境共用同一份严格校验的 exec 配置。MCP 在镜像之外单独布置，其状态必须写入 MCP 目录；最终只回收 workspace 与 MCP。真实试跑发现的 Windows 临时目录权限和共用配置 schema 问题均已修复并加入回归覆盖。

## 验收结果（2026-10-31）

平台：Windows + Docker Desktop。

- 最新完整回归：`115 passed in 428.15s`，真实 Docker 测试实际执行，无跳过。
- 覆盖真实 Reward Kit 程序式验收、Docker Hub 链路、两种模型协议的 judge 代理、外层 verifier 超时清理、缓存恢复、参考解旧输出隔离及方向容器启动。
- Reward Kit LLM 集成测试使用真实库和本地模拟上游；不把它宣称为真实外部 judge 服务验收。
- Claude Code CLI 已独立审核主实现及两次运行修复，结论 ACCEPTED。补审要求完整回归通过，该条件已满足。原始结果和汇总位于 `.scratch/claude-*.json`、`.scratch/claude-review.md`。

真实模型试跑使用现有连接配置，模型为 `deepseek-v4.1-flash-1017`，不是测试替身。feedback 生成后，方向容器根据 skills 生成并修正 AutomationBench 风格的跨应用损坏品索赔题；宿主完成检查、参考解、空做基线、两次模型求解、验收和导出。

| 项目 | 实际结果 |
|---|---|
| 合格题目 | 1 |
| 参考解 | score=1，passed=true |
| 空做基线 | score=0.2857，passed=false |
| 模型求解 | 2/2 严格通过，均 clean，无 issues |
| 实际求解模型请求 | 10 + 11 次，全部成功 |
| SFT / rollouts | 2 / 2，无丢弃 |
| 题目导出 | 14 个文件与 admitted snapshot 逐字节一致 |

结果位于 `.scratch/live/runs/iter-001/export/`，其中 summary.json、stats.json、sft.jsonl 和 tasks/ 可直接检查。feedback 与 direction 会话均使用真实模型；试跑中的题目修改由方向会话完成。

## 验收边界

本次是连通性试跑，临时使用 `[0.5, 1.0]` 的求解通过率区间；默认配置仍为 `[0.25, 0.75]`。因此这道题证明链路可运行，不证明已经满足生产难度分布。真实试跑覆盖 AutomationBench 单轮方向；tau2 多轮与用户模拟通过自动化测试覆盖，未声称完成真实 tau2 数据集评测。

导出采用 Harbor 布局与 TrajEvo 的 MCP/对话/验收输入适配层，不声称可直接独立执行 `harbor run`。原生 Linux 主机未实测。审查保留的非阻塞限制是：外层强制终止 author/solver 包装进程时，其容器 finally 清理可能无法执行；verifier 已有外层清理。本次成功试跑结束后无 TrajEvo 容器残留。
