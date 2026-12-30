# 算子生成：配置与使用

这条分支让 solver 写昇腾 AscendC 算子，产出的是解题轨迹。和别的方向有三处不同，其余完全一样（同一个运行、同一套测评、同一份导出）：

- **采样前先做硬件架构筛选**。在给算子列表生成测试集和申请 NPU 沙箱之前，宿主机先从 `cannbot-skills/ops/npu-arch` 读取目标芯片（默认 `A2`，支持 `A2` / `A3` / `A5` 等）的硬件能力，调用 `judge` 模型逐题审查是否适配当前硬件架构、是否具备自定义 kernel 的加速价值，把不合适的题直接过滤掉并缓存到 `.trajevo/kernel_screen/<arch>/`。
- **题不是新编算子，测试集在出题准备阶段拆为「公开集 + 私有集」并预置通用 `kernel/` 骨架**。算子本身来自 benchmark，准备任务（`trajevo import`）时默认将全部 prepared 用例放进 solver 环境（`kernel.private_case_ratio` 保留公开/私有拆分设置，默认 `0.0` 即私有集比例为 0、全部用例公开），并**按 `model.py` 自动预初始化 `<op_name>/` 通用工程骨架**（`CMakeLists.txt`、`setup.py`、`utils/torch_kernel_helper.h`、`ops.h`、`register.cpp`、`op_host/`、`op_kernel/`、`model_new_ascendc.py`），让采样 Agent 直接聚焦在算子设计与 kernel 实现上，而不是去翻 CANN 源码或重写构建脚本；同时按 CANN Bench（arXiv:2607.20518）的方法扩展 1D～5D 非对齐尾块 shape（自动保留 `chunk(k)` 等整除轴约束）与 7 类极端值域作为完整评测集，固化到 `.trajevo/kernel_cases/<op>/` 随算子复用；独立判分器在 **公开集 + 私有集** 上全量验收。
- **环境由外部 provider 起**，起在有加速器的机器上，用 REST API 要、用 ssh 连。agent 就在里面干活，所以轨迹里记的是真实的编译与自测命令。
- **判分结合退化检测、CANN Bench 精度闸与可配置的 `torch.compile` 加速比闸**：退化检测沿用上游 `validate_ascendc_impl.py`；数值比对在 NPU 上跑参考实现与候选 kernel，按每个 case 独立隔离执行，采用 cann-bench 对齐判定（整体 `MERE < τ` 且 `MARE < 10τ`，失败后按正常域/小值域/相消域兜底；NaN 位置一致、单侧 Inf 饱和到 dtype 最大有限值，拒绝空张量白送分）；全部用例算对后，在所有正常有限值用例上对比 `torch.compile(Model)` 测速，几何平均加速比需大于配置项 `kernel.min_speedup`（默认 `1.2`，支持在 `local.yaml` 中随时调整比例或设为 `0` 关闭，不触发配置指纹冲突，且对已有任务包立即生效；若 `torch.compile` 自身在全部正常用例上都不可用，则按基础设施故障 `exit 2` 处理，不冤枉 solver）。
- **单主线直写 AscendC + 一轮全检合并脚本**：移除重型 TileLang 中间层分支（裁剪内置技能包中 500+ 个 TileLang / 废弃模板文件），在一级工作流内提供文档速查卡与常用算子快速直写模板，并提供一轮合并验证脚本 `bash eval/verify_local.sh <output_dir>`（默认增量编译，单轮完成 AST 检查 → 增量编译 → CANN Bench 严格精度验证），大幅压缩单算子迭代轮数。

流程中的位置见 [workflow.md](workflow.md) 第 5b 节。

## 1. 需要准备什么

| 角色 | 在哪 | 要有什么 |
| --- | --- | --- |
| trajevo | 任意一台能 ssh 到环境的机器 | Python 3.11+、`ssh`、子模块 `third_party/ProRL-Agent-Server` 与 `packages/ascendc-sandbox`；**不需要 Harbor**，也不需要本地 Docker 和卡 |
| 环境 provider | 你那边的服务 | 按镜像起/停/销毁环境的 REST API，并告知 ssh 地址 |
| 环境镜像 | provider 能起的镜像 | CANN 工具链、`torch_npu`、`python3`、`bash`、`tar`、`timeout`、能装 Claude Code 的 node |

**agent 跑在环境里面**，也就是那台有卡的机器上。所以它的 Bash 调用就是 `cmake`、`make`、`bash evaluate_ascendc.sh`——和真正写算子的人敲的一样。这是这条线最要紧的性质：如果 agent 得把工作送到别处去编译，轨迹里就会出现一个只存在于这套流水线里的工具，那份数据一文不值。

