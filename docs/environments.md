# 容器与环境

宿主运行 TrajEvo、总控（Paseo 上的 Claude Code）、出题会话（Claude Code 或 Codex 的 CLI 进程），以及固定版本的 Harbor。一个运行的容器：

- **网关**：记录每次模型调用，按角色发放令牌；会话环境里只有网关令牌，上游 key 只在网关里。
- **测评容器**（自建线，每个运行一个）：运行时镜像 `trajevo-runtime:24.04` 起一个常驻容器，挂载只读的 `resources/harness/`。所有试次和验证都在里面，各用独立的 uid 和目录；同时运行的数量由 `trajevo load --trials` 控制。
- **Harbor 试次**（Harbor 线）：每个任务按需创建 solver 环境、原生 Compose 声明的服务和独立 verifier 环境，数量取决于任务和 `--harbor`。

## 自建线的环境

环境是方向的 `work/<direction>/environment/`，只有 build 派单写，同一时刻只有一个，扩展时保持已有工具可用。每次提交冻结当时的版本（`evidence/environments/<digest>/`），每道题锁定在它跑过的版本上。派生题（`derive`）和抢救题（`salvage`）始终跑在父题或原未完成修订对应的冻结环境上；派单工作区里的 `environment/` 只是供阅读和试验的副本，改它不影响测评。导出按 digest 去重。

- 在运行时镜像里运行：Python 3 和标准库，没有 Dockerfile。状态放在工作目录下的 `state/`；多个试次各用一份副本。
- `environment.json` 声明工具服务（`side: agent` 或 `side: user`）、`seed`、`export` 和支持的 `modes`。
- `seed` 收到 `TRAJEVO_TASK`（含任务的 `seed/`），`export` 收到 `TRAJEVO_OUT`，导出验证器要读的 JSON；runner 在 `seed` 之后自动导出基线快照到 `out/.initial/`，供验证器经 `trajevo_verify` 的 `initial()` / `unchanged()` / `unchanged_except()` 直接断言未改动记录。
- `system.md` 是共享的系统提示，题目可以有自己的；`provided/` 在验证器的导入路径上；`selftest/` 供 `trajevo check --environment` 使用。
- 环境的进程拿不到模型 key：runner 只把去掉 `*_KEY`、`*_TOKEN`、`*_BASE_URL` 的环境变量交给它们。

出题会话用 `trajevo check` 在同一个测评容器里试跑，所以在 Windows 上写、在 Linux 上测的差异提前暴露。

## Harbor 线的基础镜像

方向的 `work/<direction>/base/` 是一个 `FROM trajevo-runtime:24.04` 的 Dockerfile 加上它要复制的真实材料，由 build 派单编写，`trajevo base build` 把它冻结到 `evidence/bases/<digest>/` 并构建成 `trajevo-base-<run-id>-<direction>:<digest>`。本运行的基础镜像自动算作已批准的镜像；题目的 Dockerfile 以它开头，再加本题自己的文件。派生题保留 `FROM` 行。镜像缺失时，提交前会从冻结的上下文重新构建；导出带上 `bases/`。

## Harbor 线的任务

任务使用原生 `task.toml`、`instruction.md`、`environment/`、`solution/`、`tests/`，只能基于 `harbor.approved_images` 里的镜像构建。公开材料放进 solver 镜像；测试和答案只在验证阶段使用。MCP 用原生 `environment.mcp_servers` 声明，私有状态用 Compose 旁路服务。运行后的状态必须用 `[[verifier.collect]]` 和 `artifacts` 交给独立验证器；容器本身不是存档。

程序检查和 RewardKit rubric 都可用。验证器写二进制的 `task_completed_correctly` 和诊断性的 `partial_credit`；服务、judge、产物采集的故障属于未评分，不算 solver 能力为零。
