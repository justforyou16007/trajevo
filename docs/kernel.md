# 算子生成：配置与使用

这条分支让 solver 写昇腾 AscendC 算子，产出的是解题轨迹。和别的方向有三处不同，其余完全一样（同一个运行、同一套测评、同一份导出）：

- **题不是出出来的**。算子 benchmark 已经有上千道题，运行的价值在于解它们的轨迹，而不是题本身。这样的方向不派出题会话，题由 `trajevo import` 从种子目录机械打包进来。
- **判分需要真实加速器**，而任务容器不会被透传设备——它向设备中间件（`trajevo gpud`）租借。
- **判分用上游 benchmark 自己的脚本**，原样不改，这样产出的数据和那套脚本量出来的数据是同一把尺子。

流程中的位置见 [workflow.md](workflow.md) 第 5b 节，设备中间件的机制见 [environments.md](environments.md)。

## 1. 需要准备什么

| 角色 | 在哪 | 要有什么 |
| --- | --- | --- |
| trajevo | 一台能 ssh 到加速器机器的机器 | Python 3.11+、Docker、Harbor、`trajevo gpud` 在这里常驻 |
| 加速器机器 | 另一台（或同一台） | CANN 工具链、`torch_npu`，以及 `bash`、`tar`、`timeout`（租约靠它们传文件和守时限）；**不需要** Docker |
| 基础镜像 | trajevo 这台的 Docker 里 | 一个非 root 账号（默认叫 `agent`）、`python3`、`bash`。**不需要** CANN |

基础镜像不需要 CANN，是因为**任务容器没有卡**：编译和运行都发生在租约里。任务包自带 `gpuctl` 和判分脚本，所以基础镜像也不需要预装它们——只能在有卡的机器上才检查得出的依赖，出问题时会晚到，而且读起来像是 solver 的错。

加速器机器上的 CANN 路径不用写进配置，探测脚本会找（见下）。

## 2. 配置

`configs/local.yaml` 里三段。

### 设备中间件

```yaml
gpud:
  host: 127.0.0.1
  port: 8790
  token: <一串随口令>           # 不填则在 .trajevo/gpud-token 自动生成一个
  lease_ttl_s: 3600            # 持有者不再调用的租约，多久回收
  exec_timeout_s: 3600         # 一条命令最长能占着设备多久
  acquire_timeout_s: 1800      # 客户端等一个空闲设备的上限
  kinds:
    ascend:
      visible_env: ASCEND_RT_VISIBLE_DEVICES   # 这家加速器把进程钉在设备上的变量
      probe: ascend                            # 自带的探测脚本，找 CANN 并报出它的变量
      hosts:                                   # 一项 = 一台机器上的一个设备
        - {host: ubuntu@npu-1, key: ~/.ssh/npu-1.pem, workdir: /scratch/trajevo-leases}
        - {host: root@npu-2,   key: ~/.ssh/npu-2.pem, workdir: /scratch/trajevo-leases}
```

- **一项是一个设备**。每项各有自己的 user、地址和私钥，互不借用；一台机器有几张卡就列几项，各写自己的 `device`（默认 0）。池子有几项，就最多有几个并发租约。
- **私钥要 `chmod 600`**，否则 ssh 拒绝用它。中间件启动时就检查私钥存在且别人读不到，不等第一个作业来要设备才发现。
- **第一次连某台机器**：中间件不会向人要任何输入（`BatchMode` 固定开着，口令提示会把作业挂到超时），所以主机密钥要么事先在 `known_hosts` 里，要么给那一项加 `options: ["-o", "StrictHostKeyChecking=accept-new"]`。
- `probe: ascend` 让租约刚建好时在里面找 CANN：按几个常见位置找到后 source 它自己的 `set_env.sh`，把工具链设置的变量报出来成为租约环境。**于是编译前不用 source 任何东西，配置里也不用写死路径**。探不到的机器在建租约时就被拒绝并把设备还回池子——那台机器上每次编译都会失败，一次说清楚比每道题各失败一次好。

本机就有卡时换成容器租约（`devices` 加 `image`、`device_paths`、`mounts`），见 [configs/local.example.yaml](../configs/local.example.yaml)。