判分脚本随任务包走，所以镜像里不用预装它们。**Claude Code 每次都在初始化时装**（装成这次运行记录的那个版本，不是镜像里碰巧有的那个），**工作区（`~/workspace`）每次都清空**——准备而不是信任，才能让同一道题跑两次是同一回事。

## 2. 配置

`configs/local.yaml` 里三段。

### 环境 provider

```yaml
kernel:
  agent_timeout_s: 7200         # solver 一次尝试
  verifier_timeout_s: 7200      # 重新编译交付的 kernel 并测量
  skills_dir: null              # 可选：指向本机 cannbot-skills 仓以覆盖内置技能包
  target_arch: A2               # 目标 NPU 架构（默认 A2，支持 A2/A3/A5 或具体芯片名如 Ascend910B3）
  dag_dedup_enabled: true       # 先在本地按参考 PyTorch 计算图 (DAG) 相似度快速去重，再送 LLM 筛选
  dag_similarity_threshold: 0.85 # DAG 相似度阈值（≥ 该值视为重复算子跳过，0 表示关闭）
  screen_enabled: true          # 采样前用 judge 模型结合 ops/npu-arch 筛选去重后的代表算子
  max_cases: 30                 # 每个算子的总测试用例上限（公开集 + 私有集合计）
  private_case_ratio: 0.0       # 私有集比例；默认 0.0 表示公开/私有拆分机制保留但全部用例放入公开集
  min_speedup: 1.2              # 判分器加速比门禁（相对 torch.compile 的几何平均加速比，0 表示关闭）
  bench_warmup: 30              # 测速预热轮数（与 vime-ascendc 单次分组 msprof 保持一致）
  bench_iters: 5                # 正式采集迭代轮数（每轮成对 EVENT_RECORD 取中位数，输入轮换池放在计时外）
  sandbox:
    url: https://your-provider/api   # 透传给 ProRL-Agent-Server (polar.runtime) 的 REST API base_url
    token: <令牌>
    image: cann:8.5.2                # 环境从这个镜像起（也要加进 harbor.approved_images）
    workdir: /opt/workspace/agent_workdir
    key: ~/.ssh/env.pem              # 连环境用的私钥（PEM）
    ssh_user: root
    ssh_options: ["-o", "StrictHostKeyChecking=accept-new"]
    ssh_keepalive_interval_s: 15     # ServerAliveInterval（秒）
    ssh_keepalive_count_max: 3       # ServerAliveCountMax
    ssh_retries: 5                   # SSH 瞬断 (rc=255) 重试次数
    ssh_retry_delay_s: 2             # 退避基数（秒）
    reverse_tunnel_enabled: true     # 开启 ssh -R 反向隧道，让容器通过 127.0.0.1:18100 访问宿主机进程版网关
    tunnel_remote_port: 18100
    gateway_url: "http://127.0.0.1:8200"  # 指向宿主机 gateway（与 harbor.gateway_port 一致）
    remote_session_dir: /home/ma-user/polar/session  # 非 root 容器需指定可写的 polar 会话根目录
    logs_dir: /home/ma-user/trajevo-logs             # 非 root 容器需指定可写的 artifacts/tests/verifier 根目录
    ready_timeout_s: 900             # 异步创建轮询超时（默认 900s，适配 5-10 分钟拉起）
    destroy_timeout_s: 600           # 异步停止/销毁轮询超时（默认 600s）
    poll_interval_s: 5               # 状态轮询间隔（秒）
    create_retries: 3                # 创建失败或超时后的自动销毁重建次数
    create_fields: {pool: ascend-910b}
    # 以下三段直接透传给 submodule `polar.runtime.RemoteSshRuntime`（可按需精细覆盖）
    rest_api: {}                     # 覆盖 create_path / status_path / ssh_info_path / stop_path / delete_path 等
    ssh: {}                          # 覆盖 polar SshRuntimeConfig 任意字段
    fast_init:                       # 可选：启用复用容器池模式（免每次 5-10 分钟重建）
      enabled: false
      pool_size: 4
      acquire_timeout_sec: 7200
      containers: []                 # 可填预创建容器列表 [{container_id, host, port, user, pem_path}]
    install:                         # 每个新环境都跑一遍
      - npm install -g @anthropic-ai/claude-code@2.1.153
```

