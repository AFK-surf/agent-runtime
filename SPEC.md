# Agent Runtime 架构与行为规范（SPEC v1）

> 本文定义纯 Pion 实现的 `agent-runtime` 行为契约。运行时以事件溯源实现崩溃恢复，支持独立运行和宿主集成。宿主负责账号池、额度、调度、本地 MCP 服务与进程热交接。
>
> 本文中的契约编号（如 `[PERSIST-01]`、`[HOST-01]`）同时作为实现、测试与独立审查的唯一语义入口。

---

## 1. 目标、定位与架构红线

### 1.1 第一性原理目标
运行时直接管理模型请求、工具执行与会话状态，保证以下四项行为。
1. **持久事实与崩溃不重放**：进程被杀、机器断电、宿主升级重启后，状态精确可还原，绝不静默重复执行有副作用的工具；
2. **Prompt Cache 稳定与可控上下文交接**：已发送的 generation 前缀只追加不改写；基于真实 API Token Anchor 做独立摘要/交接与无文档安全降级；
3. **非阻塞工具并发与实时插话/取消**：统一 `auto-wait` 语义让长耗时命令后台运行不阻塞决策；运行中插话即时唤醒、取消秒级中断上游流并回收进程组；
4. **宿主集成**：复用宿主的账号、OAuth、借号、额度、调度和本地 MCP 服务。通过统一的结构化协议和进程托管器实现双向热交接，无需额外代理、逐供应商解析 stdout、正则推断错误或子任务钩子。

### 1.2 七条不可违背的架构红线
- `[CORE-01]` **Event 是会话持久事实的唯一来源（SSOT）**：`SessionState`、执行概览、Provider transcript 均为纯派生投影，不引入第二事实源。
- `[CORE-02]` **单会话单写者**：任意时刻每个 session 最多存在一个 event 写者（per-session 排他锁）；不同 session 彼此完全并发隔离。
- `[CORE-03]` **四段纯计算与副作用严格分离**：`fold`、`decide`、`project`、`tool_fold` 全部为确定性纯函数，不读系统时钟、环境变量、网络或文件系统。
- `[CORE-04]` **已发 Generation 前缀不可改写**：同一 generation 内已提交给模型的消息序列只能追加，不得删除、重排或事后回填，确保 Prompt Cache 稳定。
- `[CORE-05]` **不重放未知副作用**：已落盘但未落盘结果的外部调用，崩溃恢复时一律记为「执行中断，结果未知」，绝不自动重跑；HTTP 400 永不盲重试。
- `[CORE-06]` **可恢复即继续**：只要还能构造合法模型请求，格式/顺序/工具/摘要异常都以持久事件告知模型继续执行，不无故锁死会话。
- `[CORE-07]` **复用宿主基础设施**：账号存储、OAuth 刷新、跨站借号、额度采样、调度、Chat 投递、Vault 与第三方托管 MCP 全部归宿主独占；Runtime 只做执行内核、协议网关、本地工具与 MCP 客户端。

---

## 2. 技术栈、代码归属与包边界

### 2.1 技术栈与已核实的 Pion 底座
采用 **100% 纯 Pion** 实现（零 LLVM、2–5s 增量编译、原生跨 macOS/Linux/Windows 5 端单二进制，纯核可用 `pionc extract-lean` 提取）。

基于 `AFK-surf/pion` 与 `AFK-surf/pion-packages` 现行源码核实，底座复用清单如下：

| 能力需求 | 核实可用的现成底座 | 备注与薄封装 |
|---|---|---|
| 原子落盘与文件锁 | `std/fs` (`fs::sync`, `fs::try_lock`, `fs::open_append`, `fs::seek`, `fs::rename`, `fs::create_new`) | POSIX `flock` + Windows `LockFileEx` 已内置 |
| 子进程与进程组回收 | `std/proc` (`SpawnOptions { new_process_group, kill_group_on_reap, clear_env, env_set }`, `pid_signal`, `pid_terminate`, `pid_wait_exit`) | 天然支持 `shell.run` 独立进程组与取消杀整组 |
| 可中断 HTTPS/SSE/WS 与 Unix Socket | `std/dial` + `std/net` + `pion-packages/{tls13,webpki_roots,http1,sse,websocket,url}` | TLS 1.3 在非阻塞 TCP 上运行，默认使用 Mozilla 根证书，按线程惰性加载并缓存。`SSL_CERT_FILE` 可追加 PEM 格式的 CA，按路径缓存。 |
| 段压缩 | `pion-packages/zstd`（`ZstdCompressor`、`decompress_with_limits`） | 采用 **RFC 8878 多独立帧 `.jsonl.zst`**（每帧最多 1 MiB 未压缩数据，level 3 + xxHash64 校验），标准 `zstd -d` 100% 兼容，同时将压缩/解压峰值内存压在 `< 16 MiB` 内 |
| 编解码与检索 | `pion-packages/{json,uuid,crypto,base64,glob,regex}` | 含 ULID（`uuid`）、SHA-256（`crypto`）、`.gitignore` 语义（`glob`） |

### 2.2 仓库与包分层（`[EMBED-01]`）
`AFK-surf/agent-runtime` 独立于宿主仓库，CI 限时 3 分钟。各宿主可复用以下核心包。

```text
AFK-surf/agent-runtime/
├── packages/
│   ├── agent_core/        # 零 IO、零 World 纯计算核（确定性）
│   │   ├── event_id.pion      # 16 位 event_id（Verhoeff + session-bound SHA-256）
│   │   ├── events.pion        # SessionEvent schema 与纯内存逐级 migration
│   │   ├── state.pion         # SessionState、纯 fold 与 snapshot migration
│   │   ├── decision.pion      # Decision 枚举、纯 decide() 与 outstanding 聚合
│   │   ├── projection.pion    # generation → provider transcript 纯投影
│   │   ├── context.pion       # token 增量估算、安全原文切分与摘要材料构建
│   │   ├── tool_contract.pion # 固定 call 解析、ToolVersion 变更检测、纯工具兼容
│   │   └── protocol.pion      # 中性模型词汇、宿主 NDJSON 协议编解码
│   ├── agent_store/       # 单写 Store + 只读 SessionQuery（依赖 StoreIo 端口）
│   │   ├── store.pion         # per-session 锁、原子批次 append+fsync、切段、多帧 zstd
│   │   ├── query.pion         # 反向 tail 恢复、snapshot 定位、环形 buffer O(limit) 分页
│   │   └── recovery.pion      # snapshot migration + 增量 fold + 恢复诊断
│   ├── agent_model/       # ModelGateway + 4 协议适配器 + 可取消流式传输
│   │   ├── http_stream.pion   # 基于 tls13+http1+sse+websocket 的流式客户端
│   │   ├── gateway.pion       # 唯一 ModelGateway 端口与重试/错误分类
│   │   ├── anthropic.pion     # Anthropic Messages API 适配器
│   │   ├── responses.pion     # OpenAI Responses API 适配器
│   │   ├── codex.pion         # ChatGPT Codex Responses (SSE/WS) 适配器
│   │   └── chat_comp.pion     # OpenAI Chat Completions (+兼容开关) 适配器
│   ├── agent_tools/       # ToolRegistry + 受监督 ToolExecutor + 内置工具 + MCP 客户端
│   │   ├── registry.pion      # 进程级版本化目录 + SPEAKS/策略权限门禁
│   │   ├── executor.pion      # 异步并发调度、异常捕获、tool.cancel 等待真实终态
│   │   ├── builtin_fs.pion    # file.read(分页/多模态图片/历史URI)/write/edit/list/glob/grep
│   │   ├── builtin_shell.pion # shell.run（独立进程组 + 实时 live log 文件）
│   │   ├── builtin_ctrl.pion  # tool.help / tool.cancel / wait / history.list / end
│   │   └── mcp_client.pion    # Streamable HTTP / Unix Socket MCP 客户端
│   ├── agent_runtime/     # Runner、Supervisor、全局 Deadline 调度、嵌入门面
│   │   ├── runner.pion        # 单写者驱动循环（消费 Decision → 执行副作用 → 落盘 → fold）
│   │   ├── supervisor.pion    # 会话槽位、有界队列、连续故障指纹熔断、清理
│   │   ├── deadline.pion      # 全局时间堆调度器（仅唤醒 runner 复核 state）
│   │   └── host_rpc.pion      # 宿主 NDJSON JSON-RPC 协议驱动
│   ├── agent_testkit/     # 6 个可替换副作用端口的虚拟实现 + 确定性故障注入框架
│   ├── agent_shell/       # 独立配置、守护进程与 DaemonClient
│   ├── mar_tui/           # 交互终端、输入与历史投影
│   └── agent_cli/         # 独立二进制入口：`agent-runtime monoid-rpc | run | acp | inspect`
```

- **嵌入无关保证**：`agent_core`、`agent_store`、`agent_model`、`agent_tools`、`agent_runtime` 不绑定端口、不注册进程信号、不改全局环境。宿主可托管 `agent_cli monoid-rpc` 子进程，也可将库直接链接到 Pion 进程中。

---

## 3. 所有权、锁粒度与宿主双状态机边界

### 3.1 持久目录与锁粒度（`[PERSIST-01]`、`[PERSIST-02]`）
宿主可为每个会话启动独立 runner，并共享 `<data>/transcripts/<runtime>` 归档目录。排他锁按会话获取，不锁整个 `data-root`。

```text
<sessions-root>/<session-id>/
├── .session.lock                    # per-session 排他锁（fs::try_lock）
├── segments/
│   ├── 00000000000001<vc><sc>.jsonl.zst   # 封存的旧段（多帧 RFC 8878 zstd）
│   └── 00000000004821<vc><sc>.jsonl       # 当前活动未压缩 JSONL 段
└── artifacts/                       # 或外部注入的 tmpDir（如宿主会话临时目录）
    └── live-<invocation-id>.log     # shell.run 等大结果实时日志
```

- `session-id` 为 26 字符 ULID，仅作不透明身份；
- 打开会话写权限前必须 `fs::try_lock(.session.lock)`；获取失败立即返回明确错误 `SessionLocked`，绝不破坏性覆写；
- `[ENV-01]` **Workspace 不是安全边界**：`workspace` 仅作为相对路径基准与 `shell.run` 默认 `cwd`，不设伪路径沙箱。

### 3.2 宿主与 Runtime 的权威分工（`[HOST-01]`）

| 职责 | 唯一权威（SSOT） | 说明 |
|---|---|---|
| 会话、线程和外部消息渠道的收发与展示 | **宿主** | 普通 assistant 文本只进执行历史，只有 `chat_post` 发给用户 |
| 账号、OAuth 刷新、跨站借号、额度、调度路由 | **宿主** | 启动与回合间通过 `ProviderExecution` / `retune` 下发给 Runtime |
| 会话级准入（何时开 turn、stop、switch、clear） | **宿主** | 决定谁有权开始/停止，通过单调 `input_id` 水位投递输入 |
| 进程托管与站升级热交接 | **进程托管器** | 站升级/Node↔Pion 切换时 runner 保活子进程与 stdout 缓冲，新站 `adopt` 续读 |
| 回合内执行事实（step/tool/compaction/usage/故障） | **Agent Runtime** | 原子批次落盘到 `segments/*.jsonl`，崩溃恢复唯一真相 |
| 工具并发、`auto-wait`、运行中插话消费、上下文交接 | **Agent Runtime** | 按纯 `decide()` 驱动，向宿主推送实时 `live` 与状态事件 |

### 3.3 崩溃重启防双跑契约（`[HOST-02]`、`[PERSIST-03]`）
宿主的 SQLite `turns` 表与 Runtime 的 `segments/*.jsonl` 之间必须杜绝「两边各自续跑导致同一指令执行两次」：
1. **带水位的幂等投递**：宿主每次 `prompt` 或 `steer` 必带 `(input_id, request_id, content_hash)`；Runtime 在 `SessionState` 中仅保留**最近一条** `last_input_receipt { request_id, content_hash, input_id }`。其中 `content_hash` 是原始 `text` UTF-8 字节的 SHA-256 小写十六进制。三项完全一致的紧邻重试直接 ACK，拒绝水位回退、同 ID 异内容与请求身份冲突，新输入覆盖旧回执。只有 `StepStarted.input_ids` 消费输入，`TurnFinished` 即使失败或取消也保留未消费的插话。空闲时以相同三元组重投尚未消费的最后一条输入作为 `prompt`，只写 `TurnStarted` 并返回 `{accepted:true, duplicate:true}`。已消费的重复输入不启动回合。
2. **热交接（仅宿主重启，runner 存活）**：进程托管器持续保活 `agent-runtime` 进程并缓存未确认行；新宿主接管后从上次确认字节偏移续读 stdout，无需重发 `prompt`，正在跑的模型流和长 `shell.run` 零中断。
3. **冷恢复（Runtime 自身崩溃或整机重启）**：新宿主以原 `session_id` 拉起新 `agent-runtime` 进程并发送 `open { session_id, recover_only: true }`：
   - 冷恢复无需提供有效的 `execution`，不执行 MCP 发现，不写 `ConfigUpdated`。成功 `retune` 前拒绝 `prompt`、`steer` 和 `compact`。
   - Runtime 执行恢复折叠：把未完成的 `active_step` 结算为 `StepInterrupted(Recovery)`，把所有无结果的 `pending_tools` 结算为 `ToolResult(Interrupted, "执行被中断，实际结果未知")` 并落盘；若当时有 `active_turn`，将 turn 结为 `Cancelled/Interrupted` 并向宿主返回结构化恢复摘要；
   - **硬规则**：冷恢复阶段 Runtime **绝不自主发起新模型请求或重跑任何工具**。由宿主按回合接管策略标记为中断待人确认，或在成功调参且收到新用户输入后显式发下一次 `prompt`。

---

## 4. 持久事件模型、Segment、Snapshot 与大结果

### 4.1 Event Envelope 与 Event ID（`[EVENT-01]`..`[EVENT-04]`）
每行 JSONL 为一个完整 envelope：
```json
{
  "event_id": "0000000000000174",
  "schema_version": 1,
  "batch_index": 0,
  "batch_count": 2,
  "event": { "type": "...", ... }
}
```
- `event_id` 固定 16 位十进制 ASCII：前 14 位零填充递增序号（`00000000000001`..`99999999999999`）+ 第 15 位 Verhoeff 校验位 + 第 16 位 `SHA-256(domain || ulid_16B_be || seq_u64_be) mod 10`。其中 `domain` 是固定字节串（十六进制 `6d6f6e6f69642d6167656e743a6576656e742d69643a763100`，含末尾零字节）。不接受短写或隐式补零。
- **原子批次**：同批事件连续写入，`batch_index` 依次覆盖 `0..batch_count-1`，整批写入并完成 `fs::sync` 后才算持久化确认；`write` 本身不构成确认。恢复时任何尾行截断（torn tail）或末尾不完整批次整体丢弃。
- **Schema 演进**：读取时在内存中逐级纯函数迁移到最新 `schema_version`，绝不回写旧历史文件。

### 4.2 领域事件全集（`[EVENT-05]`、`[EVENT-06]`）
`SessionEvent` 覆盖全部持久事实（共 18 个核心变体，一语义一事件）：

