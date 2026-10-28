---
name: env-adapt
description: 在新环境（新机器、换模型、换代理、升级 claude-code 后）实测 trajevo 运行所需的环境事实，写入本地 config 的 environment 段。trajevo 在 environment 缺失或不完整时会直接报错并提示先运行本 skill。
---

# env-adapt：环境适配

trajevo 的代码只认 config，不内置任何环境事实。这个 skill 在目标环境里**实测**这些事实，写入本地 config 的 `environment` 段，并留一份适配记录；人只需要确认结论。下文 `scripts/…` 指本 skill 目录下的脚本。

## 产出

1. 本地 config（YAML，保持 ASCII）的 `environment` 段：

   ```yaml
   environment:
     claude_config_dir_env: CLAUDE_CONFIG_DIR           # 第 2 项确认
     home_env_vars: [HOME, USERPROFILE, APPDATA, LOCALAPPDATA]   # 第 2 项确认需要重定向的全部变量
     compaction_env: {CLAUDE_CODE_AUTO_COMPACT_WINDOW: "{compact_at_tokens}"}  # 第 4 项；可用 {context_window} {compact_at_tokens} {model}
     compaction_markers: ["<压缩请求里的原文片段>"]       # 第 3 项（trace/export 需要）
     unparsed_tool_call_patterns: ["^\\s*<tool_call>"]   # 第 11 项：student 模型"没被解析的工具调用"原文特征
     notes: "<日期、claude-code 版本、各项结论摘要>"
   ```
2. 适配记录 `env-adapt-<日期>.md`：每一项的命令、日志摘录、结论。

## 准备

- 先填一个初始 `environment`（上面的前三项用默认猜测，`compaction_markers` 留空），这样 `trajevo spawn` 就能运行，后面逐项用实测修正。
- `sandbox_root` 放在任何 git 仓库和任何含 `CLAUDE.md` / `.claude/CLAUDE.md` 的目录之外（Windows 上默认的 `%TEMP%` 在用户目录下，有 `~/.claude/CLAUDE.md` 时会被拒绝，要改到别的盘或目录）；`trajevo check config` 会检查。
- 生成侧用同一份 config 结构，但只需要 `environment`、`endpoints`、`harnesses`、`gateway`、`sandbox_root`、`cli_templates`（`run_root`、`pool_path`、`rollout.sim_endpoint` 不写）：不要把 `external_eval.task_texts_dir`、`skills.library_root`、`rollout.sim_system_file` 指向的内容带过去，自检用 `trajevo check config --side generation`。
- 管理口令只放在操作者环境：`export TRAJEVO_GATEWAY_TOKEN=<随机串>`，然后 `trajevo gateway --config <cfg>`。

## 逐项探测（全部用真实的 `trajevo spawn`，不另起探测模式）

