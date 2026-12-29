# Nova Studio 智能体 Harness 架构参考

本文汇总当前智能体执行内核（`core/agent/`）核心设计、模块边界、运行保障与关键环境变量，便于开发、审查与运维快速定位。

## 1. 上下文分层、KV Prompt Cache 与容错韧性

核心模块：`core/agent/context_runtime.py`、`core/agent/prefix_divergence.py`、`core/agent/compaction/`、`core/agent/error_classifier.py`、`core/agent/model_streaming.py`

- **稳定前缀装配与自适应 Cache 保留**：`NativeToolCallingAgent` 按只追加方式排列系统指令、固定工具 Schema（含延迟展开工具冻结索引 `search_tools`）与历史消息，避免单步状态抖动打碎 KV Prompt Cache；支持自适应保留策略（`none`/`short`/`long` + 双级降级）。
- **断链清洗与 CJK Token 统一估算**：发送前自动清洗悬空 `tool_call` / `tool_result` 配对，使用统一的 CJK 字符感知 Token 估算器。
- **单调批量折叠水位线与窗口缩放上限（`fold_watermark`）**：`compute_intra_run_fold_char_cap(context_window)` 对 `<= 64k` 模型保持 `36,000` 字符阈值，对更大窗口线性缩放并封顶 `120,000` 字符（`128k` 模型为 `72,000`）；`fold_native_tool_rounds_with_watermark()` 按单调批次推进并随 `agent_step_checkpoints` / HITL 恢复持久化，与 `tool_clear_watermark` 联动，未推进前保持历史字节级不变以稳定 KV Prompt Cache（保留最近 `RECENT_FULL_OBSERVATION_STEPS` = 3 步完整输出及 `data:image/` 媒体内容）。
- **分层压缩管线（`compaction/`）与压缩前刷写**：
  - 压缩触发前自动执行幂等 pre-compaction memory flush，避免关键结论随上下文裁剪丢失；
  - `tool_clear.py` 清理陈旧工具输出，`cutpoint.py` 按预算选择安全切点（Level-2 超限时保底切出 `raw_history[:-2]` 触发语义压缩，异常时退化为 `build_degraded_archive`），`fileops.py` 保留文件操作台账，`gap_check.py` 校验摘要缺口。
- **前缀漂移监控**：`prefix_divergence.py` 记录每步前缀哈希差异，辅助排查缓存命中率下降。
- **14 类故障分类与 `Retry-After` 退避**：`error_classifier.py` 识别 14 类 `FailoverReason`（含 `Retry-After` 响应头解析与传输层异常 MRO），已接入 `model_streaming.py` 的 `_ModelRetryer` 与 failover 判定主路径。

## 2. 统一模型注册表与多协议层

核心模块：`core/agent/model_registry.py`、`core/agent/model_factory.py`、`core/agent/protocols/`

- **渠道 + 模型项分离**：管理员在「系统配置 → 模型配置」维护供应商/聚合网关渠道与可用模型列表；密钥脱敏保存，支持批量去重登记与引用保护。
- **默认角色路由**：独立配置默认对话（Chat）、知识库向量（Embedding）、重排（Rerank）及视觉旁路（VLM 读图桥接）模型；会话内与智能体配置均支持动态切换已注册模型。
- **多协议适配**：原生支持 `openai-completions`、`openai-responses`（`openai_responses.py`）、`anthropic-messages`（`anthropic_messages.py`）与 `google-genai`（`google_genai.py`）。

## 3. 长任务断点续跑、双队列与自动恢复闭环

核心模块：`core/agent/checkpoint_store.py`、`core/agent/auto_resume_scheduler.py`、`core/agent/mutation_receipts.py`

