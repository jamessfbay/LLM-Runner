# 一个人或一个 AI 如何管理工程 Agent 团队

目标是让负责人指定仓库、任务、预算和验收规则，日常排队、执行、验证和失败分析由系统完成。负责人只需处理权限不足、证据冲突、预算用尽和发布审批。当前已分别验证只读宿主调用、离线评测和合成发布流程。真实修复的配对采集及无人值守生产运行仍待接入。

## 八个项目的职责

| 项目 | 复用的本地能力 | 与 Runner 的边界 |
| --- | --- | --- |
| NOX | Rust 工程集成程序、共享契约、定时扫描、PostgreSQL 恢复、独立签名验证 | 请求规划建议，协调学习与发布。保留恢复日志和签名校验 |
| CTOLoopRust | 任务队列、租约、独立工作树、验证、PR、失败发现和脱敏导出 | 掌管代码写入、分支、实际生效策略。现有 Runner 适配器只允许 review 和 diagnosis |
| LLM-Runner | 只读模型调用、团队并发、预算、持久化回执、离线重评 | 提供建议和可核对的执行记录，检查冻结样本是否齐全。验收由独立 CI 给出 |
| LLM-MemShare | 授权、版本化读取、交接租约、撤权 | 每次使用共享经验前重新授权，禁止从 Runner 历史绕过撤权 |
| LLM-CLAW | 提取工程证据，核对原文、引用位置和摘要 | 提供可追溯依据。模型总结单独标记 |
| LLM-KG | 按运行隔离入库和检索 | 返回有作用域的证据引用，跨项目使用另行授权 |
| LLM-KEE | 根据失败生成待评审候选，记录晋级和回滚经验 | 仅生成建议与草稿，不能改线上策略 |
| PERFITRSI | 注册、快照、配对实验、审批、灰度、晋级和回滚 | 独立评估方提交签名结果，宿主回读确认。Runner 不持有发布权限 |

本地对照入口为同级目录下的 `NOX/docs/SYSTEM_BLUEPRINT.md`、`NOX/integrations/engineering/{README.md,OPERATIONS.md,src/evidence.rs}`、`CTOLoopRust/src/{agent.rs,rsi.rs,rsi/driver.rs}` 和 `CTOLoopRust/PERFITRSI.md`。部分集成代码尚在本地工作树，复现前要核对代码与二进制来源。

## 七、下一阶段最值得优化的方向

| 顺序 | 先交付什么 | 验收条件 |
| --- | --- | --- |
| P0.1 | 固定八仓版本，独立构建兼容的 RSI。把下方两组联调接入跨仓 CI | 干净检出可重建，保存提交号、构建摘要和契约版本。版本不符在创建实验前失败 |
| P0.2 | 从一个仓库、一类修复停滞开始，接入独立 CI 与费用记录。复用 CTOLoopRust 的队列、工作树和 PR | 每个冻结样本双臂齐全，证据和来源可追溯。缺成本、缺验收、版本错配或整题消失均阻止送审 |
| P0.3 | 只读影子评测，先比较同一模型、预算和检出下的两种修复策略 | 公布通过率、改善与退步数、每个验收成功任务的成本、P95、违规和人工接管率。按事先约定的规则送审 |
| P1.1 | 按任务引用共享经验，执行前经 NOX recall 重查 MemShare 授权、版本、证据和当前策略 | 撤权、回滚或版本变化后下一次使用被拒绝，包括恢复任务和历史缓存。撤权与已上线策略的回滚分开处理 |
| P1.2 | 宿主按任务显式选择单调用或团队，按配额调并发，按租约派发远端 Worker | 重启、超时或租约丢失时不重复付费，结果不确定则暂停核对。旧的单调用任务预算保持不变 |
| P2 | 对队列、持久化、网关、验证、SSE 分段计时，按瓶颈优化 | 相同任务、调用数、完整同步和验收条件下比较至少三轮。再挑战单候选 P50 低于 10 ms |

**交付路径**由 CTOLoopRust 领取任务并准备隔离工作树，Runner 做诊断或评审，宿主执行修改和独立验证，按仓库规则交付 PR。多文件补丁先在宿主检查基点、路径、冲突、测试和回退。Runner 的任务 DAG 用于一次执行内的依赖，无需再建项目级 Backlog。

**学习路径**从 CTOLoopRust 的 `learning-queue` 和 `learning-event` 开始。NOX 经 MemShare 交接，调用 CLAW、KG、KEE 形成候选，再由 PERFITRSI 负责实验与审批。当前 `ctoloop-repair/v1` 只允许受限调整 `max_iterations` 或 `replan_after_stalls`。提示词、角色、技能演进需要单独的策略契约和回归集。确认晋级后才能发布共享经验，回滚只保留草稿。

## 本轮可用的两个工具

### 1. 从一次调用导出脱敏回执

```sh
target/debug/llm-runner --config "$RUNNER_CONFIG" evidence < original-request.json
# WAL 部署在 evidence 前追加 --store wal
```

输入为原始 `llm-runner/v1` 请求。只读核对作用域、请求与部署绑定、完成状态、结构化输出摘要和已启用的 schema 校验。缺失、未完成、请求变化或摘要不符时失败。无须访问模型。请在宿主内部处理原始请求，避免将提示词写入共享存储。

