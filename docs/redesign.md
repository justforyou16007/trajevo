# Paseo / Harbor 架构

1. 宿主分析：读取 prompt 与本地/远程资料，保存场景指导、feedback、选定业务素材和适用时的私有原题文本。Paseo 原生会话在宿主运行，不启动分析容器。
2. 持久作者：每个场景的作者容器接收指导、feedback 和业务素材，持续生成、修订可独立重建的 Harbor 任务包。工作区和 home 挂载到宿主保存。
3. 提交验收：宿主检查来源和私有材料、冻结任务；Harbor 在独立环境运行 oracle、nop、真实 solver 和 verifier。程序检查或 RewardKit rubric 通过原生验证器执行，报告返回作者继续修订。
4. 真实轨迹导出：参考解通过、nop 严格失败、solver 严格通过后，检查模型记录完整性、泄漏和重复情况，再导出完整求解轨迹及 SFT 切片。作者会话和参考解不作为 solver 轨迹导出。

Paseo 公开 CLI、Harbor JobConfig 与 Gateway 是适配边界。宿主复用外部 Paseo daemon，容器继续使用原生 Paseo；不封装 SDK bridge、复制宿主网页资源或接管个人服务。TrajEvo 不保留旧的执行器、会话服务或通用 CLI args 模板。
作者输入统一为 request.json、feedback.md 和选定材料。代码负责可核验的提交契约，Agent 决定内部工作方式。
提交报告区分 invalid、rejected、accepted 和 infrastructure_error。格式错误不占额度；基础设施错误暂停生产，恢复同一不可变修订与已完成的 Harbor 证据，不当作模型失败或另买一次求解。
生产策略只包含显式预算、来源隔离、严格通过和训练上下文质量，不预设数据集或强制采样难度窗。

复杂任务能力由 Harbor 原生格式提供；各模型服务对 Responses、ACP、MCP、judge 的兼容性仍需实际验证，不能由架构图保证。
