# ADR-0005：面向多云与多协议并存的平台统一架构重构

**状态**：Completed（Phase 1-4 已全部完成并通过前后端全量验证）

**日期**：2026-12-18

## 背景与现状问题

平台最初围绕腾讯云即时通信 IM（v4 REST + UserSig）构建，随后以打补丁的方式追加了腾讯云 API 3.0（TC3-HMAC-SHA256），近期又接入了通用 OpenAPI 3.0/3.1 服务。三套协议在表面功能跑通的同时，底层抽象已经明显分裂，在引入第四类协议（阿里云 RPC / ROA）及未来非 HTTP 协议（gRPC / GraphQL / 企业内部网关）之前，必须先解决以下 7 个结构性短板：

1. **领域模型仍为“腾讯云 IM 换皮”**：`BaseTimApi` 与 `DynamicTimApi` 将 IM 字段（`service_name`、`command`、`doc_id`）、TC3 字段（`action`、`version`）与 OpenAPI 字段（`http_method`、`path_template`、`param_locations`、`request_media_types` 等）全部揉在一起。OpenAPI 的 `path/query/header/cookie/body` 参数被压平为单列表 `fields`，路径参数与请求体同名（如 `{id}` 与 body `id`）时发生去重吞字段。
2. **环境与凭据双轨分裂**：腾讯云走 `cloud_environments` 全局表与 `core/config.py`，OpenAPI 走 `openapi_services.environments_json` 与 `ContextVar`（`runtime_openapi_env_pins`）。这直接导致批处理（`TaskRunner`）后台线程丢失 `runtime_auth_scope` 且未锁定 OpenAPI 环境、MCP Server 的 `env_id` / `allowed_env_ids` 管控对 OpenAPI 失效，且审批与 UI 必须处处分叉。
3. **协议分支硬编码散落全仓**：缺乏统一的 `ProtocolDriver` 抽象，`if is_openapi_protocol / elif is_rest_protocol / else` 分支及按名称猜协议的兜底逻辑散落在注册中心、客户端网关、策略模块、MCP 网关、Agent 工具、文档同步器与前端组件中。
4. **OpenAPI 双轨请求编译**：前端工作台走 `request_options`，Agent/MCP/Batch 走扁平 `payload`，导致同一协议维护两套不等价的组装路径。
5. **响应信封强套 IM 壳子**：TC3 与 OpenAPI 响应均被迫包装 `ActionStatus / ErrorCode / ErrorInfo`，前端再根据字段反猜协议，一旦外部接口响应自带 `Response` 或 `ActionStatus` 字段即会产生语义误判。
6. **传输层与脱敏策略不统一**：OpenAPI 使用 `httpx2 + GuardedTransport`（SSRF/DNS/Fake-IP 防护），IM 与 TC3 仍使用标准库 `urllib.request` 与硬编码域名白名单；凭据脱敏依靠多处重复正则而非协议签名器声明的精确敏感字段集合。
7. **目录注册索引碰撞与能力不对等**：内置静态目录与多租户 DB overlay 共享扁平 key 查找，跨服务重名易碰撞；OpenAPI 导入未沉淀完整响应 schema，导致文档中心出参与错误码退化为静态占位文本。

## 阿里云（Alibaba Cloud）试金石分析

以即将接入的**阿里云**作为架构合理性的第一块试金石，可以验证抽象是否真正成立：

1. **同一签名体系下的双形态（RPC + ROA）**：
   - **RPC 风格**（如 ECS、RDS、STS）：统一请求路径 `/`（或产品端点根路径），通过 `x-acs-action`、`x-acs-version` 指定操作，参数走 RFC 3986 Query String 或 `application/x-www-form-urlencoded` / JSON Body。
   - **ROA RESTful 风格**（如容器服务 ACK/CS）：同时存在路径模板（如 `/clusters/{ClusterId}`）、多样化 HTTP Method（GET/POST/PUT/DELETE/PATCH）、Query/Header/Body 分区参数，且同样使用 `x-acs-action` / `x-acs-version`。
   - **统一签名**：二者共用官方 V3 **`ACS3-HMAC-SHA256`** 规范（含 `x-acs-date`、`x-acs-signature-nonce`、`x-acs-content-sha256` 及可选 STS 临时凭证头 `x-acs-security-token`）。
