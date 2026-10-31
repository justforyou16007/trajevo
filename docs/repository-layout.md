# 输入、输出与恢复运行

以下均以启动命令的工作目录为基准；默认配置假定从仓库根目录执行。

```text
configs/
  default.yaml               主配置，可直接编辑使用
  exec.example.yaml          执行配置模板
  exec.yaml                  从模板复制的本地配置，Git 忽略
prompts/author.md             作者会话模板
skills/                      角色技能与执行组件
runs/demo/                   CLI --out 指定的输出目录
  feedback.md                当前反馈
  inputs.json                原始请求、执行目录、原题查重适用范围与库摘要
  benchmark_texts/            适用时的宿主查重文本
  feedback.runs/<attempt>/    分次反馈副本、日志与结果
  data.json                  本次生成记录与反馈摘要
  scenarios/sNN/
    work/                    持久作者工作区：tasks、materials、reports
    rounds/<task>/rN/         提交快照、校准与求解证据
    session/                 作者提示与会话日志
    state.json               接受状态、任务预算与有效轨迹计数
  export/
    tasks/<scenario-task>/   接受的完整任务源文件
    sft.jsonl                合格训练条目
    rollouts.jsonl           已评分的校准尝试，含失败尝试
    stats.json               任务与校准统计
    summary.json             导出数量、目标是否达成、缺口与过滤统计
    pairs.jsonl              可选偏好对
```

## 一次生成与恢复

一个 `--out` 目录对应一次“场景→出题→校准→导出”，没有额外的迭代目录或编号。

```bash
trajevo feedback --config configs/default.yaml --prompt "datasets/" --out runs/demo
trajevo data --config configs/default.yaml --out runs/demo
trajevo data --config configs/default.yaml --out runs/demo --resume
```

首次启动允许已准备的 feedback.md/inputs.json 和预先复制到 work/tasks 的任务；有运行记录或生成状态时不会隐式续跑。已有手写 feedback.md 但没有 inputs.json 时不会覆盖；可把该文件路径写进 --prompt，使用新的 --out 来准备。
恢复必须存在有效 data.json，反馈、场景选择及 inputs.json 须与原记录一致，原题库摘要必须匹配；保留此前的 --scenarios 参数。
缺少反馈时，恢复不会重新生成它。原有任务、校准结果及执行缓存会复用，达到轨迹目标的工作不会重新购买求解。

启动新工作时指定新的 --out 目录，反馈、查重库和生成产物自动保存在该目录内；配置文件不指定这些输出路径。
更换模型、原题库或数据版本时也应使用新目录；恢复只核对反馈与场景，尚不校验所有配置和外部输入。
不提供旧迭代目录的自动迁移。任务里的 r0/r1 仍表示同一道题的校准/修订轮次。

## 反馈与原题

feedback 根据 --prompt 准备 --out 目录下的 feedback.md、inputs.json，以及有评测原题时的 benchmark_texts/ 查重库。
CLI 结果中的 out、feedback、benchmark_texts、n_task_texts 分别表示输出根目录、反馈路径、查重库路径和本次提取的题面数量；两项检查通过才发布。
成功时发布产物，逐次请求、反馈、references.json、原题文本和日志保存在 feedback.runs/<attempt>/；检查失败不替换已有产物。data 已开始的目录不允许重新发布反馈。
评测结果、历史统计等路径写入 --prompt；它们是输入，不是本项目的导出。

benchmark_texts/ 每个 txt 视为一个原题文本，递归扫描目录。若该目录含多个数据集或版本，都会参与检查。
不在程序中固定数据集名称，也不根据文件数推断官方任务数或覆盖范围。原题库与反馈放在同一输出目录，但仅供宿主使用：作者只挂载本场景 work/，做题模型只接收任务公开文件，不挂载整个输出目录。

## 目标、统计与保存

hub.target_trajectories 控制全局合格 SFT 行数。summary.json 包含 target_trajectories、available_trajectories、
n_sft、remaining_trajectories、target_reached。并发可能产生额外有效记录，最终 SFT 按目标截取，原始尝试和任务源文件继续保留。
scenarios 列出各业务场景的 expected_trajectories、available_trajectories、最终 n_sft、remaining_trajectories 和 over_expected。
场景软预期来自反馈中的可选 expected_trajectories，未指定时按总量均分；最终导出优先满足分布，允许其他场景补缺，单独报告 scenario_expectations_reached。
预算耗尽导致目标未满足时，保留已生成结果，data 返回退出码 1。目标设为 null 时，改用每个场景的接受任务数目标。

stats.json 和 summary.json 描述任务生产及 solver 校准，不是目标评测的正式成绩。训练 student 和正式评测由外部流程执行；
可以将实际评测结果作为下一批反馈输入。CLI 费用字段是估算，超时调用可能仍有费用。

临时文件默认使用系统临时目录下的 trajevo-sandbox / trajevo-exec 等工作区；容器停止后不会删除持久的作者工作区、任务快照和导出。
环境源码、初始数据、各尝试的运行后状态及再次拓展方式见 [环境保存与复用](environments.md)。
