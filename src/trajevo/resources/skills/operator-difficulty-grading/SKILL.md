---
name: operator-difficulty-grading
description: 按 CANN Bench Season2 的 L1-L5 五级标准给 Ascend C 算子题定级，输出可审计的等级、命中的结构判据与文件证据；用于算子题导入、筛选、配比或复核前的静态难度分级，不依赖 solver 通过率。
---

# 算子难度分级（CANN Bench L1-L5）

把一条 Ascend C 算子题静态定级为 **L1 / L2 / L3 / L4 / L5**。等级描述的是**实现这条 kernel
本身需要的结构复杂度**（计算单元、数据流、Tiling 策略、数据依赖、融合深度、性能墙），不是
solver 做不做得出来；TrajEvo 里按模型通过率算的 `difficulty.max_pass_rate` /
`difficulty.rl_pass_rates` 是另一条轴，别混用。

## 何时使用

- 给 cann-bench 目录形式的算子题定级：目录里有 `proto.yaml`、`desc.md`、`golden.py`
  （或 `model.py`）、`cases.yaml`。
- 给还没有官方等级的新算子题、派生算子题、外部 benchmark 算子定级。
- 复核已有标签：当结构判据与 `proto.yaml`/目录标签不一致时，报告 discrepancy 而不是硬改。

## 输入与阅读顺序

TrajEvo 在 1.5 架构筛选后执行 1.6 分级。导入程序先查已有等级和缓存，只把缺级的算子交给本技能。
若输入为 `<id>_<Name>.py` 和 `.json` 用例摘要，按参考源码、张量形状、类型和属性取证。
证据引用实际文件名和行号或字段，保留算子名的数字前缀。缺少的文件无需引用。

1. **先读权威标签**：`proto.yaml` 的 `difficulty` 与目录名 `levelN`（哪个在前取决于材料；
   两者都在时都要记录）。它们默认是 ground truth，尤其是 `desc.md` 文案与标签冲突时
   （已发现 `level4/fft_conv` 的 desc 残留「为何是 L5」但标签是 L4）。
2. **`desc.md`**：重点读
   - 「算子特征」：输入/输出数量、融合了哪些步骤、硬件限制；
   - 「2. 算子定义」：数学公式、计算子步骤（数清**语义阶段**，不是数公式行）；
   - 「本次评测边界」：明确包含/不包含哪些子步骤——边界常决定等级；
   - 「3. 接口规范」：输入/输出 shape、dtype、属性/模式/布局组合；
   - 「为何是 Lx」「4. 精度要求」：特殊性能墙（正确≠快）、fp32 精度链、状态语义。
3. **`golden.py` / `model.py`**：看真实 PyTorch 调用、循环（时间/层/chunk/迭代）、条件分支、
   索引/排序/状态变量、matmul/conv、在线 softmax/量化拆分等。注意：golden 经常只是一个
   `torch.topk` / `torch.unique` / `torch.lstm` / `torch.sort` 原语，**kernel 要实现的是原语
   内部机制**，所以既不能只看行数，也不能只看 golden 里调用了几个 API。
4. **`cases.yaml`**：看 shape 维度、dtype、属性组合实际覆盖哪些模式（多模式/多布局/多量化
   格式会抬高难度）。
5. 可选：运行 `python scripts/collect_signals.py <operator_dir>` 收集客观信号（只读、不执行参考
   代码、纯标准库）。它只列线索，最终必须按下面的规则判定并写入证据。

## 分级判据

**按 L5 → L4 → L3 → L2 → L1 顺序匹配，先命中先定级**，并记录命中的是哪一条。低级别规则
同样要满足（例如判 L3 前先确认没有 L4/L5 信号）。

### L5 挑战级：强数据依赖、多阶段协同或数据驱动控制流

确认至少一条（要有 desc/golden 证据）：