2. **凭据作用域的两极共存**：
   - 阿里云与腾讯云 API 3.0 相同，具有“**单云账号多产品共享凭据**”诉求（同一组 `AccessKeyId` / `AccessKeySecret` / `STS Token` + `Region` 跨 ECS/RDS/SLB/ACK 共享）；
   - 腾讯云 IM 与 OpenAPI 服务则是“**单服务独占凭据**”。
   - 若不建立统一的“云厂商级共享凭据档案 + 服务级环境绑定/覆盖”两级 Vault 模型，接入阿里云只会把现有的环境割裂放大成“三套平行世界”。

因此，平台必须将以下 **4 个关注点彻底正交解耦**：

1. **`CatalogProvider`**（目录来源：静态 JSON / 云 API 元数据中心如 `api.aliyun.com/meta/v1` / OpenAPI 3.0 / Protobuf）
2. **`ProtocolDriver`**（协议编译、能力声明、响应归一化、连通性探活）
3. **`AuthSigner`**（认证签名器：`tc_im_usersig`、`tc3_hmac_sha256`、`aliyun_acs3`、`none`、`bearer`、`api_key`、`basic`、`headers` 及未来 `oauth2`/`aws_sigv4`，由签名器精确登记 `secret_header_names` / `secret_query_names`，彻底消除盲目正则脱敏）
4. **`HttpTransport`**（统一 `GuardedHttpTransport`，让所有基于 HTTP 的协议共享 SSRF/DNS 解析锁定/Fake-IP 策略/超时与响应体积上限）

## 决定：目标架构 5 大支柱

### 1. 统一服务、两级环境与不可变执行上下文

- **统一 `Service` 一等公民**：内置腾讯云/阿里云产品只是 `scope=system` 的只读服务记录，租户导入的 OpenAPI/自定义服务是 `scope=tenant` 记录。
- **两级环境与凭据模型（统一 AES-256-GCM Vault，支持 SQLite + PostgreSQL）**：
  - `ProviderCredentialProfile`：厂商级共享凭据档案（例如腾讯云 API 3.0 账号环境、阿里云账号环境）。
  - `ServiceEnvironmentBinding`：服务级环境绑定，可选择继承厂商级档案并只覆写 `endpoint/region`，或独立配置完整 `auth_profile`（如 IM、OpenAPI）。
- **不可变 `ExecutionContext`**：在请求入口、批处理创建、Agent 审批冻结时一次性解析并携带 `auth_scope`、`actor` 与 `ResolvedCredentialProfile` 快照；跨线程/后台执行通过 `ctx.activate()` 显式还原上下文，彻底淘汰 `runtime_openapi_env_pins` 等临时补丁。

### 2. 协议无关契约：`OperationSpec`、`CanonicalRequest`、`InvocationResult`

- **`OperationSpec`**：以 `OperationRef(service_id, operation_id)` 为唯一复合主键；输入参数严格按 `path_params`、`query_params`、`header_params`、`cookie_params`、`body_variants` 五个分区独立建模，彻底消除同名参数碰撞；同时承载 `response_specs` 与治理元数据（`access_level`、`is_destructive`、`summary_fields`）。
- **`CanonicalRequest`**：工作台、Agent、MCP、Batch 共用同一结构化请求契约；针对 Agent/Batch 的扁平字典入参，由薄适配层 `CanonicalRequest.from_flat_dict(op, data)` 统一转换，禁止在客户端驱动内部维护两套并行请求构造器。
- **`InvocationResult`**：协议无关的标准响应信封，包含 `ok`、`status(code, label, category)`、`error(code, message, retryable)`、`payload(kind, data, content_type, size_bytes, base64, filename)`、`headers`、`cookies`、`cost_ms`、`executed_method`、`executed_url`（强制脱敏）、`env_snapshot` 与 `protocol_meta`（如 `request_id`）。限流判断直接读取 `error.retryable`，前端直接按 `status` 与 `payload.kind` 渲染，禁止反猜协议。

### 3. `ProtocolDriver` + `ProtocolRegistry` + `ProtocolCapabilities`

每个协议实现统一的 `ProtocolDriver` 接口并注册至 `ProtocolRegistry`，同时通过 `ProtocolCapabilities` 向后端编排层与前端工作台声明自身能力（如 `credential_scope_mode`、`supports_path_params`、`supports_query_params`、`supports_custom_headers`、`supports_cookies`、`body_modes`、`auth_schemes`、`supports_auth_override`、`supports_binary_response`、`supports_doc_sync` 等）。

### 4. 统一多租户 `CatalogRepository`

所有接口查询、风险策略评估、MCP 暴露与文档检索均基于 `(AuthScope, service_id, operation_id)`，不再将全局静态字典与多租户 DB 混入同一个无命名空间哈希表。

### 5. 前端 Capability-Driven Workbench