- **安全边界检查点与统一 HITL（`StepCheckpointStore`）**：高危审批、MCP OAuth 授权等待、`ask_user` 主动提问与敏感凭据安全表单 **`secure_form`**（`sform_*`，AES-256-GCM / PG `BYTEA` 密文落盘，明文不经模型上下文）全部统一挂起至 `agent_step_checkpoints`（`waiting_approval` / `waiting_oauth` / `waiting_human_help`），按精确 `BlockedIndex` 冻结与恢复，杜绝重放前置工具与两套状态机割裂；每步完成后持久化 `step_completed` 安全检查点，并将 `update_plan` 进度与 `SessionHandleRegistry` 句柄状态随检查点一并持久化恢复。本机浏览器轻协同还支持非阻塞 `page_action`（20 秒超时、不挂起主运行）。
- **句柄边界隔离与泄漏扫描（`core/agent/handle_registry.py`）**：文档、URL 与 MCP 资源统一映射为会话级不透明句柄（如 `res_N`），从源头阻止模型伪造外部 ID，并在最终回答输出前按服务端内部根路径扫描脱敏。
- **双队列会话控制**：运行中同时支持即时纠偏（`steering`）与任务后排队（`follow_up`）双队列，前端输入框可直接向运行中任务排队追加指令。
- **恢复策略**：
  - **`HANDOFF`（人工接管）**：非限流中断或非安全边界时，前端展示「从第 N 步继续」按钮；
  - **`AUTO_AT` / `AUTO_ON_BOOT` / `REPAIR_THEN_CONTINUE`**：命中限流或可安全恢复的中断时由后台 `auto_resume_worker` 自动认领续跑（带防崩溃循环保护；手动停止后自动降级；可通过 `NOVA_STUDIO_AUTO_RESUME_ENABLED=false` 关闭）。
- **外部写操作幂等账本（`MutationReceiptStore`）**：审批执行的云写操作与携带 `Idempotency-Key` / `X-Idempotency-Key` 的 Webhook 触发均写入 `agent_mutation_receipts`，并对结果未知的写操作记录 `uncertain` 回执防止盲目重试。

## 4. 统一多 Agent 协同、异步后台与临时角色

核心模块：`core/agent/delegation_runner.py`、`core/agent/collab/`、`core/agent/tools.py`

- **协同工具 6 合 2 收敛**：对外统一暴露 `call_agent`（支持同步、同轮并行、后台异步 `mode="background"`、免注册临时只读子角色 `role_name` + `instructions`、基于 `delegation_id` 追问续聊）与 `manage_subagents`（`list_agents`、`list_jobs`、`status`、`wait`、`cancel`）。
- **默认隔离委派会话**：`call_agent` 默认启用 `isolated_session=True`，子智能体对话写入独立 `agent_delegation_sessions` 表，不污染主聊天历史；后台子代理完成后自动通过 `follow_up` 通知主会话。
- **启动孤儿作业回收**：`BackgroundSubagentStore.reconcile_orphaned_on_startup()` 在应用启动时将遗留的 `queued`/`running` 任务收敛为 `interrupted`。
- **并发扇出、批量审批与停止屏障**：独立子任务通过 `run_delegation_batch` 有界并发执行；单轮 ≥3 个委派任务弹出 `batch_delegation` 审批卡片；主历史与隔离会话写入均受 `commit_guard()` + `check_model_cancellation()` 保护。

## 5. 记忆检索/整合、技能蒸馏与只读主动巡逻

核心模块：`core/agent/memory.py`、`core/agent/evolution/`、`core/agent/skill_distill.py`、`core/agent/evolution/eval_gate.py`、`core/agent/proactive_patrol.py`

- **混合记忆召回、可逆 `memory_sleep` 与遗忘墓碑**：长期记忆结合 SQLite FTS5 / BM25 与向量混合召回；支持遗忘墓碑（HTTP API + UI 可查看/解封）与可逆睡眠整合（`agent_memory_consolidation_history` 快照撤销 + 14 天 `ReaddGuard`）。
- **LLM 技能蒸馏 + 隔离沙箱门禁（`evolution/eval_gate.py`）**：`after_turn` 反思链路（`engine_post_run.py`）支持安全回退的 LLM 技能蒸馏；新草稿通过独立 `python -I` 隔离沙箱子进程回放门禁验证（可通过 `NOVA_STUDIO_SKILL_SANDBOX_EVAL_ENABLED=false` 关闭）并接入 `EvalStore`。
- **只读主动巡逻（`proactive_patrol.py`）**：强制 `read_only_mode=True`、`skip_history_persist=True`、`skip_user_append=True`，去重后的建议写入 `agent_proactive_suggestions` 并支持静默信封防噪（可通过 `NOVA_STUDIO_PATROL_SCHEDULER_ENABLED=false` 关闭）。

