# Nova Studio 智能体 Harness 架构参考

本文汇总重构后的智能体执行内核（`core/agent/`）核心设计、模块边界与运行保障，便于开发、审查与运维快速定位。

## 1. 上下文分层与 KV Prompt Cache 稳定前缀

核心模块：`core/agent/context_runtime.py`、`core/agent/prefix_divergence.py`、`core/agent/compaction/`

- **稳定前缀装配**：`NativeToolCallingAgent` 将系统指令、固定工具 Schema（含延迟展开工具的冻结索引 `search_tools`）与历史消息按只追加方式排列，避免单步状态抖动打碎服务端 KV Prompt Cache。
- **附加式观测保留与线级折叠**：总工具输出未超过 `MAX_INTRA_RUN_OBSERVATION_CHARS`（36,000 字符）时保持历史轮次原字节不变；超阈值后仅在发送给模型的 wire 序列化层折叠较早步骤的输出（保留最近 `RECENT_FULL_OBSERVATION_STEPS` = 3 步），原始审计与 UI 记录不被修改。
- **分层压缩管线（`compaction/`）**：
  - `tool_clear.py`：基于水位线清理陈旧工具输出；
  - `cutpoint.py`：按 Token 预算选择安全切点（Level-2 超限时即使历史较短也会保底切出 `raw_history[:-2]` 触发语义压缩，压缩器异常/缺失/空输出时才退化到 `build_degraded_archive`）；
  - `fileops.py`：维护跨压缩保留的文件操作台账；
  - `gap_check.py`：提取关键标识符校验摘要缺口并修补。
- **前缀漂移监控**：`prefix_divergence.py` 记录每步前缀哈希差异，辅助排查缓存命中率下降。

## 2. 统一模型注册表与多协议层

核心模块：`core/agent/model_registry.py`、`core/agent/protocols/`

- **渠道 + 模型项分离**：管理员在「系统配置 → 模型配置」维护供应商/聚合网关渠道与可用模型列表；密钥脱敏保存，支持批量去重登记与引用保护。
- **默认角色路由**：独立配置默认对话（Chat）、知识库向量（Embedding）、重排（Rerank）及视觉旁路（VLM 读图桥接）模型；会话内与智能体配置均支持动态切换已注册模型。
- **多协议适配**：原生支持 `openai-completions`、`openai-responses`（`openai_responses.py`）、`anthropic-messages`（`anthropic_messages.py`）与 `google-genai`（`google_genai.py`）。

## 3. 长任务断点续跑、限流自动恢复与幂等账本

核心模块：`core/agent/checkpoint_store.py`、`core/agent/auto_resume_scheduler.py`、`core/agent/mutation_receipts.py`

- **安全边界检查点（`StepCheckpointStore`）**：每步完成后持久化 `step_completed` 安全检查点；进入有副作用工具调用前标记 `UNSAFE_BOUNDARY_KIND`，拒绝盲目重放。
- **两条恢复路径**：
  - **`HANDOFF`（人工接管）**：非限流中断或非安全边界时，前端展示「从第 N 步继续」按钮，通过 `POST /api/agent/bots/{bot_id}/runs/{run_id}/resume` 以 `reset=False` 续跑；
  - **`AUTO_AT`（限流自动恢复）**：命中 429 / 限流类错误且处于安全边界时，写入 `retry_after` 与 `resume_at`，由后台 `auto_resume_worker` 到期自动认领续跑（可通过 `NOVA_STUDIO_AUTO_RESUME_ENABLED=false` 关闭）。
- **外部写操作幂等账本（`MutationReceiptStore`）**：审批执行的云写操作与携带 `Idempotency-Key` / `X-Idempotency-Key` 的 Webhook 触发均写入 `agent_mutation_receipts`，防止重试或并发重放造成重复副作用。

## 4. 隔离态多 Agent 协同

核心模块：`core/agent/delegation_runner.py`、`core/agent/collab/`