- 前端 `apiStore` 将双轨 Tab 状态（`formData/jsonText` 与 `openApiDraft`）收敛为唯一的 `RequestDraft`。
- 顶部环境栏、设置中心消费统一的 Service + Environment 模型。
- `ApiWorkbenchPanel` 按后端下发的 `ProtocolCapabilities` 动态组合子面板，不再通过硬编码 `service_type` 或 `protocol === 'openapi'` 决定 UI 形态。

## 四阶段平滑迁移路线图与架构红线

**架构红线**：自本 ADR 生效起，禁止在现有分支中以新增 `if protocol == ...` 或 `service_id == ...` 硬编码的方式接入新协议（包括阿里云）；所有新协议必须直接实现 `core/protocols` 的 `ProtocolDriver` 与 `AuthSigner` 契约。

| 阶段 | 范围与核心交付 | 兼容性策略 | 验收标准 |
| --- | --- | --- | --- |
| **Phase 1（已完成）** | 建立 `core/protocols/` 独立核心层：`models`、`signers`（含标准 HTTP、IM UserSig、TC3、Aliyun ACS3 RPC/ROA）、`transport`（`GuardedHttpTransport` + `InMemoryMockTransport`）、`drivers`（`tc_im_v4`、`tc_api3`、`openapi_http`、`aliyun_acs3`）与 `ProtocolRegistry` | 全新自包含包，提供 `InvocationResult.to_legacy_dict()` 过渡桥接，不破坏既有调用方 | 新增 `tests/test_protocol_foundation.py` 全通过；既有一切回归测试零破坏 |
| **Phase 2（已完成）** | 统一 `UnifiedCredentialVault`（厂商级 + 服务级两级 Vault）与幂等迁移；接入 `ExecutionContext` 与 `adapters` 至 `UniversalCloudClient`、`TaskRunner`（修复 Batch 线程租户隔离与 OpenAPI 锁环境）、`CloudMcpGateway`（修复 MCP 环境策略管辖 OpenAPI/阿里云）、`DurableApprovals` | 保留旧表兼容回退与幂等迁移工具，客户端门面通过 `adapters` 委托新驱动执行 | `tests/test_protocol_phase2_integration.py` 与既有 Batch/MCP/Vault/DurableApproval 回归测试全通过 |
| **Phase 3（已完成）** | 收口 `/api/apis/{service_id}/{operation_id}/invoke` 与 `/api/protocols/*`（能力发现、两级 Vault、迁移、探活）；补齐 `openapi_importer` 的 `response_specs` 与 `doc_syncer` 协议分发（含阿里云文档骨架）；清理 `registry.get_api(..., service_type)`、`cloud_policy`、`tool_cloud` 协议硬编码与跨服务同名碰撞 | 旧路由 `/api/apis/{api_id}/invoke` 作为别名复用统一调用管线；`to_metadata()` 与 `/api/services` 保留旧字段并新增 `protocol_id` 与 `capabilities` | `tests/test_protocol_phase3_routes_and_docs.py` 与全量回归套件全通过 |
| **Phase 4（已完成）** | 前端 `apiStore` 单轨 `RequestDraft` 同步、顶部栏多云分组与 Tier 1 账号切换、`ProtocolVaultCard`（能力矩阵 + 厂商共享凭据 + 阿里云 OpenAPI Meta 在线/离线导入）、按 `ProtocolCapabilities` 驱动 `ApiWorkbenchPanel.tsx`；上线 `AliyunMetadataCatalogProvider` 与 `ProtocolCatalogStore` 阿里云 RPC/ROA 目录 | 保留 `openApiDraft` localStorage 历史草稿平滑迁移与自动补全 | `tests/test_protocol_phase4_aliyun_catalog.py`、`workbench-protocol.test.ts`、`pnpm run typecheck` 与 `pnpm run build` 全通过 |

## 兼容层收口与多云通用底座加固（已完成）

在 Phase 4 落地后完成了一轮兼容层清理与面向 AWS / GCP / Azure 的通用协议底座增强：