- **零 Harbor 依赖，SFT 与 RL 共用独立包 `packages/ascendc-sandbox`**：采样、初始化、源码收集与独立验证器执行全部抽到独立子包 `packages/ascendc-sandbox`（基于 `third_party/ProRL-Agent-Server` 的 `polar.runtime`，支持 `remote_ssh` 和 `docker` 两种后端），TrajEvo 直接调用它替代了原有 Harbor CLI；RL 训练框架也可独立 `pip install -e packages/ascendc-sandbox` 直接复用同一套沙箱（用法见 [packages/ascendc-sandbox/README.md](../packages/ascendc-sandbox/README.md)）。
- **克隆/更新仓库后请拉取子模块**：`git submodule update --init --recursive`。
- **REST API 适配位置**：全部接口路径与字段解析集中在子模块的 `third_party/ProRL-Agent-Server/src/polar/runtime/rest_client.py`（也可通过 `kernel.sandbox.rest_api` 直接在配置里覆盖）。
- `install` 里的命令**每个环境都跑**。把 Claude Code 装在这里而不是烤进镜像，是因为这次运行记录的是哪个版本，就得是哪个版本。
- 没配 `url`（且未启用带预创建容器的 `fast_init`）时自动使用 `polar.runtime` 的本地 `docker` 后端。

### 宿主机无 Docker Gateway 与并发配置

```yaml
harbor:
  gateway_process: true         # 宿主机直接以 Python 进程运行录屏网关（零 Docker 依赖，走宿主机代理 trust_env）
  gateway_port: 8200            # 宿主机网关固定监听端口（与 sandbox.gateway_url 一致）
  approved_images: [trajevo-runtime:24.04, vime-a2-sandbox:1.0.0]   # 环境镜像也要在这里
  concurrency: 4                # 同时跑几道题
review:
  enabled: false                # 题是固定的，没有可审的
```

- **宿主机零 Docker**：设置 `harbor.gateway_process: true` 后，录屏网关以宿主机 `python -m trajevo.data.gateway` 后台进程运行（不依赖本机 Docker 守护进程），通过 `ssh -R` 反向隧道（自动保留 `/r/<run_id>/agent/solver` 路径前缀）接收远端 NPU 容器内的模型请求并落盘。完整脱敏配置模板见 [configs/local.example.yaml](../configs/local.example.yaml)。
- **为什么配置段仍叫 `harbor:`**：底层已经 100% 替换为 `ascendc-sandbox` + `ProRL-Agent-Server` (`polar.runtime`)，不再依赖 Harbor CLI；保留 `harbor:` 键名仅用于兼容既有配置与账本路径。
- **`harbor.concurrency` 是作业并发槽数**：`ascendc-sandbox` 在拉起独立验证容器前会**先释放采样容器**，因此单个作业峰值只占 **1 个容器**（`nop` 空操作检查更直接跳过采样容器，只起验证容器确认空交付得 0 分）。provider 能同时给 8 个环境，就可以设 `concurrency: 8`。

`trajevo status` 的 `harbor_queue` 和运行概况里能看到队列里有什么、各是哪种环境。

## 3. 跑起来

```bash
# 1. 建运行。原题必须声明为"没有"：题本身就是 benchmark，
#    把 benchmark 声明成原题会让每道题都因为"抄原题"被拒。
trajevo new ops-1 --prompt "AscendC 算子生成轨迹" --input /path/to/benchmark   # --input 只是记录来源
trajevo references ops-1 --none --reason "题目直接取自 benchmark，不另设原题"

# 2. 方向：source import 表示它不派出题会话
cat > plan.json <<'JSON'
{"target": 3, "directions": [
  {"id": "ops", "title": "AscendC 算子", "count": 3, "source": "import",
   "brief": "从 NPUKernelBench 取算子题，solver 写 AscendC kernel"}
]}
JSON
trajevo plan ops-1 plan.json

# 3. DAG 去重 + 架构筛选 + 取题并测评
trajevo import ops-1 ops \
  --from /path/to/benchmark/NPUKernelBench/level0 \
  --only 10_Relu,13_Elu,3_LogicalNot \
  --arch A2 \
  --dag-threshold 0.85 \
  --min-speedup 1.2
# 环境镜像默认取 kernel.sandbox.image，也可以 --image 覆盖
# 先只看去重和筛选清单不采样：加 --screen-only；跳过 LLM 筛选：--skip-screen；跳过 DAG 去重：--skip-dag-dedup
```

`import` 先在宿主机本地解析每个算子的 PyTorch 参考代码提取计算图（DAG），按图结构相似度（默认阈值 `0.85`）毫秒级去重（重复算子记在 `filtered` 里、`category="dag_duplicate"`，不发任何 LLM 请求）；再把去重后的代表算子交给筛选 Agent 按目标架构（默认 `A2`）过滤掉架构不支持或无加速价值的算子（结论缓存在 `.trajevo/kernel_screen/<arch>/`）；最后对保留的算子逐道打包、提交、等判分。不给 `--only` 就取整个目录，`--limit N` 取前 N 道。

### 怎么比对，由用例数据说了算

搬移类算子（Cast、Memcpy 之类）要逐位比对，计算类按容差比对。**这件事由用例文件自己声明**，在用例行里加一个顶层 `type` 字段：

```json
{"type": "non_compute", "inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [3]}]}
```

