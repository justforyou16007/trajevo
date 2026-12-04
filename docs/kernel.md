# 算子生成：配置与使用

这条分支让 solver 写昇腾 AscendC 算子，产出的是解题轨迹。和别的方向有三处不同，其余完全一样（同一个运行、同一套测评、同一份导出）：

- **题不是新编算子，测试集在出题准备阶段拆为「少量公开集 + 隐藏私有集」并绑定算子复用**。算子本身来自 benchmark，准备任务（`trajevo import`）时挑选 3～5 条干净的代表种子用例作为公开集放进 solver 环境（明确接口与契约、提速蒸馏采样），同时按 CANN Bench（arXiv:2607.20518）的方法扩展 1D～5D 非对齐尾块 shape（自动保留 `chunk(k)` 等整除轴约束）与 7 类极端值域作为完整评测集，固化到 `.trajevo/kernel_cases/<op>/` 随算子复用；独立判分器在 **公开集 + 私有集** 上全量验收。
- **环境由外部 provider 起**，起在有加速器的机器上，用 REST API 要、用 ssh 连。agent 就在里面干活，所以轨迹里记的是真实的编译与自测命令。
- **判分结合上游退化检测与 CANN Bench 精度闸**：退化检测沿用上游 `validate_ascendc_impl.py`；数值比对在 NPU 上跑参考实现与候选 kernel，按每个 case 独立隔离执行，用 `mean(e) < τ` 且 `max(e) < 10τ` 判定，并拒绝空张量白送分。

流程中的位置见 [workflow.md](workflow.md) 第 5b 节。

## 1. 需要准备什么

| 角色 | 在哪 | 要有什么 |
| --- | --- | --- |
| trajevo | 任意一台能 ssh 到环境的机器 | Python 3.11+、Harbor、`ssh`；**不需要** Docker，也不需要卡 |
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
  sandbox:
    url: https://your-provider/api   # 起停环境的 REST API
    token: <令牌>
    image: cann:8.5.2                # 环境从这个镜像起（也要加进 harbor.approved_images）
    workdir: ~/workspace             # 每次初始化都清空
    key: ~/.ssh/env.pem              # 连环境用的私钥（PEM）
    ssh_options: ["-o", "StrictHostKeyChecking=accept-new"]
    install:                         # 每个新环境都跑一遍
      - npm install -g @anthropic-ai/claude-code@2.1.153
    create_fields: {pool: ascend-910b}   # 原样透传给 create 调用
```

- **REST API 目前是 placeholder**（`resources/harbor/leased_env.py` 里的 `Provider` 类）：形状定了（`create` 返回一个能 ssh 到的地址、`destroy` 收回、`wait_ready` 等就绪），路径和 payload 是编的。换成真的只改那一个类。
- `install` 里的命令**每个环境都跑**。把 Claude Code 装在这里而不是烤进镜像，是因为这次运行记录的是哪个版本，就得是哪个版本。
- ssh 不会向人要任何输入（`BatchMode` 固定开着，口令提示会把作业挂到超时）；ssh 自己的提示默认静音（`LogLevel=ERROR`），因为它和被执行命令共用错误流，而读那条流的人正在判断构建成没成。第一次连某台机器要么主机密钥已在 `known_hosts`，要么加上面那个 `ssh_options`。
- 没配 `url` 时这条路整个不启用，Harbor 照旧用它自己的 Docker。

### 其余

```yaml
harbor:
  approved_images: [trajevo-runtime:24.04, cann:8.5.2]   # 环境镜像也要在这里
  concurrency: 2                # 同时跑几道题
review:
  enabled: false                # 题是固定的，没有可审的
