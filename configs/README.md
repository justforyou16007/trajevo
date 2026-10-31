# 配置入口

当前有两份配置，示例统一放在此目录：

| 文件 | 职责 |
|---|---|
| `default.yaml` | 主流程模板：模型、角色 skills、输入路径、出题预算、校准和导出；以及调用执行方的命令模板 |
| `exec.example.yaml` | 执行方模板：模型端点、Claude harness、模拟用户、Docker 基础镜像及容器资源 |

首次配置时，在本目录复制 `default.yaml` 为自己的主配置，例如 `experiment-a.yaml`；
复制 `exec.example.yaml` 为 `exec.yaml`。主配置中的四类执行命令默认都引用 `{config_dir}/exec.yaml`。
实际凭证通过配置中指定的环境变量提供，不写入 YAML。

主配置的输入与路径至少要明确：

- `feedback`：本次使用的反馈文件；单独执行 `trajevo feedback` 时，输出位置由 `--out` 决定。
- `benchmark_texts_dir`：宿主查重库，非空才能出题；必须位于 `run_root` 之外。
- `run_root`：出题结果的父目录；当前实际目录是其下的 `iter-NNN/`。
- `sandbox_root`：本地反馈/采集会话的临时目录，应在代码仓库和 run_root 之外。
- `results_dir`：可选的外部模型评测结果，供 feedback 分析；不是导出目录。

单独 `feedback` 和 `data` 缺少反馈时的自动反馈，都读取 results_dir；命令行 `--results` 优先。

相对路径以**各配置文件所在目录**为基准解析，不以运行命令的 cwd 为基准。
命令模板中的 `{config_dir}` 也指主配置所在目录。默认模板里的 `../skills`、`../prompts`
以配置留在仓库 `configs/` 中为前提；把配置移到其他位置时，需要相应调整这些路径。

当前可用的独立实验路径示例（修改主配置的相应字段，不是额外配置文件）：

```yaml
run_root: D:/trajevo-work/runs/expense-a
feedback: D:/trajevo-work/runs/expense-a/feedback.md
benchmark_texts_dir: D:/trajevo-work/benchmarks/task_texts
sandbox_root: D:/trajevo-work/cache/agents
results_dir: null
```

此时 `data --iter 1` 写到 `D:/trajevo-work/runs/expense-a/iter-001/`。
另一项独立实验使用不同的 run_root。复用相同 run_root 与编号会恢复已有状态。
执行方的 `scratch_root` 单独配置在 exec.yaml，例如 `D:/trajevo-work/cache/executor`；
部分辅助临时文件仍由操作系统临时目录决定，目前没有统一的 work_root 配置字段。

当前路径、已有实跑文件与后续目录设计见 [目录与运行语义](../docs/repository-layout.md)。