| 分组 | 事件变体 | 关键持久字段 |
|---|---|---|
| 会话与配置 | `SessionCreated` | `session_id`, `created_at_ms`, `selection`, `system_prompt`, `workspace`, `context_config`, `initial_tools` |
| | `ConfigUpdated` | `selection?`, `system_prompt?`, `context_config?`, `end_confirmation?`, `updated_at_ms` |
| | `InputAppended` | `input { input_id, request_id?, content_hash?, wake, content, received_at_ms }` |
| 回合控制 | `TurnStarted` | `turn_id`, `host_turn_id?`, `started_at_ms` |
| | `TurnCancelRequested` | `turn_id`, `reason`, `requested_at_ms` |
| | `TurnFinished` | `turn_id`, `outcome (Finished\|Failed\|Cancelled\|Interrupted)`, `failure_reason?`, `detail?`, `outstanding`, `finished_at_ms` |
| 模型步骤 | `StepStarted` | `step_id`, `purpose (Conversation\|Compaction\|Handoff)`, `input_ids`, `tool_changes`, `notices`, `outstanding`, `max_output_tokens`, `input_budget`, `started_at_ms`, `confirmation`, `continuation?` |
| | `StepCompleted` | `step_id`, `purpose`, `assistant_text`, `provider_calls`, `invocations`, `auto_wait_deadline_ms?`, `usage?`, `provider_context?`, `provider_input?`, `completed_at_ms`, `finish_reason?` |
| | `StepFailed` | `step_id`, `error { stage, failure_reason, retryable, status_code?, provider_code?, request_id?, message, usage? }`, `failed_at_ms` |
| | `StepInterrupted` | `step_id`, `reason (Recovery\|TurnCancelled)`, `interrupted_at_ms` |
| 工具与等待 | `AutoWaitEnded` | `step_id`, `reason (BatchCompleted\|NewInput\|TimedOut)`, `ended_at_ms`, `running?`（仅 `TimedOut`，见 §9.1） |
| | `ToolCancelRequested` | `invocation_id`, `requested_at_ms` |
| | `ToolResult` | `invocation_id`, `tool`, `outcome (Succeeded\|Failed\|TimedOut\|Cancelled\|Interrupted)`, `data (canonical JSON)`, `images?`, `turn_terminal?`（仅布尔 `true`，见 §8.3）、`completed_at_ms` |
| 上下文交接 | `ContextFailed` | `generation`, `purpose`, `message`, `failed_at_ms` |
| | `ContextApplied` | `new_generation`, `purpose`, `document?`, `kept_range?`, `carried_tools`, `applied_at_ms` |
| 定时/故障/快照 | `DeadlineReached` | `kind (AutoWait\|ExplicitWait)`, `reached_at_ms` |
| | `RuntimeFault` | `fingerprint`, `stage`, `message`, `occurred_at_ms` |
| | `Snapshot` | `state_schema_version`, `state`（派生加速快照，不进入 history/SSE） |

每次真实模型请求分配唯一 `call_id`，成功与失败均使用同一计量结构 `Usage`，包括独立摘要与交接请求。身份字段为 `call_id: String`、`model: String`、`purpose: conversation | compaction | handoff`。以下计数与毫秒时间均用 `Int64`。
- `at_ms` 为完成时间，`gen_ms` 为生成耗时。
- `input_tokens` 是含缓存读取与写入的总输入，`cached_input_tokens` 仅计读取，`cache_write_tokens` 包含 5 分钟与 1 小时写入，`cache_write_long_tokens` 仅为其中的 1 小时写入。
- `output_tokens` 已包含 `reasoning_tokens`。可选 `context_window` 表示上下文窗口，`context_tokens` 表示主对话占用，独立摘要不更新主锚点。
- 可选 `service_tier: String` 为该次请求发出的服务档位，目前仅 `"priority"`（Codex Fast，见 §6.1）。取自该请求启动时的配置，不采用服务端返回值。标准档位、其他协议与旧事件缺省，累计用量不含此字段。

### 4.3 单一规范载荷与多模态图片（`[TOOL-13]`）
- `ToolResult.data` 是工具文本与结构化数据的**唯一规范 JSON 载荷**（失败原因在 `data.error`），不得另存平行展示文本；Provider 与 UI 文案均由投影层从 `data` 派生。
- 大输出（编码后超过 32 KiB，或 `shell.run` 持续输出）直写会话 `artifacts/live-<invocation-id>.log` 并先 flush 再落盘 `ToolResult`，Event 仅存有界头尾预览 + 文件路径（`file.read` 原始工具结果与 `executor::normalize` 最终结果不同：仅文本 `content` ≤ 48 KiB 的页面豁免 32 KiB 通用阈值，不因 JSON 转义膨胀而改成预览；`base64` 二进制页不豁免，编码后超过 32 KiB 照常落 artifact 预览）；`fold` 绝不读外部文件，文件事后被删不影响重放。
- 图片以独立字段 `images: Array[{ mime, base64 }]` 随 `ToolResult` 落盘（原始输入上限 20 MiB；超过 3 MiB 的 PNG/JPEG/WebP 自动按最长边 ≤ 2048px 缩放并转码为 ≤ 3 MiB 的 JPEG，透明通道白底合成，同时记录 `encoded_bytes`/`width`/`height`/`original_width`/`original_height` 及 `hint` 提示可用 `crop:{x,y,width,height}` 按原图像素坐标 1:1 无损局部放大；传入 `crop` 时按原图坐标裁剪子区域——右/下边界超出时自动钳位并记录实际 `crop`——优先以 ≤ 3 MiB 无损 PNG 返回 1:1 原始像素，仅裁剪区本身仍超过 3 MiB 时才回退 JPEG 压缩；无法压缩的超大图片拒收报错，避免撑爆请求体）；模型不支持 `image` 输入时投影层跳过图片并在文本中明确说明；支持图片时，投影层对单图实施 5 MiB base64 上限、对单次请求总图片实施 16 MiB base64 上限（优先保留最新图片，全部在预算内时不改写任何前缀以保持 Prompt Cache，超限时对被省略的旧图或超限历史图附加 `Image omitted to stay within request payload limit. Re-read the file if needed.` 提示，防止历史大图片锁死会话）。

### 4.4 Segment 切分、多帧 Zstd 压缩与 `SessionQuery`（`[SEGMENT-01]`..`[QUERY-02]`）
- 活动段始终为未压缩 `<first-event-id>.jsonl`；超过阈值（默认 **32 MiB**）仅标记「允许切段」，等到下一个 `Snapshot` 事件边界时才封存旧段并以该 `Snapshot` 作为新段首条事件。
- 取得写锁并创建子目录后，先同步会话目录以持久化 `segments/` 和 `artifacts/`，再同步会话根目录以持久化会话目录项。重开时也执行，失败则释放锁并返回错误。新建段文件及原子改名后同步父目录，Windows 和明确不支持目录同步的平台跳过此步骤。
- 后台压缩封存段前，先从尾部反向扫描定位并剔除不完整尾行/半截批次，再为该段创建一个 `ZstdCompressor`，逐帧复用其工作区，将保留的原始字节前缀按**每帧最多 1 MiB** 流式编码为标准 RFC 8878 `.jsonl.zst`（level 3，每帧独立并带 checksum），写入临时文件 `fs::sync` 后原子 `rename`，最后删除旧 `.jsonl`。不阻塞新写入，峰值内存 `< 16 MiB`。
- **`SessionQuery` 统一只读模块**（由可链接包 `agent_store` 和 `inspect` 共享，冷态和写者在场时均不获取写锁）：
  - 正常恢复：从最新 `.jsonl` 尾部反向流式读取 commit，遇到首个可用 `Snapshot` 即停止并正向 fold 暂存后缀（无需读旧 `.zst` 段）；
  - `before(cursor, limit)` / `after(cursor, limit)`：按文件名首 `event_id` 二分定位 segment，在段内正向扫描配合 `O(limit)` 环形 buffer，跨段向前凑满即停；仅对进入最终窗口的行做完整反序列化。

---

## 5. 纯计算内核（`agent_core`）

### 5.1 `SessionState` 与禁止项（`[STATE-01]`、`[STATE-02]`）
`SessionState` 只保存当前执行与恢复所需状态：
- 身份与配置：`session_id`, `selection`, `system_prompt`, `workspace`, `context_config`, `end_confirmation`
- 当前代次：`generation`（仅当前 generation 的已发送/待发送条目与 carried tools，**不存历史 generation**）
- 收件与去重：`unconsumed_inputs`, `last_input_receipt`（仅最后 1 条）
- 执行态：`active_turn`, `active_step`, `auto_wait`, `wait_deadline`, `last_turn_outcome`, `last_step_failure`, `consecutive_faults`
- 工具态：`pending_tools`（当前未完成或未投递结果的调用）, `known_tools` 与 `announced_tools`（分别记录已读版本与已通告版本）, `tool_states: Map[String, Json]`（仅定义了 fold 的有状态工具）, `pending_notices`
- 预算与统计：`token_anchor`, `cumulative_usage`, `overview`

**严格禁止写入 `SessionState` 或 `Snapshot`**：`seen_events` 历史去重集合、无限增长的已结算工具表、全历史 generation。

### 5.2 纯 `decide(state, world) -> Decision`（`[DECISION-01]`）
`DecisionWorld` 显式传入全部外部事实：`now_ms`、`live_tools`、`tool_changes`、`outstanding`、`estimated_input_tokens`、`input_budget`、`provider_retry_limit`、`context_attempt_limit`。其中 `effective_window = min(context_window, context_cap)`（未设上限时取模型窗口），`input_budget = effective_window - min(max_output_tokens, 16384)`。例如 `opencode-go` 与 `opencode-zen` 的 262144/65536 配置对应输入预算 245760，85% 维护阈值为 208896。

对携带完整历史的 `Conversation` 和 `Handoff`，当 `max_output_tokens > 16384`、`estimated_input_tokens > 0` 且 `estimated_input_tokens + max_output_tokens + 4096 > effective_window` 时，本步输出上限取 `clamp(effective_window - estimated_input_tokens - 4096, 16384, max_output_tokens)`。首轮无估算、上限不超过 16384 或使用 `summary_material` 限制输入的 `Compaction` 均沿用配置值。例如窗口 262144、上限 65536、估算输入 208896 时，交接请求的输出上限为 49152。将本步实际值写入 `StepStarted.max_output_tokens` 和协议支持的请求字段，不改会话配置。

按严格优先级返回唯一决策：

1. `active_step != None` → `InterruptStep(Recovery)`（崩溃清理）
2. 存在 `pending_tools` 无结果且不在 `world.live_tools` → `InterruptTools(ids)`（永不重放）
3. `active_turn.cancel_requested` → `FinishTurn(Cancelled)`
4. `auto_wait != None` → 若整批完成 / 有新唤醒输入 / `now_ms >= deadline_ms` 则 `EndAutoWait(reason)`，否则 `Park(until=deadline_ms)`
5. `active_turn != None` 且存在 `consecutive_provider_failures > 0`：
   - 主对话连续溢出已触发的压缩次数达到 `context_config.overflow_compaction_limit`（默认 2，0 表示禁用溢出压缩）时，再次溢出直接 `FinishTurn("Failed", "context_overflow_persisted")`。仅溢出引发的 `ContextApplied` 递增 `consecutive_overflow_compactions`，含无文档降级。摘要重试不重复计数。每次 `TurnStarted`（包括以同三元组恢复未消费输入）、主对话 `StepCompleted`、新输入或模型变更均将计数和待处理标记清零，凭据刷新不清零。快照保存计数和待处理溢出标记 `overflow_pending`，旧快照分别默认为 0 和 false。
   - 若 `failure_reason == Context` → compaction 先尝试独立摘要 `StartStep(Compaction)`，若摘要本身超限或为 handoff 则无文档降级 `ApplyContext(doc=None)`
   - 若当前协议为 `openai_responses` 或 `openai_codex_responses`、主对话或交接步骤返回 `status_code == 400`（或 200 流内错误）且 `provider_code == "invalid_encrypted_content"`（或报错详情同时含 `encrypted_content`/`encrypted content` 与 `could not be verified`/`could not be decrypted`/`invalid`），且当前代次仍存在未剥离的 `reasoning` `provider_context` 条目（索引 `>= stripped_reasoning_before`）：折叠 `StepFailed` 时将 `stripped_reasoning_before` 推进至 `entries.length` 并置 `reasoning_strip_pending = true`（仅主对话；交接则放行重试由 `ContextFailed` 进入下一次尝试）；`decide` 在不超 `provider_retry_limit` 时立刻重试该步，`project` 对索引 `< stripped_reasoning_before` 的 `assistant` 条目剥离 `type == "reasoning"` 项，完整保留 `assistant_text`、`invocations`、`tool` 结果与 `user` 消息。`stripped_reasoning_before` 跨回合持久生效（`ContextApplied` 保留区间时按偏移重映射，快照保存该字段与 `reasoning_strip_pending`，旧快照分别默认为 `0` 和 `false`），后续新步骤产生的 `reasoning` 项照常重放；若当前请求未携带或已无未剥离的 `reasoning` 项，不重试并直接失败，保证有界收敛。
   - 其余 `status_code == 400` → `FinishTurn(Failed)`。上下文溢出与失效加密推理剥离优先匹配，修复后必须改变请求内容，禁止原样重发（`[RETRY-02]`）。
   - 若不可重试或达重试上限（默认 10 次）→ `FinishTurn(Failed)`
   - 否则按退避计划 `Park` 后 `StartStep`
6. 先处理未完成的上下文维护或显式 `compact` 请求。若已确认结束（`end` 或 §9.1 的 MCP 终态批次）、无待消费输入且无未完成工具（显式 `end` 可确认遗留工具），则 `FinishTurn(Finished)`。否则有待消费输入、待交付工具结果或运行时通知时按以下规则继续。
   - 估算输入触及上下文维护阈值（估算值为正且达到 `ceil(input_budget * 0.85)`）→ `StartStep(Compaction | Handoff)`；文档尝试耗尽（默认 3 次）→ 无文档降级 `ApplyContext(doc=None)`
   - 否则 `StartStep(Conversation)`
7. 模型返回无工具调用的纯文本响应：
   - 有界输出截断续写（`[DECISION-02]`）：主对话 `StepCompleted.finish_reason` 为 `length`（Chat Completions）、`max_tokens`（Anthropic）或 `max_output_tokens`（Responses/Codex 的 `response.incomplete` 且 `incomplete_details.reason == "max_output_tokens"`，保留已流出的文本、推理与 usage 按截断完成处理，其余 `incomplete` 原因仍为错误）且无工具调用时，不置 `answered`，置 `pending_continuation` 并递增 `consecutive_output_truncations`；下一主对话步骤在无待消费输入且非结束确认时写 `StepStarted.continuation = true`，折叠时在请求末尾追加普通 `user` 消息 `TRUNCATION_CONTINUATION_PROMPT`（绝不使用 `runtime.notice`）。连续续写至多 `TRUNCATION_CONTINUATION_LIMIT = 3` 次，第 4 次截断按纯文本完成，有界收敛。带工具调用的截断照常执行工具并清零；新输入（落盘或被 `StepStarted.input_ids` 消费）、`TurnStarted`、`TurnFinished`、`ContextApplied` 清零计数，`ContextApplied` 仅在保留区间末尾仍为截断的 `assistant` 项时保持 `pending_continuation`。`continuation` 与 `finish_reason` 均落盘，回放确定；快照保存两字段，旧快照默认为 0 和 false。
   - 若开启宿主显式结束确认（`end_confirmation`）且未声明结束状态，或 `world.outstanding` 非空且未确认 → 追加确认提醒并继续（提醒次数有界，默认上限 3 次，超限 `FinishTurn(Failed, "end_confirmation_exhausted")`）
   - 否则 `FinishTurn(Finished)`
8. 空闲无事 → `Park(until=None)`

### 5.3 纯核编码约定
`agent_core` 遵守以下约定：无闭包参数、无 `World`、无 `Float`/`Double` 逻辑判断（全用 `Int64` 毫秒与 token 计数）、无 `physical_equal`。未来可直接通过 `pionc extract-lean` 对核心不变量（前缀单调性、工具不重放、call/result 1:1 配对、turn 终态收敛）提取 Lean 4 证明。

---

<a id="model-gateway"></a>

## 6. 模型网关（`ModelGateway`）与宿主凭据对接

