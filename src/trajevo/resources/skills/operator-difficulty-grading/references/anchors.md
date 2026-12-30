# 校准锚点：CANN Bench Season2 60 题（官方 L1-L5 分组）

来源：`official-tasks/data/level{1..5}/<op>/` 的 `proto.yaml`（`difficulty`、`category`）与 `desc.md`。
统计（2026-12-26）：L1=2，L2=13，L3=27，L4=13，L5=5，共 60 题。

用法：定级后对照同级的 1–2 个锚点，再找相邻级的对照锚点（表中「边界要点」），确认没有
跨级误判。**锚点是校准，不是按名字查表**：新算子必须用 `SKILL.md` 的结构判据独立判定。

> 标签冲突提示：`level4/fft_conv` 的 `proto.yaml` 为 `difficulty: L4`、目录为 `level4`，但
> `desc.md` 残留一段「为何是 L5（约为 L4 FusedComposite 的 2 倍难度）」。以标签 L4 为准；
> 「非原生 FFT 算法从零实现」本身不构成 L5 所需的矩阵状态/数据驱动控制流/多阶段数据依赖。

---

## L1 基础算子（2）

| 算子 | category | 关键结构特征 | 边界要点 |
| --- | --- | --- | --- |
| `exp` | Elementwise | 1 入 1 出；任意维逐元素指数（base/scale/shift 标量属性） | 标量参数不改变逐元素本质；无归约/索引/广播 |
| `swi_glu` | Elementwise | 1 入 1 出；沿 dim 等分两半 + SiLU + 逐元素 mul | chunk + 激活 + 乘法仍为 pointwise；`dim` 拆分不等于归约 |

## L2 中级算子（13）

| 算子 | category | 关键结构特征 | 边界要点 |
| --- | --- | --- | --- |
| `apply_rotary_pos_emb` | FusedComposite | 4 入 2 出；query/key 与 cos/sin 广播；BSND/BNSD 布局、half/interleaved 旋转模式 | 多输入多输出 + FusedComposite，但全部逐元素/广播，无归约/Cube/多维空间 → L2 |
| `arg_max` | SortSelect | 1 入 1 出；沿 dim 求 argmax，keepdim，支持 0-8 维 | 单轴 reduction；无 k 排序/可变长输出 → L2（对比 `top_k` L3） |
| `cross_entropy_loss` | NumericalStable | 2 入 1 出；log-softmax + NLL + ignore_index/reduction，软/硬标签 | 单轴归约 + 数值稳定，仍是单阶段向量；无 matmul/深度融合 → L2 |
| `cummin` | Reduction | 1 入 2 出；沿 dim 前缀最小值 + indices | 单轴 prefix reduction；不涉及多维布局/排序输出 → L2 |
| `dynamic_quant` | FusedComposite | 1 入 2 出；last-dim absmax → scale(÷127) → round → int8 | 单轴归约 + 轻量公式 → L2（对比 `dynamic_mx_quant` L4 多格式打包） |
| `gather` | IndexGather | 2 入 1 出；沿 dim 按 index 逐元素取值，ND 输入 | 单轴间接索引；无多维布局/排序/Cube → L2 |
| `gcd` | Broadcast | 2 入 1 出；输入广播 + 整数 gcd | 轻量广播 + 整数原语 → L2 |
| `grid_sampler_3d` | FusedComposite | 2 入 1 出；5D 体素 + grid 坐标；trilinear/nearest、3 种 padding、align_corners | 单点坐标查表插值，无输出 bin 循环/多阶段 pooling → L2（对比 `roi_align` L3） |
| `image_resize_normalize` | FusedComposite | 3 入 1 出；4D 双线性 resize + per-channel normalize | 2 步轻量向量融合（重采样 + 仿射）→ L2 |
| `rms_norm` | Normalization | 2 入 1 出；last-dim 平方均值 + rsqrt + gamma 广播缩放 | 单轴归约 + 广播缩放 → L2 |
| `scatter` | ScatterUpdate | 3 入 1 出；dim + reduce(update/add/multiply/amin/amax) 按 indices 写回 | 单轴 scatter 更新，无 Cube/多维布局/排序 → L2 |
| `softmax` | Normalization | 1 入 1 出；沿 dim max/sum/exp/div | 单轴归约 → L2 |
| `unsorted_segment_sum` | ScatterUpdate | 2 入 1 出；segment_ids 分段求和，空段补 0 | 按段归约/scatter，单阶段向量 → L2 |