| `type` | 比对方法 |
| --- | --- |
| `compute`（不写时的默认） | CANN Bench 相对误差判定：`mean(e) < τ` 且 `max(e) < 10τ`（FP16 `2⁻¹⁰`、BF16 `2⁻⁷`、FP32 `2⁻¹³`），整数/布尔精确一致 |
| `non_compute` | 逐位完全一致（含浮点数的二进制位模式） |

一个算子的所有用例行要么都不写，要么写同一个值——比对方法是对整组用例选一次的，两个答案没有意义，从中挑一个就又变成猜了。写了不认识的值会在导入时报错，不会悄悄按默认处理。

**为什么不从算子名推断**：`AddRmsNormCast` 名字里有 Cast，但它是计算融合算子，浮点 RmsNorm 永远不可能逐位相等；`broadcast_tensors` 里的 "cast" 来自 broad**cast**，纯属巧合。

**为什么默认是容差**：两种错的代价不对等。把计算算子当成逐位比对，会拒掉每一个正确的 kernel；把搬移算子按容差比对，只是接受了一个本来就精确的结果。默认取不会误伤的那边。

benchmark 自带的 1009 个算子都没有声明 `type`，所以全部按容差比对。要改某个算子，在你自己那份种子目录的用例文件里加这个字段即可。

种子目录里一道题是并排的两个文件：`<id>_<Name>.py`（PyTorch 参考实现，`Model` 和 `get_input_groups()` 定义了这个算子要做什么）和 `<id>_<Name>.json`（要支持的 shape 和 dtype）。配不成对的文件、以及 benchmark 放在旁边的 `*_all_case.json`，都不算题。

### 用例文件怎么找到

验证器要求参考实现叫 `model.py`，所以打包时会改名——而 benchmark 的参考用三种方式找自己的用例文件：

- 写死 `<id>_<Name>.json`（约 700 个）——改名不影响。
- 从自己的文件名推导（约 160 个）——改名后它要找的是 `model.json`。所以同一个用例文件**按两个名字各放一份**，两种写法都能找到，而参考代码原样不动。
- 写死另一个名字，比如 `6_AngleV2.py` 读的是 `AngleV2.json`（10 条用例），不是旁边的 `6_AngleV2.json`（27 条）。这种**按它要的那个文件原样复制**——把我们的副本改名放过去，等于让它在它没要过的用例上被判分。

**有些题 benchmark 自己就是坏的**：参考写死要读一个目录里根本没有的文件（例如 `11_CircularPad.py` 要 `CircularPad.json`，而实际文件叫 `11_CircularPad.json`）。这种题在上游也跑不起来。`import` 在打包前就按参考源码里的文件名检出它们：整目录导入时跳过并在结果的 `skipped` 里列出；用 `--only` 点名它们则直接报错说明缺哪个文件。**不这样做的话，它们会被判成 0 分，读起来像是 solver 写不出 kernel。**

`CANN/level1` 的 76 道题里有 74 道是这种情况，`NPUKernelBench/level0` 的 20 道则全部可用。

通过的题照常导出（`export/sft.jsonl` 等），`trajevo web` 上照常可见。

## 4. 完整数据生成流程图（端到端复现参考）

整套流程拆为两张横向流程图：**图 1（端到端流水线与宿主机重试）** 展示从种子导入到 SFT 导出的跨机器流转，**图 2（沙箱 A 内部双层编排与 A/D 类修复回环）** 展示 Agent 采样内部的详细迭代路径；紧随其后的明细表列出每个节点的精确文件与命令，照图和表即可完整复现。

### 图 1：端到端数据生成流水线