### 6.1 凭据注入与热更新（`[PROVIDER-01]`）
Runtime 不维护账号文件或 OAuth 刷新器。宿主在 `open` 和 `retune` 中下发不可变 `ProviderExecution`：
```json
{
  "profile_id": "p_anthropic_1",
  "execution_revision": "revision-1",
  "protocol": "anthropic_messages | openai_responses | openai_codex_responses | openai_chat_completions",
  "base_url": "https://api.anthropic.com",
  "model": "claude-opus-5-5",
  "thinking": { "mode": "effort | budget | fixed | off", "value": "high" },
  "service_tier": "priority",
  "auth": { "kind": "none | api_key | bearer | key_file", "header": "x-api-key", "value": "...", "path": "..." },
  "headers": { "x-opencode-session": "{route}" },
  "limits": { "context_window": 200000, "max_output_tokens": 16384 },
  "capabilities": {
    "image": true,
    "parallel_tool_calls": true,
    "single_system_message": false,
    "supports_developer_role": true,
    "streaming": true
  }
}
```
- `auth.kind == "key_file"`：每次发请求前从 `path` 重读最新令牌（私有常规文件，Unix 权限 0600，各平台均不跟随链接），支持宿主登录续期和跨站借号时热更新令牌。文件轮换后旧的 `expires_at_ms` 不再有效，以服务端实际返回的 401 为准。其他凭据到期时在本地返回 401 `credential_expired`。独立模式和宿主协议均拒绝 Claude 订阅令牌与带 OAuth 标记的 `anthropic-beta` 请求头，包括匿名模式下的自定义请求头。
- `context_window` 与 `max_output_tokens` 必须由宿主或目录显式确定；缺失则拒绝 selection，不做猜测性全局兜底（`[PROVIDER-02]`）。
- 可选 `service_tier` 仅接受 `openai_codex_responses` 协议的 `"priority"`（Codex Fast），缺省为标准档位。其他值（含 `null`）或其他协议携带该字段时，`open` 与 `retune` 返回 `Invalid service tier`，已有配置不变。切回标准档位时在 `retune` 的 `execution` 中省略该字段，不沿用旧值。模型是否支持由宿主判断。

每个请求使用启动时的不可变配置。仅持久化 `profile_id`、`protocol`、`model`、`thinking`、`service_tier`、`limits`、`capabilities`、`execution_revision`。认证信息、请求头、凭据路径及 MCP 令牌仅存在内存中，禁止进入事件、快照、落盘文件或状态应答。只有宿主明确配置 `none` 时允许匿名请求。可选的 `expires_at_ms` 为凭据到期时间。宿主提前展开 `headers`，Runtime 按原值发送。认证头名按大小写无关规则去重，已有 `Bearer ` 前缀时不得重复添加。`limits.read_timeout_ms`（默认 300000）与 `limits.stream_idle_timeout_ms`（默认 90000）均为可选正整数，单位毫秒。独立配置可在顶层或 `[providers.<name>]` 设置同名字段，顶层优先。TCP 与 TLS 每次读取使用 `read_timeout_ms`；每次写入使用空闲写超时（默认 15000 毫秒，任意正向写出即重置计时，TLS 按 64 KiB 明文块分段加密写出，防止大请求体在慢速上行链路下误报超时或整块分配巨型密文缓冲，同时保持取消及时生效）。逐包解析的模型 SSE 在首个实际输出（非空文本、思考、工具调用等）后改用 `min(read_timeout_ms, stream_idle_timeout_ms)`。信封、用量、空角色块和心跳不触发切换，每次读取都会重新计时。MCP SSE 在收到进度通知后仍对每次读取使用完整的 `read_timeout_ms`（默认 300000），不受模型空闲时限影响。其他普通非模型 SSE 在首个事件后切换。响应头、非流式响应、整包解压的 gzip 响应与 WebSocket 保持原读取时限。`base_url` 为协议根地址，按协议追加 `/v1/messages`、`/responses`、`/chat/completions`，已有端点不重复追加（去掉尾部斜杠后，Anthropic 对 `/v1` 只追加 `/messages`，对 `/messages` 原样使用）。

`retune` 指明 `reason`。仅续期 `credential_refresh` 保持 Token Anchor 与当前代次，换模型或账号 `model_change` 使旧锚点失效。新会话的 `config_revision` 为 1。异步 `retune` 在 `ConfigUpdated` 持久化并递增版本后确认，只作用于后续请求。

### 6.2 四条首期协议适配器（`[PROVIDER-03]`、`[PROVIDER-04]`）
所有适配器归一化为统一中性流式事件：`MessageStart` / `TextDelta` / `ReasoningDelta` / `ReasoningEncrypted` / `ToolCallStart` / `ToolCallArgsDelta` / `UsageSnapshot` / `Finished(reason)` / `MessageStop`：

目录中使用 Anthropic 兼容接口的本地服务（如 `ollama-local`、`llama-cpp`、`lmstudio`）选择 Messages，手填地址的 `ollama` 预设选择 Chat Completions。多协议服务可选 Messages、Responses 或 Chat Completions。实际路由只看显式协议。

1. **`anthropic_messages`**（`POST /v1/messages` + SSE）：
   - 相邻同角色消息合并成一条。并行调用的所有 `tool_result` 块按原顺序置于紧随 `assistant` 的同一条 `user` 消息中，排在用户文本块之前。
   - 原样保留 `thinking` block 及其 `signature` 至 `provider_context`；
   - 按可用内容设置至多三个 `cache_control: {"type": "ephemeral"}` 断点，分别位于最后的 system 块、启用工具时的 `call` 定义和从对话尾部回溯的首个有效内容块。跳过空文本、`thinking` 和 `redacted_thinking`。
   - 图片直接走 `tool_result` 内的 `image` base64 块。
2. **`openai_responses`**（`POST /responses` + SSE）：
   - 原样保留 `reasoning` item（含 `encrypted_content`）至 `provider_context`；
   - 当 `execution` 提供非空 `prompt_cache_key` 或 `session_id` 且请求体未显式设置 `prompt_cache_key` 时写入 `"prompt_cache_key"`；HTTP 请求在调用方 `headers` 未按大小写无关规则显式覆盖时补入 `session-id`（当前 `session_id`，非空时）与 `x-client-request-id`（当前 `step_id` / `request_id`，非空时），仅作会话/请求亲和标识，不含凭据，也不作用于 `anthropic_messages` 与 `openai_chat_completions`；
   - 图片走 `function_call_output` 的 `input_image`。
3. **`openai_codex_responses`**（ChatGPT Codex 订阅协议，支持 SSE 及 WebSocket beta）：
   - 遵循协议限制：不发送协议不支持的 `max_output_tokens` 字段（仅用于本地输入预算）；复用 `openai_responses` 的 `prompt_cache_key`（WebSocket `response.create` 同步保留）与 `session-id`/`x-client-request-id` 亲和头；
   - 配置了 `service_tier` 时，对话、压缩与交接请求均在 SSE 请求体或 WebSocket `response.create` 顶层写入同值 `"service_tier"`，缺省时不发送；
   - 取消时立即关闭并丢弃未完成 response 所在连接，防止串读旧帧。
4. **`openai_chat_completions`**（OpenAI / DeepSeek / Qwen / OpenRouter / OpenCode Go / 本地 Ollama）：
   - 严格按 `capabilities` 显式开关控制 `single_system_message`、`supports_developer_role`、`parallel_tool_calls`，仅在启用工具且明确配置布尔值时发送 `parallel_tool_calls`；
   - `capabilities.use_max_completion_tokens` 启用时使用 `max_completion_tokens`，否则使用 `max_tokens`。`thinking.mode == "effort"` 时将 `thinking.value` 映射到 `reasoning_effort`。
   - 流式 `delta` 的推理增量按 `reasoning_content` → `reasoning` → `reasoning_text` 取第一个非空字符串（`null`、空串或非字符串视为缺省）；三者皆空时才回退读取 `delta.reasoning_details`（非空 JSON 数组，OpenRouter 风格结构化推理块）：按序遍历，跳过非对象元素与 `type == "reasoning.encrypted"`，拼接每项非空字符串 `text`，无非空 `text` 且 `type == "reasoning.summary"` 时取 `summary`；任一字符串字段非空时绝不读取 `reasoning_details`，防止双字段代理重复计数。同帧只发射一次 `ReasoningDelta`；任一 `delta` 显式携带过字符串型推理字段（含空串 `""`；不含 `null`、非字符串或仅 `reasoning.encrypted`）时，完成步骤时即便累积推理为空串也会写入 `provider_context` 的 `{"type":"reasoning_content","text":...}`（不发射空 `ReasoningDelta`，也不提前结束 prefill 等待）；回传时统一写回 `reasoning_content`。
   - 解析 `choices[].delta.tool_calls[]` 或（当 `delta` 缺失、非对象或为空对象且存在 `message` 时）`choices[].message.tool_calls[]`（缺少 `index` 时按数组下标兜底）时，若某项携带非空对象 `extra_content`（如 provider 扩展元数据），按 `index` 合并保留（不因后续分片缺失、`null` 或空对象而覆盖已有字段，顶层键的 `null`/空对象值也不覆盖已有键），写入 `provider_calls[]` 并原样复制至对应 `invocations[]`（含 `blocked` 与校验失败调用，受凭据脱敏约束）；回放 `messages[].tool_calls[]` 时仅当 `invocations[]` 含非空对象 `extra_content` 才原样回填该字段，缺失时不输出该键（其他协议忽略该字段）。
   - 图片通过紧随完整 tool-result 块的 user 消息传递（传输层适配，领域事件仍为 `ToolResult`）；
   - 当 `thinking.mode != "off"`、`capabilities.reasoning_content == true` 或当前 `entries` 中任意 `assistant` 条目的 `provider_context` 含带字符串 `text` 的 `type == "reasoning_content"` 时视为思考上下文活跃（用于识别 `thinking.mode == "off"` 下服务端强制开启思考的模型）。此时对每条 `assistant` 消息先原样应用自身 `provider_context` 中带字符串 `text` 的 `reasoning_content`（不覆盖已有值）；若仍缺失，`runtime_generated = true` 的消息补 `"Receive the runtime update."`，否则当本次请求携带 `tools` 或该消息带 `tool_calls` 时补 `""`（只存在于 wire 请求，不写入持久记录；不带 `tools` 且不带 `tool_calls` 且非 `runtime_generated` 的普通纯文本历史回复不合成字段）。非思考上下文下（即便携带 `tools`）不注入 `reasoning_content`。

工具结果的 wire 投影统一由纯函数 `agent_model::wire_tool_result(entry)` 生成（Chat Completions 的 `tool` 消息、Anthropic `tool_result` 的文本块、Responses/Codex 的 `function_call_output`），事件日志与 `monoid-rpc/1` 中的 `ToolResult.data` 始终是结构化 JSON 不变：`outcome` 存在且不是 `Succeeded`、`data` 含 `error` 或 `pending` 时输出 `data` 的紧凑 JSON；成功的 `file.read` 行读输出 `[lines <start>-<end> of <total>, <size> bytes, eof|more lines follow]\n` + `content`，字节读输出 `[bytes up to <next_offset> of <size>, eof|more bytes follow]\n` + `content`（未到 `eof`、`next_offset ≤ 4096` 且 `size ≤ 16 MiB`（16777216 字节，超过的文件不能按行读）时方括号内在 `more bytes follow` 后追加 `; raw bytes — use start_line/line_count for text lines`，提示把小 `limit` 当行数用的模型改用行字段）（仅 `base64`、图片或缺少分页字段时仍为 JSON）；`shell.run` 输出 `[exit_code=<n> outcome=<outcome>[ truncated=true total_bytes=<n>] log=<path>]\n` + `tail`；带实时快照的 `pending: true` 占位（字符串 `invocation_id`/`path`/`tail` 与整数 `elapsed_s`/`output_bytes`/`idle_s` 齐全，`invocation_id` 非空且 `invocation_id`/`path` 不含换行）输出 `[running invocation_id=<id> elapsed=<N>s output_bytes=<B> idle=<M>s log=<path>]\n<tail 或 (no output yet)>\nStill running in background. Use call tool="wait" {"seconds":N} to wait, or tool="tool.cancel" {"invocation_id":"<id>"} to stop it (cancel if idle/stuck).`，字段不全的占位仍为紧凑 JSON；成功且 `timed_out: true` 的 `wait` 带非空 `running` 数组、且每项都含同样字段与非空无换行 `tool` 时输出 `[wait timed_out=true running=<k>]`，每项再接 `\n--- invocation_id=<id> tool=<t> elapsed=<N>s output_bytes=<B> idle=<M>s log=<path> ---\n<tail 或 (no output yet)>`，末尾 `\n(Use call tool="wait" {"seconds":N} to keep waiting, or tool="tool.cancel" {"invocation_id":"<id>"} if idle/stuck.)`，任一项不合形状整批回退紧凑 JSON；`file.list`（`entries` 每项都是含字符串 `name` 的对象）输出 `[<n> entries[, truncated]]`，非空时每项另起一行：`kind` 为 `dir` 写 `<name>/`、`link` 写 `<name>@`、其余写 `<name>`（此类条目的 `name` 以 `/` 或 `@` 结尾时与目录/链接后缀冲突，整批回退紧凑 JSON）；`file.glob`（`entries` 每项都是字符串）输出 `[<n> matches[, truncated]]`，非空时每个路径一行；`file.grep`（`entries` 每项都是含字符串 `path` 的对象）输出 `[<n> matches[, truncated]]`，非空时每项一行：条目只约束 `path`/`line`/`text`/`context`/`count` 字段：省略 `line`、`text`、`context` 与 `count`（`files_with_matches`）写 `<path>`；省略 `line`/`text`/`context` 而含整数 `count ≥ 1`（`count` 模式）写 `<path>:<count>`；同时含整数 `line ≥ 1` 与字符串 `text`（且无 `count`）时，`context: true` 写经典 `grep -C` 上下文格式 `<path>-<line>- <text>`，否则（缺省或 `context: false`）写 `<path>:<line>: <text>`；缺其一、类型不对（含非布尔 `context`、非整数 `count`）、`line ≤ 0`、`count ≤ 0` 或命中行与 `count` 混用均不合形状。`file.grep` 标题的 `<n>` 只计非上下文条目；含上下文条目时写 `[<n> matches, <L> lines[, truncated]]`（`L` 为全部条目行数）；`data.total_matches` 为整数（`count` 模式）时写 `[<n> files, <total_matches> matches[, truncated]]`；`truncated` 取 `data.truncated`；`file.glob` 和 `file.grep` 的 `data.skipped_dirs` 为正整数时，在标题的右方括号前追加 `, <skipped_dirs> skipped dirs`（如 `[1 matches, truncated, 2 skipped dirs]`），缺省或为零时省略。行间以 `\n` 连接、末尾不加换行，`entries` 缺失、任一元素不合形状或任一 `name`/路径/`path`/`text` 含 `\n` 或 `\r`（会伪造或丢失行边界）时整批回退紧凑 JSON；其他工具（含 `file.edit`、`file.write`、元工具、`runtime.notice` 与 MCP）一律输出 `data` 的紧凑 JSON。文本原样拼接，不做二次 JSON 转义。

仅 Anthropic 需要把缓存读和缓存写加进输入总量。OpenAI 系列的 `input_tokens` 或 `prompt_tokens` 已包含缓存，禁止重复累加。

