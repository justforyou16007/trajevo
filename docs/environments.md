# 容器与环境

宿主运行 TrajEvo、总控（Paseo 上的 Claude Code）、出题会话（Claude Code 或 Codex 的 CLI 进程），以及固定版本的 Harbor。一个运行的容器：

- **网关**：记录每次模型调用，按角色发放令牌；会话环境里只有网关令牌，上游 key 只在网关里。
- **测评容器**（自建线，每个运行一个）：运行时镜像 `trajevo-runtime:24.04` 起一个常驻容器，挂载只读的 `resources/harness/`。所有试次和验证都在里面，各用独立的 uid 和目录；同时运行的数量由 `trajevo load --trials` 控制。
- **Harbor 试次**（Harbor 线）：每个任务按需创建 solver 环境、原生 Compose 声明的服务和独立 verifier 环境，数量取决于任务和 `--harbor`。

## 自建线的环境

环境是方向的 `work/<direction>/environment/`，只有 build 派单写，同一时刻只有一个，扩展时保持已有工具可用。每次提交冻结当时的版本（`evidence/environments/<digest>/`），每道题锁定在它跑过的版本上。派生题始终跑在父题的冻结环境上；派单工作区里的 `environment/` 只是供阅读和试验的副本，改它不影响测评。导出按 digest 去重。

- 在运行时镜像里运行：Python 3 和标准库，没有 Dockerfile。状态放在工作目录下的 `state/`；多个试次各用一份副本。
- `environment.json` 声明工具服务（`side: agent` 或 `side: user`）、`seed`、`export` 和支持的 `modes`。
- `seed` 收到 `TRAJEVO_TASK`（含任务的 `seed/`），`export` 收到 `TRAJEVO_OUT`，导出验证器要读的 JSON。
- `system.md` 是共享的系统提示，题目可以有自己的；`provided/` 在验证器的导入路径上；`selftest/` 供 `trajevo check --environment` 使用。
- 环境的进程拿不到模型 key：runner 只把去掉 `*_KEY`、`*_TOKEN`、`*_BASE_URL` 的环境变量交给它们。

出题会话用 `trajevo check` 在同一个测评容器里试跑，所以在 Windows 上写、在 Linux 上测的差异提前暴露。

## Harbor 线的基础镜像

方向的 `work/<direction>/base/` 是一个 `FROM trajevo-runtime:24.04` 的 Dockerfile 加上它要复制的真实材料，由 build 派单编写，`trajevo base build` 把它冻结到 `evidence/bases/<digest>/` 并构建成 `trajevo-base-<run-id>-<direction>:<digest>`。本运行的基础镜像自动算作已批准的镜像；题目的 Dockerfile 以它开头，再加本题自己的文件。派生题保留 `FROM` 行。镜像缺失时，提交前会从冻结的上下文重新构建；导出带上 `bases/`。

## Harbor 线的任务

任务使用原生 `task.toml`、`instruction.md`、`environment/`、`solution/`、`tests/`，只能基于 `harbor.approved_images` 里的镜像构建。公开材料放进 solver 镜像；测试和答案只在验证阶段使用。MCP 用原生 `environment.mcp_servers` 声明，私有状态用 Compose 旁路服务。运行后的状态必须用 `[[verifier.collect]]` 和 `artifacts` 交给独立验证器；容器本身不是存档。

程序检查和 RewardKit rubric 都可用。验证器写二进制的 `task_completed_correctly` 和诊断性的 `partial_credit`；服务、judge、产物采集的故障属于未评分，不算 solver 能力为零。

## 加速器：设备中间件

需要加速器（昇腾 NPU、GPU）的任务不把设备透传进任务容器，而是向设备中间件租借。中间件是 `trajevo gpud`，一个常驻服务，它独占机器上的设备并按租约发放；客户端只做三件事：申请、使用、释放。

这样做的原因有三个。一是**任务容器始终不碰设备**，Harbor 任务的隔离规则（不得声明 `devices`、不得挂宿主路径）一条都不用放宽。二是**设备在哪与任务无关**：设备在本机还是在另一台机器、是哪家的加速器，只有中间件知道，换机器只改配置。三是 solver 和验证器各租各的：**验证器拿到的是重置过的环境**，solver 在自己租约里装的东西影响不到判分。