```mermaid
flowchart LR
    subgraph S1["阶段一：宿主机去重、架构筛选与出题准备 (trajevo import)"]
        direction LR
        A1["1. 校验种子算子<br/>&lt;id&gt;_&lt;Op&gt;.py + .json"]
        A1D["1.2 本地 PyTorch DAG 去重<br/>kernel_dag (相似度 ≥0.85)"]
        A1S["1.5 架构筛选 Agent<br/>ops/npu-arch (默认 A2)"]
        A2["2. 拆分公开/私有集<br/>public(=prepared≤30，ratio=0) + private"]
        A3["3. 打包任务<br/>tasks/&lt;op&gt;/ (+ speedup.json)"]
        A1 -->|"Operator元信息"| A1D -->|"唯一代表"| A1S -->|"keep=true"| A2 -->|"suite_dir + manifest"| A3
        A1D -.->|"dag_duplicate"| R_FLT["跳过采样"]
        A1S -.->|"keep=false：记 filtered"| R_FLT
    end

    subgraph S2["阶段二：宿主机调度与防放水 (submit.py)"]
        direction LR
        B1["4. 快照 &amp; 防泄漏<br/>check_task()"]
        B2["5. Harbor 并发队列<br/>slots/harbor"]
        B3["6. 空操作门禁<br/>nop 试次"]
        B1 -->|"通过"| B2 -->|"启动 nop"| B3
    end

    subgraph S3["阶段三：远端 NPU 沙箱 A (单会话采样)"]
        direction LR
        C1["7. 初始化沙箱 A<br/>清工作区 + 装 CC + 挂 .cannbot/ 本地文档"]
        C2["8. 单主会话按需读文档开发<br/>(零子代理/零Hook，详见图 2)"]
        C3["9. 收集纯源码 &amp; 销毁 A<br/>model_new_ascendc.py + kernel/"]
        C1 -->|"工作区就绪"| C2 -->|"纯源码"| C3
    end

    subgraph S4["阶段四：远端 NPU 沙箱 B (独立判分)"]
        direction LR
        D1["10. 启动干净沙箱 B<br/>传 tests/ + 纯源码"]
        D2["11. 第一闸：AST 退化检测<br/>validate_ascendc_impl.py"]
        D3["12. 第二/三闸：重编译 + 精度 + 加速比<br/>measure.py (全量精度 + &gt;1.2x torch.compile)"]
        D4["13. 写 reward &amp; 销毁 B<br/>reward.json / exit 2"]
        D1 --> D2
        D2 -->|"exit 0"| D3 -->|"JSON 报告"| D4
        D2 -->|"非 0：直接 0 分"| D4
    end

    subgraph S5["阶段五：宿主机入库与导出"]
        direction LR
        E1["14. 重建主/子轨迹 &amp; 质检<br/>main + subagent → ledger"]
        E2["15. 导出 SFT 数据集<br/>sft.jsonl / trajectories.jsonl"]
        E1 -->|"accepted"| E2
    end

    A3 -->|"tasks/&lt;op&gt;/"| B1
    B3 -->|"nop=0 通过"| C1
    B3 -.->|"nop=1 放水：直接 reject"| R0["拒绝任务"]
    C3 -->|"artifacts 源码"| D1
    D4 -->|"reward=1 + 网关日志"| E1
    D4 -.->|"reward=0：记 rejected"| R1["不导出"]
    D4 -.->|"exit 2 基础设施故障：retrying() 重试"| B2
```

### 图 2：沙箱 A 内部单主会话分级读文档与修复回环

```mermaid
flowchart LR
    L0["极简 CLAUDE.md<br/>角色 + 入口路径 + 目标目录"]
    L1["Read 一级工作流文档<br/>.cannbot/docs/ascendc-dev-workflow/SKILL.md"]
    P0["Phase 0/1<br/>探测芯片 + 初始化 output_dir/kernel/"]

    subgraph P2["Phase 2：按需读二级分支文档与 .cannbot/skills/ 手册"]
        direction LR
        P2S["分支 A：简单算子<br/>Read simple-op-path.md → 直写 AscendC"]
        P2C["分支 B：复杂算子<br/>Read tilelang-path.md → TileLang + 泛化转译"]
        P2C -.->|"TileLang 失败重修 / 调优"| P2C
    end

    subgraph P3["Phase 3：三重本地验证与排障闭环 (无 Hook)"]
        direction LR
        P3G["编写 / 修改 kernel/ &amp; model_new_ascendc.py"]
        G1["1. AST 防退化<br/>eval/validate_ascendc_impl.py"]
        G2["2. 编译与初验<br/>.cannbot/skills/.../evaluate_ascendc.sh"]
        G3["3. CANN Bench 精度闸<br/>eval/evaluate_ascendc.sh"]
        P3G --> G1 -->|"通过"| G2 -->|"通过"| G3
        G1 -.->|"A 类退化 → 修复"| P3G
        G2 -.->|"A/D 类 → Read debug-and-perf-loop.md"| P3G
        G3 -.->|"D 类超标 → Read 精度排障手册"| P3G
    end

    P4["Phase 4<br/>msprof --quick → performance.json + 同步源码至根目录"]

    L0 --> L1 --> P0
    P0 -->|"Index/Gather/Scatter 等"| P2S --> P3G
    P0 -->|"Elementwise/Norm/MatMul 等"| P2C --> P3G
    G3 -->|"全部通过"| P4
    P4 -.->|"加速比不足 → Read ascendc-perf-optimize 优化并复验"| P3G
```

### 各阶段输入、动作与传输明细（复现清单）