### 6.3 毫秒级取消与结构化错误分类（`[RETRY-01]`、`[RETRY-02]`）
- TCP 与 TLS 共用 `net::WakeHandle`，收到 `cancel` 时立刻调用 `net::waker_wake` 中断握手或读写等待，在 `< 50 ms` 内结束请求并释放连接，绝不出现第三方 CLI 挂死 46 分钟无视取消的事故。
- 错误直接输出结构化 `FailureReason`（与宿主逐项对应：`auth` / `refused` / `blocked` / `denied` / `rate_limit` / `overloaded` / `network` / `context` / `model`），携带 `status_code`、`provider_code`、`request_id` 与失败前已收到的真实 `usage`。
- HTTP 错误与 200 流内错误均按供应商 code、type 和消息分类。流内错误（外层 HTTP 2xx）若 `error.code` 或 `error.status` 为 400–599 整数或纯数字串，将其提升为有效 `status_code` 参与分类；字符串型 `error` 取其文本作为错误消息。保留清洗后的错误消息（至多 512 字节）。隐藏凭据路径、凭据值、认证头、Cookie 和头名包含 token、secret、key、auth 的敏感头值（含去掉 Bearer 的值）。保留普通版本头等诊断信息。HTTP 402 或供应商 code/type 为 `insufficient_quota`、`quota_exceeded` 时优先上报不可重试的 `rate_limit`，包括 HTTP 429，由宿主换号。其余 429 均为可重试的 `rate_limit`，即使文案包含 too many tokens 也不触发压缩。仅在 400、413 或 200 流内错误时从消息文案推断上下文溢出。明确的上下文错误码按 §5.2 维护，其他 400 直接失败。明确的 `blocked`、`refused`、`denied` 优先于通用 403 鉴权失败。401 和剩余 403 交由宿主处理。临时限流、过载（含 `internal_server_error`、`bad_gateway`、`gateway_timeout`、`upstream_error` 及 200 流内或 5xx 下的 `internal server error` / `bad gateway` / `service unavailable` / `gateway timeout` / `temporarily unavailable` 文案）、普通 429、529、5xx 和网络中断按上限退避重试。传输层网络错误在脱敏后保留具体失败原因（如 `provider connection failed: read timeout` / `write timeout`）。

---

## 7. 上下文管理（Token Anchor、Compaction、Handoff 与安全降级）

以下约束适用于 `[CONTEXT-01]`、`[CONTEXT-02]`、`[COMPACTION-01]`、`[HANDOFF-01..03]`：
1. **Token Anchor**：每个 generation 首轮直发不估算；用首轮真实响应的 `input_tokens` 落盘为 `token_anchor`，此后仅估算锚点后的新增消息（文本按字节启发式估算，图片固定按 **8,192 token/图**估算，绝不把 base64 字符串当文本）。换模型或切换 generation 使旧锚点失效。
2. **Compaction（默认策略）**：
   - 使用当前模型发起**独立无工具请求**（不携带主对话 continuation、不发送思考/推理参数（`thinking` 视作 `off`，`Handoff` 仍沿用主对话设置以保缓存前缀）、不外发流式 delta、usage 单独记账但不更新主锚点）；请求由独立的摘要者 `system` 消息（标记 `plain_system: true`，不附加工具目录文本）和一条用 `<transcript>...</transcript>` 包裹材料、并在末尾紧贴生成位置重申「不要继续任务、不要调用工具、只输出纯文本摘要」的 `user` 消息构成；重试（`context_attempts > 0`）时在末尾追加失败原因提醒，避免盲重发同请求。
   - 保留最近 `keep_recent_tokens`（默认 `20,000`，上限为当前输入预算一半）原文，严格在完整 call/result 组之间切分，支持超长单个 turn；
   - `kept_range = [start,end)` 的右端取最后一个调用与结果全部闭合的边界。按预算从右向左寻找目标，再向右对齐闭合边界，若存在完整记录则至少移出最早一组。摘要请求发出时固定保留区间，调参不改变在途摘要的切分位置。新代只复制保留区间。未闭合尾部调用用 `runtime_generated` 摘要列出，由 `carried_tools` 结转，结果通过 `late-<id>` 的 `runtime.notice` 交付。
   - 移出的旧前缀与排除的尾部跳过 `role == "system"` 条目（避免将代理系统提示词注入摘要器，新代直接保留原系统提示词）后按有界摘录喂给摘要器（工具结果每条 ~2,000 B，先保留调用参数与退出码再截正文；其他条目 ~16,000 B；总材料上限 `<= min(input_budget 字节, 1 MiB)`），保留任务、约束、决策理由、已读/已改/已验状态与下一步。`ContextFailed.message` 保留 `Context request failed` 前缀并在可用时附具体原因（provider 错误、模型返回工具调用、空摘要或无效 handoff）。
3. **Handoff（可选策略）**：
   - 在当前 generation 尾部追加一条 `user` 角色的交接请求消息（不伪造 `runtime.notice` 调用与工具结果，模型会把工具结果里的指令当注入拒答），此前条目与主对话前缀及 `tools` 数组逐字节一致。只接受一次 `call({"tool":"handoff","action":"submit handoff","arguments":{"document":"..."}})`，文档不得为空。交接时 `start = end`，不保留原文。
4. **统一 `ContextApplied` 与无文档降级**：
   - 原子写入 `ContextApplied` + `Snapshot`（此时若段超 32 MiB 触发切段），开启新 generation 并冻结当时未完成工具为 `carried_tools`（新 generation 不伪造旧 call/result 对，后到结果仅追加通知）；
   - 摘要/交接连续失败耗尽（默认 3 次）时，原子写 `ContextFailed` + `ContextApplied(document=None)`，**保留未消费输入、carried tools、tool_states 与 `history.list` 查阅指引**，保证会话永不死锁；
   - 支持宿主的 `OpenOptions.context` 上限覆盖与手动 `compact()` 请求，完成后向宿主上报 `compacted` 事件。

---

## 8. 动态工具系统与宿主 MCP 集成

### 8.1 原生核心工具、MCP 与 `call` 混合投影与版本化 `ToolRegistry`（`[TOOL-01]`..`[TOOL-09]`）
Provider 侧工具列表由 `agent_model::tool_definitions(entries)` 纯函数生成：按固定顺序 `file_read`、`file_glob`、`file_grep`、`file_edit`、`file_write`、`file_list`、`shell_run`（结构化文件工具在前，引导模型优先用它们而非 shell 里的 `cat`/`sed`/`grep`/`find`）暴露**本代初始目录（首条 `system` entry 的不可变 `tools`，即 `initial_tools.descriptions`）中存在的静态内置核心工具**，再按规范名升序追加符合条件的 MCP 工具，最后**始终追加 `call`**。内置工具的线缆名与规范名 1:1 映射（`shell_run` ↔ `shell.run`、`file_read` ↔ `file.read` 等），每个原生内置工具只带一句 ≤ 160 字节说明（`shell_run` 例外，≤ 200 字节，逐字为 `"Run a shell command in a fresh shell (cwd defaults to workspace; 45s default, pass wait seconds for >45s; wait:0 for servers). Use file_read/file_grep/file_glob/file_list instead of cat/sed/grep/find."`，写明新 shell、`cwd` 默认工作区、默认 45 秒与 `wait`、后台服务用 `wait: 0` 启动，并点名读文件/检索改用 `file_*`；`file_read` 写明文本每页至多 2000 行 / 48 KiB，也可读取 PNG/JPEG/GIF/WebP 图片；`file_edit` 写明不含行号前缀）与精确 JSON schema（字段不带说明，例外只有 `shell_run` 的 `timeout_ms`/`wait`/`pty` 与 `file_read` 的 `path`/`start_line`/`line_count`/`offset`/`limit`/`crop`（见 §8.2 `file.read`）：`timeout_ms` 带说明 `"Hard kill timeout in milliseconds (NOT seconds; omit for no kill timeout)"`（超时的 `TimedOut` 报错会附带 `TimedOut after <ms>ms`，且 `< 1000ms` 时明确提醒单位是毫秒而非秒）；`wait` 带说明 `"Foreground wait seconds (omit for 45s default; 0 backgrounds immediately)"`，防止结构化输出模型把可选 `wait` 填成 `0` 而让快命令立即转入后台；可选 `pty`（布尔）带 ≤ 60 字节说明 `"Interactive terminal; type into it with shell.input"`；`cols`/`rows` 不进原生 schema，只能经 `call` 传；`file_read` 含可选 `start_line`/`line_count`，`file_edit` 只要求 `path` 并含可选 `old`/`new`/`all` 与 `edits`（元素为 `{old,new,all?}`、`additionalProperties: false`），`shell_run` 含可选 `wait` 与 `pty`，`file_grep` 含可选 `limit`/`offset`（整数 `minimum: 0`）/`context_lines`（整数 `minimum: 0`）/`mode`（`enum: ["matches","files_with_matches","count"]`）/`include`/`case_insensitive`/`files_only`）。

- `ToolRegistry::catalog()` 在权限过滤之后，跨服务统计有服务绑定且 `parameters` 为 JSON 对象的 MCP 工具。超过 16 个时全部经 `call` 调用。小目录中，仅当 `parameters` 显式声明 `"type": "object"` 才可原生投影。`{}`、缺失 `type` 或其他类型的 schema 逐项回退到 `call` 和 `tool.help`，保留原始定义。对其余候选逐项按 UTF-8 计算原始 `description` 加紧凑序列化 `parameters` 的字节数。超过 4096 字节的单项仅经 `call` 调用，其余候选合计超过 32768 字节时整批回退。各协议使用同一规则，为 Codex 5 KB 单工具和宿主 67 KB 总 schema 限额留出空间。所有边界值均可原生投影，绝不裁剪 schema。
- 有可投影项时，目录额外保存按规范名升序排列的 `mcp_native` 映射，值为完整的 `{description, parameters}`，不附带服务连接信息。首条 `system` entry 同名字段随 `SessionCreated`、`ContextApplied` 和快照冻结。缺少该字段的旧目录继续使用 `call`。列表只取决于本代初始目录，整个 generation 内（含 `Conversation`、`Handoff`、调参和恢复）逐字节不变。
- MCP 线缆名将规范名中不属于 `[a-zA-Z0-9_-]` 的字符逐个替换为 `_`（如 `mcp.demo.lookup` → `mcp_demo_lookup`）。保留 `call` 和全部内置原生线缆名。按规范名顺序分配，冲突或超过 64 字节时缩短前缀并追加 `_` 和规范名 JSON 字符串的 SHA-256 前 8 位十六进制数，仍冲突时再追加 `_1`、`_2` 等，始终限制在 64 字节内。派发和回放共用本代映射。原生 MCP 与内置工具规范名相同时，只投影该 MCP 定义。
- `no_local_tools` 隐藏本地工具，仍可直接使用原生 MCP。`text_only` 禁用工具。系统消息的目录文本仅列出未原生投影的简短说明，`system.tools` 仍保留所有说明。Anthropic 只在最后一个工具（`call`）挂 `cache_control`，全局保持 last system / last tool / last conversation block 三个断点。

未原生投影的 MCP、元工具（`tool.help`、`tool.cancel`、`wait`、`history.list`、`end`、`handoff`）、`shell.input` 与含顶层 `wait` 的调用均使用 `call`。原生工具也兼容以下调用形式。
```json
{
  "tool": "file.read",
  "action": "读取 host_sessions 的交接逻辑",
  "arguments": { "path": "src/main.pion", "offset": 0, "limit": 8192 },
  "wait": 10
}
```
- `action`（1–80 字，用户语言简短动词短语）直接驱动宿主实时活动胶囊显示，不传给具体工具；
- `wait`（可选，非负秒数，允许 `0`）控制本批 `auto-wait` 提前唤醒时间，不取消也不限制工具本身运行时长；
- `call` 的 provider schema 保持极简（仅类型与 `action` 长度约束，字段不带说明；唯一例外是 `wait` 带与 `shell_run` 相同的说明 `"Foreground wait seconds (omit for 45s default; 0 backgrounds immediately)"`），由 `default_prompt()` 直接给出 `{"tool":"<name>","action":"<label>","arguments":{...}}` JSON 骨架，元工具与未原生投影的 MCP 工具经 `call` 调用。原生 MCP 工具可直接按暴露的 schema 调用，无需先调 `tool.help`。`agent_runtime` 解析 `call` 后，若 `tool` 不含 `.`、本身未注册且 `tool + "." + action` 是已注册工具（模型把 `shell.run` 拆成 `{"tool":"shell","action":"run"}`），则把调用目标规范化为拼接名（同步写回调用记录的 `tool`）后再做参数修复与授权；`parse_call` 自身的严格校验不变，其余未知工具仍返回 `Unknown tool`；
- `agent_runtime` 在 `parse_call` 前还做四类无歧义规范化（凭据拦截 `blocked` 的调用一律不做，直接报凭据错误）：① `call` 的 `tool` 缺失、为空或非字符串时，扫描除 `tool`/`action`/`arguments`/`wait` 外的顶层键，若**恰好一个**键的字符串值是已注册工具名（如 `{"shell":"shell.run",...}`、`{"tool_name":"file.edit",...}`），把该键改名为 `tool`；零个或多个命中不猜测，已有非空 `tool` 不从其他键推断。② 部分 OpenAI 兼容服务端的 XML 工具调用解析器在模型漏写 `</arg_value>` 时会把后续 `<arg_key>...</arg_key><arg_value>...` 片段吞进 `tool`（如 `stillfail.chat_history<arg_key>action</arg_key><arg_value>read`、`tool.help<arg_key>action<arg_key>inspect`、`tool.help<arg_key>to<arg_key>inspect`）：当完整 `tool` 及其经本代目录映射的规范名均未注册，且 `tool` 在非空前导名后包含 `<arg_key>` 并紧跟键名与键值标签分隔符（`</arg_key>`、`<arg_value>` 或第二个 `<arg_key>`），同时该前导名（或经本代目录映射后的规范名）是已注册工具时，将 `tool` 还原为该规范名；若被吞入的键为 `action` 且原 `action` 缺失、为 `null` 或空白，则一并还原其非空值（其余键、无分隔符残片或未注册工具不猜测；`Handoff` 阶段同样先检查 `!blocked` 再按此规则还原 `handoff` 调用，并对超过 80 码点的还原 `action` 按 UTF-8 安全 80 字节前缀截断）。XML 修复、`call` 和直接调用的完整 envelope 均优先保留已精确注册的 `tool`，若 `tool` 为未注册的字面量 `"call"`、`arguments` 为对象且 `action`（或其经本代目录映射后的规范名）是已注册工具，则把该工具名提升为 `tool` 并用自动 `action` 替换；其余未注册的名称才按本代目录把内置或 MCP 线缆名映射为规范名（如 `file_read` → `file.read`），再处理 `action`，未映射的名称不变；③ provider 调用名不是 `call` 时先按本代目录把原生线缆名映射为规范名（`shell_run` → `shell.run` 等）。若规范名已注册且参数为 JSON 对象，本代原生 MCP 调用（含线缆名与规范名相同的工具）始终将整个对象原样作为 `arguments` 并生成自动 `action`，其中的 `tool`、`action`、`arguments`、`wait` 都是业务参数。其余调用的参数已是带非空 `action` 与对象 `arguments` 的 envelope 时补上缺失的 `tool`，否则视为该工具的参数，包装成 `{"tool":<规范名>,"action":<自动 action>,"arguments":<参数>}`；`shell.run` 参数里非 `null` 的 `wait`（前台等待秒数）提升为 envelope 顶层 `wait` 并从 `arguments` 删除（`call` envelope 自身没有顶层 `wait` 时，其 `shell.run` 的 `arguments.wait` 同样提升），之后照常由 `parse_call` 校验范围（非法值报 `invalid wait`）并参与 `auto_deadline`，回放时按带 `wait` 的调用经 `call` envelope 重放；④ `call`（经 ①② 修复后）的 `tool` 是已注册工具且 `arguments` 为 JSON 对象时，`action` 缺失、为 `null` 或 trim 后为空则填入自动 `action`，为 trim 后超过 80 个 UTF-8 码点的字符串则写回 trim 后文本的 UTF-8 安全 80 字节前缀；其他类型的 `action`、未注册工具与非对象 `arguments` 不动，照常由 `parse_call` 报错。自动 `action`（1–80 字节，UTF-8 安全截断）对 `shell.run` 取 `command` 首个非空行 trim 后截至 64 字节（空命令为 `run command`），对 `file.*` 取 `<规范名> <path>` 截至 80 字节（无 `path` 时为规范名），对 `wait` 取 `wait <seconds>s`（无非负整数 `seconds` 时为 `wait`），对 `tool.help` 取 `tool.help <tool>`、对 `tool.cancel` 与 `shell.input` 取 `<规范名> <invocation_id>`（截至 80 字节，参数为空时为工具名），对 `end` 取 `end`，其余工具取规范名截至 80 字节；未注册的调用名（含 `no_local_tools` 下的 `shell_run`）仍报 `Only call is supported`。规范化结果同步写回调用记录的 `tool`/`action`/`arguments`，之后照常经过 `parse_call` 严格校验、拆名拼接、参数修复与 `authorize`（policy、`deny`、`no_local_tools`、`known_tools` 版本检查均不变）。`parse_call` 校验失败的报错保留原前缀并在末尾指出具体缺项或错项（如 `: missing "tool"`、`: invalid "action" length`、`: "arguments" must be an object`）。未通过 `call` envelope 校验（`Only call is supported` 或 `parse_call` 失败）且未触发凭据拦截的调用，若原始参数能解码为 JSON 对象，调用记录另存 `raw_arguments`，向模型回放历史时原样使用该原始参数对象，而非带占位工具名的 envelope（调用记录的 `tool` 占位仅供宿主事件读取）；原生线缆名调用另存 `raw_name`（含与规范名相同且本代仍暴露的名称）；凭据拦截 `blocked` 的调用绝不保存或回放 `raw_arguments`；
- **历史回放**（`wire_call(inv, entries)`，四协议共用）：有对象 `raw_arguments` 时原样回放，`raw_name` 仍在本代暴露列表中则用该原名，否则用 `call`；否则调用不含 `wait`、`tool` 是本代暴露的原生内置或 MCP 工具且 `arguments` 为对象时以原生线缆名直接回放参数（不包 envelope）；其余（`runtime.notice`、`handoff`、带顶层 `wait`、未原生投影的 MCP、元工具）回放为 `call` envelope；
- 每个工具独立持有 opaque `ToolVersion`：初始 generation 与交接时下发全部工具的简短初始说明并记入 `known_tools`（内置工具的说明后附一行紧凑参数签名，如 `{path:string,old:string,new:string,all?:boolean}`，上限 240 字节且 13 个内置工具全部完整保留；MCP 简短说明截断到 180 字节后，若 `parameters` 为含非空 `properties` 的 JSON Schema 对象，再追加紧凑参数签名 `{req:type,opt?:type}`——必填参数按字典序排在最前、可选参数按字典序排列并在超 240 字节时以 `,...}` 截断，完整原生定义仍单独存放于 `mcp_native`；校验失败时的内联 `Expected:` 签名放宽至 360 字节并展开至多 12 项短字符串枚举，且顶层缺失必填 `action` 时附 `(pass inside "arguments")` 提示；经 `call` 调用且 `arguments` 缺少必填 `action`、而 `call` 外层 `action` 恰好命中该工具 schema 中 `properties.action.enum` 某一项时，无歧义回填至 `arguments.action`）；模型按需调 `tool.help` 获取完整说明与参数定义（内置签名或 MCP JSON schema）（结果投递到模型请求后才更新 `known_tools`）；`announced_tools` 与 `known_tools` 在创建及切代时均从初始目录版本初始化并写入快照。每步对照 `announced_tools` 计算增删改，通过 `runtime.notice` 通告一次并折入已通告版本。移除同时删除已读版本，改版通告不代表已读新版本。执行前版本不匹配则拒执行并返回版本更新提示，绝不产生脏副作用。
- 混合投影只在 `agent_model` 与 `agent_runtime` 入站层做名称映射，`monoid-rpc/1` 不变，调用记录始终保存规范名。