## 6. 隔离代码沙箱、可视化浏览器与网页能力

- **双模板隔离代码沙箱（`core/agent/sandbox/` + `Dockerfile.sandbox` / `Dockerfile.sandbox.coding`）**：`run_python`、脚本技能与 `sandbox_shell` 默认运行在 `--network=none`、`--read-only`、`--cap-drop=ALL` 容器内，支持 `docker` 与 `remote`（`nova_sandbox_gateway.py`）双后端、跨轮持久会话、异步后台 Shell 作业、交互式 PTY 终端（`pty_manager.py`）与 manifest 优先 `/work` 增量同步（`work_sync.py`）。默认 `analytics` 模板内置 DuckDB（同步打通 `query_table` 与沙箱分析）；`coding` 模板独立提供 Git / uv / pytest / Node.js / pnpm 工具链、隔离的 `/work/repo` 仓库快照（SQLite/PG 持久化、`diff` / `export-patch`）与受控白名单 HTTPS 出网代理。
- **双模浏览器（容器 noVNC + `Nova Browser Bridge` v0.3.0）**：独立受控容器（`Dockerfile.browser`）支持无头模式与 `Xvfb + x11vnc + noVNC` 实时桌面接管（经 `egress_proxy.py` 与 `quarantine.py` 校验）；同时支持可选的本机 Chrome/Edge MV3 扩展反向 WS 连接、非破坏性标签页借用、`browser_fill_secret`、暂停态持久化与非阻塞 `page_action`（详见 [本机浏览器扩展指南](LOCAL_BROWSER_BRIDGE.md)）。多实例部署可通过 `nova_sandbox_gateway.py` 挂载的 `/v1/browser/*` 远程路由实现无粘性跨节点接管与 noVNC 代理。
- **纯 PostgreSQL 网关自注册与按余量调度（`core/agent/sandbox/gateway_registry.py`）**：多节点下零新增 Redis/etcd，依托 `sandbox_gateway_nodes` 与 `sandbox_session_routes` 实现网关启动自注册、心跳保活、老会话 0 漂移路由、新会话按真实剩余容量调度、故障转移防横跳以及 `POST /v1/gateway/drain` 优雅排空（同时保留静态逗号分隔 URL 的 HRW 一致性哈希兜底）。
- **联网搜索与网页抽取（`core/agent/web_search.py`、`core/agent/web_extract.py`、`core/agent/web_access.py`）**：`web_search` 支持 Tavily / 博查 / Brave / SearXNG；`web_fetch` 集成 WebXtract 正文抽取，输出干净 Markdown 并自动触发 `untrusted_web_taint` 污点标记。

## 7. 评测回放、可观测与每日自动清理

- **黄金评测 `evals-v3`（60 条）与多轮 / RAG 评测 CLI**：`evals/runner.py` 支持单轮回放、多轮场景套件与 fail-closed LLM-as-Judge 评分器；`evals/rag_eval.py` 与 `evals/rag_eval_dataset.json` 提供 32 条离线 RAG 检索基准（Recall@K / Hit@1 / MRR / 负例剔除 / 域外空召回 / P50/P95 延迟），可通过 `scripts/run_evals.py --rag-only --rag-mode bm25|hybrid` 独立运行。
- **链路导出（`core/agent/tracing.py`）**：支持 **OTLP** 与 **Langfuse** 两条独立链路导出与单独测试连接。
- **每日数据保留清理（`app.py:_run_retention_sweep`）**：后台每日定时分别隔离执行清理，覆盖 `agent_run_state_store`、`MutationReceiptStore`、`StepCheckpointStore`（仅清超期终态）、`ProactivePatrolStore`（仅清超期已处理）与 `MemoryConsolidationHistoryStore`（默认 30 天 > 14 天 ReaddGuard 窗口）。

## 8. 声明式权限规则格、Guard Hooks、平台治理与死循环护栏

核心模块：`core/agent/permission_policy.py`、`core/agent/loop_hooks.py`、`core/agent/risk_reviewer.py`、`core/agent/tenant_governance.py`、`core/api_keys.py`、`core/persistence_platform.py`、`core/runtime_context.py`