## L3 高级算子（27）

| 算子 | category | 关键结构特征 | 边界要点 |
| --- | --- | --- | --- |
| `add_rms_norm_dynamic_quant` | FusedComposite | 3 入 3 出；Add + RMSNorm + per-token int8 量化融合 | 3 步异构融合 + 量化/多输出；纯向量，无 Cube/序列状态 → L3 |
| `aggregate_hidden` | Convolution | 3 入 1 出；1D 分组因果卷积（固定窗口 3），可选 mask | 1D conv + 多维/分组 tensor → L3 |
| `aggregate_hidden_grad` | Convolution | 4 入 2 出；上述 1D 分组因果卷积的反向梯度 | 卷积反向 + 多输出梯度，无 attention/在线 softmax → L3 |
| `categorical_embedding_bag` | Index | 3 入 1 出；indices [B,F,K] 查表 + sum/mean pooling + bias/padding_idx | 多维索引 + bag pooling + 多模式 → L3 |
| `conv_2d` | Contraction | 3 入 1 出；2D 卷积，stride/pad/dilation/groups/bias | CUBE 多维卷积/im2col + 多轴 tiling → L3 |
| `conv_3d_backprop_filter` | Contraction | 2 入 1 出；Conv3D filter 梯度，5D 输入/输出 | 3D 卷积反向 + filter 梯度，多轴 tiling → L3 |
| `depthwise_conv_2d` | Contraction | 3 入 1 出；groups=C 的 2D 深度卷积 + bias | 2D 卷积（depthwise）+ 多维 tiling → L3 |
| `dequant_swiglu_quant` | FusedComposite | 4 入 2 出；dequant(int32/bf16/fp16) + SwiGLU + per-token 量化 | 3 步异构融合 + 量化，纯向量 → L3 |
| `dilation_2d` | Contraction | 2 入 1 出；2D 形态学膨胀（窗口内 input+filter 取 max）；stride/rate/pad/ceil_mode/format | 多维空洞窗口归约 + 多属性/多维 tiling → L3 |
| `embedding_hash_table_lookup_or_insert` | HashTable | 3 入 2 出；direct-mapped slot 查找/插入、slot 级占用、批内 first-insert-wins、key 派生初始化、flags | 哈希状态语义 + 批内顺序依赖 + 多输出 → L3；非矩阵状态/数据驱动控制流 → 非 L4 |
| `engram_gate_fusion` | VVFusion | 8 入 2 出；7 步融合：双路 RMSNorm、缩放点积门控、sigmoid、广播乘、因果扩张深度卷积、SiLU、残差；可选 conv_state | 多步纯向量融合 + 短卷积状态；无 Cube/attention/在线 softmax → L3（对比 `attention_residual` L4） |
| `grouped_matmul` | Contraction | 3 入 1 出；group_list(cumsum) 切 M 的分组 Matmul，E 专家堆叠权重 | CUBE 分组矩阵乘 + 变长分组 tiling → L3（对比 `grouped_matmul_swiglu_quant` L4） |
| `kv_cache_append` | Transform | 5 入 2 出；按 slot_mapping 乱序写入分页 KV cache [Blocks,Page,Hkv,D] | 四维分页布局 + 动态 slot scatter → L3 |
| `mhc_post_grad` | Attention | 5 入 4 出；超连接后处理反向梯度（x/h_res/h_out/h_post），混合 dtype | 多入多出矩阵/归约反向；无 attention softmax/在线分块 → L3 |
| `mhc_sinkhorn` | VVFusion | 1 入 1 出；[B,hc,hc] 方阵 Sinkhorn 迭代（首轮 row-softmax，再交替 row/col 归一，默认 20 步） | 迭代小方阵归一化 + 多轮依赖 → L3；非跨 chunk 序列/矩阵状态 → 非 L4/L5 |
| `moe_gating_top_k_softmax` | LayoutTransform | 2 入 3 出；softmax + topK + row_idx 展平索引重排 | 归约 + topK + 布局索引，多输出 → L3 |
| `moe_re_routing` | LayoutTransform | 3 入 4 出；按每 rank 专家 token 数重排 tokens，同步重排 per_token_scales | 数据相关路由/重排 + 多输出 + 复杂偏移计算 → L3 |
| `nms` | SortSelect | 2 入 1 出；分数排序 + 两两 IoU 矩阵 + 贪心抑制，输出长度可变 keep_indices | 排序/可变长输出/顺序贪心 → L3；非序列递推 → 非 L4 |
| `q4_0_dequant_matmul` | Contraction | 3 入 1 出；GGUF Q4_0 32 元素 block 解码 + block scale + Matmul | CUBE + 专用打包反量化；单 block 格式非多模式 MX → L3 |
| `quant_matmul` | Contraction | 6 入 1 出；int8 Matmul + per-tensor/per-channel/per-token scale/offset → fp16/bf16 | CUBE 量化矩阵乘 + 多量化粒度 → L3 |
| `roi_align` | FusedComposite | 2 入 1 出；ROI boxes 映射 + 每 bin 多点双线性采样 + avg pooling | 多维输出 bin 循环 + 采样池化融合 → L3（对比 `grid_sampler_3d` L2） |
| `scatter_block_update` | IndexGather | 3 入 1 出；[bn,bs,D] 块级 scatter 更新 | 多维块索引更新（固定 3D）→ L3 |
| `strided_slice` | LayoutTransform | 1 入 1 出；8 属性（begin/end/strides + 5 类 mask），0-8 维，负 stride/省略号/插轴/收缩 | 多维 layout/索引计算极复杂、策略多 → L3 |
| `top_k` | SortSelect | 1 入 2 出；沿 dim 取 k 个最大/最小并返回有序值 + 索引 | 选择 + 排序 + 双输出；不是单轴 argmax → L3（对比 `arg_max` L2） |
| `transpose` | LayoutTransform | 1 入 1 出；任意维 permute（≤8D） | 多维布局置换/多轴 tiling；实现短但非逐元素 → L3 |
| `unique` | SortSelect | 1 入 2 出；去重 + 可选 inverse，输出长度可变 | 排序/去重 + 可变长输出 → L3 |
| `weight_quant_batch_matmul` | Contraction | 5 入 1 出；int8 权重 + antiquantScale/Offset + bias 反量化 Matmul | CUBE + 权重反量化多输入 → L3 |

