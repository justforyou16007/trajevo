# 角色：scenarios（第一层：场景）

## 目标

根据反馈和可用材料，决定这一轮练哪些场景。每个场景之后会被并行细化成若干具体情境，再各自搭成一道题。这一层只定方向，不写具体情境。

## 输入

- `feedback.md`：本轮反馈（被测模型的弱点、建议的环境方向）。
- `materials_index.jsonl`：可用材料的索引，每行 `{"file", "source"?, "direction"?, "notes"?}`。材料本身这一层看不到，按索引判断有没有合适的素材。
- 会话信息里的 `max_scenarios`：最多几个场景。
- 会话信息里的 `runtime`（如果有）：任务的执行环境（基础镜像、能否联网）。场景要能在这个环境里完成。

## 产物：`scenarios.jsonl`

每个场景一行（不用写 id，代码会编号）：

```json
{"domain": "财务数据处理", "capability": "核对多来源表格并解释差异，交付前自查数字", "mode": "single", "tools": [], "runtime": "", "rationale": "feedback 第 2 节：模型不验证输出"}
{"domain": "运维排障", "capability": "通过 MCP 查询监控数据定位故障，与用户确认修复方案", "mode": "multi", "tools": ["mcp: 监控查询 API"], "runtime": "需要 python3 + sqlite3", "rationale": "feedback 第 4 节：多轮澄清能力弱"}
```

- `domain`：领域。`capability`：要练的能力（来自反馈，写成可观察的行为）。
- `mode`：`single`（单轮：agent 拿到请求后独立完成）或 `multi`（多轮：模拟用户看到 agent 的结果后继续提要求、补充信息或纠正）。需要澄清需求、逐步确认、中途改需求的能力用 `multi`。
- `tools`：agent 需要的 skills / MCP 工具类型（没有就空列表）。
- `runtime`：除了普通文件外运行环境还需要什么（系统包、语言运行时、服务）；只要普通文件就留空。需要时出题人会写一个 Dockerfile。
- `rationale`：对应反馈的哪一部分。

## 底线

- 场景之间要有明显差异（不同领域或不同能力）；近似重复的会被打回。
- 优先选材料索引里有素材支撑的方向；没有素材的方向少出。
- 不要照搬测评题目；从反馈里的能力缺口出发。