```

**`harbor.concurrency` 是作业队列的长度**，本机 docker 容器和 provider 起的环境都在这同一条队列里——两者抢的是同一批机器，分成两个上限的话各自都满足、加起来却是机器数的两倍。

按**容器数**算的话要注意：一个作业峰值占两个容器。Harbor 在验证阶段才停掉 agent 环境，所以独立验证器起来的时候 agent 环境还活着。provider 能同时给 8 个环境，就设 `concurrency: 4`。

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

# 3. 取题并测评
trajevo import ops-1 ops \
  --from /path/to/benchmark/NPUKernelBench/level0 \
  --only 10_Relu,13_Elu,3_LogicalNot
# 环境镜像默认取 kernel.sandbox.image，也可以 --image 覆盖
```

`import` 逐道题打包、提交、等判分，返回每道题的结论和不通过的原因。不给 `--only` 就取整个目录，`--limit N` 取前 N 道。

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

下面这张流程图按真实执行顺序标出了**每个节点做了什么、节点之间传了什么文件/参数、以及每个阶段的准入/退出门禁**，按图即可完整复现整套昇腾算子数据生成框架：

```mermaid
flowchart TD
    %% ======================== 阶段一：宿主机出题准备 ========================
    subgraph S1["阶段一：宿主机任务准备（trajevo import，无 NPU 依赖）"]
        A1["1. 读取种子目录<br/>输入：&lt;id&gt;_&lt;Name&gt;.py + &lt;id&gt;_&lt;Name&gt;.json<br/>动作：kernel.operators() 校验成对文件、静态检查引用的 .json 是否存在、读取顶层 type（compute/non_compute）"]
        A2["2. 构造并绑定公开/私有测试集（kernel_cases.py）<br/>动作：<br/>• 从种子挑 3~5 条覆盖不同 (dtype, rank) 的干净用例 → public_cases.json<br/>• 检测 Model.forward 中的 chunk(k) 与种子偶数轴约束<br/>• 扩展 1D~5D 非 512B 对齐尾块（占比 ≥ 50%，保留 chunk 整除轴）+ 7 类数值分布并去重 → prepared_cases.json<br/>落盘：&lt;project&gt;/.trajevo/kernel_cases/&lt;op&gt;/（按 seed_digest 缓存复用）"]
        A3["3. 打包原生 Harbor 任务包（kernel.package()）<br/>产出目录：tasks/&lt;op&gt;/<br/>• task.toml：docker_image、skills_dir=.claude/skills、artifacts=[model_new_ascendc.py, kernel(排除build/dist/*.so/*.whl)]、[[verifier.collect]]<br/>• instruction.md：算子目标、输入域摘要、公开集与隐藏私有集说明、前台阻塞调用 tilelang2ascendc-kernel-generator 约束<br/>• environment/：model.py + public_cases.json（按参考读取的文件名放置）+ eval/validate_ascendc_impl.py + CLAUDE.md + .claude/agents/tilelang2ascendc-kernel-generator.md + .claude/hooks/skill_script_hook.py + .claude/settings.json + .claude/workflows/<br/>• tests/：task/model.py + task/prepared_cases.json（公开+私有全量）+ task/operator + task/type + verify.py + measure.py + cases.py + compare.py + eval/validate_ascendc_impl.py + test.sh"]
        A1 -->|"传输：Operator 元信息 + 种子路径"| A2
        A2 -->|"传输：suite_dir（public_cases.json + prepared_cases.json）+ manifest"| A3
    end

    %% ======================== 阶段二：提交与调度 ========================
    subgraph S2["阶段二：TrajEvo 宿主机调度与前置检查（production/submit.py）"]
        B1["4. 任务快照与防泄漏检查<br/>动作：将 tasks/&lt;op&gt;/ 快照进 evidence/tasks/&lt;key&gt;/；<br/>执行 check_task() 校验无凭据/无原题抄袭（imported 题放行 public_paths=[tests/task, tests/eval/validate_ascendc_impl.py]，跳过同运行查重与 oracle 参考解）"]
        B2["5. 统一 Harbor 并发队列（slots/harbor）<br/>动作：按 harbor.concurrency 抢占槽位；通过环境变量把 provider 地址/密钥/镜像/skills.tar.gz 路径传给 Harbor 进程（LeasedEnvironment）"]
        B3["6. 空操作防放水门禁（nop 试次）<br/>动作：不跑 solver 直接进独立验证器；必须 scored=0（证明判分器不会白送分），否则直接 reject"]
        A3 -->|"传输：任务包路径 tasks/&lt;op&gt;/"| B1
        B1 -->|"通过 check_task()"| B2
        B2 -->|"启动 nop 作业"| B3
    end

    %% ======================== 阶段三：远端 NPU 环境 A（Agent 采样） ========================
    subgraph S3["阶段三：远端有卡沙箱 A — 双层编排 Agent 算子生成（LeasedEnvironment）"]
        C1["7. 沙箱初始化（SSH + REST API）<br/>动作：<br/>• Provider.create(image) 申请独占 NPU 容器并 wait_ready()<br/>• 清空 ~/workspace，执行 kernel.sandbox.install 安装指定版本 Claude Code<br/>• 上传 environment/ 到 ~/workspace<br/>• 解压上传 skills.tar.gz（23 项 cannbot-skills + ascendc-testcase-design，排除 case-simplifier）到 .claude/skills/、ops/、community/ops/ 与 ~/.claude/skills/"]
        C2["8. 主控编排 + 子代理执行（与 AscendOpGenSFT 对齐）<br/>模型流量：主 Agent 与子 Agent 全部经 TrajEvo 宿主机 Model Gateway 转发并落盘至 evidence/model-calls/<br/>执行流程（CLAUDE.md 调度 .claude/agents/tilelang2ascendc-kernel-generator.md，前台阻塞）：<br/>• Phase 0：探测真实 SOC_VERSION、按算子类型分流（简单 ops-direct-invoke / 复杂 TileLang→AscendC）<br/>• Phase 1：复制 model.py 与公开用例 .json 到 &lt;op&gt;/，初始化 kernel/ 骨架与 torch_kernel_helper.h<br/>• Phase 3：设计表达（简单算子写 DESIGN/PLAN/WALKTHROUGH；复杂算子写 block_level/tile_level/PERF_DESIGN 并可选跑 TileLang 验证）<br/>• Phase 4：生成 AscendC（op_host/op_kernel/register.cpp/setup.py/model_new_ascendc.py），依次跑通：<br/>  ① validate_ascendc_impl.py（AST 防退化）<br/>  ② evaluate_ascendc.sh（编译安装 + 公开集初验，Hook 拦截打标 A/D 类）<br/>  ③ verify_cannbench_precision.py（公开集严格 MERE/MARE 精度门禁）<br/>  失败按 A 类（≤5 轮）/ D 类（D1≤7 + D2≤5）由主控重入子代理迭代修复<br/>• Phase 5：ops-profiling --quick 产出 performance.json<br/>• Phase 7：记录 trace.md，同步纯净源码至工作区根目录"]
        C3["9. 产物收集与销毁沙箱 A<br/>动作：执行 [[verifier.collect]] 将 model_new_ascendc.py 与 kernel/（剔除 build/dist/*.so/*.whl）打包下载到 Harbor artifacts，随后 Provider.destroy(沙箱 A)"]
        B3 -->|"nop=0 通过，启动 solver-001 作业"| C1
        C1 -->|"工作区就绪，启动 Claude Code 会话"| C2
        C2 -->|"传输：~/workspace/ 下的源码产物"| C3
    end

    %% ======================== 阶段四：远端 NPU 环境 B（独立验证器判分） ========================
    subgraph S4["阶段四：远端有卡沙箱 B — 独立重编译与公开+私有全量判分"]
        D1["10. 启动全新干净沙箱 B<br/>动作：Provider.create(image) 另起一台独占 NPU 环境，清空工作区；Harbor 上传 tests/（含隐藏 prepared_cases.json）与沙箱 A 收集的纯源码 artifacts"]
        D2["11. 第一闸：AST 防退化检测（verify.py → validate_ascendc_impl.py）<br/>动作：静态扫描 model_new_ascendc.py，禁止 torch/F/torch_npu 计算兜底；按退出码一票否决（非 0 直接判 0 分，不编译）"]
        D3["12. 第二闸：从零重编译 + 参考预筛 + 逐 case 严格比对（measure.py）<br/>动作：<br/>• cmake + make + setup.py bdist_wheel + pip install 重新编译安装候选 kernel<br/>• 按算子名确定性种子实例化全部 prepared_cases.json（公开 + 私有质数/偶数尾块 + 7 类值域）<br/>• 参考 Model 在 NPU 预跑剔除自身异常的坏 case<br/>• 逐 case 独立 try 运行 Model 与 ModelNew（同精度 NPU）：<br/>  - 校验输出真实落在 NPU 且非 meta 张量<br/>  - 浮点：mean(e) &lt; τ 且 max(e) &lt; 10τ，NaN/±Inf 位置与符号 100% 一致<br/>  - 整型/non_compute：精确/逐位一致<br/>  - 空张量/全非有限不计入有效证据，必须 proved ≥ 1"]
        D4["13. 输出判定并销毁沙箱 B<br/>产出：/logs/verifier/reward.json（1=全过，0=失败）与 reward-details.json；基础设施故障则 exit 2 不写 reward（记 unscored）<br/>随后 Provider.destroy(沙箱 B)"]
        C3 -->|"传输：纯源码 artifacts（model_new_ascendc.py + kernel/）"| D1
        D1 -->|"执行 tests/test.sh → python3 verify.py"| D2
        D2 -->|"exit 0 通过"| D3
        D3 -->|"最后一行 JSON 报告"| D4
    end

    %% ======================== 阶段五：账本入库与蒸馏数据导出 ========================
    subgraph S5["阶段五：宿主机账本记录与训练数据导出（data/trajectory.py + data/export.py）"]
        E1["14. 主+子 Agent 轨迹重建与质检<br/>动作：build_segments() 从网关增量日志还原并自动切分：<br/>• kind=main（主控编排会话）<br/>• kind=subagent（子代理 tilelang2ascendc-kernel-generator 等独立会话）<br/>• kind=continuation / compaction（压缩续段）<br/>校验所有段无截断、无未闭合工具调用、无凭据/来源标签泄漏后写入 submissions/ 与哈希链账本 ledger.jsonl"]
        E2["15. 同步导出主与子 Agent SFT 数据<br/>产出：<br/>• export/trajectories.jsonl：每道题一条，segments[] 同时包含 main 与 subagent 段<br/>• export/sft.jsonl：每条可训练段一行（meta.kind 区分 main / subagent / continuation / compaction）<br/>• export/rollouts.jsonl + export/manifest.json"]
        D4 -->|"传输：reward.json + reward-details.json + 网关调用日志"| E1
        E1 -->|"status == accepted"| E2
    end
```