## L4 复杂算子（13）

| 算子 | category | 关键结构特征 | 边界要点 |
| --- | --- | --- | --- |
| `attention_residual` | FusedComposite | 4 入 1 出；RMSNorm + 伪查询深度打分 + 块轴 softmax + 加权求和 + 门控混合 | softmax over 深度块 + 多级融合 → L4（对比 `engram_gate_fusion` L3） |
| `dynamic_mx_quant` | Quantization | 1 入 2 出；axis/blocksize 分组 E8M0 共享尺度 + FP4/FP8 4 种目标格式、3 种舍入、1-7D、FP4 打包 | 复杂量化格式/打包/多模式 → L4（对比 `dynamic_quant` L2） |
| `fft_conv` | FusedComposite | 3 入 1 出；rfft(2L)×2 + 频域复数乘 + irfft + 截断 + 残差门控；仅 fp32 | 非原生 FFT 从零实现（实数 pack/unpack、混合基蝶形、位逆序、多级流水）→ L4；desc 残留「为何是 L5」与标签 L4 冲突，以 proto/目录 L4 为准（无矩阵状态/数据驱动控制流） |
| `flash_attention_score_grad_enhance` | FusedComposite | 8 入 3 出，14 属性；attention 反向 dq/dk/dv，复用 softmax_max/sum，TND/BSND/PA_BSND 布局/掩码 | Attention 反向 + 多布局/统计量复用 → L4 |
| `fused_causal_conv1d` | Convolution | 10 入 2 出，8 属性；变长序列因果 1D 卷积 + APC 缓存/conv_states + 残差 + 可选 silu + inplace | 变长 + cache 状态 + 残差/激活融合 → L4（对比 `aggregate_hidden` L3） |
| `gqa` | FusedComposite | 3 入 1 出；QK^T + softmax + PV，GQA 共享 KV head，is_causal | 标准 attention（CUBE+VEC + 因果掩码）→ L4 |
| `grouped_matmul_swiglu_quant` | FusedComposite | 4 入 2 出；MoE GMM + per-token/channel 反量化 + SwiGLU + 再量化 | CUBE + 多步 VEC 深度融合 + 量化 → L4（对比 `grouped_matmul` L3） |
| `linear_cross_entropy` | FusedComposite | 3 入 1 出；hidden@weight + 交叉熵；沿词表分块在线 softmax，不落盘 T×V logits | CUBE+VEC 在线归约深度流水 / 大矩阵不落盘 → L4 |
| `lstm` | FusedComposite | 2 入 3 出，8 属性；多层/双向/batch_first/dropout/projection 的 LSTM | 时间步状态递归 + 多层/多门 → L4 |
| `mla` | FusedComposite | 5 入 1 出；MLA（nope/rope 拆分）+ GQA/attention + v 与 k_nope 吸收 | attention 变体 + 多投影/吸收/布局 → L4 |
| `mla_prolog` | FusedComposite | 9 入 4 出；4 次 CUBE Matmul + 2 次 RMSNorm + 2 次 RoPE（MLA 前处理 8 步） | 多级 CUBE+VEC 融合 + 多输出 → L4 |
| `selective_scan` | FusedComposite | 7 入 1 出；Mamba S6：exp 离散化 + 时间维一阶递归（向量状态）+ 状态缩约 + 输出投影 + skip + SiLU 门控 | 时间维序列递归需 chunk/prefix scan → L4（状态是向量，非 L5 矩阵状态） |
| `sparse_flash_attention` | FusedComposite | 4 入 1 出；sparseIndices gather + 缩放点积 attention + softmax；GQA、Dk≠Dv、BSND/BNSD、causal | 稀疏索引 + attention 融合，单 KV 域/无 KL 反向 → L4（对比 `compressed_sparse_attention_core` L5） |