- **声明式权限规则格（`deny > ask > allow`）**：跨工具统一规则匹配，支持前端编辑；持久化 `PermissionAlwaysAllowStore` 记录用户勾选的「始终允许」授权并支持列表查看与撤销。
- **Fail-Closed LLM 风险预审（`risk_reviewer.py`）**：高危操作在规则快筛之外支持接入 LLM 风险预审（默认 fail-closed，异常或超限自动退回人工审批）。
- **租户级治理与审计导出**：作用域 API Key（`core/api_keys.py`）配合统一数据库限流器；租户硬配额、Token 成本与缓存命中率看板、服务端持久化只读锁（`tenant_governance.py`）；租户隔离审计日志筛选与防公式注入 CSV / JSONL 导出（`GET /api/auth/audit-events`、`GET /api/auth/audit-events/export`）。
- **可拦截 Guard Hooks**：支持在工具调用前后拦截、拒绝或改写参数，结合动态 `mutates_state` 判定与全链路 `untrusted_web_taint` 污点传播（例如不可信网页上下文中阻止写 `scripts/` 或直接发布沙箱文件）。
- **3 层死循环守卫**：按连续重复调用、周期振荡与全局步数预算分级熔断与提示纠偏。

## 9. 双层并发车道与核心模块分层

核心模块：`core/agent/command_lanes.py`、`core/agent/engine.py`、`core/agent/native_agent.py`、`core/agent/run_manager.py`

- **双层并发车道（`CommandLaneScheduler`）**：区分 `interactive`（交互主路径 `run_workers.py` 已接入）、`subagent` 与 `background` 车道，提供按会话键互斥与 `/runtime/lanes` 状态观测。
- **三大核心模块拆分分层**（兼容原有 facade re-export）：
  - `run_manager.py` → `run_entity.py` + `run_workers.py`
  - `native_agent.py` → `native_events.py` + `native_tools.py` + `native_tool_batch.py`
  - `engine.py` → `model_factory.py` + `prompt_assembler.py` + `engine_post_run.py`

## 10. 一体化云端智能体工作区、影子 Git 快照与无损会话分支

核心模块：`core/agent/agent_workspace.py`、`core/agent/workspace_storage.py`、`core/agent/workspace_snapshot.py`、`core/agent/session_branches.py`、`core/agent/tool_workspace.py`、`core/agent/generated_files.py`

- **标准 5 分区布局**（按 `(issuer, tenant_id, owner_subject, bot_id)` 隔离）：
  - `inputs/`：只读用户原始输入（上传接口 `POST /api/agent/bots/{bot_id}/upload` 自动镜像入库，删除时按 SHA-256 同步清理）；
  - `notes/`：调研笔记与排查结论沉淀；
  - `drafts/`：多轮协作草稿；
  - `scripts/`：可复用分析脚本（受 `untrusted_web_taint` 写保护）；
  - `outputs/`：正式交付产出（`save_file(publish=True)` / `publish_file` / `create_pdf_report` / `sandbox_shell(publish_files=...)` 自动镜像并走云同步）。
- **三模可插拔云存储（`NOVA_STUDIO_WORKSPACE_STORAGE=local|db|s3`）**：
  - `local`：仅本地磁盘；
  - `db`：依托 `SharedBlobStore` 写穿数据库并按需懒加载水合（带 SHA-256 校验）；
  - `s3`：纯标准库 + `httpx2` SigV4 签名，兼容 AWS S3、阿里云 OSS、腾讯云 COS、MinIO、Cloudflare R2（相关环境变量：`NOVA_STUDIO_WORKSPACE_S3_ENDPOINT`、`BUCKET`、`REGION`、`PREFIX`、`ACCESS_KEY`、`SECRET_KEY`、`PATH_STYLE`）。
- **全文件工具统一识别 `workspace://`**：`read_file`（含 CSV/XLSX/PDF/DOCX 结构化解析）、`grep_files`（自动对镜像文件按 `(size, sha256)` 去重）、`read_file_lines`、`query_table`、`sandbox_shell(sync_files=...)`、`run_python` 内的 `open()` 以及 `write/edit/delete_workspace_file` 全部统一打通；聊天顶栏提供独立直达「工作区」按钮与「上传资料」入口。
- **精准影子 Git 快照、`/rewind` 时间线回退与无损会话分支**：`.shadow-git` 独立目录跟踪 `workspace/`（排除 `inputs/` 与 >5 MiB 大文件，仅在工作区变更类工具时触发），启用 `db`/`s3` 云存储时自动打包 `git bundle` 同步云端（单包上限 20 MiB），支持任意节点按需水合 Diff、可撤销回退、`/rewind` 会话回退（含单轮精准删除）与非破坏性对话分叉。