### 算子任务

```yaml
kernel:
  url: http://host.docker.internal:8790   # 中间件的地址，按任务容器看到的写
  kind: ascend                            # 这种任务向中间件要哪种设备
  user: agent                             # 基础镜像里那个非 root 账号叫什么
  agent_timeout_s: 7200                   # solver 一次尝试，含在租约上编译和运行
  verifier_timeout_s: 7200                # 重新编译交上来的 kernel 并测量
```

`url` 是**任务容器看到的**地址，不是宿主看到的。容器有自己的网络时两者不同；Linux 上 `host.docker.internal` 需要容器能解析它，否则直接填宿主在容器网络里的地址。

### 其余

```yaml
harbor:
  approved_images: [trajevo-runtime:24.04, <你的 kernel 基础镜像>]
  concurrency: 4                # 同时跑几道题；不受设备数限制
review:
  enabled: false                # 题是固定的，没有可审的
```

**并发不受设备数限制**。solver 容器没有设备，只在真正编译和跑精度的那几分钟借一张卡，用完立刻还。所以 `harbor.concurrency` 按"想同时推进几道题"来设就行，设备不够时各次构建会在中间件那里排队，而不是把整道题堵住。

## 3. 跑起来

```bash
# 1. 中间件常驻（它独占设备，所以一台机器上只起一个：
#    启动时会清掉所有带 trajevo.gpud 标记的容器，那是上一次留下的）
trajevo gpud

# 2. 建运行。原题必须声明为"没有"：题本身就是 benchmark，
#    把 benchmark 声明成原题会让每道题都因为"抄原题"被拒。
trajevo new ops-1 --prompt "AscendC 算子生成轨迹" --input /path/to/benchmark   # --input 只是记录来源
trajevo references ops-1 --none --reason "题目直接取自 benchmark，不另设原题"

# 3. 方向：source import 表示它不派出题会话
cat > plan.json <<'JSON'
{"target": 3, "directions": [
  {"id": "ops", "title": "AscendC 算子", "count": 3, "source": "import",
   "brief": "从 NPUKernelBench 取算子题，solver 写 AscendC kernel"}
]}
JSON
trajevo plan ops-1 plan.json

# 4. 取题并测评
trajevo import ops-1 ops \
  --from /path/to/benchmark/NPUKernelBench/level0 \
  --base <你的 kernel 基础镜像> \
  --only 10_Relu,13_Elu,3_LogicalNot
```

`import` 逐道题打包、提交、等判分，返回每道题的结论和不通过的原因。不给 `--only` 就取整个目录，`--limit N` 取前 N 道。

### 怎么比对，由用例数据说了算

搬移类算子（Cast、Memcpy 之类）要逐位比对，计算类按容差比对。**这件事由用例文件自己声明**，在用例行里加一个顶层 `type` 字段：

```json
{"type": "non_compute", "inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [3]}]}
```

| `type` | 比对方法 |
| --- | --- |
| `compute`（不写时的默认） | 三项容差判定：逐元素 allclose、分桶匹配率、平均相对误差，阈值按 dtype 取 |
| `non_compute` | 逐位完全一致 |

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

## 4. 判分怎么工作

```
solver 容器（无卡，整个会话都在）
  写 model_new_ascendc.py 和 kernel/
  gpuctl run ... ──▶ 借一张卡：编译、跑 ──▶ 还卡        ← 每次只占这一段
  看报错，改，再来一次
        │ 交付
        ▼
   artifacts: model_new_ascendc.py + kernel/（build/ 被排除）
        │
        ▼
   验证器容器（无卡）
     1. 退化检测：读文件，不借卡
     2. 借一张全新的卡：重新编译 + 逐 case 比对 ──▶ 还卡
        │
        ▼
     reward.json
```

**卡只在跑东西的时候被占用。** `gpuctl run` 自己借、自己还——agent 不用管借还，也就不会在思考和写代码的一两个小时里攥着一张卡。要连续几条命令共用同一个工作区时才显式 `gpuctl acquire` ... `gpuctl release`，验证器的编译+比对就是这种情况（脚本和源码必须在同一张卡的工作区里）。