| 阶段 / 节点 | 做了什么（核心模块 / 脚本） | 传给下一步什么 |
| --- | --- | --- |
| **1. 校验种子** | `kernel.operators()` 检查 `<id>_<Op>.py` 与 `.json` 成对存在、校验引用文件名不缺失、读取顶层 `type`（`compute` / `non_compute`） | `Operator` 元信息与种子文件路径 |
| **1.2 DAG 去重** | `kernel_dag.dedup_operators()` 本地 AST 提取 PyTorch 参考计算图，归一化等价写法并按图结构相似度（默认 `≥0.85`）毫秒级聚类去重，重复项不发 LLM 请求 | 唯一计算图代表算子 + `dag_duplicate` 清单 |
| **1.5 架构筛选** | `kernel_screen.screen_operators()` 从 `cannbot-skills/ops/npu-arch` 读取目标芯片（默认 `A2`）规格，结合 `model.py` 与用例摘要调用 `judge` 模型筛除不支持或无加速价值的算子，结果缓存至 `.trajevo/kernel_screen/<arch>/` | 保留算子列表 + `filtered` 过滤清单 |
| **2. 构造测试集** | `kernel_cases.py` 按 CANN Bench 2 的 7 类用途（`hotspot`/`shape`/`tail`/`dtype`/`attribute`/`boundary`/`throughput`）构造全量集（上限 30 条，保底大 shape 吞吐、7 类值域与非 512B 对齐尾块），再按 `kernel.private_case_ratio` 拆分公开/私有（默认 `0.0` 即全部公开），按 `seed_digest` 缓存至 `.trajevo/kernel_cases/<op>/` | `suite_dir`（含公开集与全量集）+ `manifest` |
| **3. 打包任务** | `kernel.package()` 生成 `task.toml`、`instruction.md`、`environment/`（`model.py` + 公开集 + `eval/{evaluate_ascendc.sh,verification_ascendc.py,msprof_perf_summary.py,validate_ascendc_impl.py}`）与 `tests/`（完整参考 + `prepared_cases.json` + `speedup.json` + 判分脚本） | 任务目录 `tasks/<op>/` |
| **4～6. 调度与门禁** | `submit.py` 快照任务并跑 `check_task()`（跳过参考解与同运行查重），启动宿主机进程版录屏网关（`gateway_process: true`），经 `slots/harbor` 排队；先跑 `nop` 空操作验证（跳过采样容器，直接用空产物起验证容器确认必得 0 分），再启动 `solver-001`；基础设施报错触发 `retrying()` 重试 | 宿主机网关地址 + `RuntimeConfig` + 任务包 |
| **7～9. 沙箱 A 采样** | `ascendc_sandbox.KernelSandbox` 调用 `polar.runtime.RemoteSshRuntime`（异步 REST 创建/销毁轮询、失败重建、SSH 断连恢复、脱离终端 `exec`、`ssh -R` 反向隧道保留网关路径前缀，可选 `fast_init` 复用池），清空 `workdir` 与可写 `logs_dir`、下发 `environment/` 与 `.cannbot/skills/`（不装入 `.claude/skills/`）；单主会话按需 `Read` 分级文档完成开发；收集 `model_new_ascendc.py`、`kernel/` 纯源码与 `performance.json` 至 `<logs_dir>/artifacts` 并拉回宿主机，**先释放沙箱 A** | 纯源码与 `performance.json`（拉回 `evaluations/<key>/solver-001/artifacts/` 并归档至 `evidence/submissions/<key>/artifacts/`）+ 网关模型调用日志 |
| **10～13. 沙箱 B 判分（5 闸）** | 另起干净 NPU 容器（或池中重置槽位），上传 `tests/` 与纯源码至 `<logs_dir>/{tests,artifacts}`；`verify.py` 依次过 5 闸：① 产物非空组装 → ② AST 防退化（含拦截 `torch_npu.*` 与张量比较/按位运算符） → ③ `measure.py` 从零重编译 → ④ `get_input_groups()` 与 `prepared_cases.json` 1:1 校验 + 全量正确性（严检 `torch.Tensor`/dtype + CANN Bench 2 精度表 + `+0.01` 第二组扰动输入防缓存） → ⑤ 单次分组 `msprof --task-time=on`（预热 30 轮 + 计时外输入克隆轮换池 + 5 轮中位数 + 防 API 篡改/零 NPU 任务拦截）对比 `torch.compile(Model)`，几何平均加速比 `> 1.2x`；销毁/归还沙箱 B | `<logs_dir>/verifier/reward.json`（`1`/`0`）+ `reward-details.json`（含加速比明细），同步写入 `evidence/submissions/<key>.json`；基础设施或 `torch.compile` 基线不可用则 `exit 2` 不写 reward |
| **14～15. 导出数据** | `trajectory.py` 从宿主机网关日志重建轨迹并质检入账；所有分级文档与技能手册均以工具调用返回形式出现（训练时自动 mask），实现文档版本与训练数据的彻底隔离 | `export/{sft,trajectories,rollouts}.jsonl` + `manifest.json` + `evidence/submissions/<key>/artifacts/` |

### 关键设计约束