### 关键设计说明（复现时不可省略的约束）

1. **两个隔离环境，源码从零重编译**：沙箱 A（Agent 采样）和沙箱 B（独立验证）均由 provider 现起且各自独占 NPU。验证器只收纯源码（排除 `kernel/build/`、`dist/`、`*.so`、`*.whl`）并从头编译，确保 Agent 在自己环境里装过什么、留过什么产物都不会影响判分。
2. **公开/私有集分离**：`environment/` 里只放 3～5 条代表公开用例用于快速验证和明确契约；`tests/task/prepared_cases.json` 里放完整的公开 + 私有扩展集（非对齐尾块、7 类值域、去重、自动保留 `chunk(k)` 整除轴）。
3. **对齐 `AscendOpGenSFT` 的主/子双层采样与同步导出**：采样端保留 `CLAUDE.md` 主控编排 + `.claude/agents/tilelang2ascendc-kernel-generator.md` 子代理的前台阻塞模式；主、子 Agent 的全部请求均经 TrajEvo Model Gateway 落盘，导出端（`data/trajectory.py` + `data/export.py`）原生把 `main` 和 `subagent` 均列入 `TRAINABLE_KINDS`，在 `export/trajectories.jsonl`（同一条轨迹的 `segments` 数组）与 `export/sft.jsonl`（每段一行，通过 `meta.kind` 标明 `main` / `subagent`）中一并导出。
4. **判分与基础设施故障严格分界**：