### 8.2 内置本地工具全清单
| 工具名 | 职责与核心约束 |
|---|---|
| `file.read` | 默认按行读取：未给 `offset` 与 `limit` 时（含只给 `path`，或给了 `start_line`（≥ 1，默认 1）/`line_count`（1–2000，默认 2000））读取 UTF-8（≤ 16 MiB）文本，每行输出 `<行号>\|<文本>`，在 48 KiB 前的完整行边界停止，返回 `size`、`total_lines`、`start_line`、`end_line`、`eof`、`content`；未显式给行字段时，二进制、超过 16 MiB 或首行就超过 48 KiB 的文件回退为 `offset=0, limit=49152` 的字节读取（二进制照常返回 `base64`；该原始结果经 `executor::normalize` 后，只有文本 `content` ≤ 48 KiB 豁免 32 KiB 落盘阈值，`base64` 大页编码后超过 32 KiB 仍落 artifact 预览）；显式给行字段时，二进制或超过 16 MiB 仍报 `line reads require UTF-8 up to 16 MiB`，起始行单行超过 48 KiB 报 `line <start_line> exceeds 48 KiB; use byte offset/limit`（绝不返回超 48 KiB 的 `content`）。给了 `offset` 或 `limit` 且没有行字段时按字节分页（默认 `limit` 49152 字节，最大 1 MiB）；行字段与非零 `offset` 同传报 `cannot combine offset with start_line/line_count`；原生 `file_read` schema 的属性顺序为 `path`、`start_line`、`line_count`、`offset`、`limit`、`crop`，每个属性都带简短 `description`（`offset`/`limit` 明说是原始字节、不是行号/行数；`crop` 为 `{x,y,width,height}` 原图像素区域对象，支持 1:1 无损局部放大，不可与行/字节分页同传，也不支持非图片文件），仍为 `required: ["path"]`、`additionalProperties: false`；按文件头魔数自动识别 PNG/JPEG/GIF/WebP（`<= 20 MiB`，要求 `offset=0`）走多模态 `images` 通道；支持 `agent://history/<event-id>` 委托 `SessionQuery` 读旧历史 |
| `file.read` / `file.write` / `file.edit` 缺失或空白 `path` | 直接报 `missing required parameter "path"`，绝不回退 `.`；仅 `file.list` / `file.glob` / `file.grep` 缺省为工作区根；参数修复把唯一的 `file_path`、`file`、`filename` 别名改名为 `path` |
| `file.write` | 原子/创建写文件，父目录缺失时先逐级创建（不创建根目录），`create_new: true` 对已存在文件仍报错，返回写入字节数 |
| `file.edit` | 唯一匹配或显式多处替换，冲突报错不盲改：零命中报 `edit conflict: old text not found in <path>`，未设 `all` 时多命中报 `edit conflict: old text matched <n> times; provide more context or set all:true`；命中数按可匹配的起始偏移计，重叠的也算（`aaa` 中的 `aa` 记 2 次）。可改传 `edits: [{old,new,all?}]`（不能与带实质值的顶层 `old`/`new` 同传，不能为空数组；结构化输出模型补齐的占位值不算冲突：非空 `edits[]` 旁缺失、`null` 或空串 `""` 的 `old`/`new` 被忽略，`edits: []` 旁有非空字符串 `old` 与字符串 `new` 时按单处编辑处理并返回 `{bytes}`，否则仍报 `edits must be a non-empty array of {old,new,all?}`；真冲突报 `give either old/new or edits, not both`），在内存副本上按顺序逐条应用，任一条失败整批不写盘并报 `edit[<i>] conflict: ...`，全部成功后一次原子写入并返回 `{bytes, edits_applied}`；单编辑仍返回 `{bytes}`。精确字面匹配零命中时才依次尝试两种确定性改写，且仍要求唯一命中（或 `all` 下 ≥ 1）：① `old` 每个非空行都带 `<数字>\|`、`<数字>: ` 或 `<数字>\t` 行号前缀（可有前导空格）时剥离后匹配，`new` 每个非空行也带前缀时同步剥离；② 文件含 `\r\n` 而 `old` 只含 `\n` 时把 `old` 与 `new` 的换行写成 `\r\n`；两者也可叠加。所有改写（按改写后的 `old` 去重）都会检查：两种以上不同改写同时在文件中命中（可能是不同片段）视为歧义，报 `edit conflict: old text matched ambiguously; provide exact text without line-number prefixes`，`all` 也不放行，不改文件。参数修复把被写成 JSON 字符串的对象数组 `edits` 解码，并把元素内唯一的 `old_string`/`old_text`、`new_string`/`new_text` 别名改名 |
| `file.list` / `file.glob` / `file.grep` | 目录列举、`.gitignore` 感知路径匹配（复用 `pion-packages/glob`）、正则检索（复用 `pion-packages/regex`），结果有界截断；根路径先去掉尾部 `/`（`/` 本身保留），相对路径不带前导 `/`。`file.glob` 和 `file.grep` 跳过无法列举的子目录，保留其他匹配，仅在有跳过时返回整数字段 `skipped_dirs`，值为列举失败的子目录数；根路径列举失败仍报错，以下单文件回退除外。`file.grep` 的 `path` 可以是目录或单个文件：路径不能列举时按单文件读取，UTF-8 文本逐行匹配（按真实行计，与 `file.read` 和 GNU `grep` 一致：空文件 0 行，末尾 `\n` 之后的空段不算一行，在 `matches`、`files_with_matches` 与 `count` 三种模式下都不参与匹配、计数或上下文，中间空行照常参与，例如 `"x\n"` 只有一行 `"x"`，`"x\n\n"` 有两行 `"x"` 与 `""`），条目 `path` 为调用给出的 `path`（缺省为解析后的路径），二进制文件返回空结果，读也失败时返回原列举错误。可选 `include`（glob，经 `glob::compile`，非法报 `invalid include glob`）只检索相对路径或文件名匹配的文件（`*.c` 同时命中根目录与子目录），单文件不匹配时返回空结果；`case_insensitive: true` 以 `(?i)` 前缀编译正则；`files_only: true` 时每个命中文件只返回一条 `{"path"}` 并跳过该文件其余行。可选 `mode`（`"matches"` 默认 / `"files_with_matches"` / `"count"`，其他值或非字符串报 `invalid mode: expected matches, files_with_matches or count`；`null` 或空串视为缺省）：未传 `mode` 时 `files_only: true` 等价 `files_with_matches`；`files_only: true` 同时显式给出非 `files_with_matches` 的 `mode` 报 `files_only: true conflicts with mode "<mode>"`。`count` 模式对每个有命中的文件返回 `{"path","count"}`（`count ≥ 1`），顶层附整数 `total_matches`（本次已扫描文件的全部命中数，含被 `offset` 跳过的文件，受 100,000 条目扫描、单文件 2 MiB 与收满 `limit` 即停的约束）。可选 `context_lines`（整数 ≥ 0，默认 0，超过 20 钳位到 20）只在 `matches` 模式生效：每个命中行前后各附至多 `context_lines` 行上下文条目 `{"path","line","text","context":true}`（普通命中条目仍为 `{"path","line","text"}`，文本同样截断到 512 字节），同文件内每行至多输出一次，既是命中行又落入相邻命中上下文的行只作为命中行输出；收满 `limit` 后只补最后一个命中的后续上下文，遇到下一个命中行即停。可选 `offset`（整数 ≥ 0，默认 0，按 64 位整数原值计、不截断）先跳过前 `offset` 条命中再收集：`matches` 按命中行计（被跳过的命中不带上下文，但可作为后续命中的前置上下文出现），`files_with_matches` 与 `count` 按命中文件计。`limit`（默认 100，钳位 1..1000）在 `matches` 模式按命中行计（不含上下文条目），其余模式按文件计；`truncated` 在收满 `limit` 时为真。`context_lines`/`offset` 为负数或非整数报 `invalid <name>: must be an integer >= 0`，`null` 视为缺省。目录与单文件检索均支持上述参数。单文件与目录检索每个文件只扫前 2 MiB（2,097,152 字节，切点落在多字节 UTF-8 字符中间时退回到完整字符边界再校验，前段匹配照常返回）；任一参与检索的文本文件超过 2 MiB 被截断时结果 `truncated: true` |
| `shell.run` | Unix 按顺序选取 `/bin/bash`、`/usr/bin/bash` 中首个可执行的普通文件（任一执行位已设置），均不可用时回退 `/bin/sh`，以登录 shell 方式传 `-lc`（先读 `/etc/profile` 与 `~/.bash_profile`/`~/.bash_login`/`~/.profile` 等，使 conda、Homebrew、cargo、nvm、pyenv 等由 profile 激活的工具链排在 `PATH` 最前）；Windows 使用 `cmd.exe /d /s /c`。Unix 由 `agent_tools::shell_argv` 构造（普通与 `pty: true` 共用）：spawn 前把子进程本应继承的 `PATH`（`env_set` 显式给的 `PATH`，否则当前进程 `PATH`；`clear_env` 或 `env_unset` 含 `PATH` 时为空）经私有变量 `_MAR_PARENT_PATH` 传入，命令前加一行 POSIX sh 前导（`login_prologue`，在 profile 之后、用户命令之前执行）：需要合流时（普通 `shell.run` 的独立模式）先 `exec 2>&1`，使前导自身的错误也进日志；再把 `_MAR_PARENT_PATH` 中当前 `PATH` 尚未包含的非空目录按原顺序追加到末尾（找回被 `/etc/profile` 或 macOS `path_helper` 重置掉的 CI `GITHUB_PATH` 等目录），随即 `unset _MAR_PARENT_PATH` 及循环临时变量（用户命令看不到任何 `_MAR_*` 变量）；Unix 下非空 `cwd` 在建日志与 spawn 之前经 `resolve_shell_cwd`（`fs::canonicalize`，且须为已存在目录，否则返回工具错误）一次性解析为绝对物理路径，spawn 的 `chdir` 与前导共用该路径：前导 `cd -P -- <单引号转义的路径> || exit 1` 回到目标目录（profile 可能 `cd`；相对路径、符号链接与 `..` 不会被二次解析）；独立模式（`private_env`）再对 `env_unset` 中合法的 shell 变量名（`[A-Za-z_][A-Za-z0-9_]*`，其余忽略）执行 `unset`，防止 `~/.profile`/`~/.bashrc` 重新导出凭据，失败（如 profile 把该变量设为 `readonly`）时 shell 立即非零退出：bash 输出诊断，再由前导写 `mar: failed to unset protected environment variable` 并退出 1；dash/POSIX sh 把 `unset` 作为 special built-in，直接报错退出（通常为 2）。`cd` 或 `unset` 失败都以非零退出码结束，绝不运行用户命令（fail-closed）；全部成功时用户命令开始时 `$?` 为 0。前导占用户脚本前一行，bash 报错行号相应加 1。在独立进程组（`new_process_group: true`）执行命令，将标准输出和标准错误实时写入 `artifacts/live-<invocation-id>.log`（独立模式下 Unix 由 shell 合流，Windows 分别跨块脱敏后写入同一日志），`ToolResult` 返回 `exit_code`、`path`、`tail`、`outcome`、`truncated` 与 `total_bytes`（日志总字节数）。日志 ≤ 32768 字节时 `tail` 为全文、`truncated: false`；更长时 `truncated: true`，`tail` 为前 8192 字节（去掉末尾被切断的 UTF-8 序列）+ `\n... [<省略字节数> bytes omitted; full log: <path>] ...\n` + 后 24576 字节（跳过开头最多三个 UTF-8 续字节）；任一段不是合法 UTF-8 时为 `Binary output in artifact`。取消或超时终止进程组，默认宽限 2000 毫秒。独立模式下正常退出或终止返回后，对输出管道再做至多 64 轮非阻塞读取，捕获宽限期内积压的输出，不等脱离的子进程关闭管道，再刷新各流的脱敏缓冲并写入日志。独立模式区分两类错误：某一管道读取失败只停止读取该管道，另一管道照常排空，运行仍等到子进程退出、超时或取消并返回真实退出码与 outcome；日志写盘错误（脱敏后写入或刷新缓冲失败）在运行中、正常退出后与终止后一律作为工具错误返回（取消后同样按 `Failed` 结算并保留该错误，不改写为 `Cancelled`；启动前取消仍为 `Cancelled`），绝不静默丢弃；未传 `wait` 时前台最多等待 45 秒（§9.1），工具描述提示超过 45 秒的命令显式传 `wait`；`pty: true` 见下一行 |
| `shell.run { pty: true, cols?, rows? }` | 交互式终端（`[TOOL-14]`）：经 `std/proc` 的 `pty_spawn` 在新伪终端上运行（POSIX 子进程 `setsid` 自成会话与进程组并以该终端为控制终端，Windows 用 ConPTY），终端默认 120 列 × 40 行，`cols` clamp 到 20..500、`rows` clamp 到 5..200，shell 选择、启动参数与环境均与普通 `shell.run` 相同（Unix 同样 `-lc` 登录 shell 加同一前导：追加父 `PATH`、回到 `cwd`、独立模式 fail-closed 二次 `unset` 凭据，但不加 `exec 2>&1`，终端本身合流；独立模式 `protection` 去凭据、保底 `AI_AGENT=mar`），另保底 `TERM=xterm-256color`；stdout/stderr 合流为终端输出（含回显与 `\r\n`），逐块写入同一 `live-<invocation-id>.log`（独立模式经 `redact_chunk` 脱敏后才落盘），结果字段与普通 `shell.run` 相同。取消或超时向整个进程组发 `SIGTERM`，2000 毫秒宽限后 `SIGKILL` 并收尸，outcome 分别为 `Cancelled`/`TimedOut`；领头进程退出后至多再收 1 秒终端输出即结算，残留进程不能拖住结果。调用方未提供 `PtyLink`（`executor::local` 的 `link` 为 `None`）时对 `pty: true` 报错，绝不退化为无终端运行；虚拟 testkit 的 `ProcessSpawner.interactive` 立即结束并关闭链接 |
| `shell.input` | `{ invocation_id, data?, eof?, settle_ms? }` 向本进程内**仍在运行**的 `shell.run { pty: true }` 写入：`data` 在 Unix 原样写入，Windows ConPTY 将 CRLF 和单独的 LF 转为 CR（Enter），原有 CR 保持不变，`eof: true` 再写一个 `^D`（`\x04`）。Windows ConPTY 同样发送此字节，不转换为 `cmd.exe` 常用的 Ctrl+Z（`\x1a`）加 Enter，目标程序可能不会将其视为 EOF。`settle_ms` 默认 300，clamp 到 0..5000：写入后等待目标回应，目标退出、或日志增长后静默 ≥ 60 毫秒即提前返回。结果 `{ invocation_id, written_bytes, eof, running, elapsed_s, output_bytes, idle_s, path, tail }`（`written_bytes` 为入队时原始输入的字节数，不含追加的 EOF，Windows 换行转换不改变此计数，`tail` 为日志末尾至多 4096 字节，规则与 §9.1 进度快照相同，独立模式再脱敏）；线缆文本为 `[pty invocation_id=<id> written_bytes=<n> eof=<b> running=<b> elapsed=<N>s output_bytes=<B> idle=<M>s log=<path>]` 加换行与 `tail`，失败仍为紧凑 JSON。目标未知、不是 PTY、已有结果、已请求取消、不在本进程的输入表（含崩溃恢复后）或已退出时一律 `Failed` 且 `error` 为 `pty invocation is not running`，**绝不重放或重启目标命令**。与 `shell.run` 同受 `text_only`/`no_local_tools` 禁止 |
| `tool.help` | 查询指定工具当前版本的详细说明与参数类型定义 |
| `tool.cancel` | 先持久化 `ToolCancelRequested`，再通知 `ToolExecutor` 发取消信号，**等到目标真实 `ToolResult` 落盘后才返回**（明确区分已取消/提前完成/失败/未知） |
| `wait` | 显式等待指定秒数或直到后台工具/新输入到达 |
| `history.list` | 基于 `SessionQuery` 分页检索历史事件摘要与 `event_id` |
| `end` | 独立 CLI 模式或需显式确认结束时，确认（含 `acknowledge_outstanding`）本轮结束 |