输出 `llm-runner.execution/v1` 包含 `receipt_key`、`binding`、`receipt_sha256`、`output_sha256`、`usage_tokens` 和 `schema_checked`。用宿主的 `runner_binding` 关联执行，另核对范围与请求 ID。CTOLoopRust 的 `output_sha256` 覆盖命令响应文本，Runner 的同名字段仅覆盖结构化输出，两者不可直接比较。缺失用量保留 null。摘要用于一致性核对，不能代替独立签名、费用凭证或验收。

### 2. 防止配对评测漏掉困难任务

独立评估方在运行两组策略**之前**保存清单原始字节及其 SHA-256。每个 `input_sha256` 应覆盖固定任务内容、代码版本、验证器、模型和预算。实验字段包括 epoch、snapshot、kind、baseline、candidate。样本与提交格式见 [可运行示例](tests/engineering.py)。

```json
{
  "schema": "llm-runner.repair-cohort/v1",
  "tenant": "example", "project": "repair", "repository": "example/repair",
  "experiment": {"epoch":"trial","snapshot":"s1","kind":"replay","baseline":"old","candidate":"new"},
  "cases": [{"case_id":"issue-1","input_sha256":"<替换为小写 64 位摘要>"}]
}
```

评估方提供 `batch.json`，包含事先保存的 `manifest_sha256`、同一份 `experiment` 和 `rows`。每行含 case_id、input_sha256、arm 和 result。每题必须恰有 baseline 与 candidate 各一条。result 沿用 NOX 的九个必填字段，详见 [Rust 类型](src/bin/runner-pairs.rs)。原始日志和提示词不得放进 ID 或结果。

```sh
target/debug/runner-pairs --manifest cohort.json --expect-sha256 "$FROZEN_SHA256" \
  --nox-bin ../NOX/integrations/engineering/target/debug/nox-engineering \
  --nox-config "$NOX_CONFIG" < batch.json > unsigned-panel.json 2> audit.log
```

只允许部署方指定程序和配置。命令仅运行 `prepare`，不继承环境凭据。成功时 stdout 原样返回未签名的 `nox.paired/v1`，stderr 记录清单和面板的字节摘要。消费方应先检查退出码。仅支持 replay、shadow，灰度 observed 由实际宿主采集。每份输入上限 16 MiB。

Runner 是可选的前置检查。固定版本的 NOX stage 另行强制核对预存清单、独立 CI 签名、宿主回执、账单和来源唯一性。生产仍需独立管理密钥和只读清单目录，限制 CTOLoop 直接提交权限。切勿从事后结果重新生成预期清单。已知失败保留在分母中，无法确认的结果阻止整批送审。每个成功任务成本等于该组总实际费用除以成功数，零成功时标为不可用。

## 验证和复现

优先使用[固定八仓版本及部署检查](bench/engineering.md)，不要混用分叉工作树和旧程序。KEE 两个真实代码版本的五项回放从 4/5 提升到 5/5，无退步。这是一处缺陷的回归验证，不能等同于五项真实模型修复。160 对合成观测仅验证流程。

同级项目按 NOX 的工程集成说明准备依赖和本地二进制。使用 Node 22、Python 3.11+、支持 Ed25519 的 OpenSSL、Rust 1.89+ 和已缓存 postgres:16-alpine 的 Docker。宿主冒烟测试另需 CTOLoopRust 的 debug 程序。

```sh
cargo build --locked --bins
cargo test --locked
(cd ../NOX/integrations/engineering && cargo build --locked && cargo test --workspace --locked)
python3 tests/hosts.py
python3 tests/engineering.py
```

本机 PERFITRSI 默认构建为 0.15.0，CTOLoopRust 的版本检查固定为 0.13.0。以下命令在 Runner 的 target 内隔离构建宿主指定版本，保留已安装程序和宿主检查。启用 0.15.0 前需单独验证其运行契约、数据库迁移和回滚。

```sh
set -eo pipefail
pin=$(mktemp -d "$PWD/target/perfit-013.XXXXXXXX")
git -C ../PERFITRSI archive cf5418f89fa2d00e7e61a6c323d5ffcb954cdf2f | tar -xf - -C "$pin"
(cd "$pin" && cargo build --locked --release --bin rsi)
python3 tests/engineering.py --system --rsi-bin "$pin/target/release/rsi"
```

本地验证覆盖两条独立路径。模拟网关验证 NOX 建议和 CTOLoopRust 评审、重复请求与脱敏回执。八仓测试复用 NOX 合成失败场景，在测试进程中插入 Runner 清单检查，逐项比较 NOX 原生输出，保留原来的签名、审批、灰度、晋级、撤权、回滚及 PostgreSQL 恢复检查。两次场景各含 replay、shadow 各 40 对，共 160 对合成观测。未调用商业模型、真实 GitHub 或生产审批。

[已有模拟网关数据](bench/commander-recheck.jsonl)中，完整同步下单任务单候选 P50 为 29.48 ms，四候选为 41.82 ms，八任务并发四候选为 48.93 任务/秒、P95 为 228.77 ms。它们仅是执行层对照，尚无真实跨项目修复成功率、成本降幅或端到端加速结论。
