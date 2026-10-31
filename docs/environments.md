# 环境保存与再次拓展

生成的环境内容会保留，Docker 容器不是唯一存储。

| 位置 | 保存内容 |
|---|---|
| `<run_root>/iter-NNN/scenarios/<scene>/work/tasks/<task>/` | 作者当前可修改的任务，包含环境、输入、工具、参考解和 verifier |
| `…/rounds/<task>/rN/snapshot/` | 该轮不可变提交；完整保存 environment、tests、solution 和可选用户说明 |
| `<run_root>/iter-NNN/export/tasks/<scene-task>/` | 接受任务的完整源文件快照，环境文件原样导出 |
| `…/rounds/<task>/rN/cal/attempts/<attempt>/out/workspace/` | 该次 solver 运行后的工作区 |
| `…/rounds/<task>/rN/cal/attempts/<attempt>/out/mcp_state/` | 该次运行后的 MCP 文件和状态（有 MCP 时） |
| `…/work/materials/` | 作者采集的材料与来源记录（有采集时） |

environment/ 包括 Dockerfile、可选 workspace/ 初始文件、skills/、mcp/ 服务源码和数据。
做题 handoff 会裁掉 tests/solution；它不同于用于再次开发的完整任务导出。作者工作区、快照和接受任务源文件不会在容器清理时删除。

## 如何继续

- 继续同一批未完成工作：使用相同 run_root 与 --iter，作者可继续已有工作区，宿主复用已完成的执行证据。
- 拓展已经接受的题目：将 export/tasks/ 中的源文件复制到新批次的作者任务目录，使用新的题名并调整 task.toml，再修改环境、数据、目标、参考解和检查。宿主会重新校准新提交。
- 当前没有自动导入种子任务的专用参数。复用源文件时保留原始导出，避免直接修改不可变快照；新批次可以在启动前准备好 tasks 目录。

任务初始环境与某次求解后的状态是两份不同内容。继续设计时明确采用哪份状态，不要把已有解答误放进新的公开输入。
MCP 源文件单独暂存，构建上下文排除 environment/mcp；服务状态应写入 MCP_DIR，其他临时路径的变更不会自动收集。

## 镜像的边界

公共镜像和任务镜像在 Docker daemon 中缓存，并不自动保存为镜像包或推送至仓库。
导出保留 Dockerfile 和源文件，但 apt/npm 等传递依赖没有完整锁定，不能保证重建逐字节一致。
跨机器或离线复用镜像需要自行使用镜像仓库或 Docker 的保存/加载机制。