### 8.3 宿主 MCP 客户端与权限硬门禁（`[MCP-01]`、`[MCP-02]`）
- `open` 和 `retune` 分别控制 `text_only`（禁用全部工具）、`no_local_tools`（禁用本地文件与 shell 工具，含 `shell.input`）、`host_isolated`（隔离上下文，保留宿主授权工具）及 `mcp_servers: Array[{ name, unix_sock?, url?, path?, token? }]`（含主服务和多个托管 MCP）。显式指定 Unix 套接字时失败不得静默回退。
- 默认连接宿主聚合的 `/mcp` 端点。服务数组也支持 `/mcp/core`、`/mcp/x/<server>` 分拆，不在本地重复挂载第三方 MCP。
- **双传输优先级**：
  1. 首选 POSIX Unix Domain Socket `unix://<data>/run/mcp.sock`，路径依次取显式 `path`、`url` 的路径、默认 `/mcp`。只允许上述三类路径。配置非空 token 时必须携带 `Authorization: Bearer <mcpToken>`。
  2. 回退 `http://127.0.0.1:<port>/mcp` + `Authorization: Bearer <mcpToken>`（未提供 sock 时，强制非空 token）。
- MCP Streamable HTTP 支持 SSE 响应和 `tools/list` 分页。HTTP 与 stdio 初始化均提议 `2025-11-25`，也接受 `2025-06-18`、`2025-03-26`、`2024-11-05`。缺失或未知版本使握手失败。后续 HTTP 请求的 `MCP-Protocol-Version` 使用协商结果，重新初始化后随会话一起更新。
- 将宿主全部工具（`chat_post`、`chat_state`、`chat_create`、`session_send`、`station_task`、`vault_*`、`job_*` 等）和托管 MCP 的工具动态投影进 `ToolRegistry`。主服务沿用既有宿主命名空间，第三方使用 `mcp.<server>.<tool>`，已具备命名空间的工具名原样保留。
- 带 `Mcp-Session-Id` 请求收到 404 时，清除旧 ID 并重新执行一次 `initialize`、`notifications/initialized` 和原请求，失败则上报 `tools_lost`。连接断开时禁止重放副作用。`isError` 的文本块或无文本时序列化的 content 经脱敏和截断（4096 字节）后进入失败结果的 `data.error`。
- 在 HTTP、SSE 和 stdio 的 `tools/call` 成功结果中，仅当 `result._meta["monoid/turn_terminal"]` 为布尔 `true` 且最终结果为 `Succeeded` 时，写入 `ToolResult.turn_terminal: true`。该扩展键与移除后为空的 `_meta` 不进入业务数据和大结果文件，保留其他字段。业务内容中的同名字段没有控制语义。普通结果、迟到通知及历史回放均不向模型投递控制标记。
- `retune` 立即移除被撤销的服务与工具，保留仍获授权的存活目录，异步发现完成后原子切换。冷恢复后首次启用 MCP 的调参在落盘后应答，随后首轮模型步骤等待当前目录发现完成。等待期间照常接收输入并响应 `status` 和取消请求，不消费输入或误报移除。共用调度器限制首次发现总时长为 10 秒，超时取消发现并报告 `tools_lost`，以可用目录继续，过期发现结果不得覆盖新目录。后续热更新不阻塞模型步骤。
- **不可达上报**：MCP 端点连接拒绝/断开时，向宿主上报 `tools_lost` 事件（对齐宿主 `RuntimeEvent::toolsLost`）。
- **硬权限门禁与本地 Schema 校验**：`ToolRegistry` 按调用上下文角色执行工具白名单/黑名单拦截——在子任务或显式 `policy.deny_speaks` 上下文中，`SPEAKS` 类工具在进入 `ToolExecutor` 前即被硬拒绝，包括 Slack、飞书写操作。单独 `host_isolated` 不禁止 `chat_state`、`chat_create` 或 `session_send`，始终尊重宿主的工具列表和 `policy.deny`。对 `station_tool` 包装的目标与其参数递归执行同一权限检查，无 `arguments` 时允许省略 `name` 或以空名列举，带名称时仅允许查阅策略准许的目标说明。显式非字符串名称或有参数却缺少目标时拒绝。实际调用递归校验写权限，最多八层。权限与版本检查通过后，凡已注册对象形式 JSON `inputSchema` 的 MCP 工具，`authorize` 在派发到远端 MCP 服务前按其 schema 在本地校验 `arguments`（含 `required`、`additionalProperties: false`、`type`、`enum`、`const` 及嵌套 `properties`/`items`/`allOf`），发现缺失必填参数、未知参数或类型/枚举错误时直接本地拒收、列出具体参数名并在有 `properties` 时附带 `Expected: {req:type,opt?:type}.`，绝不转发到 station 或远端 MCP 服务。

### 8.4 受监督 `ToolExecutor`（`[TOOL-10]`..`[TOOL-12]`、`[TOOL-14]`）
- 一批 `ToolInvocation` 落盘后并发派发到独立受监督工作线程，不设全局工具并发名额；
- 所有参数错误、I/O 错误、超时、取消与异常全部收敛为规范 `ToolResult`，绝不打崩 runner；
- 执行表保留在途调用直到真实结果进入 runner 队列，runner 先取执行表快照再消费队列，避免把「刚完成尚未消费」误判为崩溃中断。
- **PTY 输入路由（`[TOOL-14]`）**：无锁、无共享可变状态。`agent_tools::PtyLink { input: Channel[PtyInput], exited: AtomicInt, queued: AtomicInt }`，`PtyInput { data: String, eof: Bool }`：一次 `shell.input` 只入队一条消息，`data` 与 `eof`（`^D`）不会被另一请求插队。入队先用 `queued` 预占 64 个槽位之一再 `send`，通道永不阻塞发送方；每次入队前先查取消（`cancelled`）与目标是否仍在运行（否则 `pty invocation is not running`），已取消的输入绝不进入终端；队列满时每 10 毫秒重试。只有 `run_slot` 单线程事件循环持有 `ptys: Map[invocation_id, PtyLink]`：启动 `shell.run { pty: true }` 时先建链接存表再交给工作线程，`Mail::Tool` 到达时先 `finish` 再删表项；`dispatch` 先按持久状态校验 `shell.input` 目标（同会话、`shell.run`、`pty: true`、无结果、未请求取消、仍在 `live`），执行器再查表，任一不满足即 `pty invocation is not running`。PTY 工作线程每轮只做有界的工作，不论程序是否读输入、是否不停输出，都不会卡住取消、超时与收尸：先查取消与超时；待写队列写空后再取至多 64 条输入进来（程序不读输入时背压留在 64 槽链路队列上，内存有界），以 0 毫秒超时（`pty_write_timeout`）每轮写至多 1 块 ≤ 256 字节（连同回显远低于 macOS 1 KiB 终端队列，写一块就排空一次输出，回显不会被内核丢弃），终端暂无空间（`TimedOut`）就留到下一轮，终端拒收输入（例如程序已退出尚未收尸，`EIO`）只停止后续写入并丢弃余下输入，运行仍按真实退出码结算；再读至多 8 块输出（首块：本轮写入有进展且仍有待写时 0 毫秒，写背压时 5 毫秒，否则 20 毫秒；其余 0 毫秒）；最后每轮必查 `pty_try_wait`。终端以 `kill_group_on_reap` 启动，收尸 leader 时同组残留进程（含忽略 `SIGTERM`/`SIGHUP` 的后代）一并被 `SIGKILL`；leader 结算后输出静默一轮或满 1 秒即收束；进程结算后先 `exited = 1` 并关闭通道，迟到的 `shell.input` 发送失败即报同一错误。崩溃恢复后的新进程输入表为空，旧终端随旧进程关闭 master 收到挂断，冷恢复照 §3 把它结算为 `Interrupted`。

---

## 9. Turn、Steer、Auto-Wait、Cancel 与典型故障时序

### 9.1 `auto-wait` 唤醒规则（`[WAIT-01]`、`[WAIT-02]`）
同批工具调用取所有显式 `call.wait` 与 `wait` 工具的最小值；全批未提供时回退默认 **45 秒**（`agent_core::DEFAULT_AUTO_WAIT_SECONDS`，兼顾一次常规构建步骤与尽快发现卡住的后台命令）。`wait` 工具自身的截止时间与批次 auto-wait 截止同以该批 `StepCompleted.completed_at_ms` 为基准（不以提交后再读的时钟为准），`wait` 的截止取 `min(自身 seconds, 批次 auto-wait 截止)`（同批更短的 `wait` 字段或并行 `wait` 会提前收口），到点时先结算 `wait`（`timed_out: true`）再判定批次；批次 auto-wait 以其他原因结束（含宿主 `background_tools`）时，未到期的 `wait` 在下一步开始前以 `timed_out: false` 结算，`wait` 绝不会被当作后台调用返回 `pending` 占位。批次等待信息落盘，崩溃/恢复不重置倒计时。以下任一条件满足即提前结束 `auto-wait` 并进入下一步决策：
1. 本批工具全部完成；
2. 达到最短 `wait` 期限（未完成工具继续后台运行，以「仍未完成」合法占位交付本轮，占位 `message` 以 `Still running in background.` 开头并指引经 `call` 调 `wait`（`{"seconds":N}`，勿用 shell `sleep`）等待或调 `tool.cancel` 停止，后续完成时追加运行时通知）；
3. 收到新的唤醒 mailbox 输入（用户 `steer` 插话）。

**MCP 终态批次**。折叠 `AutoWaitEnded(BatchCompleted)` 时，若当前 `step_id` 有尚未投递的 `turn_terminal: true` 工具结果、全部待投递调用（含更早的后台调用）均已 `Succeeded`，且没有未消费输入，则确认结束。运行时沿正常的 `TurnFinished(Finished)` 路径返回 `completed`，不再请求尾轮模型，`mar run` 退出码为 0。任何失败、取消、中断、超时、未完成工具或插话都阻止该信号确认结束，即便同批有 `end`。撤销结束确认时同步清除 `acknowledged`，后续步骤的未完成工具仍需显式确认。旧批的迟到信号不跨批生效。取消请求仍按 §5.2 优先处理，下一轮输入按原顺序补齐工具结果。

**实时进度快照（`[WAIT-03]`）**：`StepCompleted` 折叠进 `pending_tools` 的每个调用记录 `started_at_ms = completed_at_ms`（只取自事件，回放确定）。`auto-wait` 以 `TimedOut` 结束时，runtime 为每个无结果且不是 `wait` 的待办工具采集只读快照 `{invocation_id, tool, action, elapsed_s}`，`shell.run` 若 `artifacts/live-<invocation-id>.log` 存在再加 `output_bytes`（日志字节数）、`idle_s`（日志为空时等于 `elapsed_s`，否则为 `now - mtime`）、`path` 与 `tail`（日志末尾至多 4096 字节，去掉两端被切断的 UTF-8 序列，其余非 UTF-8 为 `Binary output in artifact`；独立模式再用 `protection.secrets` 脱敏一遍）。秒数为 `max(0, Δms / 1000)`。快照经 `Ports.probe(path) -> Option[(size, mtime_ms, tail_bytes)]` 边界端口读取，`agent_core` 不做 I/O。非空时作为 `running` 写入 `AutoWaitEnded`；fold 把匹配快照（去掉 `invocation_id`/`tool`/`action`）记为对应待办的 `live`，占位结果 `data` 在 `pending`/`invocation_id` 之后、`message` 之前并入其中的 `elapsed_s`/`output_bytes`/`idle_s`/`path`/`tail`；无 `running` 的旧事件与无快照的占位保持原结构。显式 `wait` 到期（未取消）时同样为除 `wait` 外的无结果待办采集快照，非空时作为 `running` 数组写入该 `wait` 的 `ToolResult.data`（`{"timed_out":true,"running":[...]}`），否则保持 `{"timed_out":true}`。

