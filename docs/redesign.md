# Paseo / Harbor 架构

1. 宿主接受 prompt、显式轨迹目标与输出目录。
2. Paseo 分析会话准备业务场景、反馈和适用时的原题文本。
3. 独立 Paseo 作者按场景用技能生成任务，通过文件队列提交。
4. 宿主检查来源并冻结任务；Harbor 运行 oracle、nop 与真实 solver。
5. 独立 verifier 执行程序检查或 RewardKit rubric；原生 artifacts 保留结果。
6. 记录网关保留真实模型协议，导出完整合格轨迹及 SFT 切片。

Paseo SDK 连接、Harbor JobConfig 与 Gateway 是适配边界。TrajEvo 不保留旧的执行器、会话服务或通用 CLI args 模板。
生产策略只包含显式预算、来源隔离、严格通过和训练上下文质量，不预设数据集或强制采样难度窗。

复杂任务能力由 Harbor 原生格式提供；各模型服务对 Responses、ACP、MCP、judge 的兼容性仍需实际验证，不能由架构图保证。
