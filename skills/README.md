# Skills 与执行组件

本目录同时包含给模型读取的 skills 和供宿主调用的执行组件。按职责查找：

| 类别 | 目录 | 使用位置 |
|---|---|---|
| 反馈与出题 | `feedback`、`author-task` | 分析业务场景、设计和修订任务 |
| Harbor 上游技能 | `create-task`、`rewardkit` | 原生任务布局和 verifier；固定来源见 `harbor-upstream.json` |
| 可选素材与工具 | `collect`、`fetch-github`、`fetch-hf`、`fetch-arxiv`、`mcp-template` | 出题确有需要时采集素材或设计 MCP 服务 |
| 查重库准备 | `task-texts` | 准备 benchmark 逐题文本；宿主使用索引 |
| 执行基础设施 | `exec-env`、`exec-docker`、`exec-local` | 启动作者环境、执行与隔离；不作为作者默认加载的设计技能 |

默认角色安装的 skills 在 `configs/default.yaml` 的 `agents.roles` 中声明：

- `feedback`：反馈分析、题面整理与可选来源获取。
- `author`：author-task、Harbor 两项技能及可选素材/MCP 工具。
- `collector`：独立采集入口的素材技能；采集不是出题的必经阶段。

`exec-local` 也是 Docker 后端共用的协议与网关代码来源，当前不能把它当作未使用文件删除。
执行配置示例集中在 `configs/exec.example.yaml`，不在各 skill 内分别维护副本。
此轮保留现有目录和导入路径；没有为每个业务场景新增 skill，也没有修改 vendored Harbor 指南。