## L5 挑战级算子（5）

| 算子 | category | 关键结构特征 | 边界要点 |
| --- | --- | --- | --- |
| `compressed_sparse_attention_core` | FusedComposite | 5 入 1 出；压缩 KV 稀疏条目 + 128 滑窗 KV 联合读取；带 sink 的共享分母 softmax；块完成边界 / -1 padding | 多 KV 时间域联合 + 共享 sink/块边界 → L5 |
| `kimi_delta_attention` | FusedComposite | 6 入 2 出；QK L2 归一化 + 逐通道 exp 衰减 + rank-1 状态更新 + Q 读取输出与末态；状态 H [B,H,Dk,Dv] 跨 token 串行 | 矩阵状态跨 token 串行更新 + 末态输出 → L5（对比 `selective_scan` 向量状态 L4） |
| `lact_ttt_chunk` | FusedComposite | 7 入 4 出；chunk 级 TTT：SwiGLU 快权重 W1/W2/W3 apply+update（闭式梯度 + Muon 5 步 + 行 L2 归一），块间串行、chunk_size 属语义、fp32 精度 | 三矩阵状态跨块更新 + 多阶段 + 正确≠快 → L5 |
| `sparse_lightning_indexer_grad_kl_loss_enhance` | FusedComposite | 10 入 4 出，7 属性；目标 attention softmax(p) + indexer Softmax(ReLU(QK^T)·W)(p̂) + KL loss + dq_index/dk_index/dweights；top-k 稀疏索引、TND/BSND、sparse_mode=3 causal、无效索引忽略 | 稀疏索引反向 + KL + 多梯度融合 + 多布局/掩码 → L5 |
| `tensor_program_vm` | FusedComposite | 2 入 1 出；program [P,4] int32 + init_regs；8 指令 ISA，program 数据驱动译码与执行，指令间真依赖，饱和算术；需持久化解释器逼近硬件下界 | 数据驱动控制流/解释器 + 正确≠快 → L5 |