| 情况 | 结果 |
| --- | --- |
| 退化检测通过，且全部有效公开+私有隐藏用例通过（且至少 1 个非空有效证据） | `task_completed_correctly: 1` |
| 退化检测不过 / 编译挂 / 任一 case 精度或运行挂 / 全是空张量 / 没交付产物 | `0` |
| 判分脚本不在、所有用例连参考实现都跑不通、环境起不来 | **不写 reward，exit 2**——记为未评分 |

判分脚本缺失会让 `bash` 返回它自己的错误码，所以它在任何判定之前就被单独检出，避免把基础设施问题误记成"solver 写不出 kernel"。

### 这种题跳过什么

只跳过确实不适用的两道闸：

- **不跑参考解**——没人手里有一千个算子的正确 AscendC kernel，做出来正是运行的目的。
- **不和同运行的题查重**——一个 benchmark 的题天然彼此相似，那条"请求重复了另一道题"的检查会在第一道之后拒掉整个 benchmark。

**空操作必须仍然不过**（参考解不跑之后，它就是证明判分没白送分的那一条），**solver 必须仍然通过且轨迹干净**。

参考实现在任务包里放两份：solver 那份是题面，验证器那份在 `tests/` 下、solver 碰不到——一份它能改的参考等于让它自己定自己的分。