1. **兼容层收敛**：
   - `UniversalCloudClient` 移除旧 `OpenApiClient` 依赖，OpenAPI 执行、预览（`redact_secrets=True`）与连通性探活全部直连 `OpenApiHttpDriver` + `GuardedHttpTransport`；同步更新 `core/openapi_importer.py` 与 `apis/openapi_routes.py`。
   - `UnifiedCredentialVault` 增加按租户幂等的自动一次性历史存储迁移 `_ensure_legacy_migrated`，并在 `openapi_routes` 环境变更时同步刷新迁移目录；`/api/apis/*/invoke` 统一附带规范的 `invocation`（`InvocationResult`）响应信封，前端 `classifyInvokeResponse` 优先直接消费 `invocation` 而不再反猜协议。
   - 前端将 `OpenApiRequestEditor` / `OpenApiResponseViewer` 重命名为协议无关的 `PartitionedRequestEditor` / `ProtocolResponseViewer`，并将 Tab 与持久化草稿收敛为单一的 `requestDraft`。
2. **多云通用底座缺口补齐**：
   - **有状态令牌换取与缓存**（`core/protocols/tokens.py`）：提供 `CachedToken`、线程安全且按 `(issuer, tenant_id, subject, profile_id, cache_key)` 隔离的 `TokenCache`，实现 `OAuth2ClientCredentialsTokenProvider`（Azure Entra ID / RFC 6749）与 `JwtAssertionTokenProvider`（GCP Service Account RS256 JWT）。
   - **多云签名器**（`core/protocols/signers.py`）：扩展 `AuthSigner.apply(..., transport=..., ctx=...)`，注册 `AwsSigV4Signer`（`aws_sigv4`，支持 STS Session Token 与 S3 `UNSIGNED-PAYLOAD`）、`OAuth2ClientCredentialsSigner` 与 `GcpServiceAccountSigner`（预览模式不触发网络请求）。
   - **环境默认变量**（`default_params`）：`ResolvedCredentialProfile` 与 `apply_default_params` 支持将 Tier 1 / Tier 2 `extra.default_params` 自动回填至缺失的 Path / Query 参数（如 Azure `subscriptionId` / `api-version`、GCP `projectId`）。
   - **抗 XXE XML 编解码**（`core/protocols/xml_codec.py`）：拒绝 `<!DOCTYPE`/`<!ENTITY`，支持 XML↔dict 转换及 AWS Query/S3/EC2 错误体提取，并在 `classify_response_payload` 与 `OpenApiHttpDriver` 中自动集成。

## 声明式自定义协议、多格式自动导入与零负担连接中心（已完成）

在多云通用底座基础上，进一步补齐「私有 RPC / 企业自研协议免写代码接入」与「低心智负担自助导入」能力：

1. **声明式自定义 HTTP / RPC 协议**（`core/protocols/drivers/custom_http_rpc.py`、`CustomHttpRpcDriver`）：
   - 注册 `custom_http_rpc` 协议驱动，通过 `rpc_profile` 配置即可驱动网关式统一入口（`dispatch_mode: "rpc" | "rest"`、`action_in: "header" | "query" | "body"`、`body_envelope` 外层包装与固定字段注入）以及基于 JSON 业务状态码的 `response_rule`（将 HTTP 200 但业务失败码规范化为 `InvocationError` 与 `retryable` 标记）。
   - `OAuth2ClientCredentialsSigner` 新增 `token_in: "header" | "query"` 与 `token_param` 支持，零代码覆盖企业微信 / 钉钉等 Query 传参型 OAuth2 鉴权服务。
2. **多格式自动识别导入器与阿里云预设目录**（`core/protocols/catalogs/importers.py`）：
   - 新增 `detect_and_convert_to_openapi_spec`，自动识别 `OpenAPI 3.x`、`Swagger 2.0`、`Postman Collection v2.x`（含嵌套文件夹、`:param`/`{{var}}` 路径变量与鉴权提示）及多行 `cURL` 命令，并统一转为内部 OpenAPI 3.0 规范（同时保持 `core/openapi_importer.py::parse_spec_text` 对原生 Swagger 2.0 的严格拒绝语义不变）。
   - 新增 `/api/protocols/aliyun/presets`、`/api/protocols/import/preview`、`/api/protocols/import/services`（支持扩展鉴权写入 `UnifiedCredentialVault`）与 `/api/protocols/custom/services`。
3. **零负担服务连接中心 UI**（`web/src/components/panels/ServiceConnectCenter.tsx`）：
   - 以业务导向的「服务与账号连接」工作台取代原有面向研发术语的 `ProtocolVaultCard`，提供「已接入服务」「云账号与凭据」「+ 接入新服务」三向导体验，并适配 `Header` 顶部分组展示 `custom_http_rpc` 服务与连接状态。

## 最终体验闭环与生态收口（已完成）

在上述基础上进一步补齐高频 SaaS 鉴权、多云接入最后一公里与服务维护闭环：