- **矩阵状态跨 chunk/时间步串行更新**：状态是矩阵（不是向量）并逐块 / 逐 token 更新，
  分块是语义/实现核心（rank-1 状态更新、快权重梯度更新 + Muon/正交化等）。锚点：
  `kimi_delta_attention`、`lact_ttt_chunk`。
- **数据驱动控制流**：程序/指令序列是张量输入，kernel 即解释器，指令间有真数据依赖。
  锚点：`tensor_program_vm`。
- **多个 KV 时间域/稀疏域联合 attention** 且共用分母/sink、带块完成边界等复杂语义。锚点：
  `compressed_sparse_attention_core`。
- **稀疏索引反向 + 目标 attention 分布 + KL loss/多梯度融合**，含 top-k 稀疏索引、变长布局、
  多种 mask。锚点：`sparse_lightning_indexer_grad_kl_loss_enhance`。
- **正确 ≠ 快 / 明确约 2 倍 L4 难度**，且朴素实现（逐块/逐指令）性能远不达硬件下界，必须
  持久化 megakernel、跨块状态驻留、apply+update 多阶段流水。锚点：`lact_ttt_chunk`、
  `tensor_program_vm`。

> 仅“没有现成原语、需要从零写算法”（如 FFT 蝶形）**不足以单独判 L5**：还需状态/控制流/
> 多阶段数据依赖，否则归 L4（见 `fft_conv` 边界）。

### L4 复杂级：矩阵运算、多算子深度融合、复杂数据流

确认至少一条：

- **Attention / Flash / GQA / MLA / 稀疏注意力或 attention 反向**：CUBE 矩阵乘 + VEC softmax/
  掩码 + 多 head/布局（TND/BSND/BNSD）/因果或变长；含 online softmax 或不落盘大 logits。
- **RNN / 序列递推**：时间步存在状态依赖（`h_t ← h_{t-1}`），需要分块 scan / prefix scan、
  多层/双向。锚点：`lstm`、`selective_scan`（状态是向量，仍 L4）。
- **深度 CUBE+VEC 融合**：多级投影 + RMSNorm/RoPE、分组 Matmul + SwiGLU + 量化、变长/缓存/
  残差/激活融合卷积、attention_residual 的 RMSNorm + 深度打分 + 块轴 softmax + 加权求和。
- **复杂量化格式/硬件打包**：MX E8M0 blocksize 共享尺度 + FP4/FP8 多种目标格式 + 多 axis/
  round/dst 模式 + 位打包。
- **非原生算法从零实现**：实数 FFT pack/unpack、复数频域乘、位逆序、混合基多级蝶形。
- **多张量 backward 梯度** 与正向统计量复用（如 dq/dk/dv 与 softmax_max/sum）。

判定要点：已经**不是单一 primitive 或单阶段向量融合**；需要 CUBE/VEC 混合、在线分块、
序列状态、复杂布局/模式组合、多张量中间结果协同。

### L3 高级算子（多维归约、多 Tiling 策略、复杂布局/选择/融合）

确认至少一条，且不满足 L4/L5：

- **多维 contraction**：Conv2D/3D/Depthwise/Dilation/1D grouped causal conv、GroupedMatmul、
  量化/反量化 Matmul、Q4_0 dequant matmul、WeightQuantBatchMatmul——CUBE + im2col/多轴
  tiling/分组切分/scale/offset。
- **多维 layout transform**：任意维 permute、带 5 类 mask/负 stride 的多维 strided slice、
  分页 KV cache 按 `slot_mapping` 乱序写入、MoE 路由/门控重排。
- **排序/选择/去重/贪心抑制**等数据相关、输出长度可变或需要多轮比较：`top_k`、`unique`、
  `nms`。
- **多步（≥3 个异构语义步骤）向量融合**，含量化/归一化/哈希/迭代小矩阵/short conv/状态：
  `add_rms_norm_dynamic_quant`、`dequant_swiglu_quant`、`engram_gate_fusion`、`mhc_sinkhorn`、
  `mhc_post_grad`。