- **默认隔离委派会话**：`call_agent` 默认启用 `isolated_session=True`，子智能体对话写入独立 `agent_delegation_sessions` 表并支持追问续聊，不污染目标智能体的主聊天历史。
- **并发扇出与批量审批**：独立子任务通过 `run_delegation_batch` 有界并发执行；单轮 ≥3 个委派任务时弹出 `batch_delegation` 审批卡片由用户确认。
- **前缀缓存门禁与结构化输出**：`PrefixCacheGate` 协调并发冷启动，`output_schema.py` 支持带重试的 JSON Schema 输出校验。
- **父任务停止屏障**：无论主历史写入还是隔离会话 `append_turn`，均在 `commit_guard()` + `check_model_cancellation()` 保护下执行，确保父任务确认停止后不会有迟到写入落库。

## 5. 记忆整合、技能反思与只读主动巡逻

核心模块：`core/agent/evolution/`、`core/agent/proactive_patrol.py`

- **记忆整合可逆化与 14 天防复写（`memory_sleep.py`）**：每次睡眠整合记录完整快照到 `agent_memory_consolidation_history`，支持在 UI 与 API 一键撤销（`POST .../consolidate/{history_id}/undo`）；被清理的条目在 14 天窗口内受 `ReaddGuard` 拦截（数值发生变化时自动放行）。
- **零 LLM 门禁评测（`eval_gate.py`）**：`after_turn` 自动反思生成的脚本草稿先通过 `build_structural_eval_replay_fn` 做零 LLM 结构化门禁检查并接入 `EvalStore`。
- **只读主动巡逻（`proactive_patrol.py`）**：支持按周期执行后台巡检（`patrol_scheduler_worker`，可通过 `NOVA_STUDIO_PATROL_SCHEDULER_ENABLED=false` 关闭）。巡检强制 `read_only_mode=True`、`skip_history_persist=True`、`skip_user_append=True`，仅将去重后的建议写入 `agent_proactive_suggestions` 并以待办横幅呈现，用户点击「采纳」或「忽略」后再触发正式动作。

## 6. 隔离代码沙箱、可视化浏览器与网页能力

- **代码与脚本沙箱（`core/agent/sandbox/` + `Dockerfile.sandbox`）**：`run_python`、脚本技能与 `sandbox_shell` 统一运行在 `--network=none`、`--read-only`、`--cap-drop=ALL` 容器内，支持 `docker` 与 `remote`（`nova_sandbox_gateway.py`）双后端及预热池。
- **可视化浏览器沙箱（`core/agent/browser/` + `Dockerfile.browser`）**：独立受控容器支持无头模式与 `Xvfb + x11vnc + noVNC` 实时桌面模式（悬浮小窗观察 / 大窗接管交互），经 `egress_proxy.py` 强制 SSRF、域名规则与流量配额校验，并配合浏览器技能与下载隔离扫描（`quarantine.py`）。
- **联网搜索与网页抽取（`core/agent/web_search.py`、`core/agent/web_extract.py`）**：`web_search` 支持 Tavily / 博查 / Brave / SearXNG 检索线索；`web_fetch` 集成 WebXtract 正文抽取（含 GBDT/DOM 规则裁剪），输出干净 Markdown 并标记 `untrusted=True`。

## 7. 评测回放、可观测与每日自动清理

- **评测与链路导出（`core/agent/eval_store.py`、`core/agent/tracing.py`）**：支持用例回放、多模型对比评测，以及 **OTLP** 与 **Langfuse** 两条独立链路导出与单独测试连接。
- **每日数据保留清理（`app.py:_run_retention_sweep`）**：后台每日定时分别隔离执行清理，覆盖 `agent_run_state_store`、`MutationReceiptStore`、`StepCheckpointStore`（仅清超期终态，保留 `active` / 待恢复）、`ProactivePatrolStore`（仅清超期已处理，保留 `open`）与 `MemoryConsolidationHistoryStore`（默认 30 天 > 14 天 ReaddGuard 窗口）。