**归还即清空**：租约的工作区在归还时整个删掉，所以上一个使用者的东西不会留在机器上；清不掉会报错，而不是悄悄留下。

两个脚本决定对错，原样不改（`resources/kernel/eval/`，出处和许可见其中的 `upstream.json`）：

1. `validate_ascendc_impl.py`——实现有没有退化成 torch 兜底。这种实现数值上会**完美通过**精度，测它等于教模型糊弄，所以它一票决定要不要往下测。它只读文件，所以**在验证器容器里本地跑，连卡都不借**。
2. `evaluate_ascendc.sh`——编译、安装、逐个 case 和参考比对。这一步借一张全新的卡。

两步都只看**退出码**，不看输出。退化检测被拒但什么都没打印时，仍然算拒绝——把"没解释"读成"通过"，正是一个偷用 torch 的实现会拿到 1 分的方式。

判定读**退出码**，不解析输出：上游一次真实运行里，一行会被另一条流从中间劈开（多进程共用输出流），他们自己的 verifier 也为此加过 `--json-file`；退出码劈不开。

| 情况 | 结果 |
| --- | --- |
| 两个脚本都退 0 | `task_completed_correctly: 1` |
| 退化检测不过 / 编译挂 / 精度挂 / 没交付产物 | `0` |
| 够不到中间件、租约起不来 | **不写 reward，exit 2**——记为未评分 |

最后一行是分界：记错了会把基础设施问题写成"solver 写不出 kernel"，污染整个数据集的质量信号。

验证器借的是**全新租约**并从源码重新编译，所以 solver 在自己租约里装的东西、留下的构建产物，都不是被测的对象。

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
| `no CANN toolkit found. Looked at: ...` | 那台机器上 CANN 不在列出的几个位置。装在别处就给那个 kind 配 `env: {ASCEND_HOME_PATH: ...}`（配置优先于探测） |
| `cannot create the lease directory` / ssh 报错 | 私钥权限、主机密钥没认过、`workdir` 所在目录不可写 |
| `no ascend device came free within ...` | 池子里的设备都被占着。看 `curl -H "Authorization: Bearer <token>" http://127.0.0.1:8790/leases`；租约泄漏会在 `lease_ttl_s` 后自动回收 |
| `gpuctl: cannot reach the broker at ...` | 任务容器解析不到 `kernel.url`。填宿主在容器网络里的实际地址 |
| 每道题都"copy check failed" | 原题声明成了 benchmark。改用 `references --none` |
| `the base image ... is not approved` | 基础镜像没进 `harbor.approved_images` |
| 判分 exit 2、没有 reward | 我们这边的故障，不是 solver 的。看验证器日志里 `INFRASTRUCTURE ERROR` 那行 |

退出码的约定：`gpuctl exec`/`run` 透传被执行命令自己的退出码，**125 是 `gpuctl` 自己失败**（够不到中间件、没有租约），永远不会是某条命令的判定结果。

手工验一遍链路（不需要跑完整任务）：

```bash
export GPUD_URL=http://127.0.0.1:8790 GPUD_TOKEN=<token>
G=src/trajevo/resources/devices/gpuctl.py
python3 $G acquire --kind ascend
python3 $G exec -- bash -lc 'echo $ASCEND_HOME_PATH; npu-smi info; python3 -c "import torch,torch_npu;print(torch.npu.is_available())"'
python3 $G release
```

探测报出来的 `ASCEND_HOME_PATH` 对不对、`torch_npu` 在**不 source 任何东西**的情况下能不能用卡——这两件事对了，后面就都是题本身的事了。

## 6. 现在还没有的

- **出题**。这个版本只直采原题。下个版本给这种方向自己的 build 和 derive 派单：出新算子题、在通过的题上派生变体。
- **性能不计分**。上游也不把它当闸，只记录。
- **池令牌是整池的**。任务容器拿到的令牌能申请租约，不是只能用已分到的那个；租约数受池子大小和 `lease_ttl_s` 约束，但一个乱来的 solver 能占着设备直到超时。