- **空间采样/池化/索引聚合/哈希表语义**：`roi_align`、`categorical_embedding_bag`、
  `embedding_hash_table_lookup_or_insert`、`scatter_block_update`。
- 多属性/掩码/多模式使 tiling 策略不唯一，而不是一个 flat 1D 向量循环（如 `transpose`、
  `strided_slice`）。

### L2 中级算子（多输入、轻量广播、单轴归约/索引/浅融合）

确认至少一条，且不满足 L3 及以上：

- **单轴归约/归一化/数值稳定**：`softmax`、`rms_norm`、`arg_max`、`cummin`、
  `cross_entropy_loss`、`unsorted_segment_sum`。
- **间接索引/广播/浅融合**（无 Cube、无多维 layout/空间 bin、无排序或可变长输出）：`gather`、
  `scatter`、`gcd`、`apply_rotary_pos_emb`、`dynamic_quant`、`grid_sampler_3d`、
  `image_resize_normalize`。
- 多输入（2–4）或双输出、广播/沿一维拼接/交互，但整体仍是向量单阶段或 2–3 个轻量逐元素 +
  单归约步骤。
- **边界说明**：`apply_rotary_pos_emb` 虽是 4 入 2 出 FusedComposite，但全部逐元素/广播；
  `grid_sampler_3d` 是单点坐标查表插值，无输出 bin 循环/多阶段 pooling；`dynamic_quant` 只是
  row max + scale + round；所以都在 L2。

### L1 基础级

- 单输入（或沿一维等分后）逐元素/激活，输出与输入同形状/同 dtype，无归约、无索引、无跨张量
  广播、无 Cube：`exp`、`swi_glu`。
- `swi_glu` 的 chunk + SiLU + mul 是纯逐元素，仍 L1。

## 关键边界规则（必须逐条核对）

- **类别 ≠ 等级**：`FusedComposite` 覆盖 L2–L5；`Contraction`/`Convolution` 主在 L3，但
  `fused_causal_conv1d`（变长 + APC 缓存 + 残差/激活）是 L4；`Attention` 类别的
  `mhc_post_grad` 是 L3、`gqa`/`mla` 是 L4；`Quantization` 类别的 `dynamic_mx_quant` 是 L4，
  而 `dynamic_quant` 是 L2。
- **输入/输出数、代码行数不是等级**：`tensor_program_vm` 2 入 1 出、约百行却是 L5；
  `engram_gate_fusion` 8 入 2 出仍是 L3；`mla_prolog` 9 入 4 出是 L4。
- **融合步数看语义阶段与硬件边界**：跨 Cube/Vector、在线 rescale、状态跨块、多域联合才抬级；
  纯向量多步（`engram_gate_fusion`）停在 L3。
- **L2 → L3 触发**：Cube 矩阵乘/卷积、多维空间/布局、排序/选择/去重/变长输出、哈希/状态表、
  ≥3 步异构融合含量化/状态。
- **L3 → L4 触发**：attention/softmax over matmul、序列递归/时间依赖、online softmax/深度
  CUBE+VEC 流水、变长 + 缓存、复杂量化打包、FFT/非原生算法、attention 反向。
- **L4 → L5 触发**：矩阵状态跨块递归（非向量状态）、多阶段 chunk 更新（梯度 + Muon/归一化）、
  数据驱动指令流解释器、多 KV 域联合 + 共享 sink/块边界、稀疏 indexer 反向 + KL + 梯度融合、
  正确但朴素实现远不达标的持久化 megakernel 需求。
- **标签优先**：`proto.yaml`/目录标签优先于 desc 自述；若冲突（如 `fft_conv`），不改标签，在
  `label_conflict` 与 `boundary_notes` 里记录。
- **不确定时**按最接近的 2–3 个 anchor 对齐，输出 `confidence: medium/low` 与
  `alternative_level`，不要猜。