## 11. 企业级双向 IM 网关与 OpenAPI 精准回复

核心模块：`core/agent/im_gateway.py`、`core/agent/im_openapi.py`、`apis/agent_im_routes.py`、`web/src/components/panels/agent/AgentImBindingsPanel.tsx`

- **支持渠道**：企业微信（WeCom）、飞书（Feishu/Lark）、钉钉（DingTalk）。
- **入站安全与可靠性**：
  - 常量时间签名校验、重放时间窗保护、按 `binding_id` 滑动窗口限流（HTTP 429）；
  - 企微 `WXBizMsgCrypt` 安全 XML 解析（防 XXE）与 AES-256-CBC 加解密（校验 `receive_id`）；飞书事件 AES-256-CBC 解密；
  - `agent_im_events` 原子去重；支持普通对话与审批回调（`/approve`、`/reject`、交互卡片按钮）；
  - 所有回调令牌、加密 Key 与 OpenAPI 密钥均经 `VaultKeyring` 加密存储，API 仅返回脱敏摘要。
- **OpenAPI 精准回复、附件直入工作区与长任务播报**：
  - `ImAccessTokenCache` 线程安全缓存企微 `access_token` / 飞书 `tenant_access_token`（提前 120 秒过期刷新，遇过期错误码自动单次失效重试）；
  - 三渠道统一支持附件入站解析（单条最多 5 个），经 `download_im_attachment`（SSRF 固定传输、禁重定向、20 MiB 流式上限；钉钉支持独立 AppKey/AppSecret 下载凭据）直接写入智能体工作区 `inputs/`；
  - 支持可配置的 `progress_notify_seconds`（0–600 秒）长任务节流阶段播报（最多 6 次）与 `approval_required` / `question_required` / `secure_form_required` 即时提醒（含 `### 生成文件` 汇总）；
  - 企微支持 `message/send` 私聊（UTF-8 字节安全截断 ≤2000 字节）与 `appchat/send` 群聊（群失败自动回退私聊）；
  - 飞书支持 `im/v1/messages/{id}/reply` 交互式 Markdown 卡片精准回帖，无 `message_id` 时按 `open_id`/`user_id`/`chat_id` 发送私聊或群聊；
  - 若 OpenAPI 调用失败且已配置 `reply_webhook_url`，自动优雅降级至群机器人 Webhook；自定义 `api_base_url` 与告警 Webhook 统一复用部署级「内网例外与代理兼容」中的 `extension_private_origins`（仍死守云元数据地址），经 SSRF 校验并走 DNS 固定传输。

## 12. 统一部署级网络例外（`network.deployment.v1`）

核心模块：`core/network_settings.py`、`core/agent/model_url_guard.py`、`core/agent/im_notifier.py`、`core/extensions/network.py`

- **单一配置入口**（「系统配置 → 网络访问 → 内网例外与代理兼容」，优先级 `环境变量 > network.toml > SQLite UI > 默认`）：
  - `extension_private_origins`（`NOVA_STUDIO_EXTENSION_PRIVATE_ORIGINS`）：统一控制 OpenAPI、技能来源、MCP HTTP 与私有化 IM Webhook/OpenAPI 的精确内网来源；
  - `extension_trusted_networks`（`NOVA_STUDIO_EXTENSION_TRUSTED_NETWORKS`）：面向企业内网部署，支持按私有 CIDR（如 `10.0.0.0/8`）或域名后缀（如 `*.corp.internal`、`*.svc.cluster.local`）批量放行内部 OpenAPI、MCP 与私有化 IM 的 HTTP/HTTPS，同时继续阻断公网 CIDR、云元数据、环回地址、高危基础设施端口（22/3306/5432/6379 等）与显式黑名单域名（不影响 `web_fetch` 与隔离浏览器）；
  - `private_model_hosts`（`NOVA_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS`，兼容旧名 `ALLOW_PRIVATE_MODEL_HOSTS`）：控制内网私有模型（vLLM/Ollama）、联网搜索（SearXNG）与链路追踪（OTLP/Langfuse）的准确 IP/CIDR/域名；
  - `local_model_allowed_ports`、`web_private_origins`、`allow_proxy_fake_ip`：同源管理与锁状态展示；
  - 扩展主密钥与环境凭据主密钥统一回退：未配置 `NOVA_STUDIO_EXTENSION_MASTER_KEY` 时自动复用 `NOVA_STUDIO_CREDENTIAL_MASTER_KEY`（含 `*_PREVIOUS_KEYS`）；本地开发免鉴权模式下自动生成 `0600` 本地密钥文件，生产/认证模式仍强制 fail-closed；
  - 云元数据地址（`169.254.169.254` 等）在所有模块中均为硬拦截，不可通过任何例外放开。