1. **链路**：准备一个小任务目录（`instruction.md` + `workspace/`），`trajevo spawn rollout --harness student --task <任务> --out <目录>`。用 `python scripts/inspect_log.py <目录>/gateway.jsonl` 确认每次调用都有完整请求和拼合后的响应（`protocol` 为 `anthropic`，`tool_use` 块完整）。gateway 只转发 `gateway.allowed_paths` 里的模型协议路径，其余记为 `protocol: blocked`（`trajevo trace` 的 `calls.n_blocked`）：若 harness 正常工作也会被拦（例如它要 GET 某个路径），把该路径加进 `allowed_paths` 并记入 `notes`；绝不要放行代理的管理或 key 路由。会话启动时的 `HEAD api/hello` 探测由 gateway 本地回 200，记为 `protocol: probe`，属于正常现象。日志里 `requested_model` 字段表示 harness 请求了别的模型名（小模型 / 子 agent 别名），gateway 已把它改成该会话的模型。
2. **配置目录与 HOME 隔离**：在 inspect 输出和请求体里检查 system prompt 与 tools——不得出现操作者的 CLAUDE.md、memory、用户级 skills、MCP 工具。若出现，说明 `claude_config_dir_env` 或 `home_env_vars` 不全（Windows 通常还要 `APPDATA`、`LOCALAPPDATA`）。
3. **压缩标记词**：把 harness 的 `compact_at_tokens` 临时调小（如 4000），跑一个长任务强制自动压缩。在 inspect 输出里找"历史被替换成摘要"前的那次请求，摘录压缩提示的原文片段（不要用单个常见词）写入 `compaction_markers`；再用 `trajevo trace` 确认切出 `compacted=True` 的主段和 `continuation` 段。
4. **窗口机制**：spawn 会把 `compaction_env` 同时写进进程环境和 settings.json。确认压缩在预期位置发生（inspect 会打印每次的 prompt token 数）；若变量名不同，改 `compaction_env`，结论记入 `notes`。
5. **session 续跑**：`trajevo spawn open` → `turn` → 带用户消息再 `turn --prompt-file`（内部 `--resume`）→ `close`。确认第二轮重发了完整历史、日志落在同一个 key 下、`trajevo trace` 只有一条主链。
6. **物理隔离核对**：在生成侧运行 `python scripts/check_generation_side.py <生成侧工作根> --secret-env <真实密钥变量名> --local-run-root <本地 run_root>`（本地 run_root 可经只读挂载提供），确认找不到本地专属文件、重命名的副本和真实密钥。
7. **机器级策略文件**：claude-code 会读取 `managed_policy_paths`（Windows `C:\Program Files\ClaudeCode\`、Linux `/etc/claude-code/`、macOS `/Library/Application Support/ClaudeCode/` 下的 `managed-settings.json` / `managed-mcp.json` / `CLAUDE.md`），它们优先于 `--settings`、对所有会话生效。`trajevo check config` 发现它们会报错；企业环境里若不能删除，就把会话放到没有这些文件的机器/容器里。
8. **网络出口**：rollout、validate、grade 应当无网。真正的保证是生成侧只能连到 gateway（防火墙 / 容器网络）；实测：在生成侧会话里让学生 `curl` 一个外部地址、用 WebFetch 取一个页面，都应当失败。**不要依赖 settings 里的 `permissions.deny`**：在 `bypassPermissions` 模式下它不生效（claude-code 2.1.258 实测 WebFetch 照常执行）。记录实际采用的方式。
9. **账户隔离（强烈建议）**：同一系统用户下，agent 可以读同用户进程的环境（Linux `/proc/<pid>/environ`）并改写自己的日志。生成侧会话应以独立的低权限用户或容器运行，gateway 与 spawn 的父进程以另一个用户运行；本地 judge 会执行学生写的文件，也应放在受限用户/容器里。spawn 不会替你切换用户：最简单的做法是让整个生成侧（gateway + spawn + 会话）跑在一个专用容器里，每道题的尝试之间不共享容器状态。另外，学生用 `setsid` / 守护进程方式启动的进程在 POSIX 上不会随超时被杀掉，容器（或 cgroup）才能保证收干净。记录实际采用的方式。
10. **teacher 冒烟**：`trajevo spawn teacher --role designer ... --check rubric:rubric_1.json` 跑一次，产出通过校验。
11. **已知边界复核**：在真实任务日志里统计"响应 content 为空但 usage 有输出 token"的次数。trace 记为 `empty_final_response`（不算 infra）；若高发，回头查代理版本或该路由的思考开关。同时找服务端没解析成 `tool_calls`、以原文留在 content 里的工具调用，把它们开头的特征写进 `unparsed_tool_call_patterns`（正则，换 student 模型族时必须重做）。

## 完成标准

本地 `trajevo check config --config <cfg>`、生成侧 `trajevo check config --side generation --config <cfg>` 都返回 `ok: true`（生成侧只需要 harness 所用 endpoint 的凭据，gateway 用 `trajevo gateway --side generation` 启动），适配记录写完并经人确认。
