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

## 4. 判分与防过拟合怎么工作

```
出题准备阶段（trajevo import）
  读种子算子 <op>.py + <op>.json
  ──▶ 挑 3～5 条干净代表种子生成 public_cases.json（给 solver 明确契约与快速验证）
  ──▶ 按 CANN Bench 规则扩展 1D～5D 非对齐尾块 shape（占比 ≥ 50%，保留 chunk(k) 整除轴）+ 7 类极端值域
  ──▶ 固化到 .trajevo/kernel_cases/<op>/（绑定算子，后续运行直接复用，不反馈给任何出题 agent）
  ──▶ 将 model.py + 公开子集写入 environment/，完整公开+私有评测集只写入 tests/task/

环境 A（provider 起的，有卡）              环境 B（另起的，有卡）
  初始化：清空 ~/workspace、装 Claude Code、挂载 cannbot-skills + ascendc-testcase-design
  Harbor 上传 environment/：
    model.py + 少量公开代表用例 + CANNBot 编排与子代理指令（不设 Phase 2 精简/自构测试集与 Phase 6 恢复阶段）
  agent 在这里从头干到尾：
    Phase 0/1 识别硬件，复制 model.py 与公开用例到 <op>/ 并初始化工程骨架
    Phase 3/4 双路径设计、转译/实现，直接用公开用例通过 evaluate_ascendc.sh + verify_cannbench_precision.py 严格精度门禁
    Phase 5/7 性能分析 + trace.md 记录与交付件同步
  交付 ──▶ artifacts: model_new_ascendc.py + kernel/（build/ 排除）
  销毁
                                          初始化：清空、装
                                          Harbor 上传 tests/（含隐藏 prepared_cases.json）和 artifacts
                                          1. 退化检测（validate_ascendc_impl.py）：读文件，不编译
                                          2. 重新编译安装 + 加载隐藏测试集（参考实现先自检剔除坏 case）
                                          3. 每个 case 独立 try，NPU 同精度对比（compare.py）
                                          ──▶ reward.json
                                          销毁
```

两个环境都是 provider 现起的，各自独占一台有卡的机器。**验证器从 agent 交付的源码从头编译**，所以 agent 在自己环境里装过什么、留下什么构建产物，都不是被测的对象（`kernel/build` 在产物收集时就排除了）。

判分分两步：

1. `validate_ascendc_impl.py`（`resources/kernel/eval/`，出处见 `upstream.json`）——实现有没有退化成 torch 兜底。这种实现数值上会**完美通过**精度，测它等于教模型糊弄，所以它一票决定要不要往下编译。
2. `measure.py` + `cases.py` + `compare.py`——从源码重编译 wheel，按算子名确定性种子实例化隐藏测试集（含质数非对齐尾块和 `symmetric_small`/`type_boundary`/`special_values` 等分布），先用参考实现在 NPU 上跑通筛掉自身异常的坏用例，再逐个 case 独立 `try` 对比：
   - 浮点按 CANN Bench 公式 `e_i = |ŷ_i - y_i| / (|y_i| + 1e-7)`，要求 `mean(e) < τ` 且 `max(e) < 10τ`；NaN 和 ±Inf 位置与符号必须一致。
   - 空张量（`numel == 0`）和全非有限张量只校验形状与类型，**不计入有效通过证据**；如果所有用例都是空输出，不能通过。
   - 输出张量必须真实落在 NPU 上（拒绝 meta 张量或挪回 CPU 的输出）。

| 情况 | 结果 |
| --- | --- |
| 退化检测通过，且全部有效隐藏用例通过（且至少 1 个非空有效证据） | `task_completed_correctly: 1` |
| 退化检测不过 / 编译挂 / 任一 case 精度或运行挂 / 全是空张量 / 没交付产物 | `0` |
| 判分脚本不在、所有隐藏用例连参考实现都跑不通、环境起不来 | **不写 reward，exit 2**——记为未评分 |

最后一行是分界：记错了会把基础设施问题写成"solver 写不出 kernel"，污染整个数据集的质量信号。判分脚本缺失会让 `bash` 返回它自己的错误码，所以它在任何判定之前就被单独检出。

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