1. **两个隔离环境，源码从零重编译**：沙箱 A（采样）与沙箱 B（判分）均由 provider 现起且独占 NPU；验证器只收纯源码并从头编译，杜绝 Agent 环境污染判分。
2. **公开/私有集分离**：拆分机制保留，由 `kernel.private_case_ratio` 控制私有集比例；默认 `0.0`，即全部 prepared 用例（上限 30 条）都写入公开用例文件 `environment/<op>.json`，`tests/task/prepared_cases.json` 仍放全量集用于最终判分；将比例设为大于 0 时才把相应比例用例留在隐藏私有集。
3. **极简 `CLAUDE.md` + 分级本地文档版本隔离（单主会话、零子代理、零 Hook）**：`CLAUDE.md` 只保留角色、一级文档路径和目标目录结构，不向 `.claude/skills/` 注册 20+ 技能描述，避免系统提示词膨胀与绑定技能版本；Agent 按需用工具读取 `.cannbot/docs/` 与 `.cannbot/skills/` 文档，工具返回在训练时被 mask，后续升级算子生成技能不影响已有轨迹。
4. **判分与基础设施故障严格分界**：

| 情况 | 结果 |
| --- | --- |
| 退化检测通过，全部有效公开+私有隐藏用例精度通过（≥1 个非空证据），且全部正常用例相对 `torch.compile` 几何平均加速比 `> 1.2x` | `task_completed_correctly: 1` |
| 退化检测不过 / 编译挂 / 任一 case 精度或运行挂 / 全是空张量 / 没交付产物 / 加速比 `≤ 1.2x` | `0` |
| 判分脚本不在、所有用例连参考实现都跑不通、`torch.compile` 基线在全部正常用例上不可用、环境起不来 | **不写 reward，exit 2**——记为未评分（宿主机 `retrying()` 自动重试） |

判分脚本缺失会让 `bash` 返回它自己的错误码，所以它在任何判定之前就被单独检出，避免把基础设施问题误记成"solver 写不出 kernel"。

### 这种题跳过什么

只跳过确实不适用的两道闸：

- **不跑参考解**——没人手里有一千个算子的正确 AscendC kernel，做出来正是运行的目的。
- **不和同运行的题查重**——一个 benchmark 的题天然彼此相似，那条"请求重复了另一道题"的检查会在第一道之后拒掉整个 benchmark。

**空操作必须仍然不过**（参考解不跑之后，它就是证明判分没白送分的那一条），**solver 必须仍然通过且轨迹干净**。

参考实现在任务包里放两份：solver 那份是题面，验证器那份在 `tests/` 下、solver 碰不到——一份它能改的参考等于让它自己定自己的分。

## 4b. 单发模式（默认，对齐 benchmark 判据）

`kernel.instruction_mode` 默认是 `oneshot`：把 solver 的题面换成单发式 brief，把 benchmark
自带的精度检查作为**前置闸**接进来，并在工作区放下编译探针。agent 本身完全不变（还是容器里
的 claude-code，还是多轮），变的只是它被告诉了什么、以及判分多了一道。

要回到从前的行为，显式设 `kernel.instruction_mode: agent`：题面换回 TrajEvo 自己的
instruction，工作区铺 `CLAUDE.md` / `.cannbot/docs` / `.claude/skills`，不打包精度前置闸，
也不下发编译探针。

题面（`src/trajevo/resources/kernel/oneshot_brief/`）：

- `KNOWLEDGE_910B2.md`：910B2 硬件与工程知识库。
- `examples/`：`2_AddCustom` 与 `139_RmsNorm` 两个完整实现，作为同构范例。
- `IMPL_CONTRACT.md`：计算主体必须在 `op_kernel`、禁止 ATen 退化、禁止空 kernel 入口。
- `scaffold.py`：`ops.h` / `register.cpp` 生成器。它的签名推导（先找与文件同名的模块级带
  注解算子函数，再退回 `Model.forward` 的参数名）与 `kernel_skeleton` 不同；两者产出的符号
  不一致，混在同一个交付里会链不上，所以这里固定用这一份。
- `scripts/build_probe.py` + `build_errors.py`：**编译探针**。`cmake` + `make` 之后真的把生成
  的 `.so` `load_library` 一遍（schema 不匹配、undefined symbol 这类问题 `make` 不报、加载才
  报），失败时用 `build_errors` 把 make 噪音去掉、只留 `文件:行: 消息` 形式的关键错误，末行
  输出 `BUILD_PROBE: OK|FAIL`。脚本随算子目录下发，brief 要求 solver **先探针、再完整评测**。
- 工作区**不再**铺 `CLAUDE.md` / `.cannbot/docs` / `.claude/skills`。

题面是参考实现的文本**原样保留 + 末尾追加一节编译探针说明**，不删改参考实现原有的任何要求。
探针循环由 solver 自己驱动（它有终端），不是宿主侧的轮次循环——那份上下文累积本来就在 agent
手里，不需要像单发基线那样用 SEARCH/REPLACE 去模拟。