1. **可配置 OAuth2/SaaS 换票模板与声明式 HMAC 签名**：
   - `OAuth2ClientCredentialsTokenProvider`（`core/protocols/tokens.py`）支持 `token_preset`（内置 `wecom` GET Query、`feishu` POST JSON、`dingtalk` POST JSON）以及完全自定义 `token_method`、`send_as`（`form` / `json` / `query`）、参数映射与 `token_response_path`。
   - 新增 `HmacTemplateSigner`（`hmac_template`，`core/protocols/signers.py`），通过模板配置即可生成企业网关自定义 `HMAC-SHA256/512/1`（Hex/Base64）请求头签名并在预览模式下自动脱敏。
2. **多云账号与生命周期管理闭环**：
   - 修复 `UnifiedCredentialVault.resolve_credential_profile` 当服务环境 `auth_scheme == "none"` 且绑定 `provider_profile_id` 时对 Tier 1 `auth_scheme` 的自动继承（使关联了 AWS/GCP/Azure 主账号的 OpenAPI/自定义服务零配置直接生效）。
   - 新增自定义服务详情查询（`GET /api/protocols/custom/services/{service_id}`）与跨表统一接口追加端点（`POST /api/protocols/services/{service_id}/endpoints/append`），在 `ServiceConnectCenter` 中提供自定义服务编辑、cURL/文档/手动追加接口、自定义服务多环境切换，以及 GCP Service Account / Azure Entra ID 账号表单。
   - 在 `apis/base.py::to_metadata` 与 `web/src/lib/workbench-protocol.ts` 中联动 `rpc_profile`，使前端本地 URL 与 cURL 实时预览准确反映 `rpc_path`、分发头/参数与 `body_envelope` 外层包装。
3. **自定义登录端点鉴权与 401 自动续票**：
   - 新增 `EndpointLoginSigner`（`endpoint_login`，`core/protocols/signers.py`）并在 `OAuth2ClientCredentialsTokenProvider` / `OAuth2ClientCredentialsSigner` 中扩展 `token_source`（`json` / `header` / `cookie`）与 `token_in`（`header` 含自定义头和前缀 / `query` / `cookie`），零代码接入企业自研账号密码登录接口。
   - `BaseHttpProtocolDriver.execute`（`core/protocols/driver.py`）支持遇到 HTTP 401 时调用 `signer.invalidate_cached_credentials` 清缓存并有界自动重登重试 1 次；前端提供独立的「账号密码登录换票 (自定义登录接口)」大白话向导。

## 生产就绪与持久化收口（Phase A–C 已完成）

围绕大规模稳定性、PostgreSQL 持久化迁移与生产发布检查，完成三阶段收口加固：

1. **Phase A：接口与界面稳定化及模块化拆分**：
   - `/api/protocols/import/preview` 严禁回显明文 `auth_secrets`，改由脱敏 `suggested_auth.has_secret` 提示；`OpenApiHttpDriver.test_connection` 明确将 HTTP 401/403 判为 `ok=False`；多环境克隆支持 `clone_from_env_id` 继承协议参数与密钥；将 `ServiceConnectCenter.tsx` 拆分为 `web/src/components/panels/connect/*` 模块，并保持 `app.py::_execute_single_api_invoke` 对旧调用签名的向后兼容。
2. **Phase B：PostgreSQL 真实持久化闭环与迁移压测**：
   - 移除 `orchestration_events` 与 `extension_leases` 对 SQLite 专属 `rowid` 的依赖（引入主键 `event_id` 与确定性 `queue_seq` FIFO 排队）；修复 PostgreSQL `GREATEST()` 配额触发器、`CAST(... AS BIGINT)`、`DbIntegrityError` 捕获、扩展全套 Schema 引导与 `SERIAL_ID_TABLES` 自增序列重置，并在 `postgres:16-alpine` 容器下通过全模块闭环、`LISTEN/NOTIFY`、迁移与 8 线程并发压测验证。
3. **Phase C：多云账号直测、就绪探针与部署自检**：
   - 新增 `test_provider_profile`（支持阿里云 / 腾讯云 / AWS STS `GetCallerIdentity` 与 GCP / Azure 凭证换票直测）及 `POST /api/protocols/provider-profiles/{profile_id}/test`，前端 `CloudAccountsTab` 提供「测试账号」按钮与脱敏身份反馈。
   - 新增 `check_database_health`、`GET /readyz` 就绪探针、统一部署前自检 CLI `scripts/check_deployment.py`（SQLite/PostgreSQL 双路径 fail-closed 检查与 `--bootstrap`）及运维手册 `docs/operations/postgres-deployment-runbook.md`。