- **直达报错引导**：MCP/扩展、模型与 IM 的网络策略拦截提示均附带精确来源与 UI 配置路径；扩展中心遇拦截时对管理员提供一键跳转按钮（`#network-settings`）。

## 13. 轻量高精度知识库内核（RAG）

核心模块：`core/agent/rag_manager.py`、`core/agent/rag_embeddings.py`、`core/agent/rag_parsers.py`、`core/agent/rag_index.py`、`core/agent/shared_kb.py`、`apis/agent_knowledge.py`

- **零新增依赖多格式解析（`rag_parsers.py`）**：
  - `.xlsx`（`openpyxl`，压缩炸弹校验，按 Sheet 转 Markdown 表格并提示超长表改用 `query_table`）；
  - `.pptx`（`zipfile` + XXE 安全 `lxml.etree`，提取标题、正文、表格与演讲者备注）；
  - `.html`/`.htm`（复用 `web_extract.extract_web_content`）；
  - 图片（本地 OCR + 可选 VLM 旁路）与 `.pdf` 逐页文本量判定（扫描页自动回退 OCR/VLM）；旧版二进制 `.xls`/`.doc`/`.ppt` 明确返回 422 引导转换。
- **结构化切片器**：维护 H1–H4 标题栈生成面包屑 `title`（忽略代码块内 `#` 注释），保护 Markdown 代码围栏与表格不被腰斩；超长代码块自动闭合与重开围栏，超长表格续段重复表头，重叠行跳过裸围栏标记。
- **双路索引与缓存（`rag_index.py`）**：
  - SQLite 下按作用域懒同步 `rag_chunks_fts`（`title_toks` 权重 2.0 / `body_toks` 权重 1.0）与 `rag_fts_scope_state`，严格按 `(issuer, tenant_id, owner_subject, bot_id)` 与 `(issuer, tenant_id, kb_id)` 隔离；
  - 有界 LRU `RagVectorCache`（64 作用域）缓存解码后的 `float32` numpy 矩阵，单切片编辑同步递增文档 `version` 触发自动失效；PostgreSQL 自动回退全量扫描。
- **检索、精排与搜后精读闭环**：
  - 归一化 RRF 融合 + `clean_passage_for_rerank` 清洗 + 复合分（`0.65 * model + 0.35 * base`）+ 阈值降级/top1 兜底 + MMR 多样性去重（`λ=0.7`）；
  - FAQ 支持 `negative_questions` 精确负例剔除与温和加权（`×1.15`）；中文高频单字停用词降噪防止域外问题误命中；
  - 仅回表命中切片及相邻 `±1` 邻居，完成顺序合并与短块（`<350` 字）扩展；提供 `read_knowledge_doc` 工具按严格租户/会话白名单分段精读并同步写入引用面板。
- **异步索引、启动自愈与配额**：私有库与共享库统一复用线程池与 `INDEXING/FAILED/重试` 状态机，`reconcile_orphaned_rag_indexing()` 同时收敛两类表的残留 `INDEXING` 记录；切向量模型后在列表与检索返回显性失配提示。作用域配额支持 `NOVA_STUDIO_MAX_RAG_DOCS_PER_SCOPE`（默认 `500`）与 `NOVA_STUDIO_MAX_RAG_BYTES_PER_SCOPE_MB`（默认 `200` MiB）。