## 输出格式（JSON，必须可审计）

```json
{
  "operator": "<name>",
  "level": "L1 | L2 | L3 | L4 | L5",
  "category": "<proto category 或推断类别>",
  "confidence": "high | medium | low",
  "alternative_level": "Lx | null",
  "matched_signatures": ["L4: attention over matmul ..."],
  "evidence": [
    {"source": "desc.md:12-18", "fact": "..."},
    {"source": "golden.py:40-72", "fact": "..."},
    {"source": "proto.yaml", "fact": "category=..., difficulty=..."}
  ],
  "label_conflict": "none | <冲突描述>",
  "boundary_notes": "<最近锚点 / 为什么不是上一级 / 为什么不是下一级>",
  "rationale": "<2-4 句话>"
}
```

- 每个关键判断至少给一条文件 + 行号或字段证据；desc 自述的等级只能做线索，必须能用结构判据
  复述。
- 结论应能由 `matched_signatures` + `boundary_notes` 独立复核。
- 批量定级：逐题执行，汇总为 `{operator: result}` JSON；一次上下文不要吞超过 10 题而降低
  证据质量，大批量分批。

## 校准锚点

完整 60 题锚点见 `references/anchors.md`（Season2 官方标签分组，附结构特征与相邻级边界）。
定级后至少对照 1–2 个相邻级 anchor；若结论与锚点冲突，优先修正并说明理由（除非有明确的新
结构事实）。

- 官方分布（60 题）：L1=2，L2=13，L3=27，L4=13，L5=5。
- 典型对比：
  - L1 `exp`/`swi_glu` ↔ L2 `softmax`/`rms_norm`/`gather`/`scatter`/`apply_rotary_pos_emb`/
    `grid_sampler_3d` ↔ L3 `top_k`/`unique`/`nms`/`transpose`/`conv_2d`/`grouped_matmul`/
    `engram_gate_fusion`/`roi_align` ↔ L4 `gqa`/`mla`/`lstm`/`selective_scan`/
    `linear_cross_entropy`/`dynamic_mx_quant`/`fft_conv` ↔ L5 `kimi_delta_attention`/
    `lact_ttt_chunk`/`tensor_program_vm`/`compressed_sparse_attention_core`/
    `sparse_lightning_indexer_grad_kl_loss_enhance`。
  - 量化链：`dynamic_quant`（L2）→ `add_rms_norm_dynamic_quant` / `dequant_swiglu_quant` /
    `quant_matmul`（L3）→ `grouped_matmul_swiglu_quant` / `dynamic_mx_quant`（L4）。
  - 融合链：`engram_gate_fusion`（L3，纯向量多步）→ `attention_residual` / `mla_prolog`
    （L4，CUBE+VEC 多级）→ `lact_ttt_chunk`（L5，矩阵状态跨块更新）。
  - 选择/索引链：`arg_max`（L2，单轴 reduction）→ `top_k` / `unique` / `nms`（L3，排序/
    可变长）→ `sparse_flash_attention`（L4，稀疏索引 + attention）→
    `sparse_lightning_indexer_grad_kl_loss_enhance`（L5，稀疏索引 + 反向 + KL）。
  - 状态链：`selective_scan`（L4，向量状态递推）→ `kimi_delta_attention`（L5，矩阵状态
    rank-1 更新）。

## 质量检查清单

- [ ] 读了 proto/目录标签、desc、golden/model、cases，而不是只看名字或行数
- [ ] 用结构判据解释了为什么不是上一级、也不是下一级
- [ ] 至少引用 2 条证据（文件 + 行号/字段）
- [ ] 对照了 `references/anchors.md` 的相邻 anchor
- [ ] 标签冲突 / 边界不确定已记录在 `label_conflict` / `boundary_notes`
- [ ] 输出字段齐全，`level` 是 `L1`–`L5`
