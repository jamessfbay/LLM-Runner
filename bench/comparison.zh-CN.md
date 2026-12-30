# Alma、Orca 与 LLM-Runner 的功能和性能对比

2026-12-29 · LLM-Runner [ed42bd6](https://github.com/jamessfbay/LLM-Runner/commit/ed42bd6238cab577d9ea345c9eef9eeaf00e5627)

如果一个人或一个 AI 要反复提交目标、筛选多个候选并根据评审结果自动修改，LLM-Runner 的现有流程可以直接使用。若目标是让多人同时改不同目录并整合代码，优先考察 Alma Legion。若需要集中管理跨机器会话、工具权限和凭据，优先考察 Orca。

该表保留上述发布版本的测量边界。后续的 [Commander 模式](../COMMANDER.md) 增加了任务依赖、容器编译验收、基于历史结果的选人，以及固定名单内按容量派发的 Worker 池。下表的性能数据未包含这些可选阶段。

## 功能对比

Alma 指 alma.now，Orca 指 Orca Agent Engine。外部项目按公开文档描述，具体能力可能受版本、部署方式和模型后端限制。LLM-Runner 按当前代码和集成测试描述。

| 需求 | Alma | Orca | LLM-Runner |
| --- | --- | --- | --- |
| 无桌面运行 | [Linux 服务端](https://alma.now/docs/guide/server)支持终端、定时任务和 MCP | [自托管服务](https://github.com/orca-ae/orca-agent-engine)提供 API、SDK 和 CLI | 本地 Rust 服务，CLI、HTTP、MCP stdio。监听限回环地址 |
| 一人管理团队 | [Legion](https://alma.now/docs/features/legion) 支持接力、分区并行、竞赛和逐步检查 | [会话运行器](https://github.com/orca-ae/orca-agent-engine/blob/main/docs/managed-agents/services/session-runner.md)支持协调者委派、并发上限和子任务事件 | 可选规划，一轮并行产生 1–32 份完整候选，按成员指定模型或网关 |
| 验收与迭代 | 评审可退回，支持运行验收命令，首次计划需要确认 | 通过会话事件、工具确认和调用方策略组织验收 | Schema 和规则排序，评审可否决，失败项和反馈传到下一轮。可选独立令牌批准最终结果 |
| 执行与隔离 | Legion 可约定每成员独立 worktree | [多种沙箱和远程环境](https://github.com/orca-ae/orca-agent-engine/blob/main/docs/managed-agents/architecture.md)，网关管理凭据 | 默认只读约定，可选无外网、非特权 Docker 临时工作区。只保留结构化结果，无自动代码合并 |
| 状态与记忆 | [语义检索](https://alma.now/docs/features/)和[定时任务](https://alma.now/docs/features/scheduled-tasks) | 会话事件流、持久化文件和记忆资源 | SQLite 队列、轮次检查点、可续读 SSE，显式引用一个已成功任务的结果 |
| 预算与审批 | 团队预算、时限，超支暂停 | [策略和计费](https://github.com/orca-ae/orca-agent-engine/blob/main/docs/managed-agents/guardrails.md)可覆盖会话、子 Agent 或用户，依后端而异 | 每任务轮数、调用次数、固定费率估算与 Token 预留。硬性 Token 限制需网关执行，最终审批不拦截工具调用 |
| 扩展到多台机器 | 可部署服务器，未验证 Legion 在纯服务端的功能覆盖 | 环境 Worker 主动连接注册服务，按会话运行 | 单调度器，可静态指定远端 HTTPS 后端，尚无动态 Worker 注册、租约或故障转移 |

[本项目操作手册](../TEAM.md) · [自动迭代实现](../src/team/workflow.rs) · [恢复、审批和隔离测试](../tests/team.py)

## 性能对比

### 外部参考

同一台 Apple M1 Pro 上的本地模拟调用。Orca 是仓库已有的默认配置记录，LLM-Runner 是本次发布前复测。两者均从客户端观察 SSE 完成事件，但会话生命周期、存储和事件传输方式不同。

| 路径 | P50 | P95 | 每秒完成数 |
| --- | ---: | ---: | ---: |
| Alma | 未测 | 未测 | 未测 |
| [Orca 980c2c6](README.md#measurement-boundaries)，预热会话，100 轮 | 504.25 ms | 521.51 ms | 1.89 |
| [LLM-Runner](team-recheck.jsonl)，每次新建单候选任务，100 个任务 | 31.31 ms | 40.02 ms | 31.10 |

Orca 该版本的 [PostgreSQL 事件读取默认间隔为 500 ms](https://github.com/orca-ae/orca-agent-engine/blob/980c2c68cbf7a2b72b796c4c71f737b36853cb94/packages/transcript-store/src/postgres-store.ts#L27)，会直接影响客户端看到结果的时间。此处无法据此推断语言效率、调优后的系统差距或真实模型推理速度。当前机器没有可用的同口径 Alma 基准。

### 本项目复测

每行独立运行 100 个任务，使用 release、WAL/full、8 个共享执行槽。计时从提交开始，包含排队、回执、评分、事件传输和 SSE 结束。括号内为[此前三轮各 100 个任务的中位数](team-speed.md)，用于观察波动。

| 工作负载 | P50，毫秒 | P95，毫秒 | 任务/秒 |
| --- | ---: | ---: | ---: |
| 单候选 | 31.31（33.01） | 40.02（39.92） | 31.10（30.05） |
| 四候选竞赛 | 41.37（43.67） | 50.80（56.15） | 23.59（22.30） |
| 四候选竞赛，8 个任务并发 | 159.28（166.59） | 208.25（223.00） | 48.93（47.96） |
| 规划一次、两轮各两份候选和一次评审，共 7 次调用 | 104.15（106.26） | 131.41（121.28） | 9.37（9.31） |

四候选任务从单任务运行改为 8 个任务并发后，吞吐约为原来的 2.07 倍，P95 也升至约 4.10 倍。交互式任务应控制同时运行的任务数。批处理可以在尾延迟允许的范围内提高并发。

### 同条件对照，四个候选串行与并行

固定一项在途任务、四个候选、同一模拟网关、WAL/full 和相同评分规则，仅调整 `--max-in-flight`。两种设置交替先后顺序，各跑 3 轮，每轮 100 个任务，逐列取中位数。每个任务都完成四次调用，未通过减少候选数量省时。

| 后端执行槽 | P50 | P95 | 任务/秒 |
| --- | ---: | ---: | ---: |
| 1，串行 | 70.00 ms | 83.01 ms | 13.96 |
| 4，并行 | 42.64 ms | 51.60 ms | 23.16 |

并行后 P50 降低 39.1%，P95 降低 37.8%，吞吐提高 65.9%。这组数据支持在有足够网关配额时优先并行执行候选。真实模型的限流、费用、输出质量与首次通过率需另测。见[六轮原始数据](team-slots.jsonl)。

### 评测流程的独立对照

[同项目版本对照](eval-speed.md)中，64 次全新评测、8 并发的 CLI 耗时从 881.23 ms 降到 237.64 ms，常驻 HTTP 为 221.60 ms。8 项 Docker 脚本测试的旧版 CLI 为 2.670 s，新版开启容器池为 2.716 s，该组没有加速。

[此前与 Harbor 0.32.0 的独立测试](harbor.md)使用相同回声任务和脚本，4 项并发 Docker 评分分别耗时 5.413 s 和 1.157 s（当时的 Runner）。这是整批 CLI 耗时，不能与上面的 SSE 单任务时延混排。

## 复现本项目数据

在仓库根目录运行以下命令。测试需要本机回环通信，无需模型密钥。

```sh
cargo build --release --locked --bins --example mock_gateway
python3 bench/team_speed.py --samples 100 --repeat 1
python3 bench/team_speed.py --compare-slots --samples 100 --repeat 3
```

[复测数据](team-recheck.jsonl)由新增对照开关前的脚本生成，使用默认 8 个执行槽。更新后的脚本会额外输出 `slots`。查看[测试代码](team_speed.py)和[完整三轮报告](team-speed.md)。

## 七、下一阶段最值得优化的方向

优先复用 CTOLoopRust 的任务队列、工作树和交付流程。P0 先解决宿主与 PERFITRSI 的版本匹配，冻结真实任务和独立验收条件，统计退步和每次成功修复成本。P1 接入可撤销的经验引用与按预算派发的 Worker。P2 在相同持久化条件下优化调度和 SSE 时延。

[八个项目的职责、验收条件与复现步骤](../ECOSYSTEM.zh-CN.md)

[完整同步三轮复测](engineering.md)：单候选 P50 中位数 31.622 ms，四候选 42.680 ms，八并发四候选 50.11 任务/秒、P95 中位数 210.942 ms。该本地模拟对照没有使用远程 Worker 池，不能将波动归因于新调度逻辑。