- 一个租约持有**一个设备**，直到持有者释放或停止调用。池子是机器的大小，不是需求的大小：没有空闲设备时客户端排队（`gpud.acquire_timeout_s`）。
- 持有者不再调用（容器被杀、作业被取消）的租约会被回收（`gpud.lease_ttl_s`，每次调用都把期限推后）。回收即销毁环境，所以下一个持有者拿到的是干净的。
- 两种租约环境，一个设备种类只用其中一种：**容器**（`devices` 加 `image`，中间件在自己这台机器上起容器并把设备接上；重置就是重建，所以干净是构造出来的）和 **ssh**（`hosts`，每一项是一台机器上的一个设备；租约是那台机器上的一个目录，按目录和登录账号隔离，不是按容器）。一台机器有几张卡就列几项，各写自己的 `device`，所以不管哪种后端，池子里的一个位置总是一个设备。
- ssh 用私钥（PEM）登录，不会向人要任何输入：`BatchMode` 固定开着（口令提示会把作业挂到超时）。**`hosts` 里每一项各有自己的 user、地址和私钥**，互不借用。ssh 自己的提示和被执行命令共用同一条错误流，而客户端要靠这条流判断构建成没成，所以默认 `LogLevel=ERROR` 让它闭嘴（在 `options` 里显式写 `LogLevel` 可以覆盖，ssh 取第一个给出的值）。中间件启动时就检查私钥存在且别人读不到，而不是等第一个作业来要设备时才发现。
- **工具链位置是探出来的，不是写死的**：设备种类可以声明一个探测脚本（`probe`），租约刚建好时在里面跑一遍，脚本打印的 `NAME=value` 行成为这个租约的环境。TrajEvo 自带 `ascend` 探测：它按几个常见位置找 CANN，找到后 source 它自己的 `set_env.sh`，再把工具链设置的变量（`ASCEND_HOME_PATH`、`LD_LIBRARY_PATH`、`PYTHONPATH`、`PATH` 等）报出来——于是任务编译前不用 source 任何东西。探不到工具链的机器在建租约时就被拒绝并把设备还回池子：那台机器上每次编译都会失败，不如一次说清楚。中间件本身不认识 CANN，它只是跑设备种类点名的脚本、原样转发脚本说的话。
- 环境变量的优先级，由弱到强：**探测到的**（关于这台机器的事实）→ **种类配置的 `env`**（运维的意图）→ **这一条命令带的**。
- ssh 租约的重置是**目录级**的：工作目录清空，但那台机器上装过的东西（比如 `pip install` 进去的包）留着。需要更强的隔离就用容器租约。
- 设备种类（`gpud.kinds`）全是配置：哪些设备、用哪个变量把进程钉在设备上（`ASCEND_RT_VISIBLE_DEVICES`、`CUDA_VISIBLE_DEVICES`……）、容器要接哪些设备节点和只读驱动目录。代码里没有任何厂商名字，换一种加速器加一段配置即可。
- 两种凭据，两种影响范围：**池令牌**用来申请租约，是运维部署的那一个；**每个租约另有自己的令牌**，租约上的操作都要它，所以从某个任务容器泄漏出去的令牌只能碰那个容器的租约，碰不到池子，也碰不到别的任务的设备。

客户端是 `resources/devices/gpuctl.py`：只用标准库，复制进基础镜像即可，靠 `GPUD_URL` 和 `GPUD_TOKEN` 找到中间件。

```bash
gpuctl acquire --kind ascend          # 拿一个设备
gpuctl put ./task /work               # 把工作送进去
gpuctl exec --cwd /work -- make -j8   # 在设备上执行；退出码就是命令自己的退出码
gpuctl get /work/out ./out            # 取回结果
gpuctl reset                          # 清空租约，保留设备
gpuctl release                        # 还回去
```

`gpuctl run <目录> -- <命令>` 把送入、执行、取回合成一步：代码在容器里改，编译和运行在设备上，结束时两边文件一致。**手上没有租约时它自己借一个、跑完立刻还**，所以设备只在有东西在上面跑的时候被占用——客户端不会在思考的时候攥着一张卡。几条命令要共用同一个工作区时才显式 `acquire`，那时 `run` 用手上这个。`--` 之后的全部是要在设备上跑的命令，之前的才是 gpuctl 自己的选项。`exec` 和 `run` 的标准输出只有命令自己的输出，搬运情况走标准错误——读这段输出的是判断构建成没成的人或脚本。
