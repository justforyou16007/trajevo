# 容器与环境保存

宿主运行 TrajEvo、分析用的原生 Paseo/Claude Code 或 Codex，以及固定版本 Harbor。
一次生产有一个记录网关容器，以及每业务场景一个持久作者 Paseo 容器；没有分析容器。
每个 Harbor 试次按需创建 solver 环境、原生 Compose 声明的服务，以及独立 verifier 环境；数量取决于任务和并发。
Paseo 只管理创作会话，Harbor 管理做题与验证生命周期。作者容器不挂载 Docker socket，也不共享 solver 环境。

基础镜像预装 Claude Code、Codex、acpx、RewardKit 与基本工具；CLI 版本与原生 Harbor 安装参数一致时复用已有安装。
新增依赖写入任务 Dockerfile，利用 Docker 缓存复用。作者技能与工具随包安装；宿主优先复用 PATH 中已有的 Paseo 及配套依赖，setup 仅在缺少完整安装时安装用户缓存中的 Paseo/SDK，并构建固定服务镜像。
支持 npm 的嵌套、提升依赖和符号链接布局。SDK 与网页资源从同一个 CLI 安装解析；自动登录页面保存在用户缓存，不要求全局安装目录可写。
宿主分析的独立 home 位于 private/homes/analysis/，不会使用个人 Paseo 会话或模型登录配置。网页仍可自动连接该分析会话。

分析直接读取宿主路径；相对用户路径按启动目录解析。业务素材按场景明确选取，保存到 work/analysis/materials/，再交接到 work/<scene>/materials/。
作者还收到 feedback.md；参考原题、答案、查重库和分析 home 不共享给作者。恢复时保留作者已有修改，不覆盖工作区。
任务必须把实际依赖的业务文件纳入 environment/ 等提交内容，才能由 Harbor 在独立环境中重建；不能依赖作者容器的临时文件。

任务使用原生 Harbor task.toml、instruction.md、environment/、solution/、tests/。
Harbor 0.25 的 ACP 安装阶段仍会调用 npm；基础镜像预装对应版本及依赖缓存，并为非 root 用户准备可写前缀。
升级基础镜像后，如需重建同一任务的 Harbor 镜像，可设置 `harbor.environment.force_build: true`；普通生产建议复用默认缓存。
公开材料放入 solver 镜像；tests 和答案只在 oracle/独立验证阶段使用。
MCP 用原生 environment.mcp_servers 声明。公开工具可 stdio；私有状态用 Compose 旁路服务，通过容器网络访问。
模拟用户通过原生 user_agent/ACP；默认用户循环在宿主侧，私有 persona 不传到目标 CLI 启动参数。

提交时保存完整环境源码、构建文件、初始数据和引用文件。声明 verifier.collect 从服务导出状态，再通过 artifacts 交给独立验证器并保存在原生 trial 中。
没有显式导出的文件不会自动成为存档。镜像 tag 和实际 image id 保存在 run.json；长期复现应使用自有 registry 的不可变 digest。
后续扩展可从 export/tasks/ 或 tasks/ 复制任务源码，保留初始材料并修改业务情境。

程序检查和 RewardKit rubric 均在 tests/test.sh 中运行。Judge 的模型与代理凭据由验证阶段注入。
建议单列二进制 task_completed_correctly 和诊断性 partial_credit；不能让可获得少量部分分的 nop 被视为成功。
服务故障、judge API 故障、artifact 采集失败属于未评分，不代表 solver 能力为零。