## 5. 出问题怎么查

错误信息都写成了自解释的，先看报的是哪一层。

| 症状 | 多半是 |
| --- | --- |
| `TRAJEVO_SANDBOX_URL is not set` | `kernel.sandbox.url` 没配，Harbor 不知道去哪起环境 |
| `cannot reach the sandbox provider at ...` | provider 地址不对或没起；它是 placeholder，确认你那边接口已经替换 |
| `the provider's reply names no id, host` | provider 的 create 回复缺字段；它必须给出一个能 ssh 到的地址 |
| `... was not ready within 600s` | 环境起得慢，调 `kernel.sandbox.ready_timeout_s` |
| `the workspace could not be emptied` / ssh 报错 | 私钥权限、主机密钥没认过、`workdir` 不可写 |
| `the environment could not be prepared: npm ...` | `install` 里的命令在镜像里跑不通（node 没装、装不上网） |
| `prebuilt image is not approved` | 环境镜像没进 `harbor.approved_images` |
| 每道题都"copy check failed" | 原题声明成了 benchmark。改用 `references --none` |
| 判分 exit 2、没有 reward | 我们这边的故障，不是 solver 的。看验证器日志里 `INFRASTRUCTURE ERROR` 那行 |

单独验一遍环境这一层（不跑完整任务）：provider 起一个环境，然后照 `kernel.sandbox.install` 里的命令手工在里面跑一遍，再确认 `npu-smi info` 和 `python3 -c "import torch,torch_npu;print(torch.npu.is_available())"` 都正常。这两件事对了，后面就都是题本身的事了。

## 6. 现在还没有的

- **出题**。这个版本只直采原题。下个版本给这种方向自己的 build 和 derive 派单：出新算子题、在通过的题上派生变体。
- **性能不计分**。上游也不把它当闸，只记录。
- **provider 的 REST API 是 placeholder**。`resources/harbor/leased_env.py` 里的 `Provider` 类是唯一要替换的地方：三个调用，加一个通用的 `call`。
- **环境的回收靠 Harbor 的生命周期**。Harbor 跑完一个作业会 `stop(delete=True)`，于是环境被销毁。Harbor 进程被强杀时，环境会留在 provider 那边，要靠 provider 自己的超时回收。