### 9.2 核心验收故障场景时序（「执行中叫停 + 宿主重启 + 迟到结果」）
```mermaid
sequenceDiagram
    participant User as 用户
    participant St1 as 宿主 (旧)
    participant Run as 进程托管器
    participant Ag as agent-runtime
    participant Tool as shell.run 进程组
    participant St2 as 宿主 (新)

    St1->>Run: prompt(input_id=101)
    Run->>Ag: prompt(input_id=101)
    Ag->>Ag: fsync(InputAppended, TurnStarted, StepStarted, StepCompleted, ToolInvocation#T1)
    Ag->>Tool: spawn(new_process_group, live-T1.log)
    Ag-->>Run: live(tool start T1)
    Run-->>St1: live(tool start T1)

    User->>St1: 叫停 (Stop)
    St1->>Run: cancel(turn_id)
    Run->>Ag: cancel(turn_id)
    Ag->>Ag: fsync(TurnCancelRequested)
    Ag->>Tool: SIGTERM(-pgid) -> grace -> SIGKILL(-pgid)

    Note over St1,St2: 宿主此时升级/重启 (Handover)
    St1--xRun: 断开连接 (detach, 不杀 runner)
    Tool-->>Ag: 进程退出 / 迟到结果到达
    Ag->>Ag: fsync(ToolResult#T1[Cancelled], TurnFinished[Cancelled])
    Ag-->>Run: turn_ended(aborted) [缓存在 runner]

    St2->>Run: adopt(from acked offset)
    Run-->>St2: 重放未确认行 turn_ended(aborted)
    St2->>St2: 更新 turns.outcome='aborted'，保持停工不重跑
```
*(若在 `Tool` 运行期间是 `agent-runtime` 自身被 `SIGKILL` 杀掉，则新拉起的 `agent-runtime` 以 `open(session_id, recover_only=true)` 启动：反向扫描段尾发现 `#T1` 无 `ToolResult` → 落盘 `ToolResult#T1[Interrupted, "结果未知"]` + `TurnFinished[Interrupted]` → 回报宿主，绝不重跑 `#T1`。)*

---

<a id="host-protocol"></a>

## 10. 宿主协议与双引擎接入契约

### 10.1 宿主通信协议（NDJSON JSON-RPC over stdio，参考 `pi --mode rpc` + Codex）
所有消息为单行 UTF-8 JSON，由进程托管器维护 stdin/stdout，行级确认偏移以支持无损热交接：

**宿主 → Runtime 请求**

无副作用探测 `agent-runtime --version` 输出 `agent-runtime <version> (protocol=monoid-rpc/1)`，不访问网络或写盘。

请求为 `{ id, method, params }`，以下列出各方法的 `params`。

- `open` 接收 `{ session_id?, data_dir, workspace, tmp_dir?, recover_only?, execution?, system_prompt, context_cap?, end_confirmation?, text_only?, no_local_tools?, host_isolated?, mcp_servers? }`。省略 `session_id` 时新建，传入时续开。会话目录为 `<data_dir>/<session_id>/`。仅 `recover_only: true` 时可省略 `execution`，恢复后须按 §3.3 先 `retune` 才能开始工作。
- `status {}` 完全只读，繁忙时立即应答，绝不排队等待回合结束。与 `open` 一样返回有界对账快照 `{ session_id, runtime_version, protocol_version: 1, config_revision, binding: { profile_id, model, protocol, workspace }, last_input_receipt?, unconsumed_input_ids: Array[String], last_consumed_input_id?: String, active_turn?: { host_turn_id, phase }, last_turn_outcome?, usage_watermark, background_tasks[], last_event_seq, recovered?: { interrupted_turn?, interrupted_tools[] } }`。热接管时可据此恢复被回收的 stdout 前缀中的收件和终态信息。`unconsumed_input_ids` 按接收顺序列出已落盘但尚未被 `StepStarted.input_ids` 消费的输入。`last_consumed_input_id` 是最近一次消费的最大输入序号。水位以十进制字符串传输，未消费的插话不得换新 ID 重投。
- `prompt`、`steer` 均接收 `{ host_turn_id, input_id, request_id, content_hash, text }`。遵守 §3.3。无活跃回合时新插话返回 `{ accepted: false, code: "not_running" }`，不启动回合。
- `cancel`、`background_tools` 均接收 `{ host_turn_id? }`。目标不匹配返回 `{ ignored: true }`。后者提前结束当前自动等待，工具继续后台执行。
- `compact { strategy?: "compaction" | "handoff" }` 单独开启一回合，成功时先发 `compacted` 再发 `turn_ended`。
- `retune { reason, execution, system_prompt?, context_cap?, text_only?, no_local_tools?, host_isolated?, mcp_servers? }` 遵守 §6.1、§8.3。
- `query_history { before?, after?, limit }` 按 §4.4 分页。
- `shutdown { grace_ms }` 请求优雅退出。

**Runtime → 宿主通知与应答**

- 应答为 `{ id, result | error }`。以 `prompt` 的成功应答确认输入已提交。
- 每条通知含进程内严格单调递增的 `seq: Int64`、`session_id` 和适用时的 `host_turn_id`。`turn_started` 含 `unprompted: Bool`，宿主 prompt 触发时为 false。宿主以 `last_event_seq` 去除重复通知。持久事件可附 `event_id`，瞬时 live 增量永不落盘。
- `live` 携带宿主 `LiveEvent`（`start`、`delta`、`end`、`phase`、`tasks`、`plan`）。内部以 `kind` 区分事件，`start`、`delta`、`end` 共用同一 `id`，起始项带 `step`，增量带 `field` 与 `text`。使用扁平结构 `{ event: "live", seq, session_id, host_turn_id, live: LiveEvent }`。
- 每次真实模型请求终态（包括带计量的失败、摘要与交接）发一次 `{ event: "usage", seq, session_id, host_turn_id, final: true, usage: Usage }`，按 §4.2 的 `call_id` 去重计费。`turn_ended.usage` 仅为本轮汇总，不再计费。
- `turn_ended` 含 `{ outcome: "completed" | "aborted" | "failed", failure_reason?, status_code?, message?, usage }`。Runtime 只给出 §6.3 的九种原因，`exited` 与 `other` 由宿主合成。
- `tools_lost` 必含 `why: String`，`fault` 必含 `fatal: Bool` 区分进程级不可恢复故障与单回合失败。

### 10.2 宿主集成清单（Node ↔ Pion 双端同步）
接入或调整运行时时，须同时核对宿主和客户端的完整运行时清单。
1. **运行时枚举与路由**：两套驱动与两端客户端使用相同的运行时标识和路由规则，复用全部 API 供应商、本地模型服务与宿主 OAuth 凭据下发机制。
2. **双引擎驱动与热交接**：
   - Node 端使用受监督的子进程驱动和可跨重启保活的进程托管器。
   - Pion 端实现预热、启动、进程身份校验、回合接管和独立的消息解析。双端均须支持 §3.3 的双向热交接。
3. **执行历史与冷归档复用**：宿主登记 `<data>/transcripts/<runtime>` 共享目录映射，直接以 `<session-id>/segments/*.jsonl(.zst)` 为权威执行历史，不维护第二份副本。
4. **独立 CLI 与可选薄 ACP 入口**：`agent-runtime run` 支持脱离宿主独立运行；`agent-runtime acp` 可选作为薄适配层供外部 ACP 宿主使用，不反向污染核心协议。

<a id="standalone"></a>
### 10.3 独立宿主与本地客户端（`[SHELL-01]`.. `[SHELL-06]`）

`mar update` verifies the signed HTTPS release feed and artifact before replacing the staged executable. `mar update --check` performs feed and signature checks without changing files. The staged binary passes `--version` probing after hash validation and before `atomic_swap`. Managed installs and missing release configuration fail closed.

1. `agent_shell` 是独立宿主。仅独立模式读取 `$MAR_HOME`（默认 `~/.mar`），`monoid-rpc`、无参数的 JSON `run`、`inspect`、`--version` 继续走原入口。发布可将同一入口命名为 `mar` 和 `agent-runtime`。`mar` 无子命令且未指定 `-p` 或 `--json` 时，仅在标准输入与输出都是终端时进入 TUI，否则保留行式聊天。`mar chat` 总是使用行式入口。无参数 `agent-runtime` 打印用法并返回 2。两个版本探针都包含 `(protocol=monoid-rpc/1)`。工作区取规范绝对路径，指令边界为最近含 `.git` 的祖先目录（包括当前目录）。仓库外，当前目录位于规范化的 `$HOME` 下时以该主目录为界，否则以当前目录为界。仅当前目录为文件系统根时允许以根为界，Windows 盘符根或 UNC 共享根停止向上查找。自边界到当前目录依次加载 `AGENTS.md` 和 `CLAUDE.md`，按规范路径去重，用不跟随链接的句柄读取。跳过边界外目标、坏链、非常规文件、不可读或非 UTF-8 文件，以及加入后总长度会超过 1 MiB 的段落，继续加载后续文件。`--no-agents-md` 关闭本次发现，已写入历史的内容遵守前缀不变原则。
2. `config.toml` 的四个协议名 `openai_responses | openai_chat | anthropic_messages | codex_responses` 映射至 §6 对应协议。预设定义模型、端点、能力和预算，自定义服务显式提供预算。`openai`、`anthropic`、`gemini`、`openrouter`、`copilot`、`opencode-go`、`opencode-zen` 和 `codex` 预设启用图片和并行工具调用，`deepseek` 和 `kimi` 仅预设并行调用，`ollama` 和自定义服务默认不声明能力。`opencode-go`（`https://opencode.ai/zen/go/v1`，`OPENCODE_GO_API_KEY`）与 `opencode-zen`（`https://opencode.ai/zen/v1`，`OPENCODE_API_KEY`）使用 `openai_chat`，在独立宿主下默认按当前会话 ID 自动注入请求头 `x-opencode-session = "mar-<当前会话 ID>"`（客户端只在 execution 上设内部标记 `default_opencode_session: true`，不写占位串；Runtime 每次模型请求时注入，同一会话跨轮次、压缩、交接、resume 与 retune 保持不变，retune 切到其他预设或服务即撤销）；`config.toml` 显式配置的同名头（任意大小写、任意字面值）优先且原样发送，此时不设标记；非独立 `monoid-rpc/1` 宿主即使带标记也原样透传请求头，默认 `context_window` 为 262144、`max_output_tokens` 为 65536（按 §5.2 的 `input_budget = effective_window - min(max_output_tokens, 16384)` 得输入预算 245760，85% 维护阈值 208896；对话估算输入为 200000 时，本步请求与 `StepStarted.max_output_tokens` 的上限均为 58048）。未显式设 `max_output_tokens`（全局与 `[providers.<name>]` 都未设）而把 `context_window` 覆盖为较小正整数（`> 1`）、使预设 `max_output_tokens > floor(context_window / 2)` 时，预设输出预算自动取 `min(预设输出, floor(context_window / 2))`（保证输入预算随 `context_window` 单调不减；如 65536/65537 分别得 32768/32768 输出与 49152/49153 输入预算），显式给出的合法大输出保留配置值，本步请求仍按 §5.2 调整；显式给出的非法组合（`context_window ≤ max_output_tokens`、`context_window ≤ 1`）与无预设的自定义服务仍报 `Invalid model or token limits`。实际输入超出模型窗口引发的 400 溢出由 §5.2 自动压缩兜底；硬输出上限低于预设的模型须显式配置 `max_output_tokens`，压缩无法挽救输出上限导致的 400；`copilot`（`https://api.githubcopilot.com`，默认模型 `gpt-4.1`）使用 `openai_chat`，预设请求头 `Copilot-Integration-Id = "vscode-chat"` 与 `Editor-Version = "vscode/1.95.0"`。`[providers.<name>.capabilities]` 的布尔字段和 `headers` 字符串表都逐项覆盖预设，未指定的字段沿用默认值。独立宿主默认系统提示（≤ 1600 字节）为 `# Workflow` / `# Tools` / `# Verification` 三段 Markdown：Workflow 要求以本地文件、本地搜索与本地 git 为当前仓库的事实源、严禁从远端 URL 拉取或克隆当前工作仓库、其他仓库（含上游）仅在被要求时才 clone、不臆测文件内容或命令输出，未经明确要求不得 commit、push、reset、amend、rebase 或改写 Git 历史，首个工具调用前用一句话写清目标与下一步，仅在大阶段切换时更新、不逐条播报常规调用，失败后先诊断最新输出、无新证据不重复同一动作、连续两次修复失败即换思路，明确规格后尽早写出可运行实现、不先深挖库内部实现或臆测性边界；Tools 说明优先用专用工具代替 shell，`file_read` 可直接读取 PNG/JPEG/GIF/WebP 图片，读取文本时默认返回带行号文本（48 KiB 一页）并以 `start_line`/`line_count` 代替 `sed`/`head`，`file_edit` 接受 `old`/`new` 或多处 `edits[]` 且不含行号前缀，同一轮并行发出独立调用（读取、样本帧或不同文件的编辑）、同一文件的改动先想清再合并为一次 `edits[]`，相关 shell 检查合并为单条命令或脚本、不拆成多轮零碎调用，`shell_run` 在 `cwd` 运行、前台最多等待 45 秒、更长命令传 `wait` 秒数、交互式命令用 `pty:true` 再经 `call` 调 `shell.input`、Windows 提示使用 cmd.exe，后台服务一律用 `wait: 0` 启动（`shell.run` 以 `kill_group_on_reap` 回收整个进程组，shell 用 `&` 放到后台的子进程会在 shell 退出时被一并杀掉），仍在运行时先看返回的 `idle` 与日志尾部，已卡住直接 `tool.cancel`、不盲等，元工具与未原生投影的 MCP 工具经 `call` 的 `{"tool","action","arguments"}` 骨架调用，可通过 `tool.help` 获取 MCP schema；Verification 要求改动后用聚焦检查对照要求验证一次，仅在检查失败时扩大验证，检查通过即停止，不重复探针、不额外编造一次性测试套件。其后紧跟一行会话内不变的 `\nWorkspace: <规范化 cwd> (OS: unix|windows, shell: <shell>).`（按 `shell.run` 的同一规则解析，在构造会话选项时写入），再接 AGENTS.md 指令（`no_agents_md` 时省略），保证提示缓存逐字节稳定。客户端从环境或按名称保存的 `credentials.json` 构造内存中的 execution。凭据文件先锁定编辑，Unix 临时文件在写入前收紧至 0600，Windows 继承私有目录 ACL，同目录原子替换。读取检查同一不跟随链接的文件句柄。
   独立宿主通过 `AFK-surf/pion-auth` 在 `agent_shell` / `agent_cli` / `mar_tui` 层实现 `codex`（PKCE + `localhost:1455` 回调与手工粘贴降级 + `~/.codex/auth.json` 导入）、`copilot`（Device Code + 短期 Copilot API token 交换）、`opencode-go`（Device Code + 刷新）与 `kimi`（Device Code + 刷新）四家订阅 OAuth 登录与无感自动续期；**`agent_core` 与 `agent_runtime` 保持零 OAuth 状态**，`monoid-rpc/1` 零破坏。`codex` 续期后将最新 `access_token` 原子写入私有文件（Unix 0600） `$MAR_HOME/tokens/codex.token` 并以 `key_file` 传给内核，同时按需注入 `ChatGPT-Account-ID` 头（兼容既有 `key_file`）。Anthropic 只接受 API key，所有协议均拒绝 Claude 订阅令牌与 OAuth 请求头。`credentials.json` 中的 `oauth.access_token`、`oauth.refresh_token`、`oauth.copilot_token` 以及 `$MAR_HOME/tokens/codex.token` 均纳入 `protection` 保护集合。独立模式按认证值、令牌和敏感头提取长度至少 8 字节的保护值。敏感名忽略大小写，匹配 `cookie`、含 `token`、`secret`、`key`、`password`、`credential` 或 `auth` 的名称，以及单独或由连字符、下划线分隔的首尾词 `pat`。普通请求头不影响提示和工具参数。参数含保护值时该调用失败，不执行改写后的参数。
   Shell 和 stdio MCP 继承宿主环境，剥离已知供应商的凭据变量、全部内置预设的 `api_key_env`（含 `KIMI_API_KEY` 别名）及配置指定的 `api_key_env` 和 `bearer_env` 变量，名称去重。宿主可通过 `env_unset` 追加要剥离的名称。stdio 支持 `env` 字符串表和 `env_passthrough` 名称列表，显式值优先，剥离规则始终生效。初始化和工具列表逐请求限时 10 秒，`tools/call` 默认仅受取消控制，可用服务配置 `timeout_ms` 设置调用时限，调用超时按工具失败处理。工具拒读已知凭据文件，模型增量及命令日志按已知明文跨块脱敏。这不为可任意读写文件的已批准命令提供隔离。MCP 复用 §8.3 HTTP 客户端，独立配置还支持 HTTPS、自定义路径和 stdio。stdio 每次发现或调用在独立进程中完成初始化及本次请求，无跨调用状态。配置中的命令视为受信任程序。