精度判据（`src/trajevo/resources/kernel/compare.py` 与 `eval/verification_ascendc.py`，完全对齐
`hicann/cann-bench` 的 `utils/compare.py` / `utils/thresholds.py`）：

1. 计算 `e_i = |actual-golden| / (|golden| + 1e-7)`；整体通过条件为 `MERE < τ` 且 `MARE < 10τ`
   （fp16 `2^-10`、bf16 `2^-7`、fp32/fp64 `2^-13`、hifloat32 `2^-11`、fp8 e4m3 `2^-3`、e5m2 `2^-2`）。
2. 整体未通过时按 cann-bench 区域兜底：正常域（无独立同精度 native 时 `MARE <= 10τ`；有 native
   时比较 MARE/MERE ratio `<=5` / `<=1.5`）、小值域（`ErrorCount` 比例 `<=2`）、相消域
   （`ErrorCount` 比例 `<=2`）。
3. NaN 位置必须完全一致；单侧 Inf 饱和到 dtype 带符号最大有限值；双边 Inf 符号必须一致；
   输出要求严格 `torch.Tensor`、shape、dtype 与连续布局；整数/布尔逐位一致，空张量不计有效证据。

`verify.py` 的顺序是 退化检测 → **benchmark 精度检查** → `measure.py`。这一步是**前置条件**，
不是替代：交付要先跑出 `Result: pass`，再进入 TRAJEVO 的扩展用例集与加速比闸。

因此本模式的通过率**低于**纯 benchmark 口径，原因有两条、方向一致：

1. **加速比闸保留着**（`kernel.min_speedup`，默认 1.2）。只过精度、没跑赢 `torch.compile`
   的交付在这里判 0，而纯 benchmark 口径下它们算通过。
2. **扩展用例集保留着**。TRAJEVO 会在 benchmark 的 case 之外补 1D~5D 非对齐尾块与 7 类极端
   值域，同一个 kernel 比只在原始 case 上更容易挂。

要完全复现纯 benchmark 的判定口径，需同时设 `kernel.min_speedup: 0`（关掉加速比闸）并把
用例集改回原始 benchmark 用例（当前尚未提供该开关）。

固定住的约束（`tests/test_kernel_oneshot.py`）：brief 与参考实现的题面逐字节一致；
`ops.h` / `register.cpp` 与参考实现的生成器输出一致；agent 模式打包结果与本模式引入前完全
相同。

## 5. 出问题怎么查

错误信息都写成了自解释的，先看报的是哪一层。

| 症状 | 多半是 |
| --- | --- |
| `TRAJEVO_POLAR_RUNTIME_KWARGS is not set` | `kernel.sandbox.url`（或 `fast_init.containers`）没配，Harbor 没拿到 Polar 远端运行配置 |
| `rest_client` 连接失败 / HTTP 4xx/5xx | REST 接口路径或认证头未对齐；检查 `kernel.sandbox.rest_api` 或子模块 `third_party/ProRL-Agent-Server/src/polar/runtime/rest_client.py` |
| `remote_ssh failed to create container` | 容器拉起失败或超时，检查 `kernel.sandbox.ready_timeout_s` / `create_retries` |
| `the workspace could not be emptied` / ssh 报错 | 私钥权限、主机密钥没认过、`workdir` 不可写 |
| `the environment could not be prepared: npm ...` | `install` 里的命令在镜像里跑不通（node 没装、装不上网） |
| `prebuilt image is not approved` | 环境镜像没进 `harbor.approved_images` |
| 每道题都"copy check failed" | 原题声明成了 benchmark。改用 `references --none` |
| 判分 exit 2、没有 reward | 我们这边的故障，不是 solver 的。看验证器日志里 `INFRASTRUCTURE ERROR` 那行 |

单独验一遍环境这一层（不跑完整任务）：provider 起一个环境，然后照 `kernel.sandbox.install` 里的命令手工在里面跑一遍，再确认 `npu-smi info` 和 `python3 -c "import torch,torch_npu;print(torch.npu.is_available())"` 都正常。这两件事对了，后面就都是题本身的事了。

## 6. 现在还没有的

- **出题**。这个版本只直采原题。下个版本给这种方向自己的 build 和 derive 派单：出新算子题、在通过的题上派生变体。
- **REST API 平台适配位点**：集中在子模块 `third_party/ProRL-Agent-Server/src/polar/runtime/rest_client.py`（标有 `TODO(rest-api-adapt)`），也可直接通过 `kernel.sandbox.rest_api` 覆盖路径与字段。
- **环境的回收靠 Harbor 的生命周期**（或 `fast_init` 复用池归还重置）。Harbor 进程被强杀时，标准模式下残留容器要靠平台侧超时回收。