---

## 类别与等级分布（校准用）

| category | L1 | L2 | L3 | L4 | L5 |
| --- | --- | --- | --- | --- | --- |
| Elementwise | 2 | | | | |
| FusedComposite | | 4 | 3 | 11 | 5 |
| ScatterUpdate | | 2 | | | |
| Normalization | | 2 | | | |
| SortSelect | | 1 | 3 | | |
| Reduction | | 1 | | | |
| NumericalStable | | 1 | | | |
| IndexGather | | 1 | 1 | | |
| Broadcast | | 1 | | | |
| Contraction | | | 8 | | |
| LayoutTransform | | | 4 | | |
| VVFusion | | | 2 | | |
| Convolution | | | 2 | 1 | |
| Transform | | | 1 | | |
| Index | | | 1 | | |
| HashTable | | | 1 | | |
| Attention | | | 1 | | |
| Quantization | | | | 1 | |

## 易错边界速查

| 易混对 | 判定依据 | 结论 |
| --- | --- | --- |
| `exp`/`swi_glu` vs `softmax`/`rms_norm` | 是否引入沿轴归约 | L1 vs L2 |
| `arg_max` vs `top_k`/`unique`/`nms` | 单轴 argmax vs k 排序/去重/贪心 + 可变长输出 | L2 vs L3 |
| `grid_sampler_3d` vs `roi_align` | 单点查表插值 vs 每输出 bin 多点采样 + avg pooling | L2 vs L3 |
| `apply_rotary_pos_emb` vs `engram_gate_fusion` | 全逐元素/广播 vs 7 步异构向量融合 + 短卷积状态 | L2 vs L3 |
| `dynamic_quant` vs `dynamic_mx_quant` | row max/round vs E8M0 分组 + FP4/FP8 打包 + 多模式 | L2 vs L4 |
| `grouped_matmul` vs `grouped_matmul_swiglu_quant` | 纯分组 Matmul vs GMM + 反量化 + SwiGLU + 再量化深度融合 | L3 vs L4 |
| `aggregate_hidden` vs `fused_causal_conv1d` | 固定窗口 1D 因果卷积 vs 变长 + APC 缓存 + 残差/激活融合 | L3 vs L4 |
| `engram_gate_fusion` vs `attention_residual` | 纯向量多步融合 vs RMSNorm + 块轴 softmax + 加权求和 | L3 vs L4 |
| `mhc_sinkhorn` vs `lact_ttt_chunk` | 逐 batch 小方阵 20 次迭代 vs 跨块更新三矩阵快权重 + 梯度/Muon | L3 vs L5 |
| `sparse_flash_attention` vs `compressed_sparse_attention_core` | 单 KV 域稀疏索引 attention vs 压缩+滑窗双域共享 sink/块边界 | L4 vs L5 |
| `selective_scan` vs `kimi_delta_attention` | 向量状态递推 vs 矩阵状态 rank-1 更新 + 末态 | L4 vs L5 |
| `fft_conv` | 非原生 FFT 但无跨块矩阵状态/数据驱动控制流（标签 L4；desc 文案冲突） | L4 |