3. 独立模式下工具经 `ToolRegistry` 校验后直接执行，不设交互式审批弹窗。`monoid-rpc` 仍支持宿主级的 `text_only`、`no_local_tools`、`host_isolated` 等策略选项。
4. Unix 使用 0700 的 `$MAR_HOME` 和 0600 的 `daemon.sock`，无需令牌。Windows 要求用户以 ACL 限制 `$MAR_HOME` 和密钥文件访问，不校验 POSIX 权限位。守护仅监听 `127.0.0.1:0`，每次启动生成 32 字节安全随机数，以十六进制编码为令牌，将 JSON `{"port":N,"token":"…"}` 原子写入 `$MAR_HOME/daemon.addr`，将地址文件与令牌纳入工具保护。Windows 连接须在 3 秒内完成握手，首帧上限 4096 字节且必须为 `daemon_ping`。以地址文件中的令牌文本为共享密钥 `secret`，客户端生成 32 字节安全随机数，编码为 64 位十六进制 `params.nonce`。首帧仅传该 nonce 和 `params.token = HMAC-SHA256(secret, "client:" + nonce)`，不发送原始密钥。守护校验 nonce 格式和客户端 MAC 后在首帧应答中返回 `result.proof = HMAC-SHA256(secret, "server:" + nonce)`。密钥和消息均按 UTF-8 文本取字节，MAC 编码为小写十六进制，双方均用固定时间比较，校验失败立即断开。客户端仅在验证通过后发送后续请求。Unix 首帧仍为 `daemon_ping {}`。各平台均由 `daemon.lock` 持有排他锁，`daemon.pid` 指示进程。每连接一次附着一个槽位，同一会话可有多个订阅者。帧格式、通知和请求 ID 沿用 §10.1。应答仅送请求来源，通知按会话广播。断连、`detach` 或慢客户端超出 8 MiB 写队列只解除该连接，不取消回合。无订阅且无活动任务的槽位空闲一分钟后可关闭，历史仍保存在 `$MAR_HOME/sessions/<ulid>/`。关停时停止监听并移除端点文件，有界冲刷停止应答，再中断在途操作、等待写者释放锁并清理 PID 文件。终止信号由 CLI 安装处理器。
   - `open` 除 `recover_only` 外必传 `cwd`。指定会话 ID 会先预占槽位，失败后释放。可带 §10.1 的 execution，也可仅传 `{session_id?, cwd, provider?, model?, no_agents_md?}` 从本地配置构造。会话存储固定在本地根目录。成功自动附着。`status`、`prompt`、`steer`、`cancel`、`compact`、`background_tools`、`retune`、`query_history`、`shutdown` 对当前槽位生效。
   - `attach {session_id}` 附着已打开会话并返回当前 status。普通附着不会重新配置空闲会话。只推送之后的通知，历史可用 `query_history` 补齐。`detach {}` 取消订阅。重启或槽位回收后用 `open` 续开。
   - `daemon_ping {}` 返回 `{version,protocol,pid,uptime,active_sessions,active_turns,attached_peers}`。在线时长以秒计，后三项分别为打开的槽位数、正在运行回合或后台任务的槽位数、已附着的连接数。`list_sessions {limit?}` 返回 `{sessions:[{id,cwd,model,provider,created_at,updated_at,title,first_prompt,running}]}`，时间为毫秒，最近活动在前。按最新段（`.jsonl` 或 `.jsonl.zst`）的修改时间倒序排列，依次读取状态与标题，跳过损坏的会话，读满 limit 条或耗尽候选后停止。`daemon_stop {}` 请求全局关停。自动升级传 `{if_idle:true}`，支持此字段的守护在执行前再次检查活动槽位和附着连接，两项均为零才关停。
5. Pion 客户端 `agent_shell::DaemonClient::connect(w,root,start,executable)` 在 start 为真且连接失败时按需启动 `executable daemon serve`（缺省当前可执行文件）。连接后用 `daemon_ping` 验证版本及 `monoid-rpc/1` 协议，不匹配时，只有 start 为真且守护空闲才自动重启。要求 `active_turns` 和 `attached_peers` 均为零，旧版未返回 `active_turns` 时要求 `active_sessions` 为零。自动重启先确认停止应答和 EOF，再限时 5 秒等待 `daemon.sock` 或 `daemon.addr` 移除且可取得并立即释放 `daemon.lock`，随后启动并重新验证握手。握手无效或无法确认空闲时不发送自动停止请求。Windows 上 `start=true` 且连接成功但握手失败时，仅在取得 `daemon.lock` 排他锁后清除残留的普通文件 `daemon.addr` 和旧 `daemon.pid`，释放锁再启动。取得锁时若地址已被其他客户端清除，也可释放锁后启动。锁被持有时保留文件并报错。Windows 从 ≤0.1.9 升至 ≥0.1.10 时，回环认证改为双向 HMAC。`install.ps1` 替换前尽力用旧客户端查询状态并按上述空闲条件停止守护，有活动时保留旧程序并提示完成工作后再停止。连接现有 Windows 守护握手失败且不能自动清理时，普通和控制连接均用 `handshake_error` 提示停止旧进程或使用 `--no-daemon`。若 `daemon.pid` 去除首尾空白后为非空 ASCII 数字串，提示中列出 PID、`Stop-Process -Id <PID>` 和旧客户端的 `daemon stop`。Unix 保留 `daemon handshake failed`。`DaemonClient::connect_control(w,root)` 用于 `mar daemon status` 和 `mar daemon stop`，校验握手格式，允许版本和协议不匹配，不自动启动守护。`DaemonClient::local(w,root,scope)` 在 Unix 以私有 socketpair、在 Windows 以临时回环 TCP 配对运行同一控制面，后者配对后立即关闭监听器，使用内存令牌握手，不写地址文件。用 `client.send(w,id,method,params)` 发请求，`client.receive(w,timeout_ms)` 读取交错到达的应答和通知，超时返回 `Ok(None)`，默认无限等待。离开作用域前调用 `client.close(w)`。
   CLI 与 TUI 通过 `ShellClient::new(client,root,args,notify)` 独占读端，调用 `open_or_attach(w,id)`（空 ID 新建）、`prompt(w,text)`、`cancel(w)`、`compact(w)`、`set_model(w,name)` 与 `list(w,limit)`。`prompt` 根据状态生成幂等字段，活动回合自动走 `steer`。`request` 按 ID 关联应答，等待时照常处理通知。空闲时用 `pump(w,timeout_ms)` 接收通知。客户端先更新 `session`、`busy` 和 `failed`，再同步回调，回调中不得重入请求。`configure(w,args)` 走 `retune`，成功后才替换本地参数。提供商、模型和协议均未变化时使用 `credential_refresh`，否则使用 `model_change`。
6. `mar tui` 要求标准输入与输出都是终端，固定全屏 AltScreen 模式。支持 `--session ID` 或 `--continue`、`--cwd`、`--provider`、`--model`、`--no-daemon` 和 `--no-agents-md`。前台由 `app::run` 处理事件、光标与绘制，后台独占 ShellClient，通过通道与 WakeHandle 传递结果。恢复会话后按事件 ID 正序分页读取 `query_history`，用持久步骤替换对应实时文本，按调用 ID 关联工具参数与结果。Tab 切换明细，编辑展示请求片段的差异，写入仅展示提交内容。文件补全只在工作区路径非空时扫描，跳过符号链接、版本库及常见构建目录，最多 2048 个目录、10000 个文件。
   - Enter 发送或插话，Ctrl+J 换行，Ctrl+Z / Ctrl+Y 撤销重做，Alt+Enter 切换长粘贴折叠。`@` 补全文件，`/` 补全 `login`、`new`、`sessions`、`model [NAME]`、`compact`、`quit`。`/login` 打开订阅登录模态框，全部 OAuth 轮询与本地回调在后台线程执行，不阻塞渲染。进入终端画布的所有外部文本统一经 `terminal_safe` / `terminal_safe_line` 剥离危险转义与控制序列；仅在支持 OSC 9;4 的终端（且非 tmux/screen/zellij/dumb）上发射进度条并在退出时强制清零。命令与参数用空白分隔。以斜杠开头且首词含第二个斜杠的路径作为普通消息发送，开头的 `//` 转义为单个斜杠。Ctrl+P 打开会话列表。浮层或补全菜单先消耗 Esc，否则 Esc 取消活动回合。Ctrl+C 仅断开客户端。私有模式随进程退出。
7. 纯计算内核 `agent_core` 提供崩溃/让出续传策略（`continuation.pion`：`tool_continuation`、`resume_notice`、`quiesce_step`，`agent_runtime` 在 `shutdown(grace_ms > 0)` 期间于首轮请求之后的 `Conversation` 边界优雅让出并保持未完成工具的 `UNFINISHED_TOOL_MESSAGE` 提示）以及内置 12 个工具的先验后修参数归一化（`tool_repair.pion`：`repair_builtin_tool_args` 与 `parse_call` `wait` 清洗，MCP 外部工具原样直通）。无歧义别名修复（`RepairKind::AliasField`）仅在规范字段缺失且恰有一个别名时改名并删除别名键：文件类工具 `file_path → path`，`file.edit` 的 `old_string`/`old_text → old`、`new_string`/`new_text → new`，`shell.run` 的 `cmd → command`，`wait` 的 `timeout`/`duration → seconds`；规范字段已存在（即使非法）绝不覆盖，两个别名并存不改；规范字段缺失而带已知别名视为校验失败（避免可选字段被静默忽略），修复后须重新通过 schema 校验。`agent_tools` 的 `shell.run` 统一为子进程注入 `AI_AGENT=mar`（不绕开任何凭据剥离规则）。

---

## 11. 确定性双层测试框架与验收门禁

### 11.1 六个独立副作用端口（`[TESTKIT-01]`）
绝不写按工具名绕过 runner 的测试分支，仅在 6 个明确端口处替换真实/虚拟实现：
1. `ModelPort`（假确定性流式 provider vs 真实 HTTP/TLS/SSE 对端）
2. `Clock`（虚拟单调/墙钟 vs 真实系统时钟）
3. `IdGen`（确定性序列 ULID vs 真实随机 ULID）
4. `FileSystem`（内存 VFS vs 真实工作区磁盘）
5. `StoreIo`（内存可控故障注入块存储——支持精确在 `write` 后 `fsync` 前/半截 batch 处注入崩溃 vs 真实 `std/fs`）
6. `ProcessSpawner`（受控虚拟进程句柄 vs 真实 `std/proc` 进程组）

### 11.2 自动化验收门禁
- **虚拟确定性套件（毫秒级，零真实 IO/sleep/进程）**：
  - 同一份事件日志重放两次，state 与 provider projection 逐字节一致；
  - 精确崩溃窗口：`StepStarted` 后崩溃、`ToolInvocation` 落盘后崩溃、尾行写坏、半截 batch 整体丢弃；
  - 运行中插话唤醒 `auto-wait`、流式输出中插话不中断流、`cancel` 取消在途流并落盘所有工具终态、迟到结果不改写前缀且不重开 turn；
  - Token Anchor 校准、Compaction 超长单 turn 切分、摘要连续失败无文档降级、普通 HTTP 400 不重试、上下文溢出先压缩再续跑；
  - `SPEAKS` 工具硬门禁拦截。
- **真实组件综合套件（一次性隔离沙箱）**：
  - 真实 `fs::sync` + `fs::try_lock` 跨进程双会话并发不冲突、同会话双写者被拒；
  - 真实进程组 `SIGKILL` 4 个崩溃窗口验证（附外部副作用计数器严格等于 1）；
  - 真实 `net::WakeHandle` 静音挂起流毫秒级取消测试（`< 200 ms` 返回）；
  - 真实模型端到端（至少 2 次相互依赖工具调用 + 真实 MCP 调用 + 重启后接着做）；
  - 宿主双引擎（Node ↔ Pion）进行中 turn 热交接黑盒验收。
- **性能门槛（Release 独立按需验收，`[PERF-03]`、`[PERF-04]`）**：
  - 10,000 个完整虚拟 session 压测（验证吞吐与精确 event 总数）；
  - 32 MiB 高熵 segment 多帧 zstd 压缩与流式解压，峰值 RSS `<= 128 MiB`；
  - 100,000 session 目录启动发现：精准单 session 恢复 `<= 0.1 s`，后台全量扫尾 `<= 10 s`，峰值 RSS `<= 512 MiB`；
  - 131,072-event 单 session 1,024 次随机 `before`/`after` 分页查询（每次 1,024 条）：吞吐 `>= 20 queries/s`，峰值 RSS `<= 256 MiB`。

发布与 `scripts/check.sh` 均用 `pionc build --release --strip --locked packages/agent_cli` 构建去掉符号表的 `mar`（`pionc test --release` 不 strip）。

用 `pionc build --release packages/agent_bench -o out/agent-bench` 构建后执行 `bash scripts/bench.sh out/agent-bench all`。压测独立于 `pionc test`。脚本和程序均要求数据目录在 `/dev/shm` 的 tmpfs 上。各阶段单独启动进程并记录 `/usr/bin/time -v`，准备数据单独计时。时间与吞吐门槛采用操作内单调时钟的微秒值，RSS 采用进程峰值。

- `sessions` 每个会话跑两步模型、一次虚拟工具调用并重放日志，逐个核验终态与 10 条事件，共 100,000 条。
- `archive` 生成 512 条各 64 KiB 的随机 Base64 负载 JSONL 记录，压缩后流式解码 32 帧，逐帧核对大小，核对整段 SHA-256 并运行 `zstd -t`。
- `discovery` 每个目录含已同步的 `SessionCreated` 日志。按 ID 加写锁恢复一个会话并关闭，全量扫尾另用 `visit_sessions` 逐一只读恢复并核验状态。
- `pages` 使用单个活动 JSONL 段，随机种子为 87371，两个方向交替各 512 次，核对全部 1,048,576 个返回事件 ID 和顺序。

---

## 12. 分期交付路线（按完整产品功能切片）

1. **Milestone 1：独立完整可用的 `AFK-surf/agent-runtime`**
   - 交付 `agent_core` + `agent_store` + `agent_model`（4 协议适配器 + `net::WakeHandle` 流式客户端）+ `agent_tools`（全部内置工具 + Unix/HTTP MCP 客户端）+ `agent_runtime` + `agent_cli`（`monoid-rpc` 与 `run`）+ `agent_testkit` 虚拟/真实全套验收。
   - **完成定义（DoD）**：独立 CLI 跑通真实模型多步工具任务 + 真实宿主 MCP 调用 + `SIGKILL` 4 窗口不重放验收 + 异构评审（Opus ↔ Astra）零 P0/P1。
2. **Milestone 2：宿主一等原生运行时接入**
   - 在同一个功能 PR 中接入 Node 和 Pion 双引擎驱动、进程托管器双向热交接、全部供应商与本地模型路由、OAuth 凭据下发和客户端枚举。
   - **完成定义（DoD）**：宿主真实聊天选该运行时完成端到端任务 + 进行中 turn 执行 Node↔Pion 双向热交接不断流 + 全量双端 parity/CI 绿 + 异构评审通过。
3. **Milestone 3：规模性能达标与扩展能力**
   - 跑满 Section 11.2 的 4 项规模性能门槛（10k 虚拟、32 MiB zstd、100k 启动、131k 随机查询）；按需补齐薄 ACP 适配与 `agent_core` Lean 4 关键不变量提取证明。
